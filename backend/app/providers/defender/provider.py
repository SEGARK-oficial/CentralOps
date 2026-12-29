"""Microsoft Defender — provider de query KQL (advanced hunting).

Zero-core: provider rico resolvido via ``provider_factory`` na registration. O
``run_query`` recebe um KQL (passthrough) e executa o advanced
hunting do Graph: ``POST https://graph.microsoft.com/v1.0/security/runHuntingQuery``
com ``{"query": "<KQL>"}`` → ``{"results": [...], "schema": [...]}``.

Auth: OAuth2 client_credentials SÍNCRONO no Azure AD
(``POST {login}/{tenant}/oauth2/v2.0/token``, scope ``…/.default``). HTTP via seam
mockável ``_client()``. Permissão de aplicativo do Graph: ``ThreatHunting.Read.All`` (as
da coleta, ``SecurityAlert``/``SecurityIncident``, não rodam KQL). O teto de janela (30d) é ENFORCED no ``QueryService`` a
partir da ``QueryCapability.max_window`` (não aqui — o KQL controla o range).
"""

from __future__ import annotations

import logging
from typing import List

from ..base import BaseProvider, HealthResult, QueryResult
from ..errors import ProviderConfigurationError, ProviderError, ProviderQueryError
from ...core import network_guard
from ...services import integration_secrets

logger = logging.getLogger(__name__)

_GRAPH = "https://graph.microsoft.com/v1.0"
_LOGIN = "https://login.microsoftonline.com"
_SCOPE = "https://graph.microsoft.com/.default"

#: Teto do texto da Microsoft que entra no erro da consulta.
_ERROR_TEXT_MAX = 600


def _graph_error(resp) -> str:
    """Código e mensagem do erro do Graph (``{"error": {"code", "message", "innererror"}}``), numa linha.

    Num KQL recusado é esse texto que diz o motivo ("Failed to resolve column 'X'"); sem ele, só o
    código HTTP. Um corpo fora desse formato (HTML de um proxy, por exemplo) não entra no erro."""
    try:
        error = (resp.json() or {}).get("error")
    except Exception:  # noqa: BLE001 - corpo que não é JSON
        return ""
    if not isinstance(error, dict):
        return ""
    codes = [error.get("code")]
    inner = error.get("innererror") or error.get("innerError")
    while isinstance(inner, dict):  # o mais interno é o específico
        codes.append(inner.get("code"))
        inner = inner.get("innererror") or inner.get("innerError")
    code = next((c for c in reversed(codes) if isinstance(c, str) and c.strip()), "")
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    text = ": ".join(p for p in (" ".join(code.split()), " ".join(message.split())) if p)
    return text if len(text) <= _ERROR_TEXT_MAX else text[: _ERROR_TEXT_MAX - 1] + "…"


def _query_error(resp) -> ProviderQueryError:
    status = resp.status_code
    said = _graph_error(resp)
    text = f"Defender runHuntingQuery falhou (HTTP {status})" + (f": {said}" if said else "")
    if status == 403:
        text += (
            ". Confira no Microsoft Entra a permissão de aplicativo ThreatHunting.Read.All, com o "
            "consentimento do administrador, e se a licença do Defender inclui advanced hunting"
        )
    if status == 429:
        wait = str(resp.headers.get("Retry-After") or "").strip()
        text += ". A cota de advanced hunting do tenant acabou por agora" + (
            f"; tente de novo em {wait} s" if wait.isdigit() else "; tente de novo em alguns minutos"
        )
        return ProviderQueryError(text, code="DEFENDER_QUERY_THROTTLED", status_code=429)
    return ProviderQueryError(text, code="DEFENDER_QUERY_FAILED")


class DefenderProvider(BaseProvider):
    platform = "microsoft_defender"

    def capabilities(self) -> List[str]:
        return ["health:check"] + self._query_capability_keys()

    # ── seams ────────────────────────────────────────────────────────────
    def _client(self):
        """Seam HTTP mockável (httpx.Client sync). Testes patcham ESTE método."""
        return network_guard.httpx_client(self.integration, timeout=60.0)

    def _credentials(self) -> tuple[str, str, str]:
        tenant = (self.integration.tenant_id or "").strip()
        client_id = (self.integration.client_id or "").strip()
        secret = integration_secrets.read_secret(self.integration, "client_secret") or ""
        if not (tenant and client_id and secret):
            raise ProviderConfigurationError(
                "Defender integration sem tenant_id/client_id/client_secret",
                code="DEFENDER_NO_CREDS",
            )
        return tenant, client_id, secret

    def _get_token(self, client) -> str:
        tenant, client_id, secret = self._credentials()
        resp = client.post(
            f"{_LOGIN}/{tenant}/oauth2/v2.0/token",
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": secret,
                "scope": _SCOPE,
            },
        )
        if resp.status_code not in (200, 201):
            raise ProviderConfigurationError(
                f"Defender OAuth falhou (HTTP {resp.status_code})",
                code="DEFENDER_AUTH_FAILED",
            )
        return resp.json().get("access_token", "")

    # ── contrato ─────────────────────────────────────────────────────────
    def test_connection(self) -> HealthResult:
        try:
            with self._client() as c:
                token = self._get_token(c)
            return HealthResult(status="healthy" if token else "error",
                                details={"auth": "ok" if token else "no token"})
        except Exception as exc:  # pragma: no cover - convertido em status
            return HealthResult(status="error", details={"error": str(exc)})

    def health_check(self) -> HealthResult:
        return self.test_connection()

    def run_query(self, statement: str, from_ts: str, to_ts: str, **kwargs) -> QueryResult:
        if not (statement or "").strip():
            raise ProviderQueryError("KQL vazio", code="DEFENDER_EMPTY_QUERY")
        try:
            with self._client() as c:
                token = self._get_token(c)
                resp = c.post(
                    f"{_GRAPH}/security/runHuntingQuery",
                    json={"query": statement},
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )
                if resp.status_code != 200:
                    raise _query_error(resp)
                payload = resp.json()
                # O Graph anota o tipo de alguns valores ao lado deles ("Count@odata.type"):
                # anotação, não coluna da consulta.
                items = [
                    {k: v for k, v in row.items() if "@odata." not in k} if isinstance(row, dict) else row
                    for row in payload.get("results") or []
                ]
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ProviderQueryError(
                f"Defender query erro: {exc}", code="DEFENDER_QUERY_ERROR"
            ) from exc

        return QueryResult(items=items, total=len(items))
