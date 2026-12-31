"""Receptor syslog: UDP/TCP/TLS → parse → classifica → tópico raw.

Processo próprio (``python -c "from app.syslog.server import main; main()"``),
como o dispatcher Kafka: não é worker Celery nem parte da API. O que ele sabe:

* **Quem é a fonte** — pela tabela ``syslog_sources`` (recarregada a cada
  ``SYSLOG_SOURCE_REFRESH_S``): o par (IP de origem ∈ CIDR, porta de escuta)
  resolve a integração, o mais específico vence. Fonte desconhecida é
  DESCARTADA e contada (``collector_syslog_received_total{outcome="unknown_source"}``)
  — porta 514 aberta recebe lixo da rede inteira, e aceitar tudo seria um
  buffer envenenado sem dono. Em TCP/TLS o IP desconhecido é recusado já no
  ``accept``, antes de gastar um handshake.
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

Lotes: eventos acumulam por (integração, stream) e vão ao raw a cada
``SYSLOG_FLUSH_MS`` ou ``SYSLOG_BATCH_MAX`` — um produce por lote, não por
linha. Broker fora: o lote fica em memória (com teto) e é re-tentado no próximo
tick. SIGTERM drena o que está em memória antes de sair.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import ipaddress
import json
import logging
import os
import signal
import socket
import ssl
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from ..collectors.classify import Classifier, compile_classifier
from ..core.config import settings
from .certs import fingerprint_of_der, load_client_cert
from .framing import Framer
from .parser import parse_syslog_line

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
    """Lê ``syslog_sources`` habilitadas com a integração ativa. SÍNCRONO — o
    servidor chama via ``to_thread``. Falha de banco ⇒ levanta; o chamador
    mantém a tabela anterior."""
    from ..db import database, models

    entries: List[_SourceEntry] = []
    with database.SessionLocal() as db:
        rows = (
            db.query(models.SyslogSource, models.Integration)
            .join(models.Integration, models.Integration.id == models.SyslogSource.integration_id)
            .filter(models.SyslogSource.enabled.is_(True), models.Integration.is_active.is_(True))
            .all()
        )
        for src, integ in rows:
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


def _count_ingest(platform: str, stream: str, accepted: int) -> None:
    try:
        from ..collectors import metrics

        if accepted:
            metrics.INGEST_ACCEPTED.labels(vendor=platform, stream=stream).inc(accepted)
    except Exception:  # noqa: BLE001
        pass


# ── receptor ───────────────────────────────────────────────────────────────

def stamp_event(event: Dict[str, Any], stream: str, *, transport: str, peer: str) -> Dict[str, Any]:
    """Mesmo carimbo do ``POST /api/ingest`` (id estável por CONTEÚDO, antes dos
    metadados voláteis) + de onde veio."""
    digest = hashlib.sha256(
        json.dumps(event, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    from ..collectors.base import utcnow_iso

    event["_ingest"] = {"id": digest, "received_at": utcnow_iso(), "stream": stream, "transport": transport, "peer": peer}
    return event


class Receiver:
    """Estado compartilhado pelos protocolos: tabela de fontes, filas por
    (integração, stream) e o flusher."""

    def __init__(self, *, sources: SourceTable, registry_has, batch_max: int, flush_ms: int, max_line: int) -> None:
        self.sources = sources
        self._registry_has = registry_has
        self.batch_max = batch_max
        self.flush_s = flush_ms / 1000.0
        self.max_line = max_line
        self._queues: Dict[Tuple[int, str, str], List[Dict[str, Any]]] = {}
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
        event = parse_syslog_line(raw, tz=match.timezone)
        stream = match.classifier.classify(event)
        if not stream or not self._registry_has(match.platform, stream):
            self._bump("unclassified"); _count(transport, "unclassified")
            return "unclassified"
        stamp_event(event, stream, transport=transport, peer=peer_ip)
        key = (match.integration_id, stream, match.platform)
        q = self._queues.setdefault(key, [])
        q.append(event)
        self._bump("accepted"); _count(transport, "accepted")
        return "accepted"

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
        return sum(len(q) for q in self._queues.values())

    async def flush(self) -> int:
        """Grava tudo que está nas filas no tópico raw, um produce por
        (integração, stream), esperando o ack (ADR-0018 Onda 2)."""
        if not self._queues:
            return 0
        from ..collectors.dataplane.raw import produce_raw_async

        queues, self._queues = self._queues, {}
        total = 0
        while queues:
            key = (integration_id, stream, platform) = next(iter(queues))
            events = queues.pop(key)
            try:
                accepted = await produce_raw_async(integration_id, stream, events)
            except Exception:  # noqa: BLE001 — broker fora: devolve para a fila, tenta no próximo tick
                logger.warning("syslog: falha ao gravar no raw integration_id=%s stream=%s — %d evento(s) retidos",
                               integration_id, stream, len(events), exc_info=True)
                self._retain(key, events)
                continue
            except BaseException:  # cancelado no meio: nada do que saiu da fila pode sumir
                for k, pending in ((key, events), *queues.items()):
                    self._retain(k, pending)
                raise
            total += accepted
            _count_ingest(platform, stream, accepted)
        return total

    def _retain(self, key: Tuple[int, str, str], events: List[Dict[str, Any]]) -> None:
        """Devolve eventos não gravados à fila em memória. Teto de retenção: não
        vira OOM se o broker ficar fora por horas — o excedente mais antigo é
        descartado e CONTADO (syslog não tem ack para devolver)."""
        q = self._queues.setdefault(key, [])
        q[:0] = events
        if len(q) > self.batch_max * 20:
            dropped_mem = len(q) - self.batch_max * 20
            del q[: dropped_mem]
            self._bump("dropped_memory"); _count("any", "dropped_memory", dropped_mem)

    async def run_flusher(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.flush_s)
            except asyncio.TimeoutError:
                pass
            if self.pending():
                await self.flush()
        await self.flush()

    def maybe_flush_soon(self) -> bool:
        return self.pending() >= self.batch_max

    # ── util ──
    def _bump(self, k: str) -> None:
        self.stats[k] = self.stats.get(k, 0) + 1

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

    def _deliver(messages: List[bytes]) -> bool:
        """``False`` = a fonte foi removida ou trocou de certificado: encerra."""
        for body in messages:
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
                if not _deliver(framer.flush()):
                    break
                continue
            if not data:
                break  # EOF
            alive = _deliver(framer.feed(data))
            if receiver.maybe_flush_soon():
                await receiver.flush()
            if not alive:
                break
    except (OSError, ssl.SSLError):
        pass  # a conexão caiu; o que chegou é entregue abaixo
    finally:
        _deliver(framer.flush())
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

    def start(self, bind: str) -> None:
        if self.transport == "tls":
            self._tls.get(())  # certificado ilegível derruba o boot, não a primeira conexão
        family = socket.AF_INET6 if ":" in bind else socket.AF_INET
        sock = socket.create_server((bind, self.port), family=family, backlog=256)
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


def _listener(receiver: Receiver, port: int, transport: str) -> StreamListener:
    return StreamListener(
        receiver, port, transport,
        max_total=settings.SYSLOG_MAX_CONNECTIONS, max_per_ip=settings.SYSLOG_MAX_CONNECTIONS_PER_IP,
    )


def _port(kind: str) -> int:
    """Porta em que escutar; 0 = listener desligado."""
    if getattr(settings, f"SYSLOG_{kind}_HOST_PORT") == 0:
        return 0
    return int(getattr(settings, f"SYSLOG_{kind}_PORT") or 0)


_HEARTBEAT_FILE = "/tmp/syslog-heartbeat"


async def _heartbeat(tasks: List[asyncio.Task], every_s: float = 10.0) -> None:
    """Prova de vida lida pelo healthcheck. Para de bater se o laço travar ou se uma
    das tarefas do receptor morrer: sem ela o processo segue de pé sem receber ou sem
    gravar."""
    while True:
        dead = next((t for t in tasks if t.done()), None)
        if dead is not None:
            exc = None if dead.cancelled() else dead.exception()
            logger.critical("syslog: tarefa interna morreu; o healthcheck vai reiniciar o receptor", exc_info=exc)
            return
        try:
            with open(_HEARTBEAT_FILE, "w"):
                pass
        except OSError:
            logger.warning("syslog: não consegui gravar o heartbeat", exc_info=True)
        await asyncio.sleep(every_s)


async def _amain() -> None:
    from ..collectors import registry

    try:
        sources = await asyncio.to_thread(load_source_table)
    except Exception:  # noqa: BLE001
        logger.error("syslog: não consegui ler as fontes no boot — subindo sem nenhuma (tudo será unknown_source até o banco voltar)", exc_info=True)
        sources = SourceTable([])
    receiver = Receiver(
        sources=sources, registry_has=registry.has,
        batch_max=settings.SYSLOG_BATCH_MAX, flush_ms=settings.SYSLOG_FLUSH_MS, max_line=settings.SYSLOG_MAX_LINE_BYTES,
    )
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
        udp, _ = await loop.create_datagram_endpoint(
            lambda: _UdpProtocol(receiver, udp_port), local_addr=(bind, udp_port),
        )
        logger.info("syslog: UDP em %s:%d", bind, udp_port)
    if tcp_port:
        listeners.append(_listener(receiver, tcp_port, "tcp"))
        logger.info("syslog: TCP em %s:%d", bind, tcp_port)
    if tls_port and settings.SYSLOG_TLS_CERT and settings.SYSLOG_TLS_KEY:
        listeners.append(_listener(receiver, tls_port, "tls"))
        logger.info("syslog: TLS em %s:%d (mTLS=%s)", bind, tls_port, bool(settings.SYSLOG_TLS_CA))
    elif tls_port:
        logger.info("syslog: sem SYSLOG_TLS_CERT/KEY — porta TLS NÃO aberta")
    for item in listeners:
        item.start(bind)
    sources.log_ambiguous()
    logger.info("syslog: %d fonte(s) cadastrada(s); recarga a cada %ss", len(sources), settings.SYSLOG_SOURCE_REFRESH_S)

    tasks = [
        asyncio.create_task(receiver.run_flusher(stop)),
        asyncio.create_task(_refresh_sources(receiver, stop, settings.SYSLOG_SOURCE_REFRESH_S)),
    ]
    heartbeat = asyncio.create_task(_heartbeat([*tasks, *(i.accept_task for i in listeners)]))
    await stop.wait()
    heartbeat.cancel()
    logger.info("syslog: encerrando — drenando %d evento(s) em memória", receiver.pending())
    if udp is not None:
        udp.close()
    for item in listeners:
        await item.close()
    await asyncio.gather(*tasks, return_exceptions=True)
    await receiver.flush()  # o que as conexões entregaram ao fechar


def _init_observability() -> None:
    import importlib

    for label, mod, fn in (("tracing", "tracing", "init_tracing"), ("metrics", "otel_metrics", "init_metrics"), ("logs", "otel_logs", "init_logs")):
        try:
            getattr(importlib.import_module(f"..collectors.{mod}", __package__), fn)()
        except Exception:  # pragma: no cover
            logger.warning("syslog: init OTel %s falhou (segue sem)", label, exc_info=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    _init_observability()
    logger.info("syslog: iniciando receptor")
    asyncio.run(_amain())


if __name__ == "__main__":  # pragma: no cover
    main()
