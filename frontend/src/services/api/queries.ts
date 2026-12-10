import { apiRequest } from "./_core"
import type {
  CreateQueryRequest,
  Query,
  QueryBulkDeleteResponse,
  QueryBulkUpdateRequest,
  QueryBulkUpdateResponse,
  UpdateQueryRequest,
} from "@/types"

interface RequestOpts {
  signal?: AbortSignal
}

export async function listQueries(opts: RequestOpts = {}) {
  return apiRequest<Query[]>("/queries/", { signal: opts.signal })
}

export async function createQuery(data: CreateQueryRequest) {
  return apiRequest<Query>("/queries/", {
    method: "POST",
    body: JSON.stringify(data),
  })
}

/**
 * Edita uma query salva. `null` em `description`/`dialect`/`spec_kind` LIMPA o
 * valor no servidor (ausente = não muda) — por isso o formulário envia `null`
 * explícito quando o campo foi esvaziado.
 */
export async function updateQuery(id: number, data: UpdateQueryRequest) {
  return apiRequest<Query>(`/queries/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(data),
  })
}

export async function deleteQuery(id: number) {
  return apiRequest<void>(`/queries/${encodeURIComponent(id)}`, {
    method: "DELETE",
  })
}

export async function getQuery(id: number) {
  return apiRequest<Query>(`/queries/${encodeURIComponent(id)}`)
}

/** Exclui até 500 queries num commit. Query com agendamento volta em `errors` (`linked_to_schedule`). */
export async function bulkDeleteQueries(ids: number[]) {
  return apiRequest<QueryBulkDeleteResponse>("/queries/bulk-delete", {
    method: "POST",
    body: JSON.stringify({ ids }),
  })
}

/** Altera severidade, forma do achado e/ou clientes padrão de até 500 queries. */
export async function bulkUpdateQueries(data: QueryBulkUpdateRequest) {
  return apiRequest<QueryBulkUpdateResponse>("/queries/bulk-update", {
    method: "POST",
    body: JSON.stringify(data),
  })
}
