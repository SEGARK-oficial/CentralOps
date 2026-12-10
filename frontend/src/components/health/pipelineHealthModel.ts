/**
 * Modelo puro da tela /pipeline-health: deriva o estado HONESTO de cada
 * integração e destino, o motivo, a ordem de severidade e os links filtrados.
 *
 * Regras que esta camada garante (revisão de UI/UX, seção 8):
 *   - falha de leitura vira "Sem leitura" (`no_reading`), NUNCA `unknown` com
 *     zeros sintéticos — métricas ausentes ficam `null`;
 *   - "Aguardando 1ª coleta" (`awaiting`) é separado de "com problema";
 *   - `paused` é estado próprio (atraso esperado, não incidente);
 *   - o motivo vem de `stale_stream`, `backlog_detected` e `last_error`.
 */
import type { DestinationHealthItem, Integration, IntegrationPipelineHealth } from "@/types"
import type { HealthStatus } from "@/components/ui/StatusBadge/StatusBadge"

export type PipelineRowState = "unhealthy" | "no_reading" | "degraded" | "paused" | "awaiting" | "healthy"

/** Ordem dos contadores/filtros e de severidade (0 = mais grave). */
export const PIPELINE_STATES: readonly PipelineRowState[] = [
  "unhealthy",
  "degraded",
  "no_reading",
  "paused",
  "awaiting",
  "healthy",
] as const

const STATE_RANK: Record<PipelineRowState, number> = {
  unhealthy: 0,
  no_reading: 1,
  degraded: 2,
  paused: 3,
  awaiting: 4,
  healthy: 5,
}

/** Estados que entram em "Exigem atenção". */
export const ATTENTION_STATES: ReadonlySet<PipelineRowState> = new Set(["unhealthy", "no_reading", "degraded"])

/** `StatusBadge` correspondente (o rótulo vem da tela: `pipelineHealthPage.state.*`). */
export const STATE_BADGE: Record<PipelineRowState, HealthStatus> = {
  unhealthy: "unhealthy",
  degraded: "degraded",
  no_reading: "no_data",
  paused: "paused",
  awaiting: "unknown",
  healthy: "healthy",
}

/** Motivo estruturado — a tela traduz (`pipelineHealthPage.reason.*`). */
export type PipelineReason =
  | { code: "stale_stream"; stream: string; seconds: number | null }
  | { code: "no_recent_collection"; seconds: number }
  | { code: "backlog"; seconds: number | null }
  | { code: "last_error"; message: string }
  | { code: "repeated_failures" }
  | { code: "degraded_generic" }
  | { code: "no_reading"; message: string | null }
  | { code: "paused"; since: string | null }
  | { code: "awaiting" }

export interface IntegrationRow {
  kind: "integration"
  /** Chave estável da linha e da seleção: `int:{id}`. */
  key: string
  id: number
  integration: Integration
  /** `null` = a leitura de saúde não trouxe esta integração (ou falhou). */
  health: IntegrationPipelineHealth | null
  state: PipelineRowState
  reason: PipelineReason | null
  name: string
  platform: string
  organizationId: number
  organizationName: string
  /** Campos planos para ordenação no `DataTable`. */
  stateRank: number
  lastCollectionSeconds: number | null
  dataLagSeconds: number | null
  eventsPerMinute: number | null
  quarantine24h: number | null
  drift24h: number | null
  /** Maior atraso conhecido (dados ou stream parado) — desempate de severidade. */
  delaySeconds: number
}

export type DestinationRowState = "unhealthy" | "degraded" | "no_reading" | "disabled" | "healthy"

export interface DestinationRow {
  kind: "destination"
  key: string
  id: string
  name: string
  destinationKind: string
  organizationId: number | null
  health: DestinationHealthItem
  state: DestinationRowState
  /** Exige atenção: indisponível, degradado (fila de falhas) ou sem leitura, e ligado. */
  problem: boolean
  stateRank: number
  eventsPerMinute: number | null
  dlq24h: number
  breaker: string | null
}

export type AttentionRow = IntegrationRow | DestinationRow

/** Integrações agregadoras (Partner/Organization) não têm ciclo de coleta próprio. */
export function isCollectingIntegration(i: Integration): boolean {
  return i.kind !== "partner" && i.kind !== "organization"
}

export function deriveIntegrationState(
  integration: Integration,
  health: IntegrationPipelineHealth | null,
): PipelineRowState {
  if (integration.collection_paused || health?.status === "paused") return "paused"
  if (!health) return "no_reading"
  switch (health.status) {
    case "unhealthy":
      return "unhealthy"
    case "degraded":
      return "degraded"
    case "unknown":
      return "awaiting"
    case "healthy":
      return "healthy"
    default:
      return "no_reading"
  }
}

export function deriveIntegrationReason(
  state: PipelineRowState,
  integration: Integration,
  health: IntegrationPipelineHealth | null,
  readError: string | null,
): PipelineReason | null {
  if (state === "no_reading") return { code: "no_reading", message: readError }
  if (state === "paused") {
    return { code: "paused", since: health?.paused_at ?? integration.collection_paused_at ?? null }
  }
  if (state === "awaiting") return { code: "awaiting" }
  if (!health || state === "healthy") return null
  if (state === "unhealthy") {
    if (health.stale_stream) {
      return { code: "stale_stream", stream: health.stale_stream, seconds: health.stale_stream_lag_seconds ?? null }
    }
    if (health.lag_seconds != null && health.lag_seconds > 300) {
      return { code: "no_recent_collection", seconds: health.lag_seconds }
    }
    if (health.last_error) return { code: "last_error", message: summarizeError(health.last_error) }
    return { code: "repeated_failures" }
  }
  // degraded
  if (health.backlog_detected && health.watermark_lag_seconds != null) {
    return { code: "backlog", seconds: health.watermark_lag_seconds }
  }
  if (health.last_error) return { code: "last_error", message: summarizeError(health.last_error) }
  if (health.backlog_detected) return { code: "backlog", seconds: null }
  return { code: "degraded_generic" }
}

/** Primeira linha do erro, sem espaços repetidos — o detalhe fica no drawer. */
export function summarizeError(message: string): string {
  const firstLine = message.split(/\r?\n/).find((l) => l.trim() !== "") ?? message
  return firstLine.replace(/\s+/g, " ").trim()
}

export function buildIntegrationRow(
  integration: Integration,
  health: IntegrationPipelineHealth | null,
  readError: string | null,
): IntegrationRow {
  const state = deriveIntegrationState(integration, health)
  const delays = [health?.watermark_lag_seconds, health?.stale_stream_lag_seconds, state === "unhealthy" ? health?.lag_seconds : null]
    .filter((v): v is number => typeof v === "number" && Number.isFinite(v))
  return {
    kind: "integration",
    key: integrationKey(integration.id),
    id: integration.id,
    integration,
    health,
    state,
    reason: deriveIntegrationReason(state, integration, health, readError),
    name: integration.name,
    platform: String(integration.platform),
    organizationId: integration.organization_id,
    organizationName: integration.organization_name ?? "",
    stateRank: STATE_RANK[state],
    lastCollectionSeconds: health?.lag_seconds ?? null,
    dataLagSeconds: health?.watermark_lag_seconds ?? null,
    // Antes da 1ª coleta não há vazão medida: 0 seria um zero falso ("—").
    eventsPerMinute: state === "awaiting" ? null : (health?.events_per_minute ?? null),
    quarantine24h: health ? health.quarantine_count_24h : null,
    drift24h: health ? health.drift_count_24h : null,
    delaySeconds: delays.length ? Math.max(...delays) : 0,
  }
}

const DEST_RANK: Record<DestinationRowState, number> = {
  unhealthy: 0,
  no_reading: 1,
  degraded: 2,
  disabled: 4,
  healthy: 5,
}

export function buildDestinationRow(
  health: DestinationHealthItem,
  organizationId: number | null,
): DestinationRow {
  const state: DestinationRowState = !health.enabled || health.status === "disabled"
    ? "disabled"
    : health.status === "unhealthy"
      ? "unhealthy"
      : health.status === "degraded"
        ? "degraded"
        : health.status === "healthy"
          ? "healthy"
          : "no_reading"
  return {
    kind: "destination",
    key: `dest:${health.destination_id}`,
    id: health.destination_id,
    name: health.name,
    destinationKind: health.kind,
    organizationId,
    health,
    state,
    problem: state === "unhealthy" || state === "degraded" || state === "no_reading",
    stateRank: DEST_RANK[state],
    // Unidade única na tela: eventos/min (o backend mede eventos/s na janela de 1 h).
    eventsPerMinute: health.eps != null && Number.isFinite(health.eps) ? health.eps * 60 : null,
    dlq24h: health.dlq_24h,
    breaker: health.breaker_state ?? null,
  }
}

export const DESTINATION_BADGE: Record<DestinationRowState, HealthStatus> = {
  unhealthy: "unhealthy",
  degraded: "degraded",
  no_reading: "no_data",
  disabled: "paused",
  healthy: "healthy",
}

/** Severidade, depois atraso dos dados (maior primeiro), depois nome. */
export function compareBySeverity(a: AttentionRow, b: AttentionRow): number {
  if (a.stateRank !== b.stateRank) return a.stateRank - b.stateRank
  const da = a.kind === "integration" ? a.delaySeconds : 0
  const db = b.kind === "integration" ? b.delaySeconds : 0
  if (da !== db) return db - da
  return a.name.localeCompare(b.name)
}

export function integrationKey(id: number): string {
  return `int:${id}`
}

export function parseIntegrationKey(key: string): number | null {
  if (!key.startsWith("int:")) return null
  const n = Number(key.slice(4))
  return Number.isInteger(n) ? n : null
}

// ── Links filtrados (registros de cada etapa) ─────────────────────────────────

/** Quarentena da integração. `status=all` porque a contagem de 24 h inclui os já reprocessados. */
export function quarantineLink(integrationId: number, extra?: Record<string, string>): string {
  const qs = new URLSearchParams({ integration_id: String(integrationId), status: "all", ...extra })
  return `/quarantine?${qs.toString()}`
}

/** Drift do fornecedor da integração (o drift é por `vendor` = plataforma; status "novo" = o que a contagem soma). */
export function driftLink(platform: string): string {
  const qs = new URLSearchParams({ vendor: platform, status: "new" })
  return `/drift?${qs.toString()}`
}

export function integrationTabLink(integrationId: number, tab: "pipeline-health" | "destinations" | "health" | "overview"): string {
  return `/integrations/${encodeURIComponent(integrationId)}?tab=${tab}`
}
