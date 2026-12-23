"""``GET /api/integrations/daily-counts`` — eventos por integração num dia UTC.

Registrado ANTES do router de integrations: ``/{integration_id}`` casaria com
``daily-counts`` e responderia 422. Quem grava é ``collectors/daily_counts.py``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..core import auth as app_auth
from ..core import tenant
from ..core.errors import ApiError
from ..db import database, models

router = APIRouter(prefix="/integrations", tags=["integration-daily-counts"])

#: Folga depois da meia-noite UTC para os processors gravarem o que acumularam.
_CLOSE_GRACE = timedelta(minutes=5)

#: Agregadores (Sophos Partner/Organization) não têm stream próprio: nunca passam
#: pelo processor, então não há zero a informar — quem é medido são as filhas.
_AGGREGATOR_KINDS = ("partner", "organization")


class IntegrationDailyCountItem(BaseModel):
    integration_id: int
    organization_id: int
    collected: int = Field(
        description="normalized + quarantined + descartados por política OCSF. "
        "Evento deduplicado e backfill não contam."
    )
    normalized: int = Field(
        description="Entregues ao roteamento. Drop de rota, supressão e amostragem "
        "não reduzem este número."
    )
    quarantined: int = Field(
        description="Enviados à quarentena, inclusive os acima do teto de escrita."
    )


class IntegrationDailyCountsResponse(BaseModel):
    day: date
    closed: bool = Field(
        description="True a partir de 00:05 UTC do dia seguinte. Até lá o dia ainda cresce."
    )
    counted_from: Optional[date] = Field(
        description="Primeiro dia UTC contado desde o começo, na instalação inteira. "
        "Null enquanto nada foi contado."
    )
    items: List[IntegrationDailyCountItem]
    total: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_day(raw: str, today: date) -> date:
    try:
        # ``fromisoformat`` sozinho aceita "20261221" e "2026-W52-1".
        day = datetime.strptime(raw, "%Y-%m-%d").date()
        if day.isoformat() != raw:
            raise ValueError(raw)
    except ValueError:
        raise ApiError(
            "integration.daily_counts_invalid_day",
            422,
            messages={
                "pt": "Dia inválido: use AAAA-MM-DD.",
                "en": "Invalid day: use YYYY-MM-DD.",
                "es": "Día inválido: use AAAA-MM-DD.",
            },
        ) from None
    if day > today:
        raise ApiError(
            "integration.daily_counts_future_day",
            422,
            messages={
                "pt": "O dia pedido ainda não começou (UTC).",
                "en": "The requested day has not started yet (UTC).",
                "es": "El día solicitado aún no ha comenzado (UTC).",
            },
        )
    return day


@router.get(
    "/daily-counts",
    response_model=IntegrationDailyCountsResponse,
    summary="Eventos coletados, normalizados e em quarentena por integração num dia UTC",
)
def get_integration_daily_counts(
    day: str = Query(description="Dia UTC do processamento, AAAA-MM-DD.", examples=["2026-12-21"]),
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(
        app_auth.require_permission(app_auth.Permission.INTEGRATION_READ)
    ),
) -> IntegrationDailyCountsResponse:
    """Volume do dia por integração visível ao usuário.

    Zero é medida: integração ativa que não recebeu nada aparece com zeros quando o
    dia foi contado por inteiro (``day >= counted_from``). O que não foi medido fica
    fora de ``items`` — ausência não significa zero.
    """
    now = _utc_now()
    wanted = _parse_day(day, now.date())
    day_end = datetime.combine(wanted + timedelta(days=1), datetime.min.time())

    count = models.IntegrationDailyCount
    integration = models.Integration
    # O menor dia da tabela é o do deploy, contado só em parte: daí o + 1.
    first = db.scalar(select(func.min(count.day)))
    counted_from = first + timedelta(days=1) if first is not None else None

    listed = count.integration_id.is_not(None)
    if counted_from is not None and wanted >= counted_from:
        listed = or_(
            listed,
            and_(
                integration.is_active.is_(True),
                integration.kind.not_in(_AGGREGATOR_KINDS),
                integration.created_at < day_end,
            ),
        )
    query = (
        select(
            integration.id,
            integration.organization_id,
            func.coalesce(count.collected, 0),
            func.coalesce(count.normalized, 0),
            func.coalesce(count.quarantined, 0),
        )
        .outerjoin(count, and_(count.integration_id == integration.id, count.day == wanted))
        .where(listed)
        .order_by(integration.id)
    )
    org_ids = tenant.accessible_org_ids(current_user, db)
    if org_ids is not None:
        query = query.where(integration.organization_id.in_(org_ids))

    items = [
        IntegrationDailyCountItem(
            integration_id=row[0],
            organization_id=row[1],
            collected=row[2],
            normalized=row[3],
            quarantined=row[4],
        )
        for row in db.execute(query)
    ]
    return IntegrationDailyCountsResponse(
        day=wanted,
        closed=now >= day_end + _CLOSE_GRACE,
        counted_from=counted_from,
        items=items,
        total=len(items),
    )
