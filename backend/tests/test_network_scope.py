"""``network_scope``: chamador restrito não alcança a rede interna.

Três frentes: a regra de endereço, a API (cadastro, edição e teste pré-gravação) e a
CONEXÃO, onde o DNS que mudou depois e o redirecionamento são recusados. E o outro
lado, que não pode quebrar: integração ``any`` em rede privada continua coletando.

Imports usam ``backend.app.*`` (gotcha .so dual-root).
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.collectors import pipeline
from backend.app.collectors.dataplane import raw as raw_mod
from backend.app.collectors.vendors import gcp_pubsub
from backend.app.core import network_guard
from backend.app.db import database, models, repository
from backend.app.services import integration_secrets
from backend.tests._onboard_support import (
    PUBLIC_IP,
    FakeDns,
    error_code,
    okta_body,
    service_account_client,
)
from backend.tests.test_aws_role_setup import env  # noqa: F401 — fixture

_INTERNAL = [
    "127.0.0.1",
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",
    "100.64.0.1",
    "100.127.255.254",
    "0.0.0.0",
    "224.0.0.1",
    "240.0.0.1",
    "255.255.255.255",
    "::1",
    "::",
    "::ffff:10.0.0.1",
    "::ffff:100.64.0.1",
    "::10.0.0.1",
    "fe80::1",
    "fe80::1%lo0",
    "fc00::1",
    "fec0::1",
    "ff02::1",
    "ff0e::1",
    "2001:db8::1",
    "2002:0a00:0001::1",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "64:ff9b::a00:1",
    "não é ip",
]


@pytest.fixture()
def dns(monkeypatch) -> FakeDns:
    return FakeDns(monkeypatch)


@pytest.fixture()
def portal(env):  # noqa: F811
    return service_account_client(env["global_admin"])


def _url(ip: str, port: int | None = None) -> str:
    host = f"[{ip}]" if ":" in ip else ip
    return f"http://{host}:{port}" if port else f"http://{host}"


# ── Regra de endereço ────────────────────────────────────────────────────


@pytest.mark.parametrize("ip", _INTERNAL)
def test_internal_address_is_not_public(ip) -> None:
    assert not network_guard.is_public_address(ip)


@pytest.mark.parametrize("ip", [PUBLIC_IP, "2001:1::1", f"::ffff:{PUBLIC_IP}", "64:ff9b::c000:9"])
def test_public_address(ip) -> None:
    assert network_guard.is_public_address(ip)


def test_one_internal_answer_refuses_the_name(dns) -> None:
    dns.records["misto.example.com"] = (PUBLIC_IP, "10.0.0.1")
    with pytest.raises(network_guard.BlockedAddressError):
        network_guard.resolve_public("misto.example.com")
    assert network_guard.resolve_public("so-publico.example.com") == [PUBLIC_IP]


def test_unresolvable_and_internal_look_the_same(dns) -> None:
    """Erros diferentes diriam a quem cadastra quais nomes internos existem."""
    dns.records["interno.example.com"] = ("10.0.0.1",)
    texts = set()
    for host in ("interno.example.com", "nao-existe.invalid"):
        with pytest.raises(network_guard.BlockedAddressError) as exc:
            network_guard.resolve_public(host)
        texts.add(str(exc.value))
    assert len(texts) == 1
    assert "10.0.0.1" not in texts.pop()


def test_unknown_scope_text_fails_closed() -> None:
    assert network_guard.scope_of(SimpleNamespace(network_scope="publico")) == "public_only"
    assert network_guard.scope_of(SimpleNamespace(network_scope=None)) == "any"
    assert network_guard.scope_of(SimpleNamespace()) == "any"


# ── Conexão ──────────────────────────────────────────────────────────────


@pytest.fixture()
def server():
    """Servidor local. ``/redirect`` leva a ``redirect_to``; o resto devolve 200."""
    hits: list[tuple[str, str]] = []
    state = SimpleNamespace(port=0, hits=hits, redirect_to="")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append((self.path, self.headers.get("Host", "")))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", state.redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b'[{"uuid": "e1", "published": "2026-01-01T00:00:00Z"}]'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    state.port = httpd.server_address[1]
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture()
def loopback_is_public(monkeypatch):
    """Só 127.0.0.1 passa por público: dá para provar o caminho feliz sem internet."""
    real = network_guard.is_public_address
    monkeypatch.setattr(
        network_guard, "is_public_address", lambda a: str(a) == "127.0.0.1" or real(a)
    )


def _aio_get(url: str, scope: str) -> int:
    async def _run() -> int:
        with network_guard.scope(scope):
            async with network_guard.client_session(
                timeout=aiohttp.ClientTimeout(total=5)
            ) as session:
                async with session.get(url) as resp:
                    return resp.status

    return asyncio.run(_run())


def _httpx_get(url: str, scope: str) -> int:
    with network_guard.httpx_client(scope, timeout=5.0, follow_redirects=True) as client:
        return client.get(url).status_code


_CLIENTS = [
    pytest.param(_aio_get, aiohttp.ClientConnectionError, id="aiohttp"),
    pytest.param(_httpx_get, httpx.ConnectError, id="httpx"),
]


@pytest.mark.parametrize("get,error", _CLIENTS)
@pytest.mark.parametrize(
    "ip", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "100.64.0.1", "::1", "::ffff:10.0.0.1"]
)
def test_public_only_refuses_literal_ip(get, error, ip, server) -> None:
    with pytest.raises(error) as exc:
        get(_url(ip, server.port), "public_only")
    assert network_guard.BLOCKED_MESSAGE in str(exc.value)
    assert server.hits == []


@pytest.mark.parametrize("get,error", _CLIENTS)
def test_public_only_refuses_name_that_now_resolves_inside(get, error, server, dns) -> None:
    dns.records["fonte.example.com"] = ("127.0.0.1",)
    with pytest.raises(error) as exc:
        get(f"http://fonte.example.com:{server.port}/", "public_only")
    assert "127.0.0.1" not in str(exc.value)
    assert server.hits == []


@pytest.mark.parametrize("get,error", _CLIENTS)
@pytest.mark.parametrize("target", ["http://127.0.0.2:{port}/", "http://interno.example.com:{port}/"])
def test_public_only_refuses_redirect_inside(
    get, error, target, server, dns, loopback_is_public
) -> None:
    dns.records["fonte.example.com"] = ("127.0.0.1",)
    dns.records["interno.example.com"] = ("10.0.0.1",)
    server.redirect_to = target.format(port=server.port)
    with pytest.raises(error) as exc:
        get(f"http://fonte.example.com:{server.port}/redirect", "public_only")
    assert "10.0.0.1" not in str(exc.value)
    assert len(server.hits) == 1  # só o primeiro salto


@pytest.mark.parametrize("get,error", _CLIENTS)
def test_public_only_reaches_public_host_with_original_name(
    get, error, server, dns, loopback_is_public
) -> None:
    dns.records["fonte.example.com"] = ("127.0.0.1",)
    assert get(f"http://fonte.example.com:{server.port}/x", "public_only") == 200
    assert server.hits == [("/x", f"fonte.example.com:{server.port}")]


@pytest.mark.parametrize("get,error", _CLIENTS)
def test_any_still_reaches_private_network(get, error, server) -> None:
    assert get(_url("127.0.0.1", server.port), "any") == 200


def test_httpx_pinned_connection_still_checks_the_certificate(
    tmp_path, dns, loopback_is_public
) -> None:
    """Conectar no IP conferido não pode trocar o nome cobrado do certificado."""
    import datetime as dt
    import ssl

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fonte.example.com")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("fonte.example.com")]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "cert.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )

    class _Ok(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            return None

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    server_ctx.load_cert_chain(pem)
    httpd.socket = server_ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    dns.records["fonte.example.com"] = dns.records["outro.example.com"] = ("127.0.0.1",)
    trust = ssl.create_default_context(cadata=cert.public_bytes(serialization.Encoding.PEM).decode())
    try:
        with network_guard.httpx_client("public_only", verify=trust, timeout=5.0) as client:
            assert client.get(f"https://fonte.example.com:{port}/").status_code == 204
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                client.get(f"https://outro.example.com:{port}/")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_error_text_hides_the_address_only_in_public_only() -> None:
    exc = OSError(61, "Connect call failed ('10.9.8.7', 443)")
    with network_guard.scope("public_only"):
        assert "10.9.8.7" not in network_guard.connection_error_text(exc)
    assert "10.9.8.7" in network_guard.connection_error_text(exc)


def test_wif_credential_is_refused_in_public_only() -> None:
    """A configuração WIF manda o worker ler o endpoint de metadata do host dele."""
    info = json.dumps(
        {
            "type": "external_account",
            "token_url": "https://sts.googleapis.com/v1/token",
            "credential_source": {"url": "http://169.254.169.254/latest/meta-data"},
        }
    )
    assert gcp_pubsub.parse_credential_info(info)["type"] == "external_account"
    with network_guard.scope("public_only"):
        with pytest.raises(gcp_pubsub.GcpCredentialError):
            gcp_pubsub.parse_credential_info(info)


@pytest.mark.source_only
def test_vendor_code_only_opens_guarded_sessions() -> None:
    """Fabricante novo que abra sessão direto escaparia do escopo sem ninguém ver."""
    app = Path(network_guard.__file__).resolve().parent.parent
    # Só falam com hosts fixos da Sophos, que o cadastro não influencia.
    fixed_hosts = {"providers/sophos/licensing.py"}
    raw = re.compile(r"aiohttp\.(ClientSession|TCPConnector)\(|httpx\.(Async)?Client\(")
    offenders = [
        str(path.relative_to(app))
        for folder in ("collectors/vendors", "collectors/auth", "providers")
        for path in sorted((app / folder).rglob("*.py"))
        if raw.search(path.read_text()) and str(path.relative_to(app)) not in fixed_hosts
    ]
    assert offenders == []


# ── Ciclo de coleta ──────────────────────────────────────────────────────


@pytest.fixture()
def collect(tmp_path, monkeypatch, server):
    """Roda o ciclo REAL (banco, sessão HTTP e coletor Okta) contra o servidor local."""
    engine = create_engine(
        f"sqlite:///{tmp_path}/c.db", connect_args={"check_same_thread": False}
    )
    database.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    monkeypatch.setattr(database, "SessionLocal", Session)
    produced: list = []

    class _Slot:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    async def _acquire(*args, **kwargs):
        return None

    async def _config(*args, **kwargs):
        return SimpleNamespace(
            collector_batch_size=100,
            collector_batch_flush_seconds=1e9,
            rate_limits_by_vendor={},
            domain_concurrency_limits={},
        )

    async def _produce(integration_id, stream, events, ids=None, historical=False):
        produced.extend(events)
        return len(events)

    class _Cursor:
        def __init__(self, *args):
            return None

        async def load(self, *args, **kwargs):
            return {}

        async def save(self, *args, **kwargs):
            return None

    import fakeredis.aioredis as fakeredis_aio

    monkeypatch.setattr(
        "backend.app.collectors.celery_app.get_worker_redis",
        lambda: fakeredis_aio.FakeRedis(decode_responses=True),
    )
    monkeypatch.setattr(pipeline, "get_collector_config", _config)
    monkeypatch.setattr(pipeline, "CursorStore", _Cursor)
    monkeypatch.setattr(
        pipeline, "RedisRateLimiter", lambda *a, **k: SimpleNamespace(acquire=_acquire)
    )
    monkeypatch.setattr(
        pipeline, "DomainLimiter", lambda *a, **k: SimpleNamespace(slot=lambda d: _Slot())
    )
    monkeypatch.setattr(raw_mod, "produce_raw_async", _produce)

    def run(base_url: str, **columns) -> list:
        with Session() as db:
            org = models.Organization(name="Org", slug="org")
            db.add(org)
            db.flush()
            row = models.Integration(
                organization_id=org.id, name="Okta", platform="okta", base_url=base_url, **columns
            )
            integration_secrets.write_secret(row, "api_token", "t")
            db.add(row)
            db.commit()
            integration_id = row.id
        asyncio.run(pipeline._run_collection_once(integration_id, "system_log"))
        return produced

    yield run
    engine.dispose()


def test_existing_private_integration_keeps_collecting(collect, server) -> None:
    """Sem ``network_scope`` informado (toda integração existente) nada muda."""
    events = collect(_url("127.0.0.1", server.port))
    assert [e["uuid"] for e in events] == ["e1"]


def test_public_only_cycle_refuses_dns_that_moved_inside(collect, server, dns) -> None:
    dns.records["fonte.example.com"] = ("127.0.0.1",)
    with pytest.raises(aiohttp.ClientConnectionError) as exc:
        collect(f"http://fonte.example.com:{server.port}", network_scope="public_only")
    assert "127.0.0.1" not in str(exc.value)
    assert server.hits == []


# ── API ──────────────────────────────────────────────────────────────────


def _create(env, client, **over) -> dict:  # noqa: F811
    r = client.post("/api/integrations/", json=okta_body(env["org_a"], **over))
    assert r.status_code == 200, r.text
    return r.json()


_REFUSED_URLS = [
    "http://127.0.0.1",
    "https://10.1.2.3:8443",
    "http://169.254.169.254",
    "http://100.64.0.1",
    "http://[::1]",
    "http://[::ffff:10.0.0.1]",
    "localhost",
    "https://interno.example.com",
    "https://nao-existe.invalid",
]


@pytest.mark.parametrize("url", _REFUSED_URLS)
def test_restricted_create_and_probe_refuse_internal_url(env, portal, dns, url) -> None:  # noqa: F811
    dns.records["interno.example.com"] = (PUBLIC_IP, "10.7.7.7")
    r = portal.post("/api/integrations/", json=okta_body(env["org_a"], base_url=url))
    assert r.status_code == 400, r.text
    assert error_code(r) == "integration.url_not_public"
    assert "10.7.7.7" not in r.text
    with env["Session"]() as db:
        assert db.query(models.Integration).count() == 0

    r = portal.post(
        "/api/providers/okta/test-connection",
        json={"config": {"base_url": url, "api_token": "t"}},
    )
    assert r.status_code == 400, r.text
    assert error_code(r) == "integration.url_not_public"
    assert "10.7.7.7" not in r.text


def test_restricted_probe_is_guarded_at_the_connection(env, portal, dns, server) -> None:  # noqa: F811
    """O DNS muda ENTRE a validação e a conexão do teste."""
    answers = iter([(PUBLIC_IP,)])

    class _Rebinding(dict):
        def get(self, key, default=None):
            if key == "troca.example.com":
                return next(answers, ("127.0.0.1",))
            return super().get(key, default)

    dns.records = _Rebinding()
    r = portal.post(
        "/api/providers/okta/test-connection",
        json={"config": {"base_url": f"http://troca.example.com:{server.port}", "api_token": "t"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is False
    assert network_guard.BLOCKED_MESSAGE in r.json()["detail"]
    assert "127.0.0.1" not in r.text
    assert server.hits == []


def test_operator_probe_still_reaches_private_network(env, server) -> None:  # noqa: F811
    r = env["global_admin"].post(
        "/api/providers/okta/test-connection",
        json={"config": {"base_url": _url("127.0.0.1", server.port), "api_token": "t"}},
    )
    assert r.json()["ok"] is True, r.text


def test_scope_on_create(env, portal, dns) -> None:  # noqa: F811
    assert _create(env, portal)["network_scope"] == "public_only"
    admin = env["global_admin"]
    private = _create(env, admin, base_url="https://10.1.2.3")
    assert private["network_scope"] == "any"

    r = portal.post("/api/integrations/", json=okta_body(env["org_a"], network_scope="any"))
    assert r.status_code == 403
    assert error_code(r) == "integration.onboard_field_not_allowed"

    r = admin.post(
        "/api/integrations/",
        json=okta_body(env["org_a"], base_url="https://10.1.2.3", network_scope="public_only"),
    )
    assert error_code(r) == "integration.url_not_public"


def test_restricted_url_change_validates_and_narrows_the_scope(env, portal, dns) -> None:  # noqa: F811
    path = f"/api/integrations/{_create(env, env['global_admin'], base_url='https://10.1.2.3')['id']}"

    # Nome e credencial não mexem no alcance: a fonte interna continua coletando.
    r = portal.put(path, json={"name": "novo", "api_token": "t2"})
    assert r.status_code == 200 and r.json()["network_scope"] == "any", r.text

    r = portal.put(path, json={"base_url": "https://10.1.2.4", "api_token": "t2"})
    assert r.status_code == 400
    assert error_code(r) == "integration.url_not_public"
    with env["Session"]() as db:
        assert db.query(models.Integration).one().base_url == "https://10.1.2.3"

    r = portal.put(path, json={"base_url": "https://novo.example.com", "api_token": "t2"})
    assert r.status_code == 200, r.text
    assert r.json()["network_scope"] == "public_only"


def test_only_write_changes_the_scope(env, portal, dns) -> None:  # noqa: F811
    admin = env["global_admin"]
    path = f"/api/integrations/{_create(env, portal)['id']}"

    r = portal.put(path, json={"network_scope": "any"})
    assert r.status_code == 403
    assert error_code(r) == "integration.onboard_field_not_allowed"

    # Em ``public_only`` o endereço novo é conferido também para quem tem write.
    r = admin.put(path, json={"base_url": "https://10.1.2.3"})
    assert error_code(r) == "integration.url_not_public"

    r = admin.put(path, json={"network_scope": "any", "base_url": "https://10.1.2.3"})
    assert r.status_code == 200 and r.json()["network_scope"] == "any", r.text
    r = admin.put(path, json={"network_scope": "public_only"})
    assert error_code(r) == "integration.url_not_public"
    assert admin.put(path, json={"network_scope": "outro"}).status_code == 422


def test_restricted_wazuh_checks_both_urls(env, portal, dns) -> None:  # noqa: F811
    body = {
        "organization_id": env["org_a"],
        "name": "Wazuh",
        "platform": "wazuh",
        "indexer_url": "https://indexer.example.com",
        "indexer_username": "u",
        "indexer_password": "p",
        "manager_url": "https://10.0.0.9",
        "manager_api_username": "u",
        "manager_api_password": "p",
    }
    r = portal.post("/api/integrations/", json=body)
    assert error_code(r) == "integration.url_not_public"
    assert "manager_url" in r.text and "indexer_url" not in r.text


@pytest.mark.parametrize(
    "platform,columns,secrets",
    [
        ("crowdstrike", {"base_url": "{url}", "client_id": "c"}, ["client_secret"]),
        (
            "wazuh",
            {"indexer_url": "{url}"},
            ["indexer_username", "indexer_password"],
        ),
    ],
)
def test_provider_test_connection_follows_the_stored_scope(
    platform, columns, secrets, server, monkeypatch
) -> None:
    from backend.app.collectors.registry import get_provider

    def _probe(scope: str):
        row = models.Integration(
            id=1, organization_id=1, name="x", platform=platform, network_scope=scope,
            **{k: v.format(url=_url("127.0.0.1", server.port)) for k, v in columns.items()},
        )
        for name in secrets:
            integration_secrets.write_secret(row, name, "s")
        provider = get_provider(row)
        try:
            provider.test_connection()
        finally:
            provider.close()

    _probe("public_only")
    assert server.hits == []


def test_partner_child_inherits_the_scope(env) -> None:  # noqa: F811
    with env["Session"]() as db:
        org = db.get(models.Organization, env["org_a"])
        parent = models.Integration(
            organization_id=org.id, name="pai", platform="sophos", kind="partner",
            network_scope="public_only",
        )
        db.add(parent)
        db.commit()
        child = repository.IntegrationRepository(db).create_managed_child(
            parent=parent, organization=org, name="filha", external_id="t-1"
        )
        assert child.network_scope == "public_only"
