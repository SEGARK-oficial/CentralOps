"""Ciclo de vida das tabelas locais: carregar uma vez, renovar sem parar ninguém.

O runtime nasce a cada lote no processor, e com ele nascia o cache de tabelas: 100
mil linhas relidas do banco, desserializadas e reindexadas para enriquecer doze
eventos, e um feed baixado por inteiro a cada lote. Um servidor de feed travado parava
todas as organizações do processo.

O relógio é do teste e as cargas só terminam quando ele manda.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import tracemalloc
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.collectors import config_snapshot
from backend.app.collectors.enrich import config_loader, enrichers  # noqa: F401
from backend.app.collectors.enrich import registry as registry_mod
from backend.app.collectors.enrich import runtime as rt_mod
from backend.app.collectors.enrich import shared as shared_mod
from backend.app.collectors.enrich.contract import (
    EnricherCapabilities,
    EnricherRegistration,
    EnrichContext,
)
from backend.app.collectors.enrich.dsl import compile_policy
from backend.app.collectors.enrich.enrichers import customer_table
from backend.app.collectors.enrich.radix import RadixTree
from backend.app.collectors.enrich.tables import TableRequest, TableStore
from backend.app.core.config import settings

FOLGA_S = 3.0
HORA = 3600.0


class Relogio:
    def __init__(self) -> None:
        self.agora = 1_000.0

    def __call__(self) -> float:
        return self.agora


class Carga:
    """Uma origem de tabela: conta as cargas, pode prender e pode falhar."""

    def __init__(self, valor: Any = "a") -> None:
        self.valor = valor
        self.cargas = 0
        self.erro: Optional[Exception] = None
        self.porta: Optional[asyncio.Event] = None
        self.tamanho = 100

    async def __call__(self):
        self.cargas += 1
        if self.porta is not None:
            await self.porta.wait()
        if self.erro is not None:
            raise self.erro
        return rt_mod.DictLookupTable({"k": self.valor}, approx_bytes=self.tamanho)


def _pedido(carga, *, key="org1", version=None, identity="fonte", wait_s=FOLGA_S, **kw):
    return TableRequest(
        key=key, identity=identity, version=version, ttl_s=900.0, max_stale_s=24 * HORA,
        wait_s=wait_s, retry_s=30.0, load=carga, **kw,
    )


async def _pega(store, pedido, *, teto=1 << 20, lru=1 << 20):
    return await store.get(pedido, max_table_bytes=teto, lru_bytes=lru)


def _valor(servida):
    return servida.table.lookup("k") if servida.table is not None else None


async def _assenta(store):
    while store._tasks:
        await asyncio.wait(set(store._tasks), timeout=FOLGA_S)


# ── tabela com versão ────────────────────────────────────────────────────────


async def test_tabela_com_versao_so_recarrega_quando_ela_muda():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    for _ in range(5):
        assert _valor(await _pega(store, _pedido(carga, version="v1"))) == "a"
        relogio.agora += 48 * HORA  # o tempo, sozinho, não invalida o que tem versão
    assert carga.cargas == 1
    carga.valor = "b"
    assert _valor(await _pega(store, _pedido(carga, version="v2"))) == "b"
    assert carga.cargas == 2


async def test_versao_quebrada_mantem_a_anterior_e_a_correcao_vale_na_hora():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    await _pega(store, _pedido(carga, version="v1"))
    carga.erro = ValueError("json torto")
    servida = await _pega(store, _pedido(carga, version="v2"))
    assert _valor(servida) == "a" and isinstance(servida.error, ValueError)
    # Sem insistir na versão quebrada a cada lote.
    await _pega(store, _pedido(carga, version="v2"))
    assert carga.cargas == 2
    # Voltar para a versão boa não recarrega nada e encerra o erro.
    servida = await _pega(store, _pedido(carga, version="v1"))
    assert servida.error is None and carga.cargas == 2
    # Publicar a correção não espera a pausa da versão quebrada.
    carga.erro, carga.valor = None, "c"
    assert _valor(await _pega(store, _pedido(carga, version="v3"))) == "c"


async def test_origem_trocada_nao_serve_a_tabela_da_origem_antiga():
    """Fonte apontada para outro servidor: servir os dados do anterior enquanto o novo
    falha seria enriquecer com intel que o operador mandou tirar."""
    carga, store = Carga(), TableStore(Relogio())
    await _pega(store, _pedido(carga))
    carga.erro = PermissionError("401")
    servida = await _pega(store, _pedido(carga, identity="outra"))
    assert servida.table is None and isinstance(servida.error, PermissionError)


# ── feed ─────────────────────────────────────────────────────────────────────


async def test_feed_vencido_e_servido_enquanto_o_novo_baixa():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    await _pega(store, _pedido(carga))
    relogio.agora += 901
    carga.porta, carga.valor = asyncio.Event(), "b"
    for _ in range(3):  # não espera, e não abre uma segunda carga
        servida = await asyncio.wait_for(_pega(store, _pedido(carga, wait_s=None)), FOLGA_S)
        assert _valor(servida) == "a" and servida.age_s == 901
    await asyncio.sleep(0)
    assert carga.cargas == 2
    carga.porta.set()
    await _assenta(store)
    assert _valor(await _pega(store, _pedido(carga))) == "b"


async def test_feed_que_falha_serve_o_ultimo_bom_ate_o_teto_de_idade():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    await _pega(store, _pedido(carga))
    carga.erro = ConnectionError("fora do ar")
    relogio.agora += 901
    await _pega(store, _pedido(carga))
    await _assenta(store)
    servida = await _pega(store, _pedido(carga))
    assert _valor(servida) == "a" and isinstance(servida.error, ConnectionError)
    relogio.agora += 24 * HORA
    servida = await _pega(store, _pedido(carga))
    assert servida.table is None and isinstance(servida.error, ConnectionError)


async def test_feed_fora_do_ar_e_tentado_cada_vez_menos():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    carga.erro = ConnectionError("fora do ar")
    instantes: List[float] = []
    inicio = relogio.agora
    for _ in range(4 * 360):  # quatro horas, um lote a cada 10 s
        antes = carga.cargas
        await _pega(store, _pedido(carga))
        await _assenta(store)
        if carga.cargas != antes:
            instantes.append(relogio.agora - inicio)
        relogio.agora += 10
    pausas = [b - a for a, b in zip(instantes, instantes[1:])]
    assert pausas[:5] == [30, 60, 120, 240, 480] and max(pausas) == 1800
    # Voltou: a contagem recomeça.
    carga.erro = None
    relogio.agora += 1800
    await _pega(store, _pedido(carga))
    await _assenta(store)
    assert _valor(await _pega(store, _pedido(carga))) == "a"


async def test_primeira_carga_espera_pouco_e_uma_vez_so():
    relogio, carga = Relogio(), Carga()
    carga.porta = asyncio.Event()
    store = TableStore(relogio)
    pedido = _pedido(carga, wait_s=0.01)
    servida = await asyncio.wait_for(_pega(store, pedido), FOLGA_S)
    assert servida.table is None and servida.error.reason == "loading"
    # O prazo é da CARGA: os lotes que chegam durante ela não esperam de novo.
    relogio.agora += 1
    longo = _pedido(carga, wait_s=10 * HORA)
    assert (await asyncio.wait_for(_pega(store, longo), FOLGA_S)).table is None
    assert carga.cargas == 1
    carga.porta.set()
    await _assenta(store)
    assert _valor(await _pega(store, pedido)) == "a"


async def test_retentativa_de_feed_nao_segura_o_lote():
    relogio, carga = Relogio(), Carga()
    store = TableStore(relogio)
    carga.erro = ConnectionError("x")
    await _pega(store, _pedido(carga))
    relogio.agora += 31
    carga.porta = asyncio.Event()
    servida = await asyncio.wait_for(_pega(store, _pedido(carga, wait_s=10 * HORA)), FOLGA_S)
    await asyncio.sleep(0)
    assert servida.table is None and carga.cargas == 2


async def test_feed_travado_de_uma_organizacao_nao_para_a_outra():
    presa, livre = Carga(), Carga("b")
    presa.porta = asyncio.Event()
    store = TableStore()
    lento = asyncio.ensure_future(_pega(store, _pedido(presa, key="org1", wait_s=60.0)))
    await asyncio.sleep(0)
    assert _valor(await asyncio.wait_for(_pega(store, _pedido(livre, key="org2")), FOLGA_S)) == "b"
    assert not lento.done()
    presa.porta.set()
    assert _valor(await lento) == "a"


async def test_uma_carga_em_voo_por_chave():
    carga, store = Carga(), TableStore()
    carga.porta = asyncio.Event()
    pedidos = [asyncio.ensure_future(_pega(store, _pedido(carga))) for _ in range(8)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    carga.porta.set()
    assert [_valor(s) for s in await asyncio.gather(*pedidos)] == ["a"] * 8
    assert carga.cargas == 1


async def test_carga_tem_prazo(monkeypatch):
    monkeypatch.setattr(settings, "ENRICH_TABLE_LOAD_TIMEOUT_S", 0.02, raising=False)
    carga, store = Carga(), TableStore()
    carga.porta = asyncio.Event()
    servida = await asyncio.wait_for(_pega(store, _pedido(carga)), FOLGA_S)
    assert isinstance(servida.error, TimeoutError)


async def test_desligar_cancela_as_cargas():
    carga, store = Carga(), TableStore()
    carga.porta = asyncio.Event()
    await _pega(store, _pedido(carga, wait_s=0.0))
    await asyncio.wait_for(store.aclose(), FOLGA_S)
    assert not store._tasks and not store.entries


# ── memória ──────────────────────────────────────────────────────────────────


async def test_lru_descarta_a_menos_usada_e_nunca_a_recem_carregada():
    store = TableStore()
    cargas = {k: Carga(k) for k in "abc"}
    for c in cargas.values():
        c.tamanho = 400
    await _pega(store, _pedido(cargas["a"], key="a"), lru=1000)
    await _pega(store, _pedido(cargas["b"], key="b"), lru=1000)
    await _pega(store, _pedido(cargas["a"], key="a"), lru=1000)  # "a" volta a ser recente
    await _pega(store, _pedido(cargas["c"], key="c"), lru=1000)
    assert set(store.entries) == {"a", "c"} and store.bytes == 800
    await _pega(store, _pedido(cargas["b"], key="b"), lru=100)
    assert set(store.entries) == {"b"}


async def test_tabela_acima_do_teto_e_recusada_com_motivo():
    carga, store = Carga(), TableStore()
    carga.tamanho = 2 << 20
    servida = await _pega(store, _pedido(carga), teto=1 << 20)
    assert servida.table is None and servida.error.reason == "table_too_big"
    assert "ENRICH_MAX_TABLE_BYTES" in str(servida.error)


def _inventario(n: int) -> Dict[str, Dict[str, str]]:
    return {
        f"host-{i:07d}": {
            "dono": f"Equipe {i % 500}", "criticidade": ("alta", "media", "baixa")[i % 3],
            "site": f"site-{i % 40}", "ambiente": "producao",
        }
        for i in range(n)
    }


def _redes(n: int) -> Dict[str, Dict[str, str]]:
    linhas = _inventario(n).values()
    return {f"10.{i >> 8 & 255}.{i & 255}.{i >> 16 << 6}/26": v for i, v in enumerate(linhas)}


@pytest.mark.parametrize("modo,linhas", [("exact", _inventario), ("cidr", _redes)])
def test_medida_fica_perto_da_memoria_real(modo, linhas):
    """A estimativa antiga errava em 2,5 vezes, para menos: o teto não protegia."""
    texto = json.dumps(linhas(20_000))
    tracemalloc.start()
    try:
        dados = json.loads(texto)
        if modo == "exact":
            tabela: Any = {k.lower(): v for k, v in dados.items()}
        else:
            tabela, _ = RadixTree.from_rows(dados)
        del dados
        real = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()
    assert tabela
    medida = rt_mod.measure_table_bytes(json.loads(texto), modo, "ip")
    assert 0.9 < medida / real < 1.35


def test_medida_nao_depende_da_ordem_das_linhas():
    """A API mede na ordem do arquivo; o motor, na ordem gravada. Com resultados
    diferentes, a tabela no limite é aceita de um lado e recusada do outro."""
    linhas = {f"k{i}": {"v": "x" * (i % 700)} for i in range(5_000)}
    itens = list(linhas.items())
    random.Random(7).shuffle(itens)
    assert rt_mod.measure_table_bytes(dict(itens), "exact", "ip") == rt_mod.measure_table_bytes(
        json.loads(json.dumps(linhas, sort_keys=True)), "exact", "ip"
    )


def test_medida_nao_custa_a_tabela_inteira():
    linhas = _inventario(200_000)
    inicio = time.perf_counter()
    rt_mod.measure_table_bytes(linhas, "exact", "user")
    assert time.perf_counter() - inicio < 1.0


@pytest.mark.parametrize("modo,linhas", [("exact", _inventario(200_000)), ("cidr", _redes(100_000))])
def test_teto_padrao_aceita_o_maior_arquivo_que_a_tela_aceita(modo, linhas):
    assert rt_mod.measure_table_bytes(linhas, modo, "ip") < settings.ENRICH_MAX_TABLE_BYTES
    assert settings.ENRICH_MAX_TABLE_BYTES == config_loader.DEFAULTS["max_table_bytes"]
    assert settings.ENRICH_LRU_BYTES == config_loader.DEFAULTS["lru_bytes"]


def test_limite_antigo_so_vira_o_atual_se_ninguem_editou_a_linha():
    """A linha de configuração nasce preenchida: sem isto, toda instalação existente
    ficaria com o teto antigo sob a conta nova, e recusaria o que hoje carrega. Já o
    que alguém digitou vale como foi digitado, mesmo que seja o número antigo."""
    from datetime import datetime, timedelta

    from backend.app.db import models as m

    campos = ("max_table_bytes", "lru_bytes", "singleflight_wait_ms")
    antigos = dict(zip(campos, (32 << 20, 64 << 20, 50)))
    atuais = tuple(config_loader.DEFAULTS[c] for c in campos)
    subiu = datetime(2026, 9, 10)

    def _linha(**valores):
        return m.EnrichmentConfig(
            id=1, enabled=True, created_at=subiu, updated_at=subiu, **valores
        )

    def _le(linha):
        snap = config_loader._snapshot_from_row(linha)
        return snap.max_table_bytes, snap.lru_bytes, snap.singleflight_wait_ms

    assert _le(_linha(**antigos)) == atuais
    assert _le(_linha(**dict(zip(campos, (48 << 20, 80 << 20, 60))))) == (48 << 20, 80 << 20, 60)

    editada = _linha(**antigos)
    editada.updated_at = subiu + timedelta(days=1)
    assert _le(editada) == (32 << 20, 64 << 20, 50)

    # Salvar outro campo não traz os limites antigos de volta; digitar um deles, sim.
    salva = _linha(**antigos)
    config_loader.begin_edit(salva)
    salva.redis_host = "redis-enrich"
    assert _le(salva) == atuais
    salva.singleflight_wait_ms = 50
    assert _le(salva) == (*atuais[:2], 50)
    assert atuais[2] >= config_loader.DEFAULTS["remote_batch_budget_ms"], (
        "o segundo worker espera a resposta do primeiro enquanto o lote puder"
    )


def test_indice_cidr_equivale_a_varredura_completa():
    """Estrutura trocada, resposta igual: conferida contra a definição de
    longest-prefix, em IPv4 e IPv6, com sobreposição e rota default."""
    import ipaddress

    rnd = random.Random(11)
    linhas: Dict[str, Any] = {"0.0.0.0/0": {"v": "padrao"}}
    for i in range(400):
        linhas[f"10.{rnd.randrange(4)}.{rnd.randrange(8)}.{rnd.randrange(256)}/{rnd.randrange(8, 33)}"] = {"v": i}
        linhas[f"2001:db8:{rnd.randrange(4):x}::{rnd.randrange(64):x}/{rnd.randrange(32, 129)}"] = {"v": -i}
    indice, invalidas = RadixTree.from_rows({**linhas, "não é rede": {"v": 0}})
    assert invalidas == 1
    redes: Dict[Any, Any] = {}
    for k, v in linhas.items():
        redes[ipaddress.ip_network(k, strict=False)] = v
    assert indice.entry_count == len(redes)
    assert {ipaddress.ip_network(k): v for k, v in indice.iter_prefixes()} == redes
    sondas = [f"10.{rnd.randrange(5)}.{rnd.randrange(9)}.{rnd.randrange(256)}" for _ in range(400)]
    sondas += [f"2001:db8:{rnd.randrange(5):x}::{rnd.randrange(80):x}" for _ in range(400)]
    for ip in sondas:
        end = ipaddress.ip_address(ip)
        casam = [n for n in redes if n.version == end.version and end in n]
        esperado = redes[max(casam, key=lambda n: n.prefixlen)] if casam else None
        assert indice.search(ip) == esperado, ip


# ── no motor: tabela do cliente ──────────────────────────────────────────────


@pytest.fixture()
def banco(tmp_path, monkeypatch):
    import backend.app.db.database as db_module
    from backend.app.db import models as m

    engine = create_engine(f"sqlite:///{tmp_path / 'e.db'}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db_module.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(db_module, "SessionLocal", Session)
    with Session() as db:
        db.add(m.Organization(id=1, name="org-1", slug="org-1"))
        db.commit()
    yield Session, m
    engine.dispose()


@pytest.fixture()
def atividade(monkeypatch):
    linhas: List[dict] = []

    async def _grava(org, kind, **kw):
        linhas.append(kw)

    monkeypatch.setattr(rt_mod, "_activity", _grava)
    return linhas


@pytest.fixture()
def leituras(monkeypatch):
    lidas: List[str] = []
    original = customer_table._load_rows

    def _conta(ctx):
        lidas.append(ctx.table)
        return original(ctx)

    monkeypatch.setattr(customer_table, "_load_rows", _conta)
    return lidas


def _publica(banco, linhas, *, numero=1, quando=None):
    Session, m = banco
    with Session() as db:
        t = db.query(m.EnrichmentTable).filter_by(organization_id=1, name="ativos").first()
        if t is None:
            t = m.EnrichmentTable(organization_id=1, name="ativos", key_kind="ip", match_mode="exact")
            db.add(t)
            db.flush()
        v = m.EnrichmentTableVersion(
            table_id=t.id, version_number=numero, rows=json.dumps(linhas),
            commit_message="x", created_at=quando or datetime.utcnow(),
        )
        db.add(v)
        db.flush()
        t.current_version_id = v.id
        db.commit()


POLITICA = compile_policy([{
    "id": "r", "enricher": "table_exact", "table": "ativos",
    "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
    "outputs": [{"from": "dono", "target": "_centralops.enrichment.r.dono"}],
}])


async def _ciclo(shared, politica=POLITICA, *, org=1, as_of=None):
    rt = rt_mod.EnrichRuntime(max_table_bytes=1 << 20, lru_bytes=1 << 20, shared=shared)
    rt.begin_cycle(org)
    tabelas = await rt.load_tables(politica, EnrichContext(organization_id=org, as_of=as_of))
    rt.end_cycle()
    return tabelas


@pytest.fixture()
def snapshot():
    relogio = Relogio()
    token = config_snapshot.ACTIVE.set(config_snapshot.SnapshotCache(30, 900, clock=relogio))
    yield relogio
    config_snapshot.ACTIVE.reset(token)


async def test_tabela_do_cliente_e_lida_uma_vez_para_muitos_lotes(
    banco, atividade, leituras, snapshot
):
    _publica(banco, {"10.0.0.1": {"dono": "rede"}})
    shared = shared_mod.SharedState()
    for _ in range(20):
        tabelas = await _ciclo(shared)
        assert tabelas["r"].lookup("10.0.0.1") == {"dono": "rede"}
    assert leituras == ["ativos"]
    assert len(atividade) == 1, "um registro por carga, não por lote"
    # Publicar vale assim que o snapshot de configuração vence.
    _publica(banco, {"10.0.0.1": {"dono": "infra"}}, numero=2)
    assert (await _ciclo(shared))["r"].lookup("10.0.0.1") == {"dono": "rede"}
    snapshot.agora += 31
    assert (await _ciclo(shared))["r"].lookup("10.0.0.1") == {"dono": "infra"}
    assert len(leituras) == 2 and len(atividade) == 2


async def test_sem_estado_do_processo_cada_ciclo_le_a_sua(banco, atividade, leituras):
    _publica(banco, {"10.0.0.1": {"dono": "rede"}})
    await _ciclo(None)
    _publica(banco, {"10.0.0.1": {"dono": "infra"}}, numero=2)
    assert (await _ciclo(None))["r"].lookup("10.0.0.1") == {"dono": "infra"}


async def test_reprocessamento_usa_a_tabela_da_epoca_sem_trocar_a_vigente(
    banco, atividade, leituras
):
    hoje = datetime.utcnow()
    _publica(banco, {"10.0.0.1": {"dono": "antigo"}}, quando=hoje - timedelta(days=60))
    _publica(banco, {"10.0.0.1": {"dono": "atual"}}, numero=2, quando=hoje)
    epoca = int((time.time() - 30 * 86400) * 1000)
    shared = shared_mod.SharedState()
    for _ in range(2):
        assert (await _ciclo(shared))["r"].lookup("10.0.0.1") == {"dono": "atual"}
        assert (await _ciclo(shared, as_of=epoca))["r"].lookup("10.0.0.1") == {"dono": "antigo"}
    assert len(leituras) == 2
    antes = int((time.time() - 90 * 86400) * 1000)
    assert (await _ciclo(shared, as_of=antes))["r"].lookup("10.0.0.1") is None


async def test_tabela_apagada_para_de_ser_servida(banco, atividade, leituras):
    Session, m = banco
    _publica(banco, {"10.0.0.1": {"dono": "rede"}})
    shared = shared_mod.SharedState()
    assert "r" in await _ciclo(shared)
    with Session() as db:
        db.query(m.EnrichmentTableVersion).delete()
        db.query(m.EnrichmentTable).delete()
        db.commit()
    for _ in range(3):
        assert await _ciclo(shared) == {}
    assert [a["ok"] for a in atividade] == [True, False] and atividade[-1]["reason"] == "config"


async def test_tabela_em_uso_volta_ao_log_de_hora_em_hora(banco, atividade, leituras, monkeypatch):
    """A tela olha as últimas horas: sem isto, uma tabela estável some do histórico e
    parece parada."""
    _publica(banco, {"10.0.0.1": {"dono": "rede"}})
    shared = shared_mod.SharedState()
    await _ciclo(shared)
    monkeypatch.setattr(rt_mod, "_TABLE_NEWS_EVERY_S", 0.0)
    await _ciclo(shared)
    assert [a["ok"] for a in atividade] == [True, True] and len(leituras) == 1


# ── no motor: feed ───────────────────────────────────────────────────────────


FEEDS: Dict[int, Carga] = {}


class _Feed:
    caps = EnricherCapabilities(key_kinds=frozenset({"ip"}), mode="local", suggested_ttl_s=900)

    def __init__(self, cfg):
        pass

    async def load(self, ctx):
        return await FEEDS[ctx.organization_id]()


NOME = "feed_de_teste"
if NOME not in registry_mod.registered_names():
    registry_mod.register(
        EnricherRegistration(name=NOME, factory=_Feed, caps=_Feed.caps, output_fields={"v": "x"})
    )
POLITICA_FEED = compile_policy([{
    "id": "f", "enricher": NOME, "on_error": "tag",
    "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
    "outputs": [{"from": "v", "target": "_centralops.enrichment.f.v"}],
}])


async def test_renovacao_que_falha_segue_enriquecendo_e_avisa(atividade):
    FEEDS[1] = carga = Carga({"v": 1})
    relogio = Relogio()
    shared = shared_mod.SharedState()
    shared.tables = TableStore(relogio)
    await _ciclo(shared, POLITICA_FEED)
    relogio.agora += 2 * HORA
    carga.erro = ConnectionError("fora do ar")
    for _ in range(5):
        assert "f" in await _ciclo(shared, POLITICA_FEED)
        await _assenta(shared.tables)
    assert carga.cargas == 2
    assert [a["ok"] for a in atividade] == [True, False]
    assert atividade[-1]["reason"] == "http" and "120 min" in atividade[-1]["detail"]


async def test_feed_travado_nao_segura_o_lote_seguinte(atividade, monkeypatch):
    monkeypatch.setattr(rt_mod, "_FEED_LOAD_WAIT_S", 0.02)
    FEEDS[1], FEEDS[2] = Carga({"v": 1}), Carga({"v": 2})
    FEEDS[1].porta = asyncio.Event()
    shared = shared_mod.SharedState()
    inicio = time.monotonic()
    for _ in range(50):
        assert await _ciclo(shared, POLITICA_FEED) == {}
    assert "f" in await _ciclo(shared, POLITICA_FEED, org=2)
    assert time.monotonic() - inicio < FOLGA_S
    assert FEEDS[1].cargas == 1 and atividade[0]["reason"] == "loading"
    FEEDS[1].porta.set()
    await _assenta(shared.tables)
    assert "f" in await _ciclo(shared, POLITICA_FEED)
    assert [a["ok"] for a in atividade] == [False, True, True]


async def test_credencial_nao_fica_no_estado_do_processo(banco, atividade):
    Session, m = banco
    with Session() as db:
        fonte = m.EnrichmentSource(
            organization_id=1, name="feed", enricher=NOME, config="{}",
            secret_ref="cifra-da-credencial", enabled=True,
        )
        db.add(fonte)
        db.flush()
        db.add(m.EnrichmentSourceOrg(source_id=fonte.id, organization_id=1))
        db.commit()
    FEEDS[1] = Carga({"v": 1})
    shared = shared_mod.SharedState()
    politica = compile_policy([{
        "id": "f", "enricher": NOME, "source": "feed",
        "key": {"source": "normalized.src_endpoint.ip", "kind": "ip"},
        "outputs": [{"from": "v", "target": "_centralops.enrichment.f.v"}],
    }])
    assert "f" in await _ciclo(shared, politica)
    (chave, entrada), = shared.tables.entries.items()
    guardado = repr(chave) + repr([getattr(entrada, s) for s in entrada.__slots__])
    assert "cifra-da-credencial" not in guardado
    # Trocar a credencial é outra origem: a tabela é buscada de novo com ela.
    with Session() as db:
        db.query(m.EnrichmentSource).update({"secret_ref": "outra"})
        db.commit()
    await _ciclo(shared, politica)
    assert FEEDS[1].cargas == 2
