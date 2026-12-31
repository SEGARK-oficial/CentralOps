"""Receptor syslog: UDP/TCP/TLS → parse → classifica → tópico raw.

Processo próprio (``python -c "from app.syslog.server import main; main()"``),
como o dispatcher Kafka: não é worker Celery nem parte da API. O que ele sabe:

* **Quem é a fonte** — pela tabela ``syslog_sources`` (recarregada a cada
  ``SYSLOG_SOURCE_REFRESH_S``): o par (IP de origem ∈ CIDR, porta de escuta)
  resolve a integração, o mais específico vence. Fonte desconhecida é
  DESCARTADA e contada (``collector_syslog_received_total{outcome="unknown_source"}``)
  — porta 514 aberta recebe lixo da rede inteira, e aceitar tudo seria um
  buffer envenenado sem dono. Em TCP/TLS o IP desconhecido é recusado já no
  ``accept``, antes de gastar um handshake. Fonte de agente de borda
  (``agent_id``) não é nossa: ela chega por ``POST /api/ingest/agent/events``.
* **Qual cliente, com o mesmo IP** — fonte TLS pode exigir o certificado dela
  (``client_cert_pem``). Consoles em nuvem saem todos pelos mesmos IPs; aí o
  endereço não separa dois clientes, o certificado separa. Falha FECHADA: sem o
  certificado certo, a mensagem não cai na fonte de outro cliente.
* **Qual stream** — pelo classificador da fonte (:mod:`app.collectors.classify`).
  Stream que a plataforma não registra é ``unclassified`` (contado, descartado)
  — a API recusa salvar uma fonte cujo stream não existe, então isso só
  acontece se alguém apagou o stream depois.
* **Para onde** — o tópico raw do data-plane (``acks=all``), com o MESMO
  carimbo ``_ingest`` do endpoint HTTP (+ ``transport="syslog"`` e ``peer``).
  Dali em diante o pipeline não distingue (ADR-0018 Onda 2).

Lotes: eventos entram numa fila em memória com teto em bytes e em itens e vão ao
raw a cada ``SYSLOG_FLUSH_MS`` ou ``SYSLOG_BATCH_MAX``, um produce por
(integração, stream). Broker fora (ou fila cheia): vão para o spool em disco
(:mod:`.spool`) e saem na ordem quando ele volta. Sem onde guardar, o UDP
descarta CONTANDO e o TCP/TLS para de ler (contrapressão). Cada recepção ganha um
id próprio, que viaja em ``ids``: retentativa não duplica e linhas idênticas não
colapsam. SIGTERM envia o que der e deixa o resto no disco.

``SYSLOG_WORKERS`` > 1: um processo por núcleo atrás de ``SO_REUSEPORT``, cada um
com seu spool e sua fatia dos tetos. O kernel reparte por (origem, porta de
origem): uma fonte única com um só socket continua num processo.
"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import itertools
import json
import logging
import multiprocessing
import os
import signal
import socket
import ssl
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from ..collectors.classify import Classifier, compile_classifier
from ..core.config import settings
from .certs import fingerprint_of_der, load_client_cert
from .framing import Framer
from .parser import parse_syslog_line
from .spool import Record, Spool, adopt_orphans

logger = logging.getLogger(__name__)


# ── fontes ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class SourceMatch:
    source_id: int
    integration_id: int
    organization_id: int
    platform: str
    classifier: Classifier
    name: str
    timezone: Optional[str] = None


@dataclass
class _SourceEntry:
    network: Any  # ipaddress network
    listen_port: Optional[int]
    transport: str  # any|udp|tcp|tls
    match: SourceMatch
    #: Certificado que o cliente tem de apresentar (só TLS) e a impressão dele.
    client_cert_pem: Optional[str] = None
    cert_sha256: Optional[str] = None


class SourceTable:
    """Snapshot imutável das fontes habilitadas; ``resolve`` é puro."""

    def __init__(self, entries: List[_SourceEntry]) -> None:
        # Mais específico primeiro: prefixo maior, depois porta explícita, depois
        # transporte explícito. Empate: a mais antiga, sempre a mesma.
        self._entries = sorted(
            entries,
            key=lambda e: (
                -e.network.prefixlen, e.listen_port is None, e.transport == "any", e.match.source_id,
            ),
        )

    def __len__(self) -> int:
        return len(self._entries)

    def candidates(self, peer_ip: str, port: int, transport: str) -> List[_SourceEntry]:
        """Fontes possíveis para o endereço, na ordem de precedência, até a primeira
        que não pede certificado (dali em diante nenhuma outra seria escolhida)."""
        try:
            ip = ipaddress.ip_address(peer_ip)
        except ValueError:
            return []
        ip = getattr(ip, "ipv4_mapped", None) or ip
        out: List[_SourceEntry] = []
        for e in self._entries:
            if ip.version != e.network.version or ip not in e.network:
                continue
            if e.listen_port is not None and e.listen_port != port:
                continue
            if e.transport != "any" and e.transport != transport:
                continue
            out.append(e)
            if e.cert_sha256 is None:
                break
        return out

    def resolve(
        self, peer_ip: str, port: int, transport: str, cert_sha256: Optional[str] = None
    ) -> Optional[SourceMatch]:
        found = self.candidates(peer_ip, port, transport)
        for e in found:
            if e.cert_sha256 is not None and e.cert_sha256 == cert_sha256:
                return e.match
        # Uma fonte com certificado na frente da aberta: quem não o apresentou pode ser
        # justamente aquele cliente, mal configurado. Não entregar a outro.
        if len(found) == 1 and found[0].cert_sha256 is None:
            return found[0].match
        return None

    def ambiguous(self) -> List[Tuple[int, int]]:
        """Pares ``(vale, ignorada)``: mesma origem para integrações diferentes, sem
        certificado que as separe. A API recusa; aqui só aparece cadastro antigo."""
        first: Dict[Tuple[Any, ...], SourceMatch] = {}
        pairs = []
        for e in self._entries:
            kept = first.setdefault((e.network, e.listen_port, e.transport, e.cert_sha256), e.match)
            if kept.integration_id != e.match.integration_id:
                pairs.append((kept.source_id, e.match.source_id))
        return pairs

    def log_ambiguous(self) -> None:
        for kept, ignored in self.ambiguous():
            logger.error(
                "syslog: as fontes %s e %s têm a mesma origem; tudo vai para a %s. "
                "Exija certificado de cliente ou use origens diferentes",
                kept, ignored, kept, extra={"event": "syslog.ambiguous_source"},
            )


def load_source_table() -> SourceTable:
    """As fontes que falam DIRETO com o receptor. SÍNCRONO — o servidor chama via
    ``to_thread``. Falha de banco ⇒ levanta; o chamador mantém a tabela anterior."""
    from ..db import database

    with database.SessionLocal() as db:
        return read_source_table(db, None)


def read_source_table(db: Any, agent_id: Optional[int]) -> SourceTable:
    """``syslog_sources`` habilitadas, com a integração ativa, de UM agente de borda;
    ``None`` = só as que não são de agente nenhum. A rede de um agente é a de dentro do
    cliente dele e pode repetir a de outro: as tabelas nunca se misturam."""
    from ..db import models

    entries: List[_SourceEntry] = []
    query = (
        db.query(models.SyslogSource, models.Integration)
        .join(models.Integration, models.Integration.id == models.SyslogSource.integration_id)
        .filter(models.SyslogSource.enabled.is_(True), models.Integration.is_active.is_(True))
    )
    if agent_id is None:
        query = query.filter(models.SyslogSource.agent_id.is_(None))
    else:
        # A API só liga agente e integração da mesma organização; aqui é o que garante.
        query = query.join(models.EdgeAgent, models.EdgeAgent.id == models.SyslogSource.agent_id).filter(
            models.EdgeAgent.id == agent_id, models.EdgeAgent.organization_id == models.Integration.organization_id,
        )
    for src, integ in query.all():
        try:
            net = ipaddress.ip_network(src.source_cidr, strict=False)
            cfg = json.loads(src.classifier_json) if src.classifier_json else {}
            clf = compile_classifier(cfg, default_stream=src.default_stream)
            cert = load_client_cert(src.client_cert_pem) if src.client_cert_pem else None
        except Exception:  # noqa: BLE001 — uma fonte ruim não derruba as outras
            logger.warning("syslog: fonte %s ignorada (config inválida)", src.id, exc_info=True)
            continue
        entries.append(_SourceEntry(
            network=net, listen_port=src.listen_port, transport=str(src.transport or "any"),
            match=SourceMatch(
                source_id=int(src.id), integration_id=int(integ.id),
                organization_id=int(integ.organization_id), platform=str(integ.platform),
                classifier=clf, name=str(src.name), timezone=src.timezone,
            ),
            client_cert_pem=cert.pem if cert else None, cert_sha256=cert.sha256 if cert else None,
        ))
    return SourceTable(entries)


# ── métricas ───────────────────────────────────────────────────────────────

def _count(transport: str, outcome: str, n: int = 1) -> None:
    try:
        from ..collectors import metrics

        metrics.SYSLOG_RECEIVED.labels(transport=transport, outcome=outcome).inc(n)
    except Exception:  # noqa: BLE001
        pass


def _count_source(source_id: int) -> None:
    # Só fonte CADASTRADA chega aqui: a cardinalidade é a da tabela, não a da rede.
    try:
        from ..collectors import metrics

        metrics.SYSLOG_SOURCE_EVENTS.labels(source_id=source_id).inc()
    except Exception:  # noqa: BLE001
        pass


_DROP_REASONS = ("queue_full", "spool_full", "kernel", "oversized", "shutdown", "spool_corrupt")


def _count_dropped(reason: str, n: int = 1) -> None:
    try:
        from ..collectors import metrics

        metrics.SYSLOG_DROPPED.labels(reason=reason).inc(n)
    except Exception:  # noqa: BLE001
        pass


def _count_ingest(platform: str, stream: str, accepted: int) -> None:
    try:
        from ..collectors import metrics

        if accepted:
            metrics.INGEST_ACCEPTED.labels(vendor=platform, stream=stream).inc(accepted)
    except Exception:  # noqa: BLE001
        pass


# ── receptor ───────────────────────────────────────────────────────────────

def classify_line(
    raw: bytes, match: SourceMatch, registry_has: Any, *, now: Optional[datetime] = None
) -> Tuple[Dict[str, Any], Optional[str]]:
    """Linha → ``(evento, stream)``. ``None`` = nenhuma regra decidiu, ou decidiu por um
    stream que a plataforma não tem. ``now`` é quando a linha chegou, se não foi agora."""
    event = parse_syslog_line(raw, now=now, tz=match.timezone)
    stream = match.classifier.classify(event)
    return event, stream if stream and registry_has(match.platform, stream) else None


def stamp_event(
    event: Dict[str, Any], stream: str, *, transport: str, peer: str, rid: str,
    received_at: Optional[str] = None, agent_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Carimbo ``_ingest`` do ``POST /api/ingest`` + de onde veio. O id é por
    RECEPÇÃO, não por conteúdo: cinco linhas idênticas são cinco eventos.

    ``received_at`` e ``agent_id`` são do agente de borda, que recebeu antes de nós."""
    from ..collectors.base import utcnow_iso

    event["_ingest"] = {
        "id": rid, "received_at": received_at or utcnow_iso(), "stream": stream, "transport": transport, "peer": peer,
    }
    if agent_id is not None:
        event["_ingest"]["agent_id"] = agent_id
    return event


#: Quanto o encerramento insiste em enviar antes de deixar o resto no disco.
_DRAIN_S = 15.0

_Key = Tuple[int, str, str]


class Receiver:
    """Estado compartilhado pelos protocolos: tabela de fontes, fila em memória,
    spool e o flusher (único consumidor dos dois)."""

    def __init__(
        self, *, sources: SourceTable, registry_has, batch_max: int, flush_ms: int, max_line: int,
        queue_max_bytes: int = 32 * 1024 * 1024, queue_max_events: int = 50_000, spool: Optional[Spool] = None,
    ) -> None:
        self.sources = sources
        self._registry_has = registry_has
        self.batch_max = batch_max
        self.flush_s = flush_ms / 1000.0
        self.max_line = max_line
        self.queue_max_bytes = queue_max_bytes
        self.queue_max_events = queue_max_events
        self.spool = spool
        self.broker_down = False
        self.udp_inode: Optional[int] = None
        # Só sai daqui com ack (ou indo para o disco): o que está em voo conta no teto.
        self._mem: Deque[Record] = deque()
        self._mem_bytes = 0
        self._boot = os.urandom(8).hex()
        self._seq = itertools.count(time.time_ns())  # cresce também entre reinícios
        self._wake = asyncio.Event()
        self._kernel_drops = 0
        self._spool_corrupt = 0
        self._drop_log_at = 0.0
        self._unknown_log_at: Dict[str, float] = {}
        self.stats: Dict[str, int] = {}

    # ── entrada ──
    def handle_line(
        self, raw: bytes, *, peer_ip: str, port: int, transport: str, cert_sha256: Optional[str] = None
    ) -> Optional[str]:
        """Uma linha (sem framing). Devolve o outcome (para testes)."""
        if not raw.strip():
            return None
        if len(raw) > self.max_line:
            raw = raw[: self.max_line]
            self._bump("truncated")
        match = self.sources.resolve(peer_ip, port, transport, cert_sha256)
        if match is None:
            self.reject_unknown(peer_ip, port, transport)
            return "unknown_source"
        event, stream = classify_line(raw, match, self._registry_has)
        if stream is None:
            self._bump("unclassified"); _count(transport, "unclassified")
            return "unclassified"
        seq = next(self._seq)
        rid = f"{self._boot}-{seq}"
        stamp_event(event, stream, transport=transport, peer=peer_ip, rid=rid)
        payload = json.dumps(event, separators=(",", ":"), default=str, ensure_ascii=False).encode("utf-8", "replace")
        rec = Record(seq, rid, match.integration_id, stream, match.platform, payload)
        # UDP sem lugar é descartado; TCP/TLS entra e quem segura é ``wait_room``.
        if not self._admit(rec, force=transport != "udp"):
            self._drop("spool_full" if self.spool is not None else "queue_full")
            return "dropped"
        self._bump("accepted"); _count(transport, "accepted"); _count_source(match.source_id)
        if len(self._mem) >= self.batch_max:
            self._wake.set()
        return "accepted"

    def _over_cap(self, extra: int = 0) -> bool:
        return len(self._mem) >= self.queue_max_events or self._mem_bytes + extra > self.queue_max_bytes

    def _admit(self, rec: Record, *, force: bool) -> bool:
        over = self._over_cap(len(rec.payload))
        spool = self.spool
        # Disco quando a memória não basta, o broker não aceita ou o atraso no disco
        # ainda é grande (o que ficasse na memória esperando morreria com o processo).
        if spool is not None and (over or self.broker_down or spool.bytes > spool.segment_bytes):
            if spool.append(rec):
                return True
        if over and not force:
            return False
        self._mem.append(rec)
        self._mem_bytes += len(rec.payload)
        return True

    def full(self) -> bool:
        at_cap = len(self._mem) >= self.queue_max_events or self._mem_bytes >= self.queue_max_bytes
        return at_cap and (self.spool is None or self.spool.full)

    async def wait_room(self) -> None:
        """Contrapressão do TCP/TLS: sem onde guardar, parar de ler o socket."""
        while self.full():
            await asyncio.sleep(0.05)

    def reject_unknown(self, peer_ip: str, port: int, transport: str) -> None:
        self.reject("unknown_source", transport)
        self._log_unknown(peer_ip, port, transport)

    def reject(self, outcome: str, transport: str) -> None:
        self._bump(outcome)
        _count(transport, outcome)

    def handle_datagram(self, data: bytes, *, peer_ip: str, port: int) -> None:
        # Uma mensagem por datagrama (RFC 5426), mas há remetente que junta várias: a
        # mesma regra do TCP separa as que têm <PRI> e mantém a quebra de linha interna.
        framer = Framer(self.max_line)
        for message in framer.feed(data) + framer.flush():
            self.handle_line(message, peer_ip=peer_ip, port=port, transport="udp")

    # ── saída ──
    def pending(self) -> int:
        """Eventos na MEMÓRIA (o que está no disco está em ``spool.records``)."""
        return len(self._mem)

    def has_work(self) -> bool:
        return bool(self._mem) or (self.spool is not None and self.spool.records > 0)

    async def flush(self, stop: Optional[asyncio.Event] = None) -> int:
        """Grava disco e memória no tópico raw, do mais antigo ao mais novo,
        esperando o ack (ADR-0018 Onda 2). Para na primeira falha."""
        total = 0
        while True:
            sent = await self._flush_batch()
            if sent is None:
                return total
            total += sent
            if stop is not None and stop.is_set():
                return total

    async def _flush_batch(self) -> Optional[int]:
        """Um lote da fonte mais antiga. ``None`` = nada a enviar, ou o broker falhou."""
        spool = self.spool
        head = spool.head_seq if spool is not None else None
        from_spool = head is not None and (not self._mem or head < self._mem[0].seq)
        # Com ``ids`` o raw vira um registro (e um ack) por shard: lote maior dilui isso.
        limit = self.batch_max * 4
        batch = spool.peek(limit) if spool and from_spool else list(itertools.islice(self._mem, limit))
        if not batch:
            return None
        groups: Dict[_Key, List[Record]] = {}
        for rec in batch:
            groups.setdefault((rec.integration_id, rec.stream, rec.platform), []).append(rec)
        done: Set[_Key] = set()
        sent, failed = 0, False
        try:
            for key, records in groups.items():
                accepted = await self._produce(key, records)
                done.add(key)
                sent += accepted
                _count_ingest(key[2], key[1], accepted)
        except Exception:  # noqa: BLE001 — broker fora: nada sai da fila, tenta no próximo tick
            failed = True
            logger.warning("syslog: falha ao gravar no raw; %d evento(s) retidos",
                           len(batch) - sent, exc_info=True)
        finally:  # também no cancelamento: só sai o que teve ack
            self._settle(batch, done, from_spool)
        self.broker_down = failed
        if failed:
            self.spill()
            return None
        return sent

    async def _produce(self, key: _Key, records: List[Record]) -> int:
        from ..collectors.dataplane.raw import OversizedRawEventError, produce_raw_async

        integration_id, stream, _ = key
        events = json.loads(b"[" + b",".join(r.payload for r in records) + b"]")
        try:
            return await produce_raw_async(integration_id, stream, events, [r.rid for r in records])
        except OversizedRawEventError:
            # Um evento que nunca vai caber não pode segurar a cabeça da fila para sempre.
            accepted = 0
            for event, rec in zip(events, records):
                try:
                    accepted += await produce_raw_async(integration_id, stream, [event], [rec.rid])
                except OversizedRawEventError:
                    logger.error("syslog: evento de %d bytes excede o teto do broker; descartado", len(rec.payload))
                    self._drop("oversized")
            return accepted

    def _settle(self, batch: List[Record], done: Set[_Key], from_spool: bool) -> None:
        acked = [(r.integration_id, r.stream, r.platform) in done for r in batch]
        if from_spool:
            # O disco só confirma em prefixo; o que passar disso é reenviado com o mesmo id.
            assert self.spool is not None
            self.spool.ack(next((i for i, ok in enumerate(acked) if not ok), len(acked)))
            return
        for _ in batch:
            self._mem.popleft()
        keep = [r for r, ok in zip(batch, acked) if not ok]
        self._mem.extendleft(reversed(keep))
        self._mem_bytes -= sum(len(r.payload) for r, ok in zip(batch, acked) if ok)

    def spill(self) -> None:
        """Passa a memória para o disco (sobrevive a ``kill -9``)."""
        if self.spool is None or not self._mem:
            return
        for _ in range(self.spool.write_older(list(self._mem))):
            self._mem_bytes -= len(self._mem.popleft().payload)

    async def run_flusher(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self._wake.clear()
            try:
                # Broker fora: só o relógio acorda, senão cada datagrama seria uma tentativa.
                waiter = stop if self.broker_down else self._wake
                await asyncio.wait_for(waiter.wait(), timeout=self.flush_s)
            except asyncio.TimeoutError:
                pass
            if self.has_work() and not stop.is_set():
                await self.flush(stop)
        await self.drain()

    async def drain(self) -> None:
        """Encerramento: envia o que der e deixa o resto no disco."""
        if not self.broker_down:
            deadline = time.monotonic() + _DRAIN_S
            while self.has_work() and time.monotonic() < deadline:
                if await self._flush_batch() is None:
                    break
        elif self.spool is None:
            await self.flush()  # sem disco, é a última chance
        self.spill()
        if self._mem:
            logger.error("syslog: encerrando com %d evento(s) sem onde guardar; perdidos", len(self._mem))
            self._drop("shutdown", len(self._mem))
            self._mem.clear()
            self._mem_bytes = 0

    def maybe_flush_soon(self) -> bool:
        return self.pending() >= self.batch_max

    # ── observação ──
    def publish_gauges(self) -> None:
        spool = self.spool
        if self.udp_inode is not None:
            total = kernel_udp_drops(self.udp_inode)
            if total > self._kernel_drops:
                self._drop("kernel", total - self._kernel_drops)
                self._kernel_drops = total
        if spool is not None and spool.corrupt > self._spool_corrupt:
            self._drop("spool_corrupt", spool.corrupt - self._spool_corrupt)
            self._spool_corrupt = spool.corrupt
        try:
            from ..collectors import metrics

            tiers = (("memory", len(self._mem), self._mem_bytes),
                     ("spool", spool.records if spool else 0, spool.bytes if spool else 0))
            for tier, events, size in tiers:
                metrics.SYSLOG_QUEUE_EVENTS.labels(tier=tier).set(events)
                metrics.SYSLOG_QUEUE_BYTES.labels(tier=tier).set(size)
            metrics.SYSLOG_SPOOL_USED_RATIO.set(spool.bytes / spool.max_bytes if spool else 0)
            metrics.SYSLOG_HEARTBEAT.set(time.time())
        except Exception:  # noqa: BLE001
            logger.debug("syslog: falha ao publicar métricas", exc_info=True)

    # ── util ──
    def _bump(self, k: str, n: int = 1) -> None:
        self.stats[k] = self.stats.get(k, 0) + n

    def _drop(self, reason: str, n: int = 1) -> None:
        self._bump(f"dropped_{reason}", n)
        _count_dropped(reason, n)
        now = time.monotonic()
        if now - self._drop_log_at >= 60:
            self._drop_log_at = now
            logger.warning("syslog: PERDENDO eventos (%s); total %d", reason, self.stats[f"dropped_{reason}"],
                           extra={"event": "syslog.dropped", "reason": reason})

    def log_tls_failure(self, ip: str, port: int, exc: BaseException) -> None:
        if self._log_due(ip):
            logger.warning(
                "syslog: handshake TLS de %s → :%d falhou (%s); confira o certificado de cliente da fonte",
                ip, port, exc or type(exc).__name__, extra={"event": "syslog.tls_failed", "peer": ip},
            )

    def _log_due(self, ip: str) -> bool:
        """Um aviso por IP por minuto."""
        now = time.monotonic()
        last = self._unknown_log_at.get(ip)
        if last is not None and now - last < 60:
            return False
        if len(self._unknown_log_at) >= 1024:
            # UDP forja a origem: sem teto, cada IP inventado ocuparia memória para sempre.
            self._unknown_log_at.clear()
        self._unknown_log_at[ip] = now
        return True

    def _log_unknown(self, ip: str, port: int, transport: str) -> None:
        if not self._log_due(ip):
            return
        logger.warning(
            "syslog: mensagem de fonte DESCONHECIDA %s → :%d/%s descartada — cadastre a fonte "
            "(CIDR) na integração para aceitar", ip, port, transport,
            extra={"event": "syslog.unknown_source", "peer": ip, "port": port, "transport": transport},
        )


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, receiver: Receiver, port: int) -> None:
        self.receiver, self.port = receiver, port

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        self.receiver.handle_datagram(data, peer_ip=addr[0], port=self.port)


async def _serve_stream(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, receiver: Receiver, port: int, transport: str
) -> None:
    """Uma conexão TCP/TLS: separa as mensagens (:mod:`.framing`) e entrega cada uma."""
    peer_ip = str((writer.get_extra_info("peername") or ("?", 0))[0])
    tls = writer.get_extra_info("ssl_object") if transport == "tls" else None
    cert = fingerprint_of_der(tls.getpeercert(binary_form=True)) if tls else None
    framer = Framer(receiver.max_line)

    async def _deliver(messages: List[bytes], *, wait: bool = True) -> bool:
        """``False`` = a fonte foi removida ou trocou de certificado: encerra."""
        for body in messages:
            if wait:
                await receiver.wait_room()
            outcome = receiver.handle_line(
                body, peer_ip=peer_ip, port=port, transport=transport, cert_sha256=cert
            )
            if outcome == "unknown_source":
                return False
        return True

    try:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(_READ_BYTES), framer.wait_s)
            except asyncio.TimeoutError:
                if not await _deliver(framer.flush()):
                    break
                continue
            if not data:
                break  # EOF
            alive = await _deliver(framer.feed(data))
            await asyncio.sleep(0)  # leitura com buffer cheio não cede a vez sozinha
            if not alive:
                break
    except (OSError, ssl.SSLError):
        pass  # a conexão caiu; o que chegou é entregue abaixo
    finally:
        await _deliver(framer.flush(), wait=False)  # já lido: não há como devolver
        for _ in range(framer.truncated):
            receiver._bump("truncated")
        try:
            writer.close()
        except Exception:  # noqa: BLE001
            pass


# ── TLS ────────────────────────────────────────────────────────────────────

class TlsContexts:
    """Contexto TLS por conjunto de certificados aceitos.

    O IP é conhecido antes do handshake, então só as fontes daquele endereço decidem
    o que é exigido: cadastrar certificado para um cliente não muda nada para os
    outros. A data dos arquivos entra na chave: certificado renovado vale na próxima
    conexão, sem reiniciar."""

    def __init__(self) -> None:
        self._cache: Dict[Tuple[Any, ...], ssl.SSLContext] = {}

    def get(self, client_certs: Tuple[str, ...]) -> Optional[ssl.SSLContext]:
        files = (settings.SYSLOG_TLS_CERT, settings.SYSLOG_TLS_KEY, settings.SYSLOG_TLS_CA)
        if not files[0] or not files[1]:
            return None
        key = (client_certs, tuple(os.stat(f).st_mtime_ns if f else 0 for f in files))
        ctx = self._cache.get(key)
        if ctx is None:
            ctx = self._build(client_certs)
            if len(self._cache) >= 256:
                self._cache.clear()
            self._cache[key] = ctx
        return ctx

    @staticmethod
    def _build(client_certs: Tuple[str, ...]) -> ssl.SSLContext:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(settings.SYSLOG_TLS_CERT, settings.SYSLOG_TLS_KEY)
        if settings.SYSLOG_TLS_CA:
            # mTLS: só quem apresenta certificado assinado pela CA fala com a porta.
            ctx.load_verify_locations(settings.SYSLOG_TLS_CA)
            ctx.verify_mode = ssl.CERT_REQUIRED
        if client_certs:
            # O certificado cadastrado é a própria âncora (o do Kaspersky é autoassinado).
            ctx.load_verify_locations(cadata="\n".join(client_certs))
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
            # Sem retomada de sessão: ela pularia a verificação de um certificado retirado.
            ctx.options |= ssl.OP_NO_TICKET
            ctx.num_tickets = 0
        return ctx


# ── escuta TCP/TLS ─────────────────────────────────────────────────────────

_READ_BYTES = 64 * 1024


class StreamListener:
    """Porta TCP ou TLS com admissão ANTES do handshake.

    ``asyncio.start_server`` só avisa depois do TLS pronto: qualquer IP da internet
    prenderia conexões e CPU. Aqui o ``accept`` é nosso, e IP sem fonte ou acima do
    limite é fechado na hora."""

    def __init__(
        self, receiver: Receiver, port: int, transport: str, *,
        max_total: int, max_per_ip: int, handshake_s: float = 10.0,
    ) -> None:
        self.receiver, self.port, self.transport = receiver, port, transport
        self.max_total, self.max_per_ip, self.handshake_s = max_total, max_per_ip, handshake_s
        self.open: Dict[str, int] = {}
        self._tasks: Set[asyncio.Task] = set()
        self._transports: Set[asyncio.BaseTransport] = set()
        self._tls = TlsContexts()
        self._sock: Optional[socket.socket] = None
        self._accept: Optional[asyncio.Task] = None
        self._limit_log_at = 0.0

    def start(self, bind: str, *, reuse_port: bool = False) -> None:
        if self.transport == "tls":
            self._tls.get(())  # certificado ilegível derruba o boot, não a primeira conexão
        family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        sock = socket.create_server((bind, self.port), family=family, backlog=256, reuse_port=reuse_port)
        sock.setblocking(False)
        self._sock = sock
        self._accept = asyncio.create_task(self._accept_loop(sock))

    @property
    def accept_task(self) -> asyncio.Task:
        assert self._accept is not None
        return self._accept

    @property
    def bound_port(self) -> int:
        assert self._sock is not None
        return int(self._sock.getsockname()[1])

    async def _accept_loop(self, sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                conn, addr = await loop.sock_accept(sock)
            except OSError as exc:
                if exc.errno not in (errno.ECONNABORTED, errno.EPROTO):
                    logger.warning("syslog: accept falhou em :%d (%s)", self.port, exc)
                    await asyncio.sleep(1)  # sem descritores: insistir só queima CPU
                continue
            await asyncio.sleep(0)  # com fila cheia o accept não espera: ceder a vez aos outros
            if not self._admit(addr[0]):
                conn.close()
                continue
            self.open[addr[0]] = self.open.get(addr[0], 0) + 1
            task = asyncio.create_task(self._serve(conn, addr[0]))
            self._tasks.add(task)
            # No callback, e não num ``finally``: a tarefa pode ser cancelada antes de começar.
            task.add_done_callback(lambda t, ip=addr[0]: self._release(t, ip))

    def _release(self, task: asyncio.Task, ip: str) -> None:
        self._tasks.discard(task)
        left = self.open.get(ip, 1) - 1
        if left > 0:
            self.open[ip] = left
        else:
            self.open.pop(ip, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error("syslog: erro ao atender %s", ip, exc_info=task.exception())

    def _admit(self, ip: str) -> bool:
        if not self.receiver.sources.candidates(ip, self.port, self.transport):
            self.receiver.reject_unknown(ip, self.port, self.transport)
            return False
        if len(self._tasks) >= self.max_total or self.open.get(ip, 0) >= self.max_per_ip:
            self.receiver.reject("connection_limit", self.transport)
            now = time.monotonic()
            if now - self._limit_log_at >= 60:
                self._limit_log_at = now
                logger.warning(
                    "syslog: limite de conexões em :%d/%s (total %d de %d; %s com %d de %d)",
                    self.port, self.transport, len(self._tasks), self.max_total,
                    ip, self.open.get(ip, 0), self.max_per_ip, extra={"event": "syslog.connection_limit"},
                )
            return False
        return True

    async def _serve(self, conn: socket.socket, ip: str) -> None:
        loop = asyncio.get_running_loop()
        _keepalive(conn)
        tls: Dict[str, Any] = {}
        if self.transport == "tls":
            found = self.receiver.sources.candidates(ip, self.port, self.transport)
            certs = tuple(e.client_cert_pem for e in found if e.client_cert_pem)
            try:
                tls = {"ssl": self._tls.get(certs), "ssl_handshake_timeout": self.handshake_s}
            except (OSError, ssl.SSLError):
                logger.exception("syslog: certificado do servidor ilegível; conexão recusada")
                self.receiver.reject("tls_failed", self.transport)
                conn.close()
                return
        reader = asyncio.StreamReader(limit=_READ_BYTES)
        protocol = asyncio.StreamReaderProtocol(reader)
        try:
            transport, _ = await loop.connect_accepted_socket(lambda: protocol, conn, **tls)
        except (OSError, ssl.SSLError, asyncio.TimeoutError) as exc:
            conn.close()
            self.receiver.reject("tls_failed", self.transport)
            self.receiver.log_tls_failure(ip, self.port, exc)
            return
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        self._transports.add(transport)
        try:
            await _serve_stream(reader, writer, receiver=self.receiver, port=self.port, transport=self.transport)
        finally:
            self._transports.discard(transport)

    async def close(self) -> None:
        """Para de aceitar e encerra as conexões; cada uma entrega o que montava.

        Pelo transporte, e não por cancelamento: a conexão pode estar no meio de uma
        gravação, e no Python 3.11 o ``wait_for`` pode engolir o cancelamento."""
        if self._accept is not None:
            self._accept.cancel()
            await asyncio.wait([self._accept], timeout=1)
        if self._sock is not None:
            self._sock.close()
        for transport in list(self._transports):
            transport.abort()
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=5)
        for task in list(self._tasks):  # handshake pela metade ou broker que não responde
            task.cancel()
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=5)


def _keepalive(conn: socket.socket) -> None:
    """Derruba em ~2 min a conexão cujo outro lado sumiu. Não há corte por ociosidade:
    fonte quieta é normal, e fechar faria o remetente perder a próxima mensagem."""
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        if hasattr(socket, name):
            conn.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)

async def _refresh_sources(receiver: Receiver, stop: asyncio.Event, interval_s: float) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            pass
        if stop.is_set():
            break
        try:
            table = await asyncio.to_thread(load_source_table)
            if table.ambiguous() != receiver.sources.ambiguous():
                table.log_ambiguous()
            receiver.sources = table
        except Exception:  # noqa: BLE001 — banco fora: mantém a tabela anterior
            logger.warning("syslog: falha ao recarregar fontes — mantendo as %d atuais", len(receiver.sources), exc_info=True)


def _listener(receiver: Receiver, port: int, transport: str, workers: int = 1) -> StreamListener:
    return StreamListener(
        receiver, port, transport,
        max_total=max(1, settings.SYSLOG_MAX_CONNECTIONS // workers),
        max_per_ip=settings.SYSLOG_MAX_CONNECTIONS_PER_IP,
    )


# ── socket UDP e descarte do kernel ────────────────────────────────────────

def udp_socket(bind: str, port: int, rcvbuf: int, *, reuse_port: bool = False) -> socket.socket:
    """Socket UDP com o buffer de recepção pedido. O kernel limita por
    ``net.core.rmem_max`` sem avisar, então o valor EFETIVO é lido de volta."""
    sock = socket.socket(socket.AF_INET6 if ":" in bind else socket.AF_INET, socket.SOCK_DGRAM)
    if reuse_port:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    if rcvbuf > 0:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        except OSError:  # BSD recusa em vez de limitar
            pass
    effective = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    if sys.platform.startswith("linux"):
        effective //= 2  # o Linux devolve o dobro (contabilidade interna)
    logger.info("syslog: buffer de recepção UDP efetivo: %d bytes", effective)
    if effective < rcvbuf:
        logger.warning(
            "syslog: buffer UDP ficou em %d bytes, pedido %d; suba net.core.rmem_max no HOST "
            "ou rajadas serão descartadas pelo kernel", effective, rcvbuf,
            extra={"event": "syslog.rcvbuf_capped"},
        )
    sock.bind((bind, port))
    sock.setblocking(False)
    return sock


def kernel_udp_drops(inode: int, paths: Tuple[str, ...] = ("/proc/net/udp", "/proc/net/udp6")) -> int:
    """Datagramas que o kernel descartou NESTE socket (coluna ``drops``). 0 onde
    não há ``/proc``."""
    for path in paths:
        try:
            with open(path, encoding="ascii") as fh:
                next(fh, None)
                for line in fh:
                    fields = line.split()
                    if len(fields) > 12 and fields[9] == str(inode):
                        return int(fields[-1])
        except OSError:
            continue
    return 0


def open_spool(index: int, workers: int) -> Optional[Spool]:
    """``None`` = só memória (desligado, ou diretório sem permissão)."""
    if not settings.SYSLOG_SPOOL_DIR or settings.SYSLOG_SPOOL_MAX_BYTES <= 0:
        logger.warning("syslog: spool em disco desligado; broker fora perde o que passar da fila em memória")
        return None
    base = Path(settings.SYSLOG_SPOOL_DIR)
    try:
        if index == 0:
            adopt_orphans(base, workers)
        spool = Spool(base / f"w{index}", settings.SYSLOG_SPOOL_MAX_BYTES // workers)
    except OSError as exc:
        logger.warning(
            "syslog: spool indisponível em %s (%s); seguindo SÓ EM MEMÓRIA: broker fora perde o "
            "que passar da fila", base, exc, extra={"event": "syslog.spool_unavailable"},
        )
        return None
    logger.info("syslog: spool em %s (teto %d bytes); %d evento(s) pendentes",
                spool.directory, spool.max_bytes, spool.records)
    return spool


def _port(kind: str) -> int:
    """Porta em que escutar; 0 = listener desligado."""
    if getattr(settings, f"SYSLOG_{kind}_HOST_PORT") == 0:
        return 0
    return int(getattr(settings, f"SYSLOG_{kind}_PORT") or 0)


_HEARTBEAT_FILE = "/tmp/syslog-heartbeat"


def _touch(path: str) -> None:
    try:
        with open(path, "w"):
            pass
    except OSError:
        logger.warning("syslog: não consegui gravar o heartbeat", exc_info=True)


async def _heartbeat(
    tasks: List[asyncio.Task], receiver: Receiver, path: str, every_s: float = 10.0
) -> None:
    """Prova de vida lida pelo healthcheck. Para de bater se o laço travar ou se uma
    das tarefas do receptor morrer: sem ela o processo segue de pé sem receber ou sem
    gravar."""
    while True:
        dead = next((t for t in tasks if t.done()), None)
        if dead is not None:
            exc = None if dead.cancelled() else dead.exception()
            logger.critical("syslog: tarefa interna morreu; o healthcheck vai reiniciar o receptor", exc_info=exc)
            return
        _touch(path)
        receiver.publish_gauges()
        await asyncio.sleep(every_s)


async def _amain(index: int = 0, workers: int = 1) -> None:
    from ..collectors import registry

    try:
        sources = await asyncio.to_thread(load_source_table)
    except Exception:  # noqa: BLE001
        logger.error("syslog: não consegui ler as fontes no boot — subindo sem nenhuma (tudo será unknown_source até o banco voltar)", exc_info=True)
        sources = SourceTable([])
    receiver = Receiver(
        sources=sources, registry_has=registry.has,
        batch_max=settings.SYSLOG_BATCH_MAX, flush_ms=settings.SYSLOG_FLUSH_MS, max_line=settings.SYSLOG_MAX_LINE_BYTES,
        queue_max_bytes=settings.SYSLOG_QUEUE_MAX_BYTES // workers,
        queue_max_events=settings.SYSLOG_QUEUE_MAX_EVENTS // workers,
        spool=open_spool(index, workers),
    )
    for reason in _DROP_REASONS:  # série nasce em zero: ``increase()`` vê a 1ª perda
        _count_dropped(reason, 0)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover — Windows
            pass

    udp: Optional[asyncio.BaseTransport] = None
    listeners: List[StreamListener] = []
    bind = settings.SYSLOG_BIND
    udp_port, tcp_port, tls_port = _port("UDP"), _port("TCP"), _port("TLS")
    if udp_port:
        sock = udp_socket(bind, udp_port, settings.SYSLOG_UDP_RCVBUF_BYTES, reuse_port=workers > 1)
        receiver.udp_inode = os.fstat(sock.fileno()).st_ino
        udp, _ = await loop.create_datagram_endpoint(lambda: _UdpProtocol(receiver, udp_port), sock=sock)
        logger.info("syslog: UDP em %s:%d", bind, udp_port)
    if tcp_port:
        listeners.append(_listener(receiver, tcp_port, "tcp", workers))
        logger.info("syslog: TCP em %s:%d", bind, tcp_port)
    if tls_port and settings.SYSLOG_TLS_CERT and settings.SYSLOG_TLS_KEY:
        listeners.append(_listener(receiver, tls_port, "tls", workers))
        logger.info("syslog: TLS em %s:%d (mTLS=%s)", bind, tls_port, bool(settings.SYSLOG_TLS_CA))
    elif tls_port:
        logger.info("syslog: sem SYSLOG_TLS_CERT/KEY — porta TLS NÃO aberta")
    for item in listeners:
        item.start(bind, reuse_port=workers > 1)
    sources.log_ambiguous()
    logger.info("syslog: %d fonte(s) cadastrada(s); recarga a cada %ss", len(sources), settings.SYSLOG_SOURCE_REFRESH_S)

    tasks = [
        asyncio.create_task(receiver.run_flusher(stop)),
        asyncio.create_task(_refresh_sources(receiver, stop, settings.SYSLOG_SOURCE_REFRESH_S)),
    ]
    beat_path = _HEARTBEAT_FILE if workers == 1 else f"{_HEARTBEAT_FILE}-{index}"
    heartbeat = asyncio.create_task(
        _heartbeat([*tasks, *(i.accept_task for i in listeners)], receiver, beat_path)
    )
    await stop.wait()
    heartbeat.cancel()
    logger.info("syslog: encerrando — drenando %d evento(s) em memória", receiver.pending())
    receiver.publish_gauges()
    if udp is not None:
        udp.close()
    for item in listeners:
        await item.close()
    await asyncio.gather(*tasks, return_exceptions=True)
    await receiver.drain()  # o que as conexões entregaram ao fechar
    if receiver.spool is not None:
        receiver.spool.close()


def _init_observability() -> None:
    import importlib

    for label, mod, fn in (("tracing", "tracing", "init_tracing"), ("metrics", "otel_metrics", "init_metrics"), ("logs", "otel_logs", "init_logs")):
        try:
            getattr(importlib.import_module(f"..collectors.{mod}", __package__), fn)()
        except Exception:  # pragma: no cover
            logger.warning("syslog: init OTel %s falhou (segue sem)", label, exc_info=True)


def _run_worker(index: int, workers: int) -> None:
    logging.basicConfig(level=logging.INFO)
    _init_observability()
    logger.info("syslog: iniciando receptor")
    try:
        asyncio.run(_amain(index, workers))
    finally:
        # Filho do ``multiprocessing`` sai por ``os._exit``: sem isto o último
        # intervalo de métricas (as perdas do encerramento) não é exportado.
        from ..collectors import otel_common

        otel_common.flush_and_shutdown()


def _supervise(workers: int) -> None:
    """Sobe um processo por fatia e encerra todos juntos. Um filho que morre
    derruba o conjunto: a política de restart sobe tudo de novo, e o spool fica."""
    ctx = multiprocessing.get_context("spawn")  # sem herdar laço, threads ou conexões
    stopping: List[int] = []

    def _stop(num: int, _frame: object) -> None:
        stopping.append(num)

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _stop)
    beats = [Path(f"{_HEARTBEAT_FILE}-{i}") for i in range(workers)]
    for beat in beats:
        beat.unlink(missing_ok=True)
    children = [ctx.Process(target=_run_worker, args=(i, workers)) for i in range(workers)]
    for child in children:
        child.start()
    while not stopping and all(c.is_alive() for c in children):
        time.sleep(1)
        # O healthcheck lê um arquivo só: bate apenas com TODOS os filhos vivos.
        if all(b.exists() and time.time() - b.stat().st_mtime < 30 for b in beats):
            _touch(_HEARTBEAT_FILE)
    for child in children:
        if child.is_alive():
            child.terminate()
    deadline = time.monotonic() + 25
    for child in children:
        child.join(max(0.0, deadline - time.monotonic()))
        if child.is_alive():
            child.kill()
    if not stopping:
        logger.critical("syslog: um processo do receptor morreu; encerrando todos")
        sys.exit(1)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    workers = max(1, settings.SYSLOG_WORKERS)
    if workers > 1:
        _supervise(workers)
    else:
        _run_worker(0, 1)


if __name__ == "__main__":  # pragma: no cover
    main()
