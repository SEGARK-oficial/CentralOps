"use client"

import { useCallback } from "react"
import * as api from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import type { Query } from "@/types"

export interface UseQueriesReturn {
  /** Último catálogo válido (vazio antes da primeira carga). */
  queries: Query[]
  /** Já houve uma carga bem-sucedida — distingue "vazio" de "ainda não sei". */
  hasLoaded: boolean
  /** Carregando sem dado na tela (skeleton). */
  isInitialLoading: boolean
  /** Atualizando com o dado anterior na tela. */
  isRefreshing: boolean
  /** Erro da última carga; o catálogo anterior é preservado. */
  error: string | null
  lastUpdatedAt: Date | null
  refetch: (opts?: { silent?: boolean }) => Promise<void>
}

/**
 * Catálogo de queries salvas. Feito sobre `useAsyncResource`: uma atualização
 * (depois de criar, editar ou excluir) mantém as linhas na tela em vez de
 * trocá-las por skeleton, e uma falha de atualização preserva o último dado.
 */
export function useQueries(): UseQueriesReturn {
  const fetcher = useCallback((signal: AbortSignal) => api.listQueries({ signal }), [])
  const resource = useAsyncResource(fetcher, [fetcher])

  return {
    queries: resource.data ?? [],
    hasLoaded: resource.data !== null,
    isInitialLoading: resource.isInitialLoading,
    isRefreshing: resource.isRefreshing,
    error: resource.error ? resource.error.message : null,
    lastUpdatedAt: resource.lastUpdatedAt,
    refetch: resource.refetch,
  }
}
