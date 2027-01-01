"""Apoio dos testes da API de enriquecimento: banco, organizações e sinais.

Os sinais do motor (contadores e tentativas) entram por um Redis em memória com
as mesmas chaves do de verdade, gravados pelas funções de escrita do produto.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

import fakeredis
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.collectors.enrich import config_loader
from backend.app.db import database, models
from backend.app.db.database import Base, get_session
from backend.app.main import app

BASE = "/api/collectors/enrichment"
PASSWORD = "AdminPassword123!"


class Api:
    """Administrador global de uma instalação vazia, com atalhos de cadastro."""

    def __init__(self, client: TestClient, session_factory: Any) -> None:
        self.client = client
        self.Session = session_factory
        self._clients: List[TestClient] = []

    # ── chamadas ──
    def get(self, path: str, **kw: Any):
        return self.client.get(f"{BASE}{path}", **kw)

    def post(self, path: str, **kw: Any):
        return self.client.post(f"{BASE}{path}", **kw)

    def patch(self, path: str, **kw: Any):
        return self.client.patch(f"{BASE}{path}", **kw)

    def delete(self, path: str, **kw: Any):
        return self.client.delete(f"{BASE}{path}", **kw)

    # ── cadastros ──
    def org(self, name: str, parent: Optional[int] = None) -> int:
        r = self.client.post("/api/organizations", json={"name": name, "slug": name.lower()})
        assert r.status_code in (200, 201), r.text
        org_id = int(r.json()["id"])
        if parent is not None:
            with self.Session() as db:
                db.get(models.Organization, org_id).parent_organization_id = parent
                db.commit()
        return org_id

    def table(
        self,
        org: int,
        name: str,
        rows: Optional[Dict[str, Dict[str, Any]]] = None,
        *,
        match_mode: str = "exact",
        key_kind: str = "user",
    ) -> Dict[str, Any]:
        r = self.post(
            "/tables",
            json={
                "name": name,
                "organization_id": org,
                "match_mode": match_mode,
                "key_kind": key_kind,
            },
        )
        assert r.status_code == 201, r.text
        if rows is not None:
            v = self.post(
                f"/tables/{r.json()['id']}/versions",
                json={"rows": rows, "commit_message": "v1"},
            )
            assert v.status_code in (200, 201), v.text
        return next(t for t in self.get("/tables").json() if t["id"] == r.json()["id"])

    def source(self, org: int, name: str, enricher: str = "virustotal", **over: Any) -> Dict[str, Any]:
        body = {
            "name": name,
            "enricher": enricher,
            "organization_id": org,
            "secret": "chave-de-teste",
            **over,
        }
        r = self.post("/sources", json=body)
        assert r.status_code == 201, r.text
        return r.json()

    def policy(
        self, org: int, rules: Optional[List[dict]] = None, *, name: str = "p", enable: bool = True
    ) -> str:
        r = self.post("/policies", json={"name": name, "organization_id": org})
        assert r.status_code == 201, r.text
        policy_id = r.json()["id"]
        if rules is not None:
            v = self.publish(policy_id, rules)
            assert v.status_code in (200, 201), v.text
            if enable:
                e = self.post(f"/policies/{policy_id}/enable", params={"enabled": True})
                assert e.status_code == 200, e.text
        return policy_id

    def publish(self, policy_id: str, rules: List[dict], **over: Any):
        return self.post(
            f"/policies/{policy_id}/versions",
            json={"rules": rules, "commit_message": "ajuste", **over},
        )

    def admin_of(self, org: int, username: str) -> "Api":
        """Administrador restrito a uma organização (e às filhas dela)."""
        r = self.client.post(
            "/api/auth/users",
            json={
                "username": username,
                "password": PASSWORD,
                "role": "admin",
                "organization_id": org,
            },
        )
        assert r.status_code == 200, r.text
        client = TestClient(app)
        self._clients.append(client)
        r = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert r.status_code == 200, r.text
        return Api(client, self.Session)

    def close(self) -> None:
        for client in self._clients:
            client.close()


def table_rule(rule_id: str = "dono", table: Optional[str] = "ativos", **over: Any) -> dict:
    rule: Dict[str, Any] = {
        "id": rule_id,
        "enricher": "table_exact",
        "table": table,
        "key": {
            "source": "normalized.actor.user.name",
            "kind": "user",
            "normalize": ["lower"],
        },
        "outputs": [{"from": "dono", "target": "_centralops.enrichment.dono"}],
        **over,
    }
    if rule["table"] is None:
        del rule["table"]
    return rule


def source_rule(rule_id: str = "rep", source: Optional[str] = "vt", **over: Any) -> dict:
    rule: Dict[str, Any] = {
        "id": rule_id,
        "enricher": "virustotal",
        "source": source,
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "malicious", "target": "_centralops.enrichment.vt.malicious"}],
        **over,
    }
    if rule["source"] is None:
        del rule["source"]
    return rule


@contextmanager
def enrichment_api(monkeypatch: Any) -> Iterator[Api]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override_get_session
    # A carga de tabela do motor abre a própria sessão, fora da requisição.
    monkeypatch.setattr(database, "SessionLocal", factory)
    config_loader.reset_process_memo()
    with TestClient(app) as client:
        r = client.post("/api/auth/bootstrap", json={"username": "admin", "password": PASSWORD})
        assert r.status_code == 200, r.text
        api = Api(client, factory)
        try:
            yield api
        finally:
            api.close()
            app.dependency_overrides.clear()
            config_loader.reset_process_memo()
            Base.metadata.drop_all(bind=engine)


def signals(monkeypatch: Any) -> Any:
    """Redis em memória no lugar do que guarda contadores e tentativas."""
    server = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("backend.app.collectors.observability_store._redis", lambda: server)
    return server


def signals_down(monkeypatch: Any) -> None:
    class _Down:
        def __getattr__(self, name: str) -> Any:
            def _fail(*args: Any, **kwargs: Any) -> Any:
                raise ConnectionError("redis fora do ar")

            return _fail

    monkeypatch.setattr("backend.app.collectors.observability_store._redis", lambda: _Down())
