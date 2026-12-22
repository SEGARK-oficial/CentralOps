"""Evento rejeitado (quarentena ou descarte por política) é desfecho FINAL do lote.

Antes, o ``close`` devolvia o id à janela de dedupe mesmo num lote bem-sucedido, e a
borda do cursor re-buscada no ciclo seguinte quarentenava o mesmo evento de novo.

O estágio real roda contra dublês (``harness`` do ADR-0018 Onda 3); só o hand-off e o
banco são falsos."""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio

import pytest

from backend.app.collectors import pipeline
from backend.app.collectors.state.dedupe_window import DedupeWindow
from backend.tests.test_adr0018_onda3 import harness  # noqa: F401 (fixture)


@pytest.fixture()
def quarantined(harness):  # noqa: F811
    """Estágio sem mapping: todo evento vai para a quarentena."""
    written: list = []

    async def _write(**kw):
        written.append(kw["raw"]["id"])

    harness.monkeypatch.setattr(pipeline, "_quarantine_async", _write)
    harness.monkeypatch.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    return written


def _run(window, ids, **kw):
    return asyncio.run(pipeline.process_raw_events(
        42, "events", [{"id": i} for i in ids], dedupe=window, **kw
    ))


def _window():
    return DedupeWindow(max_ids=1000, ttl_seconds=3600)


def test_refetched_quarantined_event_is_a_duplicate(harness, quarantined):  # noqa: F811
    window = _window()
    _run(window, ["a", "b"])
    _run(window, ["b", "c"])  # a borda do cursor traz "b" de novo
    assert quarantined == ["a", "b", "c"]


@pytest.mark.parametrize("historical", [False, True])
def test_fixed_mapping_lets_the_event_through(harness, quarantined, historical):  # noqa: F811
    """Corrigir o mapping e reler a janela (backfill ou recuo do cursor) tem de
    recuperar o evento, não descartá-lo como duplicado — e uma vez só."""
    window = _window()
    _run(window, ["a"])
    harness.monkeypatch.setattr(pipeline, "_load_current_mapping", lambda *a, **k: (2, [], "v2"))
    _run(window, ["a"], historical=historical)
    _run(window, ["a"], historical=historical)
    assert harness.tape.of("dispatch") == [["a"]]
    assert quarantined == ["a"]


def test_failed_group_gives_the_quarantined_claims_back(harness, quarantined):  # noqa: F811
    window = _window()

    async def _boom(self):
        raise ConnectionError("data-plane fora")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pipeline.StreamProcessor, "flush", _boom)
        with pytest.raises(ConnectionError):
            _run(window, ["a"])
    _run(window, ["a"])
    assert quarantined == ["a", "a"], "o lote que falhou é reprocessado por inteiro"


def test_window_forgets_the_rejection_when_the_id_expires():
    now = [0.0]
    window = DedupeWindow(max_ids=2, ttl_seconds=10, clock=lambda: now[0])
    assert window.claim(1, "a")
    window.settle_rejected(1, ["a"], "v1")
    assert not window.claim(1, "a")
    assert not window.reclaim_rejected(1, "a", "v1")
    assert window.reclaim_rejected(1, "a", "v2")
    assert not window.reclaim_rejected(1, "a", "v2"), "já está em voo"
    window.release(1, ["a"])
    window.settle(1, ["b", "c"])  # o teto de 2 ids expulsa "a"
    assert window._rejected == {}
    assert window.claim(1, "a")
