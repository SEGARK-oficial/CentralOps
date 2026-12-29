"""Conectores REST declarativos.

- ``GET    /api/rest-connectors``                 — lista (definição + uso)
- ``POST   /api/rest-connectors``                 — cria o conector e um mapping por stream
- ``PUT    /api/rest-connectors/{id}``            — edita (trava por ``revision``)
- ``DELETE /api/rest-connectors/{id}``            — só sem integração usando
- ``POST   /api/rest-connectors/preview``         — um pedido real, sem gravar nada
- ``POST   /api/rest-connectors/import-openapi``  — documento → rascunho

A definição vale para a instalação inteira e decide que pedidos saem com a credencial
de cada cliente. Por isso escrever exige escopo GLOBAL, além de ``mapping.write`` e
``integration.write``.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..collectors import openapi_import
from ..collectors.rest_spec import SLUG_RE, ConnectorSpec, StreamSpec, check_spec
from ..collectors.vendors import rest_declarative as rest
from ..core import auth as app_auth
from ..core import network_guard, tenant
from ..core.datetime_utils import UtcDateTime
from ..core.errors import ApiError
from ..core.rate_limiter import integration_rate_limiter
from ..db import database, mapping_audit, models
from ..services.audit import AuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rest-connectors", tags=["rest-connectors"])


class ConnectorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    docs_url: Optional[str] = Field(None, max_length=500, pattern=r"^https?://\S+$")
    spec: ConnectorSpec


class ConnectorCreate(ConnectorBody):
    slug: str = Field(..., max_length=41)


class ConnectorUpdate(ConnectorBody):
    #: A revisão que o editor abriu. Diferente da atual = 409.
    revision: int


class StreamMapping(BaseModel):
    stream: str
    definition_id: Optional[str]


class ConnectorRead(BaseModel):
    id: int
    slug: str
    platform: str
    display_name: str
    description: Optional[str]
    docs_url: Optional[str]
    spec: ConnectorSpec
    revision: int
    integrations: int
    mappings: List[StreamMapping]
    updated_at: UtcDateTime


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: ConnectorSpec
    stream: str
    #: ``base_url`` e credenciais digitadas na tela. Não são gravadas nem logadas.
    config: Dict[str, str] = Field(default_factory=dict, max_length=10)


class PreviewResponse(BaseModel):
    ok: bool
    detail: str = ""
    records: List[Dict[str, Any]] = []
    record_count: int = 0
    has_next_page: bool = False
    #: records_missing | no_records | id_missing | id_repeated | time_unreadable
    warnings: List[str] = []
    top_level_keys: List[str] = []
    latency_ms: Optional[float] = None


class ImportRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=openapi_import.MAX_BYTES)


def require_connector_admin(
    request: Request,
    user: models.AppUser = Depends(app_auth.require_permission(app_auth.Permission.MAPPING_WRITE)),
    _: models.AppUser = Depends(app_auth.require_permission(app_auth.Permission.INTEGRATION_WRITE)),
) -> models.AppUser:
    tenant.require_global_scope(user)
    return user


def _not_found() -> ApiError:
    return ApiError(
        "rest_connector.not_found", 404,
        messages={
            "pt": "Conector não encontrado.",
            "en": "Connector not found.",
            "es": "Conector no encontrado.",
        },
    )


def _conflict() -> ApiError:
    return ApiError(
        "rest_connector.stale", 409,
        messages={
            "pt": "O conector foi alterado por outra pessoa. Recarregue a página e refaça a edição.",
            "en": "Someone else changed this connector. Reload the page and redo your edit.",
            "es": "Otra persona cambió el conector. Recargue la página y repita la edición.",
        },
    )


def _exists() -> ApiError:
    return ApiError(
        "rest_connector.exists", 409,
        messages={
            "pt": "Já existe um conector com esse identificador.",
            "en": "A connector with that identifier already exists.",
            "es": "Ya existe un conector con ese identificador.",
        },
    )


def _in_use(count: int) -> ApiError:
    return ApiError(
        "rest_connector.in_use", 409,
        messages={
            "pt": "{count} integração(ões) usam este conector. Remova-as antes.",
            "en": "{count} integration(s) use this connector. Remove them first.",
            "es": "{count} integración(es) usan este conector. Elimínelas antes.",
        },
        params={"count": count},
    )


def _checked(spec: ConnectorSpec) -> ConnectorSpec:
    try:
        check_spec(spec)
    except ValueError as exc:
        raise ApiError(
            "rest_connector.invalid", 422,
            messages={
                "pt": "Definição inválida: {error}",
                "en": "Invalid definition: {error}",
                "es": "Definición inválida: {error}",
            },
            params={"error": str(exc)},
        ) from None
    return spec


def _usage(db: Session, platform: str) -> int:
    return int(
        db.query(func.count(models.Integration.id))
        .filter(models.Integration.platform == platform).scalar() or 0
    )


def _stored_spec(row: models.RestConnector) -> Optional[ConnectorSpec]:
    """``None`` = definição gravada por outra versão do produto, ou editada no banco."""
    try:
        return ConnectorSpec.model_validate(json.loads(row.spec))
    except ValueError:
        logger.error("conector REST %r tem definição ilegível", row.slug)
        return None


def _read(
    row: models.RestConnector, integrations: int, definitions: Dict[str, str], spec: ConnectorSpec
) -> ConnectorRead:
    platform = rest.platform_for(row.slug)
    return ConnectorRead(
        id=row.id, slug=row.slug, platform=platform, display_name=row.display_name,
        description=row.description, docs_url=row.docs_url, spec=spec, revision=row.revision,
        integrations=integrations,
        mappings=[
            StreamMapping(stream=s.name, definition_id=definitions.get(f"{platform}.{s.name}"))
            for s in spec.streams
        ],
        updated_at=row.updated_at,
    )


def _definitions(db: Session, platforms: List[str]) -> Dict[str, str]:
    table = models.MappingDefinition
    return {
        event_type: definition_id
        for event_type, definition_id in db.query(table.event_type, table.id).filter(
            table.vendor.in_(platforms)
        )
    }


def _read_one(db: Session, row: models.RestConnector, spec: ConnectorSpec) -> ConnectorRead:
    platform = rest.platform_for(row.slug)
    return _read(row, _usage(db, platform), _definitions(db, [platform]), spec)


def _ensure_mappings(
    db: Session, slug: str, display_name: str, streams: List[StreamSpec], user: models.AppUser
) -> None:
    """Definição + versão 1 para cada stream sem mapping. O que já existe fica como está:
    a edição do conector nunca sobrescreve mapping de operador."""
    from ..collectors.normalize.engine import compile_rules

    platform = rest.platform_for(slug)
    existing = _definitions(db, [platform])
    for stream in streams:
        event_type = f"{platform}.{stream.name}"
        if event_type in existing:
            continue
        rules = rest.skeleton_rules(display_name, stream)
        compile_rules(rules)  # invariante: a versão 1 nunca nasce inválida
        definition = models.MappingDefinition(
            vendor=platform, event_type=event_type, ocsf_class_uid=stream.ocsf_class_uid,
            description=stream.description or f"{display_name} — {stream.name}",
        )
        db.add(definition)
        db.flush()
        version = models.MappingVersion(
            definition_id=definition.id, version_number=1,
            rules=json.dumps(rules, separators=(",", ":")),
            author_user_id=app_auth.persistable_user_id(user),
            commit_message=f"Esqueleto inicial do conector REST {event_type}",
            dsl_version=2,
        )
        db.add(version)
        db.flush()
        definition.current_version_id = version.id
        db.add(
            models.MappingAuditLog(
                mapping_definition_id=definition.id, mapping_version_id=version.id,
                action=mapping_audit.CREATE_VERSION,
                user_id=app_auth.persistable_user_id(user), username=user.username,
                user_role=user.role, detail=f"conector REST: stream {event_type} criado",
            )
        )
    db.flush()


def _audit(db: Session, request: Request, user: models.AppUser, action: str, detail: Dict[str, Any]) -> None:
    AuditService(db).log_event(
        action=action, endpoint=str(request.url.path), method=request.method, user=user,
        detail=json.dumps(detail, ensure_ascii=False), commit=False,
    )


def _reschedule(platform: str, integration_ids: List[int], removed: List[str]) -> None:
    from ..collectors.scheduler import register_integration_in_beat, remove_stream_entries

    remove_stream_entries(platform, removed, integration_ids)
    for integration_id in integration_ids:
        register_integration_in_beat(integration_id)


@router.get("", response_model=List[ConnectorRead])
def list_connectors(
    db: Session = Depends(database.get_session),
    user: models.AppUser = Depends(app_auth.require_permission(app_auth.Permission.MAPPING_READ)),
) -> List[ConnectorRead]:
    rows = db.query(models.RestConnector).order_by(models.RestConnector.display_name).all()
    platforms = [rest.platform_for(r.slug) for r in rows]
    if not platforms:
        return []
    query = (
        db.query(models.Integration.platform, func.count(models.Integration.id))
        .filter(models.Integration.platform.in_(platforms))
        .group_by(models.Integration.platform)
    )
    # Quantas integrações existem em outros clientes não é da conta de um usuário escopado.
    orgs = tenant.accessible_org_ids(user, db)
    if orgs is not None:
        query = query.filter(models.Integration.organization_id.in_(orgs))
    usage = {platform: int(count) for platform, count in query}
    definitions = _definitions(db, platforms)
    return [
        _read(r, usage.get(rest.platform_for(r.slug), 0), definitions, spec)
        for r in rows if (spec := _stored_spec(r)) is not None
    ]


@router.post("", response_model=ConnectorRead, status_code=status.HTTP_201_CREATED)
def create_connector(
    payload: ConnectorCreate,
    request: Request,
    db: Session = Depends(database.get_session),
    user: models.AppUser = Depends(require_connector_admin),
) -> ConnectorRead:
    if not SLUG_RE.match(payload.slug):
        raise ApiError(
            "rest_connector.invalid_slug", 422,
            messages={
                "pt": "Identificador inválido: use a-z, 0-9 e '_', começando por letra.",
                "en": "Invalid identifier: use a-z, 0-9 and '_', starting with a letter.",
                "es": "Identificador inválido: use a-z, 0-9 y '_', comenzando por letra.",
            },
        )
    spec = _checked(payload.spec)
    if db.query(models.RestConnector.id).filter_by(slug=payload.slug).first():
        raise _exists()
    row = models.RestConnector(
        slug=payload.slug, display_name=payload.display_name.strip(), description=payload.description,
        docs_url=payload.docs_url, spec=spec.model_dump_json(), revision=1,
        updated_by_user_id=app_auth.persistable_user_id(user),
    )
    db.add(row)
    try:
        db.flush()
        _ensure_mappings(db, row.slug, row.display_name, spec.streams, user)
        _audit(db, request, user, "rest_connector_create",
               {"slug": row.slug, "streams": [s.name for s in spec.streams]})
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _exists() from None
    rest.invalidate()
    return _read_one(db, row, spec)


@router.put("/{connector_id}", response_model=ConnectorRead)
def update_connector(
    connector_id: int,
    payload: ConnectorUpdate,
    request: Request,
    db: Session = Depends(database.get_session),
    user: models.AppUser = Depends(require_connector_admin),
) -> ConnectorRead:
    row = db.get(models.RestConnector, connector_id)
    if row is None:
        raise _not_found()
    spec = _checked(payload.spec)
    # Definição ilegível: a edição é o conserto, e não há o que comparar.
    before = _stored_spec(row) or spec
    platform = rest.platform_for(row.slug)
    integrations = (
        db.query(models.Integration.id, models.Integration.is_active)
        .filter(models.Integration.platform == platform).all()
    )

    def _needs(value: ConnectorSpec) -> tuple:
        return value.auth.type, value.auth.separate_host

    if integrations and _needs(before) != _needs(spec):
        # A credencial gravada é de outro formato: toda coleta passaria a falhar.
        raise ApiError(
            "rest_connector.auth_locked", 409,
            messages={
                "pt": "O tipo de autenticação não muda enquanto houver integração usando o conector.",
                "en": "The authentication type cannot change while integrations use the connector.",
                "es": "El tipo de autenticación no cambia mientras haya integraciones que usen el conector.",
            },
        )
    changed = db.execute(
        update(models.RestConnector)
        .where(models.RestConnector.id == connector_id,
               models.RestConnector.revision == payload.revision)
        .values(
            display_name=payload.display_name.strip(), description=payload.description,
            docs_url=payload.docs_url, spec=spec.model_dump_json(), revision=payload.revision + 1,
            updated_at=datetime.utcnow(), updated_by_user_id=app_auth.persistable_user_id(user),
        )
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        db.rollback()
        raise _conflict()
    kept = {s.name for s in spec.streams}
    removed = [s.name for s in before.streams if s.name not in kept]
    if removed and integrations:
        # Sem isto o stream retirado apareceria como coleta atrasada para sempre.
        db.query(models.CollectionState).filter(
            models.CollectionState.integration_id.in_([i.id for i in integrations]),
            models.CollectionState.stream.in_(removed),
        ).delete(synchronize_session=False)
    _ensure_mappings(db, row.slug, payload.display_name.strip(), spec.streams, user)
    _audit(db, request, user, "rest_connector_update",
           {"slug": row.slug, "revision": payload.revision + 1,
            "streams": sorted(kept), "removed_streams": removed})
    db.commit()
    db.refresh(row)
    rest.invalidate()
    _reschedule(platform, [i.id for i in integrations if i.is_active], removed)
    return _read_one(db, row, spec)


@router.delete("/{connector_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_connector(
    connector_id: int,
    request: Request,
    db: Session = Depends(database.get_session),
    user: models.AppUser = Depends(require_connector_admin),
) -> None:
    """Os mappings ficam: eles têm histórico, e recriar o conector os reaproveita."""
    row = db.get(models.RestConnector, connector_id)
    if row is None:
        raise _not_found()
    count = _usage(db, rest.platform_for(row.slug))
    if count:
        raise _in_use(count)
    _audit(db, request, user, "rest_connector_delete", {"slug": row.slug})
    db.delete(row)
    db.commit()
    rest.invalidate()


@router.post("/import-openapi")
def import_openapi(
    payload: ImportRequest,
    _: models.AppUser = Depends(require_connector_admin),
) -> Dict[str, Any]:
    """Lê o documento colado ou enviado. Nenhuma URL dele é aberta."""
    try:
        return openapi_import.import_document(payload.content)
    except openapi_import.OpenApiError as exc:
        messages = {
            "too_large": ("O documento passa de 5 MiB.", "The document is larger than 5 MiB.",
                          "El documento supera los 5 MiB."),
            "yaml_too_large": ("Documento YAML acima de 2 MiB. Converta para JSON.",
                               "YAML document larger than 2 MiB. Convert it to JSON.",
                               "Documento YAML de más de 2 MiB. Conviértalo a JSON."),
            "unreadable": ("O conteúdo não é JSON nem YAML válido.", "The content is not valid JSON or YAML.",
                           "El contenido no es JSON ni YAML válido."),
            "not_openapi": ("O documento não é OpenAPI 3 nem Swagger 2.",
                            "The document is not OpenAPI 3 or Swagger 2.",
                            "El documento no es OpenAPI 3 ni Swagger 2."),
        }[exc.code]
        raise ApiError(
            f"rest_connector.openapi_{exc.code}", 422,
            messages=dict(zip(("pt", "en", "es"), messages)),
        ) from None


@router.post("/preview", response_model=PreviewResponse)
async def preview_connector(
    payload: PreviewRequest,
    user: models.AppUser = Depends(require_connector_admin),
) -> PreviewResponse:
    retry_after = integration_rate_limiter.check_test(user.id)
    if retry_after is not None:
        raise HTTPException(
            status_code=429, detail="Too many connection test requests. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )
    spec = _checked(payload.spec)
    stream = next((s for s in spec.streams if s.name == payload.stream), None)
    if stream is None:
        raise ApiError(
            "rest_connector.stream_not_found", 422,
            messages={
                "pt": "O stream {stream} não está na definição.",
                "en": "Stream {stream} is not in the definition.",
                "es": "El stream {stream} no está en la definición.",
            },
            params={"stream": payload.stream},
        )
    try:
        async with asyncio.timeout(40):
            result = await rest.preview(spec, stream, payload.config)
    except rest.RestRateLimitedError:
        return PreviewResponse(ok=False, detail="HTTP 429")
    except aiohttp.ClientResponseError as exc:
        return PreviewResponse(ok=False, detail=f"HTTP {exc.status}")
    except (rest.RestResponseError, ValueError) as exc:
        return PreviewResponse(ok=False, detail=str(exc))
    except Exception as exc:  # noqa: BLE001 — erro de rede vira texto, nunca 500
        return PreviewResponse(ok=False, detail=network_guard.connection_error_text(exc))
    return PreviewResponse(ok=True, **result)
