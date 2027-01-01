"""Tabelas locais residentes: quem carrega, quando renova e o que serve enquanto isso.

Uma carga por chave, em tarefa própria. Quem precisa da tabela espera pouco por ela, e
nunca por um servidor de feed:

* tabela com VERSÃO (do cliente, base GeoIP) recarrega quando a versão muda, e o lote
  espera essa carga, que é local e curta: servir a versão anterior a quem acabou de
  publicar esconderia a publicação;
* FEED vale por tempo. Vencido, segue sendo servido enquanto o novo baixa;
* carga que falha mantém a última tabela boa até um teto de idade, e a próxima
  tentativa espera cada vez mais: um servidor fora do ar não é consultado a cada lote.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Awaitable, Callable, Hashable, Optional, Set

from .contract import LookupTable

logger = logging.getLogger(__name__)

__all__ = ["Served", "TableError", "TableRequest", "TableStore"]

#: Teto entre duas tentativas de uma carga que vem falhando.
_RETRY_MAX_S = 1800.0
#: Entrada que ninguém pede há tanto tempo sai (fonte removida, organização parada).
_IDLE_S = 24 * 3600.0


class TableError(RuntimeError):
    """A tabela não está disponível. ``reason`` é de vocabulário fechado."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class TableRequest:
    #: O lugar da tabela: organização, enricher, tabela e fonte.
    key: Hashable
    #: De onde o conteúdo vem (fonte, config, credencial). Mudou, o que está na memória
    #: é de outra origem e não serve nem como último recurso.
    identity: Hashable
    #: ``None`` = não há versão a comparar; vale por ``ttl_s``.
    version: Optional[Hashable]
    ttl_s: float
    max_stale_s: float
    #: Quanto esperar pela carga. ``None`` = até ela terminar.
    wait_s: Optional[float]
    retry_s: float
    load: Callable[[], Awaitable[LookupTable]]


@dataclass(frozen=True, slots=True)
class Served:
    #: ``None`` = não há o que servir, e ``error`` diz por quê.
    table: Optional[LookupTable]
    #: Com ``table``: a última tentativa falhou e a tabela é a anterior.
    error: Optional[Exception]
    #: Muda a cada tentativa de carga terminada: é o que separa notícia de repetição.
    attempt: int
    age_s: float
    load_s: float


class _Entry:
    __slots__ = (
        "identity", "table", "version", "loaded_at", "outdated_at", "load_s", "task",
        "wait_until", "attempt", "error", "error_version", "failures", "retry_at", "used_at",
    )

    def __init__(self, identity: Hashable) -> None:
        self.identity = identity
        self.table: Optional[LookupTable] = None
        self.version: Optional[Hashable] = None
        self.loaded_at = 0.0
        self.outdated_at: Optional[float] = None
        self.load_s = 0.0
        self.task: Optional["asyncio.Task[None]"] = None
        self.wait_until: Optional[float] = None
        self.attempt = 0
        self.error: Optional[Exception] = None
        self.error_version: Optional[Hashable] = None
        self.failures = 0
        self.retry_at = 0.0
        self.used_at = 0.0

    def current(self, req: TableRequest, now: float) -> bool:
        if self.table is None or self.version != req.version:
            return False
        return req.version is not None or now - self.loaded_at < req.ttl_s

    def usable(self, req: TableRequest, now: float) -> bool:
        """Vencida ou desatualizada, mas ainda melhor do que nenhuma?"""
        if self.table is None:
            return False
        if req.version is None:
            return now - self.loaded_at < req.max_stale_s
        return self.outdated_at is None or now - self.outdated_at < req.max_stale_s


class TableStore:
    """LRU de tabelas, limitado por BYTES."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.entries: "OrderedDict[Hashable, _Entry]" = OrderedDict()
        self._clock = clock
        self._attempts = itertools.count(1)
        #: Cargas de entradas já substituídas também precisam ser canceladas no fim.
        self._tasks: Set["asyncio.Task[None]"] = set()

    @property
    def bytes(self) -> int:
        return sum(e.table.approx_bytes for e in self.entries.values() if e.table is not None)

    async def get(
        self, req: TableRequest, *, max_table_bytes: int, lru_bytes: int
    ) -> Served:
        """A tabela pedida, a anterior se a nova falhou, ou o motivo de não haver uma."""
        now = self._clock()
        entry = self.entries.get(req.key)
        if entry is None or entry.identity != req.identity:
            entry = self.entries[req.key] = _Entry(req.identity)
        self.entries.move_to_end(req.key)
        entry.used_at = now

        if entry.current(req, now):
            # Inclusive depois de a versão quebrada ser desfeita: voltou ao que servia.
            entry.outdated_at = entry.error = None
        else:
            if entry.table is not None and entry.outdated_at is None:
                entry.outdated_at = now
            # Versão nova merece tentativa já: quem corrigiu a tabela não espera a
            # punição da versão quebrada.
            if entry.task is None and (now >= entry.retry_at or entry.error_version != req.version):
                self._start(entry, req, max_table_bytes, lru_bytes)
            if entry.task is not None and not (req.version is None and entry.usable(req, now)):
                # O prazo é da carga, não de cada lote que chega durante ela.
                left = None if entry.wait_until is None else max(entry.wait_until - now, 0.0)
                await asyncio.wait({entry.task}, timeout=left)
                now = self._clock()

        usable = entry.usable(req, now)
        error = entry.error
        if not usable and error is None:
            error = TableError("loading", "a carga da tabela ainda não terminou")
        return Served(
            table=entry.table if usable else None, error=error, attempt=entry.attempt,
            age_s=now - entry.loaded_at, load_s=entry.load_s,
        )

    def _start(
        self, entry: _Entry, req: TableRequest, max_table_bytes: int, lru_bytes: int
    ) -> None:
        # Só a primeira carga é esperada: repetir a espera a cada nova tentativa de um
        # servidor fora do ar atrasaria todas as organizações do processo.
        wait = req.wait_s if entry.failures == 0 or req.wait_s is None else 0.0
        entry.wait_until = None if wait is None else self._clock() + wait
        task = asyncio.get_running_loop().create_task(
            self._load(entry, req, max_table_bytes, lru_bytes)
        )
        entry.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _load(
        self, entry: _Entry, req: TableRequest, max_table_bytes: int, lru_bytes: int
    ) -> None:
        from ...core.config import settings

        started = self._clock()
        try:
            async with asyncio.timeout(float(settings.ENRICH_TABLE_LOAD_TIMEOUT_S)):
                table = await req.load()
            if table.approx_bytes > max_table_bytes:
                # Fail-LOUD: descobrir o teto por falta de memória é o modo de falha
                # que este número existe para evitar.
                raise TableError(
                    "table_too_big",
                    f"a tabela ocuparia {table.approx_bytes / 2**20:.0f} MB "
                    f"({table.entry_count} linhas) e o limite é "
                    f"{max_table_bytes / 2**20:.0f} MB. Reduza a tabela ou aumente "
                    "ENRICH_MAX_TABLE_BYTES",
                )
        except Exception as exc:  # noqa: BLE001 — a causa vai para quem pediu a tabela
            logger.warning(
                "enrich: falha ao carregar a tabela: %s", exc or type(exc).__name__,
                extra={"event": "enrich.load_failed"}, exc_info=exc,
            )
            # Sem o traceback: ele prenderia na memória as linhas lidas até a falha.
            exc.__cause__ = exc.__context__ = None
            entry.error = exc.with_traceback(None)
            entry.error_version = req.version
            entry.failures += 1
            pause = min(req.retry_s * 2 ** min(entry.failures - 1, 16), _RETRY_MAX_S)
            entry.retry_at = self._clock() + pause
        else:
            entry.table, entry.version = table, req.version
            entry.loaded_at, entry.outdated_at = self._clock(), None
            entry.error, entry.failures, entry.retry_at = None, 0, 0.0
            self._evict(entry, lru_bytes)
        finally:
            entry.load_s = self._clock() - started
            entry.attempt = next(self._attempts)
            entry.task = None

    def _evict(self, loaded: _Entry, lru_bytes: int) -> None:
        now = self._clock()
        for key in [k for k, e in self.entries.items() if now - e.used_at > _IDLE_S]:
            del self.entries[key]
        total = self.bytes
        for key, entry in list(self.entries.items()):
            if total <= lru_bytes:
                return
            # A recém-carregada fica: descartá-la aqui a recarregaria no lote seguinte.
            if entry is loaded or entry.table is None or entry.task is not None:
                continue
            total -= entry.table.approx_bytes
            del self.entries[key]
            logger.warning(
                "enrich: memória de tabelas cheia (%.0f MB): descartando a menos usada. "
                "Se repetir, aumente ENRICH_LRU_BYTES",
                lru_bytes / 2**20, extra={"event": "enrich.table_evicted"},
            )

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.entries.clear()
