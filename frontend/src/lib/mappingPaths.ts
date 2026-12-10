/**
 * mappingPaths — utilitários de caminho para o editor de mapping.
 *
 * - `readOutputPath`: lê o valor que um `target` (dot-path) recebeu no envelope
 *   simulado — é o "efeito junto da regra".
 * - `flattenSamplePaths`: lista as folhas de um evento bruto como expressões
 *   JMESPath prontas para virar `source` ("usar este caminho").
 * - `ocsfGroupOf`: agrupa targets pelo OBJETO OCSF (`finding_info`, `device`…),
 *   e não pelo primeiro segmento — todo target começa com `normalized.`, então
 *   agrupar pelo primeiro segmento formava um grupo só.
 */

export interface OutputPathRead {
  /** O caminho existe no envelope (mesmo com valor `null`). */
  found: boolean
  value: unknown
}

/** Lê `a.b.c` num objeto (sem notação de índice — targets são dot-path). */
export function readOutputPath(root: unknown, dotPath: string): OutputPathRead {
  if (!dotPath) return { found: false, value: undefined }
  let node: unknown = root
  for (const segment of dotPath.split(".")) {
    if (node === null || typeof node !== "object" || Array.isArray(node)) {
      return { found: false, value: undefined }
    }
    const obj = node as Record<string, unknown>
    if (!Object.prototype.hasOwnProperty.call(obj, segment)) return { found: false, value: undefined }
    node = obj[segment]
  }
  return { found: true, value: node }
}

const BARE_IDENTIFIER = /^[A-Za-z_][A-Za-z0-9_]*$/

/** Um segmento de JMESPath: identificador simples ou entre aspas. */
export function jmesSegment(key: string): string {
  if (BARE_IDENTIFIER.test(key)) return key
  return `"${key.replace(/\\/g, "\\\\").replace(/"/g, '\\"')}"`
}

export type SampleValueType = "string" | "number" | "boolean" | "null" | "array" | "object"

export interface SamplePath {
  /** Expressão JMESPath que lê esta folha. */
  path: string
  value: unknown
  type: SampleValueType
}

export function sampleValueType(value: unknown): SampleValueType {
  if (value === null) return "null"
  if (Array.isArray(value)) return "array"
  switch (typeof value) {
    case "string":
      return "string"
    case "number":
      return "number"
    case "boolean":
      return "boolean"
    default:
      return "object"
  }
}

/**
 * Folhas de um evento como JMESPath. Listas de objetos descem pelo primeiro
 * elemento (`items[0].name`) — é o que dá para mapear 1-para-1; listas de
 * escalares viram uma folha só (o array inteiro).
 */
export function flattenSamplePaths(
  sample: unknown,
  { maxDepth = 10, maxPaths = 600 }: { maxDepth?: number; maxPaths?: number } = {},
): SamplePath[] {
  const out: SamplePath[] = []
  const visit = (node: unknown, prefix: string, depth: number) => {
    if (out.length >= maxPaths) return
    const type = sampleValueType(node)
    if (type === "object" && depth < maxDepth) {
      const entries = Object.entries(node as Record<string, unknown>)
      if (entries.length === 0 && prefix) out.push({ path: prefix, value: node, type })
      for (const [key, child] of entries) {
        const seg = jmesSegment(key)
        visit(child, prefix ? `${prefix}.${seg}` : seg, depth + 1)
      }
      return
    }
    if (type === "array" && depth < maxDepth) {
      const arr = node as unknown[]
      const first = arr[0]
      if (arr.length > 0 && sampleValueType(first) === "object") {
        visit(first, `${prefix}[0]`, depth + 1)
        return
      }
    }
    if (prefix) out.push({ path: prefix, value: node, type })
  }
  visit(sample, "", 0)
  return out
}

/**
 * Grupo OCSF de um target: o objeto logo abaixo de `normalized.`
 * (`normalized.finding_info.title` → `finding_info`). Atributos diretos da
 * classe (`normalized.class_uid`) ficam no grupo `""`.
 * Targets fora de `normalized.` agrupam pelo primeiro segmento.
 */
export function ocsfGroupOf(target: string): string {
  const segments = target.split(".")
  if (segments[0] === "normalized") {
    return segments.length >= 3 ? segments[1] : ""
  }
  return segments.length >= 2 ? segments[0] : ""
}

/** Prévia curta de um valor para exibir numa linha. */
export function previewValue(value: unknown, max = 80): string {
  let text: string
  if (value === undefined) text = "undefined"
  else if (typeof value === "string") text = JSON.stringify(value)
  else {
    try {
      text = JSON.stringify(value)
    } catch {
      text = String(value)
    }
  }
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}
