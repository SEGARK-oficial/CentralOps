"""Apoio comum dos testes das rotas da auditoria de UI/UX (dez/2026).

SQLite em memória + ``TestClient`` com ``get_session`` sobrescrito — o mesmo
arranjo de ``test_integrations_bulk_deactivate.py``. Usuários escopados são
criados pela API (admin global → ``/api/auth/users``) para que permissão e
escopo de tenant passem pelo caminho real de autenticação.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

from contextlib import contextmanager
from typing import Any, Callable, Iterator
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.db import database as db_module
from backend.app.db import models
from backend.app.db.database import Base, get_session
from backend.app.main import app

PASSWORD = "TestPassword123!"


@contextmanager
def ambiente(monkeypatch) -> Iterator[tuple[Callable[[], TestClient], Any]]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    # Caminhos que abrem sessão própria (ex.: ``can_access_subtree`` sem sessão).
    monkeypatch.setattr(db_module, "SessionLocal", Session)

    def _session():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = _session
    clients: list[TestClient] = []

    def make_client() -> TestClient:
        c = TestClient(app)
        clients.append(c)
        return c

    try:
        yield make_client, Session
    finally:
        for c in clients:
            c.close()
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def bootstrap_admin(client: TestClient) -> None:
    r = client.post(
        "/api/auth/bootstrap",
        json={"username": "admin", "password": "AdminPassword123!", "display_name": "Admin Global"},
    )
    assert r.status_code == 200, r.text


def create_user(admin: TestClient, username: str, role: str, organization_id: int | None) -> None:
    payload: dict[str, Any] = {
        "username": username,
        "password": PASSWORD,
        "display_name": username.title(),
        "role": role,
    }
    if organization_id is not None:
        payload["organization_id"] = organization_id
    r = admin.post("/api/auth/users", json=payload)
    assert r.status_code == 200, r.text


def login(client: TestClient, username: str) -> TestClient:
    r = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


def user_client(make_client, admin: TestClient, username: str, role: str, org_id: int | None) -> TestClient:
    create_user(admin, username, role, org_id)
    return login(make_client(), username)


def seed_org(Session, name: str | None = None) -> int:
    name = name or f"Org {uuid4().hex[:6]}"
    with Session() as s:
        org = models.Organization(name=name, slug=name.lower().replace(" ", "-"), is_active=True)
        s.add(org)
        s.commit()
        return org.id


def seed_integration(Session, org_id: int, *, platform: str = "sophos", name: str = "Sophos", **extra) -> int:
    with Session() as s:
        params = dict(
            organization_id=org_id,
            name=name,
            platform=platform,
            region="us01",
            tenant_id="tenant-abc",
            access_token="tok-xyz",
        )
        params.update(extra)
        with_secret = params.pop("with_secret", platform == "sophos")
        integ = models.Integration(**params)
        if with_secret:
            # Pré-requisito do agendamento (``has_resolvable_credentials``).
            # Valor fictício de teste, cifrado pela mesma rotina da produção.
            from backend.app.services import integration_secrets

            integ.client_id = "test-client-id"
            integration_secrets.write_secret(integ, "client_secret", "fake-test-secret")
        s.add(integ)
        s.commit()
        return integ.id
