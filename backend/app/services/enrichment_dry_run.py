"""Teste a seco: o que cada regra faria com um evento, sem publicar.

A resposta antiga somava contadores, e uma regra que não respondia por falta de
tabela sumia dela. Aqui cada regra sai com um veredito e um motivo. Com a
organização informada, as tabelas publicadas DELA entram no teste pela mesma
carga do motor, então o resultado é o que a coleta faria.

Consulta externa não é feita: gastaria cota e mandaria o indicador para fora a
cada clique. A regra volta como "não testada", e a conexão se confere no teste
da fonte.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Mapping, Optional, Tuple

from sqlalchemy.orm import Session

from ..collectors.enrich import registry as enrich_registry
from ..collectors.enrich.applier import (
    ApplyStats,
    apply as apply_enrichment,
    evaluate_when,
    extract_key,
)
from ..collectors.enrich.contract import EnrichContext
from ..collectors.enrich.dsl import CompiledEnrichRule, CompiledPolicy
from ..collectors.enrich.runtime import DictLookupTable, TableResolution
from ..db import models
from . import enrichment_inheritance as inheritance
from .enrichment_policy_check import needs_source, uses_table

logger = logging.getLogger(__name__)

#: Teto da carga de uma tabela no teste. Uma base presa não pode prender a tela.
_LOAD_TIMEOUT_S = 15.0

#: A carga lê do banco ou do disco numa thread, e o fim de um laço asyncio espera
#: as threads dele. Com o laço aqui dentro, quem espera é esta fila, e a tela sai no
#: prazo. Duas vagas: cada carga pode pôr uma tabela inteira na memória da API.
_LOADERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="enrich-dry-run")

HIT, MISS, NOT_APPLICABLE, NOT_TESTED, ERROR = (
    "hit", "miss", "not_applicable", "not_tested", "error",
)


def _get(root: Any, path: Tuple[str, ...]) -> Any:
    for part in path:
        if not isinstance(root, Mapping):
            return None
        root = root.get(part)
    return root


def _table_gap(db: Session, org_id: int, rule: CompiledEnrichRule) -> Optional[str]:
    if not rule.table:
        return "table_not_chosen"
    row = (
        db.query(models.EnrichmentTable.current_version_id)
        .filter(
            models.EnrichmentTable.organization_id == org_id,
            models.EnrichmentTable.name == rule.table,
        )
        .first()
    )
    if row is None:
        return "table_missing"
    return None if row[0] else "table_unpublished"


def _load_local(
    db: Session, org_id: int, rule: CompiledEnrichRule
) -> Tuple[Optional[Any], Optional[str]]:
    """``(tabela, motivo)``: a carga do motor, com motivo quando não dá."""
    reg = enrich_registry.get(rule.enricher)
    if reg is None:
        return None, "load_failed"
    if reg.caps.egress != "none":
        # Base local alimentada por um servidor externo: carregá-la é consultar.
        return None, "external"
    if uses_table(rule.enricher):
        gap = _table_gap(db, org_id, rule)
        if gap:
            return None, gap
    if not rule.source and needs_source(rule.enricher):
        return None, "source_required"
    config: Dict[str, Any] = {}
    if rule.source:
        source = inheritance.resolve_sources(db, org_id, [rule.source]).get(rule.source)
        if source is not None:
            try:
                config = json.loads(source.config or "{}")
            except json.JSONDecodeError:
                config = {}
    ctx = EnrichContext(
        organization_id=int(org_id), config=config, secret_ref=None, table=rule.table
    )
    # O contexto da requisição (id de correlação, idioma, alcance de rede) não
    # atravessa para outra thread sozinho.
    request = contextvars.copy_context()
    loading = _LOADERS.submit(
        request.run, lambda: asyncio.run(reg.factory(config).load(ctx))
    )
    try:
        table = loading.result(timeout=_LOAD_TIMEOUT_S)
    except FileNotFoundError:
        return None, "local_base_missing"
    except Exception:  # noqa: BLE001 — o motivo vai para a tela, o detalhe para o log
        loading.cancel()  # ainda na fila: ninguém mais espera por ela
        logger.info(
            "enrichment: teste a seco não carregou a base da regra %s", rule.rule_id,
            exc_info=True,
        )
        return None, "load_failed"
    return table, None


def run(
    compiled: CompiledPolicy,
    envelope: Dict[str, Any],
    *,
    manual_tables: Mapping[str, Mapping[str, Any]],
    db: Optional[Session] = None,
    organization_id: Optional[int] = None,
) -> Tuple[ApplyStats, List[Dict[str, Any]]]:
    """Aplica as regras em ordem sobre ``envelope`` (mutado) e conta cada uma.

    Regra a regra, e não a política inteira de uma vez, porque a condição de uma
    regra lê a marca que a anterior gravou: o veredito só é fiel na ordem.
    """
    stats = ApplyStats()
    cache: Dict[Tuple[str, Optional[str], Optional[str]], Tuple[Optional[Any], Optional[str]]] = {}
    report: List[Dict[str, Any]] = []

    for index, rule in enumerate(compiled.rules):
        row: Dict[str, Any] = {
            "rule_id": rule.rule_id,
            "rule_index": index,
            "enricher": rule.enricher,
            "table": rule.table,
            "source": rule.source,
            "key_path": rule.key_source_str,
            "key": None,
            "status": NOT_APPLICABLE,
            "reason": None,
            "written": [],
            "missing_fields": [],
        }
        report.append(row)

        if rule.when is not None and not evaluate_when(rule.when, envelope):
            row["reason"] = "condition_false"
            continue
        key = extract_key(envelope, rule)
        if key is None:
            row["reason"] = "key_missing"
            continue
        row["key"] = key

        table: Optional[Any] = None
        reason: Optional[str] = None
        if rule.mode == "remote":
            reason = "external"
        elif rule.rule_id in manual_tables:
            table = DictLookupTable(manual_tables[rule.rule_id])
        elif organization_id is not None and db is not None:
            slot = (rule.enricher, rule.table, rule.source)
            if slot not in cache:
                cache[slot] = _load_local(db, organization_id, rule)
            table, reason = cache[slot]
        else:
            reason = "no_table_content"

        if table is None:
            row["status"], row["reason"] = NOT_TESTED, reason
            if rule.mode != "remote":
                # Mantém a contagem antiga: regra local sem conteúdo é "skipped".
                apply_enrichment(envelope, [rule], TableResolution({}), stats)
            continue

        before = (dict(stats.hits), dict(stats.errors))
        apply_enrichment(envelope, [rule], TableResolution({rule.rule_id: table}), stats)
        if stats.errors.get(rule.rule_id, 0) > before[1].get(rule.rule_id, 0):
            row["status"] = ERROR
            row["reason"] = "ambiguous" if rule.on_multi == "error" else "lookup_error"
            continue
        if stats.hits.get(rule.rule_id, 0) == before[0].get(rule.rule_id, 0):
            row["status"] = MISS
            row["reason"] = _miss_reason(table, key)
            row["written"] = _written(envelope, rule, None)
            continue

        row["status"] = HIT
        found = table.lookup(key)
        first = found[0] if isinstance(found, list) and found else found
        fields = first if isinstance(first, Mapping) else {}
        row["missing_fields"] = [o.from_field for o in rule.outputs if o.from_field not in fields]
        row["written"] = _written(envelope, rule, fields)
        if row["missing_fields"]:
            row["reason"] = "field_missing"
    return stats, report


def _miss_reason(table: Any, key: str) -> str:
    if getattr(table, "entry_count", 1) == 0:
        return "table_empty"
    lowered = key.strip().lower()
    if lowered != key and table.lookup(lowered):
        # A carga da tabela exata guarda as chaves em minúsculas; quem não
        # normaliza a chave do evento nunca acha um nome com maiúscula.
        return "case_mismatch"
    return "no_match"


def _written(
    envelope: Mapping[str, Any], rule: CompiledEnrichRule, fields: Optional[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for output in rule.outputs:
        if fields is not None and output.from_field not in fields:
            continue
        if fields is None and not (rule.on_miss == "default" and output.has_default):
            continue
        value = _get(envelope, output.target_path)
        if value is not None:
            out.append({"target": ".".join(output.target_path), "value": value})
    return out
