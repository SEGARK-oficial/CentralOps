"""Governança OCSF: quem mudou e quando, voltar ao padrão, lote e conformidade
honesta (auditoria UI/UX dez/2026)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from _ui_audit_support import ambiente, bootstrap_admin, seed_integration, seed_org, user_client
from backend.app.collectors import quarantine
from backend.app.core.config import settings
from backend.app.db import models


@pytest.fixture()
def env(monkeypatch):
    with ambiente(monkeypatch) as e:
        yield e


def _setup(env):
    make_client, Session = env
    admin = make_client()
    bootstrap_admin(admin)
    return make_client, Session, admin


def _audit_rows(Session, action: str) -> list[dict]:
    with Session() as s:
        rows = (
            s.query(models.AuditLog)
            .filter(models.AuditLog.action == action)
            .order_by(models.AuditLog.id)
            .all()
        )
        return [json.loads(r.detail) for r in rows]


def test_put_audits_previous_and_new_and_exposes_updated_by(env) -> None:
    make_client, Session, admin = _setup(env)
    org = seed_org(Session, "Alfa")

    r = admin.put(f"/api/ocsf/policies/{org}", json={"enforcement_mode": "quarantine"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_default"] is False and body["enforcement_mode"] == "quarantine"
    assert body["updated_at"].endswith("Z")
    assert body["updated_by"]["username"] == "admin"
    assert body["updated_by"]["display_name"] == "Admin Global"

    # Mesmo valor de novo: sem nova auditoria.
    admin.put(f"/api/ocsf/policies/{org}", json={"enforcement_mode": "quarantine"})
    admin.put(f"/api/ocsf/policies/{org}", json={"enforcement_mode": "fail_closed"})
    audits = _audit_rows(Session, "ocsf_policy_update")
    assert [(a["previous_mode"], a["new_mode"]) for a in audits] == [
        (settings.OCSF_DEFAULT_ENFORCEMENT, "quarantine"),
        ("quarantine", "fail_closed"),
    ]
    assert audits[0]["previous_is_default"] is True

    listed = {p["organization_id"]: p for p in admin.get("/api/ocsf/policies").json()}
    assert listed[org]["updated_by"]["username"] == "admin"


def test_delete_resets_to_global_default_idempotently(env) -> None:
    make_client, Session, admin = _setup(env)
    org = seed_org(Session, "Alfa")
    admin.put(f"/api/ocsf/policies/{org}", json={"enforcement_mode": "fail_closed"})

    r = admin.delete(f"/api/ocsf/policies/{org}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_default"] is True
    assert body["enforcement_mode"] == settings.OCSF_DEFAULT_ENFORCEMENT
    with Session() as s:
        assert s.get(models.OrganizationOcsfPolicy, org) is None

    assert admin.delete(f"/api/ocsf/policies/{org}").status_code == 200  # idempotente
    resets = _audit_rows(Session, "ocsf_policy_reset")
    assert len(resets) == 1 and resets[0]["previous_mode"] == "fail_closed"
    assert admin.delete("/api/ocsf/policies/999999").status_code == 404


def test_bulk_policies_partial_failure_and_reset(env) -> None:
    make_client, Session, admin = _setup(env)
    a = seed_org(Session, "Alfa")
    b = seed_org(Session, "Beta")
    admin.put(f"/api/ocsf/policies/{b}", json={"enforcement_mode": "quarantine"})

    r = admin.post(
        "/api/ocsf/policies/bulk",
        json={"organization_ids": [a, b, 999_999, a], "enforcement_mode": "quarantine"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["processed"], body["updated"], body["unchanged"]) == (3, 1, 1)
    assert [(e["id"], e["code"]) for e in body["errors"]] == [(999_999, "not_found")]
    assert {i["organization_id"]: i["enforcement_mode"] for i in body["items"]} == {
        a: "quarantine",
        b: "quarantine",
    }
    bulk_audits = [x for x in _audit_rows(Session, "ocsf_policy_update") if x["bulk"]]
    assert [x["organization_id"] for x in bulk_audits] == [a]

    r = admin.post("/api/ocsf/policies/bulk", json={"organization_ids": [a, b], "enforcement_mode": None})
    assert r.json()["updated"] == 2
    assert all(i["is_default"] for i in r.json()["items"])

    bad = admin.post("/api/ocsf/policies/bulk", json={"organization_ids": [a], "enforcement_mode": "nope"})
    assert bad.status_code == 422
    cap = admin.post(
        "/api/ocsf/policies/bulk",
        json={"organization_ids": list(range(1, 502)), "enforcement_mode": "quarantine"},
    )
    assert cap.status_code == 422


def test_governance_routes_are_admin_only(env) -> None:
    make_client, Session, admin = _setup(env)
    org = seed_org(Session, "Alfa")
    eng = user_client(make_client, admin, "eng_a", "engineer", org)
    assert eng.delete(f"/api/ocsf/policies/{org}").status_code == 403
    assert eng.post(
        "/api/ocsf/policies/bulk", json={"organization_ids": [org], "enforcement_mode": None}
    ).status_code == 403
    assert eng.get("/api/ocsf/compliance?group_by=organization").status_code == 403


def _quarantine(Session, org_id: int, iid: int, n: int) -> None:
    now = datetime.utcnow()
    with Session() as s:
        for _ in range(n):
            s.add(
                models.QuarantineEvent(
                    organization_id=org_id, integration_id=iid, vendor="sophos",
                    event_type="sophos.events", raw_payload="{}",
                    error_kind=quarantine.ERROR_KIND_VALIDATE, created_at=now,
                    expires_at=now + timedelta(days=7),
                )
            )
        s.commit()


def test_compliance_measured_org_name_and_group_by(env, monkeypatch) -> None:
    make_client, Session, admin = _setup(env)
    monkeypatch.setattr(settings, "OCSF_VALIDATION_ENABLED", True)
    a = seed_org(Session, "Alfa")
    b = seed_org(Session, "Beta")
    ia = seed_integration(Session, a, name="ia")
    ib1 = seed_integration(Session, b, name="ib1")
    ib2 = seed_integration(Session, b, name="ib2")
    admin.put(f"/api/ocsf/policies/{b}", json={"enforcement_mode": "quarantine"})
    _quarantine(Session, b, ib1, 3)
    _quarantine(Session, b, ib2, 1)

    r = admin.get("/api/ocsf/compliance?group_by=organization")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["generated_at"].endswith("Z") and body["window_hours"] == 24
    assert "events_24h" not in body["items"][0]  # sem denominador real no banco
    items = {i["integration_id"]: i for i in body["items"]}
    assert items[ib1]["organization_name"] == "Beta" and items[ib1]["measured"] is True
    # Org no padrão (tag_and_pass): o 0 NÃO é medição.
    assert items[ia]["measured"] is False
    assert [i["integration_id"] for i in body["items"]][:2] == [ib1, ib2]  # invalid_desc

    orgs = body["organizations"]
    assert [o["organization_id"] for o in orgs][:2] == [b, a]
    beta = orgs[0]
    assert beta["invalid_quarantined_24h"] == 4 and beta["integrations"] == 2
    assert beta["measured"] is True and beta["is_default"] is False and beta["organization_name"] == "Beta"

    asc = admin.get("/api/ocsf/compliance?group_by=organization&sort=invalid_asc").json()
    assert asc["organizations"][-1]["organization_id"] == b
    plain = admin.get("/api/ocsf/compliance").json()
    assert plain["organizations"] is None


def test_compliance_rate_is_measured_in_every_mode(env, monkeypatch) -> None:
    _, Session, admin = _setup(env)
    monkeypatch.setattr(settings, "OCSF_VALIDATION_ENABLED", True)
    a, b = seed_org(Session, "Alfa"), seed_org(Session, "Beta")
    ia1, ia2 = seed_integration(Session, a, name="ia1"), seed_integration(Session, a, name="ia2")
    ib = seed_integration(Session, b, name="ib")
    today = datetime.utcnow().date()
    with Session() as s:
        for iid, days_ago, reason, n in [
            (ia1, 0, "ok", 90), (ia1, 6, "bad_time", 10), (ia1, 7, "bad_time", 1000),
            (ia1, 0, "out_of_scope", 7), (ia2, 1, "ok", 100), (ia2, 1, "bad_type", 1),
        ]:
            s.add(models.IntegrationOcsfDailyCount(
                integration_id=iid, day=today - timedelta(days=days_ago), reason=reason, events=n
            ))
        s.commit()

    body = admin.get("/api/ocsf/compliance?group_by=organization").json()
    assert body["days"] == 7
    items = {i["integration_id"]: i for i in body["items"]}
    # tag_and_pass: a quarentena não mede, a taxa mede. Fora do catálogo não é inválido.
    assert items[ia1]["measured"] is False
    assert (items[ia1]["checked"], items[ia1]["invalid"]) == (100, 10)
    assert items[ia1]["reasons"] == {"bad_time": 10, "out_of_scope": 7}
    assert (items[ib]["checked"], items[ib]["invalid"], items[ib]["reasons"]) == (0, 0, {})
    alfa = body["organizations"][0]
    assert alfa["organization_id"] == a and (alfa["checked"], alfa["invalid"]) == (201, 11)
    assert alfa["reasons"] == {"bad_time": 10, "out_of_scope": 7, "bad_type": 1}

    longer = admin.get("/api/ocsf/compliance?days=30").json()
    assert {i["integration_id"]: i["invalid"] for i in longer["items"]}[ia1] == 1010
    assert admin.get("/api/ocsf/compliance?days=0").status_code == 422
