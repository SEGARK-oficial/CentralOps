"""Evento REAL de uma organização, normalizado como a coleta o normalizaria.

O reservatório de amostras guarda o evento bruto do fornecedor. As regras de
enriquecimento leem ``normalized.*``, que só existe depois do mapeamento, então
testar com o bruto faz toda regra parecer quebrada. Aqui a amostra passa pelo
mapeamento vigente e vira o mesmo envelope que o coletor monta.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..collectors.normalize import sample_reservoir
from ..collectors.normalize.engine import apply_compiled, compile_rules
from ..collectors.normalize.envelope import EnvelopeContext, build_envelope
from ..collectors.normalize.exceptions import MappingError
from ..core.config import settings
from ..db import models

logger = logging.getLogger(__name__)

#: Amostras lidas para achar uma que o mapeamento aceite. As primeiras podem ser
#: de um tipo que ele recusa; ler o reservatório inteiro não compensa.
_TRIES = 20


def _redis():
    import redis.asyncio as redis_async

    return redis_async.from_url(
        settings.REDIS_URL or "redis://localhost:6379/0",
        decode_responses=True,
        socket_timeout=3,
        socket_connect_timeout=3,
    )


def event_types(db: Session, org_id: int) -> List[Tuple[str, str]]:
    """Pares ``(fornecedor, tipo)`` das integrações ATIVAS desta organização."""
    platforms = {
        p
        for (p,) in db.query(models.Integration.platform)
        .filter(
            models.Integration.is_active.is_(True),
            models.Integration.organization_id == org_id,
        )
        .distinct()
        .all()
        if p
    }
    if not platforms:
        return []
    rows = (
        db.query(models.MappingDefinition.vendor, models.MappingDefinition.event_type)
        .filter(models.MappingDefinition.vendor.in_(platforms))
        .order_by(models.MappingDefinition.vendor, models.MappingDefinition.event_type)
        .all()
    )
    return [(str(v), str(t)) for v, t in rows]


async def count_samples(
    org_id: int, pairs: List[Tuple[str, str]]
) -> Optional[Dict[Tuple[str, str], int]]:
    """Quantas amostras há de cada par; ``None`` se o Redis não respondeu."""
    client = _redis()
    try:
        await client.ping()
        return {
            (vendor, event_type): await sample_reservoir.size(client, org_id, vendor, event_type)
            for vendor, event_type in pairs
        }
    except Exception:  # noqa: BLE001
        logger.debug("enrichment: reservatório de amostras indisponível", exc_info=True)
        return None
    finally:
        await client.aclose()


async def read_raw(org_id: int, vendor: str, event_type: str) -> Optional[List[dict]]:
    client = _redis()
    try:
        return await sample_reservoir.peek_strict(
            client, org_id, vendor, event_type, limit=_TRIES
        )
    except Exception:  # noqa: BLE001
        logger.debug("enrichment: falha lendo amostra", exc_info=True)
        return None
    finally:
        await client.aclose()


def normalize(
    db: Session, org_id: int, vendor: str, event_type: str, samples: List[dict]
) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[int]]:
    """``(envelope, motivo, versão do mapeamento)``."""
    definition = (
        db.query(models.MappingDefinition)
        .filter(
            models.MappingDefinition.vendor == vendor,
            models.MappingDefinition.event_type == event_type,
        )
        .first()
    )
    version = (
        db.get(models.MappingVersion, definition.current_version_id)
        if definition is not None and definition.current_version_id
        else None
    )
    if version is None:
        return None, "no_mapping", None
    number = int(getattr(version, "version_number", 0) or 0) or None
    try:
        compiled = compile_rules(
            json.loads(version.rules), getattr(version, "dsl_version", None)
        )
    except (MappingError, TypeError, ValueError):
        return None, "mapping_invalid", number

    integration = (
        db.query(models.Integration)
        .filter(
            models.Integration.organization_id == org_id,
            models.Integration.platform == vendor,
            models.Integration.is_active.is_(True),
        )
        .order_by(models.Integration.id)
        .first()
    )
    org = db.get(models.Organization, org_id)
    for raw in samples:
        try:
            applied = apply_compiled(compiled, raw)
        except MappingError:
            continue
        envelope = build_envelope(
            applied.reduced_raw or raw,
            applied.output,
            EnvelopeContext(
                vendor=vendor,
                integration_id=int(integration.id) if integration else 0,
                customer_id=org_id,
                customer_name=getattr(org, "name", None),
                organization_slug=getattr(org, "slug", None),
                stream=event_type,
                event_type=event_type,
                mapping_version_id=str(version.id),
                organization_id=org_id,
            ),
        )
        return json.loads(json.dumps(envelope, default=str)), None, number
    return None, "mapping_rejected", number
