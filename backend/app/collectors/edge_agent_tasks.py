"""Medida periódica dos agentes de borda, a partir do banco.

Só agente registrado e não revogado: antes do primeiro contato não há silêncio a
alarmar, e depois da revogação o silêncio é o esperado.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from celery import shared_task

from .metrics import EDGE_AGENT_CHECKED, EDGE_AGENT_LAST_DROP, EDGE_AGENT_LAST_SEEN

logger = logging.getLogger(__name__)


def _epoch(moment: datetime) -> float:
    return moment.replace(tzinfo=timezone.utc).timestamp()


@shared_task(bind=True, queue="maintenance", name="collectors.edge_agent_sample_health")
def sample_edge_agent_health(self: Any) -> dict[str, int]:
    """Publica o último contato e a última perda de cada agente."""
    from ..db import database, models

    with database.SessionLocal() as db:
        rows = (
            db.query(models.EdgeAgent.id, models.EdgeAgent.last_seen_at, models.EdgeAgent.last_drop_at)
            .filter(models.EdgeAgent.enrolled_at.isnot(None), models.EdgeAgent.revoked_at.is_(None))
            .all()
        )
    now = time.time()
    for agent_id, last_seen_at, last_drop_at in rows:
        labels = {"agent_id": str(agent_id)}
        if last_seen_at is not None:
            EDGE_AGENT_LAST_SEEN.labels(**labels).set(_epoch(last_seen_at))
        if last_drop_at is not None:
            EDGE_AGENT_LAST_DROP.labels(**labels).set(_epoch(last_drop_at))
        EDGE_AGENT_CHECKED.labels(**labels).set(now)
    return {"agents": len(rows)}
