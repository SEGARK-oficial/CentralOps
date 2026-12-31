"""Reprocesso das linhas ``__raw__`` da DLQ: regravação no tópico raw, isolamento
por organização e a janela de dedupe do ``processor``."""

from __future__ import annotations

import asyncio
import json
import os
import types

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import pytest

from backend.app.collectors import delivery, pipeline, tasks
from backend.app.collectors.dataplane import processor as proc
from backend.app.collectors.dataplane import raw as raw_mod
from backend.app.db import database, models, repository
from backend.tests.test_adr0018_onda3 import harness  # noqa: F401 (fixture)
from backend.tests.test_destinations_router import (
    _bootstrap_admin,
    _create_admin_user,
    _create_org,
    _login,
    client_factory,  # noqa: F401 (fixture)
)

RAW = "__raw__"


def _row(event_id, org, *, payload=None, kind="processing_failed", detail=None):
    if payload is None:
        payload = {
            "_centralops": {"event_id": event_id},
            "raw": {
                "integration_id": 1, "stream": "traffic",
                "msg_id": f"id-{event_id}", "historical": False,
            },
            "event": {"n": event_id},
        }
    return models.DestinationDeadLetter(
        destination_id=RAW, event_id=event_id, organization_id=org, error_kind=kind,
        error_detail=detail or "integration=1 stream=traffic: ValueError",
        payload=json.dumps(payload),
    )


# ── API: RBAC e isolamento por organização ───────────────────────────────────


@pytest.fixture()
def tenants(client_factory, monkeypatch):  # noqa: F811
    factory, maker = client_factory
    admin = factory()
    _bootstrap_admin(admin)
    org_a = _create_org(admin, "Org A")["id"]
    org_b = _create_org(admin, "Org B")["id"]
    _create_admin_user(admin, username="admina", password="AdminPassword123!", organization_id=org_a)
    viewer = admin.post("/api/auth/users", json={
        "username": "viewera", "password": "AdminPassword123!", "display_name": "V",
        "role": "viewer", "organization_id": org_a,
    })
    assert viewer.status_code == 200, viewer.text
    with maker() as session:
        session.add_all([_row("ev-a", org_a), _row("ev-b", org_b), _row("ev-orfa", None)])
        session.commit()

    queued: list = []
    monkeypatch.setattr(
        tasks.drain_destination_dlq, "apply_async",
        lambda **kw: queued.append(kw["kwargs"]) or types.SimpleNamespace(id="t1"),
    )

    def _as(username):
        client = factory()
        _login(client, username, "AdminPassword123!")
        return client

    return types.SimpleNamespace(admin=admin, as_user=_as, org_a=org_a, queued=queued)


def _listed(client):
    r = client.get(f"/api/collectors/destinations/{RAW}/dlq")
    assert r.status_code == 200, r.text
    body = r.json()
    ids = sorted(e["event_id"] for e in body["entries"])
    assert body["total"] == len(ids) == sum(body["by_error_kind"].values())
    return ids


def test_platform_admin_sees_every_raw_row(tenants):
    assert _listed(tenants.admin) == ["ev-a", "ev-b", "ev-orfa"]


@pytest.mark.parametrize("username", ["admina", "viewera"])
def test_org_user_sees_only_its_own_raw_rows(tenants, username):
    assert _listed(tenants.as_user(username)) == ["ev-a"]


def test_org_admin_cannot_reprocess_rows_of_another_org(tenants):
    client = tenants.as_user("admina")
    url = f"/api/collectors/destinations/{RAW}/dlq/reprocess"

    r = client.post(url, json={"event_ids": ["ev-b", "ev-orfa"]})
    assert r.status_code == 200, r.text
    assert r.json()["queued"] == 0 and tenants.queued == []

    r = client.post(url, json={})
    assert r.json()["queued"] == 1
    assert tenants.queued == [{
        "destination_id": RAW, "event_ids": ["ev-a"],
        "org_id": tenants.org_a, "global_scope": False,
    }]


def test_viewer_cannot_reprocess(tenants):
    r = tenants.as_user("viewera").post(
        f"/api/collectors/destinations/{RAW}/dlq/reprocess", json={}
    )
    assert r.status_code == 403


def test_non_global_user_without_org_sees_no_raw_row(tenants):
    from backend.app.main import app
    from backend.app.db.database import get_session

    db = next(app.dependency_overrides[get_session]())
    repo = repository.DestinationRepository(db)
    assert repo.list_dlq(RAW, org_id=None, global_scope=False) == []


# ── Task: regravação no raw ──────────────────────────────────────────────────


@pytest.fixture()
def drain(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    models.Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", maker)
    produced: list = []

    def _produce(iid, stream, events, ids=None, historical=False):
        produced.append((iid, stream, events, ids, historical))
        return len(events)

    monkeypatch.setattr(raw_mod, "produce_raw", _produce)

    def _seed(*rows):
        with maker() as session:
            session.add_all(rows)
            session.commit()

    def _kinds():
        with maker() as session:
            return {
                r.event_id: r.error_kind
                for r in session.query(models.DestinationDeadLetter)
            }

    def _run():
        return tasks.drain_destination_dlq.run(RAW)

    return types.SimpleNamespace(
        seed=_seed, kinds=_kinds, run=_run, produced=produced, maker=maker,
        monkeypatch=monkeypatch,
    )


def test_replay_writes_back_with_the_same_ids_and_marks_after_the_ack(drain):
    drain.seed(_row("a", None), _row("b", None))
    seen: list = []

    def _produce(iid, stream, events, ids=None, historical=False):
        seen.append(drain.kinds())  # antes do ack nada está marcado
        drain.produced.append((iid, stream, events, ids, historical))

    drain.monkeypatch.setattr(raw_mod, "produce_raw", _produce)
    assert drain.run()["delivered"] == 2

    assert drain.produced == [
        (1, "traffic", [{"n": "a"}, {"n": "b"}], ["id-a", "id-b"], False)
    ]
    assert seen == [{"a": "reprocessing", "b": "reprocessing"}]
    assert drain.kinds() == {"a": "reprocessed", "b": "reprocessed"}
    drain.produced.clear()
    assert drain.run()["delivered"] == 0 and drain.produced == []


def test_replay_without_the_ack_keeps_the_row_pending(drain):
    drain.seed(_row("a", None))

    def _down(*a, **k):
        raise ConnectionError("segredo do broker")

    drain.monkeypatch.setattr(raw_mod, "produce_raw", _down)
    assert drain.run() == {
        "delivered": 0, "failed": 1, "remaining": 0, "yielded_to_breaker": False,
    }
    assert drain.kinds() == {"a": "reprocess_failed"}
    with drain.maker() as session:
        detail = session.query(models.DestinationDeadLetter).one().error_detail
    assert detail == "integration=1 stream=traffic: ConnectionError"


def test_replay_does_not_hide_a_new_failure_of_the_processor(drain):
    drain.seed(_row("a", None))

    def _produce(*a, **k):  # o processor falha de novo antes de a task marcar
        delivery.persist_batch_dlq(
            [{"_centralops": {"event_id": "a"}}], destination_id=RAW,
            error_kind="integration_unavailable",
        )

    drain.monkeypatch.setattr(raw_mod, "produce_raw", _produce)
    drain.run()
    assert drain.kinds() == {"a": "integration_unavailable"}


def test_oversized_event_does_not_hold_the_others(drain):
    drain.seed(_row("a", None), _row("grande", None), _row("c", None))

    def _produce(iid, stream, events, ids=None, historical=False):
        if any(e["n"] == "grande" for e in events):
            raise raw_mod.OversizedRawEventError("grande demais")
        drain.produced.append(ids)

    drain.monkeypatch.setattr(raw_mod, "produce_raw", _produce)
    assert drain.run()["delivered"] == 2
    assert drain.produced == [["id-a"], ["id-c"]]
    assert drain.kinds()["grande"] == "size"
    with drain.maker() as session:
        row = session.query(models.DestinationDeadLetter).filter_by(event_id="grande").one()
    assert "NÃO foi regravado" in row.error_detail


def test_rows_written_by_the_collection_are_replayable(drain):
    """A coleta grava pela mesma função do processor, e o replay lê o que ela
    gravou: mesmo evento, mesmo id, organização da integração."""
    with drain.maker() as session:
        session.add(models.Organization(id=5, name="Org A", slug="org-a"))
        session.add(models.Integration(id=1, name="i", platform="p", organization_id=5))
        session.commit()

    assert proc.persist_raw_dead_letters(
        1, "traffic", [{"n": 1}], ids=["v1"], historical=True,
        error_kind="size", reason="evento maior que o teto",
    )
    with drain.maker() as session:
        row = session.query(models.DestinationDeadLetter).one()
        assert (row.organization_id, row.error_kind) == (5, "size")
    assert drain.run()["delivered"] == 1
    assert drain.produced == [(1, "traffic", [{"n": 1}], ["v1"], True)]


def test_row_without_the_whole_event_is_not_replayed(drain):
    drain.seed(_row("vazia", None, payload={}))
    assert drain.run()["failed"] == 1
    assert drain.produced == []
    assert drain.kinds() == {"vazia": "reprocess_parse_error"}


def test_row_written_before_this_change_is_still_recoverable(drain):
    drain.seed(_row(
        "antiga", None, payload={"msg": "cru"},
        detail="integration=9 stream=alerts: RuntimeError: falhou",
    ))
    assert drain.run()["delivered"] == 1
    assert drain.produced == [(9, "alerts", [{"msg": "cru"}], None, False)]


# ── Janela de dedupe ─────────────────────────────────────────────────────────


def test_isolated_event_replays_through_the_same_dedupe_window(harness):  # noqa: F811
    """Pipeline e janela reais: o vizinho sai uma vez só, e o evento que foi à
    DLQ não é descartado como duplicado quando volta pelo raw."""
    mp = harness.monkeypatch
    sent: list = []
    broken = {"on": True}

    def _dispatch(batch, routes=None, **kw):
        ids = [e["_centralops"]["event_id"] for e in batch]
        if broken["on"] and "ruim" in ids:
            raise ValueError("defeito")
        sent.extend(ids)

    async def _stage(iid, stream, events, partition, ids=None, historical=False):
        return await pipeline.process_raw_events(
            iid, stream, events, ids=ids, dedupe=harness.window, historical=historical,
        )

    rows: list = []
    mp.setattr(pipeline, "_enqueue_dispatch", _dispatch)
    mp.setattr(proc, "process_group", _stage)
    mp.setattr(proc, "_integration_org", lambda iid: (True, 7))
    mp.setattr(delivery, "persist_batch_dlq", lambda batch, **kw: rows.extend(batch) or True)
    events = [{"id": i} for i in ("a", "b", "c", "ruim", "d")]
    group = proc._Group(0, 0, 42, "events", events, [e["id"] for e in events])
    drain_flag = types.SimpleNamespace(revoking=False)

    async def _first_pass():
        bad = await proc._isolate(group, 0, ValueError("lote"), proc._RetryState(), drain_flag)
        return await proc._persist_raw_dlq(group, bad)

    assert asyncio.run(_first_pass())
    assert sorted(sent) == ["a", "b", "c", "d"]
    assert [r["event"] for r in rows] == [{"id": "ruim"}]

    broken["on"] = False
    lido = tasks._ler_linha_raw(types.SimpleNamespace(payload=json.dumps(rows[0])))
    iid, stream, historical, msg_id, event = lido
    assert asyncio.run(_stage(iid, stream, [event], 0, ids=[msg_id])) is True
    assert sorted(sent) == ["a", "b", "c", "d", "ruim"]
