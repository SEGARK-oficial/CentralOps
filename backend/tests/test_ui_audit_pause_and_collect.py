"""Pausar/retomar coleta e reexecutar coleta (auditoria UI/UX dez/2026).

- ``POST /integrations/bulk/pause|resume``: permissão ``integration.pause``,
  escopo de tenant, falha parcial, teto, auditoria e read-model;
- o ciclo de coleta agendado pula a integração pausada ANTES de tocar cursor;
- Saúde do pipeline responde ``status: "paused"`` (também sobre o cache);
- ``POST /collectors/{id}/run`` e ``/collectors/bulk/run`` enfileiram todos os
  streams e recusam integração pausada / sem ciclo próprio / de outro tenant.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from _ui_audit_support import ambiente, bootstrap_admin, seed_integration, seed_org, user_client
from backend.app.db import models

try:
    import fakeredis.aioredis  # noqa: F401

    _FAKEREDIS = True
except ImportError:  # pragma: no cover
    _FAKEREDIS = False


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


# ── bulk pause / resume ──────────────────────────────────────────────


def test_bulk_pause_resume_partial_tenant_and_audit(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ia = seed_integration(Session, org_a, name="A")
    already = seed_integration(Session, org_a, name="A2", collection_paused=True)
    push = seed_integration(Session, org_a, name="FGT", platform="fortinet_fortigate")
    gone = seed_integration(Session, org_a, name="Old", is_active=False)
    foreign = seed_integration(Session, org_b, name="B")
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    r = op.post("/api/integrations/bulk/pause", json={"ids": [ia, already, push, gone, foreign, ia]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["processed"], body["updated"], body["unchanged"]) == (5, 1, 1)
    codes = {e["id"]: e["code"] for e in body["errors"]}
    assert codes == {push: "not_collectable", gone: "not_found", foreign: "not_found"}
    assert all(e["message"] for e in body["errors"])
    (item,) = body["items"]
    assert item["id"] == ia and item["collection_paused"] is True
    assert item["collection_paused_at"].endswith("Z")
    with Session() as s:
        assert s.get(models.Integration, foreign).collection_paused is False
        audits = s.query(models.AuditLog).filter(
            models.AuditLog.action == "integration_collection_pause"
        ).all()
        assert [json.loads(a.detail)["integration_id"] for a in audits] == [ia]

    r = op.post("/api/integrations/bulk/resume", json={"ids": [ia, already]})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 2
    with Session() as s:
        row = s.get(models.Integration, ia)
        assert row.collection_paused is False and row.collection_paused_at is None
        assert s.query(models.AuditLog).filter(
            models.AuditLog.action == "integration_collection_resume"
        ).count() == 2

    listed = {i["id"]: i for i in admin.get("/api/integrations/").json()}
    assert listed[ia]["collection_paused"] is False


def test_bulk_pause_permission_and_cap(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    ia = seed_integration(Session, org_a)
    viewer = user_client(make_client, admin, "viewer_a", "viewer", org_a)
    assert viewer.post("/api/integrations/bulk/pause", json={"ids": [ia]}).status_code == 403
    assert viewer.post("/api/integrations/bulk/resume", json={"ids": [ia]}).status_code == 403
    assert admin.post("/api/integrations/bulk/pause", json={"ids": list(range(1, 502))}).status_code == 422
    assert admin.post("/api/integrations/bulk/pause", json={"ids": []}).status_code == 422


# ── ciclo de coleta ──────────────────────────────────────────────────


def test_collection_cycle_skips_paused_integration_only(env, monkeypatch) -> None:
    from backend.app.collectors import pipeline

    make_client, Session, admin, org_a, _ = _setup(env)
    paused = seed_integration(Session, org_a, collection_paused=True)
    active = seed_integration(Session, org_a, name="Ativa")

    assert pipeline._load_cycle_integration(paused, "alerts", skip_paused=True) is None
    assert pipeline._load_cycle_integration(active, "alerts", skip_paused=True) is not None
    # Processor/backfill (default) não são barrados pela pausa.
    assert pipeline._load_cycle_integration(paused, "alerts") is not None


def test_run_collection_once_returns_before_cursor_when_paused(env, monkeypatch) -> None:
    import asyncio

    from backend.app.collectors import pipeline

    make_client, Session, admin, org_a, _ = _setup(env)
    paused = seed_integration(Session, org_a, collection_paused=True)
    touched = MagicMock(side_effect=AssertionError("tocou o registro do coletor"))
    monkeypatch.setattr(pipeline, "_registration_for", touched)

    asyncio.run(pipeline._run_collection_once(paused, "alerts"))
    touched.assert_not_called()


# ── saúde do pipeline ────────────────────────────────────────────────


@pytest.mark.skipif(not _FAKEREDIS, reason="fakeredis não instalado")
def test_pipeline_health_reports_paused_over_cache(env) -> None:
    import fakeredis.aioredis as fakeredis_aio

    make_client, Session, admin, org_a, _ = _setup(env)
    iid = seed_integration(Session, org_a)
    with Session() as s:
        s.add(
            models.CollectionState(
                integration_id=iid,
                stream="alerts",
                last_success_at=datetime.utcnow() - timedelta(seconds=10),
                consecutive_failures=0,
            )
        )
        s.commit()

    fake = fakeredis_aio.FakeRedis(decode_responses=True)
    with patch("backend.app.routers.pipeline_health.redis_async.from_url", MagicMock(return_value=fake)):
        first = admin.get(f"/api/integrations/{iid}/pipeline-health").json()
        assert first["status"] == "healthy" and first["paused_at"] is None
        bulk = admin.get("/api/integrations/pipeline-health").json()  # popula o cache do lote

        assert admin.post("/api/integrations/bulk/pause", json={"ids": [iid]}).json()["updated"] == 1
        # Dentro do TTL do cache: a pausa aparece mesmo assim.
        single = admin.get(f"/api/integrations/{iid}/pipeline-health").json()
        assert single["status"] == "paused" and single["paused_at"].endswith("Z")
        bulk = admin.get("/api/integrations/pipeline-health").json()
        assert {i["integration_id"]: i["status"] for i in bulk["items"]}[iid] == "paused"

        admin.post("/api/integrations/bulk/resume", json={"ids": [iid]})
        again = admin.get(f"/api/integrations/{iid}/pipeline-health").json()
        assert again["status"] == "healthy" and again["paused_at"] is None


def test_cached_paused_item_is_recomputed_after_resume(env) -> None:
    """O lote em cache pode ter sido gravado com ``paused``; retomada a coleta,
    o status real é recomputado em vez de servir ``paused`` até o TTL."""
    from backend.app.routers import pipeline_health as ph

    make_client, Session, admin, org_a, _ = _setup(env)
    iid = seed_integration(Session, org_a)
    stale = ph.IntegrationPipelineHealth(
        integration_id=iid, status="paused", events_per_minute=None, lag_seconds=None,
        watermark_lag_seconds=None, backlog_detected=False, last_error=None,
        last_success_at=None, stale_stream=None, stale_stream_lag_seconds=None,
        mapped_field_ratio=None, drift_count_24h=0, quarantine_count_24h=0,
        cached_at=datetime.utcnow(), paused_at=datetime.utcnow(),
    )
    with Session() as s:
        (fresh,) = ph._with_pause_state(s, [stale])
    assert fresh.status == "unknown" and fresh.paused_at is None


# ── reexecutar coleta ────────────────────────────────────────────────


def _fake_tasks(monkeypatch):
    from backend.app.collectors import tasks as collector_tasks

    sent: list[tuple] = []

    def _apply_async(args=None, queue=None, **_):
        sent.append((args, queue))
        return SimpleNamespace(id=f"task-{len(sent)}")

    task = SimpleNamespace(apply_async=_apply_async)
    monkeypatch.setattr(collector_tasks, "collect_vendor_logs_priority", task, raising=False)
    monkeypatch.setattr(collector_tasks, "collect_vendor_logs_bulk", task, raising=False)
    return sent


def test_run_enqueues_every_stream(env, monkeypatch) -> None:
    from backend.app.collectors.registry import iter_for_platform

    make_client, Session, admin, org_a, _ = _setup(env)
    iid = seed_integration(Session, org_a)
    sent = _fake_tasks(monkeypatch)
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    r = op.post(f"/api/collectors/{iid}/run")
    assert r.status_code == 202, r.text
    body = r.json()
    streams = {reg.stream for reg in iter_for_platform("sophos")}
    assert {e["stream"] for e in body["enqueued"]} == streams and body["refused"] == []
    assert {a[0][1] for a in sent} == streams and all(a[0][0] == iid for a in sent)


def test_run_refuses_foreign_paused_and_push(env, monkeypatch) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    foreign = seed_integration(Session, org_b)
    paused = seed_integration(Session, org_a, name="P", collection_paused=True)
    push = seed_integration(Session, org_a, name="FGT", platform="fortinet_fortigate")
    sent = _fake_tasks(monkeypatch)
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    r = op.post(f"/api/collectors/{foreign}/run")
    assert r.status_code == 404 and r.json()["error"]["code"] == "collector.integration_not_found"
    assert op.post("/api/collectors/999999/run").status_code == 404
    r = op.post(f"/api/collectors/{paused}/run")
    assert r.status_code == 409 and r.json()["error"]["code"] == "collector.integration_paused"
    r = op.post(f"/api/collectors/{push}/run")
    assert r.status_code == 422 and r.json()["error"]["code"] == "collector.not_collectable"
    # O trigger por stream também respeita a pausa.
    r = admin.post(f"/api/collectors/state/{paused}/alerts/trigger")
    assert r.status_code == 409
    assert sent == []


def test_bulk_run_requires_operator_permission(env, monkeypatch) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    ok = seed_integration(Session, org_a)
    _fake_tasks(monkeypatch)
    viewer = user_client(make_client, admin, "viewer_a", "viewer", org_a)
    assert viewer.post("/api/collectors/bulk/run", json={"ids": [ok]}).status_code == 403
    # O unitário mantém a regra atual (autenticado + acesso à organização).
    assert viewer.post(f"/api/collectors/{ok}/run").status_code == 202


def test_bulk_run_partial_and_cap(env, monkeypatch) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    ok = seed_integration(Session, org_a)
    paused = seed_integration(Session, org_a, name="P", collection_paused=True)
    foreign = seed_integration(Session, org_b)
    _fake_tasks(monkeypatch)
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    r = op.post("/api/collectors/bulk/run", json={"ids": [ok, paused, foreign]})
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["processed"] == 3 and body["enqueued_integrations"] == 1
    assert body["enqueued_streams"] == len(body["items"][0]["enqueued"]) > 0
    assert {e["id"]: e["code"] for e in body["errors"]} == {paused: "paused", foreign: "not_found"}
    assert admin.post("/api/collectors/bulk/run", json={"ids": list(range(1, 502))}).status_code == 422
