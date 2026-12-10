/**
 * jsonLiteral — valores literais de regra (`const`, `default`, `when.equals.value`)
 * com TIPO explícito.
 *
 * Antes o editor lia esses campos com `String()` e gravava o texto digitado:
 * editar `class_uid` de 2004 para 2005 gravava `"2005"` (string), e o
 * `equals` do `when` não tinha como expressar booleano. O backend compara de
 * forma type-strict (3 ≠ "3"), então a troca silenciosa mudava o resultado.
 */

export type LiteralType = "string" | "number" | "boolean" | "null" | "json"

export const LITERAL_TYPES: readonly LiteralType[] = ["string", "number", "boolean", "null", "json"]

export function literalTypeOf(value: unknown): LiteralType {
  if (value === null || value === undefined) return "null"
  if (typeof value === "number") return "number"
  if (typeof value === "boolean") return "boolean"
  if (typeof value === "string") return "string"
  return "json"
}

/** Texto do campo de edição para um valor do tipo dado. */
export function formatLiteral(value: unknown, type: LiteralType): string {
  switch (type) {
    case "string":
      return typeof value === "string" ? value : value == null ? "" : String(value)
    case "number":
      return typeof value === "number" ? String(value) : ""
    case "boolean":
      return value === true ? "true" : "false"
    case "null":
      return ""
    case "json":
      return value !== null && typeof value === "object" ? JSON.stringify(value, null, 2) : ""
  }
}

export type LiteralParseError = "number" | "numberNotFinite" | "numberUnsafeInteger" | "json" | "jsonNotContainer"

export type LiteralParseResult = { ok: true; value: unknown } | { ok: false; error: LiteralParseError }

const NUMBER_RE = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$/
const INTEGER_RE = /^-?(?:0|[1-9]\d*)$/

/**
 * Texto numérico → número que sobrevive ao JSON sem mudar de valor.
 * - `1e999` vira `Infinity`, que `JSON.stringify` grava como `null`: recusado.
 * - Inteiro escrito acima de 2^53 (`12345678901234567890`) perde dígitos ao
 *   virar double: recusado (o tipo Texto guarda o valor exato).
 */
function parseNumberText(trimmed: string): LiteralParseResult {
  if (!NUMBER_RE.test(trimmed)) return { ok: false, error: "number" }
  const n = Number(trimmed)
  if (!Number.isFinite(n)) return { ok: false, error: "numberNotFinite" }
  if (Number.isInteger(n) && !Number.isSafeInteger(n) && INTEGER_RE.test(trimmed)) {
    return { ok: false, error: "numberUnsafeInteger" }
  }
  return { ok: true, value: n }
}

export function parseLiteral(text: string, type: LiteralType): LiteralParseResult {
  switch (type) {
    case "string":
      return { ok: true, value: text }
    case "number":
      return parseNumberText(text.trim())
    case "boolean":
      return { ok: true, value: text.trim() === "true" }
    case "null":
      return { ok: true, value: null }
    case "json": {
      try {
        const parsed = JSON.parse(text) as unknown
        if (parsed === null || typeof parsed !== "object") return { ok: false, error: "jsonNotContainer" }
        // `[1e999]` faz o JSON.parse devolver Infinity, gravado como null.
        if (hasNonFiniteNumber(parsed)) return { ok: false, error: "numberNotFinite" }
        return { ok: true, value: parsed }
      } catch {
        return { ok: false, error: "json" }
      }
    }
  }
}

function hasNonFiniteNumber(value: unknown): boolean {
  if (typeof value === "number") return !Number.isFinite(value)
  if (Array.isArray(value)) return value.some(hasNonFiniteNumber)
  if (value !== null && typeof value === "object") return Object.values(value).some(hasNonFiniteNumber)
  return false
}

/**
 * Valor ao TROCAR de tipo (tenta converter o atual; senão, vazio do tipo).
 * Para número, `undefined` quando o valor atual NÃO é um número válido: quem
 * chama mostra o erro em vez de gravar 0 em silêncio.
 */
export function coerceLiteral(value: unknown, to: LiteralType): unknown {
  switch (to) {
    case "string":
      return value == null ? "" : typeof value === "string" ? value : JSON.stringify(value)
    case "number": {
      if (typeof value === "number") return Number.isFinite(value) ? value : undefined
      if (typeof value === "string") {
        const parsed = parseNumberText(value.trim())
        return parsed.ok ? parsed.value : undefined
      }
      return undefined
    }
    case "boolean":
      return value === true || value === "true"
    case "null":
      return null
    case "json":
      return value !== null && typeof value === "object" ? value : []
  }
}

/**
 * Lista `in.values` ↔ texto (um valor por linha), preservando tipo: cada linha
 * é lida como literal JSON escalar quando possível (`4`, `true`, `null`,
 * `"texto"`); o resto vira texto. Na volta, textos que seriam lidos como outro
 * tipo (`"2005"`, `"true"`) saem entre aspas — o ciclo não troca tipo.
 */
export function valuesToLines(values: unknown[]): string {
  return values
    .map((v) => {
      if (typeof v === "string") {
        const reread = lineToValue(v)
        return typeof reread === "string" && reread === v ? v : JSON.stringify(v)
      }
      return JSON.stringify(v)
    })
    .join("\n")
}

export function lineToValue(line: string): unknown {
  const trimmed = line.trim()
  if (trimmed === "true") return true
  if (trimmed === "false") return false
  if (trimmed === "null") return null
  if (NUMBER_RE.test(trimmed)) {
    // Número que não sobrevive ao JSON (1e999 → null; inteiro > 2^53 perde
    // dígitos) fica como TEXTO, com os dígitos exatos — nunca vira null.
    const parsed = parseNumberText(trimmed)
    return parsed.ok ? parsed.value : trimmed
  }
  if (trimmed.length >= 2 && trimmed.startsWith('"') && trimmed.endsWith('"')) {
    try {
      const parsed = JSON.parse(trimmed) as unknown
      if (typeof parsed === "string") return parsed
    } catch {
      /* cai para texto cru */
    }
  }
  return trimmed
}

export function linesToValues(raw: string): unknown[] {
  return raw
    .split("\n")
    .filter((line) => line.trim() !== "")
    .map(lineToValue)
}
