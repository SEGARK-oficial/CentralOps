/**
 * useMapping
 * Busca a definição de um mapping e suas versões pelo ID.
 *
 * Sobre `useAsyncResource`: `refetch` (depois de salvar, restaurar ou no
 * conflito 409) mantém o mapping na tela com `isRefreshing` — antes cada
 * recarga trocava a página inteira por um spinner, desmontando o editor e o
 * que estivesse aberto nele. `isLoading` agora é só a PRIMEIRA carga.
 *
 * `reload`: como `refetch`, mas devolve o RESULTADO desta recarga (o `refetch`
 * do `useAsyncResource` resolve `void` e engole o erro, então quem precisa
 * saber se a recarga deu certo — o "recarregar" do 409 — não tinha como).
 */

import { useCallback, useRef } from "react"
import type { Mapping, MappingVersion } from "@/types"
import { getMapping } from "@/services/api"
import { useAsyncResource } from "@/hooks/useAsyncResource"

export type MappingWithVersions = Mapping & { versions: MappingVersion[] }

export type MappingReloadResult = { ok: true; data: MappingWithVersions } | { ok: false; error: Error }

export interface UseMappingReturn {
  data: MappingWithVersions | null
  /** Primeira carga, sem dado na tela. */
  isLoading: boolean
  /** Recarga com o mapping já na tela. */
  isRefreshing?: boolean
  /** Erro da última carga. Com `data` presente, foi uma RECARGA que falhou. */
  error: Error | null
  refetch: () => Promise<void> | void
  /** Recarrega e diz se ESTA recarga trouxe o dado (ou com que erro falhou). */
  reload?: () => Promise<MappingReloadResult>
}

function toError(e: unknown): Error {
  return e instanceof Error ? e : new Error(String(e))
}

export function useMapping(id: string): UseMappingReturn {
  // Captura a promessa da requisição disparada por `reload` — o
  // `useAsyncResource` chama o fetcher de forma síncrona dentro do `refetch`.
  const captureRef = useRef<((p: Promise<MappingWithVersions>) => void) | null>(null)
  const fetcher = useCallback(
    (signal: AbortSignal) => {
      const promise = getMapping(id, { signal })
      const capture = captureRef.current
      captureRef.current = null
      capture?.(promise)
      return promise
    },
    [id],
  )
  const { data, error, isInitialLoading, isRefreshing, refetch } = useAsyncResource<MappingWithVersions>(fetcher, [id], {
    enabled: !!id,
    resetOnDepsChange: true,
  })

  const reload = useCallback(async (): Promise<MappingReloadResult> => {
    let request: Promise<MappingWithVersions> | null = null
    captureRef.current = (p) => {
      request = p
    }
    const done = refetch()
    captureRef.current = null
    await done
    if (!request) return { ok: false, error: new Error("reload did not start") }
    try {
      return { ok: true, data: await (request as Promise<MappingWithVersions>) }
    } catch (e) {
      return { ok: false, error: toError(e) }
    }
  }, [refetch])

  return { data, isLoading: isInitialLoading, isRefreshing, error, refetch, reload }
}
