import type { TFunction } from "i18next"

/**
 * Leitura dos erros da API de enriquecimento.
 *
 * O servidor devolve código estável, campo culpado e mensagem já no idioma da
 * requisição. O que chega SEM isso (rede fora, 403 do proxy, corpo que não é
 * JSON) vinha em inglês técnico ("Failed to fetch"), e é traduzido aqui.
 */

interface ApiErrorShape {
  statusCode?: number
  code?: string
  details?: Record<string, unknown>
}

function shape(err: unknown): ApiErrorShape {
  return typeof err === "object" && err !== null ? (err as ApiErrorShape) : {}
}

export function errorCode(err: unknown): string | undefined {
  return shape(err).code
}

export function errorDetails(err: unknown): Record<string, unknown> {
  return shape(err).details ?? {}
}

/** Campo do formulário que causou a recusa (`name`, `config.url`, ...). */
export function errorField(err: unknown): string | null {
  const field = errorDetails(err).field
  return typeof field === "string" && field ? field : null
}

export function describeError(err: unknown, t: TFunction): string {
  const { statusCode, code } = shape(err)
  // `fetch` rejeita com TypeError quando não há resposta nenhuma.
  if (err instanceof TypeError) return t("enrichment:errors.network")
  if (!code && statusCode === 403) return t("enrichment:errors.forbidden")
  const message = err instanceof Error ? err.message : String(err)
  if (!code && statusCode && statusCode >= 500) {
    return t("enrichment:errors.server", { status: statusCode })
  }
  return message || t("enrichment:errors.unknown")
}

/** O que mudou no servidor enquanto a tela estava aberta (409). */
export interface StaleBase {
  versionId: string | null
  versionNumber: number | null
  configVersion: string | null
  author: string | null
  createdAt: string | null
  message: string | null
}

export function staleBaseOf(err: unknown): StaleBase | null {
  const { statusCode, code } = shape(err)
  if (statusCode !== 409 || code !== "enrichment.stale_base") return null
  const d = errorDetails(err)
  const text = (key: string) => (typeof d[key] === "string" ? (d[key] as string) : null)
  return {
    versionId: text("current_version_id"),
    versionNumber:
      typeof d.current_version_number === "number" ? d.current_version_number : null,
    configVersion: text("current_config_version"),
    author: text("author"),
    createdAt: text("created_at"),
    message: text("commit_message"),
  }
}

/** Um problema de regra, já posicionado pelo servidor. */
export interface RuleProblem {
  ruleIndex: number | null
  field: string | null
  message: string
}

export function ruleProblemsOf(err: unknown): RuleProblem[] {
  const raw = errorDetails(err).problems
  if (!Array.isArray(raw)) return []
  const out: RuleProblem[] = []
  for (const item of raw) {
    if (!item || typeof item !== "object") continue
    const p = item as { rule_index?: unknown; field?: unknown; message?: unknown }
    if (typeof p.message !== "string") continue
    out.push({
      ruleIndex: typeof p.rule_index === "number" ? p.rule_index : null,
      field: typeof p.field === "string" ? p.field : null,
      message: p.message,
    })
  }
  return out
}
