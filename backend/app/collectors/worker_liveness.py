"""Liveness do worker Celery por HEARTBEAT em arquivo — sem subir outro processo.

O healthcheck dos workers era ``celery -A app.collectors.celery_app inspect ping
-d <nó>@$(hostname)``. Ele prova o que interessa (o CONSUMER responde, não só o
processo existe), mas cobra caro por isso: cada sondagem sobe um interpretador
Python novo, importa a aplicação inteira e abre conexão com o broker. Medido
numa instalação de produção: 2,1 a 4,0 s de CPU e ~100 MB por sondagem, por
container, a cada 60 s. Num host já sem folga de memória a sondagem passa do
prazo, o Docker mata só o ``sh -c`` e o ``celery inspect`` fica órfão (o publish
do pidbox no kombu tenta para sempre), empilhando processos que pioram a
pressão que os fez atrasar. O sinal de saúde virou parte da causa da doença.

A prova equivalente e gratuita já existe dentro do worker: o passo ``Heart`` do
consumer emite ``worker-heartbeat`` a cada ~2 s pelo timer do hub — o MESMO laço
de eventos que consome a fila. Ele dispara o signal ``heartbeat_sent``; aqui o
receptor só atualiza o mtime de um arquivo. O healthcheck do container passa a
ser um ``stat`` (ver ``compose/docker-compose.yml``).

O que o arquivo prova, e o que não prova:

* Consumer morto com ``Unrecoverable error`` dentro de um processo vivo (o modo
  de falha que motivou o healthcheck, ago/2026): a exceção sai do laço do hub,
  os timers param de disparar, o arquivo envelhece → ``unhealthy``.
* Broker inalcançável: o blueprint do consumer reinicia e o ``Heart`` fica
  parado enquanto a reconexão não fecha → ``unhealthy`` (igual ao ping).
* Laço do hub travado (deadlock, parada longa): idem.
* NÃO prova que o worker consegue PUBLICAR no broker; o ping também não provava
  entrega de task, só resposta no canal de controle.

O ``Heart`` só liga o signal se houver receptor no momento em que é construído
(``celery/worker/heartbeat.py``), por isso ``install()`` roda no import de
``celery_app`` — antes de qualquer consumer existir. ``--without-heartbeat``
desligaria esta prova: não use nos workers.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

#: Arquivo cujo mtime o healthcheck do container lê. ``/tmp`` é gravável mesmo
#: com o usuário não-root da imagem.
HEARTBEAT_FILE = os.environ.get("WORKER_HEARTBEAT_FILE", "/tmp/worker-heartbeat")

#: Intervalo mínimo entre gravações. O ``Heart`` bate a cada ~2 s; regravar a
#: cada batida seria I/O à toa — o healthcheck tolera dezenas de segundos.
_MIN_WRITE_INTERVAL_S = 10.0

_last_write = 0.0
_installed = False


def touch(*, force: bool = False, now: float | None = None) -> bool:
    """Atualiza o heartbeat (best-effort). Devolve ``True`` se gravou.

    NUNCA levanta: o receptor roda dentro do laço do hub, e um ``/tmp`` cheio ou
    somente-leitura não pode derrubar o consumer que ele existe para vigiar.
    """
    global _last_write
    current = time.monotonic() if now is None else now
    if not force and (current - _last_write) < _MIN_WRITE_INTERVAL_S:
        return False
    try:
        with open(HEARTBEAT_FILE, "w") as fh:
            fh.write(str(int(time.time())))
    except Exception:  # pragma: no cover — probe é best-effort
        logger.debug("worker: falha ao gravar heartbeat", exc_info=True)
        return False
    _last_write = current
    return True


def _on_heartbeat_sent(sender: Any = None, **_kwargs: Any) -> None:
    touch()


def install() -> bool:
    """Liga o receptor ao ``heartbeat_sent``. Idempotente."""
    global _installed
    if _installed:
        return True
    try:
        from celery.signals import heartbeat_sent

        # weak=False: a função é de módulo e vive o processo inteiro; uma
        # referência fraca não traria nada além do risco de sumir.
        heartbeat_sent.connect(_on_heartbeat_sent, weak=False)
    except Exception:  # pragma: no cover — guard de import em runtime
        logger.warning("Não foi possível registrar o heartbeat de liveness do worker")
        return False
    _installed = True
    return True
