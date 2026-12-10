import i18n from "@/i18n"
import { ApiRequestError, BASE_URL, DEFAULT_REQUEST_TIMEOUT_MS, apiRequest } from "./_core"
import type {
  QueryCapabilityRead,
  QueryJobBulkCancelResponse,
  QueryJobLimitsRead,
  QueryJobListPage,
  QueryJobListParams,
  QueryJobRead,
  QueryJobSubmitRequest,
} from "@/types"

const QUERY_JOBS_BASE = "/query-jobs"

/** Catálogo de dialetos de query suportados (só exige autenticação). */
export async function listQueryCapabilities() {
  return apiRequest<QueryCapabilityRead[]>("/providers/query-capabilities")
}

/**
 * Tetos e regras de submissão por integração (QUERY_RUN). É a fonte do
 * formulário de busca federada: agrupa fontes por organização e dá o teto de
 * janela que o servidor vai aplicar. Sem `organizationId`, todas as
 * organizações acessíveis.
 */
export async function getQueryJobLimits(organizationId?: number | null, signal?: AbortSignal) {
  const params = new URLSearchParams()
  if (organizationId != null) params.set("organization_id", String(organizationId))
  const qs = params.toString()
  return apiRequest<QueryJobLimitsRead>(`${QUERY_JOBS_BASE}/limits${qs ? `?${qs}` : ""}`, { signal })
}

/** Submete um job de query federada (202 → job com status submitted). QUERY_RUN. */
export async function submitQueryJob(data: QueryJobSubmitRequest, signal?: AbortSignal) {
  return apiRequest<QueryJobRead>(QUERY_JOBS_BASE, {
    method: "POST",
    body: JSON.stringify(data),
    signal,
  })
}

/** Poll do estado de um job. `signal` permite abortar o polling no unmount. */
export async function getQueryJob(jobId: string, signal?: AbortSignal) {
  return apiRequest<QueryJobRead>(`${QUERY_JOBS_BASE}/${encodeURIComponent(jobId)}`, { signal })
}

/**
 * Cancela um job `submitted`/`running`. Só a espera e a gravação locais param:
 * a consulta já enviada ao fornecedor segue até terminar lá.
 * 404 `query_job.not_found`; 409 `query_job.already_finished`.
 */
export async function cancelQueryJob(jobId: string) {
  return apiRequest<QueryJobRead>(`${QUERY_JOBS_BASE}/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  })
}

/** Cancela até 200 jobs; resultado por item (`not_found` | `already_finished`). */
export async function bulkCancelQueryJobs(ids: string[]) {
  return apiRequest<QueryJobBulkCancelResponse>(`${QUERY_JOBS_BASE}/bulk/cancel`, {
    method: "POST",
    body: JSON.stringify({ ids }),
  })
}

function buildListQuery(params: QueryJobListParams): string {
  const qs = new URLSearchParams()
  qs.set("limit", String(params.limit ?? 50))
  if (params.offset) qs.set("offset", String(params.offset))
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  for (const status of params.status ?? []) qs.append("status", status)
  if (params.mine) qs.set("mine", "true")
  if (params.origin) qs.set("origin", params.origin)
  const q = params.q?.trim()
  if (q) qs.set("q", q)
  return qs.toString()
}

function readIntHeader(res: Response, name: string, fallback: number): number {
  const raw = res.headers.get(name)
  const n = raw ? Number.parseInt(raw, 10) : Number.NaN
  return Number.isFinite(n) ? n : fallback
}

/**
 * Lista os jobs visíveis (org-scoped), mais recentes primeiro, com o total da
 * população filtrada. `apiRequest` descarta os headers, então aqui é `fetch`
 * cru (mesmo molde de `countActiveOrganizations`), com o mesmo timeout,
 * `Accept-Language`, evento de sessão expirada e envelope de erro.
 */
export async function listQueryJobs(
  params: QueryJobListParams = {},
  signal?: AbortSignal,
): Promise<QueryJobListPage> {
  const timeout = new AbortController()
  const timer = setTimeout(
    () => timeout.abort(new DOMException(i18n.t("common:feedback.requestTimeout"), "TimeoutError")),
    DEFAULT_REQUEST_TIMEOUT_MS,
  )
  const onCallerAbort = () => timeout.abort(signal?.reason)
  if (signal) {
    if (signal.aborted) timeout.abort(signal.reason)
    else signal.addEventListener("abort", onCallerAbort, { once: true })
  }
  try {
    const res = await fetch(`${BASE_URL}${QUERY_JOBS_BASE}?${buildListQuery(params)}`, {
      credentials: "include",
      headers: {
        "Content-Type": "application/json",
        "Accept-Language": i18n.language || "pt",
      },
      signal: timeout.signal,
    })
    if (!res.ok) {
      if (res.status === 401 && typeof window !== "undefined") {
        window.dispatchEvent(new CustomEvent("app-auth-expired"))
      }
      let message = `HTTP error! status: ${res.status}`
      let code: string | undefined
      let details: Record<string, unknown> | undefined
      try {
        const body = await res.json()
        const structured = body?.error
        if (structured && typeof structured === "object") {
          if (typeof structured.message === "string") message = structured.message
          if (typeof structured.code === "string") code = structured.code
          if (structured.details && typeof structured.details === "object") details = structured.details
        } else if (typeof body?.detail === "string") {
          message = body.detail
        }
      } catch {
        // corpo sem JSON: mantém a mensagem padrão
      }
      throw new ApiRequestError(message, res.status, code, details)
    }
    const items = (await res.json()) as QueryJobRead[]
    const limit = params.limit ?? 50
    return {
      items,
      total: readIntHeader(res, "X-Total-Count", (params.offset ?? 0) + items.length),
      offset: readIntHeader(res, "X-Offset", params.offset ?? 0),
      limit: readIntHeader(res, "X-Limit", limit),
    }
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener("abort", onCallerAbort)
  }
}
