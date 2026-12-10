/**
 * useMappingAudit
 * Entradas de auditoria de um mapping com paginação e filtros.
 *
 * Sobre `useAsyncResource`: um erro de recarga NÃO apaga mais as linhas (antes
 * `setEntries([])` fazia a falha parecer "nenhum registro"); `total` vem do
 * envelope do backend para a paginação mostrar "50 de N".
 */

import { useCallback } from "react"
import type { MappingAuditEntry } from "@/types"
import { getMappingAudit } from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"

interface AuditParams {
  limit?: number
  offset?: number
  action?: string
  username?: string
  from_ts?: string
  to_ts?: string
}

export interface UseMappingAuditReturn {
  entries: MappingAuditEntry[]
  /** Total no servidor com os filtros atuais. */
  total: number
  /** Primeira carga (sem linhas na tela). */
  isLoading: boolean
  /** Recarga com linhas na tela. */
  isRefreshing: boolean
  error: Error | null
  /** Ações que o endpoint pode devolver (vazio = backend anterior ao campo). */
  availableActions: string[]
  refetch: () => void
}

const EMPTY: MappingAuditEntry[] = []

export function useMappingAudit(id: string, params?: AuditParams): UseMappingAuditReturn {
  const paramsKey = JSON.stringify(params ?? {})
  const fetcher = useCallback(
    (signal: AbortSignal) =>
      getMappingAudit(id, { limit: 50, offset: 0, ...(JSON.parse(paramsKey) as AuditParams) }, { signal }),
    [id, paramsKey],
  )
  const { data, error, isInitialLoading, isRefreshing, refetch } = useAsyncResource(fetcher, [id, paramsKey], {
    enabled: !!id,
  })
  return {
    entries: Array.isArray(data?.items) ? data.items : EMPTY,
    total: data?.total ?? 0,
    isLoading: isInitialLoading,
    isRefreshing,
    error,
    availableActions: Array.isArray(data?.availableActions) ? data.availableActions : [],
    refetch: () => void refetch(),
  }
}
