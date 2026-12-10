"""Detecções: contrato que a tela de triagem consome (auditoria UI/UX dez/2026).

- instantes com fuso (``Z``) — sem ele o navegador lia UTC como hora local;
- ``organization_name`` na linha;
- filtros (org, severidade, fonte, busca), ordenação e paginação;
- ``/counts`` com o MESMO predicado da lista;
- ``POST /bulk/status``: permissão, escopo de tenant, falha parcial, teto e
  evento de transição só para quem mudou.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from _ui_audit_support import ambiente, bootstrap_admin, seed_org, user_client
from backend.app.core.config import settings
from backend.app.db import models


@pytest.fixture()
def env(monkeypatch):
    with ambiente(monkeypatch) as e:
        yield e


def _det(Session, org_id: int, **kw) -> int:
    base = datetime(2026, 12, 9, 12, 0, 0)
    params = dict(
        organization_id=org_id,
        source="scheduled_query",
        dedup_key=f"k-{kw.get('rule_name', 'r')}-{datetime.utcnow().timestamp()}",
        severity_id=3,
        status="open",
        rule_name="Regra",
        first_seen=base,
        last_seen=base,
        created_at=base,
    )
    params.update(kw)
    with Session() as s:
        d = models.Detection(**params)
        s.add(d)
        s.commit()
        return d.id


def _setup(env):
    make_client, Session = env
    admin = make_client()
    bootstrap_admin(admin)
    org_a = seed_org(Session, "Alfa")
    org_b = seed_org(Session, "Beta")
    return make_client, Session, admin, org_a, org_b


def test_read_serializes_utc_with_offset_and_org_name(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    det_id = _det(Session, org_a)

    r = admin.get(f"/api/detections/{det_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["last_seen"] == "2026-12-09T12:00:00Z"
    assert body["first_seen"].endswith("Z") and body["created_at"].endswith("Z")
    assert body["organization_name"] == "Alfa"


def test_filters_sort_and_pagination(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    t0 = datetime(2026, 12, 9, 10, 0, 0)
    a1 = _det(Session, org_a, rule_name="Brute force", severity_id=5, last_seen=t0 + timedelta(hours=3))
    a2 = _det(Session, org_a, rule_name="Malware", severity_id=2, last_seen=t0 + timedelta(hours=1), source="correlation")
    b1 = _det(Session, org_b, rule_name="Brute force", severity_id=4, last_seen=t0 + timedelta(hours=2))

    # padrão: last_seen desc
    ids = [d["id"] for d in admin.get("/api/detections").json()]
    assert ids == [a1, b1, a2]

    assert [d["id"] for d in admin.get(f"/api/detections?organization_id={org_b}").json()] == [b1]
    assert {d["id"] for d in admin.get("/api/detections?severity_id=5&severity_id=2").json()} == {a1, a2}
    assert {d["id"] for d in admin.get("/api/detections?min_severity_id=4").json()} == {a1, b1}
    assert [d["id"] for d in admin.get("/api/detections?source=correlation").json()] == [a2]
    assert {d["id"] for d in admin.get("/api/detections?q=brute").json()} == {a1, b1}
    assert [d["id"] for d in admin.get("/api/detections?sort=-severity").json()] == [a1, b1, a2]
    assert [d["id"] for d in admin.get("/api/detections?sort=last_seen").json()] == [a2, b1, a1]
    assert [d["id"] for d in admin.get("/api/detections?limit=1&offset=1").json()] == [b1]


def test_q_filter_treats_percent_and_underscore_literally(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    pct = _det(Session, org_a, rule_name="CPU 100% alta")
    und = _det(Session, org_a, rule_name="disk_full")
    _det(Session, org_a, rule_name="diskXfull")
    assert [d["id"] for d in admin.get("/api/detections?q=%25").json()] == [pct]
    assert [d["id"] for d in admin.get("/api/detections?q=k_f").json()] == [und]


def test_counts_use_the_same_predicate_as_the_list(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    _det(Session, org_a, severity_id=5, status="open")
    _det(Session, org_a, severity_id=5, status="ack")
    _det(Session, org_a, severity_id=1, status="closed")
    _det(Session, org_b, severity_id=5, status="open")

    r = admin.get(f"/api/detections/counts?organization_id={org_a}&min_severity_id=4")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert body["by_status"] == {"open": 1, "ack": 1, "closed": 0}
    assert body["generated_at"].endswith("Z")
    listed = admin.get(
        f"/api/detections?organization_id={org_a}&min_severity_id=4&status_filter=open"
    ).json()
    assert len(listed) == body["by_status"]["open"]


def test_scoped_user_sees_only_own_org_and_foreign_org_filter_is_404(env) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    mine = _det(Session, org_a)
    _det(Session, org_b)
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    assert [d["id"] for d in op.get("/api/detections").json()] == [mine]
    assert op.get("/api/detections/counts").json()["total"] == 1
    r = op.get(f"/api/detections?organization_id={org_b}")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "detection.organization_not_found"
    assert op.get(f"/api/detections/counts?organization_id={org_b}").status_code == 404


# ── lote ──────────────────────────────────────────────────────────────


def test_bulk_status_requires_query_run(env) -> None:
    make_client, Session, admin, org_a, _ = _setup(env)
    det = _det(Session, org_a)
    viewer = user_client(make_client, admin, "viewer_a", "viewer", org_a)
    r = viewer.post("/api/detections/bulk/status", json={"ids": [det], "status": "ack"})
    assert r.status_code == 403


def test_bulk_status_partial_failure_tenant_scope_and_events(env, monkeypatch) -> None:
    make_client, Session, admin, org_a, org_b = _setup(env)
    monkeypatch.setattr(settings, "DETECTION_LIFECYCLE_EVENTS", True)
    open_a = _det(Session, org_a, status="open")
    ack_a = _det(Session, org_a, status="ack")
    other = _det(Session, org_b, status="open")
    op = user_client(make_client, admin, "op_a", "operator", org_a)

    with patch("backend.app.collectors.pipeline._enqueue_dispatch") as enqueue:
        r = op.post(
            "/api/detections/bulk/status",
            json={"ids": [open_a, ack_a, other, 999_999, open_a], "status": "ack"},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["processed"] == 4  # deduplicado
    assert body["updated"] == 1 and body["unchanged"] == 1
    errors = {e["id"]: e for e in body["errors"]}
    # Outro tenant é indistinguível de inexistente.
    assert set(errors) == {other, 999_999}
    assert {e["code"] for e in errors.values()} == {"not_found"}
    assert all(e["message"] for e in errors.values())
    # Um evento por item que MUDOU; nenhum para o que já estava ack.
    assert enqueue.call_count == 1
    (batch,), _ = enqueue.call_args
    assert batch[0]["normalized"]["unmapped"]["previous_status"] == "open"

    with Session() as s:
        assert s.get(models.Detection, open_a).status == "ack"
        assert s.get(models.Detection, other).status == "open"


def test_bulk_status_cap_is_500(env) -> None:
    make_client, Session, admin, *_ = _setup(env)
    r = admin.post("/api/detections/bulk/status", json={"ids": list(range(1, 502)), "status": "closed"})
    assert r.status_code == 422
    r = admin.post("/api/detections/bulk/status", json={"ids": [], "status": "closed"})
    assert r.status_code == 422
