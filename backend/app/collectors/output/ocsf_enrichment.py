"""Contexto do enriquecimento dentro do evento OCSF (``enrichments[]``).

O enriquecimento é escrito em ``_centralops.enrichment``, fora de ``normalized``,
para não mudar o evento depois de validado. Um destino que recebe só o OCSF
(``payload="ocsf"``, nano, Chronicle, Datadog, Security Lake) perdia esse contexto
inteiro. O OCSF já tem o lugar certo: o Base Event traz ``enrichments[]``, uma
lista de ``{name, value, data}`` em que ``name`` e ``value`` são o atributo
consultado e ``data`` é o que se descobriu sobre ele.

A montagem acontece NA SAÍDA, e não quando a regra casa, por causa da redação por
rota: ``value`` é lido do evento já redigido. Guardar o valor na hora de enriquecer
criaria uma cópia que a redação da rota não alcança.

As tags da política (``ti_known``, ``enrich_degraded``) vão para ``metadata.labels``.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Dict, List, Mapping, Optional

from ..normalize.dotpath import compile_source

logger = logging.getLogger(__name__)

__all__ = ["UNAVAILABLE", "ocsf_event"]

#: ``value`` é obrigatório no objeto enrichment, e nem sempre há um que possa sair: a
#: rota removeu o campo, ou ele só existe em ``raw``. O contexto segue sem ele.
UNAVAILABLE = "unavailable"

_MAX_NAME = 256

#: Enricher → ``enrichment.type``. Fora da lista, vale o próprio nome do enricher.
_TYPES: Mapping[str, str] = {
    "geoip": "location",
    "abuseipdb": "reputation",
    "greynoise": "reputation",
    "virustotal": "reputation",
    "otx": "threat_intelligence",
    "opencti": "threat_intelligence",
    "taxii": "threat_intelligence",
    "table_exact": "asset_context",
    "table_cidr": "asset_context",
}


@lru_cache(maxsize=1024)
def _resolver(key: str) -> Any:
    return compile_source(key)


def _attribute_value(normalized: Mapping[str, Any], key: str) -> str:
    """O valor consultado, lido SÓ do que este destino já recebe.

    ``raw`` não vai para um destino OCSF, então ninguém o redige pensando nele: um
    ``raw.user.email`` em claro apareceria ao lado do mesmo e-mail mascarado."""
    try:
        value = _resolver(key).search({"normalized": normalized})
    except Exception:  # noqa: BLE001 — a política validou a expressão; aqui é a saída
        return UNAVAILABLE
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return UNAVAILABLE
    return str(value) or UNAVAILABLE


def _pick(tree: Mapping[str, Any], path: str) -> Any:
    cur: Any = tree
    for part in path.split("."):
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(part)
    return cur


def _put(tree: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = tree
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = cur[part] = {}
        cur = nxt
    cur[parts[-1]] = value


def _build(normalized: Mapping[str, Any], enrichment: Mapping[str, Any]) -> List[Dict[str, Any]]:
    sources = enrichment.get("_sources")
    if not isinstance(sources, list):
        return []
    entries: List[Dict[str, Any]] = []
    claimed: set = set()
    # De trás para a frente: com ``overwrite``, o valor que ficou no campo é o da
    # ÚLTIMA regra, e creditá-lo à primeira seria proveniência falsa.
    for source in reversed(sources):
        if not isinstance(source, Mapping):
            continue
        key, fields = source.get("key"), source.get("fields")
        if not isinstance(key, str) or not isinstance(fields, list):
            continue  # evento gravado na fila por uma versão anterior
        data: Dict[str, Any] = {}
        for field in fields:
            if not isinstance(field, str) or field in claimed:
                continue
            claimed.add(field)
            value = _pick(enrichment, field)
            if value is not None:
                _put(data, field, value)
        if not data:
            continue
        enricher = str(source.get("enricher") or "unknown")
        entry: Dict[str, Any] = {
            "name": key.removeprefix("normalized.")[:_MAX_NAME],
            "value": _attribute_value(normalized, key),
            "type": _TYPES.get(enricher, enricher),
            "provider": enricher,
            "data": data,
        }
        detail = source.get("table") or source.get("rule")
        if detail:
            entry["short_desc"] = str(detail)
        entries.append(entry)
    entries.reverse()
    return entries


def _labels(metadata: Any, tags: Any) -> Optional[Dict[str, Any]]:
    """``metadata`` com as tags em ``labels``, ou ``None`` se não há o que juntar."""
    if not isinstance(metadata, Mapping) or not isinstance(tags, list):
        return None
    current = metadata.get("labels")
    labels = list(current) if isinstance(current, list) else []
    new = [t for t in tags if isinstance(t, str) and t not in labels]
    if not new:
        return None
    return {**metadata, "labels": labels + new}


def ocsf_event(envelope: Mapping[str, Any]) -> Mapping[str, Any]:
    """Envelope canônico → evento OCSF, com o enriquecimento em ``enrichments[]``.

    Sem enriquecimento devolve ``normalized`` POR REFERÊNCIA, sem custo. Com ele,
    uma cópia rasa: o envelope é o mesmo objeto para todos os destinos do evento,
    então nada aqui o altera.
    """
    normalized = envelope.get("normalized")
    if not isinstance(normalized, Mapping):
        return {}
    meta = envelope.get("_centralops")
    if not normalized or not isinstance(meta, Mapping):
        return normalized
    enrichment, tags = meta.get("enrichment"), meta.get("enrichment_tags")
    if not enrichment and not tags:
        return normalized
    try:
        entries = _build(normalized, enrichment) if isinstance(enrichment, Mapping) else []
        metadata = _labels(normalized.get("metadata"), tags)
    except Exception:  # noqa: BLE001 — contexto é observador: o evento sai sem ele
        logger.warning(
            "enriquecimento: evento entregue sem enrichments[]",
            extra={"event": "enrich.ocsf_projection_failed"},
            exc_info=True,
        )
        return normalized
    if not entries and metadata is None:
        return normalized
    event: Dict[str, Any] = dict(normalized)
    if entries:
        existing = event.get("enrichments")
        event["enrichments"] = (list(existing) if isinstance(existing, list) else []) + entries
    if metadata is not None:
        event["metadata"] = metadata
    return event
