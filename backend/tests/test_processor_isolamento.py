"""``processor``: erro de uma organização não atrasa as outras, dependência fora
não vira DLQ e o lote esgotado é isolado por evento."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import types
from collections import Counter

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import pytest
from aiokafka import errors as kafka_errors
from redis import exceptions as redis_errors
from sqlalchemy import create_engine, exc as sa_exc
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.collectors import daily_counts, delivery, metrics, pipeline
from backend.app.collectors.dataplane import processor as proc
from backend.app.collectors.dataplane import raw as raw_mod
from backend.app.core.config import settings
from backend.app.db import database, models


class _TP:
    def __init__(self, partition: int) -> None:
        self.partition = partition

    def __hash__(self):
        return self.partition

    def __eq__(self, other):
        return self.partition == other.partition


def _rec(offset, iid=1, stream="traffic", events=None):
    value = raw_mod.encode_raw(iid, stream, events or [{"o": offset}], received_at=0.0)
    return types.SimpleNamespace(offset=offset, value=value)


class _Log:
    """Consumer sobre um log por partição, com posição, ``pause`` e ``resume``.
    Cada volta entrega um registro por partição ativa e avança o relógio."""

    def __init__(self, records, stop, *, turns=2000, step=1.0, until=None):
        self.records = records
        self.stop_event, self.turns, self.step = stop, turns, step
        self.until = until
        self.now = 0.0
        self.pos = {tp: rs[0].offset for tp, rs in records.items()}
        self.paused: set = set()
        self.commits: list = []
        self.revoked: set = set()

    def subscribe(self, topics, listener=None):
        self.listener = listener

    async def start(self):
        pass

    async def stop(self):
        pass

    def assignment(self):
        return set(self.records) - self.revoked

    def pause(self, tp):
        self.paused.add(tp)

    def resume(self, tp):
        self.paused.discard(tp)

    def seek(self, tp, offset):
        self.pos[tp] = offset

    async def getmany(self, timeout_ms=0, max_records=None):
        await asyncio.sleep(0)
        self.turns -= 1
        self.now += self.step
        out = {}
        for tp, records in self.records.items():
            if tp in self.paused:
                continue
            pending = [r for r in records if r.offset >= self.pos[tp]]
            if pending:
                out[tp] = [pending[0]]
                self.pos[tp] = pending[0].offset + 1
        drained = not out and not self.paused
        if self.turns <= 0 or drained or (self.until and self.until()):
            self.stop_event.set()
        return out

    async def commit(self, offsets):
        for tp, off in offsets.items():
            self.commits.append((tp.partition, off))


def _run(monkeypatch, records, cycle, *, dlq=None, dlq_ok=True, **log_kwargs):
    import aiokafka

    stop = threading.Event()
    log = _Log(records, stop, **log_kwargs)
    monkeypatch.setattr(aiokafka, "AIOKafkaConsumer", lambda *a, **k: log)
    monkeypatch.setattr(raw_mod, "_ensure_raw_topic", lambda: None)
    monkeypatch.setattr(proc, "process_group", cycle)
    monkeypatch.setattr(proc, "_touch", lambda path: None)
    monkeypatch.setattr(proc, "_now", lambda: log.now)
    monkeypatch.setattr(settings, "KAFKA_LAG_REFRESH_SECONDS", 3600)
    if dlq is not None:
        monkeypatch.setattr(proc, "_integration_org", lambda iid: (True, iid * 10))

        def _persist(batch, **kw):
            dlq.append({"events": [e["event"] for e in batch], "batch": batch, **kw})
            return dlq_ok

        monkeypatch.setattr(delivery, "persist_batch_dlq", _persist)
    asyncio.run(proc.run_raw_processor(stop_event=stop))
    return log


@pytest.fixture(autouse=True)
def outcomes(monkeypatch):
    """Espião de ``collector_raw_processed_total``: ``{outcome: total}``."""
    totals: Counter = Counter()

    class _Spy:
        def labels(self, *, outcome):
            return types.SimpleNamespace(
                inc=lambda n=1: totals.update({outcome: n})
            )

    monkeypatch.setattr(metrics, "RAW_PROCESSED", _Spy())
    return totals


# ── 1. Uma organização não segura as outras ──────────────────────────────────


def test_failing_partition_waits_while_the_others_keep_going(monkeypatch):
    calls: list = []

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        calls.append((iid, partition))
        if iid == 1:
            raise RuntimeError("rota quebrada")
        return True

    slept: list = []
    real_sleep = asyncio.sleep

    async def _spy_sleep(delay, *a, **k):
        if delay:
            slept.append(delay)
        await real_sleep(0 if delay < 100 else delay)

    monkeypatch.setattr(proc.asyncio, "sleep", _spy_sleep)
    # O flusher das contagens diárias também dorme; só interessa o laço.
    monkeypatch.setattr(daily_counts, "run_flusher", lambda: asyncio.Event().wait())
    bad, good = _TP(0), _TP(1)
    log = _run(
        monkeypatch,
        {bad: [_rec(0, 1), _rec(1, 3)], good: [_rec(i, 2) for i in range(5)]},
        _cycle,
        dlq=[],
        step=0.0,  # o backoff nunca vence: a partição 0 fica pendente
        turns=20,
    )

    assert [c for c in log.commits if c[0] == 1] == [(1, i) for i in range(1, 6)]
    # Nada depois do lote pendente é processado nem commitado na partição dele.
    assert [c for c in calls if c[1] == 0] == [(1, 0)]
    assert [c for c in log.commits if c[0] == 0] == []
    assert [d for d in slept if d < 100] == [], "o laço dormiu esperando o retry"


def test_paused_partition_is_retried_after_the_backoff_and_then_commits(monkeypatch):
    at: list = []
    box: dict = {}

    async def _cycle(*a, **k):
        at.append(box["log"].now)
        if len(at) < 3:
            raise RuntimeError("transitório")
        return True

    tp = _TP(0)
    real_init = _Log.__init__

    def _init(self, *a, **k):
        real_init(self, *a, **k)
        box["log"] = self

    monkeypatch.setattr(_Log, "__init__", _init)
    log = _run(monkeypatch, {tp: [_rec(5)]}, _cycle, dlq=[])

    assert log.commits == [(0, 6)]
    assert at[1] - at[0] >= 2 and at[2] - at[1] >= 4


def test_failing_stream_blocks_the_partition_only_once_at_full_length(monkeypatch):
    """Limite do bloqueio dentro da partição: o primeiro lote gasta as tentativas
    todas; os seguintes do mesmo stream, uma só. Um sucesso zera."""
    calls: list = []

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        calls.append(events[0]["o"])
        if events[0]["o"] != 3:
            raise RuntimeError("sempre")
        return True

    monkeypatch.setattr(settings, "KAFKA_MAX_DELIVERY_ATTEMPTS", 3)
    tp = _TP(0)
    records = [_rec(0), _rec(1), _rec(3, 1), _rec(4)]
    dlq: list = []
    log = _run(monkeypatch, {tp: records}, _cycle, dlq=dlq)

    assert [calls.count(i) for i in (0, 1, 3, 4)] == [4, 2, 1, 4]
    assert [len(d["events"]) for d in dlq] == [1, 1, 1]
    assert log.commits == [(0, 1), (0, 2), (0, 4), (0, 5)]


# ── 2. Dependência fora não é tentativa ──────────────────────────────────────


def _routing_over_db_down():
    try:
        try:
            raise sa_exc.OperationalError("select", {}, Exception("fora"))
        except Exception as exc:
            raise pipeline.RoutingUnavailable("rotas indisponíveis") from exc
    except pipeline.RoutingUnavailable as wrapped:
        return wrapped


@pytest.mark.parametrize(
    "outage",
    [
        sa_exc.OperationalError("select", {}, Exception("fora")),
        _routing_over_db_down(),
        redis_errors.ConnectionError("fora"),
        redis_errors.TimeoutError("lento"),
        redis_errors.ResponseError("MISCONF Redis is configured to save RDB snapshots"),
        kafka_errors.KafkaConnectionError("fora"),
        kafka_errors.KafkaTimeoutError(),
    ],
    ids=lambda e: type(e).__name__,
)
def test_dependency_outage_holds_the_offset_without_spending_attempts(
    monkeypatch, outcomes, outage
):
    calls: list = []

    async def _cycle(*a, **k):
        calls.append(1)
        if len(calls) <= 15:  # mais que KAFKA_MAX_DELIVERY_ATTEMPTS
            raise outage
        return True

    dlq: list = []
    log = _run(monkeypatch, {_TP(0): [_rec(7)]}, _cycle, dlq=dlq, step=100.0)

    assert dlq == [] and log.commits == [(0, 8)] and len(calls) == 16
    assert outcomes == {"infra": 15, "ok": 1}


def _timeout_on(n, healthy_partition):
    """``TimeoutError`` só no evento ``n``; a partição 1 responde se saudável."""

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        if partition == 1 and not healthy_partition:
            raise TimeoutError
        if any(e.get("n") == n for e in events):
            raise TimeoutError
        return True

    return _cycle


def test_batch_that_only_looks_like_an_outage_goes_to_the_dlq(monkeypatch, outcomes):
    """Meia hora depois as outras partições processam: o banco está de pé, e quem
    estoura o prazo é o evento. Antes ele segurava a partição até a retenção."""
    dlq: list = []
    log = _run(
        monkeypatch,
        {
            _TP(0): [_rec(0, events=_numbered(4)), _rec(1)],
            _TP(1): [_rec(i, iid=2) for i in range(60)],
        },
        _timeout_on(2, True), dlq=dlq, step=100.0,
    )
    assert [e["n"] for d in dlq for e in d["events"]] == [2]
    assert (0, 1) in log.commits and (0, 2) in log.commits, "a partição tem de andar"
    assert outcomes["infra"] >= 5, "só depois da espera longa"


def test_long_outage_of_everything_never_reaches_the_dlq(monkeypatch):
    dlq: list = []
    log = _run(
        monkeypatch,
        {_TP(0): [_rec(0, events=_numbered(4))], _TP(1): [_rec(0, iid=2)]},
        _timeout_on(2, False), dlq=dlq, step=100.0, turns=500,
    )
    assert dlq == [] and log.commits == []


def test_dependency_backoff_is_capped(monkeypatch):
    delays: list = []
    monkeypatch.setattr(proc, "_hold", lambda c, tp, off, delay, state: delays.append(delay))

    async def _cycle(*a, **k):
        raise ConnectionError("fora")

    _run(monkeypatch, {_TP(0): [_rec(i) for i in range(12)]}, _cycle, dlq=[])
    assert delays[:4] == [2.0, 4.0, 8.0, 16.0] and max(delays) == 60.0


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("mapping"),
        sa_exc.DataError("insert", {}, Exception("valor")),
        redis_errors.ResponseError("WRONGTYPE"),
        kafka_errors.MessageSizeTooLargeError(),
    ],
    ids=lambda e: type(e).__name__,
)
def test_defect_of_the_batch_is_not_an_outage(exc):
    assert proc._is_infra_failure(exc) is False


# ── 3. Isolamento do evento culpado ──────────────────────────────────────────


def _poisoned(poison, calls, delivered):
    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        calls.append(len(events))
        if any(e["n"] in poison for e in events):
            raise ValueError("segredo-do-evento")
        delivered.extend(e["n"] for e in events)
        return True

    return _cycle


def _numbered(n):
    return [{"n": i} for i in range(n)]


def test_only_the_guilty_events_go_to_the_dlq(monkeypatch, outcomes):
    monkeypatch.setattr(settings, "KAFKA_MAX_DELIVERY_ATTEMPTS", 1)
    calls: list = []
    delivered: list = []
    dlq: list = []
    log = _run(
        monkeypatch, {_TP(0): [_rec(0, events=_numbered(20))]},
        _poisoned({7, 13}, calls, delivered), dlq=dlq,
    )

    assert [e["n"] for d in dlq for e in d["events"]] == [7, 13]
    assert sorted(delivered) == [i for i in range(20) if i not in (7, 13)]
    assert log.commits == [(0, 1)]
    assert outcomes == {"retry": 1, "ok": 18, "dlq": 2}
    (entry,) = dlq
    assert entry["organization_id"] == 10
    assert entry["error_kind"] == "processing_failed"
    assert entry["error_detail"] == "integration=1 stream=traffic: ValueError"
    assert "segredo-do-evento" not in json.dumps(dlq, default=str)


def test_batch_that_fails_entirely_stops_splitting(monkeypatch):
    monkeypatch.setattr(settings, "KAFKA_MAX_DELIVERY_ATTEMPTS", 0)
    calls: list = []
    dlq: list = []
    _run(
        monkeypatch, {_TP(0): [_rec(0, events=_numbered(2000))]},
        _poisoned(set(range(2000)), calls, []), dlq=dlq,
    )

    assert sorted(e["n"] for d in dlq for e in d["events"]) == list(range(2000))
    assert len(calls) < 3 * proc._ISOLATION_MAX_FAILURES


def test_outage_during_isolation_sends_nothing_to_the_dlq(monkeypatch):
    monkeypatch.setattr(settings, "KAFKA_MAX_DELIVERY_ATTEMPTS", 0)

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        if len(events) == 4:
            raise ValueError("lote")
        raise ConnectionError("fora")

    dlq: list = []
    log = _run(
        monkeypatch, {_TP(0): [_rec(0, events=_numbered(4))]}, _cycle, dlq=dlq,
        step=0.0, turns=5,
    )
    assert dlq == [] and log.commits == []


def test_rebalance_during_isolation_does_not_commit(monkeypatch):
    monkeypatch.setattr(settings, "KAFKA_MAX_DELIVERY_ATTEMPTS", 0)
    tasks: list = []

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        if len(events) < 4:
            log = box["listener"]
            tasks.append(asyncio.ensure_future(log.on_partitions_revoked({_TP(0)})))
            for _ in range(3):
                await asyncio.sleep(0)
        raise ValueError("lote")

    box: dict = {}
    real = _Log.subscribe

    def _subscribe(self, topics, listener=None):
        box["listener"] = listener
        real(self, topics, listener)

    monkeypatch.setattr(_Log, "subscribe", _subscribe)
    dlq: list = []
    log = _run(
        monkeypatch, {_TP(0): [_rec(0, events=_numbered(4))]}, _cycle, dlq=dlq,
        step=100.0, turns=4,
    )
    assert dlq == [] and log.commits == []


def test_dlq_that_does_not_write_holds_the_offset(monkeypatch):
    async def _inactive(*a, **k):
        return False

    dlq: list = []
    log = _run(
        monkeypatch, {_TP(0): [_rec(3)]}, _inactive, dlq=dlq, dlq_ok=False,
        step=100.0, turns=4,
    )
    assert len(dlq) >= 2 and log.commits == []


# ── 4. A linha da DLQ ────────────────────────────────────────────────────────


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    models.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", maker)
    with maker() as session:
        session.add(models.Organization(id=5, name="Org A", slug="org-a"))
        session.add(models.Integration(id=1, name="i", platform="p", organization_id=5))
        session.commit()
    return maker


def _group(events, ids=None, iid=1):
    return proc._Group(
        0, 0, iid, "traffic", events, ids or [""] * len(events), historical=True
    )


def _persist(group):
    bad = [(0, len(group.events), "processing_failed", ValueError("segredo"))]
    return asyncio.run(proc._persist_raw_dlq(group, bad))


def test_dlq_row_has_org_origin_and_the_whole_event(db):
    big = {"msg": "x" * (3 * 1024 * 1024), "nul": "a\x00b"}
    group = _group([big], ["vendor\x00" + "k" * 5000])
    assert _persist(group) and _persist(group)  # re-tentativa não duplica

    with db() as session:
        (row,) = session.query(models.DestinationDeadLetter).all()
    assert (row.destination_id, row.organization_id) == ("__raw__", 5)
    assert row.error_detail == "integration=1 stream=traffic: ValueError"
    assert len(row.event_id) < 100 and "\x00" not in row.event_id
    doc = json.loads(row.payload)
    assert doc["event"] == big, "o evento não pode ser truncado"
    assert doc["raw"] == {
        "integration_id": 1, "stream": "traffic",
        "msg_id": group.ids[0], "historical": True,
    }


def test_dlq_row_of_a_deleted_integration_says_so(db):
    assert _persist(_group([{"a": 1}], iid=999))
    with db() as session:
        (row,) = session.query(models.DestinationDeadLetter).all()
    assert row.organization_id is None
    assert "integração removida" in row.error_detail
