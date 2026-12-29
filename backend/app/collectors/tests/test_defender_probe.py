"""Teste de conexão do Defender: o login não basta, as permissões do app também contam.

O Entra entrega um token válido a um app sem nenhuma permissão consentida. O teste só
olhava o token e passava; o 403 aparecia depois, na coleta ou na primeira consulta KQL.
"""

from __future__ import annotations

import jwt
import pytest

from ...core import edition
from ..auth import probes
from ..registry import get_platform
from ._aiohttp_mock import aioresponses

_TOKEN_URL = "https://login.microsoftonline.com/tid/oauth2/v2.0/token"
_CFG = {"tenant_id": "tid", "client_id": "cid", "client_secret": "segredo-do-app"}
_COLLECT = ["SecurityAlert.Read.All", "SecurityIncident.Read.All"]
_ALL = [*_COLLECT, "ThreatHunting.Read.All"]


def _token(roles: object = None) -> str:
    claims = {"aud": "https://graph.microsoft.com"}
    if roles is not None:
        claims["roles"] = roles
    return jwt.encode(claims, "chave-de-teste-com-32-caracteres!", algorithm="HS256")


@pytest.fixture
def enterprise(monkeypatch):
    monkeypatch.setattr(edition, "feature_enabled", lambda name: name == "federated_search")


@pytest.fixture
def community(monkeypatch):
    monkeypatch.setattr(edition, "feature_enabled", lambda name: False)


async def _probe(token: str, cfg: dict = _CFG, probe=probes.defender_probe, status: int = 200):
    with aioresponses() as m:
        m.post(_TOKEN_URL, payload={"access_token": token, "expires_in": 3599}, status=status)
        result = await probe(dict(cfg))
    assert "segredo-do-app" not in result.detail and (not token or token not in result.detail)
    return result


async def test_all_the_permissions_pass(enterprise) -> None:
    result = await _probe(_token(_ALL))
    assert result.ok is True and "KQL" in result.detail and result.latency_ms is not None


async def test_the_write_permission_of_the_same_family_reads_too(enterprise) -> None:
    assert (await _probe(_token([p.replace(".Read.", ".ReadWrite.") for p in _ALL]))).ok is True


@pytest.mark.parametrize("missing", _ALL)
async def test_each_missing_permission_fails_by_name(enterprise, missing) -> None:
    result = await _probe(_token([p for p in _ALL if p != missing]))
    assert result.ok is False
    # "sem permissão": quem consome a API reconhece a causa por estas palavras
    assert f"sem permissão no Microsoft Graph: {missing}." in result.detail


@pytest.mark.parametrize("roles", [None, []])
async def test_a_login_without_any_consent_fails(enterprise, roles) -> None:
    result = await _probe(_token(roles))
    assert result.ok is False and all(p in result.detail for p in _ALL)


async def test_community_is_not_asked_for_the_permission_it_does_not_use(community) -> None:
    result = await _probe(_token(_COLLECT))
    assert result.ok is True and "falta ThreatHunting.Read.All" in result.detail
    # o que a coleta usa continua obrigatório
    result = await _probe(_token(["ThreatHunting.Read.All"]))
    assert result.ok is False and "ThreatHunting" not in result.detail


@pytest.mark.parametrize("token", ["token-opaco", _token("ThreatHunting.Read.All")])
async def test_an_unreadable_token_does_not_refuse_a_good_login(enterprise, token) -> None:
    """A Microsoft não promete o formato do token: sem conseguir ler, avisa e deixa passar."""
    result = await _probe(token)
    assert result.ok is True and "não deu para conferir as permissões" in result.detail


async def test_a_refused_login_says_so_before_any_permission(enterprise) -> None:
    result = await _probe("", status=401)
    assert result.ok is False and "Falha de autenticação (HTTP 401)" in result.detail
    result = await probes.defender_probe({**_CFG, "tenant_id": " "})
    assert result.ok is False and "Tenant ID" in result.detail


async def test_entra_id_is_not_asked_for_the_permissions_of_the_defender(enterprise) -> None:
    assert get_platform("microsoft_defender").test_fn is probes.defender_probe
    result = await _probe(_token(["AuditLog.Read.All"]), probe=get_platform("entra_id").test_fn)
    assert result.ok is True
