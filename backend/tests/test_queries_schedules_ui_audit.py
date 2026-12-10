"""Queries salvas e Agendamentos: contrato das telas (auditoria UI/UX dez/2026).

Queries: PUT distingue ausente de ``null``; ``schedule_count``/``schedule_ids``;
exclusão e edição em lote.

Agendamentos: saúde e pausa no read-model, ``first_run`` no create, pausa no
tick (sem mexer em ``next_run``), executar agora, histórico paginado e ações em
lote. Toda rota nova: permissão, escopo de tenant (outra org = ``not_found``),
falha parcial e teto do lote.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest

from _ui_audit_support import (
    ambiente,
    bootstrap_admin,
    seed_integration,
    seed_org,
    user_client,
)
from backend.app.db import models


@pytest.fixture()
def env(monkeypatch):
    with ambiente(monkeypatch) as e:
        yield e


def _setup(env):
    make_client, Session = env
    admin = make_client()
    bootstrap_admin(admin)
    org_a = seed_org(Session, "Alfa")
    org_b = seed_org(Session, "Beta")
    return make_client, Session, admin, org_a, org_b


def _query(Session, org_id: int | None, **kw) -> int:
    params = dict(
        title=kw.pop("title", None) or f"Query {uuid4().hex[:6]}",
        statement="SELECT 1",
        table="xdr_data",
        organization_id=org_id,
    )
    params.update(kw)
    with Session() as s:
        q = models.PredefinedQuery(**params)
        s.add(q)
        s.commit()
        return q.id


def _schedule(Session, *, query_id: int, org_id: int, integ_id: int, **kw) -> int:
    params = dict(
        query_id=query_id,
        organization_id=org_id,
        client_ids=str(integ_id),
        interval_minutes=60,
        interval_value=1,
        interval_unit="hours",
        days_back=1,
        lookback_value=1,
        lookback_unit="days",
        notify_on_results=False,
        next_run=datetime.utcnow() + timedelta(hours=1),
    )
    params.update(kw)
    with Session() as s:
        sched = models.ScheduledQuery(**params)
        s.add(sched)
        s.commit()
        return sched.id


def _run(Session, *, sched_id: int, integ_id: int, n: int, user_id: int | None = None) -> int:
    with Session() as s:
        r = models.SearchResult(
            search_id=f"s-{sched_id}-{n}",
            integration_id=integ_id,
            user_id=user_id,
            schedule_id=sched_id,
            statement="SELECT 1",
            table="xdr_data",
            from_ts="a",
            to_ts="b",
            status="finished",
            result_json='{"rows": [1, 2]}',
            result_count=2,
            # Recente: o GET de histórico aplica a retenção antes de listar.
            created_at=datetime.utcnow() - timedelta(hours=1) + timedelta(minutes=n),
        )
        s.add(r)
        s.commit()
        return r.id


# ═════════════════════════════ Queries ═══════════════════════════════════════


def test_put_null_clears_dialect_and_spec_kind_but_absent_keeps(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    qid = _query(Session, org_a, dialect="sigma", spec_kind="sigma", description="desc")

    # Ausente: nada muda.
    r = admin.put(f"/api/queries/{qid}", json={"title": "Renomeada"})
    assert r.status_code == 200, r.text
    assert (r.json()["dialect"], r.json()["spec_kind"], r.json()["description"]) == ("sigma", "sigma", "desc")

    # null: limpa (Sigma → passthrough).
    r = admin.put(f"/api/queries/{qid}", json={"dialect": None, "spec_kind": None, "description": None})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dialect"] is None and body["spec_kind"] == "passthrough" and body["description"] is None


def test_schedule_count_and_scoped_schedule_ids(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia = seed_integration(Session, org_a)
    ib = seed_integration(Session, org_b)
    # Query da org A usada também por um agendamento da org B (criado pelo SOC).
    shared = _query(Session, org_a, title="Compartilhada")
    s_a = _schedule(Session, query_id=shared, org_id=org_a, integ_id=ia)
    _schedule(Session, query_id=shared, org_id=org_b, integ_id=ib)
    lonely = _query(Session, org_a, title="Sem agendamento")

    rows = {q["id"]: q for q in admin.get("/api/queries/").json()}
    assert rows[shared]["schedule_count"] == 2 and len(rows[shared]["schedule_ids"]) == 2
    assert rows[lonely]["schedule_count"] == 0 and rows[lonely]["schedule_ids"] == []

    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)
    got = eng.get(f"/api/queries/{shared}").json()
    # A contagem é a do bloqueio de exclusão (global); os ids, só os visíveis.
    assert got["schedule_count"] == 2 and got["schedule_ids"] == [s_a]


def test_bulk_delete_partial_linked_and_tenant(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia = seed_integration(Session, org_a)
    free = _query(Session, org_a, title="Livre")
    linked = _query(Session, org_a, title="Em uso")
    _schedule(Session, query_id=linked, org_id=org_a, integ_id=ia)
    foreign = _query(Session, org_b, title="De outra org")
    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)

    r = eng.post("/api/queries/bulk-delete", json={"ids": [free, linked, foreign, 424242]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["processed"] == 4 and body["deleted"] == 1
    codes = {e["id"]: e["code"] for e in body["errors"]}
    assert codes == {linked: "linked_to_schedule", foreign: "not_found", 424242: "not_found"}
    with Session() as s:
        assert s.get(models.PredefinedQuery, free) is None
        assert s.get(models.PredefinedQuery, foreign) is not None


def test_bulk_query_routes_permission_and_cap(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    qid = _query(Session, org_a)
    op = user_client(make_client, admin, "op_a", "operator", org_a)
    assert op.post("/api/queries/bulk-delete", json={"ids": [qid]}).status_code == 403
    assert op.post("/api/queries/bulk-update", json={"ids": [qid], "severity_id": 4}).status_code == 403
    too_many = list(range(1, 502))
    assert admin.post("/api/queries/bulk-delete", json={"ids": too_many}).status_code == 422
    assert admin.post("/api/queries/bulk-update", json={"ids": too_many, "severity_id": 4}).status_code == 422


def test_bulk_update_fields_clients_and_tenant(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia1 = seed_integration(Session, org_a, name="A1")
    ia2 = seed_integration(Session, org_a, name="A2")
    ib = seed_integration(Session, org_b, name="B")
    q1 = _query(Session, org_a, client_ids=str(ia1))
    q2 = _query(Session, org_a, client_ids=f"{ia1},{ia2}", severity_id=4, finding_shape="summary")
    foreign = _query(Session, org_b)
    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)

    assert eng.post("/api/queries/bulk-update", json={"ids": [q1]}).status_code == 400

    r = eng.post(
        "/api/queries/bulk-update",
        json={"ids": [q1, q2, foreign], "severity_id": 4, "finding_shape": "summary", "add_client_ids": [ia2]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["updated"] == 1 and body["unchanged"] == 1
    assert [(e["id"], e["code"]) for e in body["errors"]] == [(foreign, "not_found")]
    with Session() as s:
        q = s.get(models.PredefinedQuery, q1)
        assert q.severity_id == 4 and q.finding_shape == "summary"
        assert sorted(int(x) for x in q.client_ids.split(",")) == sorted([ia1, ia2])

    r = eng.post("/api/queries/bulk-update", json={"ids": [q2], "remove_client_ids": [ia1]})
    assert r.status_code == 200 and r.json()["updated"] == 1
    with Session() as s:
        assert s.get(models.PredefinedQuery, q2).client_ids == str(ia2)

    # Cliente de outro tenant e cliente inexistente: MESMA resposta (sem
    # oráculo para varrer ids de integração de outros tenants).
    r_foreign = eng.post("/api/queries/bulk-update", json={"ids": [q1], "add_client_ids": [ib]})
    r_missing = eng.post("/api/queries/bulk-update", json={"ids": [q1], "add_client_ids": [999_999]})
    assert r_foreign.status_code == r_missing.status_code == 422
    assert r_foreign.json()["error"]["code"] == r_missing.json()["error"]["code"] == "query.bulk_unknown_client_ids"
    # Admin global ainda enxerga a integração de outro tenant.
    assert admin.post("/api/queries/bulk-update", json={"ids": [q1], "add_client_ids": [ib]}).status_code == 200


# ═════════════════════════════ Agendamentos ══════════════════════════════════


def _outcome(success: bool = True) -> dict:
    return {
        "success": success,
        "skipped": False,
        "error": None if success else "boom",
        "results_count": 3,
        "search_id": "abc",
        "runs": [
            {"integration_id": 1, "status": "answered", "search_id": "abc", "results_count": 3, "error": None}
        ],
    }


def test_create_returns_first_run_and_health_fields(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    ia = seed_integration(Session, org_a)
    qid = _query(Session, org_a)
    with patch("backend.app.routers.scheduled_queries._execute_schedule", return_value=_outcome()) as ex:
        r = admin.post(
            "/api/schedules/",
            json={
                "query_id": qid,
                "client_ids": [ia],
                "interval_value": 1,
                "interval_unit": "hours",
                "lookback_value": 1,
                "lookback_unit": "days",
            },
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert ex.call_count == 1
    assert body["first_run"]["success"] is True and body["first_run"]["results_count"] == 3
    for field in ("status", "consecutive_failures", "last_error", "last_error_at", "last_run_at", "paused"):
        assert field in body
    assert body["paused"] is False
    assert body["next_run"].endswith("Z") and body["created_at"].endswith("Z")


def test_pause_skips_tick_without_touching_next_run_and_resume(env, monkeypatch) -> None:
    from backend.app.collectors import scheduler_tasks
    from backend.app.db import database as db_module

    make_client, Session, admin, org_a, _ = _setup(env)
    ia = seed_integration(Session, org_a)
    qid = _query(Session, org_a)
    due = datetime.utcnow() - timedelta(minutes=5)
    sid = _schedule(Session, query_id=qid, org_id=org_a, integ_id=ia, next_run=due)

    r = admin.put(f"/api/schedules/{sid}", json={"paused": True})
    assert r.status_code == 200, r.text
    assert r.json()["paused"] is True and r.json()["paused_at"]

    monkeypatch.setattr(db_module, "SessionLocal", Session)
    with patch.object(scheduler_tasks.run_scheduled_query, "apply_async") as enqueue:
        out = scheduler_tasks.dispatch_due_scheduled_queries.run()
    assert out == {"dispatched": 0, "skipped": 0, "paused": 1}
    enqueue.assert_not_called()
    with Session() as s:
        assert abs((s.get(models.ScheduledQuery, sid).next_run - due).total_seconds()) < 1

    r = admin.put(f"/api/schedules/{sid}", json={"paused": False})
    assert r.json()["paused"] is False and r.json()["paused_at"] is None
    with patch.object(scheduler_tasks.run_scheduled_query, "apply_async") as enqueue:
        out = scheduler_tasks.dispatch_due_scheduled_queries.run()
    assert out["dispatched"] == 1 and enqueue.call_count == 1


def test_run_now_permission_scope_and_paused(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia = seed_integration(Session, org_a)
    ib = seed_integration(Session, org_b)
    qa = _query(Session, org_a)
    qb = _query(Session, org_b)
    mine = _schedule(Session, query_id=qa, org_id=org_a, integ_id=ia, paused=True)
    foreign = _schedule(Session, query_id=qb, org_id=org_b, integ_id=ib)
    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    with patch("backend.app.routers.scheduled_queries._execute_schedule", return_value=_outcome()) as ex:
        assert op.post(f"/api/schedules/{mine}/run").status_code == 403
        r = eng.post(f"/api/schedules/{foreign}/run")
        assert r.status_code == 404
        r = eng.post(f"/api/schedules/{mine}/run")
    assert r.status_code == 200, r.text
    assert ex.call_count == 1 and ex.call_args.kwargs.get("force") is True
    body = r.json()
    assert body["run"]["success"] is True and body["run"]["search_id"] == "abc"
    # Pedido explícito roda mesmo pausado — e continua pausado.
    assert body["schedule"]["paused"] is True


def test_runs_are_paginated_without_payload_and_detail_has_it(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia = seed_integration(Session, org_a)
    ib = seed_integration(Session, org_b)
    qa = _query(Session, org_a)
    sid = _schedule(Session, query_id=qa, org_id=org_a, integ_id=ia)
    other = _schedule(Session, query_id=_query(Session, org_b), org_id=org_b, integ_id=ib)
    run_ids = [_run(Session, sched_id=sid, integ_id=ia, n=n) for n in range(5)]
    foreign_run = _run(Session, sched_id=other, integ_id=ib, n=9)

    r = admin.get(f"/api/schedules/{sid}/runs?limit=2&offset=1")
    assert r.status_code == 200, r.text
    page = r.json()
    assert page["total"] == 5 and page["limit"] == 2 and page["offset"] == 1
    assert [i["id"] for i in page["items"]] == [run_ids[3], run_ids[2]]  # mais recente primeiro
    assert "result_json" not in page["items"][0]
    assert page["items"][0]["result_count"] == 2 and page["items"][0]["search_id"]
    assert page["items"][0]["created_at"].endswith("Z")

    d = admin.get(f"/api/schedules/{sid}/runs/{run_ids[0]}")
    assert d.status_code == 200 and d.json()["result_json"] == '{"rows": [1, 2]}'
    # Execução de OUTRO agendamento pelo id deste: 404.
    assert admin.get(f"/api/schedules/{sid}/runs/{foreign_run}").status_code == 404

    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)
    assert eng.get(f"/api/schedules/{other}/runs").status_code == 404
    # Compat: rota antiga continua respondendo.
    assert len(admin.get(f"/api/schedules/{sid}/history").json()) == 5


def test_bulk_actions_partial_failure_and_tenant(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia1 = seed_integration(Session, org_a, name="A1")
    ia2 = seed_integration(Session, org_a, name="A2")
    ib = seed_integration(Session, org_b)
    qa = _query(Session, org_a)
    s1 = _schedule(Session, query_id=qa, org_id=org_a, integ_id=ia1)
    s2 = _schedule(Session, query_id=qa, org_id=org_a, integ_id=ia1, paused=True)
    foreign = _schedule(Session, query_id=_query(Session, org_b), org_id=org_b, integ_id=ib)
    eng = user_client(make_client, admin, "eng_a", "engineer", org_a)

    r = eng.post("/api/schedules/bulk", json={"ids": [s1, s2, foreign], "action": "pause"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["updated"], body["unchanged"]) == (1, 1)
    assert [(e["id"], e["code"]) for e in body["errors"]] == [(foreign, "not_found")]

    r = eng.post("/api/schedules/bulk", json={"ids": [s1, s2], "action": "set_notify", "params": {"notify_on_results": True}})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 2

    r = eng.post("/api/schedules/bulk", json={"ids": [s1], "action": "set_lookback", "params": {"lookback_value": 7, "lookback_unit": "days"}})
    assert r.json()["updated"] == 1
    with Session() as s:
        assert s.get(models.ScheduledQuery, s1).lookback_value == 7

    r = eng.post("/api/schedules/bulk", json={"ids": [s1, s2], "action": "add_clients", "params": {"client_ids": [ia2]}})
    assert r.json()["updated"] == 2
    r_foreign = eng.post("/api/schedules/bulk", json={"ids": [s1], "action": "add_clients", "params": {"client_ids": [ib]}})
    r_missing = eng.post("/api/schedules/bulk", json={"ids": [s1], "action": "add_clients", "params": {"client_ids": [999_999]}})
    # Fora do escopo = inexistente: mesmo status e código (sem oráculo de existência).
    assert r_foreign.status_code == r_missing.status_code == 404
    assert r_foreign.json()["error"]["code"] == r_missing.json()["error"]["code"] == "schedule.sophos_integration_not_found"

    r = eng.post("/api/schedules/bulk", json={"ids": [s1, s2], "action": "remove_clients", "params": {"client_ids": [ia1, ia2]}})
    body = r.json()
    assert body["updated"] == 0 and {e["code"] for e in body["errors"]} == {"would_be_empty"}

    r = eng.post("/api/schedules/bulk", json={"ids": [s1, s2], "action": "resume"})
    assert r.json()["updated"] == 2  # os dois estavam pausados
    r = eng.post("/api/schedules/bulk", json={"ids": [s2, foreign], "action": "delete"})
    assert r.json()["updated"] == 1
    with Session() as s:
        assert s.get(models.ScheduledQuery, s2) is None
        assert s.get(models.ScheduledQuery, foreign) is not None


def test_bulk_set_interval_spreads_next_run(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    ia = seed_integration(Session, org_a)
    qa = _query(Session, org_a)
    ids = [_schedule(Session, query_id=qa, org_id=org_a, integ_id=ia) for _ in range(4)]
    before = datetime.utcnow()

    r = admin.post(
        "/api/schedules/bulk",
        json={"ids": ids, "action": "set_interval", "params": {"interval_value": 2, "interval_unit": "hours"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 4
    with Session() as s:
        runs = [s.get(models.ScheduledQuery, i).next_run for i in ids]
    # janela = min(2h, 10 min) = 10 min; passo = 10/4 = 2,5 min.
    offsets = [(n - runs[0]).total_seconds() for n in runs]
    assert offsets == pytest.approx([0, 150, 300, 450], abs=2)
    assert runs[0] >= before + timedelta(hours=2) - timedelta(seconds=2)


def test_bulk_schedule_validation_permission_and_cap(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    op = user_client(make_client, admin, "op_a", "operator", org_a)
    assert op.post("/api/schedules/bulk", json={"ids": [1], "action": "pause"}).status_code == 403
    assert admin.post("/api/schedules/bulk", json={"ids": list(range(1, 502)), "action": "pause"}).status_code == 422
    # Ação que exige params sem params.
    assert admin.post("/api/schedules/bulk", json={"ids": [1], "action": "set_interval"}).status_code == 422
    assert admin.post("/api/schedules/bulk", json={"ids": [1], "action": "explode"}).status_code == 422


def test_run_now_lock_returns_409_when_already_running() -> None:
    """Lock distribuído é Postgres-only; aqui um bind Postgres falso cuja
    ``pg_try_advisory_lock`` devolve False (outro worker já executa)."""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from backend.app.core.errors import ApiError
    from backend.app.routers.scheduled_queries import _schedule_run_lock

    class _Conn:
        def __init__(self, got: bool) -> None:
            self.got, self.sql = got, []

        def execute(self, stmt, params=None):
            self.sql.append(str(stmt))
            return SimpleNamespace(scalar=lambda: self.got)

    def _db(conn):
        @contextmanager
        def _connect():
            yield conn

        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=_connect)
        return SimpleNamespace(get_bind=lambda: bind)

    busy = _Conn(False)
    with pytest.raises(ApiError) as exc:
        with _schedule_run_lock(_db(busy), 7):
            pass
    assert exc.value.status_code == 409 and exc.value.code == "schedule.run_in_progress"
    assert not any("unlock" in q for q in busy.sql)

    free = _Conn(True)
    with _schedule_run_lock(_db(free), 7):
        pass
    assert any("pg_advisory_unlock" in q for q in free.sql)
