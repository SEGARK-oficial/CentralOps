"""Etapa remota: um prazo só, resposta parcial aproveitada e evento que diz a verdade.

Antes o lote esperava o provedor INTEIRO ou jogava tudo fora: com 0,3 s de prazo e
um provedor de 0,35 s, toda consulta era paga e nenhuma era usada, e a cada três
lotes o disjuntor abria culpando o provedor. O Redis mudo não tinha prazo nenhum.

Nada aqui depende de ``sleep`` para ordenar: o provedor falso só responde quando o
teste manda.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import time
from typing import Any, Dict, List, Optional

import pytest

from backend.app.collectors.enrich import enrichers  # noqa: F401  (registra os locais)
from backend.app.collectors.enrich import registry as registry_mod
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich import shared as shared_mod
from backend.app.collectors.enrich.applier import ApplyStats, apply
from backend.app.collectors.enrich.cache import EnrichCache, L1Cache, build_redis_client
from backend.app.collectors.enrich.contract import (
    NOT_APPLICABLE,
    BulkResult,
    EnricherCapabilities,
    EnricherRegistration,
    EnrichContext,
)
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.collectors.pipeline import _enrich_remote_batch
from backend.app.core.config import settings

#: Folga de relógio para máquina de CI carregada. Os prazos testados são de dezenas
#: de milissegundos; travar de verdade levaria a corrida inteira.
FOLGA_S = 3.0


class Provedor:
    """Provedor remoto comandado pelo teste. Cada chave só responde quando liberada."""

    def __init__(self) -> None:
        self.chamadas: List[List[str]] = []
        self.valores: Dict[str, Any] = {}
        self.presas: Dict[str, asyncio.Event] = {}
        self.erro: Optional[Exception] = None
        self.chamado: Optional[asyncio.Event] = None
        self.nao_se_aplica: set = set()

    def prende(self, *chaves: str) -> None:
        for c in chaves:
            self.presas[c] = asyncio.Event()

    def solta(self, *chaves: str) -> None:
        for c in chaves:
            self.presas[c].set()

    async def resolve(self, keys, ctx):
        self.chamadas.append(list(keys))
        if self.chamado is not None:
            self.chamado.set()
        out = BulkResult()

        async def uma(k):
            if k in self.nao_se_aplica:
                out.not_applicable.add(k)
                ctx.on_result(k, NOT_APPLICABLE)
                return
            if k in self.presas:
                await self.presas[k].wait()
            if self.erro is not None:
                raise self.erro
            out[k] = self.valores.get(k, {"v": k})
            if ctx.on_result is not None:
                ctx.on_result(k, out[k])

        await asyncio.gather(*(uma(k) for k in keys))
        return out


ATUAL: Dict[str, Provedor] = {}


def _registra(nome: str) -> str:
    class _Enricher:
        caps = EnricherCapabilities(
            key_kinds=frozenset({"ip"}), mode="remote",
            suggested_ttl_s=600, suggested_negative_ttl_s=60,
        )

        def __init__(self, cfg):
            pass

        async def resolve(self, keys, ctx):
            return await ATUAL[nome].resolve(keys, ctx)

    if nome not in registry_mod.registered_names():
        registry_mod.register(
            EnricherRegistration(
                name=nome, factory=_Enricher, caps=_Enricher.caps, output_fields={"v": "x"}
            )
        )
    return nome


A, B = _registra("prazo_provedor_a"), _registra("prazo_provedor_b")


class Redis:
    """Redis em memória com o subconjunto usado pelo cache e pelo disjuntor."""

    def __init__(self) -> None:
        self.data: Dict[str, Any] = {}
        self.px: Dict[str, int] = {}
        self.leituras = 0
        self.fechado = False

    async def mget(self, keys):
        self.leituras += 1
        return [self.data.get(k) for k in keys]

    async def get(self, key):
        return self.data.get(key)

    async def exists(self, key):
        return int(key in self.data)

    async def ttl(self, key):
        return 60 if key in self.data else -2

    async def set(self, key, value, ex=None, nx=False, px=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        if px:
            self.px[key] = px
        return True

    async def incr(self, key):
        self.data[key] = int(self.data.get(key) or 0) + 1
        return self.data[key]

    async def expire(self, key, seconds):
        return True

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)

    async def eval(self, script, numkeys, *args):
        minhas = [k for k in args[:numkeys] if self.data.get(k) == args[numkeys]]
        for k in minhas:
            del self.data[k]
        return len(minhas)

    def pipeline(self):
        outer, ops = self, []

        class _P:
            def set(self, *a, **kw):
                ops.append(outer.set(*a, **kw))

            def get(self, *a):
                ops.append(outer.get(*a))

            def incr(self, *a):
                ops.append(outer.incr(*a))

            def expire(self, *a):
                ops.append(outer.expire(*a))

            async def execute(self):
                return [await op for op in ops]

        return _P()

    async def aclose(self):
        self.fechado = True


@pytest.fixture()
def redis(monkeypatch):
    r = Redis()
    monkeypatch.setattr(settings, "ENRICH_REDIS_URL", "redis://fake", raising=False)
    monkeypatch.setattr(rt_mod, "build_redis_client", lambda url: r)
    ATUAL.clear()
    ATUAL.update({A: Provedor(), B: Provedor()})
    return r


@pytest.fixture()
def atividade(monkeypatch):
    linhas: List[dict] = []

    async def _grava(org, kind, **kw):
        linhas.append({"org": org, "kind": kind, **kw})

    monkeypatch.setattr(rt_mod, "_activity", _grava)
    return linhas


def _regra(rid="r", enricher=A, **extra):
    return {
        "id": rid, "enricher": enricher,
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "v", "target": f"_centralops.enrichment.{rid}.v"}],
        **extra,
    }


def _lote(*ips):
    return [{"_centralops": {}, "normalized": {"src_endpoint": {"ip": ip}}} for ip in ips]


def _rt(shared):
    return rt_mod.EnrichRuntime(max_table_bytes=1 << 20, lru_bytes=1 << 20, shared=shared)


async def _resolve(shared, politica, lote, *, org=1, budget_s=0.05):
    rt = _rt(shared)
    rt.begin_cycle(org)
    return await rt.resolve_remote(
        politica, lote, EnrichContext(organization_id=org), budget_s=budget_s
    )


async def _quieto(shared):
    """Espera as consultas em segundo plano terminarem."""
    while shared._tasks:
        await asyncio.wait(set(shared._tasks), timeout=FOLGA_S)
        await asyncio.sleep(0)


def _tags(env):
    return env["_centralops"].get("enrichment_tags", [])


# ── o que o provedor não pode conhecer ───────────────────────────────────────


@pytest.fixture()
def so_ip_publico(monkeypatch):
    reg = dataclasses.replace(registry_mod.get(A), only_public_ips=True)
    original = registry_mod.get
    monkeypatch.setattr(registry_mod, "get", lambda nome: reg if nome == A else original(nome))


async def test_ip_interno_nao_abre_consulta_nem_conta_como_falha(redis, so_ip_publico):
    shared = shared_mod.SharedState()
    politica = compile_policy([_regra(on_error="tag")])
    lote = _lote("10.0.0.5", "8.8.8.8", "100.64.0.7")
    res = await _resolve(shared, politica, lote, budget_s=FOLGA_S)
    assert ATUAL[A].chamadas == [["8.8.8.8"]]
    assert not res.failed("r", "10.0.0.5") and not res.failed("r", "100.64.0.7")
    assert res.get("r", "10.0.0.5") == (False, None), "não consultado não é 'nada consta'"
    assert not [k for k in redis.data if "10.0.0.5" in k]


async def test_ip_interno_travado_por_outro_worker_nao_degrada(redis, so_ip_publico):
    """O par trava, não consulta e solta: para quem esperava, parecia falha."""
    politica = compile_policy([_regra(on_error="tag")])
    a, b = shared_mod.SharedState(), shared_mod.SharedState()
    respostas = await asyncio.gather(*(
        _resolve(s, politica, _lote("10.0.0.5", "8.8.8.8"), budget_s=FOLGA_S) for s in (a, b)
    ))
    assert [r.failed("r", "10.0.0.5") for r in respostas] == [False, False]


@pytest.mark.parametrize("sem_l2,budget_s", [(True, 1.0), (False, 0.0)])
async def test_ip_interno_nao_degrada_nem_quando_a_etapa_nao_roda(
    redis, so_ip_publico, monkeypatch, sem_l2, budget_s
):
    if sem_l2:
        monkeypatch.setattr(settings, "ENRICH_REDIS_URL", "", raising=False)
    res = await _resolve(
        shared_mod.SharedState(), compile_policy([_regra()]), _lote("10.0.0.5", "8.8.8.8"),
        budget_s=budget_s,
    )
    assert res.failed("r", "8.8.8.8") and not res.failed("r", "10.0.0.5")


def test_todo_provedor_que_so_atende_ip_publico_declara_isso():
    """Quem filtra dentro da consulta e não declara volta a abrir uma por lote."""
    from pathlib import Path

    import backend.app.collectors.enrich.enrichers as pacote

    filtram = {
        f.stem for f in Path(pacote.__file__).parent.glob("*.py")
        if "only_public_ips=" in f.read_text(encoding="utf-8")
    } if Path(pacote.__file__).suffix == ".py" else set()
    declaram = {
        n for n in registry_mod.registered_names() if registry_mod.get(n).only_public_ips
    }
    assert {"abuseipdb", "greynoise", "otx", "virustotal"} <= declaram
    assert filtram <= declaram


async def test_provedor_lento_que_responde_em_parte_nao_e_pausado(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_REMOTE_LATE_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.setattr(settings, "ENRICH_BREAKER_FAILURE_THRESHOLD", 2, raising=False)
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    for i in range(4):
        p.prende(f"lenta{i}")
        await _resolve(shared, compile_policy([_regra()]), _lote(f"ok{i}", f"lenta{i}"), budget_s=0.02)
        await _quieto(shared)
    assert len(p.chamadas) == 4
    assert f"breaker:enrich:1:{A}:open" not in redis.data


# ── resposta parcial e consulta tardia ───────────────────────────────────────


async def test_resposta_dentro_do_prazo_vale_mesmo_com_outra_chave_atrasada(redis):
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    p.prende("lenta")
    politica = compile_policy([_regra()])
    res = await _resolve(shared, politica, _lote("rapida", "lenta"))
    assert res.get("r", "rapida") == (True, {"v": "rapida"})
    assert res.get("r", "lenta") == (False, None) and res.failed("r", "lenta")
    assert not res.failed("r", "rapida")

    # A consulta continuou, e o próximo lote usa a resposta sem pagar de novo.
    p.solta("lenta")
    await _quieto(shared)
    res = await _resolve(shared, politica, _lote("lenta"))
    assert res.get("r", "lenta") == (True, {"v": "lenta"})
    assert p.chamadas == [["rapida", "lenta"]]
    await shared.aclose()


async def test_resposta_tardia_vai_para_o_cache_compartilhado(redis):
    a, b = shared_mod.SharedState(), shared_mod.SharedState()
    ATUAL[A].prende("x")
    politica = compile_policy([_regra()])
    await _resolve(a, politica, _lote("x"))
    ATUAL[A].solta("x")
    await _quieto(a)
    assert (await _resolve(b, politica, _lote("x"))).get("r", "x") == (True, {"v": "x"})
    assert len(ATUAL[A].chamadas) == 1, "o outro processo pagou a mesma consulta"


async def test_consulta_longa_grava_no_l2_antes_de_terminar(redis, monkeypatch):
    """24 respostas não podem ficar só na memória porque a 25ª está pendurada."""
    monkeypatch.setattr(rt_mod, "_SAVE_EVERY_S", 0.01)
    shared = shared_mod.SharedState()
    ATUAL[A].prende("pendurada")
    await _resolve(shared, compile_policy([_regra()]), _lote("pronta", "pendurada"))
    prazo = time.monotonic() + FOLGA_S
    while not any('"pronta"' in str(v) for v in redis.data.values()):
        assert time.monotonic() < prazo, "a resposta pronta não chegou ao L2"
        await asyncio.sleep(0.005)
    await shared.aclose()


async def test_passar_do_prazo_do_lote_nao_culpa_o_provedor(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_BREAKER_FAILURE_THRESHOLD", 1, raising=False)
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    politica = compile_policy([_regra()])
    for ip in ("a", "b", "c"):
        p.prende(ip)
        await _resolve(shared, politica, _lote(ip), budget_s=0.01)
    p.solta("a", "b", "c")
    await _quieto(shared)
    assert len(p.chamadas) == 3
    assert not [k for k in redis.data if k.startswith("breaker:")]


async def test_consulta_tardia_que_falha_conta_no_disjuntor(redis, atividade, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_BREAKER_FAILURE_THRESHOLD", 1, raising=False)
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    p.prende("a")
    p.erro = RuntimeError("caiu")
    politica = compile_policy([_regra()])
    await _resolve(shared, politica, _lote("a"), budget_s=0.01)
    p.solta("a")
    await _quieto(shared)
    assert f"breaker:enrich:1:{A}:open" in redis.data
    assert [x["ok"] for x in atividade] == [False]
    # O próximo lote é a sonda; depois dela, ninguém mais chama.
    await _resolve(shared, politica, _lote("b"), budget_s=FOLGA_S)
    await _quieto(shared)
    res = await _resolve(shared, politica, _lote("c"), budget_s=FOLGA_S)
    assert res.failed("r", "c") and len(p.chamadas) == 2
    assert atividade[-1]["reason"] == "breaker_open"


async def test_provedor_pendurado_tem_prazo_proprio_e_conta_como_timeout(
    redis, atividade, monkeypatch
):
    monkeypatch.setattr(settings, "ENRICH_REMOTE_LATE_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.setattr(settings, "ENRICH_BREAKER_FAILURE_THRESHOLD", 1, raising=False)
    shared = shared_mod.SharedState()
    ATUAL[A].prende("a")  # nunca solta
    await _resolve(shared, compile_policy([_regra()]), _lote("a"), budget_s=0.01)
    await asyncio.wait_for(_quieto(shared), FOLGA_S)
    assert f"breaker:enrich:1:{A}:open" in redis.data
    assert atividade[-1]["reason"] == "timeout"
    assert shared.inflight == {}, "chave anunciada para sempre prenderia os próximos lotes"


# ── prazo único ──────────────────────────────────────────────────────────────


async def test_redis_mudo_nao_segura_o_lote_alem_do_prazo(redis, atividade):
    async def _nunca(keys):
        await asyncio.Event().wait()

    redis.mget = _nunca
    shared = shared_mod.SharedState()
    inicio = time.monotonic()
    res = await _resolve(shared, compile_policy([_regra()]), _lote("a"), budget_s=0.05)
    assert time.monotonic() - inicio < FOLGA_S
    assert res.failed("r", "a")
    assert atividade[-1]["reason"] == "timeout"


async def test_cliente_do_l2_desiste_sozinho_de_um_redis_mudo(monkeypatch):
    """Servidor que aceita a conexão e nunca responde: o caso do nó travado, que um
    teste com conexão recusada não pega."""
    monkeypatch.setattr(settings, "ENRICH_REDIS_TIMEOUT_S", 0.05, raising=False)
    conexoes = []

    async def _mudo(reader, writer):
        conexoes.append(writer)

    servidor = await asyncio.start_server(_mudo, "127.0.0.1", 0)
    porta = servidor.sockets[0].getsockname()[1]
    cache = EnrichCache(build_redis_client(f"redis://127.0.0.1:{porta}/0"), l1=L1Cache())
    try:
        _, _, faltam = await asyncio.wait_for(cache.get_many(["k"]), FOLGA_S)
        assert faltam == ["k"] and conexoes
        # Depois da primeira falha o L2 sai de cena: o lote seguinte não paga outro prazo.
        n = len(conexoes)
        assert cache.l2 is None
        await cache.get_many(["k"])
        await cache.put_many({"k": {"v": 1}}, ttl_s=60, negative_ttl_s=60)
        assert len(conexoes) == n
    finally:
        await cache.aclose()
        for w in conexoes:
            w.close()
        servidor.close()


async def test_l2_volta_a_ser_usado_depois_da_pausa(redis, monkeypatch):
    from backend.app.collectors.enrich import cache as cache_mod

    monkeypatch.setattr(cache_mod, "_L2_RETRY_S", 0.0)
    cache = EnrichCache(redis, l1=L1Cache())
    original, redis.mget = redis.mget, None

    async def _cai(keys):
        raise ConnectionError("fora")

    redis.mget = _cai
    await cache.get_many(["k"])
    redis.mget = original
    await cache.get_many(["k"])
    assert redis.leituras == 1


async def test_orcamento_do_ciclo_soma_os_lotes(redis, atividade, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_CYCLE_BUDGET_S", 0.02, raising=False)
    shared = shared_mod.SharedState()
    ATUAL[A].prende("a", "b")
    politica = compile_policy([_regra()])
    rt = _rt(shared)
    rt.begin_cycle(1)
    ctx = EnrichContext(organization_id=1)
    await rt.resolve_remote(politica, _lote("a"), ctx, budget_s=10.0)
    assert ATUAL[A].chamadas == [["a"]], "o primeiro lote cabe no ciclo"
    res = await rt.resolve_remote(politica, _lote("b"), ctx, budget_s=10.0)
    assert ATUAL[A].chamadas == [["a"]] and res.failed("r", "b")
    assert atividade[-1]["reason"] == "budget_exhausted"
    # Ciclo novo, orçamento novo.
    rt.end_cycle()
    rt.begin_cycle(1)
    await rt.resolve_remote(politica, _lote("b"), ctx, budget_s=10.0)
    assert ATUAL[A].chamadas == [["a"], ["b"]]
    await shared.aclose()


async def test_provedor_lento_nao_acumula_consultas_sem_teto(redis, atividade):
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    politica = compile_policy([_regra()])
    for i in range(10):
        p.prende(f"k{i}")
        await _resolve(shared, politica, _lote(f"k{i}"), budget_s=0.01)
    assert len(p.chamadas) == shared_mod._MAX_PER_SCOPE
    assert "busy" in {x["reason"] for x in atividade}
    # A fonte de outra organização não paga pela lentidão desta.
    p.valores["outra"] = {"v": "ok"}
    res = await _resolve(shared, politica, _lote("outra"), org=2, budget_s=FOLGA_S)
    assert res.get("r", "outra") == (True, {"v": "ok"})
    await shared.aclose()


# ── uma consulta por chave ───────────────────────────────────────────────────


async def test_dois_lotes_do_mesmo_processo_fazem_uma_consulta(redis):
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    p.prende("x")
    p.chamado = asyncio.Event()
    politica = compile_policy([_regra()])
    um = asyncio.ensure_future(_resolve(shared, politica, _lote("x"), budget_s=FOLGA_S))
    await asyncio.wait_for(p.chamado.wait(), FOLGA_S)
    dois = asyncio.ensure_future(_resolve(shared, politica, _lote("x"), budget_s=FOLGA_S))
    await asyncio.sleep(0)
    p.solta("x")
    for res in await asyncio.gather(um, dois):
        assert res.get("r", "x") == (True, {"v": "x"})
    assert len(p.chamadas) == 1


async def test_dois_processos_fazem_uma_consulta_e_o_segundo_espera(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_SINGLEFLIGHT_WAIT_MS", int(FOLGA_S * 1000), raising=False)
    a, b = shared_mod.SharedState(), shared_mod.SharedState()
    p = ATUAL[A]
    p.prende("x")
    p.chamado = asyncio.Event()
    politica = compile_policy([_regra()])
    um = asyncio.ensure_future(_resolve(a, politica, _lote("x"), budget_s=FOLGA_S))
    await asyncio.wait_for(p.chamado.wait(), FOLGA_S)
    dois = asyncio.ensure_future(_resolve(b, politica, _lote("x"), budget_s=FOLGA_S))
    async with asyncio.timeout(FOLGA_S):
        while redis.leituras < 3:  # a de A, a de B e a primeira volta de espera
            await asyncio.sleep(0.001)
    p.solta("x")
    for res in await asyncio.gather(um, dois):
        assert res.get("r", "x") == (True, {"v": "x"})
    assert len(p.chamadas) == 1


async def test_o_segundo_processo_recebe_o_que_o_primeiro_ja_sabe(redis):
    """Uma chave lenta não segura as outras: o outro processo as recebe no lote dele."""
    a, b = shared_mod.SharedState(), shared_mod.SharedState()
    p = ATUAL[A]
    p.prende("lenta")
    p.chamado = asyncio.Event()
    politica = compile_policy([_regra()])
    um = asyncio.ensure_future(_resolve(a, politica, _lote("x", "lenta"), budget_s=FOLGA_S))
    await asyncio.wait_for(p.chamado.wait(), FOLGA_S)
    res = await _resolve(b, politica, _lote("x", "lenta"), budget_s=0.3)
    assert res.get("r", "x") == (True, {"v": "x"})
    assert res.failed("r", "lenta")
    p.solta("lenta")
    await um
    assert len(p.chamadas) == 1


async def test_par_que_nao_responde_nao_vira_consulta_duplicada(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_SINGLEFLIGHT_WAIT_MS", 20, raising=False)
    a, b = shared_mod.SharedState(), shared_mod.SharedState()
    p = ATUAL[A]
    p.prende(*[f"k{i}" for i in range(50)])
    politica = compile_policy([_regra()])
    lote = _lote(*[f"k{i}" for i in range(50)])
    await _resolve(a, politica, lote, budget_s=0.01)
    inicio = time.monotonic()
    res = await _resolve(b, politica, lote, budget_s=FOLGA_S)
    # A espera vale para as 50 juntas. Uma de cada vez levaria 50 vezes o limite.
    assert time.monotonic() - inicio < 0.9
    assert all(res.failed("r", f"k{i}") for i in range(50))
    assert len(p.chamadas) == 1
    assert len([k for k in redis.data if k.endswith(":lock")]) == 50, "apagou trava alheia"
    await a.aclose()


async def test_trava_dura_mais_que_a_consulta_mais_longa(redis):
    shared = shared_mod.SharedState()
    await _resolve(shared, compile_policy([_regra()]), _lote("x"), budget_s=FOLGA_S)
    await _quieto(shared)
    assert min(redis.px.values()) > settings.ENRICH_REMOTE_LATE_TIMEOUT_S * 1000
    assert not [k for k in redis.data if k.endswith(":lock")], "trava solta ao terminar"


# ── estado que atravessa o ciclo ─────────────────────────────────────────────


async def test_l1_e_cliente_valem_entre_ciclos(redis):
    shared = shared_mod.SharedState()
    politica = compile_policy([_regra()])
    await _resolve(shared, politica, _lote("x"), budget_s=FOLGA_S)
    await _quieto(shared)
    n = redis.leituras
    res = await _resolve(shared, politica, _lote("x"))  # runtime novo, como no processor
    assert res.get("r", "x") == (True, {"v": "x"})
    assert redis.leituras == n, "o segundo ciclo devia sair do L1"


async def test_runtime_sem_estado_do_processo_fecha_o_proprio_cliente(redis):
    rt = rt_mod.EnrichRuntime(max_table_bytes=1, lru_bytes=1)
    rt.begin_cycle(1)
    await rt.resolve_remote(
        compile_policy([_regra()]), _lote("x"), EnrichContext(organization_id=1), budget_s=FOLGA_S
    )
    await rt.aclose()
    assert redis.fechado


async def test_runtime_nao_fecha_o_estado_do_processo(redis):
    shared = shared_mod.SharedState()
    await _resolve(shared, compile_policy([_regra()]), _lote("x"), budget_s=FOLGA_S)
    rt = _rt(shared)
    await rt.aclose()
    assert not redis.fechado
    ATUAL[A].prende("preso")
    await _resolve(shared, compile_policy([_regra()]), _lote("preso"), budget_s=0.01)
    await asyncio.wait_for(shared.aclose(), FOLGA_S)
    assert redis.fechado and not shared._tasks
    assert not [k for k in redis.data if k.endswith(":lock")], "desligar solta a trava"


def test_processor_publica_e_fecha_o_estado(monkeypatch):
    import aiokafka

    from backend.app.collectors.dataplane import processor as proc
    from backend.app.collectors.dataplane import raw as raw_mod

    visto: Dict[str, Any] = {}

    class _Consumer:
        def __init__(self, *a, **k):
            pass

        async def start(self):
            visto["ativo"] = shared_mod.ACTIVE.get()
            visto["ativo"].cache = visto["cache"]
            stop.set()

        async def stop(self):
            pass

        def subscribe(self, *a, **k):
            pass

    class _Cache:
        fechado = False

        async def aclose(self):
            self.fechado = True

    stop = threading.Event()
    visto["cache"] = _Cache()
    monkeypatch.setattr(aiokafka, "AIOKafkaConsumer", _Consumer)
    monkeypatch.setattr(raw_mod, "_ensure_raw_topic", lambda: None)
    asyncio.run(proc.run_raw_processor(stop_event=stop))
    assert isinstance(visto["ativo"], shared_mod.SharedState) and not visto["ativo"].private
    assert visto["cache"].fechado
    assert shared_mod.ACTIVE.get() is None, "vazou para fora do laço do processor"


# ── regras encadeadas ────────────────────────────────────────────────────────


async def _flush(shared, politica, lote, *, org=1):
    rt = _rt(shared)
    rt.begin_cycle(org)
    stats = ApplyStats()
    await _enrich_remote_batch(rt, politica, lote, org, None, apply, stats)
    return stats


async def test_regra_encadeada_por_tag_remota_consulta_so_o_marcado(redis, monkeypatch):
    """O controle de custo da DSL: só perguntar à API paga sobre o que a primeira
    marcou. Resolvidas juntas, a segunda nunca via a tag e nunca consultava."""
    monkeypatch.setattr(settings, "ENRICH_REMOTE_BATCH_BUDGET_S", FOLGA_S, raising=False)
    ATUAL[A].valores = {"limpo": None, "suspeito": {"v": 1}}
    politica = compile_policy([
        _regra("um", A, tags=["suspeito"]),
        _regra("dois", B, when={"has_tag": "suspeito"}),
    ])
    assert [[r.rule_id for r in e] for e in politica.remote_stages()] == [["um"], ["dois"]]
    lote = _lote("limpo", "suspeito")
    await _flush(shared_mod.SharedState(), politica, lote)
    assert ATUAL[B].chamadas == [["suspeito"]]
    assert "dois" in lote[1]["_centralops"]["enrichment"]


async def test_regra_que_evita_marcado_nao_consulta_o_marcado(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_REMOTE_BATCH_BUDGET_S", FOLGA_S, raising=False)
    ATUAL[A].valores = {"limpo": None}
    politica = compile_policy([
        _regra("um", A, tags=["conhecido"]),
        _regra("dois", B, when={"lacks_tag": "conhecido"}),
    ])
    await _flush(shared_mod.SharedState(), politica, _lote("limpo", "visto"))
    assert ATUAL[B].chamadas == [["limpo"]]


def test_regras_independentes_ficam_na_mesma_etapa():
    politica = compile_policy([
        _regra("um", A, tags=["t"]),
        _regra("dois", B, tags=["u"], when={"has_tag": "marca-local"}),
        _regra("tres", A, when={"exists": "_centralops.enrichment.um.v"}),
        _regra("quatro", B),
    ])
    assert [[r.rule_id for r in e] for e in politica.remote_stages()] == [
        ["um", "dois"], ["tres", "quatro"],
    ]


async def test_primeira_etapa_lenta_nao_impede_a_segunda_de_consultar(redis, monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_REMOTE_BATCH_BUDGET_S", 0.1, raising=False)
    shared = shared_mod.SharedState()
    ATUAL[A].prende("x")
    politica = compile_policy([
        _regra("um", A, tags=["t"]),
        _regra("dois", B, when={"lacks_tag": "t"}),
    ])
    await _flush(shared, politica, _lote("x"))
    assert ATUAL[B].chamadas == [["x"]]
    await shared.aclose()


async def test_limite_por_ciclo_soma_os_lotes_e_zera_no_ciclo_seguinte(redis, monkeypatch):
    """O limite da tela vale para a SOMA dos lotes do ciclo. Sem zerar, as consultas
    parariam de vez depois de alguns ciclos."""
    monkeypatch.setattr(settings, "ENRICH_REMOTE_BATCH_BUDGET_S", 0.1, raising=False)
    monkeypatch.setattr(settings, "ENRICH_CYCLE_BUDGET_S", 0.1, raising=False)
    shared = shared_mod.SharedState()
    rt, politica = _rt(shared), compile_policy([_regra("um", A)])
    ATUAL[A].prende("lento")

    async def lote(chave):
        await _enrich_remote_batch(rt, politica, _lote(chave), 1, None, apply, ApplyStats())

    rt.begin_cycle(1)
    await lote("lento")
    await lote("depois-do-limite")
    assert ATUAL[A].chamadas == [["lento"]]

    rt.begin_cycle(1)
    await lote("ciclo-novo")
    assert ATUAL[A].chamadas == [["lento"], ["ciclo-novo"]]
    await shared.aclose()


async def test_primeira_etapa_fica_com_quase_todo_o_prazo():
    """Dividir por igual faria um provedor que responde em 60% do prazo nunca servir."""
    prazos = []

    class _Runtime:
        remote_batch_budget_s = 0.3

        async def resolve_remote(self, policy, batch, ctx, *, rules, budget_s):
            prazos.append(budget_s)
            return rt_mod.FailedResolution()

    politica = compile_policy([
        _regra("um", A, tags=["t"]),
        _regra("dois", B, when={"has_tag": "t"}, tags=["u"]),
        _regra("tres", A, when={"has_tag": "u"}),
    ])
    await _enrich_remote_batch(_Runtime(), politica, _lote("x"), 1, None, apply, ApplyStats())
    assert len(prazos) == 3
    assert 0.18 < prazos[0] <= 0.2 and prazos[0] < prazos[1] < prazos[2] <= 0.3


# ── evento degradado ─────────────────────────────────────────────────────────


async def test_evento_sem_resposta_e_marcado_e_os_outros_nao(redis):
    shared = shared_mod.SharedState()
    p = ATUAL[A]
    p.valores = {"limpo": None, "achado": {"v": 1}}
    p.prende("atrasado")
    p.nao_se_aplica = {"interno"}
    politica = compile_policy([_regra(on_error="tag")])
    lote = _lote("limpo", "achado", "atrasado", "interno")
    lote.append({"_centralops": {}, "normalized": {}})  # sem a chave
    stats = await _flush(shared, politica, lote)
    assert [_tags(e) for e in lote] == [[], [], ["enrich_degraded"], [], []]
    assert stats.degraded == {"r": 1}
    assert stats.misses == {"r": 1} and stats.hits == {"r": 1}
    await shared.aclose()


async def test_on_error_skip_conta_mas_nao_marca(redis):
    shared = shared_mod.SharedState()
    ATUAL[A].prende("x")
    lote = _lote("x")
    stats = await _flush(shared, compile_policy([_regra()]), lote)
    assert _tags(lote[0]) == [] and stats.degraded == {"r": 1}
    await shared.aclose()


async def test_disjuntor_aberto_tambem_marca(redis):
    redis.data[f"breaker:enrich:1:{A}:open"] = "1"
    redis.data[f"breaker:enrich:1:{A}:probe"] = "1"  # a sonda é de outro worker
    lote = _lote("x")
    await _flush(shared_mod.SharedState(), compile_policy([_regra(on_error="tag")]), lote)
    assert ATUAL[A].chamadas == [] and _tags(lote[0]) == ["enrich_degraded"]


async def test_estagio_que_quebra_nao_derruba_o_lote_e_marca(redis):
    class _Quebrado:
        remote_batch_budget_s = 1.0

        async def resolve_remote(self, *a, **k):
            raise RuntimeError("defeito nosso")

    lote = _lote("x")
    stats = ApplyStats()
    politica = compile_policy([_regra(on_error="tag")])
    await _enrich_remote_batch(_Quebrado(), politica, lote, 1, None, apply, stats)
    assert _tags(lote[0]) == ["enrich_degraded"] and stats.degraded == {"r": 1}


def test_tabela_que_nao_carregou_marca_o_evento():
    regra = {
        "id": "t", "enricher": "table_exact", "table": "ativos",
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "row", "target": "_centralops.enrichment.t.v"}],
        "on_error": "tag",
    }
    politica = compile_policy([regra])
    lote = _lote("x")
    stats = ApplyStats()
    apply(lote[0], politica.local_rules(), rt_mod.TableResolution({}, failed_rules=["t"]), stats)
    assert _tags(lote[0]) == ["enrich_degraded"] and stats.degraded == {"t": 1}
    # A mesma regra num seam que só não a atende não é falha.
    outro = _lote("x")[0]
    apply(outro, politica.local_rules(), rt_mod.TableResolution({}), ApplyStats())
    assert _tags(outro) == []


def test_modo_remoto_em_enricher_local_vira_local():
    """Era aceito e a regra nunca respondia: enricher local não tem ``resolve``."""
    politica = compile_policy([{
        "id": "t", "enricher": "table_exact", "table": "ativos", "mode": "remote",
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "row", "target": "_centralops.enrichment.t.v"}],
    }])
    assert politica.rules[0].mode == "local" and not politica.has_remote


def test_contador_degradado_chega_ao_observability_store(monkeypatch):
    from backend.app.collectors import observability_store as obs

    gravados = []
    monkeypatch.setattr(obs, "record_counter", lambda *a: gravados.append(a))
    rt_mod.emit_apply_stats(ApplyStats(degraded={"r": 3}), 7)
    assert gravados == [("enrich", "7:r", "degraded", 3.0)]
