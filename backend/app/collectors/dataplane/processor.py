"""Papel ``processor`` — consome o tópico raw e roda o pipeline (ADR-0018).

Desde a Onda 3 chama o estágio de processamento direto
(``pipeline.process_raw_events`` → ``StreamProcessor``), sem o ciclo de coleta no
meio: nada de token, cursor, coletor instanciado ou sessão HTTP por lote. O raw
recebe eventos push (ingest HTTP, syslog), o que os coletores pull buscaram e o
que o backfill buscou (registros ``historical``). Desde a Onda 5 é o ÚNICO lugar
onde o evento é processado.

Semântica:
  * o offset só é commitado DEPOIS que o ciclo terminou — os eventos já saíram
    para o tópico de entrega (ou para a quarentena/DLQ do próprio ciclo);
  * falha do ciclo → ``seek`` + ``pause`` da partição até o backoff vencer (o laço
    segue atendendo as outras), até ``KAFKA_MAX_DELIVERY_ATTEMPTS``; esgotado, o
    lote é partido por bisseção e só os eventos que falham sozinhos vão à DLQ
    ``__raw__``; só então o offset avança;
  * banco, Redis ou broker fora NÃO contam como tentativa nem vão à DLQ: a
    partição fica pausada até a dependência voltar;
  * lote que não foi processado (integração inativa, coletor não registrado)
    → DLQ ``__raw__`` (``integration_unavailable``), nunca um commit mudo;
  * a DLQ que não grava segura o offset (o lote continua no tópico).

O que divide a MESMA partição com o lote pendente espera junto: o offset do Kafka
é por partição. A espera por um lote com defeito é limitada a
``sum(min(2**n, 30))`` (210 s com 10 tentativas); enquanto o mesmo stream seguir
falhando, os lotes seguintes dele têm uma única re-tentativa (2 s).

Vários processors tratam o mesmo (integração, stream) em partições diferentes, então
o processamento roda SEM a trava do stream, com a janela de dedupe da partição:
cada partição tem um consumidor por vez.

Entrypoint igual ao dispatcher (``python -c "...processor import main; main()"``):
na imagem Cython o módulo é ``.so`` e ``python -m`` não funciona.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import signal
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from ...core.config import settings
from ...db.models import RAW_DLQ_DESTINATION
from ..config_snapshot import is_store_outage
from . import stall_watchdog
from .raw import decode_raw, raw_topic

logger = logging.getLogger(__name__)

_READY_FILE = "/tmp/processor-ready"
_HEARTBEAT_FILE = "/tmp/processor-heartbeat"
_DRAIN_DEADLINE_S = 900.0
_DLQ_FAILURE_BACKOFF_S = 10.0
_INFRA_BACKOFF_MAX_S = 60.0
#: Espera por dependência fora que passa disto, com outra partição processando
#: normalmente depois, não é dependência fora: é o lote (um ``TimeoutError`` que só
#: ele provoca). Sem este limite ele segurava a partição até a retenção do tópico
#: apagar os dados de todas as organizações que dividem a partição com ele.
_INFRA_SUSPECT_AFTER_S = 1800.0
#: Falhas que a bisseção aceita num lote antes de mandar os pedaços restantes
#: inteiros à DLQ. Isola vários eventos ruins sem virar uma chamada por evento
#: quando o lote TODO falha (rota que não compila, por exemplo).
_ISOLATION_MAX_FAILURES = 64
_now = time.monotonic


@dataclass
class _RetryState:
    """Re-tentativas em andamento deste processo."""

    # (partição, primeiro offset) → falhas determinísticas do lote.
    attempts: Dict[Tuple[int, int], int] = field(default_factory=dict)
    # partição → falhas seguidas de dependência (só governa o backoff).
    outages: Dict[int, int] = field(default_factory=dict)
    # partição → quando começou a espera por dependência.
    held_since: Dict[int, float] = field(default_factory=dict)
    # Último lote processado com sucesso, em qualquer partição.
    last_ok: float = float("-inf")
    # (integração, stream) cujo último lote foi à DLQ por falha de processamento.
    failing: Set[Tuple[Optional[int], str]] = field(default_factory=set)
    # partição pausada → instante de retomar.
    paused: Dict[Any, float] = field(default_factory=dict)

    def dependency_down(self, partition: int, exc: BaseException) -> bool:
        """A falha é da dependência, e não do lote (ver ``_INFRA_SUSPECT_AFTER_S``)."""
        since = self.held_since.get(partition, float("inf"))
        return _is_infra_failure(exc) and self.last_ok - since < _INFRA_SUSPECT_AFTER_S


#: (início, fim, error_kind, exceção) — fatia do grupo que vai à DLQ.
_Bad = Tuple[int, int, str, Optional[BaseException]]


@dataclass
class _Group:
    """Registros CONSECUTIVOS de uma partição para o mesmo (integração, stream)."""

    first_offset: int
    last_offset: int
    integration_id: Optional[int] = None
    stream: str = ""
    events: List[Dict[str, Any]] = field(default_factory=list)
    # Paralelo a ``events``: id de dedupe gravado pelo coletor pull, "" quando o
    # registro não trouxe (push) — derivado no processamento.
    ids: List[str] = field(default_factory=list)
    # Lote de backfill (registro com ``historical``): agrupado à parte do ao vivo.
    historical: bool = False
    invalid: bool = False


def _group_records(msgs: List[Any]) -> Iterator[_Group]:
    """Agrupa registros consecutivos do mesmo (integração, stream). Registro que não
    decodifica vira um grupo ``invalid`` próprio (descartado e contado)."""
    current: Optional[_Group] = None
    for msg in msgs:
        try:
            doc = decode_raw(msg.value)
        except Exception:  # noqa: BLE001 — poison de schema
            if current is not None:
                yield current
                current = None
            yield _Group(msg.offset, msg.offset, invalid=True)
            continue
        iid, stream = doc["integration_id"], doc["stream"]
        historical = doc.get("historical") is True
        events = doc["events"]
        ids = doc.get("ids") or [""] * len(events)
        if current is not None and (
            current.integration_id, current.stream, current.historical
        ) == (iid, stream, historical):
            current.events.extend(events)
            current.ids.extend(ids)
            current.last_offset = msg.offset
            continue
        if current is not None:
            yield current
        current = _Group(
            msg.offset, msg.offset, iid, stream, list(events), list(ids), historical
        )
    if current is not None:
        yield current


#: Janela de dedupe em memória por partição (ADR-0018 Onda 3c). Uma partição tem
#: um consumidor por vez, então a janela vive no processo que a detém. Mantida
#: depois de um rebalance: se a partição voltar, os ids vistos continuam válidos.
_DEDUPE_WINDOWS: Dict[int, Any] = {}


def _window_for(partition: int) -> Any:
    window = _DEDUPE_WINDOWS.get(partition)
    if window is None:
        from ..state.dedupe_window import DedupeWindow

        window = DedupeWindow(
            max_ids=settings.RAW_DEDUPE_WINDOW_MAX_IDS,
            ttl_seconds=settings.RAW_DEDUPE_WINDOW_SECONDS,
        )
        _DEDUPE_WINDOWS[partition] = window
    return window


async def process_group(
    integration_id: int,
    stream: str,
    events: List[Dict[str, Any]],
    partition: int,
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> bool:
    """Processa ``events`` no estágio de processamento. Devolve se o lote foi
    PROCESSADO (False = integração inativa ou coletor não registrado). Levanta se
    o processamento falhou."""
    from .. import pipeline

    return await pipeline.process_raw_events(
        integration_id, stream, events, ids=ids, dedupe=_window_for(partition),
        historical=historical,
    )


def _arm_watchdog() -> None:
    stall_watchdog.arm(
        settings.DATAPLANE_STALL_WATCHDOG_SECONDS, settings.KAFKA_LAG_REFRESH_SECONDS
    )


def _touch(path: str) -> None:
    from .kafka_transport import _touch_health

    _touch_health(path)


def _is_infra_failure(exc: BaseException) -> bool:
    """Falha de dependência (banco, Redis, broker), e não defeito do lote."""
    if is_store_outage(exc):
        return True
    from aiokafka import errors as kafka_errors
    from redis import exceptions as redis_errors

    seen: Set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (
            redis_errors.ConnectionError, redis_errors.TimeoutError,
            redis_errors.ReadOnlyError, redis_errors.OutOfMemoryError,
            kafka_errors.KafkaTimeoutError,
        )):
            return True
        # Disco do Redis cheio: ele recusa escrita com um ResponseError genérico.
        if isinstance(cur, redis_errors.ResponseError) and str(cur).startswith("MISCONF"):
            return True
        if isinstance(cur, kafka_errors.KafkaError) and cur.retriable:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _error_label(exc: BaseException) -> str:
    """Só os TIPOS: mensagem de exceção de banco ou de vendor embute os valores do
    evento."""
    cause = exc.__cause__
    name = type(exc).__name__
    return name if cause is None else f"{name} (causa: {type(cause).__name__})"


def _integration_org(integration_id: int) -> Tuple[bool, Optional[int]]:
    """(a integração existe?, organização dela)."""
    from sqlalchemy import select

    from ...db import database, models

    with database.SessionLocal() as db:
        row = db.execute(
            select(models.Integration.organization_id).where(
                models.Integration.id == integration_id
            )
        ).first()
    if row is None:
        return False, None
    return True, row[0]


def _dead_letter(
    integration_id: int, stream: str, event: Any, msg_id: str, historical: bool
) -> Dict[str, Any]:
    """Linha da DLQ de UM evento: o cru inteiro mais o que o replay precisa para
    regravá-lo no raw com o mesmo id."""
    # Hash: estável entre re-tentativas (não duplica a linha), muda se o conteúdo
    # muda, e cabe no índice único seja qual for o tamanho do id do vendor.
    digest = hashlib.sha256(
        f"{msg_id}\n{json.dumps(event, sort_keys=True, default=str)}".encode(
            "utf-8", "surrogatepass"
        )
    ).hexdigest()[:32]
    return {
        "_centralops": {"event_id": f"raw:{integration_id}:{stream}:{digest}"},
        "raw": {
            "integration_id": integration_id,
            "stream": stream,
            "msg_id": msg_id,
            "historical": historical,
        },
        "event": event,
    }


def persist_raw_dead_letters(
    integration_id: int,
    stream: str,
    events: List[Any],
    *,
    error_kind: str,
    reason: str,
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> bool:
    """Grava eventos CRUS na DLQ ``__raw__``, no formato que o replay lê. Único
    caminho de escrita dessas linhas (processor e coleta).

    A organização sai da integração. ``reason`` vai para a tela: passe tipos ou
    texto fixo, nunca mensagem de exceção. SÍNCRONA (banco). True = gravado;
    qualquer outro desfecho, o chamador NÃO pode avançar offset nem cursor."""
    from ..delivery import persist_batch_dlq

    try:
        exists, organization_id = _integration_org(integration_id)
        if not exists:
            reason += " — integração removida, organização desconhecida"
        return persist_batch_dlq(
            [
                _dead_letter(
                    integration_id, stream, event, ids[i] if ids else "", historical
                )
                for i, event in enumerate(events)
            ],
            destination_id=RAW_DLQ_DESTINATION,
            error_kind=error_kind,
            organization_id=organization_id,
            error_detail=f"integration={integration_id} stream={stream}: {reason}",
        ) is True
    except Exception as exc:  # noqa: BLE001
        logger.error("processor: falha ao gravar DLQ __raw__: %s", type(exc).__name__)
        return False


async def _persist_raw_dlq(group: _Group, bad: List[_Bad]) -> bool:
    def _write() -> bool:
        # Uma gravação por (tipo, motivo), não uma por fatia da bisseção.
        slices: Dict[Tuple[str, str], List[int]] = {}
        for lo, hi, kind, exc in bad:
            reason = (
                "integração inativa ou sem coletor" if exc is None else _error_label(exc)
            )
            slices.setdefault((kind, reason), []).extend(range(lo, hi))
        return all(
            persist_raw_dead_letters(
                group.integration_id, group.stream, [group.events[i] for i in indices],
                error_kind=kind, reason=reason, ids=[group.ids[i] for i in indices],
                historical=group.historical,
            )
            for (kind, reason), indices in slices.items()
        )

    return await asyncio.to_thread(_write)


async def _isolate(
    group: _Group, partition: int, error: BaseException, state: _RetryState, drain: Any
) -> Optional[List[_Bad]]:
    """Parte o lote que esgotou as tentativas até achar o que falha sozinho; o
    resto é entregue (o dedupe da partição barra o que já tinha saído). Devolve as
    fatias que vão à DLQ, ou None se um rebalance interrompeu. Falha de
    dependência no meio do caminho sobe."""
    total = len(group.events)
    if total <= 1:
        return [(0, total, "processing_failed", error)]

    def _halves(lo: int, hi: int) -> List[Tuple[int, int]]:
        mid = (lo + hi) // 2
        return [(mid, hi), (lo, mid)]  # pilha: a metade da esquerda sai primeiro

    stack = _halves(0, total)
    bad: List[_Bad] = []
    failures = 0
    while stack:
        if drain.revoking:
            return None
        lo, hi = stack.pop()
        try:
            consumed = await process_group(
                group.integration_id, group.stream, group.events[lo:hi], partition,
                ids=group.ids[lo:hi], historical=group.historical,
            )
        except Exception as exc:  # noqa: BLE001
            if state.dependency_down(partition, exc):
                raise
            failures += 1
            if hi - lo > 1 and failures < _ISOLATION_MAX_FAILURES:
                stack.extend(_halves(lo, hi))
            else:
                bad.append((lo, hi, "processing_failed", exc))
            continue
        if not consumed:
            bad.append((lo, hi, "integration_unavailable", None))
    return bad


def _revoke_drain_timeout_s() -> float:
    """Quanto a revogação espera o lote em voo commitar (ADR-0018 Onda 3f): METADE
    do ``rebalance_timeout`` do grupo. Esperar mais que ele faz o coordenador
    expulsar justamente o membro que drena com correção — e o lote duplica."""
    from .kafka_transport import group_timeouts

    return group_timeouts()["rebalance_timeout_ms"] / 2000.0


def _revoke_drain(timeout_s: Optional[float] = None) -> Any:
    """Listener de rebalance que fecha a janela de duplicata da troca de dono.

    Sem ele, quando um processor entra ou sai do grupo, o lote em processamento
    terminava DEPOIS da revogação: o ``commit`` era recusado (partição não é mais
    deste processo), e o novo dono relia um lote que já tinha ido para a entrega —
    duplicata a cada escala, medida no gate de carga (14 mil eventos num rebalance
    de 2 processos). Com ele, a revogação (1) impede o laço de começar outro lote e
    (2) espera o lote em voo commitar, ainda como dono, antes de devolver a
    partição. Estourado o prazo, segue: o novo dono relê (at-least-once)."""
    from aiokafka import ConsumerRebalanceListener

    if timeout_s is None:
        timeout_s = _revoke_drain_timeout_s()

    class _RevokeDrain(ConsumerRebalanceListener):
        def __init__(self) -> None:
            self.revoking = False
            self._idle = asyncio.Event()
            self._idle.set()

        def busy(self) -> None:
            self._idle.clear()

        def done(self) -> None:
            self._idle.set()

        async def on_partitions_revoked(self, revoked: Any) -> None:
            if not revoked:
                return
            self.revoking = True
            try:
                await asyncio.wait_for(self._idle.wait(), timeout_s)
            except asyncio.TimeoutError:
                logger.warning(
                    "processor: lote em voo não terminou em %.0f s no rebalance — o "
                    "novo dono da partição o relê (duplicata possível)", timeout_s,
                )

        async def on_partitions_assigned(self, assigned: Any) -> None:
            self.revoking = False

    return _RevokeDrain()


async def run_raw_processor(stop_event: Optional[threading.Event] = None) -> None:
    from aiokafka import AIOKafkaConsumer

    from .. import daily_counts, metrics
    from .kafka_transport import _client_kwargs, group_timeouts, owns_partition
    from .raw import _ensure_raw_topic

    await asyncio.to_thread(_ensure_raw_topic)
    # Configuração por snapshot com last-known-good (ADR-0018 Onda 3b): um por
    # processo, vivo enquanto o consumer roda. Tira o Postgres do caminho de cada
    # lote e mantém o processamento de pé com o banco fora.
    from ..config_snapshot import ACTIVE, SnapshotCache

    ACTIVE.set(
        SnapshotCache(
            ttl_seconds=settings.CONFIG_SNAPSHOT_TTL_SECONDS,
            max_stale_seconds=settings.CONFIG_SNAPSHOT_MAX_STALE_SECONDS,
        )
    )
    # Idem para o enriquecimento: cliente do L2, L1 e consultas no ar valem entre lotes.
    from ..enrich import shared as enrich_shared

    enrich_state = enrich_shared.SharedState()
    enrich_shared.ACTIVE.set(enrich_state)
    consumer = AIOKafkaConsumer(
        **_client_kwargs(),
        group_id=settings.KAFKA_PROCESSOR_GROUP,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_partition_fetch_bytes=settings.KAFKA_MAX_REQUEST_BYTES,
        max_poll_interval_ms=settings.KAFKA_MAX_POLL_INTERVAL_MS,
        **group_timeouts(),
    )
    drain = _revoke_drain()
    consumer.subscribe([raw_topic()], listener=drain)
    await consumer.start()
    _touch(_READY_FILE)
    logger.info(
        "processor: consumindo topic=%s group=%s", raw_topic(), settings.KAFKA_PROCESSOR_GROUP
    )
    state = _RetryState()

    async def _lag() -> None:
        while True:
            await asyncio.sleep(max(1, settings.KAFKA_LAG_REFRESH_SECONDS))
            _touch(_HEARTBEAT_FILE)
            _arm_watchdog()
            try:
                assigned = consumer.assignment()
                if not assigned:
                    continue
                end = await consumer.end_offsets(assigned)
                for tp in assigned:
                    pos = await consumer.position(tp)
                    hw = end.get(tp)
                    if hw is not None and pos is not None:
                        metrics.RAW_CONSUMER_LAG.labels(partition=str(tp.partition)).set(
                            max(0, hw - pos)
                        )
            except Exception:  # pragma: no cover — lag é advisory
                pass

    _arm_watchdog()
    lag_task = asyncio.create_task(_lag())
    counts_task = asyncio.create_task(daily_counts.run_flusher())
    try:
        while not (stop_event is not None and stop_event.is_set()):
            for tp, resume_at in list(state.paused.items()):
                if not owns_partition(consumer, tp):
                    del state.paused[tp]  # a reatribuição já volta sem pausa
                elif _now() >= resume_at:
                    consumer.resume(tp)
                    del state.paused[tp]
            batches = await consumer.getmany(
                timeout_ms=1000, max_records=settings.RAW_PROCESSOR_MAX_RECORDS
            )
            _touch(_HEARTBEAT_FILE)
            for tp, msgs in batches.items():
                for group in _group_records(msgs):
                    if drain.revoking or not owns_partition(consumer, tp):
                        # Rebalance em curso ou partição já revogada: nenhum lote
                        # novo. Depois da reatribuição a posição volta ao último
                        # commit, então o que ficou aqui é relido por quem for dono.
                        break
                    drain.busy()
                    try:
                        done = await _handle_group(consumer, tp, group, state, drain, metrics)
                    finally:
                        drain.done()
                    if not done:
                        break  # o resto desta partição é relido depois
    finally:
        stall_watchdog.disarm()  # o drain abaixo não tem quem rearme
        for background in (lag_task, counts_task):
            background.cancel()
            try:
                await background
            except BaseException:  # pragma: no cover
                pass
        try:
            await consumer.stop()
        finally:
            await enrich_state.aclose()
            # Por último: a partição já foi devolvida, então um banco lento aqui
            # não segura o novo dono.
            await asyncio.to_thread(daily_counts.COUNTS.flush)


def _hold(consumer: Any, tp: Any, offset: int, delay: float, state: _RetryState) -> None:
    """Volta ao offset e pausa SÓ esta partição; o laço retoma quando vencer. Um
    ``sleep`` aqui parava todas as organizações do processo."""
    from .kafka_transport import safe_seek

    if safe_seek(consumer, tp, offset):
        consumer.pause(tp)
        state.paused[tp] = _now() + delay


def _hold_for_dependency(
    consumer: Any, tp: Any, group: _Group, state: _RetryState, exc: BaseException,
    metrics: Any,
) -> None:
    state.held_since.setdefault(tp.partition, _now())
    count = state.outages[tp.partition] = state.outages.get(tp.partition, 0) + 1
    delay = min(2.0 ** min(count, 10), _INFRA_BACKOFF_MAX_S)
    logger.warning(
        "processor: dependência indisponível (banco, Redis ou broker) — partição %s "
        "pausada por %.0f s; NÃO conta como tentativa nem vai à DLQ "
        "(integration=%s stream=%s offset=%s): %s",
        tp.partition, delay, group.integration_id, group.stream, group.first_offset,
        _error_label(exc),
    )
    metrics.RAW_PROCESSED.labels(outcome="infra").inc()
    _hold(consumer, tp, group.first_offset, delay, state)


async def _handle_group(
    consumer: Any, tp: Any, group: _Group, state: _RetryState, drain: Any, metrics: Any
) -> bool:
    """Processa um grupo e decide o offset. True = commitado (segue); False = a
    partição para aqui (pausada, ou revogada)."""

    from .kafka_transport import safe_commit

    async def _commit() -> None:
        # Partição revogada num rebalance durante o ciclo: não commita (o novo dono
        # relê; o dedupe absorve) em vez de derrubar o processo.
        await safe_commit(consumer, tp, group.last_offset + 1)

    if group.invalid:
        logger.error("processor: registro raw malformado (offset=%s) — descartado", group.first_offset)
        metrics.RAW_PROCESSED.labels(outcome="invalid").inc()
        await _commit()
        return True

    key = (tp.partition, group.first_offset)
    stream_key = (group.integration_id, group.stream)
    error: Optional[BaseException] = None
    consumed = False
    try:
        consumed = await process_group(
            group.integration_id, group.stream, group.events, tp.partition,
            ids=group.ids, historical=group.historical,
        )
    except Exception as exc:  # noqa: BLE001 — classificado abaixo
        if state.dependency_down(tp.partition, exc):
            _hold_for_dependency(consumer, tp, group, state, exc, metrics)
            return False
        error = exc

    bad: Optional[List[_Bad]] = []
    if error is None and consumed:
        state.last_ok = _now()
        state.failing.discard(stream_key)
    elif error is None:
        # O lote não foi processado: integração inativa/apagada ou coletor não
        # registrado. Commitar seria perda muda — vai à DLQ __raw__.
        bad = [(0, len(group.events), "integration_unavailable", None)]
    else:
        state.attempts[key] = state.attempts.get(key, 0) + 1
        limit = 1 if stream_key in state.failing else settings.KAFKA_MAX_DELIVERY_ATTEMPTS
        if state.attempts[key] <= limit:
            logger.warning(
                "processor: ciclo falhou integration=%s stream=%s offset=%s (tentativa %d): %s",
                group.integration_id, group.stream, group.first_offset,
                state.attempts[key], _error_label(error),
            )
            metrics.RAW_PROCESSED.labels(outcome="retry").inc()
            _hold(
                consumer, tp, group.first_offset,
                float(min(2 ** state.attempts[key], 30)), state,
            )
            return False
        try:
            bad = await _isolate(group, tp.partition, error, state, drain)
        except Exception as exc:  # noqa: BLE001 — ``_isolate`` só deixa subir dependência
            _hold_for_dependency(consumer, tp, group, state, exc, metrics)
            return False
        if bad is None:
            return False  # rebalance: sem commit, o dono da partição relê

    if bad and not await _persist_raw_dlq(group, bad):
        metrics.RAW_PROCESSED.labels(outcome="dlq_failed").inc()
        _hold(consumer, tp, group.first_offset, _DLQ_FAILURE_BACKOFF_S, state)
        return False

    dead = sum(hi - lo for lo, hi, _, _ in bad)
    if error is not None and bad:
        state.failing.add(stream_key)
    state.attempts.pop(key, None)
    state.outages.pop(tp.partition, None)
    state.held_since.pop(tp.partition, None)
    if dead:
        metrics.RAW_PROCESSED.labels(outcome="dlq").inc(dead)
    if len(group.events) > dead:
        metrics.RAW_PROCESSED.labels(outcome="ok").inc(len(group.events) - dead)
    await _commit()
    return True


async def _amain() -> None:
    stop_flag = threading.Event()
    task = asyncio.create_task(run_raw_processor(stop_event=stop_flag))
    sig_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, sig_event.set)
        except NotImplementedError:  # pragma: no cover
            signal.signal(sig, lambda *_: sig_event.set())
    await asyncio.wait(
        {task, asyncio.create_task(sig_event.wait())}, return_when=asyncio.FIRST_COMPLETED
    )
    if not task.done():
        logger.info("processor: sinal recebido — termina o lote em voo e sai")
        stop_flag.set()
        try:
            await asyncio.wait_for(task, timeout=_DRAIN_DEADLINE_S)
        except asyncio.TimeoutError:  # pragma: no cover
            task.cancel()
    elif task.exception() is not None:
        raise task.exception()


def main() -> None:
    from .dispatcher import _init_observability

    logging.basicConfig(level=logging.INFO)
    _init_observability()
    logger.info("processor: iniciando consumer do tópico raw")
    asyncio.run(_amain())


if __name__ == "__main__":  # pragma: no cover
    main()
