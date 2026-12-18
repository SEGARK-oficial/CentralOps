"""Housekeeping do ``observability_store`` — recolhe campos de bucket antigos.

Os contadores nativos vivem em hashes ``obs:{kind}:{id}:{metric}`` com um campo
por bucket. A escrita (``record_counter``) poda o que sai da janela, mas só
alcança duas janelas para trás: um hash inflado por uma versão anterior a essa
poda carrega semanas de campos que ela nunca vai nomear, e a chave não expira
enquanto a entidade estiver ativa — o TTL é deslizante.

Esta task chama ``observability_store.sweep_stale_buckets`` 1×/hora. O trabalho
por execução é limitado e retomável (o cursor fica no Redis), então a limpeza de
um legado grande se espalha por algumas execuções em vez de segurar o worker de
manutenção; com os hashes já saudáveis, a passada é barata.

Best-effort: falha aqui nunca afeta coleta, entrega nem leitura.
"""

from __future__ import annotations

import logging
from typing import Any

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(
    bind=True, queue="maintenance", name="collectors.observability_sweep_stale_buckets"
)
def sweep_observability_buckets(self: Any) -> dict[str, int]:
    """Varre os hashes de contador e apaga campos de bucket vencidos.

    Returns: os contadores de ``sweep_stale_buckets`` (``scans``, ``keys``,
    ``hashes``, ``fields_examined``, ``fields_deleted``, ``completed``), ou
    ``{"error": 1}`` se a varredura não pôde nem começar.
    """
    try:
        from . import observability_store as obs

        stats = dict(obs.sweep_stale_buckets())
    except Exception:
        # ``sweep_stale_buckets`` já não levanta; esta rede é para o que não se
        # previu (import, assinatura) — a fila de maintenance não falha por isso.
        logger.warning("observability_sweep_stale_buckets: varredura falhou", exc_info=True)
        return {"error": 1}

    if stats.get("fields_deleted"):
        logger.info(
            "observability_housekeeping: %d campo(s) de bucket antigos apagados "
            "em %d hash(es) (%d campo(s) examinados, passada completa=%s)",
            stats.get("fields_deleted", 0),
            stats.get("hashes", 0),
            stats.get("fields_examined", 0),
            bool(stats.get("completed")),
        )
    return stats
