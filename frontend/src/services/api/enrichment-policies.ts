import { apiRequest } from "./_core"
import { type EnrichmentPolicy } from "./enrichment-infra"

// ── Políticas: escrita ──────────────────────────────────────────────────────

export interface EnrichmentPolicyCreateRequest {
  name: string
  organization_id?: number | null
  description?: string | null
}

export interface EnrichmentPolicyVersion {
  id: string
  version_number: number
  commit_message: string
  author_user_id: number | null
  author?: string | null
  created_at: string | null
  is_current: boolean
  summary: {
    version: number
    rule_count: number
    has_local: boolean
    has_remote: boolean
    rules: Array<{
      id: string
      enricher: string
      table: string | null
      mode: string
      key: { source: string; kind: string }
      targets: string[]
      tags: string[]
      on_miss: string
      on_multi: string
      on_error: string
    }>
  } | null
}

/** Uma regra de política, no formato aceito por `POST .../policies/{id}/versions`. */
export interface EnrichmentRule {
  id: string
  enricher: string
  table?: string | null
  /** Nome da `EnrichmentSource` desta org. A credencial NUNCA vai na regra. */
  source?: string | null
  key: { source: string; kind: string; normalize?: string[] }
  when?: Record<string, unknown> | null
  outputs: Array<{ from: string; target: string; default?: unknown }>
  tags?: string[]
  on_miss?: "skip" | "default" | "tag"
  on_multi?: "first" | "error" | "array"
  on_error?: "skip" | "tag"
  overwrite?: boolean
  mode?: "local" | "remote"
  ttl_s?: number
  negative_ttl_s?: number
  entry_ttl_s?: number
}

export async function createEnrichmentPolicy(data: EnrichmentPolicyCreateRequest) {
  return apiRequest<EnrichmentPolicy>("/collectors/enrichment/policies", {
    method: "POST",
    body: JSON.stringify(data),
  })
}

export async function listEnrichmentPolicyVersions(policyId: string) {
  return apiRequest<EnrichmentPolicyVersion[]>(`/collectors/enrichment/policies/${encodeURIComponent(policyId)}/versions`)
}

/**
 * Regras CRUAS de uma versão, para carregar no editor.
 *
 * Não dá para editar a partir do `summary` da listagem: ele achata cada output
 * em `targets` (perde o `from`) e não carrega o `when`. Publicar em cima dele
 * apagaria a condição que estava na versão.
 */
export interface EnrichmentKeySourceSuggestion {
  path: string
  rule_count: number
  vendors: string[]
}

/**
 * Caminhos que a organização de fato produz, para o campo `key.source`.
 *
 * `from_active_mappings=false` significa que a org ainda não tem integração
 * ativa e a lista é o catálogo OCSF comum — a UI deve dizer isso, em vez de
 * apresentar um fallback estático como se fosse o inventário do cliente.
 */
export async function listEnrichmentKeySources(params: { organization_id?: number }) {
  const qs = new URLSearchParams()
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  return apiRequest<{
    organization_id: number
    from_active_mappings: boolean
    suggestions: EnrichmentKeySourceSuggestion[]
  }>(`/collectors/enrichment/key-sources?${qs.toString()}`)
}

export async function getEnrichmentPolicyVersion(policyId: string, versionId: string) {
  return apiRequest<{ id: string; version_number: number; rules: EnrichmentRule[] }>(
    `/collectors/enrichment/policies/${encodeURIComponent(policyId)}/versions/${encodeURIComponent(versionId)}`,
  )
}

/** Leitura por regra: achou, procurou e não achou, sem resposta, a chave não
    vale para a fonte, não disparou. */
export type EnrichmentRuleState =
  | "hit"
  | "no_hit"
  | "mostly_no_answer"
  | "no_answer"
  | "not_applicable"
  | "idle"

export interface EnrichmentRuleMetrics {
  rule_id: string
  enricher?: string | null
  source?: string | null
  table?: string | null
  hit: number
  miss: number
  /** A chave não se aplica à fonte (IP interno numa lista pública). Não é falha. */
  skipped: number
  /** Devia ter respondido e não respondeu. Ausente em servidor anterior. */
  degraded?: number
  error: number
  state?: EnrichmentRuleState | null
  /** Causa verificável de a regra não achar nada, no idioma da requisição. */
  diagnosis?: string | null
  diagnosis_code?: string | null
}

export interface EnrichmentActivityEntry {
  ts: number
  kind: "table_load" | "remote_batch"
  ok: boolean
  rule_id?: string | null
  enricher?: string | null
  source?: string | null
  reason?: string | null
  /** O motivo em linguagem de operador, no idioma da requisição. */
  message?: string | null
  /** O que o provedor disse, sem tradução. */
  detail?: string | null
  keys?: number | null
  entries?: number | null
  latency_ms?: number | null
}

/** Contadores por regra na janela. O teto de 180 min vem da retenção do store. */
export async function getEnrichmentMetrics(params: {
  organization_id?: number
  range_minutes?: number
}) {
  const qs = new URLSearchParams()
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  if (params.range_minutes != null) qs.set("range_minutes", String(params.range_minutes))
  return apiRequest<{
    organization_id: number
    range_minutes: number
    /** `false` = os contadores não puderam ser lidos; zeros não valem. */
    available?: boolean
    policy_id?: string | null
    /** Política efetivamente aplicada. `null` = nenhuma habilitada com versão. */
    policy_name?: string | null
    rules: EnrichmentRuleMetrics[]
  }>(`/collectors/enrichment/metrics?${qs.toString()}`)
}

/** Últimas tentativas de consulta (uma por ciclo ou por lote, nunca por evento). */
export async function getEnrichmentActivity(params: {
  organization_id?: number
  limit?: number
  kind?: string
  only_failures?: boolean
}) {
  const qs = new URLSearchParams()
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  if (params.limit != null) qs.set("limit", String(params.limit))
  if (params.kind) qs.set("kind", params.kind)
  if (params.only_failures) qs.set("only_failures", "true")
  return apiRequest<{
    organization_id: number
    available?: boolean
    entries: EnrichmentActivityEntry[]
  }>(
    `/collectors/enrichment/activity?${qs.toString()}`,
  )
}

export async function commitEnrichmentPolicyVersion(
  policyId: string,
  data: {
    rules: EnrichmentRule[]
    commit_message: string
    /** Versão sobre a qual se trabalhou; `null` = a política não tinha versão. */
    base_version_id?: string | null
  },
) {
  return apiRequest<EnrichmentPolicyVersion>(`/collectors/enrichment/policies/${encodeURIComponent(policyId)}/versions`, {
    method: "POST",
    body: JSON.stringify(data),
  })
}

export async function rollbackEnrichmentPolicy(
  policyId: string,
  versionId: string,
  /** Omitido = não confere se a versão vigente mudou. */
  baseVersionId?: string | null,
) {
  return apiRequest<EnrichmentPolicy>(`/collectors/enrichment/policies/${encodeURIComponent(policyId)}/rollback`, {
    method: "POST",
    body: JSON.stringify({
      version_id: versionId,
      ...(baseVersionId !== undefined ? { base_version_id: baseVersionId } : {}),
    }),
  })
}

export async function setEnrichmentPolicyEnabled(policyId: string, enabled: boolean) {
  return apiRequest<EnrichmentPolicy>(
    `/collectors/enrichment/policies/${encodeURIComponent(policyId)}/enable?enabled=${enabled ? "true" : "false"}`,
    { method: "POST" },
  )
}

// ── Dry-run ──────────────────────────────────────────────────────────────────

export interface EnrichmentDryRunRequest {
  rules: EnrichmentRule[]
  sample: Record<string, unknown>
  tables?: Record<string, Record<string, unknown>>
  /** Com um dos dois, o teste usa as tabelas publicadas da organização. */
  policy_id?: string
  organization_id?: number
}

export type EnrichmentDryRunStatus = "hit" | "miss" | "not_applicable" | "not_tested" | "error"

export interface EnrichmentDryRunRule {
  rule_id: string
  rule_index: number
  enricher: string
  status: EnrichmentDryRunStatus
  reason?: string | null
  /** Motivo no idioma da requisição. */
  message: string
  table?: string | null
  source?: string | null
  key_path?: string | null
  key?: string | null
  written: Array<{ target: string; value?: unknown }>
  missing_fields: string[]
}

export interface EnrichmentDryRunResponse {
  ok: boolean
  summary: EnrichmentPolicyVersion["summary"]
  enriched: Record<string, unknown>
  hits: Record<string, number>
  misses: Record<string, number>
  skipped: Record<string, number>
  errors: Record<string, number>
  bytes_added: number
  rules?: EnrichmentDryRunRule[]
  organization_id?: number | null
}

export async function dryRunEnrichment(data: EnrichmentDryRunRequest) {
  return apiRequest<EnrichmentDryRunResponse>("/collectors/enrichment/dry-run", {
    method: "POST",
    body: JSON.stringify(data),
  })
}

export interface EnrichmentSampleSource {
  vendor: string
  event_type: string
  sample_count: number
}

/** De onde dá para tirar um evento real da organização, com amostra primeiro. */
export async function listEnrichmentSampleSources(params: { organization_id: number }) {
  return apiRequest<{
    organization_id: number
    available: boolean
    sources: EnrichmentSampleSource[]
  }>(`/collectors/enrichment/sample-sources?organization_id=${params.organization_id}`)
}

/**
 * Evento real já normalizado pelo mapeamento vigente, pronto para o teste.
 *
 * `event: null` vem com `reason`/`message` dizendo por que não deu: entregar a
 * amostra crua faria toda regra parecer "campo ausente".
 */
export async function getEnrichmentSampleEvent(params: {
  organization_id: number
  vendor: string
  event_type: string
}) {
  const qs = new URLSearchParams({
    organization_id: String(params.organization_id),
    vendor: params.vendor,
    event_type: params.event_type,
  })
  return apiRequest<{
    organization_id: number
    vendor: string
    event_type: string
    event: Record<string, unknown> | null
    mapping_version_number?: number | null
    reason?: string | null
    message?: string | null
  }>(`/collectors/enrichment/sample-event?${qs.toString()}`)
}

