"use client"

import { useCallback } from "react"
import * as api from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import type { Schedule } from "@/types"

export interface UseSchedulesReturn {
  schedules: Schedule[]
  hasLoaded: boolean
  isInitialLoading: boolean
  isRefreshing: boolean
  error: string | null
  lastUpdatedAt: Date | null
  refetch: (opts?: { silent?: boolean }) => Promise<void>
}

/** Lista de agendamentos com a saúde de cada um. Atualizar mantém as linhas. */
export function useSchedules(): UseSchedulesReturn {
  const fetcher = useCallback((signal: AbortSignal) => api.listSchedules({ signal }), [])
  const resource = useAsyncResource(fetcher, [fetcher])
  return {
    schedules: resource.data ?? [],
    hasLoaded: resource.data !== null,
    isInitialLoading: resource.isInitialLoading,
    isRefreshing: resource.isRefreshing,
    error: resource.error ? resource.error.message : null,
    lastUpdatedAt: resource.lastUpdatedAt,
    refetch: resource.refetch,
  }
}

export type RecipientsState =
  /** Só administradores leem os destinatários (o endpoint é admin). */
  | { kind: "restricted" }
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ready"; count: number }

/**
 * Destinatários de notificação. Falha NÃO vira "0 cadastrados": o estado
 * `error` é distinto, e quem não é admin recebe `restricted` (sem chamada — o
 * endpoint é admin e um 403 tiraria a pessoa da tela).
 */
export function useNotificationRecipients(isAdmin: boolean): RecipientsState {
  const fetcher = useCallback(() => api.listEmails(), [])
  const resource = useAsyncResource(fetcher, [fetcher, isAdmin], { enabled: isAdmin })
  if (!isAdmin) return { kind: "restricted" }
  if (resource.data) return { kind: "ready", count: resource.data.length }
  if (resource.error) return { kind: "error", message: resource.error.message }
  return { kind: "loading" }
}
