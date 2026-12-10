import { apiRequest } from "./_core"
import type {
  CorrelationLimitsRead,
  CorrelationRuleCreate,
  CorrelationRuleMetricsRead,
  CorrelationRulePreviewRequest,
  CorrelationRulePreviewResult,
  CorrelationRuleRead,
  CorrelationRuleUpdate,
  DetectionRead,
  DetectionStatusUpdate,
} from "@/types"
import type {
  DetectionBulkStatusRequest,
  DetectionBulkStatusResponse,
  DetectionCountsResponse,
  DetectionFilterParams,
  DetectionListParams,
} from "@/types"
import type {
  CorrelationRuleBulkRequest,
  CorrelationRuleBulkResponse,
  CorrelationRuleImportRequest,
  CorrelationRuleImportResponse,
} from "@/types"

const DETECTIONS_BASE = "/detections"
const CORRELATION_RULES_BASE = "/correlation-rules"

/** Opções de transporte das funções de detecção (cancelamento por troca de filtro). */
export interface DetectionRequestOptions {
  signal?: AbortSignal
}

/**
 * Filtros comuns à lista e à contagem — o MESMO predicado nos dois, para a aba
 * "Abertas 12" abrir exatamente 12 linhas. Listas viram parâmetro repetido.
 */
function detectionFilterQuery(params: DetectionFilterParams = {}): URLSearchParams {
  const q = new URLSearchParams()
  if (params.organization_id != null) q.set("organization_id", String(params.organization_id))
  for (const id of params.severity_id ?? []) q.append("severity_id", String(id))
  if (params.min_severity_id != null) q.set("min_severity_id", String(params.min_severity_id))
  for (const s of params.source ?? []) q.append("source", s)
  const text = params.q?.trim()
  if (text) q.set("q", text)
  return q
}

/**
 * Lista paginada (`offset`/`limit` 1..500), ordenada por `sort` (padrão
 * `-last_seen`). O total vem de `countDetections` com os mesmos filtros.
 * Organização fora do escopo → 404 `detection.organization_not_found`.
 */
export async function listDetections(params: DetectionListParams = {}, options: DetectionRequestOptions = {}) {
  const q = detectionFilterQuery(params)
  if (params.status_filter) q.set("status_filter", params.status_filter)
  if (params.sort) q.set("sort", params.sort)
  if (params.offset) q.set("offset", String(params.offset))
  if (params.limit) q.set("limit", String(params.limit))
  const qs = q.toString()
  return apiRequest<DetectionRead[]>(`${DETECTIONS_BASE}${qs ? `?${qs}` : ""}`, { signal: options.signal })
}

/** Totais por status (`open`/`ack`/`closed`) sob os filtros da lista, sem o de status. */
export async function countDetections(params: DetectionFilterParams = {}, options: DetectionRequestOptions = {}) {
  const qs = detectionFilterQuery(params).toString()
  return apiRequest<DetectionCountsResponse>(`${DETECTIONS_BASE}/counts${qs ? `?${qs}` : ""}`, { signal: options.signal })
}

export async function getDetection(id: number, options: DetectionRequestOptions = {}) {
  return apiRequest<DetectionRead>(`${DETECTIONS_BASE}/${id}`, { signal: options.signal })
}

/** Triagem: muda o status de uma detecção (open→ack→closed). QUERY_RUN. */
export async function updateDetectionStatus(id: number, payload: DetectionStatusUpdate) {
  return apiRequest<DetectionRead>(`${DETECTIONS_BASE}/${id}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  })
}

/**
 * Triagem em lote (QUERY_RUN, 1..500 ids, um commit). Id inexistente ou de
 * outro tenant volta em `errors[{code:"not_found"}]`; já no status pedido conta
 * em `unchanged` (sem evento).
 */
export async function bulkUpdateDetectionStatus(payload: DetectionBulkStatusRequest) {
  return apiRequest<DetectionBulkStatusResponse>(`${DETECTIONS_BASE}/bulk/status`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

/**
 * Lista regras de correlação org-scoped. QUERY_RUN.
 *
 * `include_inflight_status` é OPT-IN e não default: ele custa um COUNT e uma
 * compilação por organização presente na resposta. Sem ele o backend devolve
 * `not_evaluated_inflight: false` em todas — e esse `false` é "não calculado",
 * não "está rodando". Quem for renderizar o aviso PRECISA pedir o cálculo.
 */
export async function listCorrelationRules(
  params: { include_inflight_status?: boolean; organization_id?: number | null } = {},
  options: { signal?: AbortSignal } = {},
) {
  const qs = new URLSearchParams()
  if (params.include_inflight_status) qs.set("include_inflight_status", "true")
  // Org fora do escopo do usuário ⇒ lista vazia (o backend não confirma que existe).
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  const query = qs.toString()
  return apiRequest<CorrelationRuleRead[]>(`${CORRELATION_RULES_BASE}${query ? `?${query}` : ""}`, {
    signal: options.signal,
  })
}

/**
 * Tetos e truncamento da avaliação em voo, para UMA org (ADR-0015). QUERY_RUN.
 *
 * Sem `organization_id` o backend assume a org do usuário; um usuário global
 * SEM org recebe 400 em vez de uma agregação cross-tenant — os tetos são por
 * org e somá-los produziria um número que não descreve organização nenhuma.
 */
export async function getCorrelationLimits(
  params: { organization_id?: number } = {},
  options: { signal?: AbortSignal } = {},
) {
  const qs = new URLSearchParams()
  if (params.organization_id != null) qs.set("organization_id", String(params.organization_id))
  const query = qs.toString()
  return apiRequest<CorrelationLimitsRead>(`${CORRELATION_RULES_BASE}/limits${query ? `?${query}` : ""}`, {
    signal: options.signal,
  })
}

/**
 * Ação em lote sobre até 200 regras (QUERY_SAVE), com resultado por item.
 * `dry_run: true` calcula o efeito (inclusive `inflight_impact`, "quem fica
 * fora do teto") sem gravar — use antes da confirmação de habilitar/prioridade.
 * Valor inválido ⇒ 422 `correlation_rule.bulk_invalid_value`.
 */
export async function bulkCorrelationRules(payload: CorrelationRuleBulkRequest) {
  return apiRequest<CorrelationRuleBulkResponse>(`${CORRELATION_RULES_BASE}/bulk`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

/**
 * Importa regras no formato do GET (QUERY_SAVE). `dry_run: true` só valida e
 * devolve o veredito por regra; gravar exige `dry_run: false` explícito.
 * Usuário de escopo global precisa informar `organization_id` (destino).
 */
export async function importCorrelationRules(payload: CorrelationRuleImportRequest) {
  return apiRequest<CorrelationRuleImportResponse>(`${CORRELATION_RULES_BASE}/import`, {
    method: "POST",
    body: JSON.stringify(payload),
  })
}

/**
 * Disparos, overflow e erros de UMA regra na janela (ADR-0015). QUERY_RUN.
 *
 * `range_minutes` é limitado no backend pela retenção da série (24h): pedir
 * mais devolveria a parte expirada como zero, indistinguível de "não disparou".
 * Por isso o default daqui é o do backend — omitir é mais seguro que chutar.
 *
 * Toda métrica volta `number | null`, e `null` NÃO é 0: ver
 * `CorrelationRuleMetricsRead`. Renderizar os dois igual apaga a diferença
 * entre "não disparou" e "não consegui ler".
 */
export async function getCorrelationRuleMetrics(
  ruleId: number,
  params: { range_minutes?: number } = {},
) {
  const qs = new URLSearchParams()
  if (params.range_minutes != null) qs.set("range_minutes", String(params.range_minutes))
  const query = qs.toString()
  return apiRequest<CorrelationRuleMetricsRead>(
    `${CORRELATION_RULES_BASE}/${ruleId}/metrics${query ? `?${query}` : ""}`,
  )
}

export async function getCorrelationRule(id: number, options: { signal?: AbortSignal } = {}) {
  return apiRequest<CorrelationRuleRead>(`${CORRELATION_RULES_BASE}/${id}`, { signal: options.signal })
}

/** Cria regra de correlação (201). QUERY_SAVE. 409 = quota por org estourada. */
export async function createCorrelationRule(data: CorrelationRuleCreate) {
  return apiRequest<CorrelationRuleRead>(`${CORRELATION_RULES_BASE}`, {
    method: "POST",
    body: JSON.stringify(data),
  })
}

export async function updateCorrelationRule(id: number, data: CorrelationRuleUpdate) {
  return apiRequest<CorrelationRuleRead>(`${CORRELATION_RULES_BASE}/${id}`, {
    method: "PATCH",
    body: JSON.stringify(data),
  })
}

export async function deleteCorrelationRule(id: number) {
  return apiRequest<void>(`${CORRELATION_RULES_BASE}/${id}`, {
    method: "DELETE",
  })
}

/**
 * Testa uma regra (ainda não salva) contra o reservoir de amostras reais de
 * `vendor`+`event_type` (ADR-0015, Fase 3). NUNCA persiste nada — cada chamada
 * abre uma conexão Redis nova no backend, por isso o caller (UI) só deve
 * disparar isto num clique explícito, nunca em auto-run por keystroke.
 */
export async function previewCorrelationRule(data: CorrelationRulePreviewRequest) {
  return apiRequest<CorrelationRulePreviewResult>(`${CORRELATION_RULES_BASE}/preview`, {
    method: "POST",
    body: JSON.stringify(data),
  })
}

