"""Agentes de borda: cadastro, credenciais, roteamento do lote e isolamento entre clientes.

O contrato em uma frase: a organização sai da linha do agente no banco, e nada que ele
mande muda isso.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.app import main as app_main
from backend.app.collectors import edge_agent_tasks, otel_metrics
from backend.app.collectors.dataplane import kafka_transport, raw
from backend.app.core.config import settings
from backend.app.core.rate_limiter import AuthAttemptLimiter, TokenRateLimiter
from backend.app.db import database, models
from backend.app.db.database import Base, get_session
from backend.app.main import app
from backend.app.routers import agent_ingest, ingest
from backend.app.services import edge_agent_origins, edge_agents
from backend.app.syslog import agent as agent_routing
from backend.app.syslog.server import load_source_table

_FORTI = 'date=2026-12-31 time=10:00:00 devname="fw" devid="FG100" type="traffic" subtype="forward" srcip=10.0.0.9'
_STREAM = "traffic"


class _Broker:
    """No lugar do produtor Kafka: ``produce_raw`` de verdade roda por cima."""

    def __init__(self) -> None:
        self.docs: List[Dict[str, Any]] = []
        self.down = False

    def _produce_value(self, _dest: str, value: bytes, _key: bytes, _topic: str, **_kw: Any) -> None:
        if self.down:
            raise TimeoutError("sem ack")
        self.docs.append(json.loads(value))

    def events(self, integration_id: int | None = None) -> List[Dict[str, Any]]:
        return [e for d in self.docs if integration_id in (None, d["integration_id"]) for e in d["events"]]

    def ids_by_line(self) -> Dict[str, str]:
        return {e["msg"]: i for d in self.docs for e, i in zip(d["events"], d["ids"])}


class _Env:
    def __init__(self, client: TestClient, Session: Any, broker: _Broker) -> None:
        self.client, self.Session, self.broker = client, Session, broker
        self.org: Dict[str, int] = {}
        self.integ: Dict[str, int] = {}

    def create(self, org: str = "a", name: str = "Matriz", **extra: Any) -> Dict[str, Any]:
        r = self.client.post("/api/agents", json={"name": name, "organization_id": self.org[org], **extra})
        assert r.status_code == 201, r.text
        return r.json()

    def enroll(self, code: str, **extra: Any):
        return TestClient(app).post("/api/ingest/agent/enroll", json={"code": code, "version": "0.1.0", **extra})

    def agent(self, org: str = "a", **extra: Any) -> tuple[int, str]:
        """Agente registrado: ``(id, token)``."""
        created = self.create(org, **extra)
        r = self.enroll(created["enroll_code"])
        assert r.status_code == 200, r.text
        return created["agent"]["id"], r.json()["token"]

    def source(self, agent_id: int | None, cidr: str = "10.0.0.0/24", org: str = "a", **extra: Any):
        return self.client.post("/api/syslog/sources", json={
            "integration_id": self.integ[org], "name": "fw", "source_cidr": cidr,
            "default_stream": _STREAM, "agent_id": agent_id, **extra,
        })

    def send(self, token: str, *lines: Any, batch: str | None = "lote-1", **headers: str):
        body = "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines).encode()
        return self.post(token, gzip.compress(body), batch, **{"Content-Encoding": "gzip", **headers})

    def post(self, token: str, body: bytes, batch: str | None = "lote-1", **headers: str):
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/x-ndjson", **headers}
        if batch is not None:
            headers["X-CentralOps-Batch-Id"] = batch
        return TestClient(app).post("/api/ingest/agent/events", content=body, headers=headers)

    def beat(self, token: str, **report: Any):
        return TestClient(app).post(
            "/api/ingest/agent/heartbeat", json={"version": "0.1.0", **report},
            headers={"Authorization": f"Bearer {token}"},
        )

    def edit(self, agent_id: int, **values: Any) -> None:
        with self.Session() as db:
            db.query(models.EdgeAgent).filter_by(id=agent_id).update(values)
            db.commit()

    def read(self, agent_id: int) -> Dict[str, Any]:
        r = self.client.get(f"/api/agents/{agent_id}")
        assert r.status_code == 200, r.text
        return r.json()


def _line(message: str = _FORTI, peer: str = "10.0.0.1", transport: str = "udp", received_at: Any = "agora") -> Dict:
    if received_at == "agora":
        received_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {"message": message, "_agent": {"received_at": received_at, "peer": peer, "transport": transport}}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    # Em arquivo, uma conexão por sessão: aqui a auditoria usa o mesmo banco e grava
    # enquanto outra thread fecha a sessão da requisição. Numa conexão só, o sqlite3 quebra.
    engine = create_engine(f"sqlite:///{tmp_path}/env.db")
    # Banco descartável: sem isto, criar as tabelas leva 0,4 s em vez de 0,03 s por teste.
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA journal_mode=MEMORY"))
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA synchronous=OFF"))
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override
    # Auditoria e tarefa periódica abrem a própria sessão, fora do ``Depends``.
    monkeypatch.setattr(app_main, "SessionLocal", Session)
    monkeypatch.setattr(database, "SessionLocal", Session)
    broker = _Broker()
    monkeypatch.setattr(raw, "_ensure_raw_topic", lambda: None)
    monkeypatch.setattr(kafka_transport, "_producer_thread", broker)
    monkeypatch.setattr(edge_agent_origins, "_client", fakeredis.FakeRedis(decode_responses=True))
    monkeypatch.setattr(agent_ingest, "auth_attempt_limiter", AuthAttemptLimiter())
    monkeypatch.setattr(agent_ingest, "edge_agent_rate_limiter", TokenRateLimiter(max_requests_per_minute=600))
    agent_routing.clear_cache()

    env = _Env(TestClient(app), Session, broker)
    with Session() as db:
        for key in ("a", "b"):
            org = models.Organization(name=f"Org {key}", slug=f"org-{key}")
            db.add(org)
            db.flush()
            integ = models.Integration(
                organization_id=org.id, name=f"FG {key}", platform="fortinet_fortigate", is_active=True
            )
            pull = models.Integration(organization_id=org.id, name="EDR", platform="sophos", is_active=True)
            db.add_all([integ, pull])
            db.flush()
            env.org[key], env.integ[key], env.integ[f"{key}-pull"] = org.id, integ.id, pull.id
        db.commit()
    creds = {"username": "admin", "password": "AdminPass1!"}
    assert env.client.post("/api/auth/bootstrap", json={**creds, "display_name": "Admin"}).status_code == 200
    yield env
    env.client.close()
    agent_routing.clear_cache()
    app.dependency_overrides.clear()
    engine.dispose()


def _code(r) -> str:
    return r.json()["error"]["code"]


# ── cadastro ───────────────────────────────────────────────────────────────

def test_agente_novo_fica_pendente_e_o_codigo_so_aparece_na_criacao(env):
    created = env.create(default_integration_id=env.integ["a"], default_stream=_STREAM)
    agent, code = created["agent"], created["enroll_code"]

    assert code.startswith(f"coe_{agent['id']}_")
    assert agent["state"] == "pending" and agent["enroll_expires_at"] == created["enroll_expires_at"]
    assert agent["organization_name"] == "Org a" and agent["default_integration_name"] == "FG a"
    assert agent["source_count"] == 0 and agent["dropped_events"] is None
    assert created["enroll_expires_at"].endswith("Z")

    detail = env.read(agent["id"])
    assert detail["unknown_sources"] == [] and code not in json.dumps(detail)
    assert [a["id"] for a in env.client.get("/api/agents").json()] == [agent["id"]]
    with env.Session() as db:
        row = db.get(models.EdgeAgent, agent["id"])
        assert code not in {str(v) for v in vars(row).values()} and len(row.enroll_code_hash) == 64


@pytest.mark.parametrize("body,code", [
    ({"default_integration_id": "b", "default_stream": _STREAM}, "agents.integration_other_organization"),
    ({"default_integration_id": "a-pull", "default_stream": "alerts"}, "syslog.not_push_integration"),
    ({"default_integration_id": "a", "default_stream": "nao-existe"}, "syslog.unknown_stream"),
    ({"default_integration_id": "a"}, "agents.incomplete_default"),
    ({"default_stream": _STREAM}, "agents.incomplete_default"),
    ({"name": "   "}, "agents.invalid_name"),
])
def test_validacao_do_cadastro(env, body, code):
    if isinstance(body.get("default_integration_id"), str):
        body = {**body, "default_integration_id": env.integ[body["default_integration_id"]]}
    r = env.client.post("/api/agents", json={"name": "x", "organization_id": env.org["a"], **body})
    assert r.status_code == 422 and _code(r) == code, r.text


def test_edicao_troca_e_limpa_a_integracao_padrao(env):
    agent_id = env.create()["agent"]["id"]
    url = f"/api/agents/{agent_id}"
    r = env.client.patch(url, json={"name": "Filial", "default_integration_id": env.integ["a"], "default_stream": _STREAM})
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["default_stream"]) == ("Filial", _STREAM)
    r = env.client.patch(url, json={"default_integration_id": None})
    assert r.status_code == 200, r.text
    assert (r.json()["default_integration_id"], r.json()["default_stream"]) == (None, None)
    assert env.client.patch(url, json={"organization_id": env.org["b"]}).status_code == 422


def test_exclusao_recusada_enquanto_houver_fonte(env):
    agent_id = env.create()["agent"]["id"]
    source_id = env.source(agent_id).json()["id"]
    assert env.read(agent_id)["source_count"] == 1
    r = env.client.delete(f"/api/agents/{agent_id}")
    assert r.status_code == 409 and _code(r) == "agents.has_sources"
    assert env.client.delete(f"/api/syslog/sources/{source_id}").status_code == 204
    assert env.client.delete(f"/api/agents/{agent_id}").status_code == 204
    assert env.client.get(f"/api/agents/{agent_id}").status_code == 404


def test_estados(env):
    agent_id, token = env.agent()
    # Registrado, mas o serviço ainda não deu sinal: não está no ar.
    fresh = env.read(agent_id)
    assert fresh["state"] == "silent" and fresh["enrolled_at"] and fresh["last_seen_at"] is None
    assert env.beat(token).status_code == 200
    assert env.read(agent_id)["state"] == "online"
    now = edge_agents.utcnow()
    env.edit(agent_id, last_seen_at=now - timedelta(seconds=170))
    assert env.read(agent_id)["state"] == "online"
    env.edit(agent_id, last_seen_at=now - timedelta(seconds=190))
    assert env.read(agent_id)["state"] == "silent"
    # Código para reinstalar não devolve o agente a "pendente".
    assert env.client.post(f"/api/agents/{agent_id}/enroll-code").status_code == 200
    again = env.read(agent_id)
    assert again["state"] == "silent" and again["enroll_expires_at"] is None


# ── isolamento entre organizações ──────────────────────────────────────────

def test_admin_de_uma_organizacao_nao_alcanca_agente_de_outra(env):
    agent_id = env.create("a")["agent"]["id"]
    r = env.client.post("/api/auth/users", json={
        "username": "adm-b", "password": "AdminPass2!", "display_name": "B", "role": "admin",
        "organization_id": env.org["b"],
    })
    assert r.status_code in (200, 201), r.text
    other = TestClient(app)
    assert other.post("/api/auth/login", json={"username": "adm-b", "password": "AdminPass2!"}).status_code == 200

    assert other.get("/api/agents").json() == []
    assert other.get("/api/agents", params={"organization_id": env.org["a"]}).json() == []
    url = f"/api/agents/{agent_id}"
    for r in (
        other.get(url), other.patch(url, json={"name": "x"}), other.delete(url),
        other.post(f"{url}/enroll-code"), other.post(f"{url}/revoke"),
        other.post("/api/agents", json={"name": "x", "organization_id": env.org["a"]}),
        other.post("/api/syslog/sources", json={
            "integration_id": env.integ["b"], "name": "x", "source_cidr": "10.0.0.0/24",
            "default_stream": _STREAM, "agent_id": agent_id,
        }),
    ):
        assert r.status_code == 403, r.text
    # O dela ela administra.
    r = other.post("/api/agents", json={"name": "B", "organization_id": env.org["b"]})
    assert r.status_code == 201, r.text
    assert [a["organization_id"] for a in other.get("/api/agents").json()] == [env.org["b"]]
    other.close()


def test_rotas_da_tela_exigem_admin(env):
    anon = TestClient(app)
    assert anon.get("/api/agents").status_code == 401
    env.client.post("/api/auth/users", json={
        "username": "leitor", "password": "LeitorPass1!", "display_name": "L", "role": "user",
        "organization_id": env.org["a"],
    })
    reader = TestClient(app)
    assert reader.post("/api/auth/login", json={"username": "leitor", "password": "LeitorPass1!"}).status_code == 200
    assert reader.get("/api/agents").status_code == 403


def test_duas_organizacoes_com_a_mesma_rede_nao_se_misturam(env):
    (id_a, token_a), (id_b, token_b) = env.agent("a"), env.agent("b")
    assert env.source(id_a, org="a").status_code == 201
    assert env.source(id_b, org="b").status_code == 201  # sem conflito de origem

    assert env.send(token_a, _line(f"{_FORTI} de=a")).status_code == 200
    assert env.send(token_b, _line(f"{_FORTI} de=b")).status_code == 200

    for key, agent_id in (("a", id_a), ("b", id_b)):
        (event,) = env.broker.events(env.integ[key])
        assert event["msg"].endswith(f"de={key}") and event["_ingest"]["agent_id"] == agent_id


def test_agente_nao_entrega_em_integracao_de_outra_organizacao(env):
    agent_id, token = env.agent("a")
    r = env.source(agent_id, org="b")
    assert r.status_code == 422 and _code(r) == "syslog.agent_other_organization"
    # Mesmo com o banco apontando para a outra organização, o roteamento não a usa.
    env.edit(agent_id, default_integration_id=env.integ["b"], default_stream=_STREAM)
    crossed = env.source(None, org="b").json()["id"]
    with env.Session() as db:
        db.query(models.SyslogSource).filter_by(id=crossed).update({"agent_id": agent_id})
        db.commit()
    r = env.send(token, _line())
    assert (r.status_code, r.json()["accepted"], r.json()["unknown_source"]) == (207, 0, 1)
    assert env.broker.events() == []


def test_receptor_direto_e_agente_nao_veem_a_fonte_um_do_outro(env):
    agent_id, token = env.agent()
    assert env.source(agent_id, "10.0.0.0/24").status_code == 201
    assert env.source(None, "10.0.9.0/24").status_code == 201

    table = load_source_table()
    assert table.resolve("10.0.0.1", 514, "udp") is None
    assert table.resolve("10.0.9.1", 514, "udp") is not None

    r = env.send(token, _line(peer="10.0.0.1"), _line(peer="10.0.9.1"))
    assert (r.json()["accepted"], r.json()["unknown_source"]) == (1, 1)


# ── fontes syslog ligadas a agente ─────────────────────────────────────────

def test_fonte_de_agente_aceita_rede_aberta_e_a_direta_nao(env):
    agent_id = env.create()["agent"]["id"]
    source = env.source(agent_id, "0.0.0.0/0")
    assert source.status_code == 201, source.text
    assert (source.json()["agent_id"], source.json()["agent_name"]) == (agent_id, "Matriz")
    assert _code(env.source(None, "0.0.0.0/0")) == "syslog.open_cidr"

    # Voltar para o receptor direto tornaria a rede aberta a credencial.
    url = f"/api/syslog/sources/{source.json()['id']}"
    r = env.client.patch(url, json={"agent_id": None})
    assert r.status_code == 422 and _code(r) == "syslog.open_cidr"
    r = env.client.patch(url, json={"agent_id": None, "source_cidr": "10.0.0.0/24"})
    assert r.status_code == 200 and r.json()["agent_id"] is None and r.json()["agent_name"] is None


def test_filtro_por_agente_e_edicao_sem_tocar_no_vinculo(env):
    agent_id = env.create()["agent"]["id"]
    source = env.source(agent_id).json()
    env.source(None, "10.0.9.0/24")
    listed = env.client.get("/api/syslog/sources", params={"agent_id": agent_id}).json()
    assert [(s["id"], s["agent_name"]) for s in listed] == [(source["id"], "Matriz")]
    assert len(env.client.get("/api/syslog/sources").json()) == 2
    r = env.client.patch(f"/api/syslog/sources/{source['id']}", json={"name": "outro"})
    assert (r.json()["agent_id"], r.json()["agent_name"]) == (agent_id, "Matriz")


def test_conflito_de_origem_so_existe_dentro_do_mesmo_agente(env):
    with env.Session() as db:
        second = models.Integration(
            organization_id=env.org["a"], name="FG a2", platform="fortinet_fortigate", is_active=True
        )
        db.add(second)
        db.commit()
        env.integ["a2"] = second.id
    first, other = env.create()["agent"]["id"], env.create()["agent"]["id"]
    assert env.source(None).status_code == 201
    assert env.source(first).status_code == 201
    r = env.source(first, org="a2")
    assert r.status_code == 409 and _code(r) == "syslog.origin_in_use" and "certificado" not in r.text
    moved = env.source(other, org="a2")
    assert moved.status_code == 201
    r = env.client.patch(f"/api/syslog/sources/{moved.json()['id']}", json={"agent_id": first})
    assert r.status_code == 409
    r = env.client.patch(f"/api/syslog/sources/{moved.json()['id']}", json={"agent_id": None})
    assert r.status_code == 409


def test_porta_e_certificado_nao_valem_para_fonte_de_agente(env):
    agent_id = env.create()["agent"]["id"]
    assert _code(env.source(agent_id, listen_port=514)) == "syslog.not_for_agent_source"
    assert _code(env.source(agent_id, client_cert_pem="-----BEGIN")) == "syslog.not_for_agent_source"
    direct = env.source(None, listen_port=1514).json()
    r = env.client.patch(f"/api/syslog/sources/{direct['id']}", json={"agent_id": agent_id})
    assert r.status_code == 200 and r.json()["listen_port"] is None


# ── registro ───────────────────────────────────────────────────────────────

def test_codigo_usado_vencido_ou_invalido_da_a_mesma_resposta(env):
    created = env.create()
    code, agent_id = created["enroll_code"], created["agent"]["id"]
    r = env.enroll(code, hostname="fw-relay\u0000-01", os="linux", arch="amd64")
    assert r.status_code == 200, r.text
    assert (r.json()["agent_id"], r.json()["name"]) == (agent_id, "Matriz")
    assert r.json()["token"].startswith(f"coa_{agent_id}_")
    detail = env.read(agent_id)
    assert (detail["state"], detail["hostname"], detail["version"], detail["arch"]) == ("silent", "fw-relay-01", "0.1.0", "amd64")
    used = env.enroll(code)

    late = env.create()
    env.edit(late["agent"]["id"], enroll_expires_at=edge_agents.utcnow() - timedelta(seconds=1))
    expired = env.enroll(late["enroll_code"])
    invalid = env.enroll(f"coe_{agent_id}_{'x' * 43}")

    assert {r.status_code for r in (used, expired, invalid)} == {401}
    assert len({r.text for r in (used, expired, invalid)}) == 1
    assert isinstance(used.json()["detail"], str)
    # O token de quem registrou primeiro segue valendo.
    assert env.beat(r.json()["token"]).status_code == 200


@pytest.mark.parametrize("code", [None, 7, "", "coe_1_", "coe_99999999999999999999_" + "x" * 43, "coa_1_" + "x" * 43])
def test_codigo_malformado_e_401_com_detail_em_texto(env, code):
    r = env.enroll(code)
    assert r.status_code == 401 and isinstance(r.json()["detail"], str)


@pytest.mark.parametrize("meanwhile", ["usado", "substituido"])
def test_a_troca_vale_uma_vez_mesmo_com_leitura_velha(tmp_path, meanwhile):
    """Duas requisições leem o mesmo código vivo; antes de a segunda gravar, ele já foi
    usado, ou a tela emitiu outro. Quem segura a segunda é o UPDATE condicional."""
    engine = create_engine(f"sqlite:///{tmp_path / 'agentes.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    now = edge_agents.utcnow()
    with Session() as db:
        org = models.Organization(name="o", slug="o")
        db.add(org)
        db.flush()
        agent = models.EdgeAgent(organization_id=org.id, name="a")
        db.add(agent)
        db.flush()
        code, agent_id = edge_agents.issue_code(agent, now), agent.id
        db.commit()

    with Session() as first, Session() as second:
        stale = second.get(models.EdgeAgent, agent_id)
        second.commit()  # solta a leitura; o objeto lido continua na sessão, com o código vivo
        if meanwhile == "usado":
            _, valid_token = edge_agents.redeem_code(first, code, now, remote_ip=None, reported={})
        else:
            newer = edge_agents.issue_code(first.get(models.EdgeAgent, agent_id), now)
            first.commit()
        assert stale.enroll_code_hash is not None

        assert edge_agents.redeem_code(second, code, now, remote_ip=None, reported={}) is None
        second.expire_all()
        if meanwhile == "substituido":
            _, valid_token = edge_agents.redeem_code(first, newer, now, remote_ip=None, reported={})
        assert edge_agents.find_by_token(second, valid_token) is not None
    engine.dispose()


def test_muitas_tentativas_do_mesmo_ip_recebem_429(env):
    good = env.create()["enroll_code"]
    for _ in range(settings.AUTH_FAILURE_LIMIT):
        assert env.enroll("coe_1_" + "x" * 43).status_code == 401
    r = env.enroll(good)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0


def test_limite_de_tentativas_fora_do_ar_nao_impede_o_registro(env, monkeypatch):
    class _Down:
        def retry_after(self, _key):
            raise ConnectionError("redis fora")

        register_failure = retry_after

    monkeypatch.setattr(agent_ingest, "auth_attempt_limiter", _Down())
    assert env.enroll("coe_1_x").status_code == 401
    assert env.enroll(env.create()["enroll_code"]).status_code == 200


def test_revogado_recebe_403_e_o_registro_novo_mata_o_token_antigo(env):
    agent_id, old = env.agent()
    pending = env.client.post(f"/api/agents/{agent_id}/enroll-code").json()["enroll_code"]
    r = env.client.post(f"/api/agents/{agent_id}/revoke")
    assert r.status_code == 200 and r.json()["state"] == "revoked" and r.json()["revoked_at"]

    assert env.beat(old).status_code == 403
    assert env.send(old, _line()).status_code == 403
    assert env.enroll(pending).status_code == 401  # o código também morreu

    code = env.client.post(f"/api/agents/{agent_id}/enroll-code").json()["enroll_code"]
    assert env.read(agent_id)["state"] == "revoked"  # só cai quando o código é usado
    assert env.beat(old).status_code == 403
    new = env.enroll(code).json()["token"]
    assert env.read(agent_id)["state"] == "silent"
    assert env.beat(new).status_code == 200
    assert env.read(agent_id)["state"] == "online"
    assert env.beat(old).status_code == 401


def test_agente_excluido_ou_token_errado_recebe_401(env):
    agent_id, token = env.agent()
    assert env.beat(token[:-1] + ("a" if token[-1] != "a" else "b")).status_code == 401
    assert env.client.delete(f"/api/agents/{agent_id}").status_code == 204
    r = env.beat(token)
    assert r.status_code == 401 and isinstance(r.json()["detail"], str)
    assert env.send("", _line()).status_code == 401


def test_segredo_e_linha_de_log_nao_vao_para_auditoria_nem_para_o_log(env, caplog):
    caplog.set_level(logging.DEBUG)
    agent_id, token = env.agent()
    code = env.client.post(f"/api/agents/{agent_id}/enroll-code").json()["enroll_code"]
    env.enroll(code + "x")
    env.send(token, _line("linha-do-cliente"), "linha-do-cliente quebrada")
    env.beat(token, os_name="linha-do-cliente")
    # Caminho digitado errado ainda leva o segredo no corpo.
    TestClient(app).post("/api/ingest/agent/enrol", json={"code": code})
    env.client.post(f"/api/agents/{agent_id}/revoke")

    with env.Session() as db:
        audited = [(r.endpoint, f"{r.request_payload} {r.detail}") for r in db.query(models.AuditLog)]
    assert not [e for e, _ in audited if e.startswith("/api/ingest/agent")]
    logged = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    for secret in (code, token, "linha-do-cliente"):
        assert secret not in logged and secret not in str(audited)

    events = {getattr(r, "event", None) for r in caplog.records}
    assert {"edge_agent.created", "edge_agent.enrolled", "edge_agent.revoked", "edge_agent.enroll_refused"} <= events


# ── eventos ────────────────────────────────────────────────────────────────

def test_fonte_depois_integracao_padrao_e_o_carimbo(env):
    agent_id, token = env.agent()
    # Fonte com fuso, para distinguir quem roteou.
    assert env.source(agent_id, timezone="America/Sao_Paulo", transport="udp").status_code == 201
    env.client.patch(f"/api/agents/{agent_id}", json={"default_integration_id": env.integ["a"], "default_stream": _STREAM})

    r = env.send(token, _line(peer="10.0.0.1"), _line(peer="::ffff:10.0.0.1"), _line(peer="10.0.0.1", transport="tls"))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "accepted": 3, "parse_errors": 0, "type_errors": 0, "oversized": 0, "unknown_source": 0,
        "unclassified": 0, "error_detail": None, "batch_id": "lote-1",
    }
    by_transport = {(e["_ingest"]["transport"], e["_ingest"]["peer"], e.get("source_tz")) for e in env.broker.events()}
    assert by_transport == {("udp", "10.0.0.1", "America/Sao_Paulo"), ("tls", "10.0.0.1", None)}
    for doc in env.broker.docs:
        assert doc["ids"] == [e["_ingest"]["id"] for e in doc["events"]]
        assert all(e["_ingest"]["agent_id"] == agent_id and e["raw"] == _FORTI for e in doc["events"])


def test_origem_desconhecida_e_207_e_aparece_na_tela(env):
    agent_id, token = env.agent()
    assert env.source(agent_id).status_code == 201
    r = env.send(token, _line(), _line(peer="10.0.7.1"), _line(peer="10.0.7.1"), _line(peer="10.0.7.2", transport="tcp"))
    assert r.status_code == 207
    assert (r.json()["accepted"], r.json()["unknown_source"], r.json()["error_detail"]) == (1, 3, None)

    seen = {(u["peer"], u["transport"]): u["events"] for u in env.read(agent_id)["unknown_sources"]}
    assert seen == {("10.0.7.1", "udp"): 2, ("10.0.7.2", "tcp"): 1}
    # Cadastrou a fonte: a origem deixa de ser desconhecida.
    assert env.source(agent_id, "10.0.7.1/32").status_code == 201
    assert [u["peer"] for u in env.read(agent_id)["unknown_sources"]] == ["10.0.7.2"]


def test_mesmo_lote_da_os_mesmos_ids_mesmo_com_a_tabela_de_fontes_mudada(env, monkeypatch):
    monkeypatch.setattr(settings, "SYSLOG_SOURCE_REFRESH_S", 0)
    agent_id, token = env.agent()
    source_id = env.source(agent_id, "10.0.1.0/24").json()["id"]
    lines = [_line("primeira", "10.0.1.1"), "", _line("segunda", "10.0.2.1"), "{ruim", _line("terceira", "10.0.1.1")]

    assert env.send(token, *lines).json()["accepted"] == 2
    before = env.broker.ids_by_line()
    env.broker.docs.clear()
    env.source(agent_id, "10.0.2.0/24")
    assert env.send(token, *lines).json()["accepted"] == 3
    after = env.broker.ids_by_line()

    assert after.items() >= before.items() and len(set(after.values())) == 3
    env.broker.docs.clear()
    env.client.delete(f"/api/syslog/sources/{source_id}")
    env.send(token, *lines)
    assert env.broker.ids_by_line() == {"segunda": after["segunda"]}


def test_id_depende_do_agente_do_lote_e_da_posicao(env):
    ids = {agent_routing.event_id(*key) for key in ((1, "l", 0), (1, "l", 1), (1, "m", 0), (2, "l", 0))}
    assert len(ids) == 4


def test_broker_fora_e_503_e_o_reenvio_repete_os_ids(env):
    agent_id, token = env.agent()
    env.source(agent_id)
    env.broker.down = True
    r = env.send(token, _line("x"))
    assert r.status_code == 503 and int(r.headers["Retry-After"]) > 0 and isinstance(r.json()["detail"], str)
    env.broker.down = False
    assert env.send(token, _line("x")).status_code == 200
    assert env.broker.ids_by_line() == {"x": agent_routing.event_id(agent_id, "lote-1", 0)}


def test_tetos_do_corpo_dao_413(env, monkeypatch):
    agent_id, token = env.agent()
    env.source(agent_id)
    assert env.send(token, *["{}"] * 20_002).status_code == 413
    monkeypatch.setattr(ingest, "_MAX_BODY_BYTES", 1000)
    big = json.dumps(_line("x" * 2000)).encode()
    assert env.post(token, big).status_code == 413
    assert env.post(token, gzip.compress(big), **{"Content-Encoding": "gzip"}).status_code == 413
    assert env.broker.docs == []


@pytest.mark.parametrize("batch", [None, "", "com espaço", "x" * 65])
def test_lote_sem_id_valido_e_400(env, batch):
    _, token = env.agent()
    body = b"{}"
    headers = {"Authorization": f"Bearer {token}"}
    if batch is not None:
        headers["X-CentralOps-Batch-Id"] = batch.encode("latin-1")  # type: ignore[assignment]
    r = TestClient(app).post("/api/ingest/agent/events", content=body, headers=headers)
    assert r.status_code == 400 and _code(r) == "ingest.invalid_batch_id"


def test_linha_que_sempre_falharia_nao_derruba_o_lote(env, monkeypatch):
    """O agente reenvia o mesmo lote até dar certo: um 500 por causa de uma linha
    travaria a fila dele para sempre."""
    classify = agent_routing.classify_line

    def explode(raw, *args, **kwargs):
        if raw == b"defeito no parser":
            raise RuntimeError("defeito")
        return classify(raw, *args, **kwargs)

    monkeypatch.setattr(agent_routing, "classify_line", explode)
    agent_id, token = env.agent()
    env.source(agent_id)
    r = env.send(
        token, _line("boa"),
        _line("defeito no parser"),
        '{"message":"\\ud800 solto","_agent":{"peer":"10.0.0.1","transport":"udp"}}',  # surrogate
        "[" * 100_000, "nao e json", "[1]", "null",
        {"message": "sem _agent"}, {"message": 7, "_agent": {"peer": "10.0.0.1", "transport": "udp"}},
        _line("x", peer="nao-e-ip"), _line("x", transport="sctp"), _line("  "),
    )
    body = r.json()
    assert r.status_code == 207, r.text
    assert (body["accepted"], body["parse_errors"], body["type_errors"]) == (2, 3, 7)
    assert body["error_detail"].startswith("linha 2:")


def test_evento_que_nao_cabe_no_broker_sai_e_o_resto_entra(env, monkeypatch):
    agent_id, token = env.agent()
    env.source(agent_id)
    monkeypatch.setattr(settings, "KAFKA_MAX_REQUEST_BYTES", 6000)
    noise = os.urandom(20_000).hex()
    r = env.send(token, _line("antes"), _line(noise), _line("depois"))
    assert r.status_code == 207, r.text
    assert (r.json()["accepted"], r.json()["oversized"]) == (2, 1)
    assert set(env.broker.ids_by_line()) == {"antes", "depois"}


def test_evento_acima_do_teto_por_evento_e_contado(env, monkeypatch):
    agent_id, token = env.agent()
    env.source(agent_id)
    monkeypatch.setattr(ingest, "_MAX_EVENT_BYTES", 100)
    r = env.send(token, _line("x" * 101), _line("cabe"))
    assert (r.status_code, r.json()["accepted"], r.json()["oversized"]) == (207, 1, 1)


def test_o_instante_de_recepcao_do_agente_vale_quando_e_plausivel():
    now = datetime(2027, 1, 1, 0, 10, tzinfo=timezone.utc)
    source = agent_routing.SourceMatch(1, 1, 1, "p", agent_routing.compile_classifier({}, default_stream="s"), "f")

    class _Table:
        def resolve(self, *_a):
            return source

    def event(received_at):
        line = _line("<13>Dec 31 23:59:00 fw prog: oi", received_at=received_at)
        batch = agent_routing.route_batch(
            json.dumps(line), agent_id=1, batch_id="l", routes=agent_routing.AgentRoutes(_Table()),
            registry_has=lambda p, s: True, max_event_bytes=1000, now=now,
        )
        return batch.groups[(1, "s", "p")].events[0]

    held = event("2026-12-20T12:00:00.123456789Z")  # onze dias na fila do agente
    assert held["_ingest"]["received_at"] == "2026-12-20T12:00:00.123Z"
    # Sem ano na linha, o ano sai de quando ela chegou ao agente: em 20/12/2026 o
    # "31 de dezembro" mais recente era o de 2025.
    assert held["timestamp"].startswith("2025-12-31T23:59:00")
    for bad in ("2027-01-01T00:20:00Z", "2026-11-01T00:00:00Z", "2026-12-31T10:00:00", "ontem", None, 7):
        got = event(bad)
        assert got["timestamp"].startswith("2026-12-31T23:59:00"), bad
        assert not got["_ingest"]["received_at"].startswith("2026-11"), bad


def test_limite_de_envios_e_por_agente(env, monkeypatch):
    monkeypatch.setattr(agent_ingest, "edge_agent_rate_limiter", TokenRateLimiter(max_requests_per_minute=1))
    (id_a, token_a), (_, token_b) = env.agent(), env.agent()
    env.source(id_a)
    assert env.send(token_a, _line()).status_code == 200
    r = env.send(token_a, _line())
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert env.send(token_b, _line()).status_code == 207  # outro agente, outro orçamento


def test_redis_fora_nao_derruba_a_ingestao(env, monkeypatch):
    class _Down:
        def pipeline(self):
            raise ConnectionError("redis fora")

    agent_id, token = env.agent()
    env.source(agent_id)
    monkeypatch.setattr(edge_agent_origins, "_client", _Down())
    r = env.send(token, _line(), _line(peer="10.0.7.1"))
    assert (r.status_code, r.json()["accepted"]) == (207, 1)
    assert env.read(agent_id)["unknown_sources"] == []


def test_evento_aceito_conta_como_contato(env):
    agent_id, token = env.agent()
    env.source(agent_id)
    env.edit(agent_id, last_seen_at=edge_agents.utcnow() - timedelta(hours=1))
    assert env.read(agent_id)["state"] == "silent"
    env.send(token, _line(peer="10.0.7.1"))
    detail = env.read(agent_id)
    assert detail["state"] == "online" and detail["last_event_at"] is None  # nada foi aceito
    env.send(token, _line())
    assert env.read(agent_id)["last_event_at"] is not None


def test_eventos_por_agente_e_resultado_viram_metrica(env, monkeypatch):
    counted: Dict[Any, float] = {}

    def count(name, value=1, attrs=None):
        if name == "collector_edge_agent_events_total":
            counted[(attrs["agent_id"], attrs["outcome"])] = value

    monkeypatch.setattr(otel_metrics, "count", count)
    agent_id, token = env.agent()
    env.source(agent_id)
    env.send(token, _line(), _line(peer="10.0.7.1"), "{ruim")
    key = str(agent_id)
    assert counted == {(key, "accepted"): 1, (key, "unknown_source"): 1, (key, "rejected"): 1}


# ── sinal de vida ──────────────────────────────────────────────────────────

def test_sinal_calcula_taxa_e_perda_entre_dois_sinais(env):
    agent_id, token = env.agent()
    run = {"started_at": "2026-12-31T10:00:00.123456789Z"}
    r = env.beat(token, **run, received_events=1000, kernel_drops=0, lost_events=0, queue_bytes=10,
                 queue_capacity_bytes=100, oldest_batch_age_s=3, os_name="Debian", campo_novo=True)
    assert r.status_code == 200 and r.json() == {"ok": True}
    first = env.read(agent_id)
    assert (first["events_per_min"], first["dropped_events"], first["last_drop_at"]) == (None, 0, None)
    assert (first["queue_bytes"], first["queue_capacity_bytes"], first["oldest_batch_age_s"]) == (10, 100, 3)
    assert first["os_name"] == "Debian" and first["started_at"].startswith("2026-12-31T10:00:00.123456")

    env.edit(agent_id, counters_at=edge_agents.utcnow() - timedelta(seconds=60))
    env.beat(token, **run, received_events=4000, kernel_drops=5, lost_events=2)
    second = env.read(agent_id)
    assert 2900 <= second["events_per_min"] <= 3000
    assert second["dropped_events"] == 7 and second["last_drop_at"] is not None

    # Sem perda nova, o instante da última não anda.
    env.beat(token, **run, received_events=4000, kernel_drops=5, lost_events=2)
    assert env.read(agent_id)["last_drop_at"] == second["last_drop_at"]

    # Reiniciou: os contadores recomeçam e não se comparam com os de antes.
    env.beat(token, started_at="2026-12-31T11:00:00Z", received_events=10, kernel_drops=0, lost_events=0)
    third = env.read(agent_id)
    assert (third["events_per_min"], third["dropped_events"]) == (None, 0)
    assert third["last_drop_at"] == second["last_drop_at"]


def test_campo_estranho_no_sinal_nao_faz_o_agente_parecer_mudo(env):
    agent_id, token = env.agent()
    env.edit(agent_id, last_seen_at=edge_agents.utcnow() - timedelta(hours=1))
    r = env.beat(token, hostname="x" * 5000, os_name=7, started_at="ontem", received_events=-1, kernel_drops="a",
                 lost_events=10**400, queue_bytes=1.5, oldest_batch_age_s=True)
    assert r.status_code == 200, r.text
    detail = env.read(agent_id)
    assert detail["state"] == "online" and len(detail["hostname"]) == 255
    assert (detail["queue_bytes"], detail["oldest_batch_age_s"], detail["started_at"]) == (1, None, None)
    r = TestClient(app).post("/api/ingest/agent/heartbeat", json={}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 422 and _code(r) == "agents.version_required"


# ── origens desconhecidas (Redis) ──────────────────────────────────────────

def test_origens_guardam_so_as_50_mais_recentes_por_24_h(monkeypatch):
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(edge_agent_origins, "_client", client)
    t0 = datetime.now(timezone.utc).timestamp() - 3600
    for i in range(60):
        edge_agent_origins.record(1, Counter({(f"10.0.7.{i}", "udp"): i + 1}), now=t0 + i)
    got = edge_agent_origins.recent(1, now=t0 + 60)
    assert len(got) == 50 and (got[0].peer, got[0].events) == ("10.0.7.59", 60)
    assert client.hlen("edge_agent:1:unknown:events") == 50
    assert 0 < client.ttl("edge_agent:1:unknown:events") <= edge_agent_origins.TTL_S

    edge_agent_origins.record(1, Counter({("10.0.7.59", "udp"): 1}), now=t0 + edge_agent_origins.TTL_S + 100)
    (left,) = edge_agent_origins.recent(1, now=t0 + edge_agent_origins.TTL_S + 100)
    assert (left.peer, left.events) == ("10.0.7.59", 61)
    assert edge_agent_origins.recent(2) == []


# ── medida periódica ───────────────────────────────────────────────────────

def test_medida_periodica_cobre_so_agente_registrado_e_nao_revogado(env, monkeypatch):
    alive, _ = env.agent()
    revoked, _ = env.agent()
    env.create()  # nunca registrou
    env.client.post(f"/api/agents/{revoked}/revoke")
    seen = datetime(2026, 12, 31, 10, 0, 0)
    env.edit(alive, last_seen_at=seen, last_drop_at=seen - timedelta(hours=1))
    gauges: Dict[Any, float] = {}
    monkeypatch.setattr(otel_metrics, "set_gauge", lambda n, v, a=None: gauges.__setitem__((n, a["agent_id"]), v))

    assert edge_agent_tasks.sample_edge_agent_health.run() == {"agents": 1}

    epoch = seen.replace(tzinfo=timezone.utc).timestamp()
    prefix = "collector_edge_agent_"
    assert gauges[(f"{prefix}last_seen_timestamp_seconds", str(alive))] == epoch
    assert gauges[(f"{prefix}last_drop_timestamp_seconds", str(alive))] == epoch - 3600
    assert (f"{prefix}checked_timestamp_seconds", str(alive)) in gauges
    assert {agent for _, agent in gauges} == {str(alive)}


def test_a_api_exporta_metricas(env, monkeypatch):
    """Os contadores da ingestão HTTP vivem na API: sem iniciar o OTel nela, todos os
    incrementos são descartados em silêncio."""
    calls: List[str] = []
    monkeypatch.setattr(otel_metrics, "init_metrics", lambda: calls.append("init"))
    monkeypatch.setattr(otel_metrics, "shutdown", lambda: calls.append("shutdown"))
    with TestClient(app):
        assert calls == ["init"]
    assert calls == ["init", "shutdown"]
