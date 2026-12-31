"""Agentes de borda na tela (``/api/agents``): cadastro, código de registro e revogação.

Mesmo escopo das fontes syslog: admin, na subárvore de organizações dele. O token do
agente nunca aparece aqui; o código de registro aparece uma vez, na resposta que o gera.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..api.schemas import StrictUpdateModel
from ..core import auth as app_auth
from ..core import tenant
from ..core.datetime_utils import UtcDateTime
from ..db import database, models
from ..services import edge_agent_origins, edge_agents
from ..syslog.agent import load_routes
from .syslog_sources import _err, _load_push_integration, _validate_streams

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["agents"])


# ── schemas ────────────────────────────────────────────────────────────────

class AgentCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    organization_id: int
    default_integration_id: Optional[int] = None
    default_stream: Optional[str] = Field(None, max_length=63)


class AgentUpdate(StrictUpdateModel):
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    default_integration_id: Optional[int] = None  # null = descarta origem sem fonte
    default_stream: Optional[str] = Field(None, max_length=63)


class AgentRead(BaseModel):
    id: int
    organization_id: int
    organization_name: str
    name: str
    default_integration_id: Optional[int]
    default_integration_name: Optional[str]
    default_stream: Optional[str]
    state: str  # pending | online | silent | revoked
    enroll_expires_at: Optional[UtcDateTime]
    enrolled_at: Optional[UtcDateTime]
    revoked_at: Optional[UtcDateTime]
    last_seen_at: Optional[UtcDateTime]
    last_event_at: Optional[UtcDateTime]
    version: Optional[str]
    hostname: Optional[str]
    os_name: Optional[str]
    arch: Optional[str]
    remote_ip: Optional[str]
    started_at: Optional[UtcDateTime]
    events_per_min: Optional[int]
    queue_bytes: Optional[int]
    queue_capacity_bytes: Optional[int]
    oldest_batch_age_s: Optional[int]
    dropped_events: Optional[int]
    last_drop_at: Optional[UtcDateTime]
    source_count: int
    created_at: UtcDateTime


class UnknownSourceRead(BaseModel):
    peer: str
    transport: str
    events: int
    last_seen_at: UtcDateTime


class AgentDetail(AgentRead):
    unknown_sources: List[UnknownSourceRead]


class EnrollCode(BaseModel):
    enroll_code: str
    enroll_expires_at: UtcDateTime


class AgentCreated(EnrollCode):
    agent: AgentRead


# ── helpers ────────────────────────────────────────────────────────────────

def _fields(
    agent: models.EdgeAgent, organization_name: str, integration_name: Optional[str], source_count: int, now: datetime,
) -> dict[str, Any]:
    state = edge_agents.state_of(agent, now)
    live_code = state == "pending" and agent.enroll_expires_at is not None and agent.enroll_expires_at > now
    return dict(
        id=agent.id, organization_id=agent.organization_id, organization_name=organization_name, name=agent.name,
        default_integration_id=agent.default_integration_id, default_integration_name=integration_name,
        # Integração excluída zera o vínculo e deixa o stream para trás.
        default_stream=agent.default_stream if agent.default_integration_id is not None else None,
        state=state, enroll_expires_at=agent.enroll_expires_at if live_code else None,
        enrolled_at=agent.enrolled_at, revoked_at=agent.revoked_at,
        last_seen_at=agent.last_seen_at, last_event_at=agent.last_event_at,
        version=agent.version, hostname=agent.hostname, os_name=agent.os_name or agent.os, arch=agent.arch,
        remote_ip=agent.remote_ip, started_at=agent.started_at,
        events_per_min=agent.events_per_min, queue_bytes=agent.queue_bytes,
        queue_capacity_bytes=agent.queue_capacity_bytes, oldest_batch_age_s=agent.oldest_batch_age_s,
        dropped_events=edge_agents.dropped_events(agent), last_drop_at=agent.last_drop_at,
        source_count=source_count, created_at=agent.created_at,
    )


def _rows(db: Session, agent_id: Optional[int] = None, organization_id: Optional[int] = None) -> List[Any]:
    counts = (
        db.query(models.SyslogSource.agent_id.label("agent_id"), func.count().label("total"))
        .filter(models.SyslogSource.agent_id.isnot(None))
        .group_by(models.SyslogSource.agent_id)
        .subquery()
    )
    q = (
        db.query(models.EdgeAgent, models.Organization.name, models.Integration.name, func.coalesce(counts.c.total, 0))
        .join(models.Organization, models.Organization.id == models.EdgeAgent.organization_id)
        .outerjoin(models.Integration, models.Integration.id == models.EdgeAgent.default_integration_id)
        .outerjoin(counts, counts.c.agent_id == models.EdgeAgent.id)
    )
    if agent_id is not None:
        q = q.filter(models.EdgeAgent.id == agent_id)
    if organization_id is not None:
        q = q.filter(models.EdgeAgent.organization_id == organization_id)
    return q.order_by(models.EdgeAgent.id.asc()).all()


def _read(db: Session, agent_id: int) -> AgentRead:
    ((agent, org_name, integ_name, sources),) = _rows(db, agent_id=agent_id)
    return AgentRead(**_fields(agent, org_name, integ_name, sources, edge_agents.utcnow()))


def _get_visible(db: Session, agent_id: int, user: models.AppUser) -> models.EdgeAgent:
    agent = db.get(models.EdgeAgent, agent_id)
    if agent is None:
        raise _err("agents.not_found", 404, "agente não encontrado", "agent not found", "agente no encontrado")
    tenant.require_subtree_access(user, agent.organization_id, db)
    return agent


def _validate_name(raw: str) -> str:
    name = raw.strip()
    if not name:
        raise _err("agents.invalid_name", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "informe o nome do agente", "agent name is required", "informe el nombre del agente")
    return name


def _set_default(
    db: Session, agent: models.EdgeAgent, integration_id: Optional[int], stream: Optional[str], user: models.AppUser,
) -> None:
    """Integração e stream padrão andam juntos: um sem o outro não diz para onde vai."""
    stream = (stream or "").strip() or None
    if (integration_id is None) != (stream is None):
        raise _err("agents.incomplete_default", status.HTTP_422_UNPROCESSABLE_ENTITY,
                   "informe a integração padrão e o stream dela, ou nenhum dos dois",
                   "set both the default integration and its stream, or neither",
                   "informe la integración predeterminada y su stream, o ninguno de los dos")
    if integration_id is not None:
        integ = _load_push_integration(db, integration_id, user)
        if integ.organization_id != agent.organization_id:
            raise _err("agents.integration_other_organization", status.HTTP_422_UNPROCESSABLE_ENTITY,
                       "o agente e a integração são de organizações diferentes",
                       "the agent and the integration belong to different organizations",
                       "el agente y la integración son de organizaciones diferentes")
        _validate_streams(integ.platform, str(stream), None)
    agent.default_integration_id = integration_id
    agent.default_stream = stream


def _log(event: str, text: str, agent: models.EdgeAgent, user: models.AppUser) -> None:
    logger.info(
        "agente de borda %s %s pelo usuário %s", agent.id, text, user.id,
        extra={"event": event, "agent_id": int(agent.id), "organization_id": int(agent.organization_id)},
    )


# ── rotas ──────────────────────────────────────────────────────────────────

@router.get("", response_model=List[AgentRead])
def list_agents(
    organization_id: Optional[int] = Query(None),
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> List[AgentRead]:
    now = edge_agents.utcnow()
    return [
        AgentRead(**_fields(agent, org_name, integ_name, sources, now))
        for agent, org_name, integ_name, sources in _rows(db, organization_id=organization_id)
        if tenant.can_access_subtree(user, agent.organization_id, db)
    ]


@router.post("", response_model=AgentCreated, status_code=status.HTTP_201_CREATED)
def create_agent(
    payload: AgentCreate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> AgentCreated:
    # Escopo antes da busca: o 404 não pode revelar quais organizações existem.
    tenant.require_subtree_access(user, payload.organization_id, db)
    org = db.get(models.Organization, payload.organization_id)
    if org is None:
        raise _err("organization.not_found", 404,
                   "Organização não encontrada.", "Organization not found.", "Organización no encontrada.")
    if not org.is_active:
        raise _err("organization.inactive", status.HTTP_409_CONFLICT,
                   "A organização está inativa.", "Organization is inactive.", "La organización está inactiva.")
    agent = models.EdgeAgent(organization_id=org.id, name=_validate_name(payload.name))
    _set_default(db, agent, payload.default_integration_id, payload.default_stream, user)
    db.add(agent)
    db.flush()
    code = edge_agents.issue_code(agent, edge_agents.utcnow())
    expires_at = agent.enroll_expires_at
    db.commit()
    _log("edge_agent.created", "criado", agent, user)
    return AgentCreated(agent=_read(db, agent.id), enroll_code=code, enroll_expires_at=expires_at)


@router.get("/{agent_id}", response_model=AgentDetail)
def get_agent(
    agent_id: int,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> AgentDetail:
    agent = _get_visible(db, agent_id, user)
    routes = load_routes(db, agent.id)
    unknown = [
        UnknownSourceRead(
            peer=o.peer, transport=o.transport, events=o.events, last_seen_at=datetime.fromtimestamp(o.last_seen, timezone.utc),
        )
        for o in edge_agent_origins.recent(agent.id)
        # A origem que já ganhou fonte (ou integração padrão) deixou de ser desconhecida.
        if routes.resolve(o.peer, o.transport) is None
    ]
    return AgentDetail(**_read(db, agent.id).model_dump(), unknown_sources=unknown)


@router.patch("/{agent_id}", response_model=AgentRead)
def update_agent(
    agent_id: int,
    payload: AgentUpdate,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> AgentRead:
    agent = _get_visible(db, agent_id, user)
    fields = payload.model_dump(exclude_unset=True)
    if fields.get("name") is not None:
        agent.name = _validate_name(fields["name"])
    if fields.keys() & {"default_integration_id", "default_stream"}:
        integration_id = fields.get("default_integration_id", agent.default_integration_id)
        # Tirar a integração leva o stream junto, sem exigir que o cliente mande os dois.
        stream = fields.get("default_stream", agent.default_stream if integration_id is not None else None)
        _set_default(db, agent, integration_id, stream, user)
    db.commit()
    return _read(db, agent.id)


@router.post("/{agent_id}/enroll-code", response_model=EnrollCode)
def new_enroll_code(
    agent_id: int,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> EnrollCode:
    """Código novo, para instalar, reinstalar ou reativar. O token em uso e a revogação
    só mudam quando o código é usado."""
    agent = _get_visible(db, agent_id, user)
    code = edge_agents.issue_code(agent, edge_agents.utcnow())
    expires_at = agent.enroll_expires_at
    db.commit()
    _log("edge_agent.code_issued", "com código de registro novo, gerado", agent, user)
    return EnrollCode(enroll_code=code, enroll_expires_at=expires_at)


@router.post("/{agent_id}/revoke", response_model=AgentRead)
def revoke_agent(
    agent_id: int,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> AgentRead:
    agent = _get_visible(db, agent_id, user)
    edge_agents.revoke(db, agent, edge_agents.utcnow())
    _log("edge_agent.revoked", "revogado", agent, user)
    return _read(db, agent.id)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_agent(
    agent_id: int,
    user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> None:
    _get_visible(db, agent_id, user)
    # A trava segura uma fonte sendo criada agora para este agente: a exclusão em
    # cascata a levaria junto sem ninguém ver.
    agent = db.query(models.EdgeAgent).filter(models.EdgeAgent.id == agent_id).with_for_update().one()
    sources = db.query(models.SyslogSource).filter(models.SyslogSource.agent_id == agent_id).count()
    if sources:
        raise _err("agents.has_sources", status.HTTP_409_CONFLICT,
                   "ainda há {n} fonte(s) ligada(s) a este agente; mova ou exclua antes",
                   "{n} source(s) are still linked to this agent; move or delete them first",
                   "aún hay {n} fuente(s) vinculada(s) a este agente; muévalas o elimínelas antes", n=sources)
    _log("edge_agent.deleted", "excluído", agent, user)
    db.delete(agent)
    db.commit()
    edge_agent_origins.forget(agent_id)
    return None
