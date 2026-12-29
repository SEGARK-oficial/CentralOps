"""Probes de conexão STATELESS (creds cruas) — teste pré-save do catálogo.

Diferente dos *refreshers* (que leem credenciais do DB por ``integration_id``),
aqui o usuário ainda NÃO salvou a integração: validamos as credenciais que ele
acabou de digitar na tela de Nova Integração. Cada vendor expõe uma
``async fn(config: dict) -> TestResult`` referenciada em
``PlatformRegistration.test_fn`` (self-describing — adicionar um vendor traz o
próprio teste, sem tocar o router).

Reusa ``TestResult`` (o MESMO tipo dos destinos) para consistência de contrato.
Nunca vaza o secret na mensagem de erro.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional, Tuple

import aiohttp
import jwt

from ...core import edition, network_guard
from ..output.base import TestResult

# URLs de token OAuth (client_credentials).
_GRAPH_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
_GRAPH_SCOPE = "https://graph.microsoft.com/.default"
_NINJA_TOKEN_URL = "https://app.ninjarmm.com/ws/oauth/token"
_SOPHOS_TOKEN_URL = "https://id.sophos.com/api/v2/oauth2/token"

_TIMEOUT = aiohttp.ClientTimeout(total=20)

# Permissões de APLICATIVO do Graph que o Defender usa. A coleta lê ``alerts_v2`` e
# ``incidents``; o KQL (``runHuntingQuery``) exige a terceira, que nenhuma das duas cobre.
_DEFENDER_COLLECT = ("SecurityAlert.Read.All", "SecurityIncident.Read.All")
_DEFENDER_HUNT = "ThreatHunting.Read.All"


async def oauth_client_credentials_probe(
    token_url: str, client_id: str, client_secret: str, scope: str
) -> TestResult:
    """Tenta obter um token via ``grant_type=client_credentials``. 200 + token →
    credenciais válidas. Best-effort, nunca levanta; mensagem sem o secret."""
    result, _ = await _client_credentials(token_url, client_id, client_secret, scope)
    return result


async def _client_credentials(
    token_url: str, client_id: str, client_secret: str, scope: str
) -> Tuple[TestResult, str]:
    """O teste do login e o token, para quem confere mais do que o login. O token é
    ``""`` quando o teste falha e nunca vai para a mensagem."""
    if not client_id or not client_secret:
        return TestResult.failed("Informe client_id e client_secret."), ""
    t0 = time.perf_counter()
    data = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": scope,
    }
    try:
        async with network_guard.client_session(timeout=_TIMEOUT) as session:
            async with session.post(token_url, data=data) as r:
                body = await r.text()
                ms = (time.perf_counter() - t0) * 1000.0
                if r.status == 200 and "access_token" in body:
                    ok = TestResult.passed("Autenticação OK — credenciais válidas.", latency_ms=ms)
                    return ok, _access_token(body)
                # HTTP 400/401 = creds inválidas; outros = problema de conexão/endpoint.
                hint = "Verifique client_id/secret." if r.status in (400, 401) else "Verifique o endpoint/rede."
                return TestResult.failed(f"Falha de autenticação (HTTP {r.status}). {hint}"), ""
    except Exception as exc:  # rede/DNS/timeout
        return TestResult.failed(f"Não foi possível conectar: {network_guard.connection_error_text(exc)}"), ""


def _access_token(body: str) -> str:
    try:
        token = json.loads(body).get("access_token")
    except (ValueError, AttributeError):
        return ""
    return token if isinstance(token, str) else ""


def _graph_permissions(token: str) -> Optional[frozenset[str]]:
    """Permissões de aplicativo consentidas, da claim ``roles`` do token do Graph; sem a
    claim, nenhuma. ``None`` quando o token não abre: a Microsoft não promete o formato.

    A assinatura não é conferida porque nada é liberado com base nisto: quem decide o
    acesso é o Graph, e aqui a leitura só orienta quem está configurando."""
    try:
        roles = jwt.decode(token, options={"verify_signature": False}).get("roles", [])
    except jwt.PyJWTError:
        return None
    return frozenset(r for r in roles if isinstance(r, str)) if isinstance(roles, list) else None


def _granted(permission: str, granted: frozenset[str]) -> bool:
    """A ``ReadWrite`` da mesma família também lê."""
    return permission in granted or permission.replace(".Read.", ".ReadWrite.") in granted


# ── Probes por vendor (referenciados em PlatformRegistration.test_fn) ──────────


async def sophos_probe(cfg: Dict[str, Any]) -> TestResult:
    return await oauth_client_credentials_probe(
        _SOPHOS_TOKEN_URL, cfg.get("client_id", ""), cfg.get("client_secret", ""), "token"
    )


async def _graph_login(cfg: Dict[str, Any]) -> Tuple[TestResult, str]:
    tenant = (cfg.get("tenant_id") or "").strip()
    if not tenant:
        return TestResult.failed("Informe o Tenant ID (Azure AD)."), ""
    return await _client_credentials(
        _GRAPH_TOKEN_URL.format(tenant=tenant),
        cfg.get("client_id", ""),
        cfg.get("client_secret", ""),
        _GRAPH_SCOPE,
    )


async def graph_probe(cfg: Dict[str, Any]) -> TestResult:
    """Só o login de um app no Microsoft Graph, sem olhar as permissões dele."""
    result, _ = await _graph_login(cfg)
    return result


async def defender_probe(cfg: Dict[str, Any]) -> TestResult:
    """Login e permissões. O Entra entrega o token mesmo a um app sem permissão nenhuma:
    sem esta conferência o teste passava e o 403 só aparecia na coleta ou no 1º KQL.

    A de KQL só reprova onde a busca federada existe (Enterprise). A Community apenas
    coleta, e cobrar dela uma permissão ampla que não usa seria pedir demais."""
    result, token = await _graph_login(cfg)
    if not result.ok:
        return result
    granted = _graph_permissions(token)
    if granted is None:
        return TestResult.passed(
            "Autenticação OK, mas não deu para conferir as permissões do app. Confirme no Microsoft Entra: "
            f"{', '.join((*_DEFENDER_COLLECT, _DEFENDER_HUNT))}.",
            latency_ms=result.latency_ms,
        )
    needed = _DEFENDER_COLLECT
    if edition.feature_enabled("federated_search"):
        needed += (_DEFENDER_HUNT,)
    missing = [p for p in needed if not _granted(p, granted)]
    if missing:
        # Quem consome a API reconhece a causa por "sem permissão": mudar o texto muda o contrato.
        return TestResult.failed(
            f"O login funcionou, mas o app está sem permissão no Microsoft Graph: {', '.join(missing)}. No "
            'Microsoft Entra, em "API permissions", adicione como "Application permissions" e dê o consentimento '
            "do administrador. Se já fez isso, espere alguns minutos e teste de novo."
        )
    if not _granted(_DEFENDER_HUNT, granted):
        return TestResult.passed(
            f"Conexão OK para coletar alertas e incidentes. Para rodar KQL, falta {_DEFENDER_HUNT}.",
            latency_ms=result.latency_ms,
        )
    return TestResult.passed(
        "Conexão OK: o app pode ler alertas e incidentes e rodar consultas KQL.", latency_ms=result.latency_ms
    )


async def ninjaone_probe(cfg: Dict[str, Any]) -> TestResult:
    base = (cfg.get("base_url") or "https://app.ninjarmm.com").rstrip("/")
    return await oauth_client_credentials_probe(
        f"{base}/ws/oauth/token",
        cfg.get("client_id", ""),
        cfg.get("client_secret", ""),
        "monitoring management",
    )
