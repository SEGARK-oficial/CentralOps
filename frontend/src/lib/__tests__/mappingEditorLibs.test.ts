/**
 * Utilitários do editor de mapping: literais JSON tipados, caminhos de amostra
 * e de saída, resumo de `when` e ids estáveis de regra.
 */

import { describe, it, expect } from "vitest"
import {
  coerceLiteral,
  formatLiteral,
  linesToValues,
  literalTypeOf,
  parseLiteral,
  valuesToLines,
} from "@/lib/jsonLiteral"
import { flattenSamplePaths, jmesSegment, ocsfGroupOf, previewValue, readOutputPath } from "@/lib/mappingPaths"
import { describePredicate } from "@/lib/mappingPredicate"
import { cloneRule, hasRuleId, linkRuleId, ruleIdOf, updateRule } from "@/lib/mappingRuleIds"
import type { MappingRule } from "@/types"

describe("jsonLiteral", () => {
  it("detecta o tipo do valor", () => {
    expect(literalTypeOf(2005)).toBe("number")
    expect(literalTypeOf("2005")).toBe("string")
    expect(literalTypeOf(true)).toBe("boolean")
    expect(literalTypeOf(null)).toBe("null")
    expect(literalTypeOf([1])).toBe("json")
    expect(literalTypeOf({ a: 1 })).toBe("json")
  })

  it("número fica número e texto fica texto (sem adivinhação)", () => {
    expect(parseLiteral("2005", "number")).toEqual({ ok: true, value: 2005 })
    expect(parseLiteral("2005", "string")).toEqual({ ok: true, value: "2005" })
    expect(parseLiteral("true", "boolean")).toEqual({ ok: true, value: true })
    expect(parseLiteral("", "null")).toEqual({ ok: true, value: null })
  })

  it("rejeita número e JSON inválidos", () => {
    expect(parseLiteral("12abc", "number")).toEqual({ ok: false, error: "number" })
    expect(parseLiteral("", "number")).toMatchObject({ ok: false })
    expect(parseLiteral("{a:", "json")).toEqual({ ok: false, error: "json" })
    expect(parseLiteral("3", "json")).toEqual({ ok: false, error: "jsonNotContainer" })
  })

  it("formata para edição e converte entre tipos", () => {
    expect(formatLiteral(2005, "number")).toBe("2005")
    expect(formatLiteral({ a: 1 }, "json")).toContain('"a": 1')
    expect(coerceLiteral("42", "number")).toBe(42)
    expect(coerceLiteral(42, "string")).toBe("42")
  })

  it("recusa número que o JSON não representa (1e999 viraria null; inteiro > 2^53 perderia dígitos)", () => {
    expect(parseLiteral("1e999", "number")).toEqual({ ok: false, error: "numberNotFinite" })
    expect(parseLiteral("-1e999", "number")).toEqual({ ok: false, error: "numberNotFinite" })
    expect(parseLiteral("12345678901234567890", "number")).toEqual({ ok: false, error: "numberUnsafeInteger" })
    expect(parseLiteral("9007199254740991", "number")).toEqual({ ok: true, value: 9007199254740991 })
    expect(parseLiteral("1e20", "number")).toEqual({ ok: true, value: 1e20 })
    expect(parseLiteral("[1e999]", "json")).toEqual({ ok: false, error: "numberNotFinite" })
    expect(parseLiteral('{"a": {"b": [1e999]}}', "json")).toEqual({ ok: false, error: "numberNotFinite" })
  })

  it("trocar texto não numérico para número não inventa 0", () => {
    expect(coerceLiteral("abc", "number")).toBeUndefined()
    expect(coerceLiteral("1e999", "number")).toBeUndefined()
    expect(coerceLiteral(true, "number")).toBeUndefined()
    expect(coerceLiteral(" 7 ", "number")).toBe(7)
  })

  it("`in`: linha numérica que não sobrevive ao JSON fica como texto exato (nunca null)", () => {
    expect(linesToValues("1e999\n12345678901234567890\n5")).toEqual(["1e999", "12345678901234567890", 5])
    const values = linesToValues("1e999")
    expect(JSON.parse(JSON.stringify(values))).toEqual(["1e999"])
    expect(linesToValues(valuesToLines(values))).toEqual(values)
  })

  it("lista do `in`: uma linha por valor, preservando tipos", () => {
    const values = ["high", 4, true, null]
    const lines = valuesToLines(values)
    expect(lines.split("\n")).toHaveLength(4)
    expect(linesToValues(lines)).toEqual(values)
    expect(linesToValues("critical\n\n 5 ")).toEqual(["critical", 5])
  })
})

describe("mappingPaths", () => {
  it("lê o valor que o target recebeu no envelope (inclui null)", () => {
    const env = { normalized: { finding_info: { title: "x", uid: null } } }
    expect(readOutputPath(env, "normalized.finding_info.title")).toEqual({ found: true, value: "x" })
    expect(readOutputPath(env, "normalized.finding_info.uid")).toEqual({ found: true, value: null })
    expect(readOutputPath(env, "normalized.device.name")).toEqual({ found: false, value: undefined })
  })

  it("lista folhas da amostra como JMESPath (aspas quando preciso, [0] em listas de objetos)", () => {
    const sample = { data: { "src-ip": "1.1.1.1", tags: ["a", "b"], items: [{ name: "n" }] }, n: 1 }
    const paths = flattenSamplePaths(sample).map((p) => p.path)
    expect(paths).toEqual(['data."src-ip"', "data.tags", "data.items[0].name", "n"])
    expect(jmesSegment("ok_key")).toBe("ok_key")
    expect(jmesSegment('a"b')).toBe('"a\\"b"')
  })

  it("respeita o teto de caminhos", () => {
    const big = Object.fromEntries(Array.from({ length: 50 }, (_, i) => [`k${i}`, i]))
    expect(flattenSamplePaths(big, { maxPaths: 10 })).toHaveLength(10)
  })

  it("agrupa pelo objeto OCSF real, não pelo prefixo `normalized`", () => {
    expect(ocsfGroupOf("normalized.finding_info.title")).toBe("finding_info")
    expect(ocsfGroupOf("normalized.class_uid")).toBe("")
    expect(ocsfGroupOf("raw.x")).toBe("raw")
  })

  it("prévia curta", () => {
    expect(previewValue("x".repeat(200), 10)).toHaveLength(10)
    expect(previewValue(5)).toBe("5")
  })
})

describe("describePredicate", () => {
  it("resume os operadores com literais tipados", () => {
    expect(describePredicate({ exists: "data.x" })).toBe("exists(data.x)")
    expect(describePredicate({ equals: { source: "k", value: 2005 } })).toBe("k == 2005")
    expect(describePredicate({ equals: { source: "k", value: "2005" } })).toBe('k == "2005"')
    expect(describePredicate({ in: { source: "s", values: ["a", 1] } })).toBe('s in ["a", 1]')
    expect(describePredicate({ not: { exists: "y" } })).toBe("not (exists(y))")
    expect(describePredicate(undefined)).toBe("")
  })
})

describe("mappingRuleIds", () => {
  it("id estável por objeto, propagado em edições e novo em cópias", () => {
    const rule: MappingRule = { target: "a", source: "x" }
    const id = ruleIdOf(rule)
    expect(ruleIdOf(rule)).toBe(id)
    const edited = updateRule(rule, { target: "b" })
    expect(ruleIdOf(edited)).toBe(id)
    const linked = linkRuleId(rule, { ...rule })
    expect(ruleIdOf(linked)).toBe(id)
    const copy = cloneRule(rule)
    expect(hasRuleId(copy)).toBe(false)
    expect(ruleIdOf(copy)).not.toBe(id)
  })
})
