"""Cadastro sem duplicar: ``Idempotency-Key``, mesma fonte e filha de parceiro.

Imports usam ``backend.app.*`` (gotcha .so dual-root).
"""

from __future__ import annotations

import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from backend.app.db import models, repository
from backend.app.db.database import Base, get_session
from backend.app.main import app
from backend.app.routers import integrations as router
from backend.tests._onboard_support import (
    FakeDns,
    error_code,
    okta_body,
    service_account_client,
)
from backend.tests.test_aws_role_setup import env  # noqa: F401 — fixture

_URL = "/api/integrations/"


@pytest.fixture(autouse=True)
def _dns(monkeypatch):
    FakeDns(monkeypatch)


@pytest.fixture()
def collected(monkeypatch) -> list[int]:
    """Ids para os quais a primeira coleta foi disparada."""
    ids: list[int] = []
    monkeypatch.setattr(router, "_trigger_initial_collection", lambda i, platform: ids.append(i))
    monkeypatch.setattr(router, "_register_in_beat", lambda i: None)
    return ids


@pytest.fixture()
def portal(env):  # noqa: F811
    return service_account_client(env["global_admin"])


def _post(client, body: dict, key: str | None = None, **params):
    headers = {"Idempotency-Key": key} if key is not None else {}
    return client.post(_URL, json=body, headers=headers, params=params)


def _ok(response) -> int:
    assert response.status_code == 200, response.text
    return response.json()["id"]


def _count(env) -> int:  # noqa: F811
    with env["Session"]() as db:
        return db.query(models.Integration).count()


# ── Idempotency-Key ──────────────────────────────────────────────────────


def test_same_key_returns_the_same_integration_without_side_effects(env, portal, collected) -> None:  # noqa: F811
    first = _post(portal, okta_body(env["org_a"]), "k1")
    integration_id = _ok(first)
    assert "Idempotency-Replayed" not in first.headers

    # O corpo da repetição não é reavaliado: a URL agora nem seria aceita.
    again = _post(portal, okta_body(env["org_a"], base_url="http://10.0.0.1"), "k1")
    assert _ok(again) == integration_id
    assert again.headers["Idempotency-Replayed"] == "true"
    assert "base_url" not in again.json() or again.json()["base_url"] is None  # sem secret.read
    assert collected == [integration_id]
    assert _count(env) == 1


def test_same_key_on_another_platform_or_kind_is_409(env, collected) -> None:  # noqa: F811
    admin = env["global_admin"]
    _ok(_post(admin, okta_body(env["org_a"]), "k1"))
    for body in (
        {"platform": "windows_event_log"},
        {"platform": "sophos_partner", "client_id": "c", "client_secret": "s"},
    ):
        r = _post(admin, {"organization_id": env["org_a"], "name": "x", **body}, "k1")
        assert r.status_code == 409, r.text
        assert error_code(r) == "integration.idempotency_key_reused"
    assert _count(env) == 1


def test_key_is_scoped_to_the_organization(env, portal, collected) -> None:  # noqa: F811
    """A mesma chave em outra organização é outro cadastro, e nada indica o primeiro."""
    a = _ok(_post(portal, okta_body(env["org_a"]), "k1"))
    r = _post(portal, okta_body(env["org_b"]), "k1")
    assert _ok(r) != a
    assert "Idempotency-Replayed" not in r.headers


def test_scope_is_checked_before_the_key_lookup(env, portal, collected) -> None:  # noqa: F811
    _ok(_post(portal, okta_body(env["org_b"]), "k1"))
    used = _post(env["scoped"], okta_body(env["org_b"]), "k1")
    unused = _post(env["scoped"], okta_body(env["org_b"]), "k2")
    assert used.status_code == unused.status_code == 403
    assert used.json() == unused.json()


def test_key_still_points_to_a_deactivated_integration(env, collected) -> None:  # noqa: F811
    admin = env["global_admin"]
    integration_id = _ok(_post(admin, okta_body(env["org_a"]), "k1"))
    assert admin.delete(f"/api/integrations/{integration_id}").status_code == 200
    r = _post(admin, okta_body(env["org_a"]), "k1")
    assert _ok(r) == integration_id and r.json()["is_active"] is False


def test_failed_create_does_not_burn_the_key(env, portal, collected) -> None:  # noqa: F811
    r = _post(portal, okta_body(env["org_a"], base_url="http://10.0.0.1"), "k1")
    assert error_code(r) == "integration.url_not_public"
    _ok(_post(portal, okta_body(env["org_a"]), "k1"))


@pytest.mark.parametrize("key", ["", "   ", "k" * 256, "a\tb", "chavé".encode()])
def test_invalid_key(env, portal, key) -> None:  # noqa: F811
    r = _post(portal, okta_body(env["org_a"]), key)
    assert r.status_code == 400, r.text
    assert error_code(r) == "integration.idempotency_key_invalid"


# ── Corrida ──────────────────────────────────────────────────────────────


def _pg_database():
    dsn = os.environ.get("PG_TEST_DSN") or os.environ.get("CENTRALOPS_TEST_PG_DSN")
    if not dsn:
        pytest.skip("precisa de PG_TEST_DSN")
    base = make_url(dsn).set(drivername="postgresql+psycopg2")
    name = f"idem_{uuid.uuid4().hex[:12]}"
    server = create_engine(base, isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))

    def drop() -> None:
        with server.connect() as conn:
            conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        server.dispose()

    return create_engine(base.set(database=name)), drop


@pytest.fixture(params=["sqlite", pytest.param("pg", marks=pytest.mark.pg)])
def racing(request, tmp_path):
    """App sobre um banco com conexões de verdade (o ``env`` divide uma só)."""
    if request.param == "pg":
        engine, drop = _pg_database()
    else:
        engine = create_engine(
            f"sqlite:///{tmp_path}/r.db", connect_args={"check_same_thread": False, "timeout": 30}
        )
        drop = lambda: None  # noqa: E731
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override
    admin = TestClient(app)
    r = admin.post(
        "/api/auth/bootstrap",
        json={"username": "root", "password": "AdminPassword123!", "display_name": "Root"},
    )
    assert r.status_code in (200, 201), r.text
    org = admin.post("/api/organizations", json={"name": "Org", "slug": "org"}).json()["id"]
    yield {
        "org": org,
        "Session": Session,
        "pg": request.param == "pg",
        "clients": [service_account_client(admin, name=f"portal-{i}") for i in range(2)],
    }
    app.dependency_overrides.clear()
    engine.dispose()
    drop()


def _race(racing, bodies, key: str | None):
    with ThreadPoolExecutor(2) as pool:
        futures = [
            pool.submit(_post, client, body, key)
            for client, body in zip(racing["clients"], bodies)
        ]
        return [f.result(timeout=60) for f in futures]


def test_two_simultaneous_requests_create_one_integration(racing, collected, monkeypatch) -> None:
    """As duas passam pela primeira busca da chave ANTES de qualquer uma gravar."""
    barrier = threading.Barrier(2, timeout=30)
    seen = threading.local()
    real = repository.IntegrationRepository.find_by_idempotency_key

    def find(self, organization_id, key):
        found = real(self, organization_id, key)
        if not getattr(seen, "done", False):
            seen.done = True
            barrier.wait()
        return found

    monkeypatch.setattr(repository.IntegrationRepository, "find_by_idempotency_key", find)
    responses = _race(racing, [okta_body(racing["org"])] * 2, "k1")

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum("Idempotency-Replayed" in r.headers for r in responses) == 1
    with racing["Session"]() as db:
        assert db.query(models.Integration).count() == 1
    assert len(collected) == 1


def test_twin_committed_after_the_second_key_lookup_is_replayed(
    racing, collected, monkeypatch
) -> None:
    """Sem trava de linha a gêmea pode gravar depois da segunda busca da chave. Quem
    a encontra é a leitura das fontes da organização, e a resposta ainda é a dela."""
    client, body = racing["clients"][0], okta_body(racing["org"])
    first = _post(client, body, "k1")
    monkeypatch.setattr(
        repository.IntegrationRepository, "find_by_idempotency_key", lambda *_: None
    )
    again = _post(client, body, "k1")

    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert "Idempotency-Replayed" in again.headers
    assert len(collected) == 1


def test_simultaneous_same_source_without_key(racing, collected, monkeypatch) -> None:
    """Sem chave quem serializa é a trava da organização, que só existe no Postgres."""
    if not racing["pg"]:
        pytest.skip("SQLite não tem trava de linha")
    barrier = threading.Barrier(2, timeout=30)
    real = repository.IntegrationRepository.lock_organization

    def lock(self, organization):
        barrier.wait()
        return real(self, organization)

    monkeypatch.setattr(repository.IntegrationRepository, "lock_organization", lock)
    responses = _race(racing, [okta_body(racing["org"])] * 2, None)
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert len(collected) == 1


# ── Mesma fonte ──────────────────────────────────────────────────────────


def _cs(org_id: int, **over) -> dict:
    return {
        "organization_id": org_id,
        "name": "CS",
        "platform": "crowdstrike",
        "client_id": "conta-1",
        "client_secret": "s",
        "base_url": "https://api.example.com",
        **over,
    }


@pytest.mark.parametrize(
    "url",
    [
        "https://tenant-a.example.com",
        "https://TENANT-A.example.com/",
        "tenant-a.example.com",
        "https://tenant-a.example.com:443",
    ],
)
def test_same_source_is_409_with_the_existing_id(env, portal, collected, url) -> None:  # noqa: F811
    integration_id = _ok(_post(portal, okta_body(env["org_a"])))
    r = _post(portal, okta_body(env["org_a"], base_url=url, api_token="outro", name="B"), "k9")
    assert r.status_code == 409, r.text
    assert error_code(r) == "integration.source_already_connected"
    assert r.json()["error"]["details"] == {"integration_id": integration_id}
    assert _count(env) == 1


def test_two_accounts_of_the_same_vendor_are_allowed(env, portal, collected) -> None:  # noqa: F811
    _ok(_post(portal, _cs(env["org_a"])))
    _ok(_post(portal, _cs(env["org_a"], client_id="conta-2")))
    assert _count(env) == 2


def test_absent_optional_field_does_not_differentiate(env, portal, collected) -> None:  # noqa: F811
    body = {
        "organization_id": env["org_a"], "name": "EDR", "platform": "segark_edr",
        "base_url": "https://edr.example.com", "client_secret": "sedr_" + "a" * 40,
    }
    _ok(_post(portal, {**body, "tenant_id": "alerts"}))
    r = _post(portal, body)
    assert error_code(r) == "integration.source_already_connected", r.text


def test_vendor_without_comparable_fields_is_never_a_duplicate(env, portal, collected) -> None:  # noqa: F811
    """Fontes push (e Cloudflare sem zonas) não trazem campo que diga qual é a conta."""
    push = {"organization_id": env["org_a"], "name": "Win", "platform": "windows_event_log"}
    cloudflare = {
        "organization_id": env["org_a"], "name": "CF", "platform": "cloudflare", "client_secret": "t",
    }
    for body in (push, push, cloudflare, {**cloudflare, "client_secret": "t2", "tenant_id": "a" * 32}):
        _ok(_post(portal, body))


def test_inactive_and_other_organization_do_not_conflict(env, portal, collected) -> None:  # noqa: F811
    admin = env["global_admin"]
    first = _ok(_post(portal, okta_body(env["org_a"])))
    _ok(_post(portal, okta_body(env["org_b"])))
    assert admin.delete(f"/api/integrations/{first}").status_code == 200
    _ok(_post(portal, okta_body(env["org_a"])))


def test_only_write_can_force(env, portal, collected) -> None:  # noqa: F811
    first = _ok(_post(portal, okta_body(env["org_a"])))
    r = _post(portal, okta_body(env["org_a"]), allow_duplicate_source="true")
    assert r.status_code == 403
    assert error_code(r) == "integration.duplicate_source_not_allowed"

    admin = env["global_admin"]
    assert _post(admin, okta_body(env["org_a"])).status_code == 409
    assert _ok(_post(admin, okta_body(env["org_a"]), allow_duplicate_source="true")) != first


# ── Filha de parceiro ────────────────────────────────────────────────────


def test_restricted_is_refused_where_a_partner_child_collects(env, portal, collected) -> None:  # noqa: F811
    with env["Session"]() as db:
        parent = models.Integration(
            organization_id=env["org_b"], name="pai", platform="sophos", kind="partner"
        )
        db.add(parent)
        db.flush()
        child = models.Integration(
            organization_id=env["org_a"], name="filha", platform="sophos",
            parent_integration_id=parent.id, region="eu01",
        )
        db.add(child)
        db.commit()
        child_id = child.id

    def body(org: str) -> dict:
        return {
            "organization_id": env[org], "name": "S", "platform": "sophos",
            "client_id": f"c-{org}", "client_secret": "s", "region": "eu01",
        }

    r = _post(portal, body("org_a"))
    assert r.status_code == 409, r.text
    assert error_code(r) == "integration.managed_by_partner"

    # Outra plataforma na mesma organização, e a organização só do pai: livres.
    _ok(_post(portal, okta_body(env["org_a"])))
    _ok(_post(portal, body("org_b")))
    # A regra é do chamador restrito, e a filha não conta como "mesma fonte".
    _ok(_post(env["global_admin"], body("org_a")))

    with env["Session"]() as db:
        db.get(models.Integration, child_id).is_active = False
        db.query(models.Integration).filter_by(client_id="c-org_a").update({"is_active": False})
        db.commit()
    _ok(_post(portal, body("org_a")))
