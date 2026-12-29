"""Contagem diária por integração: volume (``integration_daily_counts``) e veredito
da validação OCSF (``integration_ocsf_daily_counts``).

O ``StreamProcessor`` soma aqui, em memória, e o papel ``processor`` grava a cada
``FLUSH_INTERVAL_S`` e no encerramento. Nenhuma escrita por evento, e nenhuma falha
de gravação chega à coleta ou à entrega: o acumulado espera a próxima tentativa.

O que a contagem garante, e o que não:

* o dia é o do PROCESSAMENTO, em UTC, fixado quando o evento é contado;
* vários processos somam na mesma linha com incremento atômico no banco;
* processo morto sem encerramento (OOM, ``kill -9``) perde até um intervalo;
* o processamento é at-least-once: lote relido por outro processo depois de um
  rebalance conta de novo, assim como é entregue de novo.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import date, datetime, timezone
from types import MappingProxyType
from typing import Dict, List, Mapping, Tuple

from sqlalchemy import select

from ..db import database, models

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_S = 10.0
#: Linhas por statement: 6 parâmetros cada, longe do teto do SQLite (32.766).
_CHUNK = 500

_Key = Tuple[int, date]
#: (integração, dia, motivo). O motivo é o enum fechado ``validator.OCSF_REASONS``.
_OcsfKey = Tuple[int, date, str]


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


class DailyCounts:
    """Acumulador do processo. ``add`` é barato e nunca faz I/O."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Serializa gravações: a do encerramento espera a periódica em voo.
        self._flush_lock = threading.Lock()
        # (integração, dia) → [collected, normalized, quarantined]
        self._pending: Dict[_Key, List[int]] = {}
        self._pending_ocsf: Dict[_OcsfKey, int] = {}

    def add(
        self,
        integration_id: int,
        day: date,
        *,
        normalized: int = 0,
        quarantined: int = 0,
        dropped: int = 0,
    ) -> None:
        collected = normalized + quarantined + dropped
        if collected:
            self._merge({(integration_id, day): [collected, normalized, quarantined]})

    def add_ocsf(self, integration_id: int, day: date, verdicts: Mapping[str, int]) -> None:
        """Soma vereditos ``{motivo: eventos}`` (``ok`` = válido)."""
        if verdicts:
            self._merge({}, {(integration_id, day, r): n for r, n in verdicts.items()})

    def _merge(
        self, counts: Dict[_Key, List[int]], ocsf: Mapping[_OcsfKey, int] = MappingProxyType({})
    ) -> None:
        with self._lock:
            for ocsf_key, n in ocsf.items():
                self._pending_ocsf[ocsf_key] = self._pending_ocsf.get(ocsf_key, 0) + n
            for key, values in counts.items():
                row = self._pending.setdefault(key, [0, 0, 0])
                for i, value in enumerate(values):
                    row[i] += value

    def flush(self) -> bool:
        """Grava o acumulado (SÍNCRONO: chame fora do event loop). False quando a
        gravação falhou e as contagens voltaram ao acumulado."""
        with self._flush_lock:
            with self._lock:
                counts, self._pending = self._pending, {}
                ocsf, self._pending_ocsf = self._pending_ocsf, {}
            if not counts and not ocsf:
                return True
            try:
                _write(counts, ocsf)
                return True
            except Exception as exc:  # noqa: BLE001 — contagem nunca derruba o processor
                self._merge(counts, ocsf)
                logger.warning(
                    "daily_counts: gravação falhou, %d linha(s) seguem em memória: %s",
                    len(counts) + len(ocsf), type(exc).__name__,
                )
                return False


def _write(
    counts: Dict[_Key, List[int]], ocsf: Mapping[_OcsfKey, int] = MappingProxyType({})
) -> None:
    """Soma ``counts`` e ``ocsf`` nas duas tabelas, tudo numa transação."""
    with database.SessionLocal() as db:
        # Integração apagada com contagem pendente violaria a FK e travaria a
        # gravação de TODAS as outras, para sempre. A linha dela morreria no
        # CASCADE de qualquer forma.
        existing = set(
            db.scalars(
                select(models.Integration.id).where(
                    models.Integration.id.in_({k[0] for k in counts} | {k[0] for k in ocsf})
                )
            )
        )
        now = datetime.utcnow()
        table = models.IntegrationDailyCount
        # Ordenado: dois processos travam as linhas na mesma ordem, sem deadlock.
        rows = [
            {
                "integration_id": iid,
                "day": day,
                "collected": values[0],
                "normalized": values[1],
                "quarantined": values[2],
                "updated_at": now,
            }
            for (iid, day), values in sorted(counts.items())
            if iid in existing
        ]
        if db.get_bind().dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        for start in range(0, len(rows), _CHUNK):
            stmt = insert(table).values(rows[start : start + _CHUNK])
            db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["integration_id", "day"],
                    set_={
                        "collected": table.collected + stmt.excluded.collected,
                        "normalized": table.normalized + stmt.excluded.normalized,
                        "quarantined": table.quarantined + stmt.excluded.quarantined,
                        "updated_at": stmt.excluded.updated_at,
                    },
                )
            )
        ocsf_table = models.IntegrationOcsfDailyCount
        ocsf_rows = [
            {"integration_id": iid, "day": day, "reason": reason, "events": n}
            for (iid, day, reason), n in sorted(ocsf.items())
            if iid in existing
        ]
        for start in range(0, len(ocsf_rows), _CHUNK):
            stmt = insert(ocsf_table).values(ocsf_rows[start : start + _CHUNK])
            db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["integration_id", "day", "reason"],
                    set_={"events": ocsf_table.events + stmt.excluded.events},
                )
            )
        db.commit()


#: O acumulador deste processo.
COUNTS = DailyCounts()


async def run_flusher() -> None:
    """Grava a cada ``FLUSH_INTERVAL_S`` até ser cancelada. A gravação final é de
    quem encerra (``COUNTS.flush``), depois do último lote."""
    while True:
        await asyncio.sleep(FLUSH_INTERVAL_S)
        await asyncio.to_thread(COUNTS.flush)
