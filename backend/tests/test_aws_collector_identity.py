"""Identidade AWS do coletor, operada pela UI (/api/aws/collector-identity).

O que estes testes travam:

* só admin GLOBAL lê ou troca (todas as trust policies dos clientes confiam
  neste principal; um admin-de-org não pode mexer nele);
* nada é salvo sem a STS confirmar a credencial, e o erro aponta o campo;
* a secret fica cifrada e nunca volta, nem o Access Key ID inteiro;
* trocar o principal com integrações em modo papel exige confirmação, e
  rotacionar a chave do MESMO usuário não exige;
* trocar a chave sem mandar a secret nova nunca reaproveita a secret antiga;
* o coletor (AssumeRole) e o onboarding (template) passam a usar a identidade
  salva, e voltam ao ambiente do servidor quando ela é removida.

Imports usam ``backend.app.*`` (gotcha .so dual-root).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Generator, List

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.collectors.auth import aws as aws_auth
from backend.app.collectors.auth import aws_identity
from backend.app.db import models
from backend.app.db.database import Base, get_session
from backend.app.main import _redact_audit_payload, app

_ROLE = "arn:aws:iam::123456789012:role/CentralOpsReadOnly"
_BROKER = "arn:aws:sts::111122223333:assumed-role/centralops-broker/i-0abc"
_BROKER_ROLE = "arn:aws:iam::111122223333:role/centralops-broker"

_KEY = "AKIAIOSFODNN7EXAMPLE"
_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
_USER_ARN = "arn:aws:iam::444455556666:user/svc/centralops-collector"

_KEY2 = "AKIAI44QH8DHBEXAMPLE"
_SECRET2 = "je7MtGbClwBF/2Zp9Utk/h3yCo8nvbEXAMPLEKEY"
_OTHER_USER_ARN = "arn:aws:iam::777788889999:user/outro-coletor"


class _StsError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "nope"}}


@pytest.fixture()
def env(monkeypatch, tmp_path) -> Generator[Dict[str, Any], None, None]:
    aws_auth.reset_caches()
    # Ambiente do servidor sem credencial visível: o resultado não depende da
    # máquina que roda o teste.
    for var in (
        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE",
        "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "sem-credenciais"))

    # STS falsa: sem kwargs é a cadeia do SDK (o "broker" do ambiente); com
    # kwargs, responde pela chave recebida.
    known = {_KEY: (_SECRET, _USER_ARN, "444455556666"), _KEY2: (_SECRET2, _OTHER_USER_ARN, "777788889999")}
    calls: List[Dict[str, str]] = []

    async def _ident(**kwargs):
        calls.append(kwargs)
        if not kwargs:
            return {"Arn": _BROKER, "Account": "111122223333"}
        key = kwargs["aws_access_key_id"]
        if key == "AKIAROOTROOTROOTROOT":
            return {"Arn": "arn:aws:iam::444455556666:root", "Account": "444455556666"}
        if key not in known:
            raise _StsError("InvalidClientTokenId")
        secret, arn, account = known[key]
        if kwargs["aws_secret_access_key"] != secret:
            raise _StsError("SignatureDoesNotMatch")
        return {"Arn": arn, "Account": account}

    monkeypatch.setattr(aws_auth, "_get_caller_identity", _ident)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_session():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_session] = override_get_session
    clients: List[TestClient] = []

    def factory() -> TestClient:
        c = TestClient(app)
        clients.append(c)
        return c

    ga = factory()
    r = ga.post(
        "/api/auth/bootstrap",
        json={"username": "root", "password": "AdminPassword123!", "display_name": "Root"},
    )
    assert r.status_code in (200, 201), r.text
    r = ga.post("/api/organizations", json={"name": "Org A", "slug": "org-a"})
    assert r.status_code in (200, 201), r.text
    org_a = r.json()["id"]

    def login_as(username: str, role: str) -> TestClient:
        r = ga.post(
            "/api/auth/users",
            json={"username": username, "password": "SomePassword123!", "role": role, "organization_id": org_a},
        )
        assert r.status_code in (200, 201), r.text
        c = factory()
        r = c.post("/api/auth/login", json={"username": username, "password": "SomePassword123!"})
        assert r.status_code == 200, r.text
        return c

    yield {
        "ga": ga,
        "scoped": login_as("orgadmin", "admin"),
        "viewer": login_as("leitor", "viewer"),
        "org_a": org_a,
        "Session": TestingSession,
        "calls": calls,
    }

    for c in clients:
        c.close()
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    aws_auth.reset_caches()


URL = "/api/aws/collector-identity"


def _save(client: TestClient, **body):
    return client.put(URL, json=body)


def _row(env):
    with env["Session"]() as db:
        return db.query(models.AwsCollectorIdentity).filter_by(id=1).first()


def _add_role_integration(env) -> None:
    r = env["ga"].post(
        "/api/integrations/",
        json={
            "name": "CloudTrail via papel",
            "platform": "aws_cloudtrail",
            "organization_id": env["org_a"],
            "client_id": _ROLE,
            "base_url": "logs-bucket",
            "region": "us-east-1",
        },
    )
    assert r.status_code in (200, 201), r.text


# ── Acesso ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["scoped", "viewer"])
def test_only_platform_admin_reads_or_changes_identity(env, who) -> None:
    c = env[who]
    assert c.get(URL).status_code == 403
    assert _save(c, access_key_id=_KEY, secret_access_key=_SECRET).status_code == 403
    assert c.post(f"{URL}/test").status_code == 403
    assert c.delete(URL).status_code == 403
    assert _row(env) is None


# ── Estado inicial ─────────────────────────────────────────────────────


def test_without_saved_identity_reports_environment_fallback(env) -> None:
    body = env["ga"].get(URL).json()
    assert body["source"] == "none"
    assert body["is_persisted"] is False
    assert body["secret_configured"] is False
    # A descoberta pela cadeia do SDK continua valendo (comportamento anterior).
    assert body["trust_principal_arn"] == _BROKER_ROLE
    stmt = body["assume_role_policy"]["Statement"][0]
    assert stmt["Action"] == "sts:AssumeRole"
    assert stmt["Resource"] == "arn:aws:iam::*:role/CentralOpsReadOnly"


def test_environment_credentials_are_reported_as_source(env, monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", _KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", _SECRET)
    body = env["ga"].get(URL).json()
    assert body["source"] == "environment"
    assert body["environment_source"] == "env"


# ── Validação: nada é salvo sem prova ─────────────────────────────────


@pytest.mark.parametrize(
    "body,field",
    [
        ({"access_key_id": "nao-e-chave", "secret_access_key": _SECRET}, "access_key_id"),
        ({"access_key_id": "ASIAIOSFODNN7EXAMPLE", "secret_access_key": _SECRET}, "access_key_id"),
        ({"access_key_id": _KEY, "secret_access_key": "curta"}, "secret_access_key"),
        ({"access_key_id": _KEY}, "secret_access_key"),
        ({"access_key_id": _KEY, "secret_access_key": _SECRET, "principal_arn_override": "x"}, "principal_arn_override"),
    ],
)
def test_invalid_input_points_to_the_field_and_saves_nothing(env, body, field) -> None:
    r = _save(env["ga"], **body)
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "aws_identity.invalid_input"
    assert err["details"]["field"] == field
    assert _row(env) is None


@pytest.mark.parametrize(
    "key,secret,field",
    [
        ("AKIAAAAAAAAAAAAAAAAA", _SECRET, "access_key_id"),  # InvalidClientTokenId
        (_KEY, _SECRET2, "secret_access_key"),  # SignatureDoesNotMatch
        ("AKIAROOTROOTROOTROOT", _SECRET, "access_key_id"),  # chave do root
    ],
)
def test_credential_rejected_by_sts_is_not_saved(env, key, secret, field) -> None:
    r = _save(env["ga"], access_key_id=key, secret_access_key=secret)
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "aws_identity.verification_failed"
    assert err["details"]["field"] == field
    assert _SECRET not in r.text and _SECRET2 not in r.text
    assert _row(env) is None


# ── Salvar ─────────────────────────────────────────────────────────────


def test_save_verifies_encrypts_and_never_returns_secret(env) -> None:
    r = _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "database"
    assert body["access_key_id_masked"] == "AKIA…MPLE"
    assert body["secret_configured"] is True
    assert body["verified_arn"] == _USER_ARN
    assert body["verified_account_id"] == "444455556666"
    assert body["last_check_ok"] is True
    # Usuário IAM com path: o ARN completo é o que os clientes confiam.
    assert body["trust_principal_arn"] == _USER_ARN
    assert _SECRET not in r.text and _KEY not in r.text

    row = _row(env)
    assert row.access_key_id == _KEY
    assert row.secret_access_key != _SECRET  # cifrada
    get = env["ga"].get(URL)
    assert _SECRET not in get.text and _KEY not in get.text


def test_onboarding_template_trusts_the_saved_identity(env) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200
    setup = env["ga"].get("/api/providers/aws/role-setup", params={"organization_id": env["org_a"]}).json()
    assert setup["trust_principal_arn"] == _USER_ARN
    assert setup["principal_error"] is None
    assert setup["template"]["Parameters"]["TrustedPrincipalArn"]["Default"] == _USER_ARN


def test_principal_change_with_role_integrations_requires_confirmation(env) -> None:
    _add_role_integration(env)  # confia hoje no broker do ambiente
    r = _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "aws_identity.principal_change_requires_confirmation"
    assert err["details"] == {"current": _BROKER_ROLE, "new": _USER_ARN, "affected": 1}
    assert _row(env) is None

    r = _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET, confirm_principal_change=True)
    assert r.status_code == 200, r.text
    assert r.json()["trust_principal_arn"] == _USER_ARN


def test_first_identity_without_role_integrations_needs_no_confirmation(env) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200


def test_rotating_key_of_same_user_keeps_principal_and_needs_no_confirmation(env, monkeypatch) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200
    _add_role_integration(env)
    # Chave nova do MESMO usuário IAM.
    original = aws_auth._get_caller_identity

    async def _same_user(**kwargs):
        if kwargs.get("aws_access_key_id") == _KEY2:
            return {"Arn": _USER_ARN, "Account": "444455556666"}
        return await original(**kwargs)

    monkeypatch.setattr(aws_auth, "_get_caller_identity", _same_user)
    r = _save(env["ga"], access_key_id=_KEY2, secret_access_key=_SECRET2)
    assert r.status_code == 200, r.text
    assert r.json()["access_key_id_masked"] == "AKIA…MPLE"
    assert _row(env).access_key_id == _KEY2


def test_new_key_without_its_secret_never_reuses_the_old_secret(env) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200
    r = _save(env["ga"], access_key_id=_KEY2)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["field"] == "secret_access_key"
    assert _row(env).access_key_id == _KEY


def test_override_only_keeps_saved_key_and_must_match_account(env) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200
    other_account = "arn:aws:iam::999999999999:user/x"
    r = _save(env["ga"], principal_arn_override=other_account)
    assert r.status_code == 422, r.text
    assert r.json()["error"]["details"]["field"] == "principal_arn_override"

    same_account = "arn:aws:iam::444455556666:user/svc/centralops-collector"
    r = _save(env["ga"], principal_arn_override=same_account)
    assert r.status_code == 200, r.text
    assert r.json()["principal_arn_override"] == same_account
    # Limpar o ARN informado volta ao verificado.
    r = _save(env["ga"], principal_arn_override="")
    assert r.json()["principal_arn_override"] is None


# ── Testar ─────────────────────────────────────────────────────────────


def test_testing_typed_credential_saves_nothing(env) -> None:
    r = env["ga"].post(f"{URL}/test", json={"access_key_id": _KEY, "secret_access_key": _SECRET})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["arn"] == _USER_ARN
    assert _row(env) is None

    bad = env["ga"].post(f"{URL}/test", json={"access_key_id": _KEY, "secret_access_key": _SECRET2}).json()
    assert bad["ok"] is False and bad["field"] == "secret_access_key"


def test_testing_saved_identity_records_the_result(env, monkeypatch) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200

    async def _disabled(**kwargs):
        raise _StsError("InvalidClientTokenId")

    monkeypatch.setattr(aws_auth, "_get_caller_identity", _disabled)
    r = env["ga"].post(f"{URL}/test")
    assert r.status_code == 200 and r.json()["ok"] is False
    body = env["ga"].get(URL).json()
    assert body["last_check_ok"] is False
    assert "InvalidClientTokenId" in body["last_check_detail"]
    # A última verificação boa continua registrada (ARN e instante).
    assert body["verified_arn"] == _USER_ARN


def test_testing_without_identity_checks_server_environment(env) -> None:
    r = env["ga"].post(f"{URL}/test").json()
    assert r["ok"] is True and r["arn"] == _BROKER


# ── Remover ────────────────────────────────────────────────────────────


def test_delete_falls_back_to_environment_and_is_audited(env) -> None:
    assert _save(env["ga"], access_key_id=_KEY, secret_access_key=_SECRET).status_code == 200
    r = env["ga"].delete(URL)
    assert r.status_code == 200, r.text
    assert r.json()["source"] == "none"
    assert r.json()["trust_principal_arn"] == _BROKER_ROLE
    assert _row(env) is None
    with env["Session"]() as db:
        actions = {a for (a,) in db.query(models.AuditLog.action).all()}
    assert {"aws.collector_identity.saved", "aws.collector_identity.removed"} <= actions


def test_audit_payload_redacts_key_and_secret() -> None:
    out = _redact_audit_payload({"access_key_id": _KEY, "secret_access_key": _SECRET, "principal_arn_override": None})
    assert out["access_key_id"] == "[REDACTED]"
    assert out["secret_access_key"] == "[REDACTED]"


# ── Lado do coletor ────────────────────────────────────────────────────


def test_collector_session_uses_saved_identity(monkeypatch) -> None:
    ident = aws_identity.ServerIdentity(_KEY, _SECRET)
    monkeypatch.setattr(aws_identity, "load_fresh", lambda: ident)
    kwargs = asyncio.run(aws_auth._server_session_kwargs())
    assert kwargs["aws_access_key_id"] == _KEY
    assert kwargs["aws_secret_access_key"] == _SECRET


def test_collector_session_without_identity_uses_sdk_chain(monkeypatch) -> None:
    monkeypatch.setattr(aws_identity, "load_fresh", lambda: None)
    assert asyncio.run(aws_auth._server_session_kwargs()) == {}


def test_undecryptable_identity_fails_loudly_instead_of_falling_back(monkeypatch) -> None:
    def _broken():
        raise aws_identity.IdentityUnavailable("não decifra")

    monkeypatch.setattr(aws_identity, "load_fresh", _broken)
    with pytest.raises(aws_auth.AwsAuthError, match="não decifra"):
        asyncio.run(aws_auth._server_session_kwargs())


def test_identity_repr_never_shows_secret() -> None:
    assert _SECRET not in repr(aws_identity.ServerIdentity(_KEY, _SECRET))
