"""Criar integração respeita o escopo de tenant do usuário.

Regressão: ``POST /api/integrations/`` não conferia o ``organization_id`` do
corpo, e o admin da Org A criava integração na Org B (HTTP 200). Com cliente
operando a própria org pela API (token pessoal ou portal), isso deixava um
tenant escrever no outro.

Reusa o fixture de ``test_aws_role_setup`` (admin global, admin da Org A,
leitor da Org A, Org B). Imports usam ``backend.app.*`` (gotcha .so dual-root).
"""

from __future__ import annotations

from backend.app.db import models
from backend.tests.test_aws_role_setup import env  # noqa: F401 — fixture

_ROLE = "arn:aws:iam::123456789012:role/CentralOpsReadOnly"


def _body(org_id: int, name: str) -> dict:
    return {
        "name": name,
        "platform": "aws_cloudtrail",
        "organization_id": org_id,
        "client_id": _ROLE,
        "base_url": "logs-bucket",
        "region": "us-east-1",
    }


def _count(env, org_id: int) -> int:
    with env["Session"]() as db:
        return db.query(models.Integration).filter_by(organization_id=org_id).count()


def test_scoped_admin_cannot_create_integration_in_other_org(env) -> None:
    r = env["scoped"].post("/api/integrations/", json=_body(env["org_b"], "invasora"))
    assert r.status_code == 403, r.text
    assert _count(env, env["org_b"]) == 0


def test_out_of_scope_unknown_org_is_403_not_404(env) -> None:
    # Não revela, pelo status, se o id existe fora do escopo.
    r = env["scoped"].post("/api/integrations/", json=_body(999_999, "sonda"))
    assert r.status_code == 403, r.text


def test_scoped_admin_still_creates_in_own_org(env) -> None:
    r = env["scoped"].post("/api/integrations/", json=_body(env["org_a"], "propria"))
    assert r.status_code in (200, 201), r.text
    assert _count(env, env["org_a"]) == 1


def test_global_admin_creates_in_any_org(env) -> None:
    r = env["global_admin"].post("/api/integrations/", json=_body(env["org_b"], "da-plataforma"))
    assert r.status_code in (200, 201), r.text
