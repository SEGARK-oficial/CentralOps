"""Rotas do agente de borda: registro, eventos e sinal de vida.

Autenticam pela credencial do agente, não por sessão, e ficam fora da auditoria por
requisição (``ingest.DATA_PATH_RE``): os corpos são linha de log, código de registro e
token. O registro deixa a própria linha no log da aplicação, sem segredo.

A organização sai da linha do agente no banco. Nada no corpo a define.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..collectors import registry as collector_registry
from ..collectors.dataplane.raw import OversizedRawEventError, produce_raw_async
from ..collectors.metrics import EDGE_AGENT_EVENTS, INGEST_ACCEPTED, SYSLOG_SOURCE_EVENTS
from ..core.errors import ApiError
from ..core.rate_limiter import auth_attempt_limiter, edge_agent_rate_limiter
from ..db import database, models
from ..services import edge_agent_origins, edge_agents
from ..services.audit import get_client_ip
from ..syslog import agent as agent_routing
from . import ingest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ingest/agent", tags=["ingest"])

#: Um lote por segundo não precisa de um UPDATE por segundo só para dizer "está vivo".
_TOUCH_EVERY = timedelta(seconds=15)


# ── Schemas ────────────────────────────────────────────────────────────────
#
# ``Any`` de propósito: quem decide o que é aproveitável são as leituras tolerantes de
# ``edge_agents``. Um 422 aqui devolveria ``detail`` em lista, e o agente espera texto.

class EnrollRequest(BaseModel):
    code: Any = None
    hostname: Any = None
    version: Any = None
    os: Any = None
    arch: Any = None


class EnrollResponse(BaseModel):
    agent_id: int
    name: str
    token: str


class HeartbeatRequest(BaseModel):
    version: Any = None
    hostname: Any = None
    os: Any = None
    arch: Any = None
    os_name: Any = None
    started_at: Any = None
    received_events: Any = None
    kernel_drops: Any = None
    lost_events: Any = None
    queue_bytes: Any = None
    queue_capacity_bytes: Any = None
    oldest_batch_age_s: Any = None


class HeartbeatResponse(BaseModel):
    ok: bool = True


class AgentEventsResponse(ingest.IngestResponse):
    unknown_source: int = 0
    unclassified: int = 0


# ── Autenticação ───────────────────────────────────────────────────────────

def authenticated_agent(
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(database.get_session),
) -> models.EdgeAgent:
    token = ingest._extract_token(authorization, None)
    agent = edge_agents.find_by_token(db, token) if token else None
    if agent is None:
        raise ApiError(
            "agents.invalid_token", status.HTTP_401_UNAUTHORIZED,
            messages={
                "pt": "token do agente inválido", "en": "invalid agent token", "es": "token del agente no válido",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )
    if agent.revoked_at is not None:
        raise ApiError(
            "agents.revoked", status.HTTP_403_FORBIDDEN,
            messages={
                "pt": "agente revogado; registre-o de novo com um código novo",
                "en": "agent revoked; enroll it again with a new code",
                "es": "agente revocado; regístrelo de nuevo con un código nuevo",
            },
        )
    return agent


@dataclass(frozen=True)
class _Caller:
    """O que a rota de eventos precisa do agente depois de soltar a conexão do banco."""

    id: int
    last_seen_at: Optional[datetime]
    last_event_at: Optional[datetime]


def _admitted(
    agent: models.EdgeAgent = Depends(authenticated_agent),
    db: Session = Depends(database.get_session),
) -> _Caller:
    caller = _Caller(int(agent.id), agent.last_seen_at, agent.last_event_at)
    # A gravação espera o ack do Kafka: não segurar uma conexão do pool enquanto isso.
    db.rollback()
    retry_after = edge_agent_rate_limiter.check(caller.id)
    if retry_after is not None:
        raise ApiError(
            "agents.rate_limited", status.HTTP_429_TOO_MANY_REQUESTS,
            messages={
                "pt": "muitos envios em pouco tempo; tente de novo em {seconds} s",
                "en": "too many requests in a short time; try again in {seconds} s",
                "es": "demasiados envíos en poco tiempo; inténtelo de nuevo en {seconds} s",
            },
            params={"seconds": retry_after}, headers={"Retry-After": str(retry_after)},
        )
    return caller


# ── Registro ───────────────────────────────────────────────────────────────

def _enroll_wait(key: str) -> Optional[int]:
    try:
        return auth_attempt_limiter.retry_after(key)
    except Exception as exc:  # noqa: BLE001 — sem Redis, o código de 256 bits segue protegendo
        logger.warning("limite de tentativas de registro indisponível (%s)", type(exc).__name__)
        return None


def _enroll_failed(key: str) -> None:
    try:
        auth_attempt_limiter.register_failure(key)
    except Exception as exc:  # noqa: BLE001
        logger.warning("limite de tentativas de registro indisponível (%s)", type(exc).__name__)


@router.post("/enroll", response_model=EnrollResponse)
def enroll(payload: EnrollRequest, request: Request, db: Session = Depends(database.get_session)) -> EnrollResponse:
    """Troca o código de registro pelo token do agente. O token sai só aqui."""
    remote_ip = get_client_ip(request)
    key = f"agent-enroll:ip:{remote_ip or 'unknown'}"
    wait = _enroll_wait(key)
    if wait:
        raise ApiError(
            "agents.enroll_rate_limited", status.HTTP_429_TOO_MANY_REQUESTS,
            messages={
                "pt": "muitas tentativas de registro; tente de novo em {seconds} s",
                "en": "too many enrollment attempts; try again in {seconds} s",
                "es": "demasiados intentos de registro; inténtelo de nuevo en {seconds} s",
            },
            params={"seconds": wait}, headers={"Retry-After": str(wait)},
        )
    reported = {k: edge_agents.text_or_none(getattr(payload, k)) for k in ("version", "hostname", "os", "arch")}
    code = payload.code.strip() if isinstance(payload.code, str) else ""
    redeemed = edge_agents.redeem_code(db, code, edge_agents.utcnow(), remote_ip=remote_ip, reported=reported)
    if redeemed is None:
        _enroll_failed(key)
        logger.warning(
            "agente de borda: registro recusado de %s", remote_ip,
            extra={"event": "edge_agent.enroll_refused", "remote_ip": remote_ip},
        )
        # Uma mensagem só para inválido, vencido e usado.
        raise ApiError(
            "agents.invalid_code", status.HTTP_401_UNAUTHORIZED,
            messages={
                "pt": "código de registro inválido, vencido ou já usado; gere outro na tela do agente",
                "en": "enrollment code is invalid, expired or already used; generate another one on the agent page",
                "es": "código de registro no válido, vencido o ya usado; genere otro en la pantalla del agente",
            },
        )
    agent, token = redeemed
    logger.info(
        "agente de borda %s registrado de %s", agent.id, remote_ip,
        extra={
            "event": "edge_agent.enrolled", "agent_id": int(agent.id),
            "organization_id": int(agent.organization_id), "remote_ip": remote_ip,
        },
    )
    return EnrollResponse(agent_id=int(agent.id), name=str(agent.name), token=token)


# ── Sinal de vida ──────────────────────────────────────────────────────────

@router.post("/heartbeat", response_model=HeartbeatResponse)
def heartbeat(
    payload: HeartbeatRequest,
    request: Request,
    agent: models.EdgeAgent = Depends(authenticated_agent),
    db: Session = Depends(database.get_session),
) -> HeartbeatResponse:
    report = {
        **{k: edge_agents.text_or_none(getattr(payload, k)) for k in ("version", "hostname", "os", "os_name", "arch")},
        **{
            k: edge_agents.count_or_none(getattr(payload, k))
            for k in (
                "received_events", "kernel_drops", "lost_events",
                "queue_bytes", "queue_capacity_bytes", "oldest_batch_age_s",
            )
        },
        "started_at": edge_agents.instant_or_none(payload.started_at),
    }
    if report["version"] is None:
        raise ApiError(
            "agents.version_required", status.HTTP_422_UNPROCESSABLE_ENTITY,
            messages={
                "pt": "informe a versão do agente", "en": "agent version is required",
                "es": "informe la versión del agente",
            },
        )
    edge_agents.apply_heartbeat(agent, report, edge_agents.utcnow(), get_client_ip(request))
    db.commit()
    return HeartbeatResponse()


# ── Eventos ────────────────────────────────────────────────────────────────

def _too_large(pt: str, en: str, es: str, **params: Any) -> ApiError:
    return ApiError(
        "ingest.payload_too_large", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        messages={"pt": pt, "en": en, "es": es}, params=params,
    )


def _route(db: Session, caller: _Caller, batch_id: str, body: bytes) -> agent_routing.RoutedBatch:
    if len(body) > ingest._MAX_BODY_BYTES:
        raise _too_large(
            "lote maior que {mib} MiB; divida e reenvie", "batch larger than {mib} MiB; split it and resend",
            "lote mayor que {mib} MiB; divídalo y reenvíe", mib=ingest._MAX_BODY_BYTES // (1024 * 1024),
        )
    if body.count(b"\n") > ingest._MAX_EVENTS_PER_REQUEST:
        raise _too_large(
            "lote com mais de {n} linhas; divida e reenvie", "batch with more than {n} lines; split it and resend",
            "lote con más de {n} líneas; divídalo y reenvíe", n=ingest._MAX_EVENTS_PER_REQUEST,
        )
    routes = agent_routing.cached_routes(db, caller.id)
    db.rollback()
    return agent_routing.route_batch(
        body.decode("utf-8", "replace"), agent_id=caller.id, batch_id=batch_id, routes=routes,
        registry_has=collector_registry.has, max_event_bytes=ingest._MAX_EVENT_BYTES,
    )


async def _store(batch: agent_routing.RoutedBatch) -> int:
    """Grava cada grupo no tópico raw e só volta depois do ack de todos.

    Falhou um grupo: 503 para o lote inteiro. O agente reenvia tudo com os mesmos ids e
    o dedupe absorve o que já estava gravado."""
    accepted = 0
    for (integration_id, stream, platform), group in batch.groups.items():
        events, ids = group.events, group.ids
        stored = 0
        while events:
            try:
                stored = await produce_raw_async(integration_id, stream, events, ids=ids)
                break
            except OversizedRawEventError as exc:
                # Nada do grupo foi gravado ainda. Tira o culpado, que nunca vai caber: com
                # 413 o agente dividiria o lote até sobrar só ele e travaria a fila ali.
                keep = [i for i, event in enumerate(events) if event is not exc.event]
                if len(keep) == len(events):
                    raise
                batch.oversized += len(events) - len(keep)
                if batch.error_detail is None:
                    batch.error_detail = "evento maior que o teto do data-plane (KAFKA_MAX_REQUEST_BYTES)"
                events, ids = [events[i] for i in keep], [ids[i] for i in keep]
            except Exception as exc:  # noqa: BLE001 — qualquer falha do broker = não gravado
                logger.warning(
                    "ingest: tópico raw indisponível integration_id=%s (%s) — 503",
                    integration_id, type(exc).__name__,
                )
                raise ApiError(
                    "ingest.unavailable", status.HTTP_503_SERVICE_UNAVAILABLE,
                    messages={
                        "pt": "gravação indisponível; nada foi confirmado, reenvie o lote",
                        "en": "storage unavailable; nothing was confirmed, resend the batch",
                        "es": "grabación no disponible; nada fue confirmado, reenvíe el lote",
                    },
                    headers={"Retry-After": str(ingest._RETRY_AFTER_S)},
                ) from None
        if stored:
            INGEST_ACCEPTED.labels(vendor=platform, stream=stream).inc(stored)
        accepted += stored
    return accepted


def _after(db: Session, caller: _Caller, batch: agent_routing.RoutedBatch, accepted: int) -> None:
    """O que vem depois de gravar. Nada aqui muda a resposta: os eventos já estão salvos."""
    outcomes = {
        "accepted": accepted, "unknown_source": batch.unknown_source, "unclassified": batch.unclassified,
        "rejected": batch.parse_errors + batch.type_errors + batch.oversized,
    }
    for outcome, n in outcomes.items():
        if n:
            EDGE_AGENT_EVENTS.labels(agent_id=str(caller.id), outcome=outcome).inc(n)
    for source_id, n in batch.by_source.items():
        SYSLOG_SOURCE_EVENTS.labels(source_id=source_id).inc(n)
    edge_agent_origins.record(caller.id, batch.unknown)

    now = edge_agents.utcnow()

    def due(last: Optional[datetime]) -> bool:
        return last is None or now - last >= _TOUCH_EVERY

    values = {"last_seen_at": now} if due(caller.last_seen_at) else {}
    if accepted and due(caller.last_event_at):
        values["last_event_at"] = now
    if not values:
        return
    try:
        db.execute(
            update(models.EdgeAgent).where(models.EdgeAgent.id == caller.id).values(**values)
            .execution_options(synchronize_session=False)
        )
        db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("agente %s: último contato não gravado (%s)", caller.id, type(exc).__name__)


@router.post("/events", response_model=AgentEventsResponse)
async def agent_events(
    request: Request,
    response: Response,
    x_centralops_batch_id: Optional[str] = Header(default=None),
    caller: _Caller = Depends(_admitted),
    db: Session = Depends(database.get_session),
) -> AgentEventsResponse:
    """Lote de linhas cruas. 200/207 só depois do ack do tópico raw.

    ``X-CentralOps-Batch-Id`` é obrigatório aqui: sem ele não há id estável, e todo
    reenvio duplicaria os eventos."""
    batch_id = x_centralops_batch_id or ""
    if not ingest._BATCH_ID_RE.fullmatch(batch_id):
        raise ingest._invalid_batch_id()
    body = await ingest._read_body(request)
    # Milhares de linhas com regex: fora do event loop, que atende o resto da API.
    batch = await run_in_threadpool(_route, db, caller, batch_id, body)
    accepted = await _store(batch)
    await run_in_threadpool(_after, db, caller, batch, accepted)
    if batch.rejected:
        response.status_code = status.HTTP_207_MULTI_STATUS
    return AgentEventsResponse(
        accepted=accepted, parse_errors=batch.parse_errors, type_errors=batch.type_errors,
        oversized=batch.oversized, unknown_source=batch.unknown_source, unclassified=batch.unclassified,
        error_detail=batch.error_detail, batch_id=batch_id,
    )
