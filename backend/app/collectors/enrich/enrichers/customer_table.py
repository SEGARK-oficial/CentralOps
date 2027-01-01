"""Enrichers de **tabela do cliente** — ``table_exact`` e ``table_cidr``.

São as fontes mais baratas de valor do catálogo (ADR-LOCAL-0002 §7, Fase 2): não
dependem de nenhum terceiro, não têm rate limit, não têm licença, não fazem egresso —
e resolvem o que o cliente mais pede, que é ver o próprio contexto no evento:
criticidade do ativo, site, zona de rede, allowlist de scanner autorizado, watchlist
de desligamento.

``table_exact``
    Igualdade de chave. Dict — O(1).

``table_cidr``
    **Longest-prefix** por índice de prefixos (:mod:`..radix`). Com ``10.0.0.0/16`` → matriz
    e ``10.0.5.0/24`` → filial, sondar ``10.0.5.7`` devolve a FILIAL. Nem Vector nem
    Cribl fazem isso nativamente; é o diferencial mais concreto do catálogo.

**Escopo por organização é estrutural, não configurável.** A tabela é resolvida por
``(organization_id, name)`` — nunca por nome só. É a diferença que fez o ADR descartar
estender a DSL de mapping: ``MappingDefinition`` não tem ``organization_id``, e um CMDB
de cliente numa tabela global vazaria entre tenants.

**Versionamento e ponto-no-tempo.** A carga resolve pelo PONTEIRO
``current_version_id`` — nunca por "maior version_number", porque rollback re-aponta
para uma versão ANTIGA. Com ``ctx.as_of`` preenchido (reprocessamento/backfill),
resolve a versão vigente NAQUELA data: enriquecer eventos de maio com o inventário de
agosto produz atribuição errada, e é o erro que o Tenzir resolve com *time-travel*.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Mapping, Optional

from pydantic import BaseModel

from ... import config_snapshot
from ..contract import EnrichContext, EnricherCapabilities, EnricherRegistration
from ..radix import RadixTree
from ..registry import register
from ..runtime import DictLookupTable
from ..sizing import measure_table_bytes

logger = logging.getLogger(__name__)


class CustomerTableConfig(BaseModel):
    """Sem config: tudo o que o enricher precisa vem da regra (``table``) e do ctx."""

    model_config = {"extra": "forbid"}


class _RadixLookupTable:
    """:class:`~..contract.LookupTable` sobre o índice de prefixos. Pura."""

    __slots__ = ("_tree", "_invalid", "_bytes")

    def __init__(self, tree: RadixTree, invalid: int, approx_bytes: int) -> None:
        self._tree = tree
        self._invalid = invalid
        self._bytes = approx_bytes

    def lookup(self, key: str) -> Optional[Mapping[str, Any]]:
        return self._tree.search(key)

    @property
    def entry_count(self) -> int:
        return self._tree.entry_count

    @property
    def approx_bytes(self) -> int:
        return self._bytes

    @property
    def invalid_rows(self) -> int:
        return self._invalid


#: Versão vigente de uma tabela que ainda não tinha nenhuma em ``as_of``.
_BEFORE_FIRST = "antes-da-primeira"


def _query_version(ctx: EnrichContext) -> Optional[str]:
    """Id da versão vigente, ``""`` se a tabela não tem nenhuma, ``None`` se não existe.

    Ausência é valor, não exceção, para o snapshot de configuração guardá-la: uma regra
    que cita tabela apagada pagaria um SELECT por lote."""
    from ....db import database, models

    with database.SessionLocal() as db:
        table = (
            db.query(models.EnrichmentTable)
            .filter(
                models.EnrichmentTable.organization_id == ctx.organization_id,
                models.EnrichmentTable.name == ctx.table,
            )
            .first()
        )
        if table is None:
            return None
        if ctx.as_of is None:
            return str(table.current_version_id or "")

        # Ponto-no-tempo: a versão vigente NA DATA do evento. ``as_of`` é epoch
        # em ms (mesma unidade de ``timestamp_t`` do OCSF).
        from datetime import datetime, timezone

        moment = datetime.fromtimestamp(ctx.as_of / 1000.0, tz=timezone.utc).replace(
            tzinfo=None
        )
        historical = (
            db.query(models.EnrichmentTableVersion.id)
            .filter(
                models.EnrichmentTableVersion.table_id == table.id,
                models.EnrichmentTableVersion.created_at <= moment,
            )
            .order_by(models.EnrichmentTableVersion.created_at.desc())
            .first()
        )
        return str(historical[0]) if historical is not None else _BEFORE_FIRST


def current_version(ctx: EnrichContext) -> str:
    """Versão da tabela citada pela regra, com o prazo do snapshot de configuração.

    Resolve pelo PONTEIRO ``current_version_id``. Levanta se não há o que carregar: o
    runtime trata como "regra não respondida", NÃO como miss, porque a distinção é o que
    impede um ``miss_rate`` de 100% de parecer problema de dado quando é de config."""
    if not ctx.table:
        raise ValueError("a regra exige o campo 'table' com o nome da tabela")
    version = config_snapshot.read(
        "enrichment_table",
        (ctx.organization_id, ctx.table, ctx.as_of),
        lambda: _query_version(ctx),
    )
    if version is None:
        raise LookupError(
            f"tabela de enriquecimento {ctx.table!r} não existe na org {ctx.organization_id}"
        )
    if not version:
        raise LookupError(
            f"tabela {ctx.table!r} (org {ctx.organization_id}) não tem versão "
            "vigente — publique uma versão antes de referenciá-la numa política"
        )
    return version


def _load_rows(ctx: EnrichContext) -> Dict[str, Any]:
    """Conteúdo da versão vigente da tabela da ORG. Síncrono: chamar em thread."""
    from ....db import database, models

    version_id = current_version(ctx)
    if version_id == _BEFORE_FIRST:
        # Evento anterior à PRIMEIRA versão da tabela. Cair na versão corrente seria o
        # erro que ``as_of`` existe para evitar; devolver vazio é a resposta honesta
        # ("não havia inventário nessa data").
        logger.info(
            "enrich: tabela %r não tinha versão em as_of=%s — nada a enriquecer neste evento",
            ctx.table, ctx.as_of,
            extra={"event": "enrich.table_before_first_version"},
        )
        return {}
    with database.SessionLocal() as db:
        found = (
            db.query(models.EnrichmentTableVersion.rows)
            .filter(models.EnrichmentTableVersion.id == version_id)
            .first()
        )
        if found is None:
            raise LookupError(
                f"tabela {ctx.table!r}: current_version_id {version_id!r} aponta "
                "para uma versão inexistente"
            )
        raw = found[0]

    try:
        rows = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"tabela {ctx.table!r}: conteúdo não é JSON válido: {exc}") from exc
    if not isinstance(rows, dict):
        raise ValueError(
            f"tabela {ctx.table!r}: conteúdo deve ser objeto {{chave: {{campo: valor}}}}, "
            f"recebeu {type(rows).__name__}"
        )
    return rows


_EXACT_CAPS = EnricherCapabilities(
    # Todos os kinds: a tabela do cliente pode ser chaveada por qualquer coisa —
    # hostname, usuário, hash, CVE. É o enricher genérico do catálogo.
    key_kinds=frozenset({"ip", "domain", "url", "file_hash", "cve", "mac", "user", "container_id"}),
    mode="local",
    supports_bulk=True,
    p99_budget_ms=2_000.0,
    suggested_ttl_s=3600,
    suggested_negative_ttl_s=300,
    emits_pii=False,
    license="dado do cliente",
    redistributable=False,
    egress="none",
)

_CIDR_CAPS = EnricherCapabilities(
    key_kinds=frozenset({"ip"}),
    mode="local",
    supports_bulk=True,
    p99_budget_ms=2_000.0,
    suggested_ttl_s=3600,
    suggested_negative_ttl_s=300,
    emits_pii=False,
    license="dado do cliente",
    redistributable=False,
    egress="none",
)


class ExactTableEnricher:
    """Lookup por igualdade sobre a tabela versionada da org."""

    caps = _EXACT_CAPS

    def __init__(self, config: Mapping[str, Any]) -> None:
        CustomerTableConfig(**dict(config or {}))

    async def load(self, ctx: EnrichContext) -> DictLookupTable:
        return await asyncio.to_thread(self._build, ctx)

    @staticmethod
    def _build(ctx: EnrichContext) -> DictLookupTable:
        rows = _load_rows(ctx)
        # Chaves normalizadas em minúsculas no CARREGAMENTO. As duas pontas têm de
        # concordar: a regra declara ``normalize: ["lower"]`` do lado do evento, e
        # divergir aqui produz miss de 100% sem erro nenhum. O tamanho é o das linhas
        # como publicadas, que foi o que a API mediu ao aceitá-las.
        return DictLookupTable(
            {str(k).strip().lower(): v for k, v in rows.items()},
            approx_bytes=measure_table_bytes(rows, "exact"),
        )


class CidrTableEnricher:
    """Lookup por **longest-prefix** sobre a tabela versionada da org."""

    caps = _CIDR_CAPS

    def __init__(self, config: Mapping[str, Any]) -> None:
        CustomerTableConfig(**dict(config or {}))

    async def load(self, ctx: EnrichContext) -> _RadixLookupTable:
        return await asyncio.to_thread(self._build, ctx)

    @staticmethod
    def _build(ctx: EnrichContext) -> _RadixLookupTable:
        rows = _load_rows(ctx)
        tree, invalid = RadixTree.from_rows(rows)
        if invalid:
            # Linha inválida é contada, nunca silenciada: sem este log o operador
            # vê "meu CIDR não casa" e não tem como saber que a linha foi descartada.
            logger.warning(
                "enrich: tabela %r tem %d linha(s) com CIDR inválido — ignoradas "
                "(%d prefixo(s) carregado(s))",
                ctx.table, invalid, tree.entry_count,
                extra={"event": "enrich.table_invalid_rows", "table": ctx.table},
            )
        return _RadixLookupTable(tree, invalid, measure_table_bytes(rows, "cidr"))


_COMMON_OUTPUTS = {
    "*": "Qualquer campo presente no valor da linha da tabela (definido pelo cliente)",
}

register(
    EnricherRegistration(
        name="table_exact",
        factory=lambda cfg: ExactTableEnricher(cfg),
        caps=_EXACT_CAPS,
        config_schema=CustomerTableConfig,
        label="Tabela do cliente (chave exata)",
        category="Tabela do cliente",
        description=(
            "Sua própria tabela de contexto, versionada na UI e casada por "
            "igualdade de chave. Sem rede, sem terceiros, sem rate limit."
        ),
        icon_id="table",
        tier="beta",
        order=1,
        # Vazio de propósito: os campos são definidos pelo cliente na tabela, então o
        # compilador da DSL não pode validar `from` contra uma lista fechada.
        output_fields={},
        table_version=current_version,
    )
)

register(
    EnricherRegistration(
        name="table_cidr",
        factory=lambda cfg: CidrTableEnricher(cfg),
        caps=_CIDR_CAPS,
        config_schema=CustomerTableConfig,
        label="Tabela do cliente (CIDR, prefixo mais específico)",
        category="Tabela do cliente",
        description=(
            "Plano de endereçamento, inventário de rede ou lista de bloqueio em CIDR, "
            "casados pelo prefixo MAIS ESPECÍFICO. Com 10.0.0.0/16 e 10.0.5.0/24 na "
            "tabela, o IP 10.0.5.7 recebe o /24."
        ),
        icon_id="network",
        tier="beta",
        order=2,
        output_fields={},
        table_version=current_version,
    )
)
