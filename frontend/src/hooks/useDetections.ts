"use client"

/**
 * useDetections — fila de detecções paginada no servidor, com o total por
 * status vindo de `GET /detections/counts` (mesmo predicado da lista).
 *
 * Corrige os achados da revisão de UI/UX (Detecções):
 *   - KPIs que contavam o array carregado e o teto de 200 sem paginação → a
 *     contagem é do servidor e a página anda com `offset` sobre o total do
 *     status ativo;
 *   - recarregar trocava a tabela por skeleton e uma resposta de filtro antigo
 *     podia sobrescrever a atual → `useAsyncResource` (aborta a anterior,
 *     descarta respostas obsoletas, mantém o dado durante a atualização e
 *     preserva o último dado válido em erro);
 *   - escopo de organização ignorado → `organization_id` vai nos dois pedidos.
 */
import { useCallback, useMemo } from "react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { BULK_MAX_IDS, runChunkedBulk } from "@/lib/bulk"
import type {
  DetectionBulkStatusResponse,
  DetectionCountsResponse,
  DetectionFilterParams,
  DetectionRead,
  DetectionSort,
  DetectionSource,
  DetectionStatus,
} from "@/types"

/** Teto do backend por pedido de lote. */
export const DETECTION_BULK_MAX = BULK_MAX_IDS

export type DetectionStatusTab = DetectionStatus | "all"

export interface DetectionQuery {
  status: DetectionStatusTab
  organizationId: number | null
  severityIds: number[]
  sources: DetectionSource[]
  /** Busca no nome (ou id) da regra. */
  q: string
  sort: DetectionSort
  /** 1-based. */
  page: number
  pageSize: number
}

export interface UseDetectionsOptions {
  /** Atualização automática em segundo plano (pausa com a aba oculta). */
  pollIntervalMs?: number
}

export interface UseDetectionsReturn {
  detections: DetectionRead[]
  /** Totais por status do servidor; `null` enquanto não houve resposta válida. */
  counts: DetectionCountsResponse | null
  /** Total do status ativo (para a paginação); `null` = desconhecido. */
  activeTotal: number | null
  /** Ainda sem nenhuma lista válida — skeleton. */
  isInitialLoading: boolean
  /** Recarregando com a lista na tela. */
  isRefreshing: boolean
  countsLoading: boolean
  listError: Error | null
  countsError: Error | null
  lastUpdatedAt: Date | null
  /** Recarrega lista e contagem (aborta a carga anterior). */
  refetch: (opts?: { silent?: boolean }) => Promise<void>
  /** PATCH unitário; recarrega a fila depois. */
  triage: (id: number, status: DetectionStatus) => Promise<DetectionRead>
  /** `POST /detections/bulk/status` em blocos de 500; recarrega a fila depois. */
  bulkSetStatus: (ids: number[], status: DetectionStatus) => Promise<DetectionBulkStatusResponse>
  /** Busca todas as detecções do filtro atual (até `DETECTION_BULK_MAX`) — "Selecionar todas". Abortável. */
  fetchAllInScope: (signal?: AbortSignal) => Promise<DetectionRead[]>
}

function toFilterParams(query: DetectionQuery): DetectionFilterParams {
  return {
    organization_id: query.organizationId,
    severity_id: query.severityIds.length ? query.severityIds : undefined,
    source: query.sources.length ? query.sources : undefined,
    q: query.q.trim() || undefined,
  }
}

function asError(err: unknown, fallback: string): Error {
  return err instanceof Error ? err : new Error(fallback)
}

export function useDetections(query: DetectionQuery, options: UseDetectionsOptions = {}): UseDetectionsReturn {
  const { t } = useTranslation("detections")
  const { pollIntervalMs } = options

  // Chaves estáveis: arrays da URL já têm identidade estável, mas a string
  // deixa o contrato explícito e barato de comparar.
  const filterKey = JSON.stringify(toFilterParams(query))
  const listKey = `${filterKey}|${query.status}|${query.sort}|${query.page}|${query.pageSize}`

  const list = useAsyncResource<DetectionRead[]>(
    async (signal) => {
      try {
        return await api.listDetections(
          {
            ...toFilterParams(query),
            status_filter: query.status === "all" ? undefined : query.status,
            sort: query.sort,
            offset: (query.page - 1) * query.pageSize,
            limit: query.pageSize,
          },
          { signal },
        )
      } catch (err) {
        throw asError(err, t("list.feedback.loadError"))
      }
    },
    [listKey],
    { pollIntervalMs },
  )

  const countsResource = useAsyncResource<DetectionCountsResponse>(
    async (signal) => {
      try {
        return await api.countDetections(toFilterParams(query), { signal })
      } catch (err) {
        throw asError(err, t("list.feedback.countsError"))
      }
    },
    [filterKey],
    { pollIntervalMs },
  )

  // `currentData`: trocar o filtro e a carga falhar NÃO mostra as linhas /
  // contagens do filtro anterior como se fossem do novo (atualização do mesmo
  // filtro que falha mantém o dado, com o aviso "dados de HH:MM").
  const counts = countsResource.currentData
  const activeTotal = counts ? (query.status === "all" ? counts.total : counts.by_status[query.status] ?? 0) : null

  const { refetch: refetchList } = list
  const { refetch: refetchCounts } = countsResource
  const refetch = useCallback(
    async (opts?: { silent?: boolean }) => {
      await Promise.all([refetchList(opts), refetchCounts(opts)])
    },
    [refetchList, refetchCounts],
  )

  const triage = useCallback(
    async (id: number, status: DetectionStatus) => {
      const updated = await api.updateDetectionStatus(id, { status })
      void refetch()
      return updated
    },
    [refetch],
  )

  const bulkSetStatus = useCallback(
    async (ids: number[], status: DetectionStatus): Promise<DetectionBulkStatusResponse> => {
      try {
        // Blocos de 500; falha do pedido inteiro de um bloco (rede, 403…) vira
        // falha por item com o motivo — o resultado continua por item, as
        // falhas ficam selecionadas e "Tentar as que falharam" funciona.
        const out = await runChunkedBulk(ids, (chunk) => api.bulkUpdateDetectionStatus({ ids: chunk, status }), {
          chunkSize: DETECTION_BULK_MAX,
          getErrorMessage: (err) => (err instanceof Error && err.message ? err.message : t("list.feedback.triageError")),
        })
        return { processed: out.processed, updated: out.updated, unchanged: out.unchanged, errors: out.errors }
      } finally {
        void refetch()
      }
    },
    [refetch, t],
  )

  const fetchAllInScope = useCallback(
    (signal?: AbortSignal) =>
      api.listDetections(
        {
          ...toFilterParams(query),
          status_filter: query.status === "all" ? undefined : query.status,
          sort: query.sort,
          offset: 0,
          limit: DETECTION_BULK_MAX,
        },
        { signal },
      ),
    // `listKey` cobre todos os campos usados.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [listKey],
  )

  const detections = useMemo(() => list.currentData ?? [], [list.currentData])

  return {
    detections,
    counts,
    activeTotal,
    isInitialLoading: list.isInitialLoading,
    isRefreshing: list.isRefreshing,
    countsLoading: countsResource.isInitialLoading || countsResource.isRefreshing,
    listError: list.error,
    countsError: countsResource.error,
    lastUpdatedAt: list.currentData != null ? list.lastUpdatedAt : null,
    refetch,
    triage,
    bulkSetStatus,
    fetchAllInScope,
  }
}
