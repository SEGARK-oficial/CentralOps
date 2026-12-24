"""Rotas dos conectores REST e do catálogo de fontes, pelo caminho real de autenticação."""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

from backend.app.collectors import registry
from backend.app.collectors.vendors import rest_declarative as rest
from backend.app.db import models
from backend.tests._ui_audit_support import (
    ambiente, bootstrap_admin, seed_integration, seed_org, user_client,
)

SPEC = {
    "auth": {"type": "bearer"},
    "streams": [{
        "name": "audit", "path": "/v1/audit", "records_path": "items", "id_path": "id",
        "cursor": {"param": "since", "field": "created_at"}, "ocsf_class_uid": 6003,
    }],
}
BODY = {"slug": "acme", "display_name": "Acme", "spec": SPEC}


@pytest.fixture()
def env(monkeypatch):
    calls = {"register": [], "remove": []}
    from backend.app.collectors import scheduler

    monkeypatch.setattr(scheduler, "register_integration_in_beat", lambda i: calls["register"].append(i))
    monkeypatch.setattr(scheduler, "remove_stream_entries", lambda p, s, i: calls["remove"].append((p, s, i)))
    with ambiente(monkeypatch) as (make_client, Session):
        rest._state.update(expires=0.0, published={})
        admin = make_client()
        bootstrap_admin(admin)
        yield make_client, Session, admin, calls
    for slug in list(rest._state["published"]):
        registry.remove_dynamic_platform(rest.platform_for(slug))
    rest._state.update(expires=0.0, published={})


def _spec(**stream):
    spec = copy.deepcopy(SPEC)
    spec["streams"][0].update(stream)
    return spec


def _create(admin, **over):
    r = admin.post("/api/rest-connectors", json={**BODY, **over})
    assert r.status_code == 201, r.text
    return r.json()


def test_connector_becomes_a_platform_with_mapping_and_accepts_integrations(env):
    _, Session, admin, _ = env
    created = _create(admin)
    assert created["platform"] == "rest_acme" and created["mappings"][0]["definition_id"]

    platform = next(p for p in admin.get("/api/providers/platforms").json() if p["platform"] == "rest_acme")
    assert [f["key"] for f in platform["auth_fields"]] == ["base_url", "api_token"]
    assert [s["stream"] for s in platform["streams"]] == ["audit"]
    assert platform["supports_test"] is True

    r = admin.post("/api/integrations/", json={
        "organization_id": seed_org(Session), "name": "Acme prod", "platform": "rest_acme",
        "base_url": "https://api.acme.example", "api_token": "k3y"})
    assert r.status_code == 200, r.text
    assert "k3y" not in r.text
    base, _, creds = rest.load_credentials(r.json()["id"])
    assert (base, creds["api_token"]) == ("https://api.acme.example", "k3y")
    assert registry.get("rest_acme", "audit").collector_cls.event_type == "rest_acme.audit"
    with Session() as s:
        definition = s.query(models.MappingDefinition).filter_by(vendor="rest_acme").one()
        assert definition.ocsf_class_uid == 6003 and definition.current_version_id


def test_edit_reschedules_and_drops_the_state_of_a_removed_stream(env):
    _, Session, admin, calls = env
    created = _create(admin)
    integ = seed_integration(Session, seed_org(Session), platform="rest_acme", name="A")
    with Session() as s:
        s.add(models.CollectionState(integration_id=integ, stream="audit"))
        s.commit()
    r = admin.put(f"/api/rest-connectors/{created['id']}", json={
        "display_name": "Acme", "revision": 1, "spec": _spec(name="events")})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 2
    assert calls["remove"] == [("rest_acme", ["audit"], [integ])] and calls["register"] == [integ]
    assert not registry.has("rest_acme", "audit") and registry.has("rest_acme", "events")
    with Session() as s:
        assert s.query(models.CollectionState).count() == 0
        # O mapping do stream retirado tem histórico: fica.
        assert {d.event_type for d in s.query(models.MappingDefinition).filter_by(vendor="rest_acme")} == {
            "rest_acme.audit", "rest_acme.events"}


def test_backfill_is_refused_for_a_stream_without_date(env):
    _, Session, admin, _ = env
    spec = _spec()
    spec["streams"].append({"name": "users", "path": "/v1/users"})
    _create(admin, spec=spec)
    integ = seed_integration(Session, seed_org(Session), platform="rest_acme", name="A")
    now = datetime.now(timezone.utc)
    r = admin.post(f"/api/integrations/{integ}/backfill", json={
        "from_ts": (now - timedelta(days=2)).isoformat(), "to_ts": now.isoformat(),
        "streams": ["audit", "users"]})
    assert r.status_code == 422 and "users" in r.text and "audit" not in r.text
    with Session() as s:
        assert s.query(models.BackfillJob).count() == 0


def test_edit_never_overwrites_an_operator_mapping(env):
    _, Session, admin, _ = env
    created = _create(admin)
    definition = created["mappings"][0]["definition_id"]
    with Session() as s:
        before = s.get(models.MappingDefinition, definition).current_version_id
    r = admin.put(f"/api/rest-connectors/{created['id']}", json={
        "display_name": "Outro", "revision": 1, "spec": _spec(path="/v2/audit", ocsf_class_uid=3002)})
    assert r.status_code == 200, r.text
    with Session() as s:
        assert s.get(models.MappingDefinition, definition).current_version_id == before


def test_stale_revision_is_refused_and_leaves_nothing_behind(env):
    _, Session, admin, _ = env
    created = _create(admin)
    url = f"/api/rest-connectors/{created['id']}"
    assert admin.put(url, json={"display_name": "B", "revision": 1, "spec": SPEC}).status_code == 200
    r = admin.put(url, json={"display_name": "C", "revision": 1, "spec": _spec(name="novo")})
    assert r.status_code == 409
    current = admin.get("/api/rest-connectors").json()[0]
    assert current["display_name"] == "B" and current["revision"] == 2
    with Session() as s:
        assert s.query(models.MappingDefinition).filter_by(event_type="rest_acme.novo").count() == 0


def test_auth_type_is_locked_and_delete_is_refused_while_in_use(env):
    _, Session, admin, _ = env
    created = _create(admin)
    url = f"/api/rest-connectors/{created['id']}"
    integ = seed_integration(Session, seed_org(Session), platform="rest_acme", name="A")
    changed = {"display_name": "A", "revision": 1, "spec": {**SPEC, "auth": {"type": "basic"}}}
    assert admin.put(url, json=changed).status_code == 409
    assert admin.delete(url).status_code == 409
    with Session() as s:
        s.delete(s.get(models.Integration, integ))
        s.commit()
    assert admin.delete(url).status_code == 204
    assert registry.get_platform("rest_acme") is None
    _create(admin)  # o mesmo identificador volta e reaproveita o mapping


def test_create_refuses_duplicates_and_bad_input(env):
    _, _, admin, _ = env
    _create(admin)
    assert admin.post("/api/rest-connectors", json=BODY).status_code == 409
    for change in ({"slug": "A B"}, {"slug": "x2", "spec": _spec(path="//evil.example")},
                   {"slug": "x2", "spec": _spec(ocsf_class_uid=9999)},
                   {"slug": "x2", "docs_url": "javascript:alert(1)"}, {"slug": "x2", "extra": 1}):
        assert admin.post("/api/rest-connectors", json={**BODY, **change}).status_code == 422, change


def test_only_a_global_user_writes(env):
    make_client, Session, admin, _ = env
    org = seed_org(Session)
    connector = _create(admin)
    seed_integration(Session, seed_org(Session), platform="rest_acme", name="Alheia")
    scoped = user_client(make_client, admin, "adm_org", "admin", org)
    assert scoped.post("/api/rest-connectors", json={**BODY, "slug": "outro"}).status_code == 403
    assert scoped.put(f"/api/rest-connectors/{connector['id']}", json={
        "display_name": "X", "revision": 1, "spec": SPEC}).status_code == 403
    assert scoped.delete(f"/api/rest-connectors/{connector['id']}").status_code == 403
    assert scoped.post("/api/rest-connectors/preview", json={
        "spec": SPEC, "stream": "audit", "config": {}}).status_code == 403
    assert scoped.post("/api/rest-connectors/import-openapi", json={"content": "{}"}).status_code == 403
    # Lê a definição, mas não fica sabendo de integração de outro cliente.
    assert scoped.get("/api/rest-connectors").json()[0]["integrations"] == 0


def test_preview_reports_network_failure_and_never_audits_the_credential(env):
    _, Session, admin, _ = env
    r = admin.post("/api/rest-connectors/preview", json={
        "spec": SPEC, "stream": "audit",
        "config": {"base_url": "http://127.0.0.1:1", "api_token": "s3gr3do-da-previa"}})
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["detail"]
    assert "s3gr3do" not in r.text
    r = admin.post("/api/rest-connectors/preview", json={
        "spec": SPEC, "stream": "audit",
        "config": {"base_url": "http://169.254.169.254", "api_token": "s3gr3do-da-previa"}})
    assert "não permitido" in r.json()["detail"]
    with Session() as s:
        for row in s.query(models.AuditLog):
            assert "s3gr3do" not in f"{row.request_payload} {row.detail}"


def test_import_answers_with_a_draft_or_a_readable_error(env):
    _, _, admin, _ = env
    doc = {"openapi": "3.0.0", "info": {"title": "Acme"}, "paths": {"/logs": {"get": {}}}}
    r = admin.post("/api/rest-connectors/import-openapi", json={"content": json.dumps(doc)})
    assert r.status_code == 200 and r.json()["candidates"][0]["stream"]["path"] == "/logs"
    assert admin.post("/api/rest-connectors/import-openapi", json={"content": "oi"}).status_code == 422


def test_an_invalid_stored_definition_does_not_hide_the_others(env):
    _, Session, admin, _ = env
    _create(admin)
    with Session() as s:
        s.add(models.RestConnector(slug="quebrado", display_name="Q", spec='{"auth": 1}', revision=1))
        s.commit()
    rest.invalidate()
    assert registry.get_platform("rest_acme") is not None
    assert registry.get_platform("rest_quebrado") is None
    r = admin.get("/api/rest-connectors")
    assert r.status_code == 200 and [c["slug"] for c in r.json()] == ["acme"]


# ── catálogo ─────────────────────────────────────────────────────────────


def _seed_mapping(Session, vendor, event_type, rules):
    with Session() as s:
        d = models.MappingDefinition(vendor=vendor, event_type=event_type, ocsf_class_uid=3002)
        s.add(d)
        s.flush()
        v = models.MappingVersion(definition_id=d.id, version_number=1, dsl_version=2, commit_message="t",
                                  rules=json.dumps({"preprocess": [], "rules": rules}))
        s.add(v)
        s.flush()
        d.current_version_id = v.id
        s.commit()


def _search(client, **params):
    r = client.get("/api/source-catalog", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_catalog_finds_sources_by_field_and_by_name(env):
    _, Session, admin, _ = env
    _seed_mapping(Session, "okta", "okta.system_log", [
        {"target": "normalized.user.name", "source": "actor.alternateId"},
        {"target": "normalized.class_uid", "const": 3002}])
    found = _search(admin, q="user.name")
    assert [e["platform"] for e in found["entries"]] == ["okta"]
    assert found["entries"][0]["matches"] == [
        {"source": "actor.alternateId", "target": "user.name", "mapped": True}]
    # Nome da fonte + campo: a palavra que descreve a fonte não vira filtro de campo.
    assert [e["platform"] for e in _search(admin, q="okta alternateid")["entries"]] == ["okta"]
    assert _search(admin, q="okta inexistente")["total"] == 0
    everything = _search(admin, limit=200)
    assert everything["total"] > 40 and "okta" in {e["platform"] for e in everything["entries"]}
    assert _search(admin, category="Identity", limit=200)["total"] < everything["total"]


def test_catalog_shows_drift_and_usage_only_from_visible_orgs(env):
    make_client, Session, admin, _ = env
    mine, other = seed_org(Session), seed_org(Session)
    seed_integration(Session, mine, platform="okta", name="Minha")
    seed_integration(Session, other, platform="ninjaone", name="Alheia")
    with Session() as s:
        for org, vendor, event, path in (
            (mine, "okta", "okta.system_log", "debugContext.risk"),
            (other, "ninjaone", "ninjaone.activity", "secretProject.risk"),
        ):
            s.add(models.UnknownField(vendor=vendor, event_type=event, field_path=path, organization_id=org))
        s.commit()
    scoped = user_client(make_client, admin, "eng", "admin", mine)
    hits = _search(scoped, q="risk")
    assert [e["platform"] for e in hits["entries"]] == ["okta"]
    assert hits["entries"][0]["matches"][0] == {"source": "debugContext.risk", "target": None, "mapped": False}
    assert [e["platform"] for e in _search(scoped, only="in_use")["entries"]] == ["okta"]
    assert _search(admin, q="risk")["total"] == 2
    assert [e["platform"] for e in _search(scoped, only="unmapped")["entries"]] == ["okta"]
