/**
 * mappingRuleIds — id ESTÁVEL por regra de mapping, independente de posição
 * e de conteúdo.
 *
 * Por que existe: `target` não identifica uma regra. Dez dos 41 mappings de
 * fábrica repetem target (em `sophos_detection`, `normalized.finding_info.title`
 * aparece três vezes, cada uma guardada por um `when` diferente). Tudo o que
 * indexava por target — chave de linha, `id`/`name` de campos, o diff da revisão
 * antes de salvar — confundia as regras repetidas.
 *
 * Como funciona: WeakMap referência-do-objeto → id. Reordenar, filtrar e remover
 * preservam a referência das regras sobreviventes (o id viaja com elas); editar
 * cria um objeto NOVO (`{ ...rule, ...partial }`), então quem edita chama
 * `linkRuleId(antiga, nova)` para o id seguir a regra. O rascunho nasce de
 * `[...regrasDaVersaoAtual]` — mesmas referências —, então rascunho e versão atual
 * compartilham os ids e o diff casa regra com regra, não target com target.
 *
 * O registro é de módulo (compartilhado entre editor e diff) de propósito: os
 * dois precisam enxergar o MESMO id para a mesma regra.
 */

import type { MappingRule } from "@/types"

const ruleIds = new WeakMap<MappingRule, string>()
let counter = 0

/** Id estável da regra (criado na primeira consulta). */
export function ruleIdOf(rule: MappingRule): string {
  let id = ruleIds.get(rule)
  if (id === undefined) {
    counter += 1
    id = `rule-${counter}`
    ruleIds.set(rule, id)
  }
  return id
}

/** A regra já tem id atribuído? (não cria um) */
export function hasRuleId(rule: MappingRule): boolean {
  return ruleIds.has(rule)
}

/** Propaga o id de `from` (objeto antigo) para `to` (objeto novo da mesma regra). */
export function linkRuleId(from: MappingRule, to: MappingRule): MappingRule {
  if (from !== to) ruleIds.set(to, ruleIdOf(from))
  return to
}

/**
 * Atualiza uma regra preservando o id: `updateRule(r, { source: "x" })`.
 * Atalho para o padrão `linkRuleId(r, { ...r, ...partial })`.
 */
export function updateRule<R extends MappingRule>(rule: R, partial: Partial<MappingRule>): R {
  const next = { ...rule, ...partial } as R
  linkRuleId(rule, next)
  return next
}

/** Cópia profunda com id NOVO (duplicar regra). */
export function cloneRule<R extends MappingRule>(rule: R): R {
  return JSON.parse(JSON.stringify(rule)) as R
}
