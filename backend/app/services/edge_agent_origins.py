"""Origens que um agente de borda viu e ninguém cadastrou (Redis, 24 h).

É o que a tela mostra para o operador criar a fonte que falta. Fica no Redis porque é
estado de apoio, com prazo: perdê-lo não perde evento. Por isso também toda falha aqui
é engolida — a ingestão não depende disto.

Um conjunto ordenado guarda quando cada origem falou por último, um hash guarda quantos
eventos ela mandou desde que apareceu. Quem está fora dos 50 mais recentes sai dos dois.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Counter as CounterType, List, Optional, Tuple

from ..core.config import settings

logger = logging.getLogger(__name__)

LIMIT = 50
TTL_S = 24 * 60 * 60
#: Redis lento não pode segurar a resposta ao agente.
_TIMEOUT_S = 1.0

#: ``(peer, transporte)``.
Origin = Tuple[str, str]

_client: Any = None
_lock = threading.Lock()


@dataclass(frozen=True)
class SeenOrigin:
    peer: str
    transport: str
    events: int
    last_seen: float  # epoch


def _redis() -> Any:
    """Cliente do processo, ou ``None`` sem ``REDIS_URL`` (dev)."""
    global _client
    if _client is None and settings.REDIS_URL:
        with _lock:
            if _client is None:
                import redis as redis_sync

                _client = redis_sync.from_url(
                    settings.REDIS_URL, decode_responses=True,
                    socket_timeout=_TIMEOUT_S, socket_connect_timeout=_TIMEOUT_S,
                )
    return _client


def _keys(agent_id: int) -> Tuple[str, str]:
    base = f"edge_agent:{agent_id}:unknown"
    return f"{base}:seen", f"{base}:events"


def record(agent_id: int, counts: CounterType[Origin], now: Optional[float] = None) -> None:
    if not counts:
        return
    moment = time.time() if now is None else now
    seen, events = _keys(agent_id)
    try:
        client = _redis()
        if client is None:
            return
        pipe = client.pipeline()
        for (peer, transport), n in Counter(counts).most_common(LIMIT):
            member = f"{transport}|{peer}"
            pipe.hincrby(events, member, n)
            pipe.zadd(seen, {member: moment})
        pipe.zremrangebyscore(seen, "-inf", moment - TTL_S)
        pipe.zremrangebyrank(seen, 0, -LIMIT - 1)
        pipe.expire(seen, TTL_S)
        pipe.expire(events, TTL_S)
        pipe.zrange(seen, 0, -1)
        pipe.hkeys(events)
        kept, counted = pipe.execute()[-2:]
        gone = set(counted) - set(kept)
        if gone:
            client.hdel(events, *gone)
    except Exception as exc:  # noqa: BLE001 — apoio à tela, nunca derruba a ingestão
        logger.warning("agente %s: origem desconhecida não registrada (%s)", agent_id, type(exc).__name__)


def recent(agent_id: int, now: Optional[float] = None) -> List[SeenOrigin]:
    """As origens das últimas 24 h, da mais recente para a mais antiga."""
    moment = time.time() if now is None else now
    seen, events = _keys(agent_id)
    try:
        client = _redis()
        if client is None:
            return []
        pipe = client.pipeline()
        pipe.zrevrangebyscore(seen, "+inf", moment - TTL_S, start=0, num=LIMIT, withscores=True)
        pipe.hgetall(events)
        members, counted = pipe.execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("agente %s: origens desconhecidas indisponíveis (%s)", agent_id, type(exc).__name__)
        return []
    out = []
    for member, score in members:
        transport, _, peer = member.partition("|")
        out.append(SeenOrigin(peer, transport, int(counted.get(member, 0)), float(score)))
    return out


def forget(agent_id: int) -> None:
    try:
        client = _redis()
        if client is not None:
            client.delete(*_keys(agent_id))
    except Exception as exc:  # noqa: BLE001 — o prazo de 24 h limpa do mesmo jeito
        logger.debug("agente %s: origens não apagadas (%s)", agent_id, type(exc).__name__)
