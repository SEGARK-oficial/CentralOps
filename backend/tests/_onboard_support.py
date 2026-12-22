"""Apoio dos testes de cadastro delegado (``integration.onboard``).

Monta o uso previsto: Service Account admin SEM organização (escopo global) e um
token dela com ``scopes`` restritos.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable

from fastapi.testclient import TestClient

from backend.app.core.rate_limiter import token_rate_limiter
from backend.app.main import app

ONBOARD_SCOPES = ("integration.read", "integration.onboard")


class BearerClient:
    """TestClient que autentica só por PAT (sem cookie de sessão)."""

    def __init__(self, token: str) -> None:
        self._client = TestClient(app, headers={"Authorization": f"Bearer {token}"})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def service_account_client(
    admin: TestClient,
    *,
    scopes: Iterable[str] | None = ONBOARD_SCOPES,
    name: str = "portal",
    organization_id: int | None = None,
) -> BearerClient:
    r = admin.post(
        "/api/v1/service-accounts",
        json={"name": name, "role": "admin", "organization_id": organization_id},
    )
    assert r.status_code == 201, r.text
    r = admin.post(
        f"/api/v1/service-accounts/{r.json()['id']}/tokens",
        json={"name": name, "is_eternal": True, "scopes": list(scopes) if scopes else None},
    )
    assert r.status_code == 201, r.text
    # O limite por token é um singleton do processo e os ids recomeçam a cada
    # banco em memória: sem zerar, um teste herda as chamadas do anterior.
    token_rate_limiter.reset(r.json()["api_token"]["id"])
    return BearerClient(r.json()["token"])


def okta_body(org_id: int, **over: Any) -> Dict[str, Any]:
    """Fabricante só-coleta, com credencial de chave própria (``api_token``)."""
    body = {
        "organization_id": org_id,
        "name": "Okta",
        "platform": "okta",
        "base_url": "https://tenant-a.example.com",
        "api_token": "token-original",
    }
    body.update(over)
    return body


def error_code(response: Any) -> str | None:
    return (response.json().get("error") or {}).get("code")
