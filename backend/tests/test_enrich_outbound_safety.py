"""O que um enricher pode acessar, quanto aceita de volta e o que conta do erro.

O endereço do feed, a expressão da regra e a resposta do provedor vêm de fora do
produto. Os testes usam um servidor HTTP de verdade, porque o que se protege (resolução
de nome, redirecionamento, descompressão) acontece dentro da biblioteca.
"""

from __future__ import annotations

import gzip
import json
import socket
import time
from typing import Any, Dict, List

import pytest
from aiohttp import web

from backend.app.collectors.enrich import enrichers, http_client, remote  # noqa: F401
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich.contract import EnrichContext, EnrichmentConfigError
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.collectors.enrich.enrichers import virustotal
from backend.app.collectors.enrich.enrichers.opencti import OpenCTIEnricher
from backend.app.collectors.enrich.enrichers.taxii import TaxiiEnricher
from backend.app.collectors.enrich.errors import error_reason, error_text
from backend.app.collectors.enrich.ratelimit import reset_registry
from backend.app.core.config import settings

CTX = EnrichContext(organization_id=1)
INDICADOR = {
    "type": "indicator", "pattern": "[ipv4-addr:value = '192.0.2.1']", "confidence": 90,
}


@pytest.fixture()
async def servidor():
    """``await servidor(handler)`` → endereço. Um processo, portas efêmeras."""
    runners: List[web.AppRunner] = []

    async def _sobe(handler) -> str:
        app = web.Application()
        app.router.add_route("*", "/{resto:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        runners.append(runner)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        porta = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        return f"http://127.0.0.1:{porta}"

    yield _sobe
    for runner in runners:
        await runner.cleanup()


@pytest.fixture()
def libera_loopback(monkeypatch):
    monkeypatch.setattr(http_client, "is_forbidden_address", lambda a: False)


def _taxii(url: str, **kw) -> TaxiiEnricher:
    return TaxiiEnricher({"url": url, "collection": "c1", "auth_mode": "none", "timeout_s": 5, **kw})


# ── para onde se conecta ─────────────────────────────────────────────────────


@pytest.mark.parametrize("endereco", [
    "127.0.0.1", "127.8.8.8", "0.0.0.0", "169.254.169.254", "224.0.0.1", "255.255.255.255",
    "100.100.100.200", "168.63.129.16", "::1", "::", "fe80::1%eth0", "fd00:ec2::254",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a9fe:a9fe", "2002:7f00:1::",
    "nao-e-ip",
])
def test_endereco_que_nunca_e_acessado(endereco):
    assert http_client.is_forbidden_address(endereco) is True


@pytest.mark.parametrize("endereco", [
    "10.0.0.5", "172.16.1.1", "192.168.0.10", "100.64.0.9", "192.0.2.1", "1.1.1.1",
    "fd12:3456::1", "2606:4700::1111", "64:ff9b::101:101", "::ffff:10.0.0.5",
])
def test_rede_privada_do_cliente_segue_acessivel(endereco):
    """OpenCTI e MISP internos são o caso comum, não a exceção."""
    assert http_client.is_forbidden_address(endereco) is False


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("tipo", ["taxii", "opencti"])
async def test_feed_nao_alcanca_a_propria_maquina(servidor, host, tipo):
    """Pelo endereço e pelo NOME: a checagem é na conexão, não no texto da URL."""
    pedidos: List[str] = []

    async def _h(req):
        pedidos.append(req.path)
        return web.json_response({"objects": [], "data": {}})

    url = (await servidor(_h)).replace("127.0.0.1", host)
    alvo: Any = _taxii(url) if tipo == "taxii" else OpenCTIEnricher({"url": url, "timeout_s": 5})
    with pytest.raises(OSError):
        await alvo.load(CTX)
    assert pedidos == []


async def test_nome_que_mistura_endereco_bom_e_proibido_e_recusado(monkeypatch):
    def _dns(*enderecos):
        async def _resolve(host, port, **kw):
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (e, port)) for e in enderecos]
        return _resolve

    import asyncio

    laco = asyncio.get_running_loop()
    resolver = http_client._Resolver()
    monkeypatch.setattr(laco, "getaddrinfo", _dns("10.0.0.5"))
    assert [r["host"] for r in await resolver.resolve("tip.example.com", 443)] == ["10.0.0.5"]
    monkeypatch.setattr(laco, "getaddrinfo", _dns("10.0.0.5", "169.254.169.254"))
    with pytest.raises(OSError, match="tip.example.com") as erro:
        await resolver.resolve("tip.example.com", 443)
    assert "169.254" not in str(erro.value)


async def test_lista_de_cidr_vale_na_conexao_e_nao_so_no_cadastro(monkeypatch):
    import asyncio

    atual: Dict[str, str] = {"ip": "10.0.0.5"}

    async def _dns(host, port, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (atual["ip"], port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", _dns)
    monkeypatch.setattr(settings, "OUTBOUND_URL_ALLOWED_CIDRS", "10.0.0.0/8", raising=False)
    monkeypatch.setattr(settings, "OUTBOUND_URL_ALLOWED_HOSTS", "intel.example.com", raising=False)
    resolver = http_client._Resolver()
    assert await resolver.resolve("tip.example.net", 443)
    atual["ip"] = "192.0.2.9"
    with pytest.raises(OSError):
        await resolver.resolve("tip.example.net", 443)
    assert await resolver.resolve("intel.example.com", 443), "host liberado por nome"


@pytest.mark.parametrize("cabecalho", ["Location", "URI"])
async def test_redirecionamento_para_outra_origem_nao_e_seguido(
    servidor, libera_loopback, cabecalho
):
    vistos: List[str] = []

    async def _outro(req):
        vistos.append(req.path_qs)
        return web.json_response({"objects": [INDICADOR]})

    destino = await servidor(_outro)

    async def _h(req):
        return web.Response(
            status=302, headers={cabecalho: f"{destino}/interno?token=segredo"}
        )

    with pytest.raises(http_client.UnexpectedRedirect) as erro:
        await _taxii(await servidor(_h)).load(CTX)
    assert vistos == []
    assert "endereço final" in str(erro.value) and "segredo" not in str(erro.value)
    assert error_reason(erro.value) == "http"


async def test_redirecionamento_na_mesma_origem_e_seguido(servidor, libera_loopback):
    async def _h(req):
        if req.path.startswith("/taxii2/"):
            raise web.HTTPFound("/v2" + req.path)
        return web.json_response({"objects": [INDICADOR]})

    tabela = await _taxii(await servidor(_h)).load(CTX)
    assert tabela.entry_count == 1


@pytest.mark.parametrize("corpo", ["", "null", "[]", '"ok"'])
@pytest.mark.parametrize("tipo", ["taxii", "opencti"])
async def test_resposta_sem_conteudo_nao_vira_tabela_vazia(
    servidor, libera_loopback, tipo, corpo
):
    """Um proxy no caminho responde 200 sem nada. Aceitar trocaria a última tabela boa
    por uma vazia, e todo indicador passaria a "nada consta"."""
    async def _h(req):
        return web.Response(text=corpo, content_type="application/json")

    url = await servidor(_h)
    alvo: Any = _taxii(url) if tipo == "taxii" else OpenCTIEnricher({"url": url})
    with pytest.raises(ValueError):
        await alvo.load(CTX)


@pytest.mark.parametrize("corpo", [{}, {"data": None}, {"data": {"outra": {"edges": []}}}])
async def test_opencti_sem_a_lista_pedida_e_erro(servidor, libera_loopback, corpo):
    async def _h(req):
        return web.json_response(corpo)

    with pytest.raises(ValueError, match="stixCyberObservables"):
        await OpenCTIEnricher({"url": await servidor(_h)}).load(CTX)


async def test_colecao_vazia_continua_valida(servidor, libera_loopback):
    """O padrão TAXII manda ``{}`` quando não há objetos; o GraphQL, uma lista vazia."""
    async def _h(req):
        if req.path.endswith("/graphql"):
            return web.json_response({"data": {"stixCyberObservables": {"edges": []}}})
        return web.json_response({})

    url = await servidor(_h)
    assert (await _taxii(url).load(CTX)).entry_count == 0
    assert (await OpenCTIEnricher({"url": url}).load(CTX)).entry_count == 0


async def test_id_da_colecao_nao_muda_o_caminho(servidor, libera_loopback):
    vistos: List[str] = []

    async def _h(req):
        vistos.append(req.raw_path)
        return web.json_response({"objects": []})

    await _taxii(await servidor(_h), collection="../../admin?x=").load(CTX)
    assert vistos[0].startswith("/taxii2/collections/..%2F..%2Fadmin%3Fx=/objects/")


# ── quanto se aceita de volta ────────────────────────────────────────────────


def _comprimida(corpo: bytes) -> web.Response:
    return web.Response(
        body=gzip.compress(corpo), headers={"Content-Encoding": "gzip"},
        content_type="application/json",
    )


async def test_resposta_que_cresce_ao_descomprimir_e_interrompida(
    servidor, libera_loopback, monkeypatch
):
    monkeypatch.setattr(settings, "ENRICH_HTTP_MAX_BYTES", 1 << 20, raising=False)
    corpo = b'{"objects":[],"x":"' + b"a" * (64 << 20) + b'"}'

    async def _h(req):
        return _comprimida(corpo)

    import tracemalloc

    url = await servidor(_h)
    async with http_client.client_session(timeout_s=20) as s:
        async with s.get(url) as resp:
            tracemalloc.start()
            try:
                with pytest.raises(http_client.ResponseTooLarge, match="ENRICH_HTTP_MAX_BYTES"):
                    await resp.json()
                pico = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
    assert pico < 16 << 20, "parou no teto, sem montar os 64 MiB"


async def test_teto_vale_para_a_soma_das_paginas(servidor, libera_loopback, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_HTTP_MAX_BYTES", 10_000, raising=False)
    paginas: List[int] = []

    async def _h(req):
        paginas.append(1)
        return web.json_response(
            {"objects": [INDICADOR], "more": True, "next": str(len(paginas)), "x": "a" * 9_000}
        )

    with pytest.raises(http_client.ResponseTooLarge):
        await _taxii(await servidor(_h), max_pages=1000).load(CTX)
    assert len(paginas) < 15


async def test_resposta_grande_dentro_do_teto_e_lida(servidor, libera_loopback):
    linhas = [
        {**INDICADOR, "pattern": f"[ipv4-addr:value = '10.{i >> 16}.{i >> 8 & 255}.{i & 255}']"}
        for i in range(5_000)
    ]

    async def _h(req):
        return _comprimida(json.dumps({"objects": linhas}).encode())

    assert (await _taxii(await servidor(_h)).load(CTX)).entry_count == 5_000


async def test_provedor_de_reputacao_tem_o_mesmo_teto(servidor, libera_loopback, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_HTTP_MAX_BYTES", 1 << 16, raising=False)

    async def _h(req):
        return _comprimida(b'{"data":"' + b"a" * (1 << 20) + b'"}')

    async def _chave(ctx):
        return "k"

    reset_registry()
    monkeypatch.setattr(virustotal, "_API_BASE", await servidor(_h))
    monkeypatch.setattr(virustotal, "resolve_api_key", _chave)
    with pytest.raises(http_client.ResponseTooLarge):
        await virustotal.VirusTotalEnricher({}).resolve(["1.1.1.1"], CTX)


# ── o que se conta do erro ───────────────────────────────────────────────────

CIFRA = "gAAAAABmabcdefghijklmnopqrstuvwxyz0123456789=="


@pytest.mark.parametrize("texto,proibido", [
    ("404, url='https://tip.example.com/x?next=abc&api_key=s3gr3d0'", "s3gr3d0"),
    ("404, url='https://tip.example.com/x?cursor=s3gr3d0'", "s3gr3d0"),
    ("redis://:s3gr3d0@cache:6379/0 recusou", "s3gr3d0"),
    ("cabeçalho Authorization: Bearer s3gr3d0s3gr3d0 inválido", "s3gr3d0"),
    (f"não decifrou 'enc::{CIFRA}'", CIFRA),
    (f"não decifrou {CIFRA}", CIFRA),
    ("não decifrou vault:v1:s3gr3d0==", "s3gr3d0"),
    ("(x) falhou\n[SQL: INSERT INTO t]\n[parameters: ('s3gr3d0',)]", "s3gr3d0"),
])
def test_texto_do_erro_nao_leva_segredo(texto, proibido):
    saida = error_text(RuntimeError(texto))
    assert proibido not in saida and saida.startswith("RuntimeError: ") and len(saida) > 20


def test_texto_do_erro_continua_util():
    assert error_text(ValueError("HTTP 503 em https://tip.example.com/taxii2/")) == (
        "ValueError: HTTP 503 em https://tip.example.com/taxii2/"
    )
    assert error_text(TimeoutError()) == "TimeoutError"
    assert len(error_text(ValueError("x" * 10_000))) < 600


@pytest.mark.parametrize("alvo", [
    TaxiiEnricher({"url": "https://tip.example.com", "collection": "c"}).load,
    OpenCTIEnricher({"url": "https://tip.example.com"}).load,
    lambda ctx: virustotal.VirusTotalEnricher({}).resolve(["1.1.1.1"], ctx),
])
async def test_credencial_que_nao_abre_nao_aparece_na_mensagem(alvo, monkeypatch):
    from backend.app.core import secrets as secrets_mod

    class _Cofre:
        def decrypt(self, ref):
            raise ValueError(f"token inválido: {ref}")

    monkeypatch.setattr(secrets_mod, "get_default_backend", lambda: _Cofre())
    with pytest.raises(PermissionError, match="credencial da fonte") as erro:
        await alvo(EnrichContext(organization_id=1, secret_ref=CIFRA))
    assert CIFRA not in str(erro.value) and error_reason(erro.value) == "auth"


async def test_erro_de_feed_chega_limpo_ao_log_de_atividade(monkeypatch):
    linhas: List[dict] = []

    async def _grava(org, kind, **kw):
        linhas.append(kw)

    async def _falha(self, ctx):
        raise ConnectionError("https://tip.example.com/objects?next=s3gr3d0 caiu")

    monkeypatch.setattr(rt_mod, "_activity", _grava)
    monkeypatch.setattr(TaxiiEnricher, "load", _falha)
    rt = rt_mod.EnrichRuntime(max_table_bytes=1 << 20, lru_bytes=1 << 20)
    rt.begin_cycle(1)
    politica = compile_policy([{
        "id": "f", "enricher": "taxii", "source": "s",
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "v", "target": "_centralops.enrichment.f.v"}],
    }])
    monkeypatch.setattr(
        rt, "_ctx_for_rule",
        lambda ctx, rule: EnrichContext(
            organization_id=1, config={"url": "https://tip.example.com", "collection": "c"}
        ),
    )
    assert await rt.load_tables(politica, CTX) == {}
    assert linhas[0]["detail"] == "ConnectionError: https://tip.example.com/objects caiu"


# ── expressões ───────────────────────────────────────────────────────────────


def _politica(source: str, when: Any = None):
    regra: Dict[str, Any] = {
        "id": "r", "enricher": "table_exact", "table": "t",
        "key": {"source": source, "kind": "user"},
        "outputs": [{"from": "v", "target": "_centralops.enrichment.r.v"}],
    }
    if when is not None:
        regra["when"] = when
    return compile_policy([regra])


DOBRA = "|".join(["[@,@][]"] * 20)


@pytest.mark.parametrize("expr", [
    DOBRA,
    "raw.x|" + DOBRA,
    "`[1]`|" + DOBRA,
    "|".join(["{a:@,b:@}.[a,b][]"] * 12),
    "to_string(" * 20 + "@" + ")" * 20,
    "|".join(["join(@,[@,@])"] * 12),
    "|".join(["join('',[@,@])"] * 12),
    # O separador tirado do evento se repete a cada item: 10 KB viravam 16 MB.
    "join(to_string(@), normalized.itens)",
    "join(raw.sep, raw.itens)",
    "raw.itens[*].join(to_string(@), values(@))",
    "join('" + "x" * 400 + "', raw.itens)",
    "raw.itens[*]." + "|".join(["[@,@][]"] * 12),
    "raw.itens[?" + "|".join(["[@,@][]"] * 12) + "]",
    "map(&" + "|".join(["[@,@][]"] * 12) + ", raw.itens)",
    "!" * 60 + "a",
    "a" * 5_000,
])
def test_expressao_que_explode_e_recusada_no_cadastro(expr):
    inicio = time.perf_counter()
    with pytest.raises(EnrichmentConfigError) as erro:
        _politica(expr)
    with pytest.raises(EnrichmentConfigError):
        _politica("normalized.user.name", {"not": {"exists": expr}})
    assert time.perf_counter() - inicio < 1.0
    assert len(str(erro.value)) < 600


@pytest.mark.parametrize("expr", [
    "normalized.src_endpoint.ip",
    "normalized.observables[?type=='IP Address'].value | [0]",
    "raw.a || raw.b || raw.c || normalized.user.name",
    "raw.\"user-name\"",
    "[raw.a, raw.b, raw.c, raw.d, raw.e][?@] | [0]",
    "not_null(raw.a, raw.b, raw.c, raw.d, raw.e, raw.f)",
    "join('\\\\', [raw.domain, raw.user])",
    "join(':', [to_string(raw.porta), to_string(raw.proto), raw.ip])",
    "raw.evidence[].processes[].file.hashes[].value | [0]",
    "sort_by(raw.itens, &score)[-1].id",
    "map(&to_string(id), raw.itens) | join(',', @)",
    "join(', ', [" + ", ".join(f"raw.campo{i}" for i in range(25)) + "])",
    "raw.itens[?contains(['22','3389','445'], porta) && acao != 'negar'].ip | [0]",
    "raw.porta && contains([" + ",".join(f"'{p}'" for p in range(1000, 1300)) + "], raw.porta)",
    "contains([raw.a, raw.b], 'x') || contains([raw.c, raw.d], 'y') || contains([raw.e, raw.f], 'z')",
])
def test_expressao_normal_segue_aceita(expr):
    _politica(expr)
    _politica("normalized.user.name", {"exists": expr})
