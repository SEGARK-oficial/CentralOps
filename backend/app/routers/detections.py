"""Detections router — alertas de detecção de 1ª classe.

Superfície de leitura/triagem dos ``Detection`` (org-scoped fail-closed): listar,
contar, detalhar e mudar status (open→ack→closed), um a um ou em lote. Substitui
o alerta best-effort syslog como registro consultável. Leitura exige autenticação
(escopada por org); mudar status exige ``QUERY_RUN`` (triagem é função de
operator+).

Contrato de tempo: todo instante sai em ISO-8601 COM fuso (``Z``) — o banco é
naive-UTC e um ``new Date()`` no navegador leria a forma sem fuso como hora local.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api.bulk import BULK_MAX_IDS, BulkItemError, dedupe, item_error
from ..core import auth as app_auth
from ..core import tenant
from ..core.auth import Permission, require_permission
from ..core.datetime_utils import UtcDateTime, to_utc_iso
from ..core.errors import ApiError
from ..db import database, models, repository

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/detections", tags=["detections"])

DetectionStatus = Literal["open", "ack", "closed"]
DetectionSort = Literal[
    "-last_seen", "last_seen", "-severity", "severity", "-created_at", "created_at"
]

_NOT_FOUND_MESSAGES = {
    "pt": "Detecção não encontrada.",
    "en": "Detection not found.",
    "es": "Detección no encontrada.",
}


class DetectionRead(BaseModel):
    id: int
    organization_id: int
    #: Nome da organização dona (``None`` só se a org sumiu entre a leitura e o join).
    organization_name: Optional[str] = None
    source: str
    source_query_id: Optional[int] = None
    integration_id: Optional[int] = None
    dialect: Optional[str] = None
    rule_id: Optional[str] = None
    rule_name: Optional[str] = None
    severity_id: int
    status: str
    dedup_key: str
    count: int
    suppression_window_seconds: int
    #: Instantes em ISO-8601 UTC com ``Z`` (ex.: ``2026-12-09T13:00:00Z``).
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    search_result_id: Optional[int] = None
    ocsf_ref: Optional[str] = None
    created_at: Optional[str] = None


class DetectionStatusUpdate(BaseModel):
    status: DetectionStatus


class DetectionStatusCounts(BaseModel):
    open: int = 0
    ack: int = 0
    closed: int = 0


class DetectionCountsResponse(BaseModel):
    #: Soma de todos os status sob os mesmos filtros da lista (sem o de status).
    total: int
    by_status: DetectionStatusCounts
    generated_at: UtcDateTime


class DetectionBulkStatusRequest(BaseModel):
    ids: List[int] = Field(..., min_length=1, max_length=BULK_MAX_IDS)
    status: DetectionStatus


class DetectionBulkStatusResponse(BaseModel):
    #: Ids únicos considerados.
    processed: int
    #: Mudaram de status (cada um emitiu o evento de transição).
    updated: int
    #: Já estavam no status pedido — nada mudou, nenhum evento.
    unchanged: int
    errors: List[BulkItemError]


def _iso(value: Optional[datetime]) -> Optional[str]:
    return to_utc_iso(value) if value is not None else None


def _to_read(d: models.Detection, organization_name: Optional[str] = None) -> DetectionRead:
    return DetectionRead(
        id=d.id,
        organization_id=d.organization_id,
        organization_name=organization_name,
        source=d.source,
        source_query_id=d.source_query_id,
        integration_id=d.integration_id,
        dialect=d.dialect,
        rule_id=d.rule_id,
        rule_name=d.rule_name,
        severity_id=d.severity_id,
        status=d.status,
        dedup_key=d.dedup_key,
        count=d.count or 0,
        suppression_window_seconds=d.suppression_window_seconds or 0,
        first_seen=_iso(d.first_seen),
        last_seen=_iso(d.last_seen),
        search_result_id=d.search_result_id,
        ocsf_ref=d.ocsf_ref,
        created_at=_iso(d.created_at),
    )


def _org_names(db: Session, org_ids: set[int]) -> Dict[int, str]:
    if not org_ids:
        return {}
    rows = db.execute(
        select(models.Organization.id, models.Organization.name).where(
            models.Organization.id.in_(org_ids)
        )
    ).all()
    return {int(i): name for i, name in rows}


def _read_many(db: Session, rows: List[models.Detection]) -> List[DetectionRead]:
    names = _org_names(db, {d.organization_id for d in rows})
    return [_to_read(d, names.get(d.organization_id)) for d in rows]


def _not_found() -> ApiError:
    return ApiError("detection.not_found", 404, messages=_NOT_FOUND_MESSAGES)


def _resolve_filters(
    db: Session,
    current_user: models.AppUser,
    *,
    organization_id: Optional[int],
    severity_id: Optional[List[int]],
    min_severity_id: Optional[int],
    source: Optional[List[str]],
    q: Optional[str],
) -> tuple[Optional[set[int]], dict]:
    """Escopo + filtros comuns a lista e contagem.

    Org fora do escopo do chamador responde 404 — o mesmo que uma org que não
    existe, para o filtro não virar oráculo de existência de tenant."""
    org_ids = tenant.accessible_org_ids(current_user, db)  # None=global, set()=nenhuma
    if organization_id is not None and org_ids is not None and organization_id not in org_ids:
        raise ApiError(
            "detection.organization_not_found",
            404,
            messages={
                "pt": "Organização não encontrada.",
                "en": "Organization not found.",
                "es": "Organización no encontrada.",
            },
        )
    filters = dict(
        organization_id=organization_id,
        severity_ids=severity_id,
        min_severity_id=min_severity_id,
        sources=source,
        q=(q or "").strip() or None,
    )
    return org_ids, filters


def _transition(
    db: Session,
    detection: models.Detection,
    previous_status: str,
    actor: models.AppUser,
) -> None:
    """Emite o evento de transição de UMA detecção já gravada.

    Best-effort e atrás de flag: a triagem no banco é a verdade; o evento é a
    notificação a quem abriu caso lá fora. Chamado só quando o status MUDOU."""
    from ..collectors.detection_events import emit_status_event

    emit_status_event(
        db,
        detection,
        previous_status=previous_status,
        actor_user_id=getattr(actor, "id", None),
    )


# Rotas estáticas (``/counts``, ``/bulk/...``) ANTES de ``/{detection_id}``.


@router.get("", response_model=List[DetectionRead])
def list_detections(
    status_filter: Optional[DetectionStatus] = None,
    organization_id: Optional[int] = None,
    severity_id: Optional[List[int]] = Query(None, description="Uma ou mais severidades OCSF (repita o parâmetro)."),
    min_severity_id: Optional[int] = Query(None, ge=0, le=6, description="Severidade mínima (0..6); 99/Other fica de fora."),
    source: Optional[List[str]] = Query(None, description="scheduled_query | live_query | correlation | inflight (repita o parâmetro)."),
    q: Optional[str] = Query(None, max_length=200, description="Busca no nome (ou id) da regra."),
    sort: DetectionSort = "-last_seen",
    offset: int = Query(0, ge=0),
    limit: int = 100,
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(app_auth.require_authenticated_user),
) -> List[DetectionRead]:
    """Lista os alertas visíveis ao chamador (org-scoped), paginada por
    ``offset``/``limit`` (``limit`` 1..500). O total da página vem de
    ``GET /detections/counts`` com os mesmos filtros."""
    org_ids, filters = _resolve_filters(
        db,
        current_user,
        organization_id=organization_id,
        severity_id=severity_id,
        min_severity_id=min_severity_id,
        source=source,
        q=q,
    )
    repo = repository.DetectionRepository(db)
    rows = repo.list_filtered(
        org_ids,
        status=status_filter,
        sort=sort,
        offset=offset,
        limit=min(max(limit, 1), 500),
        **filters,
    )
    return _read_many(db, rows)


@router.get("/counts", response_model=DetectionCountsResponse)
def count_detections(
    organization_id: Optional[int] = None,
    severity_id: Optional[List[int]] = Query(None),
    min_severity_id: Optional[int] = Query(None, ge=0, le=6),
    source: Optional[List[str]] = Query(None),
    q: Optional[str] = Query(None, max_length=200),
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(app_auth.require_authenticated_user),
) -> DetectionCountsResponse:
    """Totais por status com o MESMO predicado da lista (sem o filtro de status).

    É a fonte das abas/KPIs: ``by_status.open`` é exatamente quantas linhas a
    lista devolve com ``status_filter=open`` e os mesmos filtros."""
    org_ids, filters = _resolve_filters(
        db,
        current_user,
        organization_id=organization_id,
        severity_id=severity_id,
        min_severity_id=min_severity_id,
        source=source,
        q=q,
    )
    counts = repository.DetectionRepository(db).count_by_status(org_ids, **filters)
    by_status = DetectionStatusCounts(
        open=counts.get("open", 0),
        ack=counts.get("ack", 0),
        closed=counts.get("closed", 0),
    )
    return DetectionCountsResponse(
        total=sum(counts.values()),
        by_status=by_status,
        generated_at=datetime.utcnow(),
    )


@router.post("/bulk/status", response_model=DetectionBulkStatusResponse)
def bulk_update_detection_status(
    payload: DetectionBulkStatusRequest,
    db: Session = Depends(database.get_session),
    # Mesma permissão do PATCH unitário (triagem = operator+).
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_RUN)),
) -> DetectionBulkStatusResponse:
    """Muda o status de até 500 detecções de uma vez.

    - id inexistente ou de outro tenant → ``errors[{code: "not_found"}]``;
    - já no status pedido → ``unchanged`` (nada grava, nenhum evento);
    - as mudanças são gravadas num ÚNICO commit; depois dele, cada item que
      mudou emite o evento de transição (o mesmo do PATCH unitário).
    """
    ids = dedupe(payload.ids)
    org_ids = tenant.accessible_org_ids(current_user, db)
    repo = repository.DetectionRepository(db)
    found = repo.get_many(ids, org_ids)

    errors: List[BulkItemError] = []
    changed: list[tuple[models.Detection, str]] = []
    unchanged = 0
    now = datetime.utcnow()
    for det_id in ids:
        det = found.get(det_id)
        if det is None:
            errors.append(item_error(det_id, "not_found", _NOT_FOUND_MESSAGES))
            continue
        if det.status == payload.status:
            unchanged += 1
            continue
        changed.append((det, det.status))
        det.status = payload.status
        det.updated_at = now

    if changed:
        db.commit()
        for det, previous in changed:
            db.refresh(det)
            _transition(db, det, previous, current_user)

    logger.info(
        "detections.bulk_status status=%s processed=%d updated=%d unchanged=%d errors=%d by=%s",
        payload.status, len(ids), len(changed), unchanged, len(errors),
        getattr(current_user, "username", None),
    )
    return DetectionBulkStatusResponse(
        processed=len(ids),
        updated=len(changed),
        unchanged=unchanged,
        errors=errors,
    )


@router.get("/{detection_id}", response_model=DetectionRead)
def get_detection(
    detection_id: int,
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(app_auth.require_authenticated_user),
) -> DetectionRead:
    repo = repository.DetectionRepository(db)
    org_ids = tenant.accessible_org_ids(current_user, db)
    d = repo.get(detection_id, organization_ids=org_ids)
    if d is None:
        raise _not_found()
    return _read_many(db, [d])[0]


@router.patch("/{detection_id}", response_model=DetectionRead)
def update_detection_status(
    detection_id: int,
    payload: DetectionStatusUpdate,
    db: Session = Depends(database.get_session),
    # Triagem de alerta = função de operator+ (mesma trilha do live-query).
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_RUN)),
) -> DetectionRead:
    repo = repository.DetectionRepository(db)
    org_ids = tenant.accessible_org_ids(current_user, db)
    d = repo.get(detection_id, organization_ids=org_ids)
    if d is None:
        raise _not_found()
    previous_status = d.status
    updated = repo.set_status(d, payload.status)
    if previous_status != updated.status:
        _transition(db, updated, previous_status, current_user)
    return _read_many(db, [updated])[0]
