"""Borda HTTP da ingestão push: auditoria fora do caminho de dados e
``X-CentralOps-Batch-Id`` (id de dedupe por posição no lote)."""
from __future__ import annotations

import asyncio
import gzip
import json
import re
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import main as app_main
from backend.app.collectors.dataplane import kafka_transport, raw
from backend.app.collectors.pipeline import _resolve_message_id
from backend.app.collectors.state.dedupe_window import DedupeWindow
from backend.app.collectors.vendors.push_ingest import FortiGateTrafficCollector
from backend.app.db import models
from backend.app.db.database import Base, get_session
from backend.app.main import app
from backend.app.routers import agent_ingest
from backend.app.routers import ingest as ingest_router

_BODY = b'{"msg":"linha-do-cliente"}\n{"msg":"linha-do-cliente"}'


class _Broker:
    """No lugar do produtor Kafka: ``produce_raw`` de verdade roda por cima."""

    def __init__(self) -> None:
        self.records: List[tuple[bytes, Dict[str, Any]]] = []
        self.down = False

    def _produce_value(self, _dest: str, value: bytes, key: bytes, _topic: str, **_kw: Any) -> None:
        if self.down:
            raise TimeoutError("sem ack")
        self.records.append((key, json.loads(value)))

    def events(self) -> List[Dict[str, Any]]:
        return [e for _k, doc in self.records for e in doc["events"]]

    def ids(self) -> List[str]:
        return [i for _k, doc in self.records for i in doc.get("ids", [])]

    def placement(self) -> Dict[str, bytes]:
        return {i: key for key, doc in self.records for i in doc.get("ids", [])}


@pytest.fixture()
def env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override
    # O middleware de auditoria abre a própria sessão, fora do ``Depends``.
    monkeypatch.setattr(app_main, "SessionLocal", Session)

    broker = _Broker()
    monkeypatch.setattr(raw, "_ensure_raw_topic", lambda: None)
    monkeypatch.setattr(kafka_transport, "_producer_thread", broker)

    with Session() as db:
        org = models.Organization(name="Tenant", slug="tenant")
        db.add(org)
        db.flush()
        integ = models.Integration(
            organization_id=org.id, name="edge", platform="fortinet_fortigate", is_active=True
        )
        db.add(integ)
        db.commit()
        integ_id = integ.id

    client = TestClient(app)
    creds = {"username": "admin", "password": "AdminPass1!"}
    client.post("/api/auth/bootstrap", json={**creds, "display_name": "Admin"})
    assert client.post("/api/auth/login", json=creds).status_code == 200
    token = client.post(f"/api/ingest/integrations/{integ_id}/token").json()["token"]

    def audit_rows() -> List[tuple[str, str, str | None]]:
        with Session() as db:
            return [
                (r.method, r.endpoint, r.request_payload)
                for r in db.query(models.AuditLog).order_by(models.AuditLog.id)
            ]

    yield client, integ_id, token, broker, audit_rows

    client.close()
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)


def _headers(token: str, batch_id: str | None = None, **extra: str) -> Dict[str, str]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson", **extra}
    if batch_id is not None:
        headers["X-CentralOps-Batch-Id"] = batch_id
    return headers


def _asgi_post(path: str, headers: Dict[str, str], chunks: List[bytes]) -> tuple[int, int]:
    """POST direto no app ASGI, corpo em pedaços. Devolve (status, pedaços lidos)."""
    pending = list(chunks)
    status: List[int] = []

    async def receive() -> Dict[str, Any]:
        if not pending:
            await asyncio.sleep(3600)
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    async def send(message: Dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status.append(message["status"])

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "client": ("192.0.2.1", 5000), "server": ("testserver", 80),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=20))
    return status[0], len(chunks) - len(pending)


# ── Auditoria ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/ingest/traffic", _BODY),
        ("/api/ingest/traffic/", _BODY),
        ("/api/ingest/hec/traffic/services/collector/event", b'{"event":"linha-do-cliente"}'),
        ("/api/ingest/hec/traffic/services/collector/raw/1.0", b"linha-do-cliente"),
        ("/api/ingest/otlp/traffic/v1/logs", b"{}"),
        ("/api/ingest/firehose/traffic", b'{"requestId":"r","records":[]}'),
    ],
)
def test_data_routes_are_not_audited(env, path, body):
    client, _iid, token, _broker, audit_rows = env
    before = audit_rows()

    client.post(path, content=body, headers=_headers(token))

    assert audit_rows() == before


def test_token_management_is_still_audited(env):
    client, iid, _token, _broker, audit_rows = env
    path = f"/api/ingest/integrations/{iid}/token"
    before = len(audit_rows())

    assert client.post(path, json={"motivo": "rotacao"}).status_code == 200
    assert client.delete(path).status_code == 204

    new = audit_rows()[before:]
    assert [(m, e) for m, e, _p in new] == [("POST", path), ("DELETE", path)]
    assert "rotacao" in (new[0][2] or "")


def test_every_ingest_route_is_classified(env):
    """Rota nova no router tem de cair num dos lados: dados ou gestão."""
    seen = {True: 0, False: 0}
    for route in [*ingest_router.router.routes, *agent_ingest.router.routes]:
        path = "/api" + re.sub(r"\{[^}]+\}", "x", route.path)
        is_data = not route.path.startswith("/ingest/integrations/")
        assert bool(ingest_router.DATA_PATH_RE.fullmatch(path)) is is_data, route.path
        seen[is_data] += 1
    assert seen[True] > 0 and seen[False] > 0


def test_body_is_not_read_before_the_token_is_checked(env):
    status, read = _asgi_post(
        "/api/ingest/traffic", _headers("coi_999_nada"), [b'{"a":', b"1}"]
    )

    assert (status, read) == (401, 0)


def test_chunked_gzip_body_reaches_the_route(env):
    _client, _iid, token, broker, _rows = env
    packed = gzip.compress(_BODY)

    status, _read = _asgi_post(
        "/api/ingest/traffic",
        _headers(token, **{"Content-Encoding": "gzip"}),
        [packed[:7], packed[7:20], packed[20:]],
    )

    assert status == 200
    assert [e["msg"] for e in broker.events()] == ["linha-do-cliente"] * 2


# ── Separação de linhas ─────────────────────────────────────────────────────


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_unicode_line_separator_does_not_split_the_event(env, sep):
    """São caracteres válidos dentro de uma string JSON; só "\\n" separa eventos."""
    client, _iid, token, _broker, _rows = env
    line = json.dumps({"msg": f"antes{sep}depois"}, ensure_ascii=False)
    body = f"{line}\r\n{line}\n".encode()

    r = client.post("/api/ingest/traffic", content=body, headers=_headers(token, "lote-u"))
    assert (r.json()["accepted"], r.json()["parse_errors"]) == (2, 0)

    raw = client.post(
        "/api/ingest/hec/traffic/services/collector/raw/1.0", content=body, headers=_headers(token, "lote-h")
    )
    assert raw.status_code == 200
    assert ingest_router._parse_hec(body, raw=True).events == [{"message": line}] * 2


# ── X-CentralOps-Batch-Id ───────────────────────────────────────────────────


def test_batch_id_keeps_identical_lines_and_absorbs_the_resend(env):
    client, _iid, token, broker, _rows = env

    first = client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, "lote-1"))
    first_ids, first_placement = broker.ids(), broker.placement()
    broker.records.clear()
    client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, "lote-1"))

    assert first.status_code == 200
    assert first.json()["batch_id"] == "lote-1"
    assert first.json()["accepted"] == 2
    assert len(set(first_ids)) == 2
    # Mesmo id no mesmo shard: é onde a janela de dedupe do processor mora.
    assert broker.placement() == first_placement

    window = DedupeWindow(max_ids=10, ttl_seconds=60)
    assert [window.claim(1, i) for i in first_ids] == [True, True]
    window.settle(1, first_ids)
    assert [window.claim(1, i) for i in broker.ids()] == [False, False]


def test_another_batch_id_yields_other_event_ids(env):
    client, _iid, token, broker, _rows = env

    for batch_id in ("lote-1", "lote-2"):
        client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, batch_id))

    assert len(set(broker.ids())) == 4


def test_stamped_id_matches_the_record_id(env):
    """A DLQ ``__raw__`` guarda só os eventos: o replay deriva o id de
    ``_ingest.id``, que precisa ser o mesmo do registro."""
    client, _iid, token, broker, _rows = env
    client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, "lote-1"))
    collector = object.__new__(FortiGateTrafficCollector)

    for _key, doc in broker.records:
        assert [_resolve_message_id(collector, e) for e in doc["events"]] == doc["ids"]


def test_without_batch_id_the_id_stays_a_content_hash(env):
    client, _iid, token, broker, _rows = env

    r = client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token))

    assert r.json()["batch_id"] is None
    assert all("ids" not in doc for _k, doc in broker.records)
    stamped = [e["_ingest"]["id"] for e in broker.events()]
    assert len(stamped) == 2 and len(set(stamped)) == 1


@pytest.mark.parametrize("batch_id", ["a", "A.b_c-9", "x" * 64])
def test_valid_batch_id_is_echoed(env, batch_id):
    client, _iid, token, _broker, _rows = env

    r = client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, batch_id))

    assert (r.status_code, r.json()["batch_id"]) == (200, batch_id)


@pytest.mark.parametrize("batch_id", ["", "x" * 65, "com espaco", "a/b", "a:b"])
def test_invalid_batch_id_is_400_and_stores_nothing(env, batch_id):
    client, _iid, token, broker, _rows = env

    r = client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, batch_id))

    assert r.status_code == 400
    assert r.json()["error"]["code"] == "ingest.invalid_batch_id"
    assert broker.records == []


def test_no_2xx_without_the_broker_ack(env):
    client, _iid, token, broker, _rows = env
    broker.down = True

    r = client.post("/api/ingest/traffic", content=_BODY, headers=_headers(token, "lote-1"))

    assert r.status_code == 503
    assert "batch_id" not in r.json()
