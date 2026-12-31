"""Transporte de data-plane via Kafka/Redpanda.

Separa o TRANSPORTE de evento (data-plane durável) do control-plane (Celery+Redis:
scheduling, OAuth, breaker, rate-limit, observability — que PERMANECE no Celery). O
fan-out de roteamento PRODUZ cada sub-lote (por destino) num tópico único
``<prefix>.deliver`` (N partições; cada destino num conjunto fixo de
sub-shards, ver ``KAFKA_DELIVER_SHARDS_PER_DEST``). Evita o anti-pattern "1 tópico por
destino" (cardinalidade explode com N tenants × M destinos). Um role ``dispatcher``
CONSOME o tópico e chama o despacho existente (``dispatch_batch_to_destination`` —
breaker/chunk/retry/DLQ reusados, sem reescrita).

**Producer (singleton em loop-thread).** O fan-out (``_enqueue_routed``) é SÍNCRONO
e é chamado tanto de contexto async (poller) quanto sync (backfill/scheduler/tasks).
Um aiokafka producer roda num event-loop em **thread dedicada**; o ``produce`` de
qualquer contexto é submetido via ``run_coroutine_threadsafe`` e aguarda o ack.
Isso dá um producer **persistente** (sem criar loop/conexão por ciclo) e
**context-agnostic**, com uma única lib Kafka (aiokafka) e sem C-extension.

**Semântica.** at-least-once + dedupe no destino por ``event_id``. Producer
idempotente (``enable_idempotence`` + ``acks=all``) evita duplicata na reentrega
dentro de uma sessão de producer. O consumer só commita o offset após o despacho
(transitório → reprocessa via ``seek``; terminal → já foi para a DLQ no dispatch).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import threading
import time
import zlib
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ...core.config import settings
from . import stall_watchdog

logger = logging.getLogger(__name__)

_ENVELOPE_VERSION = 1

#: Espera antes de reler um lote cuja gravação na DLQ falhou (Postgres fora).
#: O lote continua no tópico; reler cedo demais só martela o banco caído.
_DLQ_FAILURE_BACKOFF_S = 10.0

# ── Health files p/ probes do dispatcher (k8s) ────────────────────────────────
# O readiness aguarda READY (criado após consumer.start()); o liveness checa o
# mtime do HEARTBEAT (tocado a cada msg E pelo emissor de lag em background, p/
# que um dispatcher OCIOSO não seja morto). Best-effort: /tmp pode ser read-only.
_READY_FILE = "/tmp/dispatcher-ready"
_HEARTBEAT_FILE = "/tmp/dispatcher-heartbeat"


def _arm_stall_watchdog() -> None:
    stall_watchdog.arm(
        settings.DATAPLANE_STALL_WATCHDOG_SECONDS, settings.KAFKA_LAG_REFRESH_SECONDS
    )


def _touch_health(path: str) -> None:
    try:
        with open(path, "w") as fh:
            fh.write(str(time.time()))
    except Exception:  # pragma: no cover — probe é best-effort
        pass


# ── Topic + client config ─────────────────────────────────────────────────────

def deliver_spread(destination_id: str) -> Optional[Tuple[int, int]]:
    """``(base, shard)`` do lote no tópico de entrega (ADR-0018 Onda 4c), ou None
    com um shard só (partição pelo hash da chave, como antes).

    Com a chave ``destination_id`` pura, cada destino tinha UMA partição e,
    portanto, UM dispatcher: um destino grande não passava do que um processo
    entrega. Com ``KAFKA_DELIVER_SHARDS_PER_DEST`` shards, o lote vai a uma das
    partições consecutivas a partir da base do destino, e réplicas do
    dispatcher dividem o destino. A ordem por destino já não era garantida desde
    a entrega concorrente (Onda 4b)."""
    shards = int(settings.KAFKA_DELIVER_SHARDS_PER_DEST or 1)
    if shards <= 1:
        return None
    import random

    return (zlib.crc32(str(destination_id).encode("utf-8")), random.randrange(shards))


def deliver_topic() -> str:
    """Nome completo do tópico de entrega (``<prefix>.<deliver>``)."""
    return f"{settings.KAFKA_TOPIC_PREFIX}.{settings.KAFKA_DELIVER_TOPIC}"


def _ssl_context() -> Optional["ssl.SSLContext"]:
    """Contexto TLS do data-plane quando o protocolo usa SSL, senão ``None``.

    O aiokafka exige ``ssl_context`` para SSL/SASL_SSL e recusa o cliente sem ele
    — era o que impedia o data-plane de falar com broker gerenciado (ADR-0018
    Onda 1). ``KAFKA_SSL_CAFILE`` aponta a CA privada; vazio usa as CAs do
    sistema. ``KAFKA_SSL_VERIFY=false`` desliga a verificação (só laboratório)."""
    import ssl

    if "SSL" not in (settings.KAFKA_SECURITY_PROTOCOL or "").upper():
        return None
    ctx = ssl.create_default_context(cafile=settings.KAFKA_SSL_CAFILE or None)
    if not settings.KAFKA_SSL_VERIFY:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _deliver_topic_configs() -> Dict[str, str]:
    """Configs do tópico de entrega aplicadas na criação: ``min.insync.replicas``
    explícito, ou derivado do RF (RF ≥ 3 → 2; RF 2 → 1; RF 1 → nada)."""
    rf = int(settings.KAFKA_DELIVER_REPLICATION or 1)
    mir = settings.KAFKA_DELIVER_MIN_INSYNC_REPLICAS
    if mir is None:
        mir = 2 if rf >= 3 else (1 if rf == 2 else None)
    if not mir:
        return {}
    return {"min.insync.replicas": str(min(int(mir), rf))}


def _client_kwargs() -> Dict[str, Any]:
    """kwargs comuns de bootstrap/segurança para producer, consumer e admin."""
    kwargs: Dict[str, Any] = {
        "bootstrap_servers": settings.KAFKA_BOOTSTRAP_SERVERS,
        "security_protocol": settings.KAFKA_SECURITY_PROTOCOL,
    }
    ctx = _ssl_context()
    if ctx is not None:
        kwargs["ssl_context"] = ctx
    if settings.KAFKA_SASL_MECHANISM:
        kwargs.update(
            sasl_mechanism=settings.KAFKA_SASL_MECHANISM,
            sasl_plain_username=settings.KAFKA_SASL_USERNAME,
            sasl_plain_password=settings.KAFKA_SASL_PASSWORD,
        )
    return kwargs


async def _ensure_topic(
    name: str, partitions: int, replication: int, configs: Dict[str, str]
) -> None:
    """Cria ``name`` de forma IDEMPOTENTE. Se já existe, reconcilia retenção e
    tamanho de segmento (:func:`_reconcile_topic_configs`) — nunca partições.
    Falha não bloqueia o boot: o broker pode auto-criar, e o log diz para
    conferir as partições."""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.errors import TopicAlreadyExistsError

    admin = AIOKafkaAdminClient(**_client_kwargs())
    try:
        await admin.start()
        try:
            response = await admin.create_topics(
                [
                    NewTopic(
                        name,
                        num_partitions=partitions,
                        replication_factor=replication,
                        topic_configs=configs,
                    )
                ]
            )
        except TopicAlreadyExistsError:
            code = _TOPIC_ALREADY_EXISTS
        else:
            code = _create_topic_error(response, name)
        if code == _TOPIC_ALREADY_EXISTS:
            # Idempotente — já existe (aumentar partições exige repartição
            # manual). Retenção e tamanho de segmento acompanham o ambiente.
            await _reconcile_topic_configs(admin, name, configs)
        elif code:
            logger.warning(
                "data-plane: broker recusou criar o tópico %s (código %s) — segue; "
                "confira o tópico no broker", name, code,
            )
        else:
            logger.info(
                "data-plane: tópico %s garantido (partitions=%d rf=%d configs=%s)",
                name, partitions, replication, configs,
            )
    except Exception:  # pragma: no cover — não bloqueia o boot
        logger.warning(
            "data-plane: ensure-topic falhou p/ %s (segue) — confira partições no broker",
            name, exc_info=True,
        )
    finally:
        try:
            await admin.close()
        except Exception:  # pragma: no cover
            pass


async def _ensure_deliver_topic() -> None:
    """Cria o tópico de entrega com ``KAFKA_DELIVER_PARTITIONS`` partições, de
    forma IDEMPOTENTE. Sem isto o broker auto-cria com 1 partição (default
    Redpanda/MSK): o fan-out por key=destination_id colapsa numa partição, a ordem
    e o HoL-blocking limitado se perdem, e o KEDA fica preso em 1 réplica (o scaler
    Kafka não passa do nº de partições do group). Em MSK (auto-create OFF) o 1º
    produce falharia — aqui criamos explicitamente em todos os alvos de deploy.
    Retenção e tamanho de segmento vêm de ``topic_size_configs`` e são
    reconciliados quando o tópico já existe."""
    configs = dict(_deliver_topic_configs())
    configs.update(topic_size_configs("deliver"))
    await _ensure_topic(
        deliver_topic(),
        int(settings.KAFKA_DELIVER_PARTITIONS),
        int(settings.KAFKA_DELIVER_REPLICATION),
        configs,
    )


# ── Tamanho dos tópicos e reconciliação de tópico existente ──────────────────

#: Configs que o ensure-topic RECONCILIA num tópico que já existe. Só retenção e
#: tamanho de segmento: partições, réplicas e ``min.insync.replicas`` continuam
#: valendo só na criação (mudá-los num tópico vivo pode parar o ``acks=all``).
_RECONCILED_TOPIC_CONFIGS = ("retention.ms", "retention.bytes", "segment.bytes")

_SIZE_SETTINGS_PREFIX = {
    "raw": "KAFKA_RAW",
    "deliver": "KAFKA_DELIVER",
    "parked": "KAFKA_PARKED",
}

#: IncrementalAlterConfigs (API 44): tipo de recurso TOPIC e operação SET.
_CONFIG_RESOURCE_TOPIC = 2
_CONFIG_OP_SET = 0
#: ``TOPIC_ALREADY_EXISTS`` na resposta do CreateTopics.
_TOPIC_ALREADY_EXISTS = 36


def topic_size_configs(kind: str) -> Dict[str, str]:
    """``retention.ms``, ``retention.bytes`` e ``segment.bytes`` do tópico
    ``kind`` (``raw``, ``deliver`` ou ``parked``), lidos de ``config``.

    Valor 0 (ou negativo) = não define: o tópico fica com o default do broker.
    ``segment.bytes`` nunca sai menor que ``KAFKA_MAX_REQUEST_BYTES`` (segmento
    menor que o maior registro trocaria de arquivo a cada registro), e
    ``retention.bytes`` nunca menor que um segmento (a retenção só apaga
    segmento fechado: abaixo disso o teto não teria como valer)."""
    prefix = _SIZE_SETTINGS_PREFIX[kind]
    configs: Dict[str, str] = {}
    retention_ms = int(getattr(settings, prefix + "_RETENTION_MS", 0) or 0)
    if retention_ms > 0:
        configs["retention.ms"] = str(retention_ms)
    segment = int(getattr(settings, prefix + "_SEGMENT_BYTES", 0) or 0)
    if segment > 0:
        segment = max(segment, int(settings.KAFKA_MAX_REQUEST_BYTES))
        configs["segment.bytes"] = str(segment)
    retention_bytes = int(getattr(settings, prefix + "_RETENTION_BYTES", 0) or 0)
    if retention_bytes > 0:
        configs["retention.bytes"] = str(max(retention_bytes, segment))
    return configs


_incremental_alter_request_cls: Any = None


def _incremental_alter_configs_request() -> Any:
    """Classe da requisição IncrementalAlterConfigs v0 (KIP-339).

    O ``AIOKafkaAdminClient`` só traz o ``alter_configs`` legado, que SUBSTITUI
    o conjunto inteiro de configs dinâmicas do tópico: toda chave não enviada
    volta ao default do broker — apagaria um ajuste feito pelo operador. O
    incremental mexe só nas chaves enviadas. A v0 (não flexível) é a que Kafka
    ≥ 2.3 e Redpanda aceitam. Import tardio: o SDK é opcional neste módulo."""
    global _incremental_alter_request_cls
    if _incremental_alter_request_cls is not None:
        return _incremental_alter_request_cls
    from aiokafka.protocol.api import Request, Response
    from aiokafka.protocol.types import Array, Boolean, Int8, Int16, Int32, Schema, String

    class IncrementalAlterConfigsResponse_v0(Response):
        API_KEY = 44
        API_VERSION = 0
        SCHEMA = Schema(
            ("throttle_time_ms", Int32),
            (
                "responses",
                Array(
                    ("error_code", Int16),
                    ("error_message", String("utf-8")),
                    ("resource_type", Int8),
                    ("resource_name", String("utf-8")),
                ),
            ),
        )

    class IncrementalAlterConfigsRequest_v0(Request):
        API_KEY = 44
        API_VERSION = 0
        RESPONSE_TYPE = IncrementalAlterConfigsResponse_v0
        SCHEMA = Schema(
            (
                "resources",
                Array(
                    ("resource_type", Int8),
                    ("resource_name", String("utf-8")),
                    (
                        "configs",
                        Array(
                            ("name", String("utf-8")),
                            ("config_operation", Int8),
                            ("value", String("utf-8")),
                        ),
                    ),
                ),
            ),
            ("validate_only", Boolean),
        )

    _incremental_alter_request_cls = IncrementalAlterConfigsRequest_v0
    return _incremental_alter_request_cls


async def _incremental_alter_topic_configs(
    admin: Any, name: str, configs: Mapping[str, str]
) -> List[str]:
    """Aplica ``configs`` ao tópico ``name`` — SÓ essas chaves. Devolve as
    recusas do broker (vazio = aplicado). Levanta se o broker não fala a API ou
    não responde; quem chama trata."""
    req_cls = _incremental_alter_configs_request()
    # Levanta IncompatibleBrokerVersion se o broker não anuncia a API 44.
    admin._matching_api_version([req_cls])
    request = req_cls(
        resources=[
            (
                _CONFIG_RESOURCE_TOPIC,
                name,
                [(key, _CONFIG_OP_SET, str(value)) for key, value in sorted(configs.items())],
            )
        ],
        validate_only=False,
    )
    response = await admin._send_request(request)
    refused: List[str] = []
    for entry in response.responses:
        error_code, error_message, resource = entry[0], entry[1], entry[3]
        if error_code:
            refused.append(f"{resource}: {error_message or error_code}")
    return refused


async def _reconcile_topic_configs(admin: Any, name: str, configs: Mapping[str, str]) -> None:
    """Tópico que já existe: aplica a retenção e o tamanho de segmento do
    ambiente. Antes essas configs só valiam na criação.

    Best-effort como o resto do ensure: broker sem a API, sem permissão ou fora
    do ar vira aviso no log e o boot segue. Nunca toca partições nem réplicas."""
    if not settings.KAFKA_TOPIC_CONFIG_RECONCILE:
        return
    wanted = {k: str(v) for k, v in configs.items() if k in _RECONCILED_TOPIC_CONFIGS}
    if not wanted:
        return
    try:
        refused = await _incremental_alter_topic_configs(admin, name, wanted)
    except Exception:  # noqa: BLE001 — reconciliar nunca bloqueia o boot
        logger.warning(
            "data-plane: não reconciliei as configs do tópico %s (%s) — segue como "
            "está no broker", name, wanted, exc_info=True,
        )
        return
    if refused:
        logger.warning(
            "data-plane: broker recusou configs do tópico %s (%s): %s",
            name, wanted, "; ".join(refused),
        )
        return
    logger.info("data-plane: configs do tópico %s reconciliadas: %s", name, wanted)


def _create_topic_error(response: Any, name: str) -> int:
    """Código de erro do CreateTopics para ``name`` (0 = criado). O
    ``create_topics`` do aiokafka NÃO levanta quando o tópico já existe: o
    código vem em ``topic_errors`` da resposta."""
    try:
        for entry in getattr(response, "topic_errors", None) or ():
            if entry[0] == name:
                return int(entry[1])
    except (IndexError, TypeError, ValueError):
        pass
    return 0


# ── Codec do envelope de entrega ──────────────────────────────────────────────

def encode_delivery(
    destination_id: str,
    batch: List[Dict[str, Any]],
    trace_context: Optional[Mapping[str, str]] = None,
    *,
    ordered: bool = False,
) -> bytes:
    """Serializa ``{destination_id, batch, trace}`` para o valor da mensagem.

    ``ordered`` marca o lote de destino com entrega em ordem (Onda 4e); sem ele o
    envelope sai como antes."""
    envelope: Dict[str, Any] = {
        "v": _ENVELOPE_VERSION,
        "destination_id": destination_id,
        "batch": batch,
        "trace": dict(trace_context) if trace_context else {},
    }
    if ordered:
        envelope["ordered"] = True
    return json.dumps(envelope, separators=(",", ":"), default=str).encode("utf-8")


def decode_delivery(raw: bytes) -> Dict[str, Any]:
    """Desserializa o valor da mensagem. Levanta em payload inválido (vai ao log)."""
    return json.loads(raw)


def _compression_type() -> Optional[str]:
    """``KAFKA_COMPRESSION_TYPE`` normalizado p/ o aiokafka (``"none"`` → ``None``)."""
    ct = (settings.KAFKA_COMPRESSION_TYPE or "none").strip().lower()
    return None if ct in ("", "none") else ct


def _frames(
    destination_id: str,
    batch: List[Dict[str, Any]],
    trace_context: Optional[Mapping[str, str]],
    limit: int,
    ordered: bool = False,
) -> Iterator[tuple]:
    """``(sub_lote, valor)`` de cada registro de :func:`_frame_batch`.

    O sub-lote acompanha o valor porque quem produz precisa saber QUAIS eventos
    estão num registro recusado — para re-dividir, ou para mandar à DLQ só o
    evento que não cabe.
    """
    if not batch:
        return
    value = encode_delivery(destination_id, batch, trace_context, ordered=ordered)
    if len(value) <= limit or len(batch) == 1:
        yield batch, value
        return
    mid = len(batch) // 2
    yield from _frames(destination_id, batch[:mid], trace_context, limit, ordered)
    yield from _frames(destination_id, batch[mid:], trace_context, limit, ordered)


def _frame_batch(
    destination_id: str,
    batch: List[Dict[str, Any]],
    trace_context: Optional[Mapping[str, str]],
    limit: int,
) -> Iterator[bytes]:
    """Enquadra ``batch`` em uma ou mais mensagens, cada uma ≤ ``limit`` bytes (RAW).

    Split por bisseção até caber ou sobrar 1 evento — garante que NENHUM registro
    com 2+ eventos estoure o limite, eliminando o ``MessageSizeTooLargeError`` por
    lote grande. Um único evento que ainda exceda é emitido sozinho, e quem produz
    o desvia para a DLQ (ver ``_ProducerThread.produce``). A compressão NÃO o
    salva: o aiokafka mede ``key + value`` ANTES de comprimir
    (``AIOKafkaProducer._serialize``), então um evento acima do teto falha no
    cliente com qualquer ``KAFKA_COMPRESSION_TYPE``.
    """
    for _sub_batch, value in _frames(destination_id, batch, trace_context, limit):
        yield value


#: Folga sobre ``len(key) + len(value)`` na pré-checagem do teto. O aiokafka soma
#: o overhead de registro do formato legado (dezenas de bytes) antes de comparar
#: com ``max_request_size``; 512 cobre com sobra sem recusar evento que caberia.
_RECORD_OVERHEAD_SLACK = 512


def _exceeds_request_limit(value: bytes, key: bytes) -> bool:
    """True se o aiokafka vai recusar este registro no cliente, por tamanho."""
    return len(value) + len(key) + _RECORD_OVERHEAD_SLACK > settings.KAFKA_MAX_REQUEST_BYTES


def _is_message_too_large(exc: BaseException) -> bool:
    """True se o registro foi recusado por TAMANHO — no cliente (o check de
    ``max_request_size``) ou no broker (``max.message.bytes`` menor que o cliente).

    É permanente para aquele payload: retentar só repete a recusa. Anda pela cadeia
    de causas como :func:`_is_fatal_producer_error`; classifica por tipo E por nome
    porque os fakes de teste não importam o SDK.
    """
    try:
        from aiokafka.errors import (  # import tardio (SDK opcional)
            MessageSizeTooLargeError,
            RecordListTooLargeError,
            RecordTooLargeError,
        )

        too_large: tuple = (
            MessageSizeTooLargeError,
            RecordListTooLargeError,
            RecordTooLargeError,
        )
    except Exception:  # pragma: no cover — sem SDK, só o nome decide
        too_large = ()
    cur: Optional[BaseException] = exc
    for _ in range(6):  # guard anti-ciclo
        if cur is None:
            break
        if too_large and isinstance(cur, too_large):
            return True
        name = type(cur).__name__.lower()
        if any(k in name for k in ("messagesizetoolarge", "recordtoolarge", "recordlisttoolarge")):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


class OversizedEventDivertError(RuntimeError):
    """Um evento não cabe no tópico E a DLQ não conseguiu guardá-lo.

    Levantar é a escolha certa aqui: seguir em frente perderia o evento em
    silêncio. O ciclo de coleta reverte e tenta de novo, e na próxima vez a DLQ
    (banco) provavelmente já voltou.
    """


def _is_fatal_producer_error(exc: BaseException) -> bool:
    """True p/ erros que ENVENENAM o producer idempotente (a sequência quebra e todo
    send seguinte falha) — exige recriar o producer. Anda pela cadeia de causas pois
    o erro chega embrulhado (wait_for/run_coroutine_threadsafe)."""
    try:
        from aiokafka.errors import (  # import tardio (SDK opcional)
            DuplicateSequenceNumber,
            OutOfOrderSequenceNumber,
            ProducerFenced,
            UnknownProducerId,
        )

        fatal = (
            OutOfOrderSequenceNumber,
            ProducerFenced,
            UnknownProducerId,
            DuplicateSequenceNumber,
        )
    except Exception:  # pragma: no cover — sem SDK não há producer p/ envenenar
        return False
    cur: Optional[BaseException] = exc
    for _ in range(6):  # guard anti-ciclo
        if cur is None:
            break
        if isinstance(cur, fatal):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# ── Producer singleton (event-loop em thread dedicada) ────────────────────────

class _ProducerThread:
    """Mantém um aiokafka producer vivo num loop de fundo; aceita produce de
    qualquer contexto (sync/async) via ``run_coroutine_threadsafe``."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._producer: Any = None
        self._lock = threading.Lock()

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        loop.run_forever()

    async def _start_producer(self) -> Any:
        from aiokafka import AIOKafkaProducer

        # Garante o tópico com N partições ANTES do 1º produce — senão o broker
        # auto-cria com 1 partição (KEDA preso em 1 réplica + ordem/HoL quebrados).
        await _ensure_deliver_topic()
        producer = AIOKafkaProducer(
            **_client_kwargs(),
            enable_idempotence=True,
            acks="all",
            compression_type=_compression_type(),
            max_request_size=settings.KAFKA_MAX_REQUEST_BYTES,
            # Timeouts EXPLÍCITOS p/ falhar rápido em broker down/lento —
            # senão aiokafka usa ~40s default e o produce trava o hot-path de coleta.
            request_timeout_ms=settings.KAFKA_REQUEST_TIMEOUT_MS,
            metadata_max_age_ms=settings.KAFKA_METADATA_MAX_AGE_MS,
            value_serializer=None,  # já enviamos bytes
            key_serializer=None,
        )
        await producer.start()
        return producer

    async def _bounded_send(
        self,
        value: bytes,
        key: bytes,
        topic: Optional[str] = None,
        spread: Optional[Tuple[int, int]] = None,
    ) -> Any:
        """``send_and_wait`` com teto INTERNO (``asyncio.wait_for``) — garante que
        o cancelamento propague p/ a corrotina mesmo no wait cross-thread.

        ``spread=(base, shard)`` escolhe a partição EXPLICITAMENTE: a de índice
        ``(base + shard) % partições`` (ADR-0018 Onda 3f). Pelo hash da chave, os
        shards de um mesmo stream colidiam — 4 shards caíam em 3 de 8 partições,
        uma delas com metade do tráfego, e o stream não escalava além de ~2
        processors. Assim, shards distintos de um stream nunca dividem partição."""
        target = topic or deliver_topic()

        async def _send() -> Any:
            if spread is None:
                # Entrega (key=destination_id): partição pelo hash da chave, como sempre.
                return await self._producer.send_and_wait(target, value=value, key=key)
            parts = sorted(await self._producer.partitions_for(target))
            base, shard = spread
            return await self._producer.send_and_wait(
                target, value=value, key=key, partition=parts[(base + shard) % len(parts)]
            )

        return await asyncio.wait_for(_send(), timeout=settings.KAFKA_PRODUCE_WAIT_S)

    def run_in_loop(self, coro: Any, timeout: float) -> Any:
        """Roda ``coro`` no loop do producer e espera o resultado (sobe o producer
        se preciso). Usado para preparar outros tópicos no mesmo cliente."""
        self._ensure_started()
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    def _ensure_started(self) -> None:
        if self._producer is not None:
            return
        with self._lock:
            if self._producer is not None:
                return
            # Sobe a thread/loop de fundo apenas no PRIMEIRO start (ou se o loop
            # morreu). Numa RECRIAÇÃO pós-erro fatal, o loop segue vivo — só (re)cria
            # o producer nele; jamais uma 2ª thread.
            if self._loop is None or not self._loop.is_running():
                self._thread = threading.Thread(
                    target=self._run_loop, name="kafka-dataplane-producer", daemon=True
                )
                self._thread.start()
                deadline = time.monotonic() + 10.0
                while self._loop is None or not self._loop.is_running():
                    if time.monotonic() > deadline:
                        raise RuntimeError("kafka data-plane producer loop não iniciou")
                    time.sleep(0.005)
            fut = asyncio.run_coroutine_threadsafe(self._start_producer(), self._loop)
            self._producer = fut.result(timeout=30)
            logger.info(
                "data-plane: producer Kafka iniciado (bootstrap=%s topic=%s)",
                settings.KAFKA_BOOTSTRAP_SERVERS, deliver_topic(),
            )

    def _recreate_producer(self) -> None:
        """Descarta o producer ENVENENADO (após erro fatal de idempotência) p/ que o
        próximo ``_ensure_started`` crie um novo no MESMO loop. Self-healing: sem isto,
        um ``OutOfOrderSequenceNumber`` derrubava TODO produce até reiniciar o processo.
        """
        with self._lock:
            old = self._producer
            self._producer = None
        if old is not None and self._loop is not None and self._loop.is_running():
            try:
                fut = asyncio.run_coroutine_threadsafe(old.stop(), self._loop)
                fut.result(timeout=10)
            except Exception:  # pragma: no cover — best-effort: o objetivo é descartar
                logger.warning(
                    "data-plane: stop do producer envenenado falhou (ignorado)"
                )
        logger.warning(
            "data-plane: producer descartado após erro fatal de idempotência; "
            "será recriado no próximo produce (self-heal)"
        )

    def produce(
        self,
        destination_id: str,
        batch: List[Dict[str, Any]],
        trace_context: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Produz UM sub-lote ao tópico de entrega e BLOQUEIA até o ack (acks=all).

        Bloquear dá durabilidade (não perde o lote num crash pós-roteamento). O
        volume é por-destino-por-ciclo (não por evento), então o custo é aceitável.

        **Evento maior que o teto NÃO sobe como exceção.** Antes subia, e o ciclo de
        coleta revertia o cursor e soltava as claims: o ciclo seguinte buscava o
        MESMO evento, falhava no MESMO ponto, e o coletor ficava parado nele para
        sempre (incidente out/2026, ``MessageSizeTooLargeError`` de 1,16 MB contra o
        teto de 1 MiB). Agora esse evento vai para a DLQ do destino com
        ``error_kind="size"`` e o resto do lote segue. O dreno da DLQ despacha
        direto ao destino, sem passar pelo Kafka, então o evento continua
        entregável. Erro transitório (broker fora) continua subindo: aí reverter e
        tentar de novo é o comportamento certo.
        """
        self._ensure_started()
        key = destination_id.encode("utf-8")
        # Enquadramento por tamanho: divide o lote em N registros, cada um ≤ 90% do
        # teto (folga p/ framing) — nunca emite um registro com 2+ eventos acima de
        # KAFKA_MAX_REQUEST_BYTES (== limite do broker).
        limit = max(1, int(settings.KAFKA_MAX_REQUEST_BYTES * 0.9))
        oversized: List[Dict[str, Any]] = []
        # Destino com entrega em ordem (Onda 4e): uma partição só, a primeira
        # da faixa dele, e o envelope marcado para o dispatcher encadear.
        from .ordered import is_ordered

        ordered = is_ordered(destination_id)
        if ordered:
            spread: Optional[Tuple[int, int]] = (
                zlib.crc32(destination_id.encode("utf-8")), 0
            )
        else:
            spread = deliver_spread(destination_id)
        self._produce_framed(
            destination_id, batch, trace_context, key, limit, oversized,
            spread=spread, ordered=ordered,
        )
        if oversized:
            _divert_oversized_to_dlq(destination_id, oversized, trace_context)

    def _produce_framed(
        self,
        destination_id: str,
        batch: List[Dict[str, Any]],
        trace_context: Optional[Mapping[str, str]],
        key: bytes,
        limit: int,
        oversized: List[Dict[str, Any]],
        spread: Optional[Tuple[int, int]] = None,
        ordered: bool = False,
    ) -> None:
        """Produz ``batch`` em registros ≤ ``limit``; o que não cabe vai p/ ``oversized``.

        Duas recusas por tamanho são tratadas: a do CLIENTE (pré-checada, sem ida
        ao broker) e a do BROKER, quando o ``max.message.bytes`` dele é menor que o
        ``KAFKA_MAX_REQUEST_BYTES`` configurado aqui. Na do broker, um registro com
        2+ eventos é re-dividido com metade do tamanho que ele tinha; a recursão
        termina porque o limite cai pela metade a cada nível até sobrar 1 evento.
        """
        for sub_batch, value in _frames(destination_id, batch, trace_context, limit, ordered):
            if len(sub_batch) == 1 and _exceeds_request_limit(value, key):
                oversized.extend(sub_batch)
                continue
            try:
                if spread is None:
                    self._produce_value(destination_id, value, key)
                else:
                    self._produce_value(destination_id, value, key, spread=spread)
            except Exception as exc:
                if not _is_message_too_large(exc):
                    raise
                if len(sub_batch) == 1:
                    oversized.extend(sub_batch)
                    continue
                logger.warning(
                    "data-plane: broker recusou registro de %d bytes com %d eventos "
                    "(max.message.bytes do broker < KAFKA_MAX_REQUEST_BYTES=%d?) — "
                    "re-dividindo dest=%s",
                    len(value), len(sub_batch), settings.KAFKA_MAX_REQUEST_BYTES,
                    destination_id,
                )
                self._produce_framed(
                    destination_id, sub_batch, trace_context, key,
                    max(1, len(value) // 2), oversized, spread=spread, ordered=ordered,
                )

    def _produce_value(
        self,
        destination_id: str,
        value: bytes,
        key: bytes,
        topic: Optional[str] = None,
        spread: Optional[Tuple[int, int]] = None,
    ) -> None:
        """Envia UM registro já enquadrado e BLOQUEIA até o ack. Em erro FATAL de
        idempotência, recria o producer (self-heal) e propaga o erro p/ o caller."""
        # Telemetria: latência + outcome do produce. Métricas OTel são
        # thread-safe, então emitir da thread do loop é seguro. No-op se OTel off.
        from ..metrics import DATAPLANE_PRODUCED, DATAPLANE_PRODUCE_LATENCY

        _start = time.perf_counter()
        outcome = "ok"
        fut: Optional[concurrent.futures.Future] = None
        try:
            # Quem chega aqui sem passar por ``produce`` (o tópico raw) também precisa
            # recriar o producer descartado por erro fatal: sem isto, ingestão e coleta
            # falhavam em todo envio até o processo reiniciar.
            self._ensure_started()
            fut = asyncio.run_coroutine_threadsafe(
                self._bounded_send(value, key, topic, spread), self._loop
            )
            # +2s de folga sobre o teto INTERNO → o wait_for interno dispara
            # primeiro (cancela a send), e este result só colhe resultado/erro.
            fut.result(timeout=settings.KAFKA_PRODUCE_WAIT_S + 2)
        except Exception as exc:
            outcome = "error"
            # Cancela a corrotina órfã no loop-thread (senão segue rodando até o
            # delivery_timeout do aiokafka, vazando in-flight no broker down).
            if fut is not None:
                fut.cancel()
            # Self-heal: um erro fatal de idempotência (OutOfOrderSequenceNumber etc.)
            # envenena o producer — descarta p/ o próximo produce usar um novo.
            if _is_fatal_producer_error(exc):
                outcome = "fatal_recreate"
                self._recreate_producer()
            raise
        finally:
            DATAPLANE_PRODUCE_LATENCY.labels(destination_id=destination_id).observe(
                time.perf_counter() - _start
            )
            DATAPLANE_PRODUCED.labels(destination_id=destination_id, outcome=outcome).inc()

    def shutdown(self) -> None:
        if self._producer is None or self._loop is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._producer.stop(), self._loop)
            fut.result(timeout=15)
        except Exception:  # pragma: no cover — best-effort no shutdown
            logger.warning("data-plane: falha ao parar producer Kafka", exc_info=True)
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._producer = None


def _divert_oversized_to_dlq(
    destination_id: str,
    events: List[Dict[str, Any]],
    trace_context: Optional[Mapping[str, str]],
) -> None:
    """Grava na DLQ do destino cada evento que não cabe num registro Kafka.

    Uma linha por evento, cada uma com o PRÓPRIO tamanho no ``error_detail`` — é
    o número que o operador precisa para escolher entre reduzir o evento e subir
    o teto. O log leva só ``event_id`` e bytes, nunca o conteúdo.

    Se a DLQ falhar, levanta :class:`OversizedEventDivertError`: o evento não foi
    entregue nem guardado, e só reverter o ciclo evita perdê-lo em silêncio.
    """
    from ..delivery import persist_batch_dlq
    from ..metrics import DATAPLANE_PRODUCED
    from ..pipeline import _batch_org_id

    limit = settings.KAFKA_MAX_REQUEST_BYTES
    for event in events:
        size = len(encode_delivery(destination_id, [event], trace_context))
        event_id = str((event.get("_centralops") or {}).get("event_id") or "?")
        detail = (
            f"evento de {size} bytes excede o teto do data-plane Kafka "
            f"(KAFKA_MAX_REQUEST_BYTES={limit}) e NÃO foi enviado ao tópico. "
            "Reprocessar pela DLQ entrega direto ao destino, sem Kafka. Para não se "
            "repetir: reduza o evento (drop_raw na rota ou raw_reduction no mapping) "
            "ou suba KAFKA_MAX_REQUEST_BYTES junto com o max.message.bytes do broker."
        )
        logger.warning(
            "data-plane: evento %s de %d bytes > KAFKA_MAX_REQUEST_BYTES=%d — "
            "desviado p/ DLQ (error_kind=size) dest=%s; o ciclo de coleta segue",
            event_id, size, limit, destination_id,
        )
        ok = persist_batch_dlq(
            [event],
            destination_id=destination_id,
            error_kind="size",
            organization_id=_batch_org_id([event]),
            error_detail=detail,
        )
        if not ok:
            raise OversizedEventDivertError(
                f"evento {event_id} ({size} bytes) não cabe no tópico e a DLQ falhou "
                f"(dest={destination_id})"
            )
        DATAPLANE_PRODUCED.labels(destination_id=destination_id, outcome="oversize_dlq").inc()


_producer_thread = _ProducerThread()


def produce_delivery(
    destination_id: str,
    batch: List[Dict[str, Any]],
    trace_context: Optional[Mapping[str, str]] = None,
) -> None:
    """Produz um sub-lote roteado ao tópico de entrega (data-plane Kafka)."""
    _producer_thread.produce(destination_id, batch, trace_context)


def shutdown_producer() -> None:
    """Flush + stop do producer (chamado no worker_process_shutdown)."""
    _producer_thread.shutdown()


# ── Consumer (role dispatcher) ────────────────────────────────────────────────

def group_timeouts() -> Dict[str, int]:
    """Sessão, heartbeat e rebalance dos grupos de consumo (processor e
    dispatcher) — ver ``KAFKA_SESSION_TIMEOUT_MS`` em ``config``."""
    session = int(settings.KAFKA_SESSION_TIMEOUT_MS)
    return {
        "session_timeout_ms": session,
        "heartbeat_interval_ms": min(int(settings.KAFKA_HEARTBEAT_INTERVAL_MS), session // 3),
        "rebalance_timeout_ms": max(int(settings.KAFKA_REBALANCE_TIMEOUT_MS), session),
    }


def owns_partition(consumer: Any, tp: Any) -> bool:
    """True se ``tp`` ainda está atribuída a este consumer.

    Durante um lote longo, um rebalance pode tirar a partição deste processo. Aí
    ``commit``/``seek`` nela levantam ``IllegalStateError`` e derrubavam o consumer
    (visto no loadtest da Onda 2 ao subir réplicas). Partição revogada não é erro:
    o novo dono relê a partir do último offset commitado (at-least-once)."""
    try:
        return tp in consumer.assignment()
    except Exception:  # noqa: BLE001 — consumer parando
        return False


async def safe_commit(consumer: Any, tp: Any, next_offset: int) -> bool:
    """Commita ``tp`` em ``next_offset`` se a partição ainda é deste consumer.
    Devolve se commitou; revogada ou commit recusado no rebalance = False."""
    if not owns_partition(consumer, tp):
        logger.info("data-plane: partição %s revogada antes do commit — o novo dono relê", tp)
        return False
    try:
        from aiokafka.errors import CommitFailedError, IllegalStateError
    except Exception:  # pragma: no cover — SDK ausente (fakes de teste)
        CommitFailedError = IllegalStateError = RuntimeError  # type: ignore
    try:
        await consumer.commit({tp: next_offset})
        return True
    except (CommitFailedError, IllegalStateError):
        logger.warning("data-plane: commit falhou (rebalance?) tp=%s offset=%s", tp, next_offset)
        return False


def safe_seek(consumer: Any, tp: Any, offset: int) -> bool:
    """``seek`` só se a partição ainda é deste consumer (revogada = o novo dono relê)."""
    if not owns_partition(consumer, tp):
        return False
    consumer.seek(tp, offset)
    return True


async def _emit_consumer_lag(consumer: Any, metrics: Any) -> None:
    """Emite o lag de TODAS as partições atribuídas (highwater − position).

    Usa ``end_offsets`` (não o ``highwater()`` cacheado) p/ obter o highwater atual
    mesmo numa partição OCIOSA — senão o gauge congela no último valor quando a
    partição zera, o pior momento p/ o SRE. Itera a atribuição inteira
    (não só a partição da msg corrente) p/ reportar partições sem tráfego."""
    assigned = consumer.assignment()
    if not assigned:
        return
    end = await consumer.end_offsets(assigned)
    for _tp in assigned:
        pos = await consumer.position(_tp)
        hw = end.get(_tp)
        if hw is not None and pos is not None:
            metrics.DATAPLANE_CONSUMER_LAG.labels(partition=str(_tp.partition)).set(
                max(0, hw - pos)
            )


class OffsetTracker:
    """Offsets em voo por partição, para commitar com entrega CONCORRENTE.

    Com vários lotes da mesma partição em voo ao mesmo tempo (Onda 4b), o offset
    commitado é o primeiro ainda NÃO concluído — nunca além de um registro que
    não foi entregue nem estacionado (invariante da Onda 0). Concluídos depois
    dele esperam; numa queda, são relidos (at-least-once)."""

    def __init__(self) -> None:
        self._open: Dict[Any, set] = {}
        self._high: Dict[Any, int] = {}
        self._committed: Dict[Any, int] = {}

    def start(self, tp: Any, offset: int) -> None:
        self._open.setdefault(tp, set()).add(offset)
        self._high[tp] = max(self._high.get(tp, -1), offset)

    def done(self, tp: Any, offset: int) -> None:
        self._open.get(tp, set()).discard(offset)

    def forget(self, tp: Any, offset: int) -> None:
        """O registro volta ao tópico (seek): sai do controle e o commit não pode
        passar dele."""
        self._open.get(tp, set()).discard(offset)
        if self._high.get(tp, -1) >= offset:
            self._high[tp] = offset - 1

    def reset(self, tp: Any) -> None:
        """Partição revogada: o novo dono relê a partir do último commit."""
        self._open.pop(tp, None)
        self._high.pop(tp, None)
        self._committed.pop(tp, None)

    def pending(self, tp: Any) -> set:
        """Offsets iniciados e ainda não concluídos."""
        return set(self._open.get(tp, ()))

    def commit_point(self, tp: Any) -> Optional[int]:
        """Próximo offset a commitar, ou None se não avançou."""
        if tp not in self._high:
            return None
        pending = self._open.get(tp)
        nxt = min(pending) if pending else self._high[tp] + 1
        if nxt <= self._committed.get(tp, -1):
            return None
        self._committed[tp] = nxt
        return nxt


def _dispatch_revoke_drain(inflight: set, tracker: OffsetTracker, advance: Any) -> Any:
    """Listener de rebalance do dispatcher: na revogação, nada novo começa e os
    lotes em voo terminam e commitam ANTES de a partição mudar de dono — o mesmo
    fechamento da janela de duplicata do processor (Onda 3f), agora com entrega
    concorrente. Espera no máximo metade do ``rebalance_timeout``."""
    from aiokafka import ConsumerRebalanceListener

    timeout_s = group_timeouts()["rebalance_timeout_ms"] / 2000.0

    class _Drain(ConsumerRebalanceListener):
        revoking = False

        async def on_partitions_revoked(self, revoked: Any) -> None:
            if not revoked:
                return
            self.revoking = True
            pending = list(inflight)
            if pending:
                await asyncio.wait(pending, timeout=timeout_s)
            for tp in revoked:
                try:
                    await advance(tp)
                except Exception:  # noqa: BLE001 — o novo dono relê
                    logger.debug("data-plane: commit na revogação falhou tp=%s", tp, exc_info=True)
                tracker.reset(tp)

        async def on_partitions_assigned(self, assigned: Any) -> None:
            self.revoking = False

    return _Drain()


async def run_dispatch_consumer(stop_event: Optional[threading.Event] = None) -> None:
    """Loop do consumer do role ``dispatcher``: consome o tópico de entrega e chama
    o despacho existente. at-least-once com commit manual EXPLÍCITO por offset:

      - sucesso                  → commita ``{tp: offset+1}``;
      - breaker OPEN             → lote ESTACIONADO no Kafka (``parked``) + commita;
      - transitório < N tentat.  → ``seek`` de volta + backoff (reprocessa);
      - transitório esgotado     → lote ESTACIONADO + commita
                                    (desbloqueia a partição — sem poison-trap infinito);
      - erro NÃO classificado    → tratado como transitório (seek + backoff, depois estaciona);
      - estacionar falhou        → NÃO commita: seek + backoff, o lote segue no tópico;
      - envelope inválido/malformado → descarta (outcome=invalid) + commita.

    Destino com ``delivery.ordered`` (Onda 4e) segue outro caminho: um lote por
    vez, na ordem do tópico, e estacionado nunca é ultrapassado (``ordered``).

    Invariante (ADR-0018 Onda 0): nenhum offset é commitado sem a entrega ou a
    gravação durável (estacionamento; DLQ só para poison) confirmadas. Destino
    fora não grava linha no Postgres (Onda 4a): o drenador do estacionamento
    (``parked.run_parked_consumer``) entrega quando ele volta.

    Cooperativo: ``stop_event`` faz o loop sair APÓS terminar+commitar o registro
    corrente (drain limpo). Lag é emitido por uma task de BACKGROUND sobre TODAS
    as partições atribuídas (não só a da msg corrente), p/ não congelar quando a
    partição zera. Heartbeat/readiness em /tmp alimentam as probes do k8s.
    """
    from aiokafka import AIOKafkaConsumer
    from aiokafka.structs import TopicPartition

    from .. import circuit_breaker
    from ..pipeline import dispatch_batch_to_destination

    try:
        from ..delivery import TransientDeliveryError  # type: ignore
    except Exception:  # pragma: no cover — fallback se o símbolo mudar de lugar
        class TransientDeliveryError(Exception):  # type: ignore
            ...

    # Garante o tópico com N partições antes de subscrever.
    await _ensure_deliver_topic()

    consumer = AIOKafkaConsumer(
        **_client_kwargs(),
        group_id=settings.KAFKA_CONSUMER_GROUP,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_partition_fetch_bytes=settings.KAFKA_MAX_REQUEST_BYTES,
        # Folga p/ um dispatch lento não ser tido como "consumer morto" → rebalance
        # espúrio + re-entrega.
        max_poll_interval_ms=settings.KAFKA_MAX_POLL_INTERVAL_MS,
        **group_timeouts(),
    )
    # Telemetria do data-plane: métricas de consumo/lag + continuidade
    # de trace (span FILHO do carrier W3C carregado na mensagem). No-op se OTel off.
    from .. import metrics, tracing

    # Estado do laço concorrente (Onda 4b), criado ANTES do start: o rebalance
    # pode chamar o listener assim que o consumer entra no grupo.
    tracker = OffsetTracker()
    inflight: set = set()

    async def _advance(tp: Any) -> None:
        """Commita até o maior offset CONTÍNUO concluído da partição."""
        nxt = tracker.commit_point(tp)
        if nxt is not None:
            await safe_commit(consumer, tp, nxt)

    drain = _dispatch_revoke_drain(inflight, tracker, _advance)
    consumer.subscribe([deliver_topic()], listener=drain)
    await consumer.start()
    _touch_health(_READY_FILE)  # readiness: consumer.start() ok
    logger.info(
        "data-plane: dispatcher consumindo topic=%s group=%s",
        deliver_topic(), settings.KAFKA_CONSUMER_GROUP,
    )

    async def _emit_lag() -> None:
        """Emite lag de TODAS as partições atribuídas em background e toca o
        heartbeat — roda mesmo com a partição ociosa/zerada."""
        while True:
            await asyncio.sleep(max(1, settings.KAFKA_LAG_REFRESH_SECONDS))
            _touch_health(_HEARTBEAT_FILE)
            _arm_stall_watchdog()
            try:
                await _emit_consumer_lag(consumer, metrics)
            except Exception:  # pragma: no cover — lag é advisory, nunca derruba o loop
                pass

    async def _park(value: bytes, dest_id: Any, reason: str) -> bool:
        from .parked import park

        return await park(value, str(dest_id), reason)

    _arm_stall_watchdog()
    lag_task = asyncio.create_task(_emit_lag())
    # UM cliente Redis para o processo (ADR-0018 Onda 3f). O despacho criava um
    # por lote — o padrão das tasks Celery, cujo loop morre a cada task — e cada
    # cliente novo pagava conexão + ``importlib.metadata.version`` do redis-py:
    # ~1/4 do tempo do dispatcher no gate de carga. Aqui o loop vive o processo
    # inteiro, então o cliente (e o pool dele) também.
    from ..celery_app import get_worker_redis
    from ..pipeline import DISPATCH_REDIS

    shared_redis = get_worker_redis()
    redis_token = DISPATCH_REDIS.set(shared_redis)
    stopping = lambda: stop_event is not None and stop_event.is_set()  # noqa: E731
    dest_sems: Dict[str, asyncio.Semaphore] = {}
    #: Destino marcado lento (um lote esperou a vez além de ``slow_after``) até
    #: este instante: os lotes dele que chegarem estacionam JÁ NA BUSCA, sem ocupar
    #: vaga em voo. Sem isso, os lotes do lento esperavam a vez ocupando as vagas
    #: do teto global e o destino saudável quase não conseguia entrar (gate de
    #: carga: 31 s → 159 s para o saudável com um destino a 1 ms/evento).
    slow_until: Dict[str, float] = {}
    max_inflight = max(1, int(settings.KAFKA_DISPATCH_MAX_INFLIGHT))
    per_dest = max(1, int(settings.KAFKA_DISPATCH_INFLIGHT_PER_DEST))
    slow_after = float(settings.KAFKA_DISPATCH_SLOW_PARK_SECONDS)
    #: Lotes do caminho direto vivos por destino (esperando a vez ou em voo).
    #: Com o destino marcado lento, só o que EXCEDE a concorrência dele estaciona
    #: na busca: a marca existe para o lote não esperar a vez ocupando vaga do
    #: teto global, e com vaga livre no destino não há espera nenhuma.
    #: Estacionar TUDO pelo HOLD inteiro desviava um destino saudável (marcado
    #: por uma travada local de segundos) do caminho de ``per_dest`` em paralelo
    #: para o drenador, que entrega um lote por partição de cada vez: o
    #: estacionado crescia mais rápido do que saía.
    dest_active: Dict[str, int] = {}
    park_only_excess = bool(settings.KAFKA_DISPATCH_SLOW_PARK_ONLY_EXCESS)
    #: Destino marcado só usa o caminho direto enquanto sobra metade do teto
    #: global: vários destinos lentos juntos não tiram as vagas dos saudáveis.
    marked_headroom = max(1, max_inflight // 2)

    def _parks_at_fetch(dest_id: str) -> bool:
        """O lote deste destino estaciona já na busca? Só com o destino marcado
        lento E sem vaga livre nele (ou sem folga no teto global)."""
        if slow_until.get(dest_id, 0.0) <= time.monotonic():
            return False
        if not park_only_excess:
            return True
        return dest_active.get(dest_id, 0) >= per_dest or len(inflight) >= marked_headroom

    def _direct_done(dest_id: str) -> None:
        left = dest_active.get(dest_id, 0) - 1
        if left > 0:
            dest_active[dest_id] = left
        else:
            dest_active.pop(dest_id, None)

    async def _sleep(delay: float) -> None:
        """Espera interrompível pelo ``stop_event`` (o drain não espera backoff),
        em fatias de até 0,5 s."""
        remaining = float(delay)
        while remaining > 0 and not stopping():
            step = min(0.5, remaining)
            await asyncio.sleep(step)
            remaining -= step

    async def _deliver(tp: Any, msg: Any, dest_id: str, batch: list, payload: Dict[str, Any]) -> None:
        """Entrega UM registro. Só marca o offset concluído com a entrega ou o
        estacionamento confirmados (Onda 0); no stop, abandona sem concluir — o
        registro é relido pelo próximo dono."""
        attempts = 0
        outcome = "ok"
        started = time.perf_counter()
        sem = dest_sems.setdefault(dest_id, asyncio.Semaphore(per_dest))
        try:
            try:
                await asyncio.wait_for(sem.acquire(), timeout=slow_after)
            except asyncio.TimeoutError:
                # O destino não deu vez em ``slow_after`` s: está lento ou falhando.
                # O lote vai ao estacionamento e libera a vaga — é isto que impede
                # um destino lento de segurar os outros (Onda 4b) por mais que isso.
                # Rótulo próprio: cada espera dessas custou até ``slow_after`` s de
                # uma vaga em voo; as estacionadas na busca não custam nada.
                outcome = "parked_slow_wait"
                # Marca pelo ciclo do estacionamento (não por uma janela de
                # espera): o drenador entrega o atrasado no ritmo do destino, e o
                # caminho principal só aceita o que couber nas vagas do destino
                # (``_parks_at_fetch``): o excedente estaciona já na busca.
                slow_until[dest_id] = time.monotonic() + max(
                    slow_after, float(settings.KAFKA_PARKED_HOLD_SECONDS)
                )
                while not stopping():
                    if await _park(msg.value, dest_id, "slow"):
                        tracker.done(tp, msg.offset)
                        await _advance(tp)
                        return
                    await _sleep(_DLQ_FAILURE_BACKOFF_S)
                return
            try:
                while True:
                    if stopping():
                        return
                    try:
                        with tracing.span_with_parent(
                            "dataplane.dispatch",
                            payload.get("trace"),
                            span_kind="consumer",
                            **{
                                "centralops.destination_id": str(dest_id),
                                "centralops.batch_size": len(batch),
                                "messaging.system": "kafka",
                                "messaging.operation.type": "process",
                                "messaging.destination.name": getattr(msg, "topic", None),
                                "messaging.destination.partition.id": (
                                    str(msg.partition)
                                    if getattr(msg, "partition", None) is not None else None
                                ),
                            },
                        ):
                            result = await dispatch_batch_to_destination(dest_id, batch)
                            tracing.record_dispatch_outcome(result)
                        break
                    except circuit_breaker.BreakerOpen:
                        # Destino fora ESPERA NO KAFKA (Onda 4a): estaciona o lote
                        # nunca tentado. Broker recusando: tenta de novo.
                        outcome = "parked"
                        if await _park(msg.value, dest_id, "breaker_open"):
                            logger.info("data-plane: breaker OPEN dest=%s — lote estacionado", dest_id)
                            break
                        outcome = "park_failed"
                        await _sleep(_DLQ_FAILURE_BACKOFF_S)
                    except Exception as exc:  # noqa: BLE001 — nenhum erro conclui sem destino durável
                        attempts += 1
                        if attempts > settings.KAFKA_MAX_DELIVERY_ATTEMPTS:
                            # Transitório não é poison: ESTACIONA (Onda 4a). A partição
                            # nunca ficou presa — a re-tentativa é desta tarefa só.
                            outcome = "exhausted"
                            logger.error(
                                "data-plane: transitório esgotado dest=%s offset=%s (%d tentativas, %s) "
                                "— estacionado",
                                dest_id, msg.offset, attempts, type(exc).__name__,
                            )
                            if await _park(msg.value, dest_id, "exhausted"):
                                break
                            outcome = "park_failed"
                            await _sleep(_DLQ_FAILURE_BACKOFF_S)
                            continue
                        if isinstance(exc, TransientDeliveryError):
                            outcome = "transient"
                        else:
                            outcome = "unclassified"
                            logger.warning(
                                "data-plane: erro não classificado no dispatch dest=%s offset=%s "
                                "(tentativa %d) — tratado como transitório",
                                dest_id, msg.offset, attempts, exc_info=True,
                            )
                        await _sleep(float(min(2 ** attempts, 30)))
            finally:
                sem.release()
            tracker.done(tp, msg.offset)
            await _advance(tp)
        finally:
            metrics.DATAPLANE_CONSUME_LATENCY.observe(time.perf_counter() - started)
            metrics.DATAPLANE_CONSUMED.labels(outcome=outcome).inc()

    from . import ordered as _ordered

    #: Último lote em voo de cada destino com entrega em ordem (Onda 4e): o
    #: próximo só decide depois dele.
    ordered_tail: Dict[str, asyncio.Task] = {}

    async def _park_ordered(value: bytes, dest_id: str, reason: str) -> bool:
        """Estaciona um lote de destino ordenado com o número de sequência dele.
        Só volta False no stop (nada concluído: o registro é relido)."""
        while not stopping():
            try:
                seq = await _ordered.reserve(shared_redis, dest_id)
            except Exception:  # noqa: BLE001 — Redis fora: sem marca não estaciona
                logger.warning(
                    "data-plane: sem marca de ordem no Redis dest=%s — nova tentativa",
                    dest_id, exc_info=True,
                )
                await _sleep(_DLQ_FAILURE_BACKOFF_S)
                continue
            if await _park(_ordered.stamp(value, seq), dest_id, reason):
                return True
            await _sleep(_DLQ_FAILURE_BACKOFF_S)
        return False

    async def _deliver_ordered(
        tp: Any, msg: Any, dest_id: str, batch: list, payload: Dict[str, Any],
        prev: Optional[asyncio.Task],
    ) -> None:
        """Entrega UM lote de destino ordenado, depois do anterior dele.

        Uma tentativa direta, com o teto de ``slow_after``: falha, disjuntor
        aberto ou demora estacionam o lote (o drenador re-tenta, em ordem), em
        vez de segurar a fila do destino. Lote que esperou a vez além de
        ``slow_after`` também estaciona sem tentar, e com isso a fila esvazia
        rápido: os seguintes acham a marca e estacionam atrás dele."""
        outcome = "ordered_ok"
        started = time.perf_counter()
        try:
            if prev is not None:
                await asyncio.wait({prev})
            if stopping():
                outcome = "ordered_abandoned"
                return
            waited = time.perf_counter() - started
            reason: Optional[str] = None
            while reason is None:
                try:
                    backlog = await _ordered.has_backlog(shared_redis, dest_id)
                except Exception:  # noqa: BLE001 — sem saber, não ultrapassa
                    logger.warning(
                        "data-plane: Redis fora ao checar a ordem dest=%s — nova tentativa",
                        dest_id, exc_info=True,
                    )
                    await _sleep(_DLQ_FAILURE_BACKOFF_S)
                    if stopping():
                        outcome = "ordered_abandoned"
                        return
                    continue
                if backlog:
                    reason = "ordered_backlog"
                elif waited > slow_after:
                    reason = "slow"
                break
            if reason is None:
                try:
                    with tracing.span_with_parent(
                        "dataplane.dispatch",
                        payload.get("trace"),
                        span_kind="consumer",
                        **{
                            "centralops.destination_id": str(dest_id),
                            "centralops.batch_size": len(batch),
                            "centralops.ordered": True,
                            "messaging.system": "kafka",
                            "messaging.operation.type": "process",
                            "messaging.destination.name": getattr(msg, "topic", None),
                            "messaging.destination.partition.id": (
                                str(msg.partition)
                                if getattr(msg, "partition", None) is not None else None
                            ),
                        },
                    ):
                        result = await asyncio.wait_for(
                            dispatch_batch_to_destination(dest_id, batch), timeout=slow_after
                        )
                        tracing.record_dispatch_outcome(result)
                except circuit_breaker.BreakerOpen:
                    reason = "breaker_open"
                except asyncio.TimeoutError:
                    reason = "slow"
                except Exception as exc:  # noqa: BLE001 — o drenador re-tenta, em ordem
                    logger.warning(
                        "data-plane: entrega em ordem falhou dest=%s offset=%s (%s) — estacionado",
                        dest_id, msg.offset, type(exc).__name__,
                    )
                    reason = "exhausted"
            if reason is not None:
                outcome = f"ordered_parked_{reason}"
                if not await _park_ordered(msg.value, dest_id, reason):
                    outcome = "ordered_abandoned"
                    return
            tracker.done(tp, msg.offset)
            await _advance(tp)
        finally:
            metrics.DATAPLANE_CONSUME_LATENCY.observe(time.perf_counter() - started)
            metrics.DATAPLANE_CONSUMED.labels(outcome=outcome).inc()

    # Poll com timeout (em vez de ``async for``, que bloqueia): permite checar o
    # ``stop_event`` a cada tick → drain cooperativo PRONTO mesmo com a partição
    # ociosa, sem esperar o deadline de hard-cancel.
    _poll_timeout = 1.0
    _last_touch = [0.0]
    try:
        while not stopping():
            if len(inflight) >= max_inflight or drain.revoking:
                # Teto de registros em voo (memória e conexões limitadas), ou
                # rebalance em curso: nada novo até alguém terminar.
                if inflight:
                    await asyncio.wait(inflight, timeout=_poll_timeout, return_when=asyncio.FIRST_COMPLETED)
                else:
                    await asyncio.sleep(0.05)
                continue
            try:
                msg = await asyncio.wait_for(consumer.getone(), timeout=_poll_timeout)
            except asyncio.TimeoutError:
                continue  # nenhuma msg neste tick — re-checa stop_event no topo
            except StopAsyncIteration:
                break  # stream encerrado (fake/teste); o getone() real bloqueia
            # progresso → liveness. No máximo 1×/s: o liveness olha o mtime em
            # segundos, e tocar o arquivo POR REGISTRO era uma abertura de arquivo
            # por lote no laço principal.
            _now = time.monotonic()
            if _now - _last_touch[0] >= 1.0:
                _touch_health(_HEARTBEAT_FILE)
                _last_touch[0] = _now
            tp = TopicPartition(msg.topic, msg.partition)
            tracker.start(tp, msg.offset)

            # Decode + GUARD de schema: JSON inválido OU envelope sem batch/dest
            # válido = poison message → descarta+conclui.
            try:
                payload = decode_delivery(msg.value)
            except Exception:
                logger.exception(
                    "data-plane: payload inválido (offset=%s) — descartado", msg.offset
                )
                metrics.DATAPLANE_CONSUMED.labels(outcome="invalid").inc()
                tracker.done(tp, msg.offset)
                await _advance(tp)
                continue

            dest_id = payload.get("destination_id")
            batch = payload.get("batch")
            if not isinstance(dest_id, str) or not dest_id or not isinstance(batch, list):
                logger.error(
                    "data-plane: envelope com schema inválido (offset=%s dest=%r) — descartado",
                    msg.offset, dest_id,
                )
                metrics.DATAPLANE_CONSUMED.labels(outcome="invalid").inc()
                tracker.done(tp, msg.offset)
                await _advance(tp)
                continue

            if payload.get("ordered") is True:
                # Entrega em ordem (Onda 4e): encadeia no lote anterior do destino.
                # Nada de estacionar na busca: isso passaria na frente dos que
                # ainda estão na fila dele.
                prev = ordered_tail.get(dest_id)
                task = asyncio.create_task(
                    _deliver_ordered(tp, msg, dest_id, batch, payload, prev)
                )
                ordered_tail[dest_id] = task

                def _untail(t: asyncio.Task, _dest: str = dest_id) -> None:
                    if ordered_tail.get(_dest) is t:
                        del ordered_tail[_dest]

                task.add_done_callback(_untail)
                inflight.add(task)
                task.add_done_callback(inflight.discard)
                continue

            if _parks_at_fetch(dest_id):
                # Destino marcado lento e sem vaga livre nele: estaciona sem
                # entrar na fila dele.
                if await _park(msg.value, dest_id, "slow"):
                    metrics.DATAPLANE_CONSUMED.labels(outcome="parked_slow").inc()
                    tracker.done(tp, msg.offset)
                    await _advance(tp)
                else:
                    # Broker recusando: relê depois (nada concluído).
                    safe_seek(consumer, tp, msg.offset)
                    tracker.forget(tp, msg.offset)
                    await _sleep(_DLQ_FAILURE_BACKOFF_S)
                continue
            dest_active[dest_id] = dest_active.get(dest_id, 0) + 1
            task = asyncio.create_task(_deliver(tp, msg, dest_id, batch, payload))
            inflight.add(task)
            task.add_done_callback(inflight.discard)
            task.add_done_callback(lambda _t, _dest=dest_id: _direct_done(_dest))
        # Drain: termina (ou abandona, se for stop) o que está em voo e commita.
        if inflight:
            await asyncio.gather(*list(inflight), return_exceptions=True)
    finally:
        stall_watchdog.disarm()  # o encerramento abaixo não tem quem rearme
        lag_task.cancel()
        try:
            await lag_task
        except BaseException:  # pragma: no cover — CancelledError no shutdown
            pass
        DISPATCH_REDIS.reset(redis_token)
        try:
            await shared_redis.aclose()
        except Exception:  # pragma: no cover — encerramento best-effort
            pass
        await consumer.stop()
