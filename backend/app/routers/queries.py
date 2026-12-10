"""Router de PredefinedQuery (SQL statements reutilizáveis para XDR Query).

Segurança:
- POST / PUT / DELETE: requerem MAPPING_WRITE (engineer+).
- GET: requer MAPPING_READ (todos os papéis autenticados).
- client_ids no payload são validados contra o tenant scope do usuário:
  admin bypassa; non-admin só pode referenciar integrações da própria org.
"""

from __future__ import annotations

import logging
from typing import List

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..api import schemas
from ..api.bulk import BulkItemError, dedupe, item_error
from ..core import tenant
from ..core.auth import Permission, require_permission
from ..core.errors import ApiError
from ..db import models, repository, database

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/queries", tags=["queries"])

_NOT_FOUND_MESSAGES = {
    "pt": "Query não encontrada.",
    "en": "Query not found.",
    "es": "Consulta no encontrada.",
}


def get_repo(db: Session = Depends(database.get_session)) -> repository.PredefinedQueryRepository:
    return repository.PredefinedQueryRepository(db)


def get_schedule_repo(db: Session = Depends(database.get_session)) -> repository.ScheduledQueryRepository:
    return repository.ScheduledQueryRepository(db)


def get_integration_repo(db: Session = Depends(database.get_session)) -> repository.IntegrationRepository:
    return repository.IntegrationRepository(db)


def _parse_client_ids(raw: str | None) -> list[int]:
    return [int(x) for x in raw.split(',') if x.strip()] if raw else []


def _db_to_schema(
    q: models.PredefinedQuery,
    links: list[tuple[int, int | None]] | None = None,
    viewer: models.AppUser | None = None,
) -> schemas.PredefinedQueryRead:
    """``links`` = ``[(schedule_id, organization_id)]`` dos agendamentos da query.

    ``schedule_count`` conta todos (é o que bloqueia a exclusão); ``schedule_ids``
    só os que o leitor pode abrir."""
    ids = _parse_client_ids(q.client_ids)
    links = links or []
    visible_ids = [
        sched_id
        for sched_id, org_id in links
        if viewer is None or tenant.has_global_scope(viewer)
        or (org_id is not None and tenant.can_access_organization(viewer, org_id))
    ]
    return schemas.PredefinedQueryRead(
        id=q.id,
        title=q.title,
        description=q.description,
        statement=q.statement,
        table=q.table,
        client_ids=ids,
        organization_id=q.organization_id,
        dialect=q.dialect,
        spec_kind=q.spec_kind,
        severity_id=q.severity_id,
        finding_shape=q.finding_shape,
        schedule_count=len(links),
        schedule_ids=visible_ids,
    )


def _with_links(
    db: Session,
    rows: list[models.PredefinedQuery],
    viewer: models.AppUser,
) -> list[schemas.PredefinedQueryRead]:
    links = repository.ScheduledQueryRepository(db).links_by_query_ids(q.id for q in rows)
    return [_db_to_schema(q, links.get(q.id, []), viewer) for q in rows]


def _validate_client_ids_tenant(
    client_ids: list[int],
    current_user: models.AppUser,
    integration_repo: repository.IntegrationRepository,
) -> None:
    """Valida que todos os client_ids pertencem ao tenant do usuário.

    Admin bypassa a validação. Non-admin recebe 403 se tentar referenciar
    uma integração de outra organização.
    """
    if tenant.has_global_scope(current_user):
        return
    for cid in client_ids:
        integration = integration_repo.get(cid)
        if integration is None:
            # Integração inexistente — deixa o handler do endpoint decidir
            continue
        tenant.require_subtree_access(current_user, integration.organization_id)


@router.post("/", response_model=schemas.PredefinedQueryRead)
def create_query(
    data: schemas.PredefinedQueryCreate,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    # Requer MAPPING_WRITE (engineer+).
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    # Valida tenant scope dos client_ids fornecidos
    if data.client_ids:
        _validate_client_ids_tenant(data.client_ids, current_user, integration_repo)

    # Carimba a org dona: escopado herda a própria; global direciona (body) ou
    # deriva das integrações referenciadas. Fecha o leak de queries cross-tenant.
    candidate_orgs = [
        integ.organization_id
        for cid in (data.client_ids or [])
        if (integ := integration_repo.get(cid)) is not None
    ]
    org_id = tenant.resolve_owner_org_id(
        current_user,
        explicit_org_id=data.organization_id,
        candidate_org_ids=candidate_orgs,
    )

    db_query = models.PredefinedQuery(
        title=data.title,
        description=data.description,
        statement=data.statement,
        table=data.table,
        client_ids=','.join(str(cid) for cid in (data.client_ids or [])) if data.client_ids else None,
        organization_id=org_id,
        dialect=data.dialect,
        severity_id=data.severity_id,
        # Preserva o default da coluna ("passthrough") quando o cliente omite.
        **({"spec_kind": data.spec_kind} if data.spec_kind is not None else {}),
        **({"finding_shape": data.finding_shape} if data.finding_shape is not None else {}),
    )
    q = repo.add(db_query)
    return _db_to_schema(q)


@router.get("/", response_model=list[schemas.PredefinedQueryRead])
def list_queries(
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    # Requer MAPPING_READ (todos os papéis autenticados na matriz atual).
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
):
    # Escopo de tenant: usuário escopado vê só as queries da própria org.
    scoped = tenant.accessible_org_ids(current_user, repo.db)
    return _with_links(repo.db, repo.list(scoped), current_user)


@router.get("/{query_id}", response_model=schemas.PredefinedQueryRead)
def get_query(
    query_id: int,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    # Requer MAPPING_READ.
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
):
    q = repo.get(query_id)
    # 404 (não 403) quando fora do escopo: não vaza existência cross-tenant.
    if not q or not tenant.can_access_organization(current_user, q.organization_id):
        raise ApiError(
            "query.not_found",
            404,
            messages=_NOT_FOUND_MESSAGES,
        )
    return _with_links(repo.db, [q], current_user)[0]


@router.put("/{query_id}", response_model=schemas.PredefinedQueryRead)
def update_query(
    query_id: int,
    data: schemas.PredefinedQueryUpdate,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    # Requer MAPPING_WRITE.
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    q = repo.get(query_id)
    # Bloqueia edição cross-tenant do recurso (404 = não vaza existência).
    if not q or not tenant.can_access_organization(current_user, q.organization_id):
        raise ApiError(
            "query.not_found",
            404,
            messages={
                "pt": "Query não encontrada.",
                "en": "Query not found.",
                "es": "Consulta no encontrada.",
            },
        )

    # Valida tenant scope dos client_ids atualizados
    if data.client_ids is not None:
        _validate_client_ids_tenant(data.client_ids, current_user, integration_repo)

    # Ausente ≠ nulo. ``dialect``/``spec_kind``/``description`` enviados como
    # ``null`` LIMPAM o valor (spec_kind volta a ``passthrough``); ausentes não
    # mexem. Antes o ``None`` dos dois casos era lido como "não alterar" e a
    # tela confirmava sucesso de uma edição que não gravou.
    sent = data.model_fields_set
    clearable = {
        field: getattr(data, field)
        for field in ("description", "dialect", "spec_kind")
        if field in sent
    }

    client_ids = None
    if data.client_ids is not None:
        client_ids = ','.join(str(cid) for cid in data.client_ids)
    updated = repo.update(
        q,
        title=data.title,
        statement=data.statement,
        table=data.table,
        client_ids=client_ids,
        severity_id=data.severity_id,
        finding_shape=data.finding_shape,
        **clearable,
    )
    return _with_links(repo.db, [updated], current_user)[0]


@router.delete("/{query_id}")
def delete_query(
    query_id: int,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    sched_repo: repository.ScheduledQueryRepository = Depends(get_schedule_repo),
    # Gerir query salva exige QUERY_SAVE.
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    q = repo.get(query_id)
    # Bloqueia delete cross-tenant (404 = não vaza existência).
    if not q or not tenant.can_access_organization(current_user, q.organization_id):
        raise ApiError(
            "query.not_found",
            404,
            messages={
                "pt": "Query não encontrada.",
                "en": "Query not found.",
                "es": "Consulta no encontrada.",
            },
        )
    if sched_repo.list_by_query_id(query_id):
        raise ApiError(
            "query.linked_to_active_schedule",
            409,
            messages={
                "pt": "Query vinculada a um agendamento ativo. Remova o agendamento antes de excluir a query.",
                "en": "Query linked to an active schedule. Remove the schedule before deleting the query.",
                "es": "Consulta vinculada a una programación activa. Elimine la programación antes de eliminar la consulta.",
            },
        )
    repo.delete(q)
    return {"detail": "Query deleted"}


# ── Lote ──────────────────────────────────────────────────────────────────


class QueryBulkDeleteResponse(BaseModel):
    processed: int
    deleted: int
    #: ``not_found`` (inexistente/outro tenant) ou ``linked_to_schedule``.
    errors: List[BulkItemError]


class QueryBulkUpdateResponse(BaseModel):
    processed: int
    updated: int
    #: Já tinham os valores pedidos — nada gravado.
    unchanged: int
    errors: List[BulkItemError]
    #: Estado final das queries alteradas (com ``schedule_count``).
    items: List[schemas.PredefinedQueryRead]


def _visible_queries(
    repo: repository.PredefinedQueryRepository,
    ids: list[int],
    current_user: models.AppUser,
) -> dict[int, models.PredefinedQuery]:
    rows = (
        repo.db.query(models.PredefinedQuery)
        .filter(models.PredefinedQuery.id.in_(ids))
        .all()
    )
    return {
        q.id: q
        for q in rows
        if tenant.can_access_organization(current_user, q.organization_id)
    }


@router.post("/bulk-delete", response_model=QueryBulkDeleteResponse)
def bulk_delete_queries(
    payload: schemas.PredefinedQueryBulkDelete,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    sched_repo: repository.ScheduledQueryRepository = Depends(get_schedule_repo),
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
) -> QueryBulkDeleteResponse:
    """Exclui até 500 queries salvas num único commit.

    Query com agendamento NÃO é excluída: volta em ``errors`` com
    ``code="linked_to_schedule"`` (a mesma regra do 409 unitário) e a UI a mantém
    selecionada. Id inexistente ou de outro tenant → ``not_found``."""
    ids = dedupe(payload.ids)
    found = _visible_queries(repo, ids, current_user)
    links = sched_repo.links_by_query_ids(found.keys())

    errors: List[BulkItemError] = []
    deleted = 0
    for query_id in ids:
        q = found.get(query_id)
        if q is None:
            errors.append(item_error(query_id, "not_found", _NOT_FOUND_MESSAGES))
            continue
        linked = len(links.get(query_id, []))
        if linked:
            errors.append(
                item_error(
                    query_id,
                    "linked_to_schedule",
                    {
                        "pt": "Usada por {count} agendamento(s). Exclua os agendamentos antes.",
                        "en": "Used by {count} schedule(s). Delete the schedules first.",
                        "es": "Usada por {count} programación(es). Elimine las programaciones antes.",
                    },
                    {"count": linked},
                )
            )
            continue
        repo.db.delete(q)
        deleted += 1

    if deleted:
        repo.db.commit()
    logger.info(
        "queries.bulk_delete processed=%d deleted=%d errors=%d by=%s",
        len(ids), deleted, len(errors), getattr(current_user, "username", None),
    )
    return QueryBulkDeleteResponse(processed=len(ids), deleted=deleted, errors=errors)


@router.post("/bulk-update", response_model=QueryBulkUpdateResponse)
def bulk_update_queries(
    payload: schemas.PredefinedQueryBulkUpdate,
    repo: repository.PredefinedQueryRepository = Depends(get_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
) -> QueryBulkUpdateResponse:
    """Altera severidade, forma do achado e/ou clientes padrão de até 500 queries.

    Os clientes a adicionar precisam existir E estar no escopo do usuário; caso
    contrário 422 ``query.bulk_unknown_client_ids`` (idêntico para inexistente e
    para outra organização, sem oráculo de existência).
    Remover um cliente que a query não tem é no-op. Um único commit."""
    has_op = (
        payload.severity_id is not None
        or payload.finding_shape is not None
        or bool(payload.add_client_ids)
        or bool(payload.remove_client_ids)
    )
    if not has_op:
        raise ApiError(
            "query.bulk_nothing_to_update",
            400,
            messages={
                "pt": "Nenhuma alteração informada.",
                "en": "No change requested.",
                "es": "Ningún cambio informado.",
            },
        )

    add_ids = dedupe(payload.add_client_ids or [])
    remove_ids = set(payload.remove_client_ids or [])
    if add_ids:
        # Não-global: inexistente e fora do escopo dão a MESMA resposta (422
        # listando os ids "não encontrados"); distinguir (403 x 422) deixaria
        # varrer ids de integração de outros tenants.
        global_scope = tenant.has_global_scope(current_user)
        unknown = []
        for cid in add_ids:
            integ = integration_repo.get(cid)
            if integ is None or (
                not global_scope
                and not tenant.can_access_subtree(
                    current_user, integ.organization_id, repo.db
                )
            ):
                unknown.append(cid)
        if unknown:
            raise ApiError(
                "query.bulk_unknown_client_ids",
                422,
                messages={
                    "pt": "Cliente(s) não encontrado(s): {ids}",
                    "en": "Client(s) not found: {ids}",
                    "es": "Cliente(s) no encontrado(s): {ids}",
                },
                params={"ids": ", ".join(str(i) for i in unknown)},
            )

    ids = dedupe(payload.ids)
    found = _visible_queries(repo, ids, current_user)

    errors: List[BulkItemError] = []
    changed: list[models.PredefinedQuery] = []
    unchanged = 0
    for query_id in ids:
        q = found.get(query_id)
        if q is None:
            errors.append(item_error(query_id, "not_found", _NOT_FOUND_MESSAGES))
            continue
        current_clients = _parse_client_ids(q.client_ids)
        new_clients = [c for c in current_clients if c not in remove_ids]
        new_clients += [c for c in add_ids if c not in new_clients]

        dirty = False
        if payload.severity_id is not None and q.severity_id != payload.severity_id:
            q.severity_id = payload.severity_id
            dirty = True
        if payload.finding_shape is not None and q.finding_shape != payload.finding_shape:
            q.finding_shape = payload.finding_shape
            dirty = True
        if new_clients != current_clients:
            q.client_ids = ",".join(str(c) for c in new_clients) or None
            dirty = True
        if dirty:
            changed.append(q)
        else:
            unchanged += 1

    if changed:
        repo.db.commit()
        for q in changed:
            repo.db.refresh(q)
    logger.info(
        "queries.bulk_update processed=%d updated=%d unchanged=%d errors=%d by=%s",
        len(ids), len(changed), unchanged, len(errors),
        getattr(current_user, "username", None),
    )
    return QueryBulkUpdateResponse(
        processed=len(ids),
        updated=len(changed),
        unchanged=unchanged,
        errors=errors,
        items=_with_links(repo.db, changed, current_user),
    )
