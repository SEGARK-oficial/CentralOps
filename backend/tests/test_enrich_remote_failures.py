"""Falha do provedor não pode parecer sucesso (enrichers remotos de reputação).

Com o provedor recusando a credencial ou devolvendo 500 em tudo, o lote voltava
vazio e "ok": o disjuntor não abria, a métrica não subia e o log de atividade
dizia que a consulta estava de pé. Estes testes valem para os QUATRO provedores,
porque o VirusTotal tinha um código próprio com o defeito próprio.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import aiohttp
import pytest

from backend.app.collectors.enrich import ratelimit, remote
from backend.app.collectors.enrich.contract import NOT_APPLICABLE, EnrichContext
from backend.app.collectors.enrich.enrichers import abuseipdb, greynoise, otx, virustotal


class _Resp:
    def __init__(self, status: int, body: Any = None, headers: Optional[dict] = None):
        self.status, self._body, self.headers = status, body if body is not None else {}, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self._body

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientPayloadError(f"HTTP {self.status}")


class _Session:
    def __init__(self, responder):
        self.urls: List[str] = []
        self._responder = responder

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url: str, params: Optional[dict] = None, **_):
        alvo = url + "?" + "&".join(str(v) for v in (params or {}).values())
        self.urls.append(alvo)
        return self._responder(alvo)


PROVEDORES = {
    "virustotal": lambda cfg: virustotal.VirusTotalEnricher({"requests_per_minute": 100, **cfg}),
    "abuseipdb": lambda cfg: abuseipdb.AbuseIPDBEnricher(cfg),
    "otx": lambda cfg: otx.OTXEnricher(cfg),
    "greynoise": lambda cfg: greynoise.GreyNoiseEnricher({"requests_per_minute": 100, **cfg}),
}
todos = pytest.mark.parametrize("provedor", sorted(PROVEDORES))


def _consulta(monkeypatch, provedor: str, responder, chaves, **cfg):
    ratelimit.reset_registry()
    sessao = _Session(responder)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kw: sessao)

    async def _chave(ctx):
        return "chave-de-teste"

    monkeypatch.setattr(virustotal, "resolve_api_key", _chave)
    for mod in (abuseipdb, otx, greynoise):
        monkeypatch.setattr(mod, "resolve_api_key", _chave)

    async def _vai():
        return await PROVEDORES[provedor](cfg).resolve(chaves, EnrichContext(organization_id=1))

    return sessao, _vai


IPS = ["185.220.101.5", "185.220.101.6", "185.220.101.7"]


@todos
def test_credencial_recusada_sobe_como_auth(monkeypatch, provedor):
    sessao, vai = _consulta(monkeypatch, provedor, lambda u: _Resp(401), IPS, concurrency=1)
    with pytest.raises(remote.ProviderUnauthorized) as exc:
        asyncio.run(vai())
    assert remote.error_reason(exc.value) == "auth"
    assert len(sessao.urls) == 1, "com a credencial recusada as demais chaves nem saem"


@todos
def test_provedor_falhando_em_tudo_e_falha_do_lote(monkeypatch, provedor):
    _, vai = _consulta(monkeypatch, provedor, lambda u: _Resp(503), IPS)
    with pytest.raises(aiohttp.ClientError) as exc:
        asyncio.run(vai())
    assert remote.error_reason(exc.value) == "http"


@todos
def test_falha_parcial_diz_quantas_e_por_que(monkeypatch, provedor):
    def responder(url):
        if IPS[0] in url:
            return _Resp(404)
        if IPS[1] in url:
            raise asyncio.TimeoutError()
        return _Resp(503)

    _, vai = _consulta(monkeypatch, provedor, responder, IPS)
    out = asyncio.run(vai())
    assert dict(out) == {IPS[0]: None}, "só a que o provedor respondeu"
    assert out.failed == {IPS[1]: "timeout", IPS[2]: "http"}


@todos
def test_ip_interno_nao_sai_e_nao_conta_como_falha(monkeypatch, provedor):
    """CGNAT incluído: 100.64.0.0/10 é rede do cliente atrás do provedor dele."""
    internos = ["10.0.0.7", "100.64.3.9", "::ffff:192.168.0.1", "169.254.169.254"]
    sessao, vai = _consulta(monkeypatch, provedor, lambda u: _Resp(404), internos + IPS[:1])
    out = asyncio.run(vai())
    assert len(sessao.urls) == 1 and IPS[0] in sessao.urls[0]
    assert out.not_applicable == set(internos) and out.failed == {}


@todos
def test_cota_e_teto_por_lote_ficam_registrados(monkeypatch, provedor):
    _, vai = _consulta(
        monkeypatch, provedor, lambda u: _Resp(404), IPS, requests_per_minute=1, max_keys_per_batch=2
    )
    out = asyncio.run(vai())
    assert out.failed == {IPS[1]: "quota", IPS[2]: "capped"}


def test_virustotal_usa_a_rota_do_tipo_e_nao_filtra_dominio(monkeypatch):
    sessao, vai = _consulta(
        monkeypatch, "virustotal", lambda u: _Resp(404), ["mau.example"], key_kind="domain"
    )
    assert asyncio.run(vai()) == {"mau.example": None}
    assert "/domains/mau.example" in sessao.urls[0]


def test_dicionario_comum_continua_valendo_como_resposta():
    """Plugin de fora do repositório devolve ``dict`` puro; nada pode exigir mais."""
    from backend.app.collectors.enrich.contract import BulkResult

    assert BulkResult({"a": None}) == {"a": None}
    assert isinstance(BulkResult(), Dict)


@todos
def test_cada_resposta_e_entregue_ao_lote_na_hora(monkeypatch, provedor):
    """O lote pode acabar antes do provedor: o que já chegou precisa estar na mão
    dele, e o IP interno não pode sair degradado por causa da demora dos outros."""
    _, _vai = _consulta(monkeypatch, provedor, lambda u: _Resp(404), IPS)
    entregues: List[tuple] = []
    ctx = EnrichContext(organization_id=1, on_result=lambda k, v: entregues.append((k, v)))
    asyncio.run(PROVEDORES[provedor]({}).resolve(["10.0.0.1", *IPS], ctx))
    assert entregues[0] == ("10.0.0.1", NOT_APPLICABLE)
    assert sorted(entregues[1:]) == [(ip, None) for ip in IPS]


@todos
def test_pedido_de_parada_do_processo_nao_vira_falha_de_chave(monkeypatch, provedor):
    """O SIGTERM do worker vira ``SystemExit`` em qualquer ponto, inclusive aqui dentro."""

    pedidos = []

    def _para_no_segundo(url):
        pedidos.append(url)
        if len(pedidos) == 2:
            raise SystemExit(15)
        return _Resp(404)

    _, vai = _consulta(monkeypatch, provedor, _para_no_segundo, IPS, concurrency=1)
    with pytest.raises(SystemExit):
        asyncio.run(vai())
