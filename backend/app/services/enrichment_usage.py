"""Quem usa cada tabela e cada fonte de enriquecimento.

A tela montava isto lendo só a política em vigor da primeira organização que
encontrava, e dizia "nenhuma regra usa" para tabela citada por política
desligada ou de outro cliente. Aqui a resposta sai da versão VIGENTE de todas
as políticas das organizações pedidas, com uma consulta só.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from ..db import models
from . import enrichment_inheritance as inheritance

UsageKey = Tuple[int, str, str]  # (organização, "table" | "source", nome)


def usage_index(db: Session, org_ids: Optional[Iterable[int]] = None) -> Dict[UsageKey, List[Dict[str, Any]]]:
    query = db.query(
        models.EnrichmentPolicy.id,
        models.EnrichmentPolicy.organization_id,
        models.EnrichmentPolicy.name,
        models.EnrichmentPolicy.enabled,
        models.EnrichmentPolicyVersion.rules,
    ).join(
        models.EnrichmentPolicyVersion,
        models.EnrichmentPolicyVersion.id == models.EnrichmentPolicy.current_version_id,
    )
    if org_ids is not None:
        query = query.filter(
            models.EnrichmentPolicy.organization_id.in_(sorted({int(o) for o in org_ids}))
        )
    index: Dict[UsageKey, List[Dict[str, Any]]] = {}
    for policy_id, org_id, name, enabled, raw in query.order_by(models.EnrichmentPolicy.name).all():
        try:
            document = json.loads(raw or "{}")
        except json.JSONDecodeError:
            continue
        rules = document.get("enrichment", document) if isinstance(document, dict) else document
        if not isinstance(rules, list):
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            for kind in ("table", "source"):
                value = rule.get(kind)
                if not value:
                    continue
                uses = index.setdefault((int(org_id), kind, str(value)), [])
                entry = next((u for u in uses if u["policy_id"] == str(policy_id)), None)
                if entry is None:
                    entry = {
                        "policy_id": str(policy_id),
                        "policy_name": str(name),
                        "organization_id": int(org_id),
                        "enabled": bool(enabled),
                        "rules": [],
                    }
                    uses.append(entry)
                entry["rules"].append(str(rule.get("id") or ""))
    return index


def orgs_of_source(db: Session, source: models.EnrichmentSource) -> List[int]:
    """Organizações atendidas pela fonte, com a dona."""
    shared = {
        int(o)
        for (o,) in db.query(models.EnrichmentSourceOrg.organization_id)
        .filter(models.EnrichmentSourceOrg.source_id == source.id)
        .all()
    }
    return sorted(shared | {int(source.organization_id)})


def source_uses(
    db: Session,
    source: models.EnrichmentSource,
    index: Optional[Dict[UsageKey, List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Políticas que usam ESTA fonte, na dona e nas filhas que a herdaram.

    Uma filha que cita o mesmo nome mas tem fonte própria não conta: a regra
    dela resolve para a própria, e apagar esta não muda nada lá.
    """
    orgs = orgs_of_source(db, source)
    if index is None:
        index = usage_index(db, orgs)
    name = str(source.name)
    out: List[Dict[str, Any]] = []
    for org_id in orgs:
        uses = index.get((org_id, "source", name))
        if not uses:
            continue
        if org_id != int(source.organization_id):
            resolved = inheritance.resolve_sources(db, org_id, [name]).get(name)
            if resolved is None or str(resolved.id) != str(source.id):
                continue
        out.extend(uses)
    return out
