/**
 * Testes de computeDiff
 * Cobre 10 cenários: added only, removed only, modified only, reordered only,
 * mixed, deep equality em value_map, source vs const, type_cast, required,
 * listas iguais produzem diff vazio.
 */

import { describe, it, expect } from "vitest"
import { computeDiff, computePayloadDiff } from "@/lib/mappingDiff"
import { cloneRule, linkRuleId } from "@/lib/mappingRuleIds"
import type { MappingRule, ScalarMappingRule } from "@/types"

const r = (partial: Partial<MappingRule> & { target: string }): MappingRule => ({
  ...partial,
} as MappingRule)

// Todas as fixtures deste arquivo são scalar rules (nenhum `kind: "array_builder"`).
// Estreita o tipo para os campos exclusivos de scalar (source/const/value_map/type_cast)
// e falha alto se algum dia uma regra array_builder passar por aqui sem os testes
// serem atualizados — em vez de mascarar com `any`/cast silencioso.
function asScalar(rule: MappingRule): ScalarMappingRule {
  if (rule.kind === "array_builder") {
    throw new Error("Fixture esperava scalar rule, recebeu array_builder")
  }
  return rule
}

describe("computeDiff", () => {
  it("retorna diff vazio quando listas são idênticas", () => {
    const rules: MappingRule[] = [
      r({ target: "a", source: "x" }),
      r({ target: "b", source: "y" }),
    ]
    const diff = computeDiff(rules, rules)
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified).toHaveLength(0)
    expect(diff.reordered_only).toBe(false)
  })

  it("detecta regra adicionada (added only)", () => {
    const a: MappingRule[] = [r({ target: "x", source: "field.x" })]
    const b: MappingRule[] = [
      r({ target: "x", source: "field.x" }),
      r({ target: "y", source: "field.y" }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.added).toHaveLength(1)
    expect(diff.added[0].target).toBe("y")
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified).toHaveLength(0)
    expect(diff.reordered_only).toBe(false)
  })

  it("detecta regra removida (removed only)", () => {
    const a: MappingRule[] = [
      r({ target: "x", source: "f" }),
      r({ target: "z", source: "g" }),
    ]
    const b: MappingRule[] = [r({ target: "x", source: "f" })]
    const diff = computeDiff(a, b)
    expect(diff.removed).toHaveLength(1)
    expect(diff.removed[0].target).toBe("z")
    expect(diff.added).toHaveLength(0)
    expect(diff.modified).toHaveLength(0)
  })

  it("detecta regra modificada (modified only)", () => {
    const a: MappingRule[] = [r({ target: "ev.action", source: "action" })]
    const b: MappingRule[] = [r({ target: "ev.action", source: "action_new" })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
    expect(diff.modified[0].target).toBe("ev.action")
    expect(asScalar(diff.modified[0].before).source).toBe("action")
    expect(asScalar(diff.modified[0].after).source).toBe("action_new")
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
  })

  it("detecta reordenação (reordered_only)", () => {
    const a: MappingRule[] = [
      r({ target: "a", source: "1" }),
      r({ target: "b", source: "2" }),
    ]
    const b: MappingRule[] = [
      r({ target: "b", source: "2" }),
      r({ target: "a", source: "1" }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.reordered_only).toBe(true)
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified).toHaveLength(0)
  })

  it("combina added + removed + modified (mixed)", () => {
    const a: MappingRule[] = [
      r({ target: "keep", source: "k" }),
      r({ target: "modify", source: "old" }),
      r({ target: "remove", source: "r" }),
    ]
    const b: MappingRule[] = [
      r({ target: "keep", source: "k" }),
      r({ target: "modify", source: "new" }),
      r({ target: "add", source: "a" }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.added).toHaveLength(1)
    expect(diff.added[0].target).toBe("add")
    expect(diff.removed).toHaveLength(1)
    expect(diff.removed[0].target).toBe("remove")
    expect(diff.modified).toHaveLength(1)
    expect(diff.modified[0].target).toBe("modify")
    expect(diff.reordered_only).toBe(false)
  })

  it("deep equality em value_map detecta mudança", () => {
    const a: MappingRule[] = [
      r({ target: "status", source: "s", value_map: { active: "ativo", inactive: "inativo" } }),
    ]
    const b: MappingRule[] = [
      r({ target: "status", source: "s", value_map: { active: "ativo", inactive: "desativado" } }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
    expect(asScalar(diff.modified[0].before).value_map).toEqual({ active: "ativo", inactive: "inativo" })
    expect(asScalar(diff.modified[0].after).value_map).toEqual({ active: "ativo", inactive: "desativado" })
  })

  it("deep equality em value_map identico não gera modificação", () => {
    const vm = { x: 1, y: 2 }
    const a: MappingRule[] = [r({ target: "f", source: "s", value_map: vm })]
    const b: MappingRule[] = [r({ target: "f", source: "s", value_map: { x: 1, y: 2 } })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(0)
  })

  it("mudança de source para const detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "ev.type", source: "type" })]
    const b: MappingRule[] = [r({ target: "ev.type", const: "login" })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("mudança em type_cast detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "ts", source: "timestamp" })]
    const b: MappingRule[] = [r({ target: "ts", source: "timestamp", type_cast: "iso_to_epoch" })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
    expect(asScalar(diff.modified[0].after).type_cast).toBe("iso_to_epoch")
  })

  it("mudança em required detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "user", source: "u" })]
    const b: MappingRule[] = [r({ target: "user", source: "u", required: true })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("lista vazia para lista vazia — diff zerado sem reordered", () => {
    const diff = computeDiff([], [])
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified).toHaveLength(0)
    expect(diff.reordered_only).toBe(false)
  })

  // BUG-01: campos antes ignorados por rulesEqual.
  it("mudança em pre_cast detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "f", source: "s", pre_cast: "lowercase" })]
    const b: MappingRule[] = [r({ target: "f", source: "s", pre_cast: "uppercase" })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("mudança em fallback_source detecta modificação", () => {
    const a: MappingRule[] = [
      r({ target: "f", source: "s", fallback_source: ["a", "b"] }),
    ]
    const b: MappingRule[] = [
      r({ target: "f", source: "s", fallback_source: ["a", "c"] }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("adicionar fallback_source antes ausente detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "f", source: "s" })]
    const b: MappingRule[] = [r({ target: "f", source: "s", fallback_source: ["a"] })]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("mudança em when detecta modificação", () => {
    const a: MappingRule[] = [
      r({ target: "f", source: "s", when: { exists: "raw.x" } }),
    ]
    const b: MappingRule[] = [
      r({ target: "f", source: "s", when: { exists: "raw.y" } }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("mudança em expected_always_default detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "f", source: "s" })]
    const b: MappingRule[] = [
      r({ target: "f", source: "s", expected_always_default: true }),
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("ArrayBuilderRule: mudança em items detecta modificação", () => {
    const a: MappingRule[] = [
      {
        target: "observables",
        kind: "array_builder",
        items: [{ name: "src_ip", type: "IP Address", type_id: 2, source: "src.ip" }],
      },
    ]
    const b: MappingRule[] = [
      {
        target: "observables",
        kind: "array_builder",
        items: [{ name: "src_ip", type: "IP Address", type_id: 2, source: "src.ip2" }],
      },
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("ArrayBuilderRule: mudança em skip_null detecta modificação", () => {
    const a: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [], skip_null: true },
    ]
    const b: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [], skip_null: false },
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("ArrayBuilderRule: mudança em dedup_by detecta modificação", () => {
    const a: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [], dedup_by: ["value"] },
    ]
    const b: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [], dedup_by: ["value", "type"] },
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })

  it("ArrayBuilderRule idêntica (dedup_by ausente vs undefined) não gera modificação", () => {
    const a: MappingRule[] = [{ target: "observables", kind: "array_builder", items: [] }]
    const b: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [], dedup_by: undefined },
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(0)
  })

  it("mudar de scalar para array_builder no mesmo target detecta modificação", () => {
    const a: MappingRule[] = [r({ target: "observables", source: "x" })]
    const b: MappingRule[] = [
      { target: "observables", kind: "array_builder", items: [] },
    ]
    const diff = computeDiff(a, b)
    expect(diff.modified).toHaveLength(1)
  })
})

// ── Revisão de UI/UX: targets repetidos, id estável, pré-processamento ───────

describe("computeDiff — targets repetidos (regras com when)", () => {
  it("três regras para o mesmo target: muda só a 2ª → 1 modificada, com o campo certo", () => {
    const a: MappingRule[] = [
      r({ target: "normalized.finding_info.title", source: "x", when: { exists: "a" } }),
      r({ target: "normalized.finding_info.title", source: "y", when: { exists: "b" } }),
      r({ target: "normalized.finding_info.title", source: "z" }),
    ]
    const b = a.map((rule) => cloneRule(rule))
    asScalar(b[1]).source = "y2"
    const diff = computeDiff(a, b)
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified).toHaveLength(1)
    expect(asScalar(diff.modified[0].before).source).toBe("y")
    expect(diff.modified[0].changedFields).toEqual(["source"])
    // chaves únicas mesmo com target repetido (React key)
    expect(new Set(diff.modified.map((m) => m.key)).size).toBe(diff.modified.length)
  })

  it("antes, regras com o mesmo target colapsavam; agora excluir 1 de 3 dá 1 removida", () => {
    const a: MappingRule[] = [
      r({ target: "t", source: "1" }),
      r({ target: "t", source: "2" }),
      r({ target: "t", source: "3" }),
    ]
    const b = [a[0], a[2]]
    const diff = computeDiff(a, b)
    expect(diff.removed).toHaveLength(1)
    expect(asScalar(diff.removed[0]).source).toBe("2")
    expect(diff.modified).toHaveLength(0)
  })

  it("renomear o target de uma regra rastreada pelo id conta como modificação (não remove+adiciona)", () => {
    const before = r({ target: "old.path", source: "s" })
    const after = linkRuleId(before, { ...before, target: "new.path" } as MappingRule)
    const diff = computeDiff([before], [after])
    expect(diff.added).toHaveLength(0)
    expect(diff.removed).toHaveLength(0)
    expect(diff.modified[0].changedFields).toEqual(["target"])
  })

  it("mover uma regra marca reordered junto de outras mudanças", () => {
    const a: MappingRule[] = [r({ target: "a", source: "1" }), r({ target: "b", source: "2" })]
    const b: MappingRule[] = [a[1], r({ target: "a", source: "1b" })]
    const diff = computeDiff(a, b)
    expect(diff.reordered).toBe(true)
    expect(diff.reordered_only).toBe(false)
  })
})

describe("computePayloadDiff", () => {
  it("mudança só no pré-processamento é uma mudança", () => {
    const rules: MappingRule[] = [r({ target: "a", source: "x" })]
    const diff = computePayloadDiff(
      { rules, preprocess: [] },
      { rules, preprocess: [{ op: "json_parse", source: "raw", target: "_p", tolerant: true }] },
    )
    expect(diff.preprocess.changed).toBe(true)
    expect(diff.hasChanges).toBe(true)
    expect(diff.modified).toHaveLength(0)
  })

  it("versão inexistente (mapping sem versão) compara contra vazio", () => {
    const diff = computePayloadDiff(null, { rules: [r({ target: "a", source: "x" })], preprocess: [] })
    expect(diff.added).toHaveLength(1)
    expect(diff.hasChanges).toBe(true)
  })

  it("payloads iguais não têm mudança", () => {
    const rules: MappingRule[] = [r({ target: "a", source: "x" })]
    const diff = computePayloadDiff({ rules, preprocess: [] }, { rules: rules.map(cloneRule), preprocess: [] })
    expect(diff.hasChanges).toBe(false)
  })
})
