"""Drenador do estacionamento: lote que falha não some nem prende a partição.

Dois defeitos medidos numa instalação de produção, mais o teto que faltava:

1. **Backoff com overflow.** ``float(2 ** tentativas)`` levanta ``OverflowError``
   na tentativa 1024, de DENTRO do tratamento da falha. A tarefa do lote morria,
   a partição era retomada DEPOIS dele (sem voltar o offset) e o commit do lote
   seguinte o cobria: perda muda. O mesmo valia para qualquer morte inesperada
   da tarefa (``_finished`` só agendava a retomada).
2. **Lote que sempre levanta.** Era re-tentado para sempre e prendia a partição
   — e todo destino que divide essa partição — até a retenção do tópico o apagar.
   Agora, depois de ``KAFKA_PARKED_MAX_ATTEMPTS`` exceções SEGUIDAS com o
   disjuntor fechado, vai à DLQ do destino (``parked_exhausted``). Destino fora
   (disjuntor aberto) nunca vai à DLQ por esse teto.

Sem broker: o consumer é um dublê com partições, posição, pausa e commit.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio
import threading
import types
from typing import Callable, Dict, List, Optional

import pytest

from backend.app.collectors import circuit_breaker
from backend.app.collectors import delivery as _delivery
from backend.app.collectors import metrics as _metrics
from backend.app.collectors import pipeline
from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import ordered as _ordered
from backend.app.collectors.dataplane import parked
from backend.app.core.config import Settings, settings

_real_sleep = asyncio.sleep


# ── Dublês ───────────────────────────────────────────────────────────────────


class _ParkedConsumer:
    """Partições com fila, posição, pausa e commit — o que o drenador usa.

    ``poll`` é a espera entre varreduras quando não há nada a entregar; 0 só
    cede o controle ao loop (para os testes com centenas de re-tentativas)."""

    def __init__(self, records: Dict[int, List[bytes]], *, poll: float = 0.001) -> None:
        from aiokafka.structs import TopicPartition

        self.topic = parked.parked_topic()
        self.tps = {p: TopicPartition(self.topic, p) for p in records}
        self.records = records
        self.pos = {p: 0 for p in records}
        self.paused: set = set()
        self.commits: List[tuple] = []
        self.seeks: List[tuple] = []
        self._poll = poll

    async def start(self):
        pass

    async def stop(self):
        pass

    def assignment(self):
        return set(self.tps.values())

    def pause(self, *tps):
        for tp in tps:
            self.paused.add(tp.partition)

    def resume(self, *tps):
        for tp in tps:
            self.paused.discard(tp.partition)

    def seek(self, tp, offset):
        self.seeks.append((tp.partition, offset))
        self.pos[tp.partition] = offset

    async def commit(self, offsets):
        for tp, off in offsets.items():
            self.commits.append((tp.partition, off))

    async def end_offsets(self, tps):
        return {tp: len(self.records[tp.partition]) for tp in tps}

    async def position(self, tp):
        return self.pos[tp.partition]

    def subscribe(self, topics, listener=None):
        self.listener = listener

    async def getmany(self, *, timeout_ms=0, max_records=None):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_ms / 1000.0
        while True:
            out: dict = {}
            for p, recs in self.records.items():
                if p in self.paused:
                    continue
                while self.pos[p] < len(recs):
                    off = self.pos[p]
                    self.pos[p] += 1
                    out.setdefault(self.tps[p], []).append(
                        types.SimpleNamespace(
                            topic=self.topic, partition=p, offset=off, value=recs[off]
                        )
                    )
            if out or loop.time() >= deadline:
                return out
            await _real_sleep(self._poll)


class _Redis:
    async def aclose(self):
        pass


def _value(dest: str, n: int) -> bytes:
    return kt.encode_delivery(dest, [{"_centralops": {"event_id": f"{dest}-{n}"}}])


def _event_id(batch: list) -> str:
    return batch[0]["_centralops"]["event_id"]


def _install(
    monkeypatch,
    consumer: _ParkedConsumer,
    dispatch,
    dlq: list,
    *,
    dlq_ok: Optional[Callable[[], bool]] = None,
    redis=None,
) -> threading.Event:
    import aiokafka

    stop = threading.Event()
    monkeypatch.setattr(aiokafka, "AIOKafkaConsumer", lambda *a, **k: consumer)

    async def _noop():
        return None

    monkeypatch.setattr(parked, "ensure_parked_topic", _noop)
    monkeypatch.setattr(pipeline, "dispatch_batch_to_destination", dispatch)
    monkeypatch.setattr(settings, "KAFKA_LAG_REFRESH_SECONDS", 3600)
    # Um registro por entrega: aqui se testa o desfecho POR REGISTRO. O
    # agrupamento tem os testes dele em ``test_dataplane_parked_coalesce``.
    monkeypatch.setattr(settings, "KAFKA_PARKED_COALESCE_MAX_EVENTS", 1)
    monkeypatch.setattr(settings, "KAFKA_PARKED_INFLIGHT_PER_PARTITION", 1)
    client = redis if redis is not None else _Redis()
    monkeypatch.setattr("backend.app.collectors.celery_app.get_worker_redis", lambda: client)

    def _dlq(batch, *, destination_id, error_kind, organization_id=None, error_detail=None):
        dlq.append(
            {
                "batch": batch,
                "destination_id": destination_id,
                "error_kind": error_kind,
                "error_detail": error_detail,
                "commits_so_far": len(consumer.commits),
            }
        )
        return True if dlq_ok is None else dlq_ok()

    monkeypatch.setattr(_delivery, "persist_batch_dlq", _dlq)
    return stop


def _max_attempts(monkeypatch, value: int) -> None:
    """Ajusta o teto de tentativas QUANDO ele existe. Os testes do item 1 não
    dependem do teto: sem o setting (código anterior) o drenador já era sem
    teto, e é contra esse comportamento que eles precisam reprovar."""
    if hasattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS"):
        monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", value)


async def _drain_until(stop: threading.Event, done, timeout: float = 5.0, **kw) -> None:
    task = asyncio.create_task(parked.run_parked_consumer(stop_event=stop, **kw))
    deadline = asyncio.get_running_loop().time() + timeout
    while not done():
        if task.done():
            task.result()  # o drenador morreu: mostra o porquê
        if asyncio.get_running_loop().time() > deadline:
            stop.set()
            await task
            raise AssertionError("o drenador não terminou no prazo")
        await _real_sleep(0.005)
    stop.set()
    await task


# ── 1. Backoff sem overflow e tarefa que morre ───────────────────────────────


def test_retry_backoff_never_overflows():
    """2, 4, 8… até o HOLD, para QUALQUER número de tentativas. Antes,
    ``float(2 ** 1024)`` levantava ``OverflowError``."""
    assert parked._retry_delay(1, 30.0) == 2.0
    assert parked._retry_delay(4, 30.0) == 16.0
    assert parked._retry_delay(5, 30.0) == 30.0
    for attempt in (1023, 1024, 1025, 10**6):
        assert parked._retry_delay(attempt, 30.0) == 30.0
    assert parked._retry_delay(5000, 0.5) == 0.5


def test_batch_failing_past_1024_attempts_is_retried_not_skipped(monkeypatch):
    """Um lote que falha 1030 vezes (sem teto de tentativas) continua sendo o
    próximo da partição dele. Antes, a 1024ª falha estourava o backoff, a tarefa
    morria, a partição seguia para o lote seguinte e o commit dele cobria o
    lote que nunca foi entregue."""
    consumer = _ParkedConsumer({0: [_value("dest-a", 0), _value("dest-a", 1)]}, poll=0)
    delivered: List[str] = []
    failures = {"left": 1030}

    async def _dispatch(dest, batch):
        if _event_id(batch) == "dest-a-0" and failures["left"] > 0:
            failures["left"] -= 1
            raise ConnectionRefusedError("destino recusando")
        delivered.append(_event_id(batch))

    dlq: list = []
    stop = _install(monkeypatch, consumer, _dispatch, dlq)
    _max_attempts(monkeypatch, 0)
    asyncio.run(
        _drain_until(stop, lambda: (0, 2) in consumer.commits, timeout=30.0, hold_seconds=0.0)
    )

    assert delivered == ["dest-a-0", "dest-a-1"]
    assert consumer.commits == [(0, 1), (0, 2)]
    assert failures["left"] == 0 and dlq == []


class _DrainedMetric:
    """Fachada de ``PARKED_DRAINED`` que levanta UMA vez no desfecho escolhido:
    uma exceção inesperada de dentro do tratamento da falha."""

    def __init__(self, fail_on: Optional[str]) -> None:
        self.fail_on = fail_on
        self.seen: List[str] = []

    def labels(self, outcome):
        self.seen.append(outcome)
        if outcome == self.fail_on and self.seen.count(outcome) == 1:
            raise RuntimeError("métrica indisponível")
        return types.SimpleNamespace(inc=lambda *a, **k: None)


@pytest.mark.parametrize("how", ["cancelled", "error_inside_the_handler"])
def test_drain_task_that_dies_does_not_skip_the_batch(monkeypatch, how):
    """A tarefa de um lote termina de forma inesperada (cancelada por dentro do
    despacho, ou com uma exceção do próprio tratamento da falha). O lote NÃO foi
    entregue: o offset volta e ele é re-tentado. Antes, a partição era retomada
    depois dele e o commit do lote seguinte o cobria."""
    consumer = _ParkedConsumer({0: [_value("dest-a", 0), _value("dest-a", 1)]})
    delivered: List[str] = []
    calls = {"n": 0}

    async def _dispatch(dest, batch):
        calls["n"] += 1
        if calls["n"] == 1:
            if how == "cancelled":
                raise asyncio.CancelledError()
            raise ConnectionRefusedError("destino recusando")
        delivered.append(_event_id(batch))

    stop = _install(monkeypatch, consumer, _dispatch, [])
    if how == "error_inside_the_handler":
        monkeypatch.setattr(_metrics, "PARKED_DRAINED", _DrainedMetric(fail_on="retry"))
    asyncio.run(_drain_until(stop, lambda: (0, 2) in consumer.commits, hold_seconds=0.02))

    assert delivered == ["dest-a-0", "dest-a-1"]
    # O offset do lote que morreu voltou (uma vez) antes de qualquer commit.
    assert consumer.seeks == [(0, 0)]
    assert consumer.commits == [(0, 1), (0, 2)]


# ── 2. Teto de tentativas → DLQ ──────────────────────────────────────────────


def test_parked_max_attempts_default():
    assert Settings.model_fields["KAFKA_PARKED_MAX_ATTEMPTS"].default == 60


def test_batch_that_keeps_raising_goes_to_dlq_and_frees_the_partition(monkeypatch):
    """A entrega de um lote levanta sempre, com o disjuntor fechado. No teto de
    tentativas ele vai à DLQ do destino com ``parked_exhausted`` (pelo caminho
    de DLQ de lote que o dispatcher já usa) e o offset avança: o lote seguinte
    da partição sai. Antes ficava preso até a retenção apagar os dois."""
    consumer = _ParkedConsumer({0: [_value("dest-a", 0), _value("dest-a", 1)]})
    delivered: List[str] = []
    calls: List[str] = []

    async def _dispatch(dest, batch):
        calls.append(_event_id(batch))
        if _event_id(batch) == "dest-a-0":
            raise ValueError("lote que o destino nunca aceita")
        delivered.append(_event_id(batch))

    dlq: list = []
    stop = _install(monkeypatch, consumer, _dispatch, dlq)
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", 3)
    asyncio.run(_drain_until(stop, lambda: (0, 2) in consumer.commits, hold_seconds=0.01))

    assert calls == ["dest-a-0"] * 3 + ["dest-a-1"]
    assert delivered == ["dest-a-1"]
    (row,) = dlq
    assert row["destination_id"] == "dest-a" and row["error_kind"] == "parked_exhausted"
    assert [_event_id([e]) for e in row["batch"]] == ["dest-a-0"]
    # O motivo diz o que aconteceu e o tipo do erro — nunca a mensagem dele.
    assert "3 tentativas" in row["error_detail"] and "ValueError" in row["error_detail"]
    assert "nunca aceita" not in row["error_detail"]
    # Só commitou DEPOIS de a DLQ gravar.
    assert row["commits_so_far"] == 0
    assert consumer.commits == [(0, 1), (0, 2)]


def test_destination_down_never_goes_to_dlq_by_the_attempt_cap(monkeypatch):
    """Destino fora não é falha do lote. Disjuntor aberto (``held``) não conta e
    ZERA a contagem: seis exceções ao todo, com teto 3, mas nunca três seguidas
    sem o disjuntor abrir — o lote espera no Kafka e sai quando o destino volta."""
    consumer = _ParkedConsumer({0: [_value("dest-a", 0)]})
    script = ["err", "err", "open", "err", "err", "open", "open", "err", "err", "ok"]
    delivered: List[str] = []

    async def _dispatch(dest, batch):
        step = script.pop(0)
        if step == "err":
            raise ConnectionRefusedError("destino recusando")
        if step == "open":
            raise circuit_breaker.BreakerOpen(dest)
        delivered.append(_event_id(batch))

    dlq: list = []
    stop = _install(monkeypatch, consumer, _dispatch, dlq)
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", 3)
    asyncio.run(_drain_until(stop, lambda: consumer.commits, hold_seconds=0.01))

    assert script == [] and delivered == ["dest-a-0"]
    assert dlq == [] and consumer.commits == [(0, 1)]


def test_exhausted_batch_stays_parked_while_the_dlq_is_down(monkeypatch):
    """Invariante da Onda 0: nenhum offset avança sem entrega ou gravação
    durável. Com a DLQ recusando (Postgres fora), o lote esgotado segue
    estacionado e só commita quando a DLQ grava."""
    consumer = _ParkedConsumer({0: [_value("dest-a", 0)]})
    calls = {"n": 0}

    async def _dispatch(dest, batch):
        calls["n"] += 1
        raise ValueError("lote que o destino nunca aceita")

    dlq: list = []
    answers = [False, True]
    stop = _install(monkeypatch, consumer, _dispatch, dlq, dlq_ok=lambda: answers.pop(0))
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", 2)
    asyncio.run(_drain_until(stop, lambda: consumer.commits, hold_seconds=0.01))

    # Tentativa 1 re-tenta; a 2 esgota e a DLQ recusa; a 3 esgota e a DLQ grava.
    assert calls["n"] == 3
    assert [row["commits_so_far"] for row in dlq] == [0, 0]
    assert consumer.commits == [(0, 1)]


def test_exhausted_ordered_batch_releases_the_mark_before_the_commit(monkeypatch):
    """Destino com entrega em ordem: o último estacionado saindo para a DLQ
    libera o caminho direto como se tivesse sido entregue — senão a marca ficava
    órfã e o destino estacionava tudo até ela expirar."""
    last = "dataplane:ordered:dest-ord:last"
    log: list = []

    class _OrderRedis(_Redis):
        def __init__(self) -> None:
            self.kv = {last: "1"}

        async def eval(self, script, numkeys, key, arg):
            log.append(("release", arg))
            if self.kv.get(key) == arg:
                del self.kv[key]
                return 1
            return 0

    class _Logged(_ParkedConsumer):
        async def commit(self, offsets):
            log.append(("commit", list(offsets.values())[0]))
            await super().commit(offsets)

    base = kt.encode_delivery("dest-ord", [{"_centralops": {"event_id": "o-0"}}], ordered=True)
    consumer = _Logged({0: [_ordered.stamp(base, 1)]})

    async def _dispatch(dest, batch):
        raise ValueError("lote que o destino nunca aceita")

    dlq: list = []
    redis = _OrderRedis()
    stop = _install(monkeypatch, consumer, _dispatch, dlq, redis=redis)
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", 2)
    asyncio.run(_drain_until(stop, lambda: consumer.commits, hold_seconds=0.01))

    assert [row["error_kind"] for row in dlq] == ["parked_exhausted"]
    assert log == [("release", "1"), ("commit", 1)]
    assert last not in redis.kv
