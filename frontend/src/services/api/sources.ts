import { apiRequest } from "./_core"
import type { ApiRequestOptions } from "./_core"

// ── Catálogo de fontes ───────────────────────────────────────
export interface CatalogFieldMatch {
  source: string | null
  target: string | null
  mapped: boolean
}
export interface CatalogEntry {
  platform: string
  display_name: string
  category: string
  description: string
  icon_id: string | null
  docs_url: string | null
  transport: string
  stream: string
  event_type: string
  ocsf_class_uid: number | null
  ocsf_class_name: string | null
  definition_id: string | null
  mapped_fields: number
  unmapped_fields: number
  integrations: number
  /** `null` = o backend não conseguiu contar (Redis fora). */
  samples: number | null
  matches: CatalogFieldMatch[]
  match_count: number
}
export interface CatalogResult {
  entries: CatalogEntry[]
  total: number
  categories: string[]
}
export type CatalogOnly = "all" | "in_use" | "unmapped"

export async function searchSourceCatalog(
  params: { q?: string; category?: string; only?: CatalogOnly; limit?: number; offset?: number },
  options?: Pick<ApiRequestOptions, "signal">,
): Promise<CatalogResult> {
  const query = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") query.set(key, String(value))
  }
  return apiRequest<CatalogResult>(`/source-catalog?${query.toString()}`, options)
}

// ── Conectores REST declarativos ─────────────────────────────
export type RestAuthType = "none" | "bearer" | "header" | "query" | "basic" | "oauth2_client_credentials"
export type RestPaginationType = "none" | "page" | "offset" | "cursor" | "link_header" | "next_url"

export interface RestAuth {
  type: RestAuthType
  name?: string | null
  prefix?: string
  token_path?: string | null
  scope?: string | null
  separate_host?: boolean
}
export interface RestPagination {
  type: RestPaginationType
  param?: string | null
  size_param?: string | null
  page_size: number
  first_page: number
  next_path?: string | null
}
export interface RestCursor {
  param: string
  field: string
  format: "iso" | "epoch_s" | "epoch_ms"
  lookback_minutes: number
  overlap_minutes: number
}
export interface RestStream {
  name: string
  description: string
  path: string
  query: Record<string, string>
  records_path: string
  id_path?: string | null
  pagination: RestPagination
  cursor?: RestCursor | null
  schedule_seconds: number
  ocsf_class_uid: number
}
export interface RestSpec {
  auth: RestAuth
  headers: Record<string, string>
  base_url_example: string
  streams: RestStream[]
}
export interface RestConnector {
  id: number
  slug: string
  platform: string
  display_name: string
  description: string | null
  docs_url: string | null
  spec: RestSpec
  revision: number
  integrations: number
  mappings: { stream: string; definition_id: string | null }[]
  updated_at: string
}
export interface RestConnectorBody {
  display_name: string
  description: string | null
  docs_url: string | null
  spec: RestSpec
}
export interface RestPreview {
  ok: boolean
  detail: string
  records: Record<string, unknown>[]
  record_count: number
  has_next_page: boolean
  warnings: string[]
  top_level_keys: string[]
  latency_ms: number | null
}
export interface OpenApiCandidate {
  stream: RestStream
  /** O que o importador não conseguiu confirmar: id_path, pagination, cursor, records_path, query. */
  review: string[]
  suggested: boolean
}
export interface OpenApiDraft {
  slug: string
  display_name: string
  description: string
  base_url: string
  auth: RestAuth
  auth_review: string[]
  candidates: OpenApiCandidate[]
  skipped: { path_params: number; invalid: number }
  truncated: boolean
}

export async function listRestConnectors(options?: Pick<ApiRequestOptions, "signal">): Promise<RestConnector[]> {
  return apiRequest<RestConnector[]>("/rest-connectors", options)
}
export async function createRestConnector(body: RestConnectorBody & { slug: string }): Promise<RestConnector> {
  return apiRequest<RestConnector>("/rest-connectors", { method: "POST", body: JSON.stringify(body) })
}
export async function updateRestConnector(id: number, body: RestConnectorBody & { revision: number }): Promise<RestConnector> {
  return apiRequest<RestConnector>(`/rest-connectors/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(body),
  })
}
export async function deleteRestConnector(id: number): Promise<void> {
  await apiRequest<void>(`/rest-connectors/${encodeURIComponent(id)}`, { method: "DELETE" })
}
export async function previewRestConnector(spec: RestSpec, stream: string, config: Record<string, string>): Promise<RestPreview> {
  return apiRequest<RestPreview>("/rest-connectors/preview", {
    method: "POST",
    body: JSON.stringify({ spec, stream, config }),
  })
}
export async function importOpenApi(content: string): Promise<OpenApiDraft> {
  return apiRequest<OpenApiDraft>("/rest-connectors/import-openapi", {
    method: "POST",
    body: JSON.stringify({ content }),
  })
}
