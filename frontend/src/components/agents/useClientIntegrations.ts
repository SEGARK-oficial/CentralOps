import { useMemo } from "react"
import * as api from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"

export interface PushIntegration {
  id: number
  name: string
  streams: string[]
}

export interface ClientIntegrations {
  /** null = ainda sem resposta, ou a carga falhou (veja `error`). */
  integrations: PushIntegration[] | null
  /** Nome de qualquer integração ativa do cliente, inclusive as que não recebem por envio. */
  nameOf: (integrationId: number) => string | null
  error: string | null
  retry: () => void
}

/** Integrações do cliente que recebem eventos por envio: só elas aceitam o que vem de um agente. */
export function useClientIntegrations(organizationId: number | null): ClientIntegrations {
  const { data, error, refetch } = useAsyncResource(
    () => Promise.all([api.listIntegrations({ organizationId: organizationId ?? undefined, size: 200 }), api.getProviderPlatforms()]),
    [organizationId],
    { enabled: organizationId !== null, resetOnDepsChange: true },
  )

  return useMemo(() => {
    const [all, platforms] = data ?? [null, null]
    const streamsByPlatform = new Map(
      (platforms ?? []).filter((p) => p.transport === "push").map((p) => [p.platform, p.streams.map((s) => s.stream)]),
    )
    return {
      integrations: all
        ? all.filter((i) => streamsByPlatform.has(i.platform)).map((i) => ({ id: i.id, name: i.name, streams: streamsByPlatform.get(i.platform) ?? [] }))
        : null,
      nameOf: (id: number) => all?.find((i) => i.id === id)?.name ?? null,
      error: data ? null : error?.message ?? null,
      retry: () => void refetch(),
    }
  }, [data, error, refetch])
}
