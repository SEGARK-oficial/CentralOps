"""Store-and-forward por destino no Kafka (ADR-0018 Onda 4a).

Destino fora do ar não pode virar linha no Postgres. Antes, cada lote de um
destino com o disjuntor aberto ia para a DLQ do banco, evento a evento: 24 h de
queda a 10k eps seriam ~864 milhões de linhas, e a volta do destino dependia de
um dreno manual. Agora o lote ESTACIONA num tópico próprio e sai sozinho quando o
destino volta:

* :func:`park` — o ``dispatcher`` grava o registro de entrega como veio, com
  ``acks=all``, no tópico ``<prefix>.deliver.parked`` e só então commita o offset
  do tópico de entrega. Cada destino cai sempre na MESMA partição do
  estacionamento (``crc32(destino) % partições``), o que mantém um destino fora
  do caminho dos outros.
* :func:`run_parked_consumer` — o drenador (grupo ``centralops-parked``, no
  mesmo processo do ``dispatcher``) tenta entregar cada lote estacionado. As
  partições drenam em PARALELO (até ``KAFKA_PARKED_MAX_INFLIGHT``): um destino
  lento ou com muito atraso não segura a volta dos outros. Numa partição, os
  registros do mesmo destino (e da mesma org) saem JUNTOS numa entrega
  (``KAFKA_PARKED_COALESCE_MAX_EVENTS``/``_BYTES``) e até
  ``KAFKA_PARKED_INFLIGHT_PER_PARTITION`` entregas ficam em voo: destino que
  cobra por REQUISIÇÃO não drena um registro de cada vez. O commit só avança
  pelo prefixo contíguo concluído, e destino com entrega em ordem segue um
  registro por vez. Com o destino ainda fora, o drenador volta o offset e PAUSA
  aquela partição por um ciclo do disjuntor; as outras seguem. Lote só sai
  do estacionamento entregue (commit), recusado como poison pelo próprio
  despacho (DLQ) ou esgotado: a entrega LEVANTOU ``KAFKA_PARKED_MAX_ATTEMPTS``
  vezes seguidas com o disjuntor fechado (DLQ ``parked_exhausted``) — sem esse
  teto, um lote que sempre levanta prendia a partição até a retenção o apagar.
  Destino FORA (disjuntor aberto) não conta: o lote espera no Kafka até a
  retenção do tópico. Lote de destino com entrega em ordem traz ``ord_seq``;
  tirá-lo do estacionamento libera o caminho direto do destino
  (``ordered.release``, Onda 4e).

A escolha (Questão 3 do ADR): pausar a partição do tópico de entrega só isola
destinos com uma partição para cada destino ativo, e grupo de consumo por destino
grande custa um grupo dinâmico por destino. O estacionamento tira o destino fora
do caminho no primeiro lote recusado, com uma cópia por lote estacionado.

Quanto cada destino tem estacionado (lotes, eventos e desde quando) fica num
contador no Redis (:func:`parked_state`), lido pela tela do destino. É um
retrato aproximado — uma queda entre o produce e o contador o desvia um lote —
e expira com a retenção do tópico. A verdade é o tópico.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Set

from ...core.config import settings

logger = logging.getLogger(__name__)


def parked_topic() -> str:
    return f"{settings.KAFKA_TOPIC_PREFIX}.{settings.KAFKA_PARKED_TOPIC}"


def destination_base(destination_id: str) -> int:
    """Partição-base estável do destino no estacionamento."""
    return zlib.crc32(str(destination_id).encode("utf-8"))


async def ensure_parked_topic() -> None:
    from .kafka_transport import _deliver_topic_configs, _ensure_topic, topic_size_configs

    configs = dict(_deliver_topic_configs())
    configs["retention.ms"] = str(int(settings.KAFKA_PARKED_RETENTION_MS))
    configs.update(topic_size_configs("parked"))
    await _ensure_topic(
        parked_topic(),
        int(settings.KAFKA_PARKED_PARTITIONS),
        int(settings.KAFKA_DELIVER_REPLICATION or 1),
        configs,
    )


# ── Quanto cada destino tem estacionado (para a tela) ────────────────────────


def _ledger_key(destination_id: str) -> str:
    return f"dataplane:parked:{destination_id}"


def _events_in(value: bytes) -> int:
    try:
        batch = json.loads(value).get("batch")
        return len(batch) if isinstance(batch, list) else 0
    except Exception:  # noqa: BLE001 — contagem é informativa
        return 0


def note_parked(destination_id: str, events: int) -> None:
    """+1 lote estacionado. Best-effort: nunca falha quem estacionou."""
    try:
        from ..observability_store import _redis

        key = _ledger_key(destination_id)
        pipe = _redis().pipeline()
        pipe.hincrby(key, "batches", 1)
        pipe.hincrby(key, "events", int(events))
        pipe.hsetnx(key, "since", f"{time.time():.3f}")
        pipe.pexpire(key, int(settings.KAFKA_PARKED_RETENTION_MS))
        pipe.execute()
    except Exception:  # noqa: BLE001
        logger.debug("parked: contador de estacionamento indisponível", exc_info=True)


def note_drained(destination_id: str, events: int, batches: int = 1) -> None:
    """−``batches`` lotes (entregues ou recusados como poison). Zerou: apaga o
    registro."""
    try:
        from ..observability_store import _redis

        r = _redis()
        key = _ledger_key(destination_id)
        pipe = r.pipeline()
        pipe.hincrby(key, "batches", -int(batches))
        pipe.hincrby(key, "events", -int(events))
        left, _ = pipe.execute()
        if int(left) <= 0:
            r.delete(key)
    except Exception:  # noqa: BLE001
        logger.debug("parked: contador de estacionamento indisponível", exc_info=True)


def parked_state(destination_id: str) -> Dict[str, Any]:
    """``{"batches", "events", "since"}`` do destino; zeros quando nada espera ou
    o Redis não responde (a tela não pode quebrar por causa disto)."""
    empty: Dict[str, Any] = {"batches": 0, "events": 0, "since": None}
    try:
        from ..observability_store import _redis

        raw = _redis().hgetall(_ledger_key(destination_id)) or {}
    except Exception:  # noqa: BLE001
        return empty
    try:
        batches = max(0, int(raw.get("batches") or 0))
    except (TypeError, ValueError):
        batches = 0
    if batches == 0:
        return empty
    try:
        events = max(0, int(raw.get("events") or 0))
    except (TypeError, ValueError):
        events = 0
    try:
        since: Optional[float] = float(raw["since"]) if raw.get("since") else None
    except (TypeError, ValueError):
        since = None
    return {"batches": batches, "events": events, "since": since}


async def park(value: bytes, destination_id: str, reason: str) -> bool:
    """Grava o registro de entrega no estacionamento e espera o ack. True = gravado
    (o chamador pode commitar o offset de entrega); False = não gravou (não
    commitar: o lote segue no tópico de entrega e é relido)."""
    from .. import metrics
    from .kafka_transport import _producer_thread

    def _produce() -> None:
        # ``_produce_value`` não sobe o producer sozinho (quem sobe é o
        # ``produce`` de entrega, e o processo do dispatcher não produz entrega).
        _producer_thread._ensure_started()
        _producer_thread._produce_value(
            str(destination_id),
            value,
            str(destination_id).encode("utf-8"),
            parked_topic(),
            spread=(destination_base(destination_id), 0),
        )

    try:
        await asyncio.to_thread(_produce)
    except Exception:  # noqa: BLE001 — o lote fica no tópico de entrega
        logger.exception(
            "data-plane: falha ao estacionar lote dest=%s (%s) — mantido no tópico de entrega",
            destination_id, reason,
        )
        return False
    metrics.PARKED.labels(reason=reason).inc()
    await asyncio.to_thread(note_parked, str(destination_id), _events_in(value))
    return True


#: Teto do expoente do backoff do drenador. ``float(2 ** n)`` levanta
#: ``OverflowError`` a partir de n = 1024, e a exceção saía de DENTRO do
#: tratamento da falha: a tarefa do lote morria e a partição era retomada depois
#: dele. 2 ** 16 s já passa de qualquer HOLD razoável.
_BACKOFF_MAX_EXPONENT = 16


def _retry_delay(attempt: int, hold: float) -> float:
    """Espera (s) antes de re-tentar um lote estacionado que falhou: 2, 4, 8…
    até ``hold``. Vale para qualquer número de tentativas."""
    exponent = max(0, min(int(attempt), _BACKOFF_MAX_EXPONENT))
    return min(float(2 ** exponent), float(hold))


#: Falhas seguidas de um GRUPO antes de voltar à entrega registro a registro: uma
#: falha transitória isolada não desfaz o agrupamento, e um grupo nunca vai
#: inteiro à DLQ por causa de um registro.
_GROUP_ATTEMPTS = 3

#: Registros pedidos ao broker por busca (somando as partições).
_FETCH_MAX_RECORDS = 500


@dataclass
class _Record:
    """Registro estacionado já decodificado, esperando a vez na partição."""

    offset: int
    dest_id: str
    org_id: Optional[int]
    batch: List[Dict[str, Any]]
    payload: Dict[str, Any]
    size: int
    ordered: bool


@dataclass
class _Lane:
    """Estado de UMA partição atribuída. Descartado inteiro na revogação."""

    tracker: Any
    limit: int
    queue: Deque[_Record] = field(default_factory=deque)
    #: Grupo em voo por tarefa.
    running: Dict[asyncio.Task, List[_Record]] = field(default_factory=dict)
    #: Concluídos à frente do ponto de commit: a releitura os pula.
    done: Set[int] = field(default_factory=set)
    #: Offsets que só saem sozinhos (o grupo deles falhou seguidas vezes).
    solo: Set[int] = field(default_factory=set)
    #: Offsets que fecham um grupo (bisseção de um grupo recusado).
    cut: Set[int] = field(default_factory=set)
    stamps: Dict[int, float] = field(default_factory=dict)
    held: bool = False
    #: Ocupa uma das ``KAFKA_PARKED_MAX_INFLIGHT`` vagas.
    active: bool = False

    def running_offsets(self) -> Set[int]:
        return {r.offset for group in self.running.values() for r in group}


async def run_parked_consumer(
    stop_event: Optional[threading.Event] = None,
    *,
    hold_seconds: Optional[float] = None,
) -> None:
    """Drenador do estacionamento. Cooperativo como o consumer de entrega: o
    ``stop_event`` faz o laço sair depois do registro corrente."""
    from aiokafka import AIOKafkaConsumer, ConsumerRebalanceListener

    from .. import circuit_breaker, metrics
    from ..delivery import BatchRejected
    from ..pipeline import DISPATCH_REDIS, _batch_org_id, dispatch_batch_to_destination
    from . import ordered
    from .kafka_transport import (
        OffsetTracker,
        _client_kwargs,
        decode_delivery,
        group_timeouts,
        owns_partition,
        safe_commit,
        safe_seek,
    )

    hold = float(hold_seconds if hold_seconds is not None else settings.KAFKA_PARKED_HOLD_SECONDS)
    await ensure_parked_topic()
    consumer = AIOKafkaConsumer(
        **_client_kwargs(),
        group_id=settings.KAFKA_PARKED_GROUP,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        max_partition_fetch_bytes=settings.KAFKA_MAX_REQUEST_BYTES,
        max_poll_interval_ms=settings.KAFKA_MAX_POLL_INTERVAL_MS,
        **group_timeouts(),
    )
    loop = asyncio.get_running_loop()
    timers: Dict[Any, asyncio.TimerHandle] = {}
    attempts: Dict[tuple, int] = {}
    max_attempts = max(0, int(settings.KAFKA_PARKED_MAX_ATTEMPTS or 0))
    split_after = min(_GROUP_ATTEMPTS, max_attempts or _GROUP_ATTEMPTS)
    max_partitions = max(1, int(settings.KAFKA_PARKED_MAX_INFLIGHT))
    per_partition = max(1, int(settings.KAFKA_PARKED_INFLIGHT_PER_PARTITION))
    max_events = max(1, int(settings.KAFKA_PARKED_COALESCE_MAX_EVENTS))
    max_bytes = max(1, int(settings.KAFKA_PARKED_COALESCE_MAX_BYTES))
    lanes: Dict[Any, _Lane] = {}
    #: Partições com registro na mão à espera de vaga, por ordem de chegada.
    waiting: Deque[Any] = deque()
    revoking = False

    def _stopping() -> bool:
        return stop_event is not None and stop_event.is_set()

    def _lane(tp: Any) -> _Lane:
        lane = lanes.get(tp)
        if lane is None:
            lane = lanes[tp] = _Lane(tracker=OffsetTracker(), limit=per_partition)
        return lane

    def _forget_partition(tp: Any) -> None:
        """A partição mudou de dono: o estado local morre e o gauge zera, senão
        o mesmo atraso é somado pelo dono antigo e pelo novo."""
        lanes.pop(tp, None)
        handle = timers.pop(tp, None)
        if handle is not None:
            handle.cancel()
        for key in [k for k in attempts if k[0] == tp.partition]:
            attempts.pop(key)
        metrics.PARKED_LAG.labels(partition=str(tp.partition)).set(0)
        metrics.PARKED_HEAD_AGE.labels(partition=str(tp.partition)).set(0)

    class _Rebalance(ConsumerRebalanceListener):
        async def on_partitions_revoked(self, revoked: Any) -> None:
            nonlocal revoking
            if not revoked:
                return
            revoking = True
            # O que está em voo termina e commita antes de a partição mudar de
            # dono (mesmo fechamento de janela de duplicata do dispatcher).
            pending = [t for tp in revoked if tp in lanes for t in lanes[tp].running]
            if pending:
                await asyncio.wait(
                    pending, timeout=group_timeouts()["rebalance_timeout_ms"] / 2000.0
                )
            for tp in revoked:
                _forget_partition(tp)

        async def on_partitions_assigned(self, assigned: Any) -> None:
            nonlocal revoking
            revoking = False

    consumer.subscribe([parked_topic()], listener=_Rebalance())
    await consumer.start()
    logger.info(
        "data-plane: drenador do estacionamento consumindo topic=%s group=%s",
        parked_topic(), settings.KAFKA_PARKED_GROUP,
    )

    def _flow(tp: Any) -> None:
        """Pausa o fetch da partição quando já há registro na mão para as vagas
        dela: a memória fica limitada e o resto espera no Kafka."""
        lane = lanes.get(tp)
        if lane is None or lane.held or not owns_partition(consumer, tp):
            return
        groups = per_partition if lane.active else 1
        events = sum(len(r.batch) for r in lane.queue)
        size = sum(r.size for r in lane.queue)
        if events >= max_events * groups or size >= max_bytes * groups:
            consumer.pause(tp)
        else:
            consumer.resume(tp)

    def _resume(tp: Any) -> None:
        timers.pop(tp, None)
        lane = lanes.get(tp)
        if lane is not None:
            lane.held = False
        if owns_partition(consumer, tp):
            consumer.resume(tp)

    def _rewind(tp: Any, lane: _Lane, group: List[_Record]) -> bool:
        """Volta o offset ao primeiro registro pendente que ninguém está
        entregando (``group`` é o que está desistindo). Todo grupo que sai de voo
        sem concluir passa por aqui ou volta para a fila: senão o offset dele
        fica para trás e nunca é relido."""
        in_flight = lane.running_offsets() - {r.offset for r in group}
        target = min(lane.tracker.pending(tp) - in_flight, default=None)
        return target is not None and safe_seek(consumer, tp, target)

    def _hold(tp: Any, group: List[_Record], delay: float) -> None:
        """Volta o offset e tira a partição do fetch por ``delay`` s: só os
        destinos dela esperam; as outras partições seguem drenando."""
        lane = lanes.get(tp)
        if lane is None or not _rewind(tp, lane, group):
            # Partição revogada num rebalance: o novo dono relê do último
            # commit; aqui não há o que pausar.
            return
        consumer.pause(tp)
        # O que estava na mão será relido a partir do offset que voltou.
        lane.queue.clear()
        lane.held = True
        # Uma entrega por vez até a primeira dar certo: é a sonda.
        lane.limit = 1
        old = timers.pop(tp, None)
        if old is not None:
            old.cancel()
        timers[tp] = loop.call_later(delay, _resume, tp)

    async def _drop_expired(assigned: Any) -> None:
        """Pendente que a retenção já apagou nunca será relido: sem soltar, o
        commit não passaria dele. Só o início do log decide que ele não existe."""
        if not any(lane.tracker.pending(tp) for tp, lane in lanes.items()):
            return
        begin = await consumer.beginning_offsets(assigned)
        for tp, lane in list(lanes.items()):
            have = lane.running_offsets() | {r.offset for r in lane.queue}
            gone = [o for o in lane.tracker.pending(tp) - have if o < begin.get(tp, 0)]
            for offset in gone:
                lane.tracker.done(tp, offset)
                attempts.pop((tp.partition, offset), None)
            if gone:
                logger.error(
                    "data-plane: %d lote(s) estacionado(s) da partição %s apagado(s) "
                    "pela retenção antes da entrega", len(gone), tp.partition,
                )
                await _commit(tp, lane)

    async def _lag() -> None:
        while True:
            await asyncio.sleep(max(1, settings.KAFKA_LAG_REFRESH_SECONDS))
            try:
                assigned = consumer.assignment()
                if not assigned:
                    continue
                end = await consumer.end_offsets(assigned)
                await _drop_expired(assigned)
                for tp in assigned:
                    pos = await consumer.position(tp)
                    # Revogada durante a consulta: o gauge já foi zerado.
                    if not owns_partition(consumer, tp):
                        continue
                    lane = lanes.get(tp)
                    pending = lane.tracker.pending(tp) if lane is not None else set()
                    # A posição de fetch corre à frente do que ainda está na mão.
                    if pending and pos is not None:
                        pos = min(pos, min(pending))
                    if end.get(tp) is not None and pos is not None:
                        lag = max(0, end[tp] - pos)
                        metrics.PARKED_LAG.labels(partition=str(tp.partition)).set(lag)
                        if lag == 0 and not pending:
                            metrics.PARKED_HEAD_AGE.labels(partition=str(tp.partition)).set(0)
            except Exception:  # pragma: no cover — lag é advisory
                pass

    lag_task = asyncio.create_task(_lag())
    # Um cliente Redis para o processo, como no consumer de entrega (Onda 3f).
    from ..celery_app import get_worker_redis

    shared_redis = get_worker_redis()
    redis_token = DISPATCH_REDIS.set(shared_redis)
    commit_lock = asyncio.Lock()

    async def _commit(tp: Any, lane: _Lane) -> None:
        """Commita o prefixo contíguo concluído da partição."""
        async with commit_lock:
            if lanes.get(tp) is not lane:
                return
            nxt = lane.tracker.commit_point(tp)
            if nxt is None:
                return
            lane.done = {o for o in lane.done if o >= nxt}
            lane.solo = {o for o in lane.solo if o >= nxt}
            lane.cut = {o for o in lane.cut if o >= nxt}
            lane.stamps = {o: t for o, t in lane.stamps.items() if o >= nxt}
            await safe_commit(consumer, tp, nxt)

    async def _conclude(tp: Any, lane: _Lane, group: List[_Record]) -> None:
        for record in group:
            lane.tracker.done(tp, record.offset)
            lane.done.add(record.offset)
            attempts.pop((tp.partition, record.offset), None)
        await _commit(tp, lane)

    async def _release_order(payload: Dict[str, Any], dest_id: str) -> None:
        seq = ordered.sequence_of(payload)
        if seq is None:
            return
        # Destino com entrega em ordem (Onda 4e): o último estacionado
        # saiu, o caminho direto volta. ANTES do commit: uma queda entre
        # os dois re-entrega este lote, nunca deixa a marca órfã.
        try:
            await ordered.release(shared_redis, dest_id, seq)
        except Exception:  # noqa: BLE001 — a marca sai no próximo lote
            logger.warning(
                "data-plane: não apaguei a marca de ordem dest=%s seq=%s",
                dest_id, seq, exc_info=True,
            )

    async def _exhausted_to_dlq(
        dest_id: str, batch: list, exc: BaseException, tries: int, offset: int
    ) -> bool:
        """Lote que esgotou as tentativas vai à DLQ do destino pelo MESMO caminho
        que o dispatcher usa para o evento que não cabe no tópico
        (``persist_batch_dlq``, uma linha por evento). True = gravado, o offset
        pode avançar; False = a DLQ não gravou e o lote segue estacionado."""
        # Só o TIPO do erro: a mensagem de uma exceção de entrega pode carregar
        # valores do evento ou da configuração do destino.
        detail = (
            f"lote estacionado esgotou {tries} tentativas de entrega no drenador "
            f"(KAFKA_PARKED_MAX_ATTEMPTS={max_attempts}) com o disjuntor do "
            f"destino fechado; último erro: {type(exc).__name__}. Corrija a causa "
            "e reprocesse pela DLQ."
        )
        logger.error(
            "data-plane: lote estacionado dest=%s offset=%s esgotou %d tentativas "
            "(%s) — DLQ (error_kind=parked_exhausted)",
            dest_id, offset, tries, type(exc).__name__,
        )
        try:
            from ..delivery import persist_batch_dlq
            from ..pipeline import _batch_org_id

            try:
                org_id = _batch_org_id(batch)
            except Exception:  # noqa: BLE001 — sem org a linha ainda é gravada
                org_id = None
            ok = await asyncio.to_thread(
                persist_batch_dlq,
                batch,
                destination_id=dest_id,
                error_kind="parked_exhausted",
                organization_id=org_id,
                error_detail=detail,
            )
        except Exception:  # noqa: BLE001 — sem DLQ o lote não sai do Kafka
            logger.exception(
                "data-plane: falha ao gravar na DLQ o lote estacionado esgotado dest=%s",
                dest_id,
            )
            return False
        return ok is True

    async def _drain(tp: Any, lane: _Lane, group: List[_Record]) -> None:
        """Entrega UM grupo. Registro só é concluído com a entrega ou a DLQ
        confirmadas; o resto volta ao tópico."""
        head = group[0]
        dest_id = head.dest_id
        batch = [event for record in group for event in record.batch]
        key = (tp.partition, head.offset)
        try:
            if len(group) > 1:
                await dispatch_batch_to_destination(dest_id, batch, split_on_reject=True)
            else:
                await dispatch_batch_to_destination(dest_id, batch)
        except BatchRejected:
            # O destino recusou o grupo inteiro, e um registro ruim basta para
            # isso: as metades voltam separadas até ele ficar sozinho e ir à DLQ.
            # Um a um, um registro ruim custaria uma requisição por registro.
            lane.cut.update((group[len(group) // 2 - 1].offset, group[-1].offset))
            if lane.held:
                _rewind(tp, lane, group)
            else:
                lane.queue.extendleft(reversed(group))
            return
        except circuit_breaker.BreakerOpen:
            # Destino FORA não é falha deste lote: não conta para o teto de
            # tentativas e ZERA a contagem (as falhas de antes eram do destino —
            # foi por elas que o disjuntor abriu). O lote espera no Kafka.
            for record in group:
                attempts.pop((tp.partition, record.offset), None)
            metrics.PARKED_DRAINED.labels(outcome="held").inc()
            _hold(tp, group, hold)
            return
        except Exception as exc:  # noqa: BLE001 — transitório: segue estacionado
            tries = attempts[key] = attempts.get(key, 0) + 1
            if len(group) > 1:
                if tries >= split_after:
                    lane.solo.update(r.offset for r in group)
                    attempts.pop(key, None)
            elif max_attempts > 0 and tries >= max_attempts:
                # A entrega deste lote levantou ``max_attempts`` vezes SEGUIDAS
                # sem o disjuntor abrir: o problema é o lote, não o destino.
                # Sem teto ele prendia a partição (e os outros destinos dela)
                # até a retenção do tópico o apagar em silêncio.
                if await _exhausted_to_dlq(dest_id, batch, exc, tries, head.offset):
                    await _release_order(head.payload, dest_id)
                    metrics.PARKED_DRAINED.labels(outcome="exhausted").inc()
                    await _conclude(tp, lane, group)
                    await asyncio.to_thread(note_drained, dest_id, len(batch))
                    return
                # DLQ fora (Postgres): nada concluído, o lote segue estacionado
                # e a próxima tentativa volta a oferecer a entrega primeiro.
                metrics.PARKED_DRAINED.labels(outcome="dlq_failed").inc()
                _hold(tp, group, hold)
                return
            delay = _retry_delay(tries, hold)
            logger.warning(
                "data-plane: lote estacionado dest=%s offset=%s (%d registro(s)) falhou "
                "(%s, tentativa %d) — segue estacionado, nova tentativa em %.0f s",
                dest_id, head.offset, len(group), type(exc).__name__, tries, delay,
            )
            metrics.PARKED_DRAINED.labels(outcome="retry").inc()
            _hold(tp, group, delay)
            return
        lane.limit = per_partition
        await _release_order(head.payload, dest_id)
        metrics.PARKED_DRAINED.labels(outcome="delivered").inc(len(group))
        await _conclude(tp, lane, group)
        await asyncio.to_thread(note_drained, dest_id, len(batch), len(group))

    def _take(lane: _Lane) -> List[_Record]:
        """Próximo grupo da fila: o registro mais antigo e os do mesmo destino e
        org que já estão na mão, até os tetos. Num destino de várias orgs elas
        chegam alternadas: juntar só os seguidos daria grupos de um. Vazio = a
        ordem do destino manda esperar o que está em voo."""
        head = lane.queue[0]
        for group in lane.running.values():
            if group[0].dest_id == head.dest_id and (head.ordered or group[0].ordered):
                return []
        taken = [lane.queue.popleft()]
        if head.ordered or head.offset in lane.solo:
            return taken
        events, size = len(head.batch), head.size
        skipped: List[_Record] = []
        while lane.queue and taken[-1].offset not in lane.cut:
            nxt = lane.queue[0]
            if nxt.ordered and nxt.dest_id == head.dest_id:
                break  # nada do destino passa à frente do lote em ordem
            # Org junto: o despacho decide tenancy e DLQ pelo 1º envelope.
            if (nxt.dest_id, nxt.org_id) != (head.dest_id, head.org_id) or nxt.offset in lane.solo:
                skipped.append(lane.queue.popleft())
                continue
            if events + len(nxt.batch) > max_events or size + nxt.size > max_bytes:
                break
            events += len(nxt.batch)
            size += nxt.size
            taken.append(lane.queue.popleft())
        lane.queue.extendleft(reversed(skipped))
        return taken

    def _pump(tp: Any) -> None:
        lane = lanes.get(tp)
        if lane is None or revoking or _stopping():
            return
        # Com partição esperando vaga, a que tem vaga não começa grupo novo:
        # esvazia, devolve e vai para o fim da fila.
        yielding = lane.active and bool(waiting)
        while not (yielding or lane.held) and lane.queue and len(lane.running) < lane.limit:
            if not lane.active:
                if sum(other.active for other in lanes.values()) >= max_partitions:
                    if tp not in waiting:
                        waiting.append(tp)
                    break
                lane.active = True
            group = _take(lane)
            if not group:
                break
            oldest = lane.stamps.get(min(lane.tracker.pending(tp)))
            if oldest is not None:
                # Idade do lote mais antigo ainda esperando nesta partição: o
                # alerta avisa antes de a retenção do tópico o apagar.
                metrics.PARKED_HEAD_AGE.labels(partition=str(tp.partition)).set(
                    max(0.0, time.time() - oldest)
                )
            task = asyncio.create_task(_drain(tp, lane, group))
            lane.running[task] = group
            task.add_done_callback(lambda t, tp=tp, lane=lane: _finished(tp, lane, t))
        _flow(tp)
        if lane.active and not lane.running:
            lane.active = False
            if lane.queue and tp not in waiting:
                waiting.append(tp)
            while waiting and sum(other.active for other in lanes.values()) < max_partitions:
                _pump(waiting.popleft())

    def _finished(tp: Any, lane: _Lane, task: asyncio.Task) -> None:
        group = lane.running.pop(task, [])
        if lanes.get(tp) is not lane:
            return
        failed = task.cancelled() or task.exception() is not None
        lost = [r for r in group if r.offset in lane.tracker.pending(tp)]
        if failed and lost:
            logger.error(
                "data-plane: drenagem da partição %s morreu no offset %s — o lote "
                "volta ao tópico, nova tentativa em %.0f s",
                tp.partition, lost[0].offset, hold,
                exc_info=None if task.cancelled() else task.exception(),
            )
            # Nada foi entregue nem commitado: volta o offset, senão o commit do
            # grupo seguinte cobriria este (perda muda). Partição já segurada
            # só volta o offset: a espera agendada continua valendo.
            try:
                if lane.held:
                    _rewind(tp, lane, group)
                else:
                    _hold(tp, group, hold)
            except Exception:  # noqa: BLE001 — consumer encerrando
                logger.debug(
                    "data-plane: não segurei a partição %s depois da falha",
                    tp.partition, exc_info=True,
                )
        elif failed:
            # Morreu DEPOIS do commit do próprio lote: nada a refazer.
            logger.warning(
                "data-plane: drenagem da partição %s falhou depois do commit — segue",
                tp.partition,
                exc_info=None if task.cancelled() else task.exception(),
            )
        _pump(tp)

    def _accept(tp: Any, msgs: List[Any]) -> bool:
        """Põe na fila da partição o que veio do broker, pulando o que já saiu
        ou está em voo (releitura depois de um seek). True = descartou registro
        inválido e há offset a commitar."""
        lane = _lane(tp)
        if lane.held:
            return False
        have = lane.running_offsets() | {r.offset for r in lane.queue}
        invalid = False
        for msg in msgs:
            if msg.offset in lane.done or msg.offset in have:
                continue
            lane.tracker.start(tp, msg.offset)
            try:
                payload = decode_delivery(msg.value)
                dest_id = payload["destination_id"]
                batch = payload["batch"]
                if not isinstance(dest_id, str) or not isinstance(batch, list):
                    raise ValueError("envelope sem destination_id/batch")
            except Exception:  # noqa: BLE001 — não veio do dispatcher: poison
                logger.exception(
                    "data-plane: registro estacionado inválido (offset=%s) — descartado",
                    msg.offset,
                )
                metrics.PARKED_DRAINED.labels(outcome="invalid").inc()
                lane.tracker.done(tp, msg.offset)
                lane.done.add(msg.offset)
                invalid = True
                continue
            try:
                org_id = _batch_org_id(batch)
            except Exception:  # noqa: BLE001 — envelope torto vai sem org
                org_id = None
            stamp = getattr(msg, "timestamp", None)
            if isinstance(stamp, (int, float)) and stamp > 0:
                lane.stamps[msg.offset] = stamp / 1000.0
            lane.queue.append(
                _Record(
                    offset=msg.offset,
                    dest_id=dest_id,
                    org_id=org_id,
                    batch=batch,
                    payload=payload,
                    size=len(msg.value),
                    ordered=payload.get("ordered") is True
                    or ordered.sequence_of(payload) is not None,
                )
            )
        return invalid

    try:
        while not _stopping():
            fetched = await consumer.getmany(timeout_ms=1000, max_records=_FETCH_MAX_RECORDS)
            # Sem ceder a vez entre buscar e registrar no tracker: um rebalance no
            # meio reabriria a partição do commit com registros de antes na mão, e
            # o commit deles cobriria os que ainda não saíram.
            dirty = []
            for tp, msgs in fetched.items():
                if _accept(tp, msgs):
                    dirty.append((tp, lanes[tp]))
                _pump(tp)
            for tp, lane in dirty:
                await _commit(tp, lane)
    finally:
        revoking = True  # saída por erro: nenhum grupo novo daqui em diante
        in_flight = [t for lane in lanes.values() for t in lane.running]
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)
        lag_task.cancel()
        for handle in timers.values():
            handle.cancel()
        try:
            await lag_task
        except BaseException:  # pragma: no cover
            pass
        DISPATCH_REDIS.reset(redis_token)
        try:
            await shared_redis.aclose()
        except Exception:  # pragma: no cover — encerramento best-effort
            pass
        await consumer.stop()


__all__ = [
    "destination_base",
    "ensure_parked_topic",
    "note_drained",
    "note_parked",
    "park",
    "parked_state",
    "parked_topic",
    "run_parked_consumer",
]
