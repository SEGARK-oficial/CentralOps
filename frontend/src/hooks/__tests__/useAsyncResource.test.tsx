import { act, renderHook, waitFor } from "@testing-library/react"
import { useAsyncResource } from "@/hooks/useAsyncResource"

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

function setVisibility(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state })
  document.dispatchEvent(new Event("visibilitychange"))
}

afterEach(() => {
  setVisibility("visible")
  vi.useRealTimers()
})

describe("useAsyncResource — carga inicial vs. atualização", () => {
  it("inicial: isInitialLoading; depois do dado, refetch é isRefreshing e mantém o dado", async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    const fetcher = vi.fn().mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const { result } = renderHook(() => useAsyncResource(fetcher, []))
    expect(result.current.isInitialLoading).toBe(true)
    expect(result.current.isRefreshing).toBe(false)
    await act(async () => first.resolve("v1"))
    expect(result.current.data).toBe("v1")
    expect(result.current.isInitialLoading).toBe(false)
    expect(result.current.lastUpdatedAt).toBeInstanceOf(Date)

    act(() => {
      void result.current.refetch()
    })
    expect(result.current.isRefreshing).toBe(true)
    expect(result.current.isInitialLoading).toBe(false)
    expect(result.current.data).toBe("v1")
    await act(async () => second.resolve("v2"))
    expect(result.current.data).toBe("v2")
    expect(result.current.isRefreshing).toBe(false)
  })

  it("erro na atualização PRESERVA o último dado válido", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(["linha"]).mockRejectedValueOnce(new Error("503"))
    const { result } = renderHook(() => useAsyncResource(fetcher, []))
    await waitFor(() => expect(result.current.data).toEqual(["linha"]))
    await act(async () => {
      await result.current.refetch()
    })
    expect(result.current.error?.message).toBe("503")
    expect(result.current.data).toEqual(["linha"])
    expect(result.current.isRefreshing).toBe(false)
  })

  it("descarta resposta obsoleta (corrida entre filtros) e aborta a anterior", async () => {
    const slow = deferred<string>()
    const fast = deferred<string>()
    const signals: AbortSignal[] = []
    const fetcher = (filter: string) => (signal: AbortSignal) => {
      signals.push(signal)
      return filter === "a" ? slow.promise : fast.promise
    }
    const { result, rerender } = renderHook(({ filter }) => useAsyncResource(fetcher(filter), [filter]), {
      initialProps: { filter: "a" },
    })
    rerender({ filter: "b" })
    expect(signals[0].aborted).toBe(true)
    await act(async () => fast.resolve("resultado-b"))
    expect(result.current.data).toBe("resultado-b")
    // A resposta de "a" chega DEPOIS — ignorada mesmo o fetcher não respeitando o signal.
    await act(async () => slow.resolve("resultado-a"))
    expect(result.current.data).toBe("resultado-b")
  })

  it("AbortError não vira erro", async () => {
    const fetcher = vi.fn((signal: AbortSignal) => {
      return new Promise<string>((_, reject) => {
        signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")))
      })
    })
    const { result, unmount } = renderHook(() => useAsyncResource(fetcher, []))
    act(() => {
      void result.current.refetch()
    })
    await act(async () => {})
    expect(result.current.error).toBeNull()
    unmount()
  })

  it("resetOnDepsChange limpa o dado ao trocar de registro", async () => {
    const fetcher = vi.fn(async () => "x")
    const { result, rerender } = renderHook(({ id }) => useAsyncResource(() => fetcher(), [id], { resetOnDepsChange: true }), {
      initialProps: { id: 1 },
    })
    await waitFor(() => expect(result.current.data).toBe("x"))
    rerender({ id: 2 })
    expect(result.current.data).toBeNull()
    expect(result.current.isInitialLoading).toBe(true)
    await waitFor(() => expect(result.current.data).toBe("x"))
  })

  it("atualização do MESMO recurso que falha: dado continua das deps atuais (currentData mantém)", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(["linha"]).mockRejectedValueOnce(new Error("503"))
    const { result } = renderHook(() => useAsyncResource(fetcher, ["f1"]))
    await waitFor(() => expect(result.current.isDataForCurrentDeps).toBe(true))
    await act(async () => {
      await result.current.refetch()
    })
    expect(result.current.error?.message).toBe("503")
    expect(result.current.isDataForCurrentDeps).toBe(true)
    expect(result.current.currentData).toEqual(["linha"])
    expect(result.current.lastUpdatedAt).not.toBeNull()
  })

  it("deps mudaram e a carga nova FALHOU: o dado anterior não é exibido como do filtro novo", async () => {
    const pending = deferred<string[]>()
    const fetcher = vi.fn((filter: string) => (filter === "abertas" ? Promise.resolve(["do-filtro-abertas"]) : pending.promise))
    const { result, rerender } = renderHook(({ filter }) => useAsyncResource(() => fetcher(filter), [filter]), {
      initialProps: { filter: "abertas" },
    })
    await waitFor(() => expect(result.current.currentData).toEqual(["do-filtro-abertas"]))

    rerender({ filter: "encerradas" })
    // Em voo: o anterior fica na tela (sem piscar), mas já não é "das deps atuais".
    expect(result.current.isDataForCurrentDeps).toBe(false)
    expect(result.current.isRefreshing).toBe(true)
    expect(result.current.currentData).toEqual(["do-filtro-abertas"])

    await act(async () => pending.reject(new Error("503")))
    expect(result.current.error?.message).toBe("503")
    expect(result.current.isDataForCurrentDeps).toBe(false)
    expect(result.current.currentData).toBeNull()
    // `data` cru continua lá para quem precisar (ex.: diagnóstico), mas a tela usa `currentData`.
    expect(result.current.data).toEqual(["do-filtro-abertas"])
  })

  it("erro das deps antigas não vale para as novas (é limpo ao trocar)", async () => {
    const next = deferred<string>()
    const fetcher = vi.fn((id: number) => (id === 1 ? Promise.reject(new Error("falhou-1")) : next.promise))
    const { result, rerender } = renderHook(({ id }) => useAsyncResource(() => fetcher(id), [id]), { initialProps: { id: 1 } })
    await waitFor(() => expect(result.current.error?.message).toBe("falhou-1"))
    rerender({ id: 2 })
    expect(result.current.error).toBeNull()
    await act(async () => next.resolve("ok-2"))
    expect(result.current.currentData).toBe("ok-2")
    expect(result.current.isDataForCurrentDeps).toBe(true)
  })

  it("enabled=false não carrega", () => {
    const fetcher = vi.fn(async () => 1)
    const { result } = renderHook(() => useAsyncResource(fetcher, [], { enabled: false }))
    expect(fetcher).not.toHaveBeenCalled()
    expect(result.current.isInitialLoading).toBe(false)
  })
})

describe("useAsyncResource — polling", () => {
  it("pausa com a aba oculta e retoma ao voltar (silencioso)", async () => {
    vi.useFakeTimers()
    const fetcher = vi.fn(async () => Date.now())
    const { result } = renderHook(() => useAsyncResource(fetcher, [], { pollIntervalMs: 1000 }))
    await act(async () => {})
    expect(fetcher).toHaveBeenCalledTimes(1)

    await act(async () => {
      vi.advanceTimersByTime(1000)
    })
    expect(fetcher).toHaveBeenCalledTimes(2)
    // poll não liga o indicador de atualização
    expect(result.current.isRefreshing).toBe(false)

    act(() => setVisibility("hidden"))
    await act(async () => {
      vi.advanceTimersByTime(5000)
    })
    expect(fetcher).toHaveBeenCalledTimes(2)

    await act(async () => setVisibility("visible"))
    expect(fetcher).toHaveBeenCalledTimes(3)
  })
})

describe("useAsyncResource — compatibilidade", () => {
  it("forma antiga useAsyncResource(loader) com loading/reload", async () => {
    const loader = vi.fn(async () => "ok")
    const { result } = renderHook(() => useAsyncResource(loader))
    expect(result.current.loading).toBe(true)
    await waitFor(() => expect(result.current.data).toBe("ok"))
    expect(result.current.loading).toBe(false)
    act(() => result.current.reload())
    await waitFor(() => expect(loader).toHaveBeenCalledTimes(2))
  })

  it("forma antiga com { immediate: false }", () => {
    const loader = vi.fn(async () => "ok")
    renderHook(() => useAsyncResource(loader, { immediate: false }))
    expect(loader).not.toHaveBeenCalled()
  })
})
