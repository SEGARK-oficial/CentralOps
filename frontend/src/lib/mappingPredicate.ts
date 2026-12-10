/**
 * Resumo legível de um predicado `when` para exibir na linha da regra
 * (antes, a condição só aparecia abrindo a regra — com targets repetidos,
 * era o `when` que dizia qual das três regras `finding_info.title` valia).
 */

import type { MappingPredicate } from "@/types"

function literal(v: unknown): string {
  return JSON.stringify(v)
}

export function describePredicate(pred: MappingPredicate | null | undefined): string {
  if (pred == null || typeof pred !== "object") return ""
  if ("exists" in pred) return `exists(${pred.exists || "?"})`
  if ("equals" in pred) return `${pred.equals.source || "?"} == ${literal(pred.equals.value)}`
  if ("in" in pred) return `${pred.in.source || "?"} in [${(pred.in.values ?? []).map(literal).join(", ")}]`
  if ("not" in pred) return `not (${describePredicate(pred.not)})`
  return ""
}
