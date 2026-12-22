"""Cadastro delegado: ``integration.onboard`` cria, testa e troca credencial — e só.

O uso previsto é um portal externo com token de Service Account admin (escopo
global) restrito por ``scopes``. Estes testes travam os dois lados: o que o token
consegue e o que continua exigindo ``integration.write``.

Imports usam ``backend.app.*`` (gotcha .so dual-root).
"""

from __future__ import annotations

import dataclasses
import json
from unittest.mock import patch

import pytest

from backend.app.collectors import registry as reg
from backend.app.collectors.output.base import TestResult as ProbeResult
from backend.app.core import auth as app_auth
from backend.app.db import models
from backend.app.services import integration_secrets
from backend.tests._onboard_support import (
    FakeDns,
    error_code,
    okta_body,
    service_account_client,
)
from backend.tests.test_aws_role_setup import env  # noqa: F401 — fixture


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    FakeDns(monkeypatch)


@pytest.fixture()
def portal(env):  # noqa: F811
    return service_account_client(env["global_admin"])


def _okta(env, portal, **over) -> int:  # noqa: F811
    r = portal.post("/api/integrations/", json=okta_body(env["org_a"], **over))
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _secret(env, integration_id: int, name: str):  # noqa: F811
    with env["Session"]() as db:
        return integration_secrets.read_secret(db.get(models.Integration, integration_id), name)


def _row(env, integration_id: int) -> models.Integration:  # noqa: F811
    with env["Session"]() as db:
        return db.get(models.Integration, integration_id)


# ── Matriz ───────────────────────────────────────────────────────────────


def test_onboard_is_granted_only_to_admin() -> None:
    perm = app_auth.Permission.INTEGRATION_ONBOARD
    assert perm in app_auth.ROLE_PERMISSIONS["admin"]
    for role in ("viewer", "operator", "engineer"):
        assert perm not in app_auth.ROLE_PERMISSIONS[role]


def test_restricted_means_onboard_without_write() -> None:
    f = app_auth.is_restricted_onboarder
    assert f(frozenset({"integration.onboard"}))
    assert not f(frozenset({"integration.onboard", "integration.write"}))
    assert not f(frozenset({"integration.write"}))
    assert not f(app_auth.ROLE_PERMISSIONS["admin"])


# ── O que o token consegue ───────────────────────────────────────────────


def test_token_creates_tests_and_rotates(env, portal) -> None:
    integration_id = _okta(env, portal)
    assert _secret(env, integration_id, "api_token") == "token-original"

    r = portal.put(
        f"/api/integrations/{integration_id}",
        json={"name": "Okta (portal)", "api_token": "token-novo"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Okta (portal)"
    assert _secret(env, integration_id, "api_token") == "token-novo"

    # Só-coleta não tem sonda pós-gravação: 422 do handler, não 403 da permissão.
    r = portal.post(f"/api/integrations/{integration_id}/test-connection")
    assert r.status_code == 422
    assert error_code(r) == "integration.test_connection_unsupported"

    r = portal.get("/api/providers/aws/role-setup", params={"organization_id": env["org_a"]})
    assert r.status_code == 200, r.text
    assert r.json()["external_id"]


def _spy_probe(platform: str = "okta"):
    seen: list[dict] = []
    orig_get = reg.get_platform

    async def _probe(cfg):
        seen.append(dict(cfg))
        return ProbeResult.passed("ok", latency_ms=1.0)

    fake = dataclasses.replace(orig_get(platform), test_fn=_probe)
    return seen, patch.object(
        reg, "get_platform", lambda p: fake if p == platform else orig_get(p)
    )


def test_presave_probe_accepts_onboard_and_refuses_viewer(env, portal) -> None:
    seen, patcher = _spy_probe()
    with patcher:
        ok = portal.post("/api/providers/okta/test-connection", json={"config": {"api_token": "x"}})
        denied = env["viewer"].post(
            "/api/providers/okta/test-connection", json={"config": {"api_token": "x"}}
        )
    assert ok.status_code == 200, ok.text
    assert denied.status_code == 403
    assert len(seen) == 1


def test_presave_probe_is_rate_limited_per_user(env, portal) -> None:
    seen, patcher = _spy_probe()
    with patcher:
        codes = [
            portal.post("/api/providers/okta/test-connection", json={"config": {}}).status_code
            for _ in range(20)
        ]
        blocked = portal.post("/api/providers/okta/test-connection", json={"config": {}})
        other = env["global_admin"].post(
            "/api/providers/okta/test-connection", json={"config": {}}
        )
    assert codes == [200] * 20
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert other.status_code == 200  # a janela é de cada usuário
    assert len(seen) == 21


# ── O que continua fechado ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "method, path, body",
    [
        ("DELETE", "/api/integrations/{id}", None),
        ("DELETE", "/api/integrations/{id}?purge=true", None),
        ("POST", "/api/integrations/bulk/deactivate", {"ids": [1]}),
        ("POST", "/api/integrations/bulk/pause", {"ids": [1]}),
        ("POST", "/api/integrations/{id}/sync-tenants", None),
        ("POST", "/api/integrations/{id}/tenants/select", {"approve": [], "exclude": []}),
        ("PATCH", "/api/integrations/{id}/auto-approve-policy", {"auto_approve_new_tenants": True}),
        ("PUT", "/api/integrations/{id}/collection-filters", {"filters": {}}),
        ("POST", "/api/integrations/{id}/backfill", {}),
        ("GET", "/api/auth/users", None),
        ("GET", "/api/v1/service-accounts", None),
        ("GET", "/api/collectors/destinations", None),
        ("POST", "/api/collectors/destinations", {}),
        ("POST", "/api/organizations", {"name": "X"}),
    ],
)
def test_token_is_403_outside_onboarding(env, portal, method, path, body) -> None:
    integration_id = _okta(env, portal)
    r = portal.request(method, path.format(id=integration_id), json=body)
    assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text}"
    assert _row(env, integration_id).is_active is True


def test_onboard_routes_are_exactly_the_five(env) -> None:
    """Rota nova que passe a aceitar ``integration.onboard`` tem de aparecer aqui."""
    from fastapi.routing import APIRoute

    from backend.app.main import app

    def accepts(dependant) -> bool:
        for dep in dependant.dependencies:
            if "integration.onboard" in getattr(dep.call, "accepted_permissions", ()):
                return True
            if accepts(dep):
                return True
        return False

    found = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute) and accepts(route.dependant)
        for method in route.methods
    }
    assert found == {
        ("POST", "/api/integrations/"),
        ("PUT", "/api/integrations/{integration_id}"),
        ("POST", "/api/integrations/{integration_id}/test-connection"),
        ("POST", "/api/providers/{platform}/test-connection"),
        ("GET", "/api/providers/aws/role-setup"),
    }


def test_restricted_only_creates_tenant(env, portal) -> None:
    creds = {"client_id": "c", "client_secret": "s", "organization_id": env["org_a"], "name": "P"}
    for body in (
        {**creds, "platform": "sophos_partner"},
        {**creds, "platform": "sophos", "kind": "partner"},
        {**creds, "platform": "aws_cloudtrail_org", "base_url": "b"},
    ):
        r = portal.post("/api/integrations/", json=body)
        assert r.status_code == 403, r.text
        assert error_code(r) == "integration.onboard_kind_not_allowed"
    with env["Session"]() as db:
        assert db.query(models.Integration).count() == 0


def test_restricted_cannot_change_is_active(env, portal) -> None:
    integration_id = _okta(env, portal)
    r = portal.put(f"/api/integrations/{integration_id}", json={"name": "n", "is_active": False})
    assert r.status_code == 403
    assert error_code(r) == "integration.onboard_field_not_allowed"
    row = _row(env, integration_id)
    assert row.is_active is True and row.name == "Okta"


def _seed(env, **kwargs) -> int:  # noqa: F811
    with env["Session"]() as db:
        row = models.Integration(organization_id=env["org_a"], **kwargs)
        db.add(row)
        db.commit()
        return row.id


def test_restricted_cannot_edit_mssp_parent(env, portal) -> None:
    parent = _seed(env, name="Parceiro", platform="sophos", kind="partner", client_id="c")
    r = portal.put(f"/api/integrations/{parent}", json={"name": "outro"})
    assert r.status_code == 403
    assert error_code(r) == "integration.onboard_kind_not_allowed"


def test_restricted_edits_only_the_name_of_a_partner_child(env, portal) -> None:
    parent = _seed(env, name="Parceiro", platform="sophos", kind="partner", client_id="c")
    child = _seed(
        env, name="Filha", platform="sophos", kind="tenant", parent_integration_id=parent
    )
    r = portal.put(f"/api/integrations/{child}", json={"region": "x.example.com/"})
    assert r.status_code == 403
    assert error_code(r) == "integration.onboard_field_not_allowed"
    assert portal.put(f"/api/integrations/{child}", json={"name": "Nova"}).status_code == 200


# ── Trocar a conexão não pode levar a credencial guardada junto ──────────


@pytest.mark.parametrize("blank", [{}, {"api_token": ""}, {"api_token": "   "}, {"api_token": None}])
def test_restricted_url_change_requires_the_credential(env, portal, blank) -> None:
    integration_id = _okta(env, portal)
    r = portal.put(
        f"/api/integrations/{integration_id}",
        json={"base_url": "https://outro.example.com", **blank},
    )
    assert r.status_code == 400, r.text
    assert error_code(r) == "integration.credential_required"
    assert r.json()["error"]["details"]["fields"] == "api_token"
    assert _row(env, integration_id).base_url == "https://tenant-a.example.com"

    r = portal.put(
        f"/api/integrations/{integration_id}",
        json={"base_url": "https://outro.example.com", "api_token": "da-conta-nova"},
    )
    assert r.status_code == 200, r.text
    assert _row(env, integration_id).base_url == "https://outro.example.com"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_optional_secret_does_not_bypass_the_credential_rule(env, portal, blank) -> None:
    # secret_access_key é OPCIONAL na AWS: vazio mantém o guardado, então conta
    # como "não mandou".
    r = portal.post(
        "/api/integrations/",
        json={
            "organization_id": env["org_a"],
            "name": "CT",
            "platform": "aws_cloudtrail",
            "client_id": "AKIAEXAMPLE",
            "secret_access_key": "guardado",
            "base_url": "bucket-a",
            "region": "us-east-1",
        },
    )
    assert r.status_code == 200, r.text
    r = portal.put(
        f"/api/integrations/{r.json()['id']}",
        json={"base_url": "bucket-b", "secret_access_key": blank},
    )
    assert r.status_code == 400
    assert error_code(r) == "integration.credential_required"


def test_resending_the_same_connection_is_not_a_change(env, portal) -> None:
    integration_id = _okta(env, portal)
    r = portal.put(
        f"/api/integrations/{integration_id}",
        json={"name": "só o nome", "base_url": "https://tenant-a.example.com"},
    )
    assert r.status_code == 200, r.text


def test_operator_with_write_changes_url_alone(env, portal) -> None:
    integration_id = _okta(env, portal)
    r = env["global_admin"].put(
        f"/api/integrations/{integration_id}", json={"base_url": "https://outro.example.com"}
    )
    assert r.status_code == 200, r.text


# ── secret.read respeita os scopes do token ──────────────────────────────


def test_token_without_secret_read_does_not_receive_the_fields(env, portal) -> None:
    created = portal.post("/api/integrations/", json=okta_body(env["org_a"]))
    integration_id = created.json()["id"]
    listed = portal.get("/api/integrations/").json()[0]
    fetched = portal.get(f"/api/integrations/{integration_id}").json()
    updated = portal.put(f"/api/integrations/{integration_id}", json={"name": "n"}).json()
    overview = portal.get(f"/api/integrations/{integration_id}/overview").json()["integration"]
    for payload in (created.json(), listed, fetched, updated, overview):
        for key in ("client_id", "base_url", "tenant_id", "region", "verify_ssl"):
            assert payload[key] is None, key

    # Sessão de admin e token com o scope continuam recebendo.
    assert (
        env["global_admin"].get(f"/api/integrations/{integration_id}").json()["base_url"]
        == "https://tenant-a.example.com"
    )
    reader = service_account_client(
        env["global_admin"], name="leitor-sa", scopes=("integration.read", "secret.read")
    )
    assert (
        reader.get(f"/api/integrations/{integration_id}").json()["base_url"]
        == "https://tenant-a.example.com"
    )


# ── PUT guiado pelos auth_fields ─────────────────────────────────────────


def test_put_rejects_undeclared_key_without_echoing_it(env, portal) -> None:
    integration_id = _okta(env, portal)
    for key in ("inventado", "region", "client_secret", "network_x"):
        r = portal.put(f"/api/integrations/{integration_id}", json={key: "valor-sensivel"})
        assert r.status_code == 422, f"{key}: {r.text}"
        assert r.json()["detail"][0]["type"] == "extra_forbidden"
        assert r.json()["detail"][0]["loc"] == ["body", key]
        assert "valor-sensivel" not in r.text


@pytest.mark.parametrize("value", [{"a": 1}, 5, ["x"], True])
def test_put_rejects_wrong_type(env, portal, value) -> None:
    integration_id = _okta(env, portal)
    r = portal.put(f"/api/integrations/{integration_id}", json={"api_token": value})
    assert r.status_code == 422
    assert _secret(env, integration_id, "api_token") == "token-original"


@pytest.mark.parametrize(
    "create, secret_key",
    [
        ({"platform": "okta", "base_url": "https://a.example.com"}, "api_token"),
        (
            {"platform": "aws_guardduty", "client_id": "AKIAEXAMPLE", "region": "us-east-1"},
            "secret_access_key",
        ),
        (
            {"platform": "veeam", "base_url": "https://a.example.com", "client_id": "u"},
            "password",
        ),
    ],
)
def test_put_rotates_vendor_specific_secret(env, create, secret_key) -> None:
    admin = env["global_admin"]
    body = {"organization_id": env["org_a"], "name": "x", secret_key: "antigo", **create}
    r = admin.post("/api/integrations/", json=body)
    assert r.status_code == 200, r.text
    integration_id = r.json()["id"]

    r = admin.put(f"/api/integrations/{integration_id}", json={secret_key: "novo"})
    assert r.status_code == 200, r.text
    assert _secret(env, integration_id, secret_key) == "novo"
    # Vazio mantém.
    assert admin.put(f"/api/integrations/{integration_id}", json={secret_key: ""}).status_code == 200
    assert _secret(env, integration_id, secret_key) == "novo"


def test_put_null_revokes_only_optional_secret(env) -> None:
    admin = env["global_admin"]
    aws = admin.post(
        "/api/integrations/",
        json={
            "organization_id": env["org_a"], "name": "gd", "platform": "aws_guardduty",
            "client_id": "AKIAEXAMPLE", "secret_access_key": "s", "region": "us-east-1",
        },
    ).json()["id"]
    assert admin.put(f"/api/integrations/{aws}", json={"secret_access_key": None}).status_code == 200
    assert _secret(env, aws, "secret_access_key") is None

    okta = admin.post("/api/integrations/", json=okta_body(env["org_a"])).json()["id"]
    assert admin.put(f"/api/integrations/{okta}", json={"api_token": None}).status_code == 200
    assert _secret(env, okta, "api_token") == "token-original"


def test_put_persists_region_and_verify_ssl_when_declared(env) -> None:
    admin = env["global_admin"]
    integration_id = admin.post(
        "/api/integrations/",
        json={
            "organization_id": env["org_a"], "name": "v", "platform": "veeam",
            "base_url": "https://a.example.com", "client_id": "u", "password": "p",
        },
    ).json()["id"]
    r = admin.put(
        f"/api/integrations/{integration_id}", json={"region": "1.2-rev0", "verify_ssl": False}
    )
    assert r.status_code == 200, r.text
    assert r.json()["region"] == "1.2-rev0"
    assert r.json()["verify_ssl"] is False
    row = _row(env, integration_id)
    assert (row.region, row.verify_ssl) == ("1.2-rev0", False)


def test_put_merges_config_json(env) -> None:
    integration_id = _seed(
        env, name="Lake", platform="lake", base_url="bucket", region="us-east-1",
        client_id="k", config_json=json.dumps({"layout": "hive", "prefix": "a/", "source": "s"}),
    )
    r = env["global_admin"].put(f"/api/integrations/{integration_id}", json={"prefix": "b/"})
    assert r.status_code == 200, r.text
    assert json.loads(_row(env, integration_id).config_json) == {
        "layout": "hive", "prefix": "b/", "source": "s",
    }


def test_put_refuses_blank_required_field(env, portal) -> None:
    integration_id = _okta(env, portal)
    r = env["global_admin"].put(f"/api/integrations/{integration_id}", json={"base_url": None})
    assert r.status_code == 400
    assert error_code(r) == "integration.missing_required_fields"
    assert _row(env, integration_id).base_url == "https://tenant-a.example.com"


# ── Escopo de organização ────────────────────────────────────────────────


def test_scoped_principal_stays_403_in_another_org(env, portal) -> None:
    other = portal.post("/api/integrations/", json=okta_body(env["org_b"])).json()["id"]
    scoped_sa = service_account_client(
        env["global_admin"], name="portal-a", organization_id=env["org_a"]
    )
    for client in (env["scoped"], scoped_sa):
        assert client.post("/api/integrations/", json=okta_body(env["org_b"])).status_code == 403
        assert client.put(f"/api/integrations/{other}", json={"name": "x"}).status_code == 403
        assert client.post(f"/api/integrations/{other}/test-connection").status_code == 403
        r = client.get("/api/providers/aws/role-setup", params={"organization_id": env["org_b"]})
        assert r.status_code == 403
    assert scoped_sa.post("/api/integrations/", json=okta_body(env["org_a"])).status_code == 200
