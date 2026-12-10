"""Router de ScheduledQuery (agendamentos de XDR Query).

Segurança:
- Removido ``require_admin_user`` do router-level (era admin-only global).
- POST / PUT / DELETE / run / bulk: requerem QUERY_SAVE (engineer+).
- GET list / histórico: requerem MAPPING_READ.
- client_ids no payload são validados contra o tenant scope do usuário.
- Agendamento de outra organização responde 404 (não vaza existência).

Instantes saem em ISO-8601 UTC com ``Z``.
"""

import logging
import math
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator, List

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..api import schemas
from ..api.bulk import BulkItemError, dedupe, item_error
from ..core import tenant
from ..core.auth import Permission, require_permission
from ..core.errors import ApiError
from ..db import models, repository, database
from ..services.search_results import SearchResultRetentionService
from ..services.scheduler import _convert_to_timedelta, _execute_schedule

logger = logging.getLogger(__name__)

# router sem dependencies globais — cada endpoint declara sua permissão.
router = APIRouter(
    prefix="/schedules",
    tags=["schedules"],
)

_NOT_FOUND_MESSAGES = {
    "pt": "Agendamento não encontrado.",
    "en": "Schedule not found.",
    "es": "Programación no encontrada.",
}

#: Janela máxima em que ``set_interval`` em lote espalha os ``next_run``.
_BULK_INTERVAL_SPREAD_MAX = timedelta(minutes=10)


def get_repo(db: Session = Depends(database.get_session)) -> repository.ScheduledQueryRepository:
    return repository.ScheduledQueryRepository(db)


def get_query_repo(db: Session = Depends(database.get_session)) -> repository.PredefinedQueryRepository:
    return repository.PredefinedQueryRepository(db)


def get_integration_repo(db: Session = Depends(database.get_session)) -> repository.IntegrationRepository:
    return repository.IntegrationRepository(db)


def get_results_repo(db: Session = Depends(database.get_session)) -> repository.SearchResultRepository:
    SearchResultRetentionService(db).prune_expired_entries(force=True)
    return repository.SearchResultRepository(db)


def _parse_client_ids(raw_client_ids: str | None) -> list[int]:
    if not raw_client_ids:
        return []
    return [int(value) for value in raw_client_ids.split(",") if value.strip()]


def _serialize_schedule(
    sched: models.ScheduledQuery,
    *,
    query_title: str | None = None,
) -> schemas.ScheduledQueryRead:
    lookback_value = getattr(sched, "lookback_value", None) or sched.days_back or 1
    lookback_unit = getattr(sched, "lookback_unit", None) or "days"
    lookback_window = _convert_to_timedelta(lookback_value, lookback_unit)
    days_back = max(1, math.ceil(lookback_window.total_seconds() / 86400))
    status = getattr(sched, "status", None)

    return schemas.ScheduledQueryRead(
        id=sched.id,
        organization_id=sched.organization_id,
        query_id=sched.query_id,
        query_title=query_title,
        client_ids=_parse_client_ids(sched.client_ids),
        interval_value=sched.interval_value or sched.interval_minutes,
        interval_unit=sched.interval_unit or "minutes",
        lookback_value=lookback_value,
        lookback_unit=lookback_unit,
        notify_on_results=bool(getattr(sched, "notify_on_results", False)),
        days_back=days_back,
        next_run=sched.next_run,
        last_run_at=getattr(sched, "last_run_at", None),
        status=status if status in ("healthy", "degraded", "failing") else "healthy",
        consecutive_failures=int(getattr(sched, "consecutive_failures", 0) or 0),
        last_error=getattr(sched, "last_error", None),
        last_error_at=getattr(sched, "last_error_at", None),
        paused=bool(getattr(sched, "paused", False)),
        paused_at=getattr(sched, "paused_at", None),
        created_at=getattr(sched, "created_at", None),
        updated_at=getattr(sched, "updated_at", None),
    )


def _query_titles(db: Session, query_ids: set[int]) -> dict[int, str]:
    if not query_ids:
        return {}
    rows = (
        db.query(models.PredefinedQuery.id, models.PredefinedQuery.title)
        .filter(models.PredefinedQuery.id.in_(query_ids))
        .all()
    )
    return {int(i): t for i, t in rows}


def _not_found() -> ApiError:
    return ApiError("schedule.not_found", 404, messages=_NOT_FOUND_MESSAGES)


def _get_visible(
    repo: repository.ScheduledQueryRepository,
    sched_id: int,
    current_user: models.AppUser,
) -> models.ScheduledQuery:
    sched = repo.get(sched_id)
    # 404 (e não 403) fora do escopo: confirmar existência permitiria varrer ids
    # de outras organizações.
    if not sched or not tenant.can_access_organization(current_user, sched.organization_id):
        raise _not_found()
    return sched


def _validate_schedule_client_ids(
    client_ids: list[int],
    current_user: models.AppUser,
    integration_repo: repository.IntegrationRepository,
) -> tuple[list[int], list[int]]:
    """Valida que todas as integrações existem, são Sophos e têm credenciais.

    Também valida tenant scope: para não-global, integração de outra org é
    indistinguível de inexistente (mesma resposta, sem oráculo de existência).
    Retorna (missing_ids, invalid_ids) — vazio = tudo ok.
    """
    missing_ids: list[int] = []
    invalid_ids: list[int] = []
    for integration_id in client_ids:
        integration = integration_repo.get(integration_id)
        # Fora do escopo = "não encontrada" (mesmo 404 da inexistente): um 403
        # distinto permitiria varrer ids de integração de outros tenants.
        if (
            not integration
            or integration.platform != "sophos"
            or not tenant.can_access_subtree(
                current_user, integration.organization_id, integration_repo.db
            )
        ):
            missing_ids.append(integration_id)
            continue

        ok, _ = integration_repo.has_resolvable_credentials(integration)
        if not ok:
            invalid_ids.append(integration_id)

    return missing_ids, invalid_ids


def _raise_client_errors(missing_ids: list[int], invalid_ids: list[int]) -> None:
    if missing_ids:
        raise ApiError(
            "schedule.sophos_integration_not_found",
            404,
            messages={
                "pt": "Integração(ões) Sophos não encontrada(s): {ids}",
                "en": "Sophos integration(s) not found: {ids}",
                "es": "Integración(es) Sophos no encontrada(s): {ids}",
            },
            params={"ids": ", ".join(str(i) for i in missing_ids)},
        )
    if invalid_ids:
        raise ApiError(
            "schedule.integration_incomplete_auth",
            400,
            messages={
                "pt": "Integração(ões) sem autenticação completa para agendamento: {ids}",
                "en": "Integration(s) without complete authentication for scheduling: {ids}",
                "es": "Integración(es) sin autenticación completa para la programación: {ids}",
            },
            params={"ids": ", ".join(str(i) for i in invalid_ids)},
        )


def _apply_interval(
    sched: models.ScheduledQuery, valor: int, unidade: str, *, offset: timedelta = timedelta(0)
) -> None:
    delta = _convert_to_timedelta(valor, unidade)
    sched.interval_value = valor
    sched.interval_unit = unidade
    sched.interval_minutes = int(delta.total_seconds() / 60)
    # Reagenda a partir de AGORA. Manter o ``next_run`` antigo faria um
    # agendamento que mudou de 24h para 15min esperar o dia inteiro antes de
    # honrar a cadência nova, e o operador leria isso como "não pegou".
    sched.next_run = datetime.utcnow() + delta + offset


def _apply_lookback(sched: models.ScheduledQuery, valor: int, unidade: str) -> None:
    sched.lookback_value = valor
    sched.lookback_unit = unidade
    sched.days_back = max(
        1, math.ceil(_convert_to_timedelta(valor, unidade).total_seconds() / 86400)
    )


def _apply_pause(sched: models.ScheduledQuery, paused: bool) -> bool:
    """Pausa/retoma. Devolve ``True`` se mudou. NÃO toca ``next_run``."""
    if bool(sched.paused) == paused:
        return False
    sched.paused = paused
    sched.paused_at = datetime.utcnow() if paused else None
    return True


@router.post("/", response_model=schemas.ScheduledQueryCreateResult)
def create_schedule(
    data: schemas.ScheduledQueryCreate,
    db: Session = Depends(database.get_session),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    qrepo: repository.PredefinedQueryRepository = Depends(get_query_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    # agendar uma query salva exige QUERY_SAVE (engineer+).
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    """Cria e EXECUTA na hora. A resposta traz ``first_run`` com o resultado real
    da execução — ``success=false`` quando nenhuma integração respondeu (o
    agendamento fica criado, com a falha registrada na saúde)."""
    query = qrepo.get(data.query_id)
    if not query:
        raise ApiError(
            "query.not_found",
            404,
            messages={
                "pt": "Query não encontrada.",
                "en": "Query not found.",
                "es": "Consulta no encontrada.",
            },
        )

    missing_ids, invalid_ids = _validate_schedule_client_ids(
        data.client_ids, current_user, integration_repo
    )
    _raise_client_errors(missing_ids, invalid_ids)

    minutes = int(
        _convert_to_timedelta(data.interval_value, data.interval_unit).total_seconds()
        / 60
    )
    lookback_days = max(
        1,
        math.ceil(
            _convert_to_timedelta(data.lookback_value, data.lookback_unit).total_seconds()
            / 86400
        ),
    )
    # Carimba a org dona: escopado herda a própria; global deriva das
    # integrações (client_ids). Habilita escopo de leitura/delete por tenant.
    candidate_orgs = [
        integ.organization_id
        for cid in data.client_ids
        if (integ := integration_repo.get(cid)) is not None
    ]
    org_id = tenant.resolve_owner_org_id(
        current_user, candidate_org_ids=candidate_orgs
    )

    sched = models.ScheduledQuery(
        query_id=data.query_id,
        organization_id=org_id,
        client_ids=",".join(str(c) for c in data.client_ids),
        interval_minutes=minutes,
        interval_value=data.interval_value,
        interval_unit=data.interval_unit,
        days_back=lookback_days,
        lookback_value=data.lookback_value,
        lookback_unit=data.lookback_unit,
        notify_on_results=data.notify_on_results,
        next_run=datetime.utcnow() + _convert_to_timedelta(data.interval_value, data.interval_unit),
    )
    created = repo.add(sched)
    outcome = _execute_schedule(db, created, actor_user_id=current_user.id) or {}
    refreshed = repo.get(created.id) or created
    read = _serialize_schedule(refreshed, query_title=query.title)
    return schemas.ScheduledQueryCreateResult(
        **read.model_dump(),
        first_run=schemas.ScheduleRunOutcome(**outcome) if outcome else schemas.ScheduleRunOutcome(
            success=False, error="execução não reportou resultado"
        ),
    )


@router.get("/", response_model=list[schemas.ScheduledQueryRead])
def list_schedules(
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    qrepo: repository.PredefinedQueryRepository = Depends(get_query_repo),
    # requer MAPPING_READ.
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
):
    # Escopo de tenant: usuário escopado vê só agendamentos da própria org.
    scoped = tenant.accessible_org_ids(current_user, repo.db)
    query_titles = {query.id: query.title for query in qrepo.list(scoped)}
    return [
        _serialize_schedule(schedule, query_title=query_titles.get(schedule.query_id))
        for schedule in repo.list(scoped)
    ]


# ── Lote (rota estática ANTES de ``/{sched_id}``) ────────────────────────────


@router.post("/bulk", response_model=schemas.ScheduleBulkResponse)
def bulk_schedules(
    payload: schemas.ScheduleBulkRequest,
    db: Session = Depends(database.get_session),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
) -> schemas.ScheduleBulkResponse:
    """Aplica UMA ação a até 500 agendamentos, num único commit.

    Ações e ``params``:

    - ``delete`` — exclui (o histórico fica, com ``schedule_id`` órfão);
    - ``pause`` / ``resume`` — não mexem em ``next_run`` (ver PUT);
    - ``set_notify`` — ``{notify_on_results}``;
    - ``set_interval`` — ``{interval_value, interval_unit}``. Reagenda a partir de
      agora e **espalha** os ``next_run``: o item *i* de *N* alterados recebe
      ``agora + intervalo + i × (janela ÷ N)``, com ``janela = min(intervalo,
      10 min)``. Sem isso todos venceriam no mesmo tick e disparariam juntos
      contra o fornecedor (rajada de rate limit);
    - ``set_lookback`` — ``{lookback_value, lookback_unit}``;
    - ``add_clients`` / ``remove_clients`` — ``{client_ids}``. Os adicionados
      passam pela MESMA validação do create/PUT (existem, são Sophos, têm
      credencial, estão no escopo) e um erro ali recusa o pedido inteiro.
      Remover todos os clientes de um agendamento é recusado por item
      (``would_be_empty``).

    Por item: ``not_found`` (inexistente/outro tenant) e ``would_be_empty``.
    """
    action = payload.action
    params = payload.params
    ids = dedupe(payload.ids)

    add_ids: list[int] = []
    remove_ids: set[int] = set()
    if action == "add_clients":
        add_ids = dedupe(params.client_ids or [])
        missing_ids, invalid_ids = _validate_schedule_client_ids(
            add_ids, current_user, integration_repo
        )
        _raise_client_errors(missing_ids, invalid_ids)
    elif action == "remove_clients":
        remove_ids = set(params.client_ids or [])

    rows = (
        db.query(models.ScheduledQuery).filter(models.ScheduledQuery.id.in_(ids)).all()
        if ids
        else []
    )
    found = {
        s.id: s
        for s in rows
        if tenant.can_access_organization(current_user, s.organization_id)
    }

    errors: List[BulkItemError] = []
    changed: list[models.ScheduledQuery] = []
    unchanged = 0

    for sched_id in ids:
        sched = found.get(sched_id)
        if sched is None:
            errors.append(item_error(sched_id, "not_found", _NOT_FOUND_MESSAGES))
            continue

        if action == "delete":
            db.delete(sched)
            changed.append(sched)
            continue

        dirty = False
        if action in ("pause", "resume"):
            dirty = _apply_pause(sched, action == "pause")
        elif action == "set_notify":
            if bool(sched.notify_on_results) != bool(params.notify_on_results):
                sched.notify_on_results = bool(params.notify_on_results)
                dirty = True
        elif action == "set_interval":
            if (
                sched.interval_value != params.interval_value
                or (sched.interval_unit or "minutes") != params.interval_unit
            ):
                dirty = True  # aplicado abaixo, com o espalhamento
        elif action == "set_lookback":
            if (
                sched.lookback_value != params.lookback_value
                or (sched.lookback_unit or "days") != params.lookback_unit
            ):
                _apply_lookback(sched, params.lookback_value, params.lookback_unit)
                dirty = True
        elif action in ("add_clients", "remove_clients"):
            current = _parse_client_ids(sched.client_ids)
            if action == "add_clients":
                new = current + [c for c in add_ids if c not in current]
            else:
                new = [c for c in current if c not in remove_ids]
                if not new:
                    errors.append(
                        item_error(
                            sched_id,
                            "would_be_empty",
                            {
                                "pt": "O agendamento ficaria sem nenhum cliente.",
                                "en": "The schedule would be left without clients.",
                                "es": "La programación quedaría sin clientes.",
                            },
                        )
                    )
                    continue
            if new != current:
                sched.client_ids = ",".join(str(c) for c in new)
                dirty = True

        if dirty:
            changed.append(sched)
        else:
            unchanged += 1

    if action == "set_interval" and changed:
        delta = _convert_to_timedelta(params.interval_value, params.interval_unit)
        window = min(delta, _BULK_INTERVAL_SPREAD_MAX)
        step = window / len(changed)
        for i, sched in enumerate(changed):
            _apply_interval(
                sched, params.interval_value, params.interval_unit, offset=step * i
            )

    if changed:
        now = datetime.utcnow()
        if action != "delete":
            for sched in changed:
                sched.updated_at = now
        db.commit()

    items: list[schemas.ScheduledQueryRead] = []
    if action != "delete" and changed:
        titles = _query_titles(db, {s.query_id for s in changed})
        for sched in changed:
            db.refresh(sched)
            items.append(_serialize_schedule(sched, query_title=titles.get(sched.query_id)))

    logger.info(
        "schedules.bulk action=%s processed=%d updated=%d unchanged=%d errors=%d by=%s",
        action, len(ids), len(changed), unchanged, len(errors),
        getattr(current_user, "username", None),
    )
    return schemas.ScheduleBulkResponse(
        action=action,
        processed=len(ids),
        updated=len(changed),
        unchanged=unchanged,
        errors=errors,
        items=items,
    )


@router.put("/{sched_id}", response_model=schemas.ScheduledQueryRead)
def update_schedule(
    sched_id: int,
    data: schemas.ScheduledQueryUpdate,
    db: Session = Depends(database.get_session),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    qrepo: repository.PredefinedQueryRepository = Depends(get_query_repo),
    integration_repo: repository.IntegrationRepository = Depends(get_integration_repo),
    # Mesma permissão do create: mexer em agendamento é QUERY_SAVE (engineer+).
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    """Edita um agendamento existente, inclusive um que já está rodando.

    Sem esta rota o operador que errasse o intervalo precisava apagar e recriar,
    e o histórico ia junto: os resultados guardam ``schedule_id``, que passava a
    apontar para uma linha que não existe mais.

    **Editar não dispara execução.** O create roda o agendamento na hora, o
    update não. A diferença é deliberada: corrigir um horário ou acrescentar um
    destinatário chamaria a API do fornecedor a cada gravação, gastando quota
    dele por uma edição de texto. Quem quiser rodar agora tem o
    ``POST /schedules/{id}/run``.

    ``paused``: ``true`` tira o agendamento do tick sem mexer em ``next_run``;
    ``false`` o devolve — se a janela já passou, roda no próximo tick (≤ 60 s).
    """
    sched = _get_visible(repo, sched_id, current_user)

    campos = data.model_dump(exclude_unset=True)
    if not campos:
        raise ApiError(
            "schedule.nothing_to_update",
            400,
            messages={
                "pt": "Nenhum campo para atualizar.",
                "en": "No fields to update.",
                "es": "Ningún campo para actualizar.",
            },
        )

    # ── query ────────────────────────────────────────────────────────────
    query = qrepo.get(campos["query_id"]) if "query_id" in campos else qrepo.get(sched.query_id)
    if not query:
        raise ApiError(
            "query.not_found",
            404,
            messages={
                "pt": "Query não encontrada.",
                "en": "Query not found.",
                "es": "Consulta no encontrada.",
            },
        )
    # Trocar a query não pode ser um caminho para alcançar query de outra org.
    if not tenant.can_access_organization(current_user, getattr(query, "organization_id", None)):
        raise ApiError(
            "query.not_found",
            404,
            messages={
                "pt": "Query não encontrada.",
                "en": "Query not found.",
                "es": "Consulta no encontrada.",
            },
        )
    if "query_id" in campos:
        sched.query_id = query.id

    # ── integrações ──────────────────────────────────────────────────────
    if "client_ids" in campos:
        missing_ids, invalid_ids = _validate_schedule_client_ids(
            campos["client_ids"], current_user, integration_repo
        )
        _raise_client_errors(missing_ids, invalid_ids)
        sched.client_ids = ",".join(str(c) for c in campos["client_ids"])

    # ── cadência ─────────────────────────────────────────────────────────
    # Valor e unidade formam UM par: mudar só o valor tem que reaproveitar a
    # unidade guardada, senão "de 6 horas para 12" viraria 12 do default.
    if "interval_value" in campos or "interval_unit" in campos:
        _apply_interval(
            sched,
            campos.get("interval_value", sched.interval_value or 1),
            campos.get("interval_unit", sched.interval_unit or "hours"),
        )

    if "lookback_value" in campos or "lookback_unit" in campos:
        _apply_lookback(
            sched,
            campos.get("lookback_value", sched.lookback_value or 1),
            campos.get("lookback_unit", sched.lookback_unit or "days"),
        )

    if "notify_on_results" in campos:
        sched.notify_on_results = campos["notify_on_results"]

    if campos.get("paused") is not None:
        _apply_pause(sched, bool(campos["paused"]))

    db.commit()
    db.refresh(sched)
    return _serialize_schedule(sched, query_title=query.title)


@router.delete("/{sched_id}")
def delete_schedule(
    sched_id: int,
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    # gerir agendamento de query exige QUERY_SAVE.
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
):
    # Bloqueia delete cross-tenant (era CRÍTICO: qualquer engineer escopado
    # deletava agendamento de outra org). 404 = não vaza existência.
    sched = _get_visible(repo, sched_id, current_user)
    repo.delete(sched)
    return {"detail": "Schedule deleted"}


_SCHEDULE_RUN_LOCK_NS = 0x53434852  # namespace do advisory lock ("SCHR")


@contextmanager
def _schedule_run_lock(db: Session, sched_id: int) -> Iterator[None]:
    """Lock distribuído NÃO bloqueante por agendamento.

    Usa lock de SESSÃO numa conexão dedicada: o ``_execute_schedule`` comita
    várias vezes e um lock de transação seria liberado no primeiro commit."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        yield
        return
    engine = getattr(bind, "engine", bind)
    with engine.connect() as conn:
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(:ns, :k)"),
            {"ns": _SCHEDULE_RUN_LOCK_NS, "k": sched_id},
        ).scalar()
        if not got:
            raise ApiError(
                "schedule.run_in_progress",
                409,
                messages={
                    "pt": "Este agendamento já está em execução.",
                    "en": "This schedule is already running.",
                    "es": "Esta programación ya se está ejecutando.",
                },
            )
        try:
            yield
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(:ns, :k)"),
                {"ns": _SCHEDULE_RUN_LOCK_NS, "k": sched_id},
            )


@router.post("/{sched_id}/run", response_model=schemas.ScheduleRunNowResult)
def run_schedule_now(
    sched_id: int,
    db: Session = Depends(database.get_session),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    # Mesma permissão de criar (que também executa): QUERY_SAVE.
    current_user: models.AppUser = Depends(require_permission(Permission.QUERY_SAVE)),
) -> schemas.ScheduleRunNowResult:
    """Executa AGORA, fora da cadência, pelo MESMO caminho do agendador
    (``_execute_schedule``): mesmos limites de taxa do provider (a quota de query
    do fornecedor é aplicada lá), mesma gravação de histórico, Detection e saúde.

    Síncrono: devolve o resultado da execução. Reagenda ``next_run`` a partir de
    agora (como uma execução do tick). Funciona também com o agendamento pausado
    — a pausa vale para o tick, não para o pedido explícito — e ele continua
    pausado. A guarda de idempotência da meia-cadência NÃO se aplica aqui.

    Trava por agendamento (``pg_try_advisory_lock``): um segundo pedido enquanto
    outro executa recebe 409 ``schedule.run_in_progress`` em vez de gastar a
    quota do fornecedor duas vezes. Postgres-only (vale entre workers); no
    SQLite (testes, single-writer) a trava é no-op.
    """
    sched = _get_visible(repo, sched_id, current_user)
    with _schedule_run_lock(db, sched_id):
        outcome = _execute_schedule(db, sched, actor_user_id=current_user.id, force=True) or {}
    refreshed = repo.get(sched_id) or sched
    titles = _query_titles(db, {refreshed.query_id})
    return schemas.ScheduleRunNowResult(
        schedule=_serialize_schedule(refreshed, query_title=titles.get(refreshed.query_id)),
        run=schemas.ScheduleRunOutcome(**outcome)
        if outcome
        else schemas.ScheduleRunOutcome(success=False, error="execução não reportou resultado"),
    )


@router.get("/{sched_id}/runs", response_model=schemas.ScheduleRunPage)
def schedule_runs(
    sched_id: int,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    results_repo: repository.SearchResultRepository = Depends(get_results_repo),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
) -> schemas.ScheduleRunPage:
    """Histórico PAGINADO no servidor, mais recente primeiro, SEM ``result_json``
    (cada item traz ``result_count`` e ``search_id`` para baixar). Detalhe com o
    payload em ``GET /schedules/{id}/runs/{run_id}``."""
    _get_visible(repo, sched_id, current_user)
    total, rows = results_repo.list_page(
        schedule_id=sched_id, viewer=current_user, offset=offset, limit=limit
    )
    return schemas.ScheduleRunPage(
        total=total,
        limit=limit,
        offset=offset,
        items=[schemas.ScheduleRunSummary.model_validate(r) for r in rows],
    )


@router.get("/{sched_id}/runs/{run_id}", response_model=schemas.ScheduleRunDetail)
def schedule_run_detail(
    sched_id: int,
    run_id: int,
    results_repo: repository.SearchResultRepository = Depends(get_results_repo),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
) -> schemas.ScheduleRunDetail:
    _get_visible(repo, sched_id, current_user)
    run = results_repo.get_visible(run_id, schedule_id=sched_id, viewer=current_user)
    if run is None:
        raise ApiError(
            "schedule.run_not_found",
            404,
            messages={
                "pt": "Execução não encontrada.",
                "en": "Run not found.",
                "es": "Ejecución no encontrada.",
            },
        )
    return schemas.ScheduleRunDetail.model_validate(run)


@router.get("/{sched_id}/history", response_model=list[schemas.SearchResultRead])
def schedule_history(
    sched_id: int,
    results_repo: repository.SearchResultRepository = Depends(get_results_repo),
    repo: repository.ScheduledQueryRepository = Depends(get_repo),
    # requer MAPPING_READ.
    current_user: models.AppUser = Depends(require_permission(Permission.MAPPING_READ)),
):
    """DEPRECIADO — devolve TODAS as execuções com ``result_json``. Use
    ``GET /schedules/{id}/runs`` (paginado, sem payload). Mantido para o cliente
    atual até a migração."""
    # 404 fora do escopo (os resultados já são filtrados por viewer, mas isto
    # evita confirmar a existência de agendamento de outra org).
    _get_visible(repo, sched_id, current_user)
    return results_repo.list(schedule_id=sched_id, viewer=current_user)
