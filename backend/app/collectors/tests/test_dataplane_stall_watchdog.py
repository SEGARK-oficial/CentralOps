"""Watchdog de laço travado do data-plane (processor e dispatcher).

Incidente de 2026-12: uma regex com backtracking segurou o GIL e o raw processor
ficou horas vivo sem consumir. O healthcheck marcou ``unhealthy``, mas no compose
isso não reinicia ninguém. O watchdog tem de funcionar exatamente nesse caso:
laço parado E GIL preso."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from backend.app.collectors.dataplane import stall_watchdog


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(stall_watchdog, "_disabled", False)
    yield
    stall_watchdog.disarm()


def test_effective_timeout_never_below_four_ticks() -> None:
    assert stall_watchdog.effective_timeout(300, 15) == 300
    assert stall_watchdog.effective_timeout(10, 15) == 60
    assert stall_watchdog.effective_timeout(0, 15) == 0
    assert stall_watchdog.effective_timeout(-1, 15) == 0


def test_arm_calls_faulthandler_with_exit(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        stall_watchdog.faulthandler,
        "dump_traceback_later",
        lambda timeout, **kw: calls.append((timeout, kw)),
    )
    assert stall_watchdog.arm(300, 15) is True
    assert calls and calls[0][0] == 300 and calls[0][1]["exit"] is True


def test_zero_disables(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        stall_watchdog.faulthandler, "dump_traceback_later", lambda *a, **k: calls.append(a)
    )
    assert stall_watchdog.arm(0, 15) is False
    assert calls == []


def test_unusable_stderr_disables_instead_of_raising(monkeypatch) -> None:
    def boom(*a, **k):
        raise ValueError("file has no fileno")

    monkeypatch.setattr(stall_watchdog.faulthandler, "dump_traceback_later", boom)
    assert stall_watchdog.arm(300, 15) is False
    assert stall_watchdog.arm(300, 15) is False  # não tenta de novo a cada volta


def test_settings_default_is_on() -> None:
    from backend.app.core.config import settings

    assert settings.DATAPLANE_STALL_WATCHDOG_SECONDS >= 60


def test_kills_process_whose_loop_is_stuck_holding_the_gil() -> None:
    """Prova de ponta a ponta, num processo filho: com o prazo armado e a thread
    principal presa numa regex com backtracking (GIL preso, como no incidente),
    o processo grava o stack e sai com código 1 em vez de ficar vivo para sempre."""
    child = textwrap.dedent(
        f"""
        import re, sys
        import {stall_watchdog.__name__} as w
        assert w.arm(1, 0.1)                       # efetivo: 1 s
        print("armed", flush=True)
        re.match(r"^/(?:[^/\\0]+/?)+$", "/" + "a" * 60 + "//x")   # horas
        print("NUNCA", flush=True)
        """
    )
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    proc = subprocess.run(
        [sys.executable, "-c", child], capture_output=True, text=True, timeout=60, env=env
    )
    assert proc.returncode == 1, proc.stderr[-2000:]
    assert "armed" in proc.stdout and "NUNCA" not in proc.stdout
    assert "Timeout" in proc.stderr and "most recent call first" in proc.stderr
