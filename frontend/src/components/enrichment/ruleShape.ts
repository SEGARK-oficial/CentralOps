import type {
  EnricherCatalogItem,
  EnrichmentRule,
  EnrichmentSourceOption,
  EnrichmentTable,
} from "@/services/api"

/** Enrichers que consultam tabela do cliente, pelo prefixo do catálogo. */
export function usesTable(enricher: string): boolean {
  return enricher.startsWith("table_")
}

/** Cada consulta de tabela só lê o formato dela: chave exata ou faixa de rede. */
export function tableFits(enricher: string, table: Pick<EnrichmentTable, "match_mode">): boolean {
  return (enricher === "table_cidr") === (table.match_mode === "cidr")
}

/**
 * Consulta que não roda sem fonte: a que exige credencial, e a base local cujo
 * nome de arquivo mora na fonte. O servidor recusa as duas ao publicar.
 */
export function needsSource(enricher: EnricherCatalogItem | undefined): boolean {
  if (!enricher || usesTable(enricher.name)) return false
  return (
    (enricher.required_secrets?.length ?? 0) > 0 ||
    (enricher.config_schema?.required?.length ?? 0) > 0
  )
}

/**
 * Troca o que a regra consulta, sem carregar o que só valia para o anterior.
 *
 * Uma tabela ou fonte do provedor antigo continuaria na regra sem aparecer na
 * tela, e o servidor recusaria a publicação por um campo que não se vê.
 */
export function withEnricher(
  rule: EnrichmentRule,
  enricher: EnricherCatalogItem,
  options: { tables: EnrichmentTable[]; sources: EnrichmentSourceOption[] },
): EnrichmentRule {
  const tables = usesTable(enricher.name)
    ? options.tables.filter((tb) => tableFits(enricher.name, tb))
    : []
  const sources = needsSource(enricher)
    ? options.sources.filter((s) => s.enricher === enricher.name)
    : []
  const kinds = enricher.key_kinds ?? []
  // Só uma opção possível não é escolha: já vem preenchida.
  const pick = (names: string[], current?: string | null) =>
    current && names.includes(current) ? current : names.length === 1 ? names[0] : null
  const key = { ...rule.key }
  if (kinds.length > 0 && !kinds.includes(key.kind)) key.kind = kinds[0]
  // A caixa só faz sentido na tabela de chave exata, então sai junto com ela.
  const exact = enricher.name === "table_exact"
  if (exact || rule.enricher === "table_exact") {
    const normalize = withLower(key.normalize, exact)
    if (normalize) key.normalize = normalize
    else delete key.normalize
  }
  return {
    ...rule,
    enricher: enricher.name,
    table: pick(tables.map((tb) => tb.name), rule.table),
    source: pick(sources.map((s) => s.name), rule.source),
    key,
  }
}

/** Liga ou desliga só a caixa, preservando os outros ajustes da chave. */
export function withLower(normalize: string[] | undefined, on: boolean): string[] | undefined {
  const rest = (normalize ?? []).filter((n) => n !== "lower")
  const next = on ? [...rest, "lower"] : rest
  return next.length > 0 ? next : undefined
}

/** Primeiro `<prefixo>-N` livre: o servidor recusa dois nomes iguais. */
export function nextRuleId(existing: EnrichmentRule[], prefix: string): string {
  const taken = new Set(existing.map((r) => r.id))
  let n = existing.length + 1
  while (taken.has(`${prefix}-${n}`)) n += 1
  return `${prefix}-${n}`
}

export function blankRule(
  id: string,
  enricher: EnricherCatalogItem | undefined,
  options: { tables: EnrichmentTable[]; sources: EnrichmentSourceOption[] },
): EnrichmentRule {
  const rule: EnrichmentRule = {
    id,
    enricher: enricher?.name ?? "",
    key: { source: "normalized.src_endpoint.ip", kind: "ip" },
    outputs: [{ from: "", target: "_centralops.enrichment." }],
    tags: [],
    on_miss: "skip",
  }
  return enricher ? withEnricher(rule, enricher, options) : rule
}
