"""Task de manutenção que varre os buckets antigos do observability_store."""

from __future__ import annotations

import importlib
import os
from unittest.mock import patch

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import pytest

from backend.app.collectors import celery_app as celery_app_module
from backend.app.collectors import observability_housekeeping as housekeeping
from backend.app.collectors import observability_store as obs

TASK_NAME = "collectors.observability_sweep_stale_buckets"


def test_task_is_declared_like_its_maintenance_neighbours() -> None:
    task = housekeeping.sweep_observability_buckets
    assert task.name == TASK_NAME
    assert task.queue == "maintenance"
    # O worker só registra a task se o módulo estiver na lista de includes.
    assert any(
        module.endswith(".observability_housekeeping")
        for module in celery_app_module._MODULES_WITH_TASKS
    )


def test_task_returns_the_sweep_stats() -> None:
    stats = {
        "scans": 3, "keys": 2, "hashes": 2,
        "fields_examined": 40, "fields_deleted": 30, "completed": 1,
    }
    with patch.object(obs, "sweep_stale_buckets", return_value=stats) as sweep:
        result = housekeeping.sweep_observability_buckets.run()
    assert result == stats
    sweep.assert_called_once_with()


def test_task_never_raises() -> None:
    with patch.object(obs, "sweep_stale_buckets", side_effect=RuntimeError("boom")):
        assert housekeeping.sweep_observability_buckets.run() == {"error": 1}


def test_task_is_scheduled_hourly_on_the_maintenance_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from celery.schedules import crontab

    # ``beat_schedule`` reconcilia as entries dinâmicas (banco + RedBeat) como
    # efeito colateral do import — neutralizado aqui: o teste só quer o dict.
    scheduler = importlib.import_module("backend.app.collectors.scheduler")
    monkeypatch.setattr(scheduler, "sync_all_active_integrations", lambda: None)
    previous = celery_app_module.celery_app.conf.beat_schedule
    try:
        beat_schedule = importlib.import_module("backend.app.collectors.beat_schedule")
        entries = beat_schedule._static_entries()
    finally:
        celery_app_module.celery_app.conf.beat_schedule = previous

    entry = entries["observability-sweep-stale-buckets"]
    assert entry["task"] == TASK_NAME
    assert entry["options"]["queue"] == "maintenance"
    # Horária, com ``expires`` menor que o intervalo: uma execução atrasada é
    # descartada em vez de empilhar atrás da seguinte.
    assert isinstance(entry["schedule"], crontab)
    assert entry["schedule"].hour == set(range(24))
    assert len(entry["schedule"].minute) == 1
    assert 0 < entry["options"]["expires"] < 3600
