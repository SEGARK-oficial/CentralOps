"""Watchdog de laço travado dos processos do data-plane (processor e dispatcher).

O healthcheck por arquivo de heartbeat DETECTA o laço de eventos parado, mas no
Docker Compose ``unhealthy`` não reinicia ninguém: ``restart: unless-stopped`` só
age quando o processo morre. Em 2026-12 um raw processor ficou horas vivo, com um
núcleo a 100% e sem consumir, até alguém religar à mão — uma regex com
backtracking segurava o GIL, então nem log nem SIGTERM funcionavam.

``faulthandler.dump_traceback_later`` roda numa thread C que NÃO precisa do GIL:
se o laço não rearmar o prazo, ela escreve o stack de todas as threads no stderr
e encerra o processo com ``_exit(1)``. O orquestrador religa, e o stack fica no
log para dizer onde travou.

Quem rearma é a tarefa de heartbeat do próprio laço (a mesma que toca o arquivo
do healthcheck), então trabalho lento que CEDE o laço — destino devagar, banco
devagar em ``to_thread`` — nunca dispara o watchdog. Só dispara laço que não gira.

A saída é abrupta de propósito: o offset do lote em voo não foi commitado, ele é
relido no religamento e o dedupe absorve a repetição.
"""

from __future__ import annotations

import faulthandler
import logging
import sys

logger = logging.getLogger(__name__)

_disabled = False


def effective_timeout(seconds: float, tick_seconds: float) -> float:
    """Prazo de fato: nunca menor que 4 voltas da tarefa que rearma, para um
    soluço de agendamento não derrubar um processo saudável. ``<= 0`` desliga."""
    if seconds <= 0:
        return 0.0
    return max(float(seconds), 4.0 * max(1.0, float(tick_seconds)))


def arm(seconds: float, tick_seconds: float = 1.0) -> bool:
    """(Re)arma o prazo. Chamar de novo substitui o prazo anterior. Devolve
    False quando está desligado ou o stderr não serve para o dump."""
    global _disabled
    timeout = effective_timeout(seconds, tick_seconds)
    if timeout <= 0 or _disabled:
        return False
    try:
        faulthandler.dump_traceback_later(timeout, exit=True, file=sys.stderr)
    except Exception as exc:  # stderr sem fileno (captura de teste, por exemplo)
        _disabled = True
        logger.warning("data-plane: watchdog de laço travado indisponível (%s)", exc)
        return False
    return True


def disarm() -> None:
    """Cancela o prazo — obrigatório antes do drain gracioso, que pode durar
    mais que o prazo com a tarefa de heartbeat já cancelada."""
    try:
        faulthandler.cancel_dump_traceback_later()
    except Exception:  # pragma: no cover — nunca atrapalha o shutdown
        pass
