/**
 * mappingDiff — diff client-side entre duas listas de regras (e entre dois
 * payloads v2 inteiros, com o pré-processamento).
 *
 * Usado na revisão antes de salvar (versão atual → rascunho) e na comparação de
 * versões (antiga → nova), sempre no MESMO formato.
 *
 * Casamento de regras (por que não por `target`): dez dos 41 mappings de fábrica
 * repetem target. Indexar por target fazia a alteração de uma das repetidas virar
 * "Nenhuma alteração" (a última sobrescrevia as anteriores no Map). Agora:
 *   1. casa pelo id ESTÁVEL da regra (`mappingRuleIds`) — é o caso do rascunho,
 *      que nasce das mesmas referências da versão atual;
 *   2. o que sobrar casa por (target, ordem de ocorrência entre as que sobraram)
 *      — é o caso de duas versões vindas do servidor, objetos independentes;
 *   3. o resto é adicionado/removido.
 */

import { ruleIdOf } from "@/lib/mappingRuleIds"
import type { MappingPayload, MappingRule, PreprocessOp } from "@/types"

export type RuleSnapshot = MappingRule

export interface ModifiedRule {
  /** Chave de casamento (estável dentro deste diff) — use como React key. */
  key: string
  target: string
  before: RuleSnapshot
  after: RuleSnapshot
  /** Campos que mudaram (ex.: ["source", "when"]), na ordem de leitura. */
  changedFields: string[]
}

export interface MappingVersionDiff {
  /** Só a ordem mudou (nenhuma regra entrou, saiu ou mudou). */
  reordered_only: boolean
  /** A ordem das regras em comum mudou (pode coexistir com outras mudanças). */
  reordered?: boolean
  added: RuleSnapshot[]
  removed: RuleSnapshot[]
  modified: ModifiedRule[]
}

export interface PreprocessDiff {
  changed: boolean
  before: PreprocessOp[]
  after: PreprocessOp[]
}

export interface MappingPayloadDiff extends MappingVersionDiff {
  preprocess: PreprocessDiff
  /** Há qualquer diferença (regras, ordem ou pré-processamento). */
  hasChanges: boolean
}

/** Igualdade profunda; `undefined` e `null` são distintos. */
function deepEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (a === null || b === null) return a === b
  if (a === undefined || b === undefined) return a === b
  if (typeof a !== typeof b) return false
  if (typeof a !== "object") return a === b
  if (Array.isArray(a) !== Array.isArray(b)) return false

  const aObj = a as Record<string, unknown>
  const bObj = b as Record<string, unknown>
  const aKeys = Object.keys(aObj)
  const bKeys = Object.keys(bObj)
  if (aKeys.length !== bKeys.length) return false
  for (const key of aKeys) {
    if (!Object.prototype.hasOwnProperty.call(bObj, key)) return false
    if (!deepEqual(aObj[key], bObj[key])) return false
  }
  return true
}

/**
 * Projeta a regra num shape plano com os defaults do backend explícitos, para
 * `undefined` (ausente) equivaler ao default documentado. Cobre scalar (com os
 * campos DSL v2) e array_builder.
 */
function normalizeRule(r: MappingRule): Record<string, unknown> {
  if (r.kind === "array_builder") {
    return {
      kind: "array_builder",
      target: r.target,
      items: r.items ?? [],
      skip_null: r.skip_null ?? true,
      dedup_by: r.dedup_by ?? null,
    }
  }
  return {
    kind: "scalar",
    target: r.target,
    source: r.source ?? null,
    const: r.const,
    default: r.default,
    pre_cast: r.pre_cast ?? null,
    value_map: r.value_map ?? null,
    type_cast: r.type_cast ?? null,
    required: r.required ?? false,
    fallback_source: r.fallback_source ?? null,
    when: r.when ?? null,
    expected_always_default: r.expected_always_default ?? false,
  }
}

/** Campos alterados entre duas regras, na ordem do shape normalizado. */
export function changedRuleFields(a: MappingRule, b: MappingRule): string[] {
  const na = normalizeRule(a)
  const nb = normalizeRule(b)
  const keys = [...new Set([...Object.keys(na), ...Object.keys(nb)])]
  return keys.filter((k) => !deepEqual(na[k], nb[k]))
}

function rulesEqual(a: MappingRule, b: MappingRule): boolean {
  return deepEqual(normalizeRule(a), normalizeRule(b))
}

/**
 * computeDiff — diferenças entre `a` (antes/antiga) e `b` (depois/nova).
 */
export function computeDiff(a: MappingRule[], b: MappingRule[]): MappingVersionDiff {
  // pairs[i] = índice em `b` casado com a[i] (ou -1).
  const aToB = new Array<number>(a.length).fill(-1)
  const bMatched = new Array<boolean>(b.length).fill(false)
  const pairKey = new Array<string>(a.length).fill("")

  // 1) id estável
  const bIndexById = new Map<string, number>()
  b.forEach((rule, j) => {
    const id = ruleIdOf(rule)
    if (!bIndexById.has(id)) bIndexById.set(id, j)
  })
  a.forEach((rule, i) => {
    const id = ruleIdOf(rule)
    const j = bIndexById.get(id)
    if (j !== undefined && !bMatched[j]) {
      aToB[i] = j
      bMatched[j] = true
      pairKey[i] = id
    }
  })

  // 2) (target, ocorrência) entre as que sobraram
  const occurrenceKeys = (rules: MappingRule[], skip: (i: number) => boolean) => {
    const seen = new Map<string, number>()
    const keys: Array<string | null> = rules.map((rule, i) => {
      if (skip(i)) return null
      const n = seen.get(rule.target) ?? 0
      seen.set(rule.target, n + 1)
      return `${rule.target}\u0000${n}`
    })
    return keys
  }
  const aKeys = occurrenceKeys(a, (i) => aToB[i] !== -1)
  const bKeys = occurrenceKeys(b, (j) => bMatched[j])
  const bIndexByKey = new Map<string, number>()
  bKeys.forEach((k, j) => {
    if (k !== null) bIndexByKey.set(k, j)
  })
  aKeys.forEach((k, i) => {
    if (k === null) return
    const j = bIndexByKey.get(k)
    if (j !== undefined && !bMatched[j]) {
      aToB[i] = j
      bMatched[j] = true
      pairKey[i] = `occ:${k}`
    }
  })

  // 3) classificação
  const removed: RuleSnapshot[] = []
  const modifiedByB = new Map<number, ModifiedRule>()
  a.forEach((rule, i) => {
    const j = aToB[i]
    if (j === -1) {
      removed.push(rule)
      return
    }
    const after = b[j]
    if (!rulesEqual(rule, after)) {
      modifiedByB.set(j, {
        key: pairKey[i],
        target: after.target,
        before: rule,
        after,
        changedFields: changedRuleFields(rule, after),
      })
    }
  })
  const added: RuleSnapshot[] = []
  const modified: ModifiedRule[] = []
  b.forEach((rule, j) => {
    if (!bMatched[j]) added.push(rule)
    const mod = modifiedByB.get(j)
    if (mod) modified.push(mod)
  })

  // Ordem relativa das regras casadas: se os índices em `b` (na ordem de `a`)
  // não forem crescentes, houve reordenação.
  let reordered = false
  let last = -1
  for (const j of aToB) {
    if (j === -1) continue
    if (j < last) {
      reordered = true
      break
    }
    last = j
  }

  const noContentChanges = added.length === 0 && removed.length === 0 && modified.length === 0
  return { reordered_only: noContentChanges && reordered, reordered, added, removed, modified }
}

/** Diff de payload v2 inteiro: regras + pré-processamento. */
export function computePayloadDiff(
  a: Pick<MappingPayload, "rules" | "preprocess"> | null | undefined,
  b: Pick<MappingPayload, "rules" | "preprocess"> | null | undefined,
): MappingPayloadDiff {
  const rulesDiff = computeDiff(a?.rules ?? [], b?.rules ?? [])
  const before = a?.preprocess ?? []
  const after = b?.preprocess ?? []
  const preprocess: PreprocessDiff = { changed: !deepEqual(before, after), before, after }
  const hasChanges =
    rulesDiff.added.length > 0 ||
    rulesDiff.removed.length > 0 ||
    rulesDiff.modified.length > 0 ||
    Boolean(rulesDiff.reordered) ||
    preprocess.changed
  return { ...rulesDiff, preprocess, hasChanges }
}
