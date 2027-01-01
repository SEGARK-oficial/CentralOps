import type { EnrichmentRule } from "@/services/api"

/**
 * Forma comparável de uma regra.
 *
 * `null`, lista vazia e chave ausente são a mesma coisa para o motor, e a ordem
 * das chaves depende de quem editou por último. Sem isto a tela anunciava
 * alteração em regra que ninguém mudou.
 */
function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical)
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {}
    for (const key of Object.keys(value).sort()) {
      const item = canonical((value as Record<string, unknown>)[key])
      const empty = item === null || item === undefined || (Array.isArray(item) && item.length === 0)
      if (!empty) out[key] = item
    }
    return out
  }
  return value
}

const print = (value: unknown) => JSON.stringify(canonical(value)) ?? ""

export function sameRules(a: EnrichmentRule[], b: EnrichmentRule[]): boolean {
  return print(a) === print(b)
}

export interface PolicyDiffSummary {
  added: string[]
  removed: string[]
  changed: string[]
  reordered: boolean
}

export function diffRules(
  published: EnrichmentRule[],
  draft: EnrichmentRule[],
): PolicyDiffSummary {
  const before = new Map(published.map((r) => [r.id, r]))
  const after = new Map(draft.map((r) => [r.id, r]))

  const added = [...after.keys()].filter((id) => !before.has(id))
  const removed = [...before.keys()].filter((id) => !after.has(id))
  const changed = [...after.keys()].filter(
    (id) => before.has(id) && print(before.get(id)) !== print(after.get(id)),
  )

  // Só compara ordem entre as regras que existem dos dois lados; do contrário
  // toda adição contaria como reordenação.
  const commonBefore = published.map((r) => r.id).filter((id) => after.has(id))
  const commonAfter = draft.map((r) => r.id).filter((id) => before.has(id))
  const reordered = JSON.stringify(commonBefore) !== JSON.stringify(commonAfter)

  return { added, removed, changed, reordered }
}

/** Partes da regra que o operador reconhece; o resto cai em "outros". */
export const RULE_PARTS = [
  "enricher", "table", "source", "key", "kind", "ignoreCase", "when", "outputs",
  "tags", "on_miss", "on_error", "other",
] as const
export type RulePart = (typeof RULE_PARTS)[number]

export interface RuleChange {
  part: RulePart
  before: string
  after: string
}

const KNOWN = new Set([
  "id", "enricher", "table", "source", "key", "when", "outputs", "tags", "on_miss", "on_error",
])

function parts(rule: EnrichmentRule): Record<RulePart, string> {
  const rest = Object.fromEntries(Object.entries(rule).filter(([k]) => !KNOWN.has(k)))
  const plain = (value: unknown) => {
    const text = print(value)
    return text === "{}" || text === "[]" || text === "null" ? "" : text.replace(/^"|"$/g, "")
  }
  return {
    enricher: rule.enricher,
    table: rule.table ?? "",
    source: rule.source ?? "",
    key: rule.key?.source ?? "",
    kind: rule.key?.kind ?? "",
    ignoreCase: (rule.key?.normalize ?? []).join(", "),
    when: plain(rule.when ?? null),
    outputs: (rule.outputs ?? [])
      .map((o) => {
        const fallback = o.default == null || o.default === "" ? "" : ` (${String(o.default)})`
        return `${o.from} → ${o.target.replace(/^_centralops\.enrichment\./, "")}${fallback}`
      })
      .join("; "),
    tags: (rule.tags ?? []).join(", "),
    on_miss: rule.on_miss ?? "skip",
    on_error: rule.on_error ?? "skip",
    other: plain(rest),
  }
}

/** O que mudou DENTRO de uma regra que existe dos dois lados. */
export function ruleChanges(before: EnrichmentRule, after: EnrichmentRule): RuleChange[] {
  const a = parts(before)
  const b = parts(after)
  return RULE_PARTS.filter((part) => a[part] !== b[part]).map((part) => ({
    part,
    before: a[part],
    after: b[part],
  }))
}
