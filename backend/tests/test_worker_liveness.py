"""Liveness do worker Celery por heartbeat em arquivo.

O healthcheck dos containers de worker deixou de subir ``celery inspect ping``
(um Python inteiro por sondagem) e passou a ler a idade de um arquivo que o
próprio laço do consumer atualiza. Estes testes travam o lado de DENTRO desse
contrato; o lado do compose está em ``test_compose_liveness_guards``.
"""

from __future__ import annotations

import os

import pytest

from backend.app.collectors import celery_app as celery_module
from backend.app.collectors import worker_liveness


@pytest.fixture()
def heartbeat_file(tmp_path, monkeypatch):
    path = tmp_path / "worker-heartbeat"
    monkeypatch.setattr(worker_liveness, "HEARTBEAT_FILE", str(path))
    monkeypatch.setattr(worker_liveness, "_last_write", 0.0)
    return path


def test_touch_grava_o_arquivo(heartbeat_file) -> None:
    assert not heartbeat_file.exists()
    assert worker_liveness.touch(now=100.0) is True
    assert heartbeat_file.exists()
    assert int(heartbeat_file.read_text()) > 0


def test_touch_nao_regrava_a_cada_batida(heartbeat_file) -> None:
    """O ``Heart`` bate a cada ~2 s; regravar em toda batida seria I/O à toa."""
    assert worker_liveness.touch(now=100.0) is True
    assert worker_liveness.touch(now=102.0) is False
    assert worker_liveness.touch(now=109.9) is False
    assert worker_liveness.touch(now=110.0) is True


def test_touch_force_ignora_o_intervalo(heartbeat_file) -> None:
    assert worker_liveness.touch(now=100.0) is True
    assert worker_liveness.touch(now=100.5, force=True) is True


def test_touch_nunca_levanta(tmp_path, monkeypatch) -> None:
    """O receptor roda dentro do laço do consumer: ``/tmp`` cheio ou somente-
    leitura não pode derrubar o worker que o heartbeat existe para vigiar."""
    monkeypatch.setattr(
        worker_liveness, "HEARTBEAT_FILE", str(tmp_path / "nao-existe" / "hb")
    )
    monkeypatch.setattr(worker_liveness, "_last_write", 0.0)
    assert worker_liveness.touch(now=100.0) is False


def test_importar_o_celery_app_liga_o_receptor() -> None:
    """Sem receptor no momento em que o ``Heart`` é construído, o Celery nem
    emite o signal — e o arquivo nunca seria gravado."""
    from celery.signals import heartbeat_sent

    assert celery_module.celery_app is not None  # o import já rodou install()
    assert worker_liveness.install() is True
    assert heartbeat_sent.receivers, "nenhum receptor ligado ao heartbeat_sent"


def test_o_heart_do_celery_atualiza_o_arquivo(heartbeat_file) -> None:
    """Fim a fim com o ``Heart`` REAL: é ele quem bate no worker em produção.

    Timer e eventer são falsos; o que se prova é o caminho
    ``Heart._send → heartbeat_sent → worker_liveness → arquivo``.
    """
    from celery.worker.heartbeat import Heart

    class _Eventer:
        enabled = True

        def __init__(self) -> None:
            self.on_enabled: set = set()
            self.on_disabled: set = set()
            self.sent: list = []

        def send(self, event, **_fields):
            self.sent.append(event)

    class _Timer:
        def call_repeatedly(self, *_args, **_kwargs):
            return object()

        def cancel(self, _tref) -> None:
            return None

    eventer = _Eventer()
    heart = Heart(_Timer(), eventer)
    heart.start()  # emite worker-online pelo mesmo _send dos heartbeats

    assert "worker-online" in eventer.sent
    assert heartbeat_file.exists(), "o Heart bateu e o arquivo não foi gravado"

    mtime_antes = os.stat(heartbeat_file).st_mtime_ns
    os.utime(heartbeat_file, (1, 1))  # envelhece, como um consumer parado
    worker_liveness._last_write = 0.0
    heart._send("worker-heartbeat")
    assert os.stat(heartbeat_file).st_mtime_ns != 1_000_000_000
    assert os.stat(heartbeat_file).st_mtime_ns >= mtime_antes


def test_teto_de_memoria_por_filho_esta_configurado() -> None:
    """Reciclar só por contagem deixa um filho inchado viver por 500 tasks."""
    from backend.app.core.config import settings

    esperado = int(settings.CELERY_WORKER_MAX_MEMORY_PER_CHILD_KB) or None
    assert celery_module.celery_app.conf.worker_max_memory_per_child == esperado
    assert esperado is None or esperado >= 131072, (
        "teto abaixo de 128 MiB recicla filho saudável a cada task: o RSS de um "
        "filho inclui as páginas compartilhadas com o pai"
    )
