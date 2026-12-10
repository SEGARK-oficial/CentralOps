import { apiRequest } from "./_core"
import type { ApiRequestOptions } from "./_core"
import type { IntegrationPipelineHealth, PipelineHealthBatch } from "@/types"

// ── Sprint 5: Pipeline Health API ─────────────────────────────────────────────


export async function getIntegrationPipelineHealth(
  integrationId: number,
  options?: Pick<ApiRequestOptions, "signal"> & { bypassCache?: boolean },
): Promise<IntegrationPipelineHealth> {
  const headers: Record<string, string> = {}
  if (options?.bypassCache) {
    headers["Cache-Control"] = "no-cache"
  }
  const { bypassCache: _bypass, ...restOptions } = options ?? {}
  return apiRequest<IntegrationPipelineHealth>(
    `/integrations/${encodeURIComponent(integrationId)}/pipeline-health`,
    { ...restOptions, headers },
  )
}

/**
 * Saúde de todas as integrações acessíveis, em UMA chamada, com o instante do
 * dado (`cached_at`, cache de 60 s no servidor). É o que a tela deve exibir
 * como "Dados de HH:MM:SS" — o relógio do navegador mente quando o servidor
 * devolve o mesmo cache com hora nova.
 */
export async function listPipelineHealthBatch(
  options?: Pick<ApiRequestOptions, "signal">,
): Promise<PipelineHealthBatch> {
  const response = await apiRequest<PipelineHealthBatch>("/integrations/pipeline-health", options)
  return {
    items: Array.isArray(response?.items) ? response.items : [],
    total: typeof response?.total === "number" ? response.total : 0,
    cached_at: response?.cached_at ?? "",
  }
}

/** @deprecated use `listPipelineHealthBatch` (devolve também `cached_at`). */
export async function listPipelineHealth(
  options?: Pick<ApiRequestOptions, "signal">,
): Promise<IntegrationPipelineHealth[]> {
  return (await listPipelineHealthBatch(options)).items
}
