"""Contagem diária de eventos por integração: o que conta, quando conta e como grava.

O estágio real (``process_raw_events``) roda contra os dublês do ADR-0018 Onda 3; a
gravação roda contra SQLite em arquivo e, com ``PG_TEST_DSN``, contra Postgres."""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.collectors import daily_counts, pipeline, quarantine, retention_tasks
from backend.app.collectors.dataplane import processor as proc
from backend.app.collectors.normalize.engine import MappingError, MappingRequiredFieldError
from backend.app.collectors.state.dedupe_window import DedupeWindow
from backend.app.core.config import settings
from backend.app.db import database, models
from backend.app.db.database import Base
from backend.tests.test_adr0018_onda2 import _TP, _install, _rec
from backend.tests.test_adr0018_onda3 import harness  # noqa: F401 (fixture)
from backend.tests.test_integration_idempotency import _pg_database

DAY = date(2026, 12, 21)


# ── O que conta ──────────────────────────────────────────────────────────────


class _Stage:
    def __init__(self, harness) -> None:  # noqa: F811
        self.mp = harness.monkeypatch
        self.window = DedupeWindow(max_ids=1000, ttl_seconds=3600)
        self.counts = daily_counts.DailyCounts()
        self.written: list = []
        self.today = DAY

        async def _write(**kw):
            self.written.append(kw["error_kind"])

        self.mp.setattr(daily_counts, "COUNTS", self.counts)
        self.mp.setattr(daily_counts, "utc_today", lambda: self.today)
        self.mp.setattr(pipeline, "_quarantine_async", _write)

    def run(self, *ids, **kw):
        return asyncio.run(pipeline.process_raw_events(
            42, "events", [{"id": i} for i in ids], dedupe=self.window, **kw
        ))

    def total(self, day=DAY):
        """(collected, normalized, quarantined)"""
        return tuple(self.counts._pending.get((42, day), (0, 0, 0)))


@pytest.fixture()
def stage(harness):  # noqa: F811
    return _Stage(harness)


def _invalid_ocsf(stage, mode):
    stage.mp.setattr(settings, "OCSF_VALIDATION_ENABLED", True)
    stage.mp.setattr(
        pipeline.ocsf_policy, "resolve_enforcement_mode", lambda *a, **k: mode
    )
    stage.mp.setattr(pipeline.ocsf_validator, "get_registry", lambda v: None)
    stage.mp.setattr(
        pipeline.ocsf_validator, "structural_gate",
        lambda *a: types.SimpleNamespace(valid=False, in_scope=True, reason="missing_required"),
    )
    real = pipeline.build_envelope
    stage.mp.setattr(
        pipeline, "build_envelope", lambda *a, **k: {**real(*a, **k), "normalized": {}}
    )


def _engine_raising(exc):
    def _apply(*a, **k):
        raise exc

    return types.SimpleNamespace(apply=_apply)


def test_normalized_events_count_across_flushes(stage):
    stage.run("a", "b", "c")  # lote de 2: dois flushes
    assert stage.total() == (3, 3, 0)


@pytest.mark.parametrize(
    "kind", ["missing_mapping", "required_field", "map", "validate", "missing_customer_id"]
)
def test_each_quarantine_kind_counts_once(stage, kind):
    expected = {
        "missing_mapping": quarantine.ERROR_KIND_MISSING_MAPPING,
        "required_field": quarantine.ERROR_KIND_MAP,
        "map": quarantine.ERROR_KIND_MAP,
        "validate": quarantine.ERROR_KIND_VALIDATE,
        "missing_customer_id": quarantine.ERROR_KIND_MISSING_CUSTOMER_ID,
    }[kind]
    if kind == "missing_mapping":
        stage.mp.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    elif kind == "required_field":
        stage.mp.setattr(
            pipeline, "default_engine", _engine_raising(MappingRequiredFieldError("campo", "ausente"))
        )
    elif kind == "map":
        stage.mp.setattr(pipeline, "default_engine", _engine_raising(MappingError("x")))
    elif kind == "validate":
        _invalid_ocsf(stage, "quarantine")
    else:
        stage.mp.setattr(pipeline, "has_customer_id", lambda env: False)
    stage.run("a")
    assert stage.written == [expected]
    assert stage.total() == (1, 0, 1)


def test_policy_drop_is_collected_only(stage):
    _invalid_ocsf(stage, "fail_closed")
    stage.run("a", "b")
    assert stage.written == []
    assert stage.total() == (2, 0, 0)


def test_duplicates_do_not_count(stage):
    stage.run("a", "a", "b")
    stage.run("b")
    assert stage.total() == (2, 2, 0)


def test_refetched_quarantined_event_counts_once(stage):
    stage.mp.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    stage.run("a")
    stage.run("a", "b")
    assert stage.total() == (2, 0, 2)


@pytest.mark.parametrize("with_mapping", [True, False])
def test_backfill_does_not_count(stage, with_mapping):
    if not with_mapping:
        stage.mp.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    stage.run("a", "b", "c", historical=True)
    assert stage.counts._pending == {}


def test_quarantine_above_the_write_cap_is_still_exact(stage):
    stage.mp.setattr(settings, "QUARANTINE_MAX_PER_KIND_PER_RUN", 2)
    stage.mp.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    stage.run(*[f"e{i}" for i in range(7)])
    assert len(stage.written) == 2
    assert stage.total() == (7, 0, 7)


def test_group_that_fails_after_the_first_flush_ends_with_the_right_total(stage):
    """a, b saem no 1º flush; q vai à quarentena; c, d derrubam o 2º flush. Relido, o
    grupo soma o mesmo que um grupo sem falha: 4 normalizados e 1 em quarentena."""
    ok = types.SimpleNamespace(
        output={}, reduced_raw=None, consumed_paths=(), ingest_fallback_targets=()
    )

    def _apply(_version, _rules, raw, **k):
        if raw["id"] == "q":
            raise MappingError("x")
        return ok

    stage.mp.setattr(pipeline, "default_engine", types.SimpleNamespace(apply=_apply))
    real, calls = pipeline._enqueue_dispatch, []

    def _dispatch(batch, routes=None, **kw):
        calls.append(len(batch))
        if len(calls) == 2:
            raise ConnectionError("data-plane fora")
        return real(batch, routes, **kw)

    stage.mp.setattr(pipeline, "_enqueue_dispatch", _dispatch)
    with pytest.raises(ConnectionError):
        stage.run("a", "b", "q", "c", "d")
    assert stage.total() == (2, 2, 0), "só o flush liquidado vale antes do retry"
    stage.run("a", "b", "q", "c", "d")
    assert stage.total() == (5, 4, 1)


def test_utc_midnight_splits_the_days(stage):
    stage.run("a")
    stage.today = DAY + timedelta(days=1)
    stage.run("b", "c")
    assert stage.total() == (1, 1, 0)
    assert stage.total(DAY + timedelta(days=1)) == (2, 2, 0)


def test_quarantine_keeps_the_day_it_happened_when_the_group_crosses_midnight(stage):
    stage.mp.setattr(pipeline, "_load_current_mapping", lambda *a, **k: None)
    real = pipeline._resolve_message_id

    def _resolve(source, raw):
        if raw["id"] == "b":
            stage.today = DAY + timedelta(days=1)
        return real(source, raw)

    stage.mp.setattr(pipeline, "_resolve_message_id", _resolve)
    stage.run("a", "b")
    assert stage.total() == (1, 0, 1)
    assert stage.total(DAY + timedelta(days=1)) == (1, 0, 1)


# ── Gravação ─────────────────────────────────────────────────────────────────


@pytest.fixture(params=["sqlite", pytest.param("pg", marks=pytest.mark.pg)])
def db(request, tmp_path, monkeypatch):
    if request.param == "pg":
        engine, drop = _pg_database()
    else:
        engine = create_engine(
            f"sqlite:///{tmp_path}/c.db", connect_args={"check_same_thread": False, "timeout": 30}
        )
        drop = lambda: None  # noqa: E731
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(database, "SessionLocal", Session)
    with Session() as s:
        org = models.Organization(name="Org", slug="org")
        s.add(org)
        s.flush()
        s.add_all(
            models.Integration(id=i, organization_id=org.id, name=f"i{i}", platform="okta")
            for i in (1, 2)
        )
        s.commit()
    yield Session
    engine.dispose()
    drop()


def _rows(Session):
    table = models.IntegrationDailyCount
    with Session() as s:
        return {
            (r.integration_id, r.day): (r.collected, r.normalized, r.quarantined)
            for r in s.query(table)
        }


def test_flush_adds_to_the_existing_row(db):
    counts = daily_counts.DailyCounts()
    counts.add(1, DAY, normalized=5, quarantined=2, dropped=1)
    assert counts.flush() and counts.flush()  # a segunda não tem o que gravar
    counts.add(1, DAY, normalized=1)
    counts.add(2, DAY + timedelta(days=1), quarantined=3)
    assert counts.flush()
    assert _rows(db) == {(1, DAY): (9, 6, 2), (2, DAY + timedelta(days=1)): (3, 0, 3)}


def test_two_processes_add_to_the_same_row(db):
    """Dois acumuladores, cada gravação na sua conexão: nenhuma soma se perde."""

    def _process(order):
        counts = daily_counts.DailyCounts()
        for _ in range(25):
            for iid in order:
                counts.add(iid, DAY, normalized=2, quarantined=1)
            counts.flush()
        assert counts.flush()

    with ThreadPoolExecutor(2) as pool:
        for future in [pool.submit(_process, o) for o in ((1, 2), (2, 1))]:
            future.result(timeout=60)
    assert _rows(db) == {(1, DAY): (150, 100, 50), (2, DAY): (150, 100, 50)}


def test_failed_write_keeps_the_counts_and_the_day(db, monkeypatch):
    counts = daily_counts.DailyCounts()
    counts.add(1, DAY, normalized=3)
    real = daily_counts._write

    def _down(pending, ocsf):
        # Chega evento novo enquanto a gravação está falhando.
        counts.add(1, DAY, normalized=4)
        raise ConnectionError("banco fora")

    monkeypatch.setattr(daily_counts, "_write", _down)
    assert counts.flush() is False
    assert _rows(db) == {}
    monkeypatch.setattr(daily_counts, "_write", real)
    monkeypatch.setattr(daily_counts, "utc_today", lambda: DAY + timedelta(days=1))
    assert counts.flush() is True
    assert _rows(db) == {(1, DAY): (7, 7, 0)}


def test_deleted_integration_does_not_block_the_others(db):
    counts = daily_counts.DailyCounts()
    counts.add(999, DAY, normalized=1)
    counts.add(1, DAY, normalized=1)
    assert counts.flush() is True
    assert _rows(db) == {(1, DAY): (1, 1, 0)}


def test_processor_flushes_on_shutdown(db, monkeypatch):
    counts = daily_counts.DailyCounts()
    monkeypatch.setattr(daily_counts, "COUNTS", counts)

    async def _cycle(iid, stream, events, partition, ids=None, historical=False):
        counts.add(iid, DAY, normalized=len(events))
        return True

    _, stop = _install(monkeypatch, [{_TP(0): [_rec(1, iid=1), _rec(2, iid=1)]}], cycle=_cycle)
    monkeypatch.setattr(daily_counts, "run_flusher", lambda: asyncio.Event().wait())
    asyncio.run(proc.run_raw_processor(stop_event=stop))
    assert _rows(db) == {(1, DAY): (2, 2, 0)}


def test_flusher_writes_while_running(db, monkeypatch):
    counts = daily_counts.DailyCounts()
    counts.add(1, DAY, normalized=1)
    monkeypatch.setattr(daily_counts, "COUNTS", counts)
    monkeypatch.setattr(daily_counts, "FLUSH_INTERVAL_S", 0.01)

    async def _main():
        task = asyncio.create_task(daily_counts.run_flusher())
        for _ in range(500):
            await asyncio.sleep(0.01)
            if _rows(db):
                break
        task.cancel()

    asyncio.run(_main())
    assert _rows(db) == {(1, DAY): (1, 1, 0)}


# ── Retenção ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("configured, kept", [(120, 120), (200, 200), (5, 90)])
def test_prune_all_applies_the_retention_with_a_90_day_floor(db, monkeypatch, configured, kept):
    monkeypatch.setattr(settings, "INTEGRATION_DAILY_COUNTS_RETENTION_DAYS", configured)
    monkeypatch.setattr(retention_tasks, "utc_today", lambda: DAY)
    old, limit = DAY - timedelta(days=kept + 1), DAY - timedelta(days=kept)
    with db() as s:
        s.add_all(
            models.IntegrationDailyCount(
                integration_id=1, day=d, collected=1, normalized=1, quarantined=0,
                updated_at=datetime(2026, 12, 21),
            )
            for d in (old, limit, DAY)
        )
        s.commit()
    assert retention_tasks.prune_all.run()["integration_daily_counts"] == {"deleted": 1}
    assert {d for _, d in _rows(db)} == {limit, DAY}


# ── Veredito OCSF ────────────────────────────────────────────────────────────


def _ocsf(stage, day=DAY):
    return {r: n for (i, d, r), n in stage.counts._pending_ocsf.items() if (i, d) == (42, day)}


@pytest.mark.parametrize("mode", ["tag_and_pass", "quarantine", "fail_closed"])
def test_invalid_ocsf_is_counted_in_every_mode(stage, mode):
    _invalid_ocsf(stage, mode)
    stage.run("a", "b", "c")
    assert _ocsf(stage) == {"missing_required": 3}
    # Só tag_and_pass entrega; nos três modos a medida é a mesma.
    assert stage.total() == {
        "tag_and_pass": (3, 3, 0), "quarantine": (3, 0, 3), "fail_closed": (3, 0, 0)
    }[mode]


def test_valid_events_are_the_denominator_and_kill_switch_measures_nothing(stage):
    _invalid_ocsf(stage, "tag_and_pass")
    stage.mp.setattr(
        pipeline.ocsf_validator, "structural_gate",
        lambda *a: types.SimpleNamespace(valid=True, in_scope=True, reason="ok"),
    )
    stage.run("a", "b")
    assert _ocsf(stage) == {"ok": 2}
    stage.mp.setattr(settings, "OCSF_VALIDATION_ENABLED", False)
    stage.run("c")
    assert _ocsf(stage) == {"ok": 2}


def test_ocsf_verdicts_accumulate_survive_failure_and_expire(db, monkeypatch):
    def _ocsf_rows():
        with db() as s:
            t = models.IntegrationOcsfDailyCount
            return {(r.integration_id, r.day, r.reason): r.events for r in s.query(t).all()}

    counts = daily_counts.DailyCounts()
    counts.add_ocsf(1, DAY, {"ok": 5, "bad_time": 2})
    assert counts.flush()
    counts.add_ocsf(1, DAY, {"ok": 1})
    counts.add_ocsf(999, DAY, {"ok": 1})  # integração apagada não trava as outras
    real = daily_counts._write

    def _down(*a):
        raise ConnectionError("banco fora")

    monkeypatch.setattr(daily_counts, "_write", _down)
    assert counts.flush() is False
    monkeypatch.setattr(daily_counts, "_write", real)
    assert counts.flush()
    assert _ocsf_rows() == {(1, DAY, "ok"): 6, (1, DAY, "bad_time"): 2}

    monkeypatch.setattr(settings, "INTEGRATION_DAILY_COUNTS_RETENTION_DAYS", 90)
    monkeypatch.setattr(retention_tasks, "utc_today", lambda: DAY + timedelta(days=91))
    assert retention_tasks.prune_all.run()["integration_daily_counts"] == {"deleted": 2}
    assert _ocsf_rows() == {}
