"""Ciclo que "dá certo" sem sair do lugar — o detector e as curas que o alimentam.

Produção, dez/2026: o stream ``detections`` da Sophos parado por semanas. Um 4xx
determinístico (413 na página 2; 400 na página 1) caía na auto-cura de token, o
ciclo terminava pelo caminho de sucesso e recomeçava a mesma janela — centenas de
vezes por dia, com ``last_error`` NULL e "collection ok" no log. Estes testes travam as três peças que fecham isso:

- o predicado: 408/413/429 não são token morto;
- o detector (``progress.assess_cycle``) e o registro de curas do ciclo;
- o pipeline gravando o cursor curado COMO FALHA quando o detector reconhece o loop.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, List
from unittest.mock import MagicMock

import aiohttp
import pytest

from .. import progress
from ..vendors._cursor_selfheal import is_stale_cursor_response, log_stale_cursor
from ._aiohttp_mock import aioresponses
from .test_cursor_selfheal_4xx import _ctx, _drain

WM = datetime(2026, 3, 2, 10, 0, 0)
CURSOR = {"run_id": None, "from_ts": "2026-03-02T10:00:00Z", "page": 1}


def _assess(state, *, heals=(), events=0, before=CURSOR, after=CURSOR,
            wm_before=WM, wm_after=WM, capped=False, now=0.0):
    return progress.assess_cycle(
        state,
        cursor_before=before,
        cursor_after=after,
        watermark_before=wm_before,
        watermark_after=wm_after,
        events=events,
        heals=[{"status": s} for s in heals],
        capped=capped,
        now=now,
    )


# ── Predicado ──────────────────────────────────────────────────────────────


class TestPredicado:
    @pytest.mark.parametrize("status", [408, 413, 429])
    def test_4xx_que_nao_falam_do_token_nao_sao_cura(self, status):
        """Reler a janela não muda nenhum destes: 408/429 pedem espera, 413 pede
        página menor. Tratados como token morto, viram loop."""
        assert not is_stale_cursor_response(status, has_opaque_token=True)


# ── Registro de curas do ciclo ─────────────────────────────────────────────


class TestRegistroDeCuras:
    def test_cura_entra_no_registro_aberto(self):
        ledger = progress.open_heal_ledger()
        log_stale_cursor(
            "teste", status=400, integration_id=1, token_field="run_id", resume_from="x",
        )
        assert ledger == [{"status": 400, "token_field": "run_id", "resume_from": "x"}]

    def test_registro_novo_por_ciclo(self):
        progress.open_heal_ledger()
        progress.record_cursor_heal(status=400, token_field="t", resume_from="a")
        assert progress.open_heal_ledger() == []


# ── Detector ───────────────────────────────────────────────────────────────


class TestCuraRepetida:
    def test_tres_curas_no_mesmo_ponto_em_uma_hora_viram_erro(self):
        """O caso de produção: a mesma janela, o mesmo 4xx, a cada 5 minutos."""
        state = progress.ProgressState()
        state, err = _assess(state, heals=[413], now=0)
        assert err is None
        state, err = _assess(state, heals=[413], now=300)
        assert err is None
        state, err = _assess(state, heals=[413], now=600)
        assert err is not None
        assert "413" in err and "2026-03-02T10:00:00" in err

    def test_token_que_expira_de_verdade_nao_alarma(self):
        """Cura isolada, depois o cursor anda: é exatamente para isso que a
        auto-cura existe."""
        state = progress.ProgressState()
        state, err = _assess(state, heals=[400], now=0)
        later = datetime(2026, 3, 2, 11, 0, 0)
        for i in range(1, 10):
            state, err = _assess(state, heals=[400], wm_after=later.replace(minute=i), now=i * 300)
            assert err is None, "cada cura num ponto novo não é loop"

    def test_curas_espacadas_alem_da_janela_nao_somam(self):
        """Tenant quieto cujo token expira de tempos em tempos: o watermark não
        anda (não há eventos), mas as curas estão horas umas das outras."""
        state = progress.ProgressState()
        for i in range(5):
            state, err = _assess(state, heals=[400], now=i * 2 * 3600)
            assert err is None

    def test_ciclos_sem_cura_entre_as_curas_nao_zeram_a_conta(self):
        """Run assíncrono ainda pendente em alguns ciclos entre um 4xx e outro: o
        cursor não andou, então a conta continua."""
        state = progress.ProgressState()
        errs = []
        for i, heal in enumerate([True, False, True, False, True]):
            state, err = _assess(state, heals=[400] if heal else [], now=i * 300)
            errs.append(err)
        assert errs[:-1] == [None] * 4 and errs[-1] is not None

    def test_erro_continua_enquanto_o_loop_continua_e_some_quando_anda(self):
        state = progress.ProgressState()
        for i in range(3):
            state, err = _assess(state, heals=[413], now=i * 300)
        assert err is not None
        state, err = _assess(state, heals=[413], now=1200)
        assert err is not None, "consecutive_failures precisa continuar subindo"
        state, err = _assess(state, wm_after=datetime(2026, 3, 3), now=1500)
        assert err is None, "o cursor andou: o stream voltou"


class TestReleitura:
    def test_mesma_janela_relida_seis_vezes_vira_erro(self):
        state = progress.ProgressState()
        errs = [None]
        for i in range(progress.REREAD_LIMIT):
            state, err = _assess(state, events=50, now=i * 300)
            errs.append(err)
        assert all(e is None for e in errs[:-1]) and errs[-1] is not None
        assert "relendo a mesma janela" in errs[-1]

    def test_stream_silencioso_nunca_alarma(self):
        """Zero eventos, zero curas, cursor parado: é um cliente sem detecções."""
        state = progress.ProgressState()
        for i in range(500):
            state, err = _assess(state, events=0, now=i * 300)
            assert err is None

    def test_borda_reemitida_num_tenant_quieto_nao_alarma(self):
        """1–2 eventos de borda por ciclo é desperdício, não parada."""
        state = progress.ProgressState()
        for i in range(50):
            state, err = _assess(state, events=1, now=i * 300)
            assert err is None

    def test_backlog_paginando_nao_e_releitura(self):
        """Run grande lido em vários ciclos: watermark parado, mas a PÁGINA anda."""
        state = progress.ProgressState()
        for i in range(20):
            before = {**CURSOR, "run_id": "r", "page": i + 1}
            after = {**CURSOR, "run_id": "r", "page": i + 2}
            state, err = _assess(state, events=2500, before=before, after=after,
                                 capped=True, now=i * 300)
            assert err is None

    def test_fonte_sem_cursor_temporal_fica_de_fora(self):
        """Fila (Pub/Sub, Firehose): cursor vazio e eventos novos a cada ciclo."""
        state = progress.ProgressState()
        for i in range(20):
            state, err = _assess(state, events=500, before={}, after={},
                                 wm_before=None, wm_after=None, now=i * 300)
            assert err is None


class TestMemoria:
    def test_ida_e_volta(self):
        state = progress.ProgressState(key="wm:x", heals=[1.0, 2.0], rereads=3, last_status=413)
        assert progress.ProgressState.from_json(state.to_json()) == state

    def test_memoria_ilegivel_e_memoria_vazia(self):
        assert progress.ProgressState.from_json("{lixo") == progress.ProgressState()


# ── Pipeline ───────────────────────────────────────────────────────────────


class _FakeRedis:
    def __init__(self):
        self.data: Dict[str, Any] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value


class _FakeCursorStore:
    def __init__(self):
        self.redis = _FakeRedis()
        self.saves: List[Dict[str, Any]] = []

    async def save(self, integration_id, stream, cursor, **kw):
        self.saves.append({"cursor": cursor, **kw})


class _Collector:
    @classmethod
    def watermark_at(cls, cursor):
        return WM if cursor else None


class TestPipeline:
    @pytest.mark.asyncio
    async def test_cura_repetida_grava_o_cursor_curado_como_falha(self):
        from ..pipeline import _commit_cycle

        store = _FakeCursorStore()
        results = []
        for _ in range(3):
            ctx = MagicMock(cursor=dict(CURSOR), hit_cycle_cap=False)
            stalled = await _commit_cycle(
                store, _Collector, ctx, None, 8, "detections", 50,
                cursor_before=dict(CURSOR),
                heals=[{"status": 413, "token_field": "run_id", "resume_from": "x"}],
            )
            results.append(stalled)

        assert results == [False, False, True]
        assert [s["error"] for s in store.saves[:2]] == [None, None]
        last = store.saves[-1]
        assert last["error"] and "sem progresso" in last["error"], (
            "sem erro gravado, last_error fica NULL e a saúde lê 'saudável'"
        )
        assert last["cursor"] == CURSOR, (
            "o cursor gravado é o CURADO — voltar ao do início traria o token morto"
        )

    @pytest.mark.asyncio
    async def test_ciclo_normal_continua_sucesso(self):
        from ..pipeline import _commit_cycle

        store = _FakeCursorStore()
        ctx = MagicMock(cursor=dict(CURSOR), hit_cycle_cap=False)
        assert await _commit_cycle(store, _Collector, ctx, None, 8, "detections", 0,
                                   cursor_before=dict(CURSOR), heals=[]) is False
        assert store.saves[-1]["error"] is None


# ── Sophos detections: os dois modos de falha vistos ─────────────────────────


class TestSophosDetectionsSaiDoLoop:
    URL = re.compile(r"^https://api-eu03\.central\.sophos\.com/detections/v1/.*$")
    HEADERS = {"Authorization": "Bearer x", "X-Region": "eu03"}
    START = {"run_id": None, "from_ts": "2026-03-02T10:00:00Z", "page": 1,
             "span_s": 172800, "max_page_size": 50}

    def _page(self, n, total):
        items = [{"id": f"d{n}-{i}", "time": "2026-03-03T00:00:00Z"} for i in range(50)]
        return {"items": items, "pages": {"current": n, "total": total, "maxSize": 50}}

    @pytest.mark.asyncio
    async def test_413_na_pagina_2_encolhe_a_pagina_em_vez_de_reler_para_sempre(self):
        from ..vendors.sophos_detections import SophosDetectionsCollector

        ledger = progress.open_heal_ledger()
        with aioresponses() as mocked:
            mocked.post(self.URL, payload={"id": "r1", "status": "finished"})
            mocked.get(self.URL, payload={"status": "finished", "resultCount": 120})
            mocked.get(self.URL, payload=self._page(1, 3))
            mocked.get(self.URL, status=413, body='{"error":"BadRequest"}')
            async with aiohttp.ClientSession() as session:
                ctx = _ctx(session, "sophos", dict(self.START), headers=self.HEADERS)
                await _drain(SophosDetectionsCollector(ctx))

        assert ctx.cursor["run_id"] is None
        assert ctx.cursor["from_ts"] == self.START["from_ts"], "nada pode ser pulado"
        assert ctx.cursor["max_page_size"] == 25, "a página menor fica para os próximos runs"
        assert ledger == [], "encolher a página é progresso, não cura de token"

    @pytest.mark.asyncio
    async def test_413_com_a_menor_pagina_sobe_como_erro(self):
        from ..vendors import sophos_detections as mod

        start = {**self.START, "max_page_size": mod._MIN_PAGE_SIZE}
        with aioresponses() as mocked:
            mocked.post(self.URL, payload={"id": "r1", "status": "finished"})
            mocked.get(self.URL, payload={"status": "finished", "resultCount": 120})
            mocked.get(self.URL, status=413, body='{"error":"BadRequest"}')
            async with aiohttp.ClientSession() as session:
                ctx = _ctx(session, "sophos", dict(start), headers=self.HEADERS)
                with pytest.raises(aiohttp.ClientResponseError):
                    await _drain(mod.SophosDetectionsCollector(ctx))

    @pytest.mark.asyncio
    async def test_400_na_pagina_1_encolhe_a_janela_e_anota_a_cura(self):
        from ..vendors.sophos_detections import SophosDetectionsCollector

        start = {"run_id": None, "from_ts": "2026-02-20T00:00:00Z", "page": 1}
        ledger = progress.open_heal_ledger()
        with aioresponses() as mocked:
            mocked.post(self.URL, payload={"id": "r1", "status": "finished"})
            mocked.get(self.URL, payload={"status": "finished", "resultCount": 300})
            mocked.get(self.URL, status=400, body='{"error":"Invalid operation"}')
            async with aiohttp.ClientSession() as session:
                ctx = _ctx(session, "sophos", dict(start), headers=self.HEADERS)
                await _drain(SophosDetectionsCollector(ctx))

        assert ctx.cursor["from_ts"] == start["from_ts"]
        span = ctx.cursor["span_s"]
        whole = (datetime.utcnow() - datetime(2026, 2, 20, 0, 0, 0)).total_seconds()
        assert abs(span - whole / 2) < 120, "o próximo run cobre metade da janela que falhou"
        assert [h["status"] for h in ledger] == [400], (
            "a cura fica anotada: se nem a janela menor passar, o pipeline vira erro"
        )

    @pytest.mark.asyncio
    async def test_429_espera_em_vez_de_reler_a_janela(self):
        from ..vendors.sophos import SophosRateLimitedError
        from ..vendors.sophos_detections import SophosDetectionsCollector

        start = {"run_id": "r1", "from_ts": "2026-03-02T12:00:00Z", "page": 3}
        ledger = progress.open_heal_ledger()
        with aioresponses() as mocked:
            mocked.get(self.URL, payload={"status": "finished", "resultCount": 300})
            mocked.get(self.URL, status=429, headers={"Retry-After": "7"})
            async with aiohttp.ClientSession() as session:
                ctx = _ctx(session, "sophos", dict(start), headers=self.HEADERS)
                with pytest.raises(SophosRateLimitedError):
                    await _drain(SophosDetectionsCollector(ctx))
        assert ledger == []
