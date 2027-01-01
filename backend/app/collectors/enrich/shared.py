"""Estado do enriquecimento que vale mais que um lote (ADR-LOCAL-0002).

O ``EnrichRuntime`` nasce e morre com o ciclo, e no ``processor`` um ciclo é um
punhado de eventos. Tudo que só compensa quando é reaproveitado mora aqui: o
cliente do L2, o L1, as tabelas carregadas e as consultas que ainda não voltaram.

Um por laço de eventos: as conexões e os ``Future`` do asyncio pertencem ao laço em
que nasceram. Quem é dono do laço cria, publica em ``ACTIVE`` e fecha no
desligamento (hoje, ``dataplane.processor``). Sem ``ACTIVE``, cada runtime tem o seu
e o fecha no fim do ciclo.

NUNCA guarda credencial em claro: só o ciphertext passa por aqui, e quem decifra é
o enricher, na hora de chamar.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter
from contextvars import ContextVar
from typing import Any, Coroutine, Dict, Hashable, Optional, Set, Tuple

from .cache import EnrichCache
from .tables import TableStore

logger = logging.getLogger(__name__)

__all__ = ["ACTIVE", "SharedState"]

#: Estado do processo corrente. ``None`` = cada runtime usa o próprio.
ACTIVE: "ContextVar[Optional[SharedState]]" = ContextVar("enrich_shared", default=None)

#: Consultas simultâneas de UMA fonte. Um provedor pendurado não pode ocupar o teto
#: do processo inteiro e calar as outras organizações.
_MAX_PER_SCOPE = 4


class SharedState:
    def __init__(self, *, private: bool = False, max_tasks: Optional[int] = None) -> None:
        #: ``True`` ⇒ pertence a UM runtime, que o fecha no fim do ciclo.
        self.private = private
        self.cache: Optional[EnrichCache] = None
        self.cache_version: Optional[str] = None
        #: chave do cache → resposta que já está a caminho neste processo.
        self.inflight: Dict[str, "asyncio.Future[Any]"] = {}
        self._tasks: Set["asyncio.Task[Any]"] = set()
        self._per_scope: "Counter[Hashable]" = Counter()
        self._max_tasks = max_tasks
        self.tables = TableStore()
        self._news: Dict[Hashable, Tuple[Any, float]] = {}

    def start(
        self, scope: Hashable, coro: Coroutine[Any, Any, Any]
    ) -> Optional["asyncio.Task[Any]"]:
        """Inicia ``coro`` em segundo plano, ou a descarta (``None``) se já houver
        consultas demais sem terminar: fila sem teto só adia a falta de memória."""
        limit = self._max_tasks
        if limit is None:
            from ...core.config import settings

            limit = int(settings.ENRICH_REMOTE_LATE_MAX_TASKS)
        if len(self._tasks) >= limit or self._per_scope[scope] >= _MAX_PER_SCOPE:
            coro.close()
            return None
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        self._per_scope[scope] += 1

        def _done(t: "asyncio.Task[Any]") -> None:
            self._tasks.discard(t)
            self._per_scope[scope] -= 1
            if not self._per_scope[scope]:
                del self._per_scope[scope]
            if not t.cancelled() and t.exception() is not None:
                logger.error("enrich: tarefa em segundo plano falhou", exc_info=t.exception())

        task.add_done_callback(_done)
        return task

    def is_news(self, key: Hashable, token: Any = None, *, every_s: float) -> bool:
        """``token`` mudou desde o último registro de ``key``, ou ele já ficou velho.

        Estado que se repete a cada lote ("em quarentena", "sem L2") empurraria para
        fora do anel do log de atividade justamente o que o explica."""
        now = time.monotonic()
        last = self._news.get(key)
        if last is not None and last[0] == token and now - last[1] < every_s:
            return False
        if len(self._news) > 4096:
            self._news.clear()
        self._news[key] = (token, now)
        return True

    async def aclose(self) -> None:
        """Cancela o que ainda corre e fecha o cliente do L2. Não levanta."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.tables.aclose()
        cache, self.cache, self.cache_version = self.cache, None, None
        if cache is not None:
            await cache.aclose()
