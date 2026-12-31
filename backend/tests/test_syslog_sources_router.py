"""API de fontes syslog (W3.2/W3.3): a validação que o receptor não pode fazer
a tempo acontece na ESCRITA — CIDR aberto, stream inexistente, JMESPath
inválido, integração pull — e o isolamento entre organizações vale como nas
demais rotas de integração.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import pytest
from cryptography.x509.oid import ExtendedKeyUsageOID
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.db import models
from backend.app.db.database import Base, get_session
from backend.app.main import app
from backend.tests._syslog_support import client_cert

_BASE = "/api/syslog"


@pytest.fixture()
def setup():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override
    with Session() as db:
        org = models.Organization(name="ACME", slug="acme"); db.add(org); db.flush()
        push = models.Integration(organization_id=org.id, name="FG", platform="fortinet_fortigate", is_active=True)
        pull = models.Integration(organization_id=org.id, name="Sophos", platform="sophos", is_active=True)
        db.add_all([push, pull]); db.commit()
        push_id, pull_id = push.id, pull.id
    client = TestClient(app)
    r = client.post("/api/auth/bootstrap", json={"username": "admin", "password": "AdminPass1!", "display_name": "Admin"})
    assert r.status_code == 200, r.text
    yield client, push_id, pull_id, Session
    client.close(); app.dependency_overrides.clear(); Base.metadata.drop_all(bind=engine)


def _body(push_id, **over):
    b = {"integration_id": push_id, "name": "fw-edge", "source_cidr": "10.0.5.7/32", "default_stream": "traffic"}
    b.update(over)
    return b


def test_crud_completo(setup):
    client, push_id, _, _ = setup
    r = client.post(f"{_BASE}/sources", json=_body(push_id, classifier={"rules": [{"when": "@fortigate", "stream": "traffic"}]}))
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["platform"] == "fortinet_fortigate" and src["source_cidr"] == "10.0.5.7/32" and src["transport"] == "any"
    assert src["classifier"]["rules"][0]["when"] == "@fortigate"

    assert [s["id"] for s in client.get(f"{_BASE}/sources", params={"integration_id": push_id}).json()] == [src["id"]]

    r = client.patch(f"{_BASE}/sources/{src['id']}", json={"source_cidr": "10.0.5.0/24", "listen_port": 1514, "transport": "tcp", "enabled": False})
    assert r.status_code == 200, r.text
    assert (r.json()["source_cidr"], r.json()["listen_port"], r.json()["transport"], r.json()["enabled"]) == ("10.0.5.0/24", 1514, "tcp", False)
    r = client.patch(f"{_BASE}/sources/{src['id']}", json={"listen_port": 0})
    assert r.json()["listen_port"] is None  # 0 = qualquer porta

    assert client.delete(f"{_BASE}/sources/{src['id']}").status_code == 204
    assert client.get(f"{_BASE}/sources", params={"integration_id": push_id}).json() == []
    assert client.delete(f"{_BASE}/sources/{src['id']}").status_code == 404


@pytest.mark.parametrize("over,code", [
    ({"source_cidr": "0.0.0.0/0"}, "syslog.open_cidr"),
    ({"source_cidr": "::/0"}, "syslog.open_cidr"),
    ({"source_cidr": "10.0.5.7/99"}, "syslog.invalid_cidr"),
    ({"source_cidr": "banana"}, "syslog.invalid_cidr"),
    ({"transport": "sctp"}, "syslog.invalid_transport"),
    ({"default_stream": "nao-existe"}, "syslog.unknown_stream"),
    ({"classifier": {"rules": [{"when": "@fortigate", "stream": "outro"}]}}, "syslog.unknown_stream"),
    ({"classifier": {"rules": [{"when": "msg ==", "stream": "traffic"}]}}, "syslog.invalid_classifier"),
    ({"classifier": {"rules": [{"when": "@xpto", "stream": "traffic"}]}}, "syslog.invalid_classifier"),
])
def test_validacao_na_escrita(setup, over, code):
    client, push_id, _, _ = setup
    r = client.post(f"{_BASE}/sources", json=_body(push_id, **over))
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] == code


def test_integracao_pull_nao_recebe_syslog(setup):
    client, _, pull_id, _ = setup
    r = client.post(f"{_BASE}/sources", json=_body(pull_id))
    assert r.status_code == 422 and r.json()["error"]["code"] == "syslog.not_push_integration"
    assert client.post(f"{_BASE}/sources", json=_body(99999)).status_code == 404


def test_catalogo_de_detectores_e_teste_de_linha(setup):
    client, *_ = setup
    names = {d["name"] for d in client.get(f"{_BASE}/classifiers").json()}
    assert {"fortigate", "paloalto", "cisco_asa", "pfsense", "linux_auth", "windows_vector"} <= names
    r = client.post(f"{_BASE}/classify-test", json={
        "line": "<166>Sep  6 01:02:03 asa-01 %ASA-6-302013: Built inbound TCP connection",
        "classifier": {"rules": [{"when": "@fortigate", "stream": "traffic"}, {"when": "@cisco_asa", "stream": "asa"}]},
        "default_stream": "other",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stream"] == "asa" and body["matched_rule"] is True
    assert body["parsed"]["format"] == "rfc3164" and body["parsed"]["host"] == "asa-01"
    assert [t["matched"] for t in body["trace"]] == [False, True]
    r = client.post(f"{_BASE}/classify-test", json={"line": "x", "classifier": {"rules": [{"when": "msg ==", "stream": "a"}]}})
    assert r.status_code == 422


def _second_org(Session):
    with Session() as db:
        org = models.Organization(name="Beta", slug="beta"); db.add(org); db.flush()
        integ = models.Integration(organization_id=org.id, name="FG2", platform="fortinet_fortigate", is_active=True)
        db.add(integ); db.commit()
        return org.id, integ.id


def test_dois_clientes_no_mesmo_ip_so_com_certificados_diferentes(setup):
    client, push_id, _, Session = setup
    _, other_id = _second_org(Session)
    a, b = client_cert("cliente-a"), client_cert("cliente-b")
    r = client.post(f"{_BASE}/sources", json=_body(push_id, transport="tls", client_cert_pem=a.pem))
    assert r.status_code == 201, r.text
    first = r.json()
    assert first["client_cert"]["sha256"] == a.sha256 and first["client_cert"]["subject"] == "CN=cliente-a"
    assert "BEGIN" not in r.text

    def _other(**over):
        return client.post(f"{_BASE}/sources", json=_body(other_id, **{"transport": "tls", **over}))

    for over in ({}, {"client_cert_pem": a.pem}, {"transport": "any"}):
        r = _other(**over)
        assert r.status_code == 409 and r.json()["error"]["code"] == "syslog.origin_in_use", (over, r.text)
        assert "ACME" not in r.text and "fw-edge" not in r.text  # não revela o outro cliente
    second = _other(client_cert_pem=b.pem)
    assert second.status_code == 201, second.text

    # Tirar o certificado recriaria a ambiguidade; desligada, a fonte não disputa a origem.
    url = f"{_BASE}/sources/{second.json()['id']}"
    assert client.patch(url, json={"client_cert_pem": ""}).status_code == 409
    assert client.get(f"{_BASE}/sources", params={"integration_id": other_id}).json()[0]["client_cert"]
    r = client.patch(url, json={"client_cert_pem": "", "enabled": False})
    assert r.status_code == 200 and r.json()["client_cert"] is None
    assert client.patch(url, json={"enabled": True}).status_code == 409
    assert client.patch(url, json={"name": "outro nome"}).status_code == 200


@pytest.mark.parametrize("over,code", [
    ({"client_cert_pem": "lixo", "transport": "tls"}, "syslog.invalid_client_cert"),
    ({"client_cert_pem": "dois", "transport": "tls"}, "syslog.invalid_client_cert"),
    ({"client_cert_pem": "chave", "transport": "tls"}, "syslog.invalid_client_cert"),
    ({"client_cert_pem": "ok", "transport": "tcp"}, "syslog.client_cert_requires_tls"),
])
def test_certificado_de_cliente_e_validado(setup, over, code):
    client, push_id, _, _ = setup
    cert = client_cert("x")
    over["client_cert_pem"] = {"dois": cert.pem * 2, "chave": cert.pem + cert.key, "ok": cert.pem}.get(over["client_cert_pem"], "lixo")
    r = client.post(f"{_BASE}/sources", json=_body(push_id, **over))
    assert r.status_code == 422 and r.json()["error"]["code"] == code
    assert "PRIVATE" not in r.text


@pytest.mark.parametrize("cert", [client_cert("v", days=-1), client_cert("s", usage=ExtendedKeyUsageOID.SERVER_AUTH)])
def test_certificado_que_o_tls_recusaria_nao_e_cadastrado(setup, cert):
    client, push_id, _, _ = setup
    r = client.post(f"{_BASE}/sources", json=_body(push_id, transport="tls", client_cert_pem=cert.pem))
    assert r.status_code == 422 and r.json()["error"]["code"] == "syslog.unusable_client_cert"


@pytest.mark.parametrize("cert_first", [True, False])
def test_fonte_aberta_nao_convive_dentro_da_rede_de_uma_com_certificado(setup, cert_first):
    """Mais específica, a aberta receberia quem apresentasse o certificado da outra."""
    client, push_id, _, Session = setup
    _, other_id = _second_org(Session)
    bodies = [
        _body(push_id, source_cidr="203.0.113.0/24", transport="tls", client_cert_pem=client_cert("a").pem),
        _body(other_id, source_cidr="203.0.113.7/32", transport="any"),
    ]
    first, second = bodies if cert_first else bodies[::-1]
    assert client.post(f"{_BASE}/sources", json=first).status_code == 201
    assert client.post(f"{_BASE}/sources", json=second).status_code == 409


def test_admin_de_uma_org_nao_toma_a_origem_de_outra(setup):
    """O CIDR mais específico vence: sem esta recusa, bastaria cadastrar o /32 do vizinho."""
    client, push_id, _, Session = setup
    org_id, other_id = _second_org(Session)
    assert client.post(f"{_BASE}/sources", json=_body(push_id, source_cidr="10.0.5.0/24")).status_code == 201
    r = client.post("/api/auth/users", json={"username": "adm2", "password": "AdminPass2!", "display_name": "A2", "role": "admin", "organization_id": org_id})
    if r.status_code not in (200, 201):
        pytest.skip(f"criação de admin escopado indisponível nesta edição: {r.status_code}")
    c2 = TestClient(app)
    assert c2.post("/api/auth/login", json={"username": "adm2", "password": "AdminPass2!"}).status_code == 200
    r = c2.post(f"{_BASE}/sources", json=_body(other_id, source_cidr="10.0.5.7/32"))
    assert r.status_code == 409, r.text
    assert c2.post(f"{_BASE}/sources", json=_body(other_id, source_cidr="10.0.6.7/32")).status_code == 201
    # Rede maior não toma nada: para o endereço do vizinho, a dele é mais específica.
    assert c2.post(f"{_BASE}/sources", json=_body(other_id, source_cidr="10.0.0.0/16")).status_code == 201
    c2.close()
    # Quem administra as duas pode recortar a rede de propósito.
    assert client.post(f"{_BASE}/sources", json=_body(other_id, source_cidr="10.0.5.9/32")).status_code == 201


def test_isolamento_entre_organizacoes(setup):
    """Admin escopado a outra org não vê nem edita a fonte."""
    client, push_id, _, Session = setup
    src = client.post(f"{_BASE}/sources", json=_body(push_id)).json()
    with Session() as db:
        other = models.Organization(name="Outra", slug="outra"); db.add(other); db.commit(); other_id = other.id
    r = client.post("/api/auth/users", json={"username": "adm2", "password": "AdminPass2!", "display_name": "A2", "role": "admin", "organization_id": other_id})
    if r.status_code not in (200, 201):
        pytest.skip(f"criação de admin escopado indisponível nesta edição: {r.status_code}")
    c2 = TestClient(app)
    assert c2.post("/api/auth/login", json={"username": "adm2", "password": "AdminPass2!"}).status_code == 200
    assert [s["id"] for s in c2.get(f"{_BASE}/sources").json()] == []
    assert c2.delete(f"{_BASE}/sources/{src['id']}").status_code in (403, 404)
    c2.close()


def test_fuso_da_fonte_grava_valida_e_chega_ao_receptor(setup, monkeypatch):
    from backend.app.db import database
    from backend.app.syslog.server import load_source_table

    client, push_id, _, Session = setup
    for bad in ("Marte/Olimpo", "america/sao_paulo", "../etc/passwd", "-03:00"):
        r = client.post(f"{_BASE}/sources", json=_body(push_id, timezone=bad))
        assert r.status_code == 422 and r.json()["error"]["code"] == "syslog.invalid_timezone", bad

    src = client.post(f"{_BASE}/sources", json=_body(push_id, timezone="America/Sao_Paulo")).json()
    assert src["timezone"] == "America/Sao_Paulo"
    monkeypatch.setattr(database, "SessionLocal", Session)
    assert load_source_table().resolve("10.0.5.7", 514, "udp").timezone == "America/Sao_Paulo"

    url = f"{_BASE}/sources/{src['id']}"
    assert client.patch(url, json={"name": "outro"}).json()["timezone"] == "America/Sao_Paulo"
    assert client.patch(url, json={"timezone": "x"}).status_code == 422
    assert client.patch(url, json={"timezone": ""}).json()["timezone"] is None
