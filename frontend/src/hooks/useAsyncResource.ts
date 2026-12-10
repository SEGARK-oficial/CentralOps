/**
 * useAsyncResource — carga assíncrona robusta para telas de lista/detalhe.
 *
 * Resolve os três defeitos recorrentes da revisão de UI/UX:
 *   - **Recarregar apaga a tela** (padrão 3): separa `isInitialLoading`
 *     (ainda não há dado → skeleton) de `isRefreshing` (já há dado → mantém
 *     na tela, `aria-busy`). Ligue `isRefreshing` no `DataTable.refreshing`.
 *   - **Corrida entre filtros**: cada carga tem seu `AbortController`; uma
 *     nova carga aborta a anterior e respostas obsoletas são DESCARTADAS
 *     (mesmo que o fetcher ignore o `signal`).
 *   - **Erro que apaga o dado**: erro numa atualização PRESERVA o último dado
 *     válido; `error` fica preenchido para a tela mostrar um aviso discreto
 *     ("Não foi possível atualizar — mostrando dados de 10:42").
 *   - **Filtro novo que falha mostrando o recorte velho**: "atualizar o mesmo
 *     recurso" (mesmas deps) é diferente de "deps mudaram". `currentData`
 *     vira `null` quando a carga das deps NOVAS falha (o dado na memória é de
 *     outro filtro); `isDataForCurrentDeps` diz se `data` é das deps atuais.
 *     Telas de lista filtrada devem renderizar `currentData`.
 *
 * Polling opcional (`pollIntervalMs`) pausa com a aba oculta
 * (`document.visibilityState`) e, ao voltar, atualiza na hora. Polls são
 * silenciosos: não ligam `isRefreshing` (sem anúncio "Atualizando…" a cada
 * ciclo para leitor de tela).
 *
 * @example
 *   const { data, error, isInitialLoading, isRefreshing, refetch, lastUpdatedAt } =
 *     useAsyncResource((signal) => api.listDetections({ status, page }, { signal }), [status, page], { pollIntervalMs: 30_000 })
 *
 * Compatibilidade: a forma antiga `useAsyncResource(loader)` /
 * `useAsyncResource(loader, { immediate })` continua aceita, e `loading`
 * (= inicial OU atualização) e `reload` seguem no retorno.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type DependencyList } from "react"

/** Função assíncrona que retorna os dados; recebe o `signal` para abortar a requisição. */
export type AsyncFetcher<T> = (signal: AbortSignal) => Promise<T>
/** @deprecated nome antigo de `AsyncFetcher`. */
export type AsyncLoader<T> = AsyncFetcher<T>

export interface AsyncResourceOptions {
  /** `false` não carrega (ex.: falta um id). Padrão true. */
  enabled?: boolean
  /** @deprecated use `enabled`. */
  immediate?: boolean
  /** Atualiza em segundo plano a cada N ms (pausa com a aba oculta). */
  pollIntervalMs?: number
  /**
   * Quando as `deps` mudam, descarta o dado anterior (volta a
   * `isInitialLoading`). Use quando mostrar o dado velho seria errado (outro
   * registro). Padrão false: o dado anterior fica, com `isRefreshing`.
   */
  resetOnDepsChange?: boolean
}

export interface RefetchOptions {
  /** Não liga `isRefreshing` (atualização silenciosa). */
  silent?: boolean
}

export interface AsyncResourceState<T> {
  /** Último dado válido. `null` antes da primeira carga bem-sucedida. */
  data: T | null
  /** Erro da ÚLTIMA carga (inicial ou atualização). `data` é preservado. */
  error: Error | null
  /** Carregando e ainda sem dado — mostre skeleton. */
  isInitialLoading: boolean
  /** Carregando com dado na tela — mantenha o conteúdo, sinalize `aria-busy`. */
  isRefreshing: boolean
  /** Recarrega agora (aborta a carga em andamento). */
  refetch: (opts?: RefetchOptions) => Promise<void>
  /** Quando o `data` atual chegou. */
  lastUpdatedAt: Date | null
  /**
   * `data` foi carregado com as `deps` ATUAIS. `false` logo depois de trocar
   * filtro/página (o dado na tela ainda é do recorte anterior) e, se essa
   * carga falhar, continua `false`: mostrar `data` como resultado do filtro
   * novo seria mentir. Distingue "atualização do mesmo recurso" (mantém o
   * dado, aviso "dados de HH:MM") de "deps mudaram". Veja `currentData`.
   */
  isDataForCurrentDeps: boolean
  /**
   * `data`, exceto quando as `deps` mudaram e a carga NOVA falhou — aí
   * `null` (o dado anterior é de outro recorte). Enquanto a carga nova está
   * em voo, mantém o anterior (com `isRefreshing`) para não piscar.
   */
  currentData: T | null
  /** @deprecated use `isInitialLoading || isRefreshing`. */
  loading: boolean
  /** @deprecated use `refetch`. */
  reload: () => void
}

function isAbortError(err: unknown): boolean {
  return (
    (typeof DOMException !== "undefined" && err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  )
}

export function useAsyncResource<T>(
  fetcher: AsyncFetcher<T>,
  depsOrOptions?: DependencyList | AsyncResourceOptions,
  maybeOptions?: AsyncResourceOptions,
): AsyncResourceState<T> {
  const legacyOptions = depsOrOptions != null && !Array.isArray(depsOrOptions)
  const deps: DependencyList = legacyOptions || depsOrOptions == null ? [fetcher] : (depsOrOptions as DependencyList)
  const opts: AsyncResourceOptions = (legacyOptions ? (depsOrOptions as AsyncResourceOptions) : maybeOptions) ?? {}
  const enabled = opts.enabled ?? opts.immediate ?? true
  const { pollIntervalMs, resetOnDepsChange = false } = opts

  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<Error | null>(null)
  const [loadingKind, setLoadingKind] = useState<"none" | "initial" | "refresh">(enabled ? "initial" : "none")
  const [lastUpdatedAt, setLastUpdatedAt] = useState<Date | null>(null)

  // Ficha das `deps`: nova identidade a cada mudança. O `data` guarda a ficha
  // com que foi carregado — base de `isDataForCurrentDeps`.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const depsToken = useMemo(() => ({}), deps)
  const depsTokenRef = useRef(depsToken)
  depsTokenRef.current = depsToken
  const [dataToken, setDataToken] = useState<object | null>(null)

  const fetcherRef = useRef(fetcher)
  fetcherRef.current = fetcher
  const hasDataRef = useRef(false)
  const requestIdRef = useRef(0)
  const controllerRef = useRef<AbortController | null>(null)
  const inFlightRef = useRef(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      controllerRef.current?.abort()
    }
  }, [])

  const run = useCallback(async ({ silent = false }: RefetchOptions = {}) => {
    controllerRef.current?.abort()
    const controller = new AbortController()
    controllerRef.current = controller
    const requestId = ++requestIdRef.current
    const token = depsTokenRef.current
    inFlightRef.current = true
    if (!silent || !hasDataRef.current) setLoadingKind(hasDataRef.current ? "refresh" : "initial")

    const isCurrent = () => mountedRef.current && requestId === requestIdRef.current && !controller.signal.aborted
    try {
      const result = await fetcherRef.current(controller.signal)
      if (!isCurrent()) return
      hasDataRef.current = true
      setData(result)
      setDataToken(token)
      setError(null)
      setLastUpdatedAt(new Date())
    } catch (err) {
      if (!isCurrent() || isAbortError(err)) return
      // Dado anterior fica intocado: erro de atualização não apaga a tela.
      setError(err instanceof Error ? err : new Error(String(err)))
    } finally {
      if (requestId === requestIdRef.current) {
        inFlightRef.current = false
        if (mountedRef.current) setLoadingKind("none")
      }
    }
  }, [])

  // Carga por mudança de deps.
  const firstRunRef = useRef(true)
  useEffect(() => {
    if (!enabled) {
      controllerRef.current?.abort()
      requestIdRef.current += 1
      inFlightRef.current = false
      setLoadingKind("none")
      return
    }
    if (!firstRunRef.current) {
      // O erro anterior era das deps antigas: não vale para as novas.
      setError(null)
      if (resetOnDepsChange) {
        hasDataRef.current = false
        setData(null)
        setDataToken(null)
        setLastUpdatedAt(null)
      }
    }
    firstRunRef.current = false
    void run()
    // `deps` é a lista do chamador (contrato igual ao de useEffect).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, run, ...deps])

  // Polling com pausa por visibilidade.
  useEffect(() => {
    if (!enabled || !pollIntervalMs || pollIntervalMs <= 0) return
    let timer: number | null = null
    const schedule = () => {
      if (timer != null) window.clearTimeout(timer)
      timer = window.setTimeout(tick, pollIntervalMs)
    }
    const tick = () => {
      timer = null
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return // retoma no visibilitychange
      if (!inFlightRef.current) void run({ silent: true })
      schedule()
    }
    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        if (!inFlightRef.current) void run({ silent: true })
        schedule()
      } else if (timer != null) {
        window.clearTimeout(timer)
        timer = null
      }
    }
    schedule()
    document.addEventListener("visibilitychange", onVisibility)
    return () => {
      if (timer != null) window.clearTimeout(timer)
      document.removeEventListener("visibilitychange", onVisibility)
    }
  }, [enabled, pollIntervalMs, run])

  const refetch = useCallback((o?: RefetchOptions) => run(o), [run])
  const reload = useCallback(() => {
    void run()
  }, [run])

  const isInitialLoading = loadingKind === "initial"
  const isRefreshing = loadingKind === "refresh"
  const isDataForCurrentDeps = data !== null && dataToken === depsToken
  const currentData = isDataForCurrentDeps || !error ? data : null

  return {
    data,
    error,
    isInitialLoading,
    isRefreshing,
    refetch,
    lastUpdatedAt,
    isDataForCurrentDeps,
    currentData,
    loading: isInitialLoading || isRefreshing,
    reload,
  }
}
