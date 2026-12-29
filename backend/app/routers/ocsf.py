"""OCSF governance — per-org enforcement policy + compliance report.

- ``GET    /api/ocsf/policies``                — every org + its effective enforcement,
                                                  with who/when last changed it
- ``PUT    /api/ocsf/policies/{org_id}``       — set an org's enforcement mode (audited)
- ``DELETE /api/ocsf/policies/{org_id}``       — back to the global default (audited)
- ``POST   /api/ocsf/policies/bulk``           — set mode (or reset) for N orgs (audited)
- ``GET    /api/ocsf/compliance``              — per-integration checked/invalid events by
                                                  reason (N days, every mode), quarantined
                                                  count (24h), optional per-org aggregate

Admin-only (admin is always global — see rbac). Enforcement modes come from
``collectors.ocsf_policy.ENFORCEMENT_MODES``.

**Authorship.** There is no ``updated_by`` column: every change writes a domain
``AuditLog`` row (``ocsf_policy_update`` / ``ocsf_policy_reset``) carrying the
previous and new mode, and the read side derives ``updated_by``/``updated_at``
from the latest such row per org. Rows older than the audit retention fall back
to the policy row's ``updated_at`` with ``updated_by = null``.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..api.bulk import BULK_MAX_IDS, BulkItemError, dedupe, item_error
from ..collectors import ocsf_policy
from ..collectors import quarantine
from ..collectors.normalize.ocsf import validator as ocsf_validator
from ..core import auth as app_auth
from ..core.config import settings
from ..core.datetime_utils import UtcDateTime
from ..core.errors import ApiError
from ..db import database, models
from ..services.audit import AuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ocsf", tags=["ocsf"])

_MODES = sorted(ocsf_policy.ENFORCEMENT_MODES)

#: Ações de auditoria de domínio desta tela.
AUDIT_ACTION_UPDATE = "ocsf_policy_update"
AUDIT_ACTION_RESET = "ocsf_policy_reset"
_AUDIT_ACTIONS = (AUDIT_ACTION_UPDATE, AUDIT_ACTION_RESET)
#: Teto de linhas de auditoria lidas para derivar a autoria (a trilha é podada
#: pela retenção; isto só limita o pior caso).
_AUDIT_SCAN_LIMIT = 5000

_ORG_NOT_FOUND_MESSAGES = {
    "pt": "Organização não encontrada.",
    "en": "Organization not found.",
    "es": "Organización no encontrada.",
}

EnforcementMode = Literal["tag_and_pass", "quarantine", "fail_closed"]


# ── Schemas ───────────────────────────────────────────────────────────────────


class OcsfPolicyActor(BaseModel):
    user_id: Optional[int] = None
    username: Optional[str] = None
    display_name: Optional[str] = None
    email: Optional[str] = None


class OcsfPolicyRead(BaseModel):
    organization_id: int
    organization_name: Optional[str]
    enforcement_mode: str
    # True when the org has no explicit row and inherits the global default.
    is_default: bool
    #: Última alteração (explícita ou "voltar ao padrão"); ``None`` = nunca mudou.
    updated_at: Optional[UtcDateTime] = None
    #: Quem fez a última alteração, da trilha de auditoria; ``None`` = sem registro.
    updated_by: Optional[OcsfPolicyActor] = None


class OcsfPolicyUpdate(BaseModel):
    enforcement_mode: str = Field(pattern="^(tag_and_pass|quarantine|fail_closed)$")


class OcsfPolicyBulkRequest(BaseModel):
    organization_ids: List[int] = Field(..., min_length=1, max_length=BULK_MAX_IDS)
    #: ``null`` = voltar ao padrão global (remove a linha explícita).
    enforcement_mode: Optional[EnforcementMode]


class OcsfPolicyBulkResponse(BaseModel):
    processed: int
    updated: int
    unchanged: int
    errors: List[BulkItemError]
    #: Política efetiva final de cada organização encontrada, na ordem do pedido.
    items: List[OcsfPolicyRead]


class OcsfComplianceItem(BaseModel):
    integration_id: int
    integration_name: Optional[str]
    organization_id: Optional[int]
    organization_name: Optional[str] = None
    enforcement_mode: str
    #: Eventos quarentenados como OCSF-inválidos nas últimas 24 h.
    invalid_quarantined_24h: int
    #: ``true`` só quando o número acima é MEDIÇÃO: validação ligada E modo
    #: efetivo ``quarantine`` (o único que grava o inválido na quarentena). Em
    #: ``tag_and_pass`` o inválido segue em frente e em ``fail_closed`` é
    #: descartado — nos dois o 0 é "não medido neste modo", não conformidade.
    measured: bool
    #: Eventos verificados, inválidos e motivos na janela ``days``, em QUALQUER modo
    #: (``integration_ocsf_daily_counts``). ``checked=0`` é "nada verificado".
    checked: int = 0
    invalid: int = 0
    reasons: Dict[str, int] = Field(default_factory=dict)


class OcsfComplianceOrgItem(BaseModel):
    organization_id: int
    organization_name: Optional[str]
    enforcement_mode: str
    is_default: bool
    measured: bool
    integrations: int
    invalid_quarantined_24h: int
    checked: int = 0
    invalid: int = 0
    reasons: Dict[str, int] = Field(default_factory=dict)


class OcsfComplianceResponse(BaseModel):
    validation_enabled: bool
    global_default: str
    ocsf_version: str
    generated_at: UtcDateTime
    #: Janela das contagens, em horas.
    window_hours: int = 24
    #: Janela de ``checked``/``invalid``/``reasons``, em dias UTC, hoje inclusive.
    days: int = 7
    items: List[OcsfComplianceItem]
    #: Só com ``group_by=organization``: uma linha por organização (com ao menos
    #: uma integração coletora), ordenada por ``sort``.
    organizations: Optional[List[OcsfComplianceOrgItem]] = None


# ── Helpers ───────────────────────────────────────────────────────────────────


def _explicit_policies(db: Session) -> Dict[int, models.OrganizationOcsfPolicy]:
    return {
        p.organization_id: p
        for p in db.execute(select(models.OrganizationOcsfPolicy)).scalars()
    }


def _latest_changes(db: Session) -> Dict[int, tuple[datetime, OcsfPolicyActor]]:
    """``{org_id: (quando, quem)}`` da última alteração auditada por organização."""
    rows = db.execute(
        select(
            models.AuditLog.created_at,
            models.AuditLog.user_id,
            models.AuditLog.username,
            models.AuditLog.detail,
        )
        .where(models.AuditLog.action.in_(_AUDIT_ACTIONS))
        .order_by(models.AuditLog.created_at.desc(), models.AuditLog.id.desc())
        .limit(_AUDIT_SCAN_LIMIT)
    ).all()
    latest: Dict[int, tuple[datetime, Optional[int], Optional[str]]] = {}
    for created_at, user_id, username, detail in rows:
        try:
            org_id = int(json.loads(detail or "{}").get("organization_id"))
        except (TypeError, ValueError):
            continue
        latest.setdefault(org_id, (created_at, user_id, username))

    user_ids = {u for _, u, _ in latest.values() if u is not None}
    users: Dict[int, tuple[Optional[str], Optional[str]]] = {}
    if user_ids:
        users = {
            uid: (display_name, email)
            for uid, display_name, email in db.execute(
                select(
                    models.AppUser.id, models.AppUser.display_name, models.AppUser.email
                ).where(models.AppUser.id.in_(user_ids))
            ).all()
        }
    out: Dict[int, tuple[datetime, OcsfPolicyActor]] = {}
    for org_id, (created_at, user_id, username) in latest.items():
        display_name, email = users.get(user_id, (None, None)) if user_id else (None, None)
        out[org_id] = (
            created_at,
            OcsfPolicyActor(
                user_id=user_id, username=username, display_name=display_name, email=email
            ),
        )
    return out


def _policy_read(
    org_id: int,
    org_name: Optional[str],
    row: Optional[models.OrganizationOcsfPolicy],
    change: Optional[tuple[datetime, OcsfPolicyActor]],
) -> OcsfPolicyRead:
    global_default = settings.OCSF_DEFAULT_ENFORCEMENT
    updated_at = change[0] if change else (row.updated_at if row is not None else None)
    return OcsfPolicyRead(
        organization_id=org_id,
        organization_name=org_name,
        enforcement_mode=row.enforcement_mode if row is not None else global_default,
        is_default=row is None,
        updated_at=updated_at,
        updated_by=change[1] if change else None,
    )


def _audit_change(
    db: Session,
    request: Request,
    user: models.AppUser,
    *,
    org: models.Organization,
    previous_mode: str,
    previous_is_default: bool,
    new_mode: str,
    new_is_default: bool,
    bulk: bool = False,
) -> None:
    """Auditoria de DOMÍNIO, na transação do chamador (cai junto se ela cair)."""
    AuditService(db).log_event(
        action=AUDIT_ACTION_RESET if new_is_default else AUDIT_ACTION_UPDATE,
        endpoint=request.url.path,
        method=request.method,
        status_code=200,
        user=user,
        detail=json.dumps(
            {
                "organization_id": org.id,
                "organization_name": org.name,
                "previous_mode": previous_mode,
                "previous_is_default": previous_is_default,
                "new_mode": new_mode,
                "new_is_default": new_is_default,
                "bulk": bulk,
            }
        ),
        commit=False,
    )


def _apply(
    db: Session,
    request: Request,
    user: models.AppUser,
    org: models.Organization,
    row: Optional[models.OrganizationOcsfPolicy],
    new_mode: Optional[str],
    *,
    bulk: bool = False,
) -> bool:
    """Aplica ``new_mode`` (``None`` = voltar ao padrão) a UMA org, sem commit.

    Devolve ``True`` se algo mudou (e só então audita). Explícito igual ao
    padrão global NÃO é "sem mudança": deixa de herdar mudanças futuras do
    padrão, e isso é registrado."""
    global_default = settings.OCSF_DEFAULT_ENFORCEMENT
    previous_is_default = row is None
    previous_mode = row.enforcement_mode if row is not None else global_default

    if new_mode is None:
        if row is None:
            return False
        db.delete(row)
        new_effective, new_is_default = global_default, True
    else:
        if row is not None and row.enforcement_mode == new_mode:
            return False
        if row is None:
            db.add(
                models.OrganizationOcsfPolicy(
                    organization_id=org.id, enforcement_mode=new_mode
                )
            )
        else:
            row.enforcement_mode = new_mode
            row.updated_at = datetime.utcnow()
        new_effective, new_is_default = new_mode, False

    _audit_change(
        db,
        request,
        user,
        org=org,
        previous_mode=previous_mode,
        previous_is_default=previous_is_default,
        new_mode=new_effective,
        new_is_default=new_is_default,
        bulk=bulk,
    )
    return True


def _read_one(db: Session, org: models.Organization) -> OcsfPolicyRead:
    row = db.get(models.OrganizationOcsfPolicy, org.id)
    return _policy_read(org.id, org.name, row, _latest_changes(db).get(org.id))


def _get_org_or_404(db: Session, org_id: int) -> models.Organization:
    org = db.get(models.Organization, org_id)
    if org is None:
        raise ApiError("org.not_found", 404, messages=_ORG_NOT_FOUND_MESSAGES)
    return org


# ── Policy CRUD ─────────────────────────────────────────────────────────────


@router.get("/policies", response_model=List[OcsfPolicyRead])
def list_policies(
    _: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> List[OcsfPolicyRead]:
    """Every org with its effective OCSF enforcement mode (explicit row or global)
    and who/when last changed it."""
    policies = _explicit_policies(db)
    changes = _latest_changes(db)
    orgs = db.execute(
        select(models.Organization.id, models.Organization.name).order_by(
            models.Organization.name
        )
    ).all()
    return [
        _policy_read(org_id, name, policies.get(org_id), changes.get(org_id))
        for org_id, name in orgs
    ]


@router.post("/policies/bulk", response_model=OcsfPolicyBulkResponse)
def bulk_set_policies(
    body: OcsfPolicyBulkRequest,
    request: Request,
    current_user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> OcsfPolicyBulkResponse:
    """Aplica o mesmo modo a até 500 organizações (``enforcement_mode: null`` =
    voltar ao padrão global). Uma auditoria por organização alterada; um commit.
    Org inexistente → ``errors[{code: "not_found"}]``."""
    ids = dedupe(body.organization_ids)
    orgs = {
        o.id: o
        for o in db.execute(
            select(models.Organization).where(models.Organization.id.in_(ids))
        ).scalars()
    }
    policies = _explicit_policies(db)

    errors: List[BulkItemError] = []
    updated = 0
    unchanged = 0
    for org_id in ids:
        org = orgs.get(org_id)
        if org is None:
            errors.append(item_error(org_id, "not_found", _ORG_NOT_FOUND_MESSAGES))
            continue
        if _apply(db, request, current_user, org, policies.get(org_id), body.enforcement_mode, bulk=True):
            updated += 1
        else:
            unchanged += 1
    if updated:
        db.commit()

    changes = _latest_changes(db)
    final_policies = _explicit_policies(db)
    items = [
        _policy_read(org_id, orgs[org_id].name, final_policies.get(org_id), changes.get(org_id))
        for org_id in ids
        if org_id in orgs
    ]
    logger.info(
        "ocsf.bulk_policy mode=%s processed=%d updated=%d unchanged=%d errors=%d by=%s",
        body.enforcement_mode, len(ids), updated, unchanged, len(errors),
        current_user.username,
    )
    return OcsfPolicyBulkResponse(
        processed=len(ids),
        updated=updated,
        unchanged=unchanged,
        errors=errors,
        items=items,
    )


@router.put("/policies/{org_id}", response_model=OcsfPolicyRead)
def set_policy(
    org_id: int,
    body: OcsfPolicyUpdate,
    request: Request,
    current_user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> OcsfPolicyRead:
    """Upsert an org's OCSF enforcement mode. Audited with previous and new mode."""
    if body.enforcement_mode not in ocsf_policy.ENFORCEMENT_MODES:
        raise ApiError(
            "ocsf.invalid_enforcement_mode",
            422,
            messages={
                "pt": f"Modo de enforcement inválido (use {_MODES}).",
                "en": f"Invalid enforcement mode (use one of {_MODES}).",
                "es": f"Modo de enforcement inválido (use {_MODES}).",
            },
        )
    org = _get_org_or_404(db, org_id)
    row = db.get(models.OrganizationOcsfPolicy, org_id)
    if _apply(db, request, current_user, org, row, body.enforcement_mode):
        db.commit()
    return _read_one(db, org)


@router.delete("/policies/{org_id}", response_model=OcsfPolicyRead)
def reset_policy(
    org_id: int,
    request: Request,
    current_user: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> OcsfPolicyRead:
    """Volta a organização ao padrão global: remove a linha explícita (auditado).

    Idempotente — org que já herda o padrão volta 200 sem nova auditoria.
    Devolve a política EFETIVA resultante (``is_default: true``)."""
    org = _get_org_or_404(db, org_id)
    row = db.get(models.OrganizationOcsfPolicy, org_id)
    if _apply(db, request, current_user, org, row, None):
        db.commit()
    return _read_one(db, org)


# ── Compliance report ────────────────────────────────────────────────


@router.get("/compliance", response_model=OcsfComplianceResponse)
def compliance_report(
    group_by: Optional[Literal["organization"]] = Query(
        None, description="``organization`` acrescenta o agregado por organização."
    ),
    sort: Literal["invalid_desc", "invalid_asc", "name"] = Query(
        "invalid_desc", description="Ordenação de ``items`` e ``organizations``."
    ),
    days: int = Query(7, ge=1, le=30, description="Janela da taxa de inválidos (dias UTC)."),
    _: models.AppUser = Depends(app_auth.require_admin_user),
    db: Session = Depends(database.get_session),
) -> OcsfComplianceResponse:
    """Per-integration OCSF conformance, from the database.

    ``checked``/``invalid``/``reasons`` cover the last ``days`` UTC days and are
    measured in EVERY mode: the processor counts each verdict, dispatched or not.
    ``out_of_scope`` (a real OCSF class we do not vendor) is reported in ``reasons``
    but is neither checked nor invalid.

    ``invalid_quarantined_24h`` is what sits in the quarantine, so it only means
    something in ``quarantine`` mode — that is what ``measured`` says."""
    now = datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    global_default = settings.OCSF_DEFAULT_ENFORCEMENT
    validation_enabled = bool(settings.OCSF_VALIDATION_ENABLED)
    policies = {org_id: p.enforcement_mode for org_id, p in _explicit_policies(db).items()}

    # invalid-quarantined per integration in the window
    counts = dict(
        db.execute(
            select(
                models.QuarantineEvent.integration_id,
                func.count(models.QuarantineEvent.id),
            )
            .where(
                models.QuarantineEvent.error_kind == quarantine.ERROR_KIND_VALIDATE,
                models.QuarantineEvent.created_at > cutoff,
            )
            .group_by(models.QuarantineEvent.integration_id)
        ).all()
    )

    daily = models.IntegrationOcsfDailyCount
    verdicts: Dict[int, Dict[str, int]] = {}
    for iid, reason, events in db.execute(
        select(daily.integration_id, daily.reason, func.sum(daily.events))
        .where(daily.day > now.date() - timedelta(days=days))
        .group_by(daily.integration_id, daily.reason)
    ).all():
        verdicts.setdefault(iid, {})[reason] = int(events)

    integrations = db.execute(
        select(
            models.Integration.id,
            models.Integration.name,
            models.Integration.organization_id,
            models.Organization.name,
        )
        .join(
            models.Organization,
            models.Organization.id == models.Integration.organization_id,
            isouter=True,
        )
        .where(models.Integration.kind.notin_(("partner", "organization")))
    ).all()

    def _measured(mode: str) -> bool:
        return validation_enabled and mode == ocsf_policy.MODE_QUARANTINE

    items: List[OcsfComplianceItem] = []
    for iid, name, org_id, org_name in integrations:
        mode = policies.get(org_id, global_default)
        by_reason = verdicts.get(iid, {})
        items.append(
            OcsfComplianceItem(
                integration_id=iid,
                integration_name=name,
                organization_id=org_id,
                organization_name=org_name,
                enforcement_mode=mode,
                invalid_quarantined_24h=int(counts.get(iid, 0)),
                measured=_measured(mode),
                checked=sum(
                    n for r, n in by_reason.items() if r != ocsf_validator.REASON_OUT_OF_SCOPE
                ),
                invalid=sum(
                    n
                    for r, n in by_reason.items()
                    if r not in (ocsf_validator.REASON_OK, ocsf_validator.REASON_OUT_OF_SCOPE)
                ),
                reasons={
                    r: n for r, n in by_reason.items() if r != ocsf_validator.REASON_OK
                },
            )
        )

    def _name_key(value: Optional[str]) -> str:
        return (value or "").lower()

    # Desempate SEMPRE por nome crescente (ordem estável e legível).
    sign = -1 if sort == "invalid_desc" else 1
    if sort == "name":
        items.sort(key=lambda i: (_name_key(i.organization_name), _name_key(i.integration_name)))
    else:
        items.sort(key=lambda i: (sign * i.invalid, sign * i.invalid_quarantined_24h, _name_key(i.integration_name)))

    organizations: Optional[List[OcsfComplianceOrgItem]] = None
    if group_by == "organization":
        agg: Dict[int, OcsfComplianceOrgItem] = {}
        for item in items:
            if item.organization_id is None:
                continue
            row = agg.get(item.organization_id)
            if row is None:
                row = agg[item.organization_id] = OcsfComplianceOrgItem(
                    organization_id=item.organization_id,
                    organization_name=item.organization_name,
                    enforcement_mode=item.enforcement_mode,
                    is_default=item.organization_id not in policies,
                    measured=item.measured,
                    integrations=0,
                    invalid_quarantined_24h=0,
                )
            row.integrations += 1
            row.invalid_quarantined_24h += item.invalid_quarantined_24h
            row.checked += item.checked
            row.invalid += item.invalid
            for reason, events in item.reasons.items():
                row.reasons[reason] = row.reasons.get(reason, 0) + events
        organizations = list(agg.values())
        if sort == "name":
            organizations.sort(key=lambda o: _name_key(o.organization_name))
        else:
            organizations.sort(
                key=lambda o: (
                    sign * o.invalid,
                    sign * o.invalid_quarantined_24h,
                    _name_key(o.organization_name),
                )
            )

    return OcsfComplianceResponse(
        validation_enabled=validation_enabled,
        global_default=global_default,
        ocsf_version=settings.OCSF_VALIDATION_VERSION,
        generated_at=now,
        days=days,
        items=items,
        organizations=organizations,
    )
