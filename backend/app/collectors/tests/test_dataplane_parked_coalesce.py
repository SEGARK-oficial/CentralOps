"""Dreno de destino lento por REQUISIÇÃO: agrupar, ter vários em voo e não perder.

Numa instalação de produção, um destino a 1,6 s por requisição drenava um
registro por vez e a retenção do tópico apagava o excedente. O drenador agora
junta registros seguidos do mesmo destino e mantém vários grupos em voo; estes
testes travam o que não pode mudar: commit só do prefixo concluído, nenhum
registro perdido ou pulado, ordem de quem pede ordem e DLQ só do registro ruim.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio
import types
from typing import List
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.collectors import circuit_breaker
from backend.app.collectors import delivery as _delivery
from backend.app.collectors import metrics as _metrics
from backend.app.collectors import pipeline
from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import parked
from backend.app.collectors.output.base import DeliveryResult, RejectedEvent
from backend.app.collectors.tests.test_dataplane_parked_drain import (
    _drain_until,
    _install,
    _ParkedConsumer,
)
from backend.app.collectors.tests.test_fase2_delivery import (  # noqa: F401 — fixtures
    seeded_destination,
    seeded_org_destination,
    static_db,
)
from backend.app.core.config import Settings, settings

_real_sleep = asyncio.sleep


def _value(dest: str, *ids: str, org: int | None = None, ordered: bool = False) -> bytes:
    meta = {} if org is None else {"organization_id": org}
    batch = [{"_centralops": {"event_id": i, **meta}} for i in ids]
    return kt.encode_delivery(dest, batch, ordered=ordered)


def _ids(batch: list) -> List[str]:
    return [e["_centralops"]["event_id"] for e in batch]


def _setup(monkeypatch, consumer, dispatch, dlq=None, *, events=500, inflight=4, **kw):
    """Como o ``_install`` do teste do drenador, com o agrupamento LIGADO."""
    stop = _install(monkeypatch, consumer, dispatch, [] if dlq is None else dlq, **kw)
    monkeypatch.setattr(settings, "KAFKA_PARKED_COALESCE_MAX_EVENTS", events)
    monkeypatch.setattr(settings, "KAFKA_PARKED_INFLIGHT_PER_PARTITION", inflight)
    return stop


def _run(stop, done, **kw):
    kw.setdefault("hold_seconds", 0.01)
    asyncio.run(_drain_until(stop, done, **kw))


def _committed(consumer, partition: int, offset: int):
    return lambda: (partition, offset) in consumer.commits


def test_defaults():
    fields = Settings.model_fields
    assert fields["KAFKA_PARKED_INFLIGHT_PER_PARTITION"].default == 4
    assert fields["KAFKA_PARKED_COALESCE_MAX_EVENTS"].default == 500
    assert fields["KAFKA_PARKED_COALESCE_MAX_BYTES"].default == 1024 * 1024


@pytest.mark.parametrize(
    "events,max_bytes,expected",
    [
        (500, 1 << 20, [["e0", "e1", "e2", "e3", "e4"]]),
        (2, 1 << 20, [["e0", "e1"], ["e2", "e3"], ["e4"]]),
        (500, 1, [["e0"], ["e1"], ["e2"], ["e3"], ["e4"]]),
    ],
    ids=["junta_tudo", "teto_de_eventos", "teto_de_bytes"],
)
def test_consecutive_records_go_out_together_up_to_the_caps(
    monkeypatch, events, max_bytes, expected
):
    consumer = _ParkedConsumer({0: [_value("d", f"e{n}") for n in range(5)]})
    calls: list = []

    async def _dispatch(dest, batch, **kw):
        calls.append(_ids(batch))

    stop = _setup(monkeypatch, consumer, _dispatch, events=events, inflight=1)
    monkeypatch.setattr(settings, "KAFKA_PARKED_COALESCE_MAX_BYTES", max_bytes)
    _run(stop, _committed(consumer, 0, 5))

    assert calls == expected


def test_other_destination_or_org_is_never_mixed_into_a_group(monkeypatch):
    """O despacho decide tenancy e DLQ pelo 1º envelope: juntar orgs vazaria o
    evento de uma no destino da outra."""
    consumer = _ParkedConsumer(
        {
            0: [
                _value("a", "a1", org=1),
                _value("a", "a2", org=1),
                _value("a", "a3", org=2),
                _value("b", "b1", org=2),
            ]
        }
    )
    calls: list = []

    async def _dispatch(dest, batch, **kw):
        calls.append((dest, _ids(batch)))

    stop = _setup(monkeypatch, consumer, _dispatch, inflight=1)
    _run(stop, _committed(consumer, 0, 4))

    assert calls == [("a", ["a1", "a2"]), ("a", ["a3"]), ("b", ["b1"])]


def test_interleaved_orgs_still_go_out_in_groups(monkeypatch):
    """Destino compartilhado recebe as orgs alternadas: juntar só os registros
    seguidos daria uma requisição por registro."""
    values = [_value("ch", f"o{o}-{n}", org=o) for n in range(10) for o in (1, 2, 3)]
    consumer = _ParkedConsumer({0: values})
    calls: list = []

    async def _dispatch(dest, batch, *, split_on_reject=False):
        ids = _ids(batch)
        calls.append(ids)
        await _real_sleep(0)
        if "o2-4" in ids and split_on_reject:
            raise _delivery.BatchRejected(dest)

    stop = _setup(monkeypatch, consumer, _dispatch)
    _run(stop, _committed(consumer, 0, 30))

    assert all(len({i.split("-")[0] for i in ids}) == 1 for ids in calls)  # nunca mistura org
    assert [f"o1-{n}" for n in range(10)] in calls
    assert [f"o3-{n}" for n in range(10)] in calls
    delivered = [i for ids in calls if "o2-4" not in ids for i in ids] + ["o2-4"]
    assert sorted(delivered) == sorted(f"o{o}-{n}" for n in range(10) for o in (1, 2, 3))
    assert ["o2-4"] in calls and len(calls) <= 2 + 9


def test_group_does_not_overtake_an_ordered_record_of_the_destination(monkeypatch):
    consumer = _ParkedConsumer(
        {0: [_value("a", "a1", org=1), _value("b", "b1", org=1), _value("a", "a2", org=1, ordered=True),
             _value("a", "a3", org=1)]}
    )
    calls: list = []

    async def _dispatch(dest, batch, **kw):
        calls.append(_ids(batch))
        await _real_sleep(0)

    stop = _setup(monkeypatch, consumer, _dispatch)
    _run(stop, _committed(consumer, 0, 4))

    assert [c for c in calls if c != ["b1"]] == [["a1"], ["a2"], ["a3"]]


def test_several_groups_in_flight_commit_only_the_contiguous_prefix(monkeypatch):
    """O 2º e o 3º grupo terminam antes do 1º: nada é commitado até ele sair."""
    consumer = _ParkedConsumer({0: [_value("d", f"e{n}") for n in range(3)]})
    release = None
    finished: list = []
    commits_while_blocked: list = []

    async def _dispatch(dest, batch, **kw):
        nonlocal release
        release = release or asyncio.Event()
        if _ids(batch) == ["e0"]:
            await asyncio.wait_for(release.wait(), 2)
        else:
            finished.extend(_ids(batch))
            if len(finished) == 2:
                await _real_sleep(0.02)
                commits_while_blocked.extend(consumer.commits)
                release.set()

    stop = _setup(monkeypatch, consumer, _dispatch, events=1, inflight=3)
    _run(stop, _committed(consumer, 0, 3))

    assert sorted(finished) == ["e1", "e2"]
    # (0, 0) é "nada concluído ainda": o offset commitado é o próximo a ler.
    assert commits_while_blocked == [(0, 0)]
    assert consumer.commits == [(0, 0), (0, 3)]


@pytest.mark.parametrize("failure", ["error", "breaker"])
def test_failed_group_is_retried_and_the_done_one_is_not_redelivered(monkeypatch, failure):
    consumer = _ParkedConsumer({0: [_value("d", f"e{n}") for n in range(4)]})
    delivered: list = []
    left = {"n": 1}

    async def _dispatch(dest, batch, **kw):
        if "e0" in _ids(batch) and left["n"]:
            left["n"] -= 1
            await _real_sleep(0.02)  # o grupo seguinte conclui antes
            if failure == "breaker":
                raise circuit_breaker.BreakerOpen(dest)
            raise ConnectionRefusedError("fora")
        delivered.extend(_ids(batch))

    stop = _setup(monkeypatch, consumer, _dispatch, events=2, inflight=2)
    _run(stop, _committed(consumer, 0, 4))

    assert sorted(delivered) == ["e0", "e1", "e2", "e3"]
    assert consumer.seeks == [(0, 0)]
    assert consumer.commits == [(0, 0), (0, 4)]


def test_group_that_keeps_raising_splits_and_only_the_bad_record_goes_to_dlq(monkeypatch):
    """Um grupo nunca vai inteiro à DLQ: depois das falhas seguidas ele volta à
    entrega por registro, e o teto de tentativas é de cada um."""
    consumer = _ParkedConsumer({0: [_value("d", i) for i in ("ok0", "bad", "ok1")]})
    delivered: list = []

    async def _dispatch(dest, batch, **kw):
        if "bad" in _ids(batch):
            raise ValueError("o formatter quebra neste evento")
        delivered.extend(_ids(batch))

    dlq: list = []
    stop = _setup(monkeypatch, consumer, _dispatch, dlq)
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_ATTEMPTS", 4)
    _run(stop, _committed(consumer, 0, 3))

    assert sorted(delivered) == ["ok0", "ok1"]
    assert [_ids(row["batch"]) for row in dlq] == [["bad"]]


def test_refused_group_isolates_only_the_bad_record(monkeypatch, static_db, seeded_destination):  # noqa: F811
    """De ponta a ponta com o despacho real: o sink recusa o lote INTEIRO por
    causa de um evento (4xx do ClickHouse). Só esse evento vai à DLQ."""
    consumer = _ParkedConsumer(
        {0: [_value(seeded_destination, i) for i in ("ok0", "bad", "ok1")]}
    )
    sent: list = []
    rejected: list = []

    async def _send(chunk):
        ids = _ids(chunk)
        sent.append(ids)
        if "bad" not in ids:
            return DeliveryResult.ok(len(ids))
        return DeliveryResult(
            accepted=0,
            rejected=[
                RejectedEvent(event_id=i, reason="400", error_kind="schema_rejected", retryable=False)
                for i in ids
            ],
        )

    target = AsyncMock()
    target.send_batch.side_effect = _send
    real_dispatch = pipeline.dispatch_batch_to_destination
    stop = _setup(monkeypatch, consumer, real_dispatch)
    import fakeredis.aioredis as fakeredis_aio

    redis = fakeredis_aio.FakeRedis(decode_responses=True)
    monkeypatch.setattr("backend.app.collectors.celery_app.get_worker_redis", lambda: redis)

    def _rejected(dest_config, rej, batch):
        rejected.append([r.event_id for r in rej])
        return True

    monkeypatch.setattr(_delivery, "persist_rejected_to_dlq", _rejected)
    with patch(
        "backend.app.collectors.output.destination_cache.get_destination",
        new_callable=AsyncMock,
        return_value=target,
    ):
        # Despacho real (banco em thread): prazo folgado para máquina carregada.
        _run(stop, _committed(consumer, 0, 3), timeout=30.0)

    assert sent[0] == ["ok0", "bad", "ok1"]
    assert sorted(i for ids in sent[1:] if "bad" not in ids for i in ids) == ["ok0", "ok1"]
    assert rejected == [["bad"]]


def test_refused_group_is_bisected_not_resent_one_by_one(monkeypatch):
    """Um registro ruim em 64: ~2·log2(64) requisições até isolá-lo, e não 64 (o
    destino que cobra por requisição travaria de novo)."""
    ids = [f"e{i:02d}" for i in range(64)]
    consumer = _ParkedConsumer({0: [_value("ch-a", i) for i in ids]})
    sent: list = []

    async def _dispatch(dest, batch, *, split_on_reject=False):
        group = _ids(batch)
        sent.append(group)
        await _real_sleep(0)
        if "e37" in group and split_on_reject:
            raise _delivery.BatchRejected(dest)

    stop = _setup(monkeypatch, consumer, _dispatch)
    _run(stop, _committed(consumer, 0, 64))

    assert sent[0] == ids
    assert ["e37"] in sent
    assert len(sent) <= 13
    delivered = [i for group in sent if "e37" not in group for i in group]
    assert sorted(delivered) == [i for i in ids if i != "e37"]  # cada bom, uma vez só


def test_ordered_destination_goes_one_at_a_time_and_in_order(monkeypatch):
    consumer = _ParkedConsumer({0: [_value("d", f"e{n}", ordered=True) for n in range(4)]})
    calls: list = []
    running = {"now": 0, "max": 0}
    fail = {"e1": 1}

    async def _dispatch(dest, batch, **kw):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        try:
            await _real_sleep(0.01)
            if fail.pop(_ids(batch)[0], 0):
                raise ConnectionRefusedError("fora")
            calls.append(_ids(batch))
        finally:
            running["now"] -= 1

    stop = _setup(monkeypatch, consumer, _dispatch)
    _run(stop, _committed(consumer, 0, 4))

    assert calls == [["e0"], ["e1"], ["e2"], ["e3"]]
    assert running["max"] == 1


def test_busy_partition_yields_the_slot_to_the_waiting_one(monkeypatch):
    """Vaga única e partição 0 com muito atraso: a 1 não espera a 0 esvaziar."""
    consumer = _ParkedConsumer(
        {0: [_value("a", f"a{n}") for n in range(6)], 1: [_value("b", "b0")]}
    )
    order: list = []

    async def _dispatch(dest, batch, **kw):
        await _real_sleep(0.005)
        order.extend(_ids(batch))

    stop = _setup(monkeypatch, consumer, _dispatch, events=1, inflight=1)
    monkeypatch.setattr(settings, "KAFKA_PARKED_MAX_INFLIGHT", 1)
    _run(stop, lambda: len(order) == 7)

    assert order.index("b0") < 3


@pytest.mark.parametrize("late", ["rejected", "died"])
def test_earlier_group_failing_while_the_partition_is_held_is_not_lost(monkeypatch, late):
    """O grupo seguinte segura a partição primeiro; o anterior só depois é
    recusado (ou a tarefa dele morre). O offset tem de voltar até ele."""
    consumer = _ParkedConsumer({0: [_value("d", f"e{n}") for n in range(4)]})
    delivered: list = []
    seen: list = []

    async def _dispatch(dest, batch, **kw):
        ids = _ids(batch)
        if ids == ["e0", "e1"] and ids not in seen:
            seen.append(ids)
            await _real_sleep(0.03)  # a partição já está segurada
            if late == "died":
                raise asyncio.CancelledError()
            raise _delivery.BatchRejected(dest)
        if ids == ["e2", "e3"] and ids not in seen:
            seen.append(ids)
            raise ConnectionRefusedError("fora")
        delivered.extend(ids)

    stop = _setup(monkeypatch, consumer, _dispatch, events=2, inflight=2)
    _run(stop, _committed(consumer, 0, 4), hold_seconds=0.1)

    assert sorted(delivered) == ["e0", "e1", "e2", "e3"]


def test_offset_removed_by_retention_does_not_stall_the_commit(monkeypatch):
    class _Expiring(_ParkedConsumer):
        """A retenção apaga o offset 0 depois da primeira falha dele."""

        first = 0

        def seek(self, tp, offset):
            super().seek(tp, offset)
            self.first = 1
            self.pos[tp.partition] = 1

        async def beginning_offsets(self, tps):
            return {tp: self.first for tp in tps}

    consumer = _Expiring({0: [_value("d", "e0"), _value("d", "e1")]})

    async def _dispatch(dest, batch, **kw):
        if "e0" in _ids(batch):
            raise ConnectionRefusedError("fora")

    stop = _setup(monkeypatch, consumer, _dispatch, events=1, inflight=1)
    monkeypatch.setattr(settings, "KAFKA_LAG_REFRESH_SECONDS", 1)
    _run(stop, _committed(consumer, 0, 2))


class _Gauge:
    def __init__(self) -> None:
        self.values: dict = {}

    def labels(self, **labels):
        key = labels["partition"]
        return types.SimpleNamespace(set=lambda v: self.values.__setitem__(key, v))


def test_revoked_partition_zeroes_its_gauges(monkeypatch):
    """Sem zerar, o atraso da partição é somado pelo dono antigo e pelo novo."""
    lag, age = _Gauge(), _Gauge()
    monkeypatch.setattr(_metrics, "PARKED_LAG", lag)
    monkeypatch.setattr(_metrics, "PARKED_HEAD_AGE", age)
    consumer = _ParkedConsumer({3: [_value("d", "e0")]})

    async def _dispatch(dest, batch, **kw):
        raise circuit_breaker.BreakerOpen(dest)

    stop = _setup(monkeypatch, consumer, _dispatch)

    async def _main():
        task = asyncio.create_task(
            parked.run_parked_consumer(stop_event=stop, hold_seconds=600)
        )
        while not consumer.seeks:
            await _real_sleep(0.005)
        lag.values["3"], age.values["3"] = 9, 900.0
        await consumer.listener.on_partitions_revoked(set(consumer.tps.values()))
        stop.set()
        await task

    asyncio.run(_main())

    assert lag.values == {"3": 0} and age.values == {"3": 0}


# ── DLQ que não grava não conclui o lote ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["destination_missing", "cross_tenant_destination"])
async def test_dispatch_raises_when_the_batch_dlq_is_not_written(
    static_db, seeded_org_destination, monkeypatch, path  # noqa: F811
):
    """Antes o retorno era ignorado: o chamador commitava e o lote sumia."""
    dest = seeded_org_destination if path == "cross_tenant_destination" else "nao-existe"
    kinds: list = []

    def _down(batch, **kw):
        kinds.append(kw["error_kind"])
        return False

    monkeypatch.setattr(_delivery, "persist_batch_dlq", _down)
    batch = [{"_centralops": {"event_id": "e", "organization_id": 1}}]
    with pytest.raises(_delivery.TransientDeliveryError):
        await pipeline.dispatch_batch_to_destination(dest, batch)
    assert kinds == [path]


def test_ordered_record_is_not_grouped_with_the_unordered_one_behind_it(monkeypatch):
    """A ordem foi desligada no meio do backlog: o registro numerado ainda sai
    sozinho, com a marca dele."""
    consumer = _ParkedConsumer({0: [_value("d", "e0", ordered=True), _value("d", "e1")]})
    calls: list = []

    async def _dispatch(dest, batch, **kw):
        calls.append(_ids(batch))

    stop = _setup(monkeypatch, consumer, _dispatch, inflight=1)
    _run(stop, _committed(consumer, 0, 2))

    assert calls == [["e0"], ["e1"]]
