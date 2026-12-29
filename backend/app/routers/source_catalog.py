"""Catálogo pesquisável de fontes: o que cada fonte coleta e que campos ela traz.

``GET /api/source-catalog?q=user.name`` responde "onde encontro este campo?" juntando o
que já existe no banco: streams do registry, regras do mapping atual, campos que a fonte
trouxe e nenhum mapping consome (drift) e as integrações visíveis a quem pergunta.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional, Tuple

import redis.asyncio as redis_async
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..collectors import registry
from ..collectors.normalize import sample_reservoir
from ..collectors.normalize.ocsf.classes import class_name_for
from ..core import auth as app_auth
from ..core import tenant
from ..core.config import settings
from ..db import database, models

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/source-catalog", tags=["source-catalog"])

#: Campos mostrados por fonte. A contagem total vai à parte.
_MAX_MATCHES = 12
#: Teto de campos de drift lidos por consulta.
_MAX_DRIFT_ROWS = 5000
#: Pares (org, stream) consultados no Redis para contar amostras.
_MAX_SAMPLE_KEYS = 2000


class FieldMatch(BaseModel):
    #: Campo do produto; ``None`` quando o mapping grava valor fixo.
    source: Optional[str]
    #: Campo OCSF; ``None`` quando nenhum mapping consome o campo.
    target: Optional[str]
    mapped: bool


class CatalogEntry(BaseModel):
    platform: str
    display_name: str
    category: str
    description: str
    icon_id: Optional[str]
    docs_url: Optional[str]
    transport: str
    stream: str
    event_type: str
    ocsf_class_uid: Optional[int]
    ocsf_class_name: Optional[str]
    definition_id: Optional[str]
    mapped_fields: int
    unmapped_fields: int
    integrations: int
    #: ``None`` = Redis fora; a tela não pode dizer "sem amostra" sem saber.
    samples: Optional[int]
    matches: List[FieldMatch]
    match_count: int


class CatalogResponse(BaseModel):
    entries: List[CatalogEntry]
    total: int
    categories: List[str]


@lru_cache(maxsize=512)
def _rule_fields(version_id: str, rules_json: str) -> Tuple[Tuple[Optional[str], str], ...]:
    """``(source, target)`` de uma versão. Versão é imutável, então o cache não vence."""
    try:
        payload = json.loads(rules_json)
    except ValueError:
        return ()
    rules = payload.get("rules") if isinstance(payload, dict) else payload
    out = []
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict) and rule.get("target"):
            source = rule.get("source")
            target = str(rule["target"]).removeprefix("normalized.")
            out.append((source if isinstance(source, str) else None, target))
    return tuple(dict.fromkeys(out))


def _load(db: Session, user: models.AppUser) -> Dict[str, Any]:
    orgs = tenant.accessible_org_ids(user, db)
    definition, version = models.MappingDefinition, models.MappingVersion
    mappings = {
        (vendor, event_type): (def_id, class_uid, version_id, rules)
        for def_id, vendor, event_type, class_uid, version_id, rules in db.query(
            definition.id, definition.vendor, definition.event_type, definition.ocsf_class_uid,
            version.id, version.rules,
        ).outerjoin(version, version.id == definition.current_version_id)
    }
    integration = models.Integration
    usage = db.query(
        integration.platform, integration.organization_id, func.count(integration.id)
    ).filter(integration.is_active.is_(True), integration.kind == "tenant")
    unknown = models.UnknownField
    drift = db.query(unknown.vendor, unknown.event_type, unknown.field_path).filter(
        unknown.status == "new"
    )
    if orgs is not None:
        usage = usage.filter(integration.organization_id.in_(orgs))
        drift = drift.filter(unknown.organization_id.in_(orgs))
    counts: Dict[str, int] = defaultdict(int)
    platform_orgs: Dict[str, List[int]] = defaultdict(list)
    for platform, org_id, count in usage.group_by(integration.platform, integration.organization_id):
        counts[platform] += int(count)
        platform_orgs[platform].append(int(org_id))
    fields: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for vendor, event_type, path in drift.distinct().order_by(unknown.field_path).limit(_MAX_DRIFT_ROWS):
        fields[(vendor, event_type)].append(path)
    return {"mappings": mappings, "counts": counts, "orgs": platform_orgs, "drift": fields,
            "platforms": registry.all_platforms(),
            "streams": registry.all_registrations()}


def _entries(data: Dict[str, Any], q: str, category: Optional[str], only: str) -> List[CatalogEntry]:
    terms = q.lower().split()
    platforms = {p.platform: p for p in data["platforms"] if not p.base_platform}
    out: List[CatalogEntry] = []
    seen = set()
    for reg in data["streams"]:
        plat = platforms.get(reg.platform)
        if plat is None or (category and plat.category != category):
            continue
        event_type = getattr(reg.collector_cls, "event_type", "") or f"{reg.platform}.{reg.stream}"
        if (reg.platform, reg.stream) in seen:
            continue
        seen.add((reg.platform, reg.stream))
        key = (reg.platform, event_type)
        def_id, class_uid, version_id, rules = data["mappings"].get(key, (None, None, None, None))
        mapped = _rule_fields(version_id, rules) if version_id else ()
        loose = data["drift"].get(key, [])
        if only == "in_use" and not data["counts"].get(reg.platform):
            continue
        if only == "unmapped" and not loose:
            continue
        class_name = class_name_for(class_uid) if class_uid is not None else None
        about = " ".join(
            [plat.display_name, plat.platform, plat.category, plat.description or "", reg.stream,
             event_type, class_name or "", str(class_uid if class_uid is not None else "")]
        ).lower()
        # Palavra que descreve a fonte escolhe a fonte; a que sobra procura campo.
        field_terms = [t for t in terms if t not in about]
        matches: List[FieldMatch] = []
        if terms:
            wanted = field_terms or terms
            matches = [
                FieldMatch(source=s, target=t, mapped=True) for s, t in mapped
                if all(w in f"{s or ''} {t}".lower() for w in wanted)
            ] + [
                FieldMatch(source=path, target=None, mapped=False) for path in loose
                if all(w in path.lower() for w in wanted)
            ]
            if field_terms and not matches:
                continue
        out.append(
            CatalogEntry(
                platform=plat.platform, display_name=plat.display_name, category=plat.category,
                description=plat.description or "", icon_id=plat.icon_id, docs_url=plat.docs_url,
                transport=plat.transport, stream=reg.stream, event_type=event_type,
                ocsf_class_uid=class_uid, ocsf_class_name=class_name, definition_id=def_id,
                mapped_fields=len({s for s, _ in mapped if s}), unmapped_fields=len(loose),
                integrations=data["counts"].get(reg.platform, 0), samples=0,
                matches=matches[:_MAX_MATCHES], match_count=len(matches),
            )
        )
    # Quem tem o campo pesquisado vem antes; depois, o que o cliente já usa.
    out.sort(key=lambda e: (-bool(e.match_count), -bool(e.integrations), e.display_name.lower(), e.stream))
    return out


async def _count_samples(entries: List[CatalogEntry], platform_orgs: Dict[str, List[int]]) -> None:
    keys = [
        (entry, sample_reservoir._key(org, entry.platform, entry.event_type))
        for entry in entries for org in platform_orgs.get(entry.platform, ())
    ][:_MAX_SAMPLE_KEYS]
    if not keys:
        return
    client = redis_async.from_url(
        settings.REDIS_URL or "redis://localhost:6379/0", socket_connect_timeout=2, socket_timeout=2
    )
    try:
        pipe = client.pipeline(transaction=False)
        for _, key in keys:
            pipe.llen(key)
        for (entry, _), size in zip(keys, await pipe.execute()):
            entry.samples = (entry.samples or 0) + int(size)
    except Exception:  # noqa: BLE001 — o catálogo vale sem a contagem
        logger.warning("source_catalog: Redis indisponível para contar amostras", exc_info=True)
        for entry, _ in keys:
            entry.samples = None
    finally:
        await client.aclose()


@router.get("", response_model=CatalogResponse)
async def search_catalog(
    q: str = Query("", max_length=200),
    category: Optional[str] = Query(None, max_length=100),
    only: Literal["all", "in_use", "unmapped"] = "all",
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(database.get_session),
    user: models.AppUser = Depends(app_auth.require_permission(app_auth.Permission.MAPPING_READ)),
) -> CatalogResponse:
    data = await run_in_threadpool(_load, db, user)
    entries = await run_in_threadpool(_entries, data, q, category, only)
    page = entries[offset : offset + limit]
    await _count_samples(page, data["orgs"])
    return CatalogResponse(
        entries=page, total=len(entries),
        categories=sorted({p.category for p in data["platforms"] if not p.base_platform}),
    )
