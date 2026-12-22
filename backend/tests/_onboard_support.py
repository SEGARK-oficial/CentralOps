"""Apoio dos testes de cadastro delegado (``integration.onboard``).

Monta o uso previsto: Service Account admin SEM organização (escopo global) e um
token dela com ``scopes`` restritos.
"""

from __future__ import annotations

import socket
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


#: Endereço global de uso especial (PCP anycast, RFC 7723): conta como público e não
#: é o host de ninguém. Os testes nunca conectam nele.
PUBLIC_IP = "192.0.0.9"


class FakeDns:
    """DNS de teste: ``*.example.com`` é público, salvo o que ``records`` disser.

    Troca ``socket.getaddrinfo``, por onde passam o httpx, o aiohttp e o
    ``network_guard``. Nome fora de ``example.com`` segue para o resolvedor da suíte.
    """

    def __init__(self, monkeypatch) -> None:
        self.records: Dict[str, tuple[str, ...]] = {}
        self._real = socket.getaddrinfo
        monkeypatch.setattr(socket, "getaddrinfo", self._getaddrinfo)

    def _getaddrinfo(self, host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        ips = self.records.get(name)
        if ips is None and str(name).endswith(".example.com"):
            ips = (PUBLIC_IP,)
        if ips is None:
            return self._real(host, port, *args, **kwargs)
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port or 0, 0, 0) if ":" in ip else (ip, port or 0),
            )
            for ip in ips
        ]
