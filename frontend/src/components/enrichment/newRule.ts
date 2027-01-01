/** Regra a criar ao abrir o editor, com a tabela ou a fonte já escolhida. */
export interface NewRule {
  enricher: string
  table?: string
  source?: string
}

export function newRulePath(policyId: string, rule: NewRule): string {
  const qs = new URLSearchParams({ add: rule.enricher })
  if (rule.table) qs.set("table", rule.table)
  if (rule.source) qs.set("source", rule.source)
  return `/enrichment/policies/${encodeURIComponent(policyId)}?${qs.toString()}`
}

export function newRuleFromSearch(params: URLSearchParams): NewRule | null {
  const enricher = params.get("add")
  if (!enricher) return null
  return {
    enricher,
    table: params.get("table") ?? undefined,
    source: params.get("source") ?? undefined,
  }
}
