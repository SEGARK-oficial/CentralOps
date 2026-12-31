"""Roteamento do lote de um agente de borda (``POST /api/ingest/agent/events``).

O agente manda a linha crua; aqui ela passa pela MESMA tabela de fontes, pelo mesmo
classificador e pelo mesmo parser do receptor direto (:mod:`.server`). O que muda é de
onde sai a tabela (só as fontes daquele agente) e o que acontece com origem sem fonte: a
integração padrão do agente, se houver.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Counter as CounterType, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..collectors.classify import compile_classifier
from ..core.config import settings
from ..db import models
from .server import SourceMatch, SourceTable, classify_line, read_source_table, stamp_event

logger = logging.getLogger(__name__)

TRANSPORTS = ("udp", "tcp", "tls")
#: O relógio do agente vale dentro desta janela. O evento pode ter esperado dias na
#: fila dele; fora disto é relógio errado.
_MAX_FUTURE = timedelta(minutes=5)
_MAX_PAST = timedelta(days=30)

#: ``(integração, stream, plataforma)``.
RouteKey = Tuple[int, str, str]


# ── tabela de rotas ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class AgentRoutes:
    """Para onde vai cada origem de UM agente."""

    sources: SourceTable
    default: Optional[SourceMatch] = None

    def resolve(self, peer: str, transport: str) -> Optional[SourceMatch]:
        # Porta 0: a de escuta é do agente, e fonte de agente não a usa.
        return self.sources.resolve(peer, 0, transport) or self.default


def load_routes(db: Session, agent_id: int) -> AgentRoutes:
    default = None
    found = (
        db.query(models.EdgeAgent, models.Integration)
        .join(models.Integration, models.Integration.id == models.EdgeAgent.default_integration_id)
        .filter(
            models.EdgeAgent.id == agent_id, models.Integration.is_active.is_(True),
            models.Integration.organization_id == models.EdgeAgent.organization_id,
        )
        .first()
    )
    if found is not None and found[0].default_stream:
        agent, integ = found
        default = SourceMatch(
            source_id=0, integration_id=int(integ.id), organization_id=int(integ.organization_id),
            platform=str(integ.platform), classifier=compile_classifier({}, default_stream=agent.default_stream),
            name="",
        )
    return AgentRoutes(read_source_table(db, agent_id), default)


_cache: Dict[int, Tuple[float, AgentRoutes]] = {}
_cache_lock = threading.Lock()


def cached_routes(db: Session, agent_id: int) -> AgentRoutes:
    """Recarrega no mesmo ritmo do receptor (``SYSLOG_SOURCE_REFRESH_S``): mudança na
    tela leva esse tempo para valer."""
    ttl = float(settings.SYSLOG_SOURCE_REFRESH_S)
    now = time.monotonic()
    hit = _cache.get(agent_id)
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    routes = load_routes(db, agent_id)
    with _cache_lock:
        for key in [k for k, (at, _) in _cache.items() if now - at >= ttl]:
            del _cache[key]
        _cache[agent_id] = (now, routes)
    return routes


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


# ── lote ───────────────────────────────────────────────────────────────────

@dataclass
class RoutedGroup:
    events: List[Dict[str, Any]] = field(default_factory=list)
    ids: List[str] = field(default_factory=list)


@dataclass
class RoutedBatch:
    groups: Dict[RouteKey, RoutedGroup] = field(default_factory=dict)
    parse_errors: int = 0
    type_errors: int = 0
    oversized: int = 0
    unclassified: int = 0
    #: Eventos por origem sem fonte nem integração padrão.
    unknown: CounterType[Tuple[str, str]] = field(default_factory=Counter)
    by_source: CounterType[int] = field(default_factory=Counter)
    error_detail: Optional[str] = None

    @property
    def unknown_source(self) -> int:
        return sum(self.unknown.values())

    @property
    def rejected(self) -> int:
        return self.parse_errors + self.type_errors + self.oversized + self.unclassified + self.unknown_source

    def note(self, position: int, reason: str) -> None:
        if self.error_detail is None:
            self.error_detail = f"linha {position + 1}: {reason}"


def event_id(agent_id: int, batch_id: str, position: int) -> str:
    """Id de deduplicação. Sai só da posição da linha no corpo, e não de para onde ela
    vai: mudar uma fonte entre duas tentativas não pode mudar o id das outras linhas."""
    return hashlib.sha256(json.dumps(["agent", agent_id, batch_id, position]).encode("utf-8")).hexdigest()


def _origin(meta: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    transport = meta.get("transport")
    if transport not in TRANSPORTS or not isinstance(meta.get("peer"), str):
        return None
    try:
        ip = ipaddress.ip_address(meta["peer"])
    except ValueError:
        return None
    if ip.version == 6:
        # Sem a zona (``%eth0``), que é texto livre do remetente.
        ip = ip.ipv4_mapped or ipaddress.IPv6Address(int(ip))
    return str(ip), transport


def _received_at(raw: Any, now: datetime) -> Optional[datetime]:
    """O instante do agente, se for plausível."""
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
        if moment.tzinfo is None or not now - _MAX_PAST <= moment <= now + _MAX_FUTURE:
            return None
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def route_batch(
    text: str, *, agent_id: int, batch_id: str, routes: AgentRoutes,
    registry_has: Callable[[str, str], bool], max_event_bytes: int, now: Optional[datetime] = None,
) -> RoutedBatch:
    """Um lote NDJSON → eventos prontos para o tópico raw, por ``(integração, stream)``.

    Nenhuma linha derruba o lote: uma que falhasse sempre seguraria a fila do agente
    para sempre, porque ele reenvia o mesmo lote."""
    batch = RoutedBatch()
    server_now = now or datetime.now(timezone.utc)
    known: Dict[Tuple[str, str], bool] = {}

    def has(platform: str, stream: str) -> bool:
        key = (platform, stream)
        if key not in known:
            known[key] = registry_has(platform, stream)
        return known[key]

    # Só "\n": ``splitlines`` corta também em U+2028, válido dentro de uma string JSON.
    for position, line in enumerate(text.split("\n")):
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except (ValueError, RecursionError):
            batch.parse_errors += 1
            batch.note(position, "JSON inválido")
            continue
        meta = doc.get("_agent") if isinstance(doc, dict) else None
        message = doc.get("message") if isinstance(doc, dict) else None
        origin = _origin(meta) if isinstance(meta, dict) else None
        if origin is None or not isinstance(message, str) or not message.strip():
            batch.type_errors += 1
            batch.note(position, "faltam message, _agent.peer (IP) ou _agent.transport (udp, tcp ou tls)")
            continue
        raw = message.encode("utf-8", "replace")
        if len(raw) > max_event_bytes:
            batch.oversized += 1
            batch.note(position, f"evento de {len(raw)} bytes acima do teto por evento ({max_event_bytes})")
            continue
        peer, transport = origin
        match = routes.resolve(peer, transport)
        if match is None:
            batch.unknown[origin] += 1
            continue
        received = _received_at(meta.get("received_at"), server_now)
        try:
            event, stream = classify_line(raw, match, has, now=received or server_now)
        except Exception as exc:  # noqa: BLE001 — ver a docstring
            batch.parse_errors += 1
            batch.note(position, f"linha ilegível ({type(exc).__name__})")
            continue
        if stream is None:
            batch.unclassified += 1
            continue
        rid = event_id(agent_id, batch_id, position)
        stamp_event(
            event, stream, transport=transport, peer=peer, rid=rid, agent_id=agent_id,
            received_at=received.isoformat(timespec="milliseconds").replace("+00:00", "Z") if received else None,
        )
        group = batch.groups.setdefault((match.integration_id, stream, match.platform), RoutedGroup())
        group.events.append(event)
        group.ids.append(rid)
        if match.source_id:
            batch.by_source[match.source_id] += 1
    return batch
