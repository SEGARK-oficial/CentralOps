/**
 * useDetections — paginação no servidor, total por status vindo de
 * `/detections/counts` (mesmo predicado), corrida entre filtros, fallback de
 * erro traduzido e lote em blocos de 500.
 */
import { act, renderHook, waitFor } from "@testing-library/react"
import { useDetections, type DetectionQuery } from "@/hooks/useDetections"
import * as api from "@/services/api"
import i18n from "@/i18n"
import type { DetectionCountsResponse, DetectionRead } from "@/types"

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return {
    ...actual,
    listDetections: vi.fn(),
    countDetections: vi.fn(),
    updateDetectionStatus: vi.fn(),
    bulkUpdateDetectionStatus: vi.fn(),
  }
})

const mockedApi = vi.mocked(api)

const BASE: DetectionQuery = {
  status: "open",
  organizationId: null,
  severityIds: [],
  sources: [],
  q: "",
  sort: "-last_seen",
  page: 1,
  pageSize: 50,
}

const COUNTS: DetectionCountsResponse = {
  total: 260,
  by_status: { open: 120, ack: 40, closed: 100 },
  generated_at: "2026-12-09T13:00:00Z",
}

function det(id: number, overrides: Partial<DetectionRead> = {}): DetectionRead {
  return { id, organization_id: 1, source: "correlation", severity_id: 4, status: "open", dedup_key: `k${id}`, ...overrides }
}

beforeEach(async () => {
  vi.clearAllMocks()
  await i18n.changeLanguage("pt")
  mockedApi.countDetections.mockResolvedValue(COUNTS)
  mockedApi.listDetections.mockResolvedValue([det(1)])
})

describe("useDetections — lista e contagem", () => {
  it("envia filtros, ordenação e offset; o total ativo vem do /counts", async () => {
    const { result } = renderHook(() =>
      useDetections({ ...BASE, page: 3, pageSize: 20, organizationId: 7, severityIds: [5, 6], sources: ["inflight"], q: " brute " }),
    )
    await waitFor(() => expect(result.current.activeTotal).toBe(120))
    expect(mockedApi.listDetections).toHaveBeenCalledWith(
      {
        organization_id: 7,
        severity_id: [5, 6],
        source: ["inflight"],
        q: "brute",
        status_filter: "open",
        sort: "-last_seen",
        offset: 40,
        limit: 20,
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    // Mesmo predicado, sem o status.
    expect(mockedApi.countDetections).toHaveBeenCalledWith(
      { organization_id: 7, severity_id: [5, 6], source: ["inflight"], q: "brute" },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
  })

  it("aba 'Todas' não envia status_filter e usa counts.total", async () => {
    const { result } = renderHook(() => useDetections({ ...BASE, status: "all" }))
    await waitFor(() => expect(result.current.activeTotal).toBe(260))
    expect(mockedApi.listDetections.mock.calls[0][0]).not.toHaveProperty("status_filter", "open")
    expect(mockedApi.listDetections.mock.calls[0][0]?.status_filter).toBeUndefined()
  })

  it("contagem é null (não 0) enquanto carrega e quando falha", async () => {
    mockedApi.countDetections.mockRejectedValue(new Error("down"))
    const { result } = renderHook(() => useDetections(BASE))
    expect(result.current.counts).toBeNull()
    await waitFor(() => expect(result.current.countsError?.message).toBe("down"))
    expect(result.current.counts).toBeNull()
    expect(result.current.activeTotal).toBeNull()
  })

  it("resposta de um filtro antigo não sobrescreve a do filtro atual (achado 8)", async () => {
    let resolveOld: (v: DetectionRead[]) => void = () => {}
    mockedApi.listDetections
      .mockImplementationOnce(() => new Promise((r) => (resolveOld = r)))
      .mockResolvedValueOnce([det(2, { status: "ack" })])
    const { result, rerender } = renderHook((q: DetectionQuery) => useDetections(q), { initialProps: BASE })
    rerender({ ...BASE, status: "ack" })
    await waitFor(() => expect(result.current.detections.map((d) => d.id)).toEqual([2]))
    await act(async () => resolveOld([det(1)]))
    expect(result.current.detections.map((d) => d.id)).toEqual([2])
  })

  it("erro na atualização preserva a lista anterior", async () => {
    const { result } = renderHook(() => useDetections(BASE))
    await waitFor(() => expect(result.current.detections).toHaveLength(1))
    mockedApi.listDetections.mockRejectedValueOnce(new Error("offline"))
    await act(async () => {
      await result.current.refetch()
    })
    expect(result.current.listError?.message).toBe("offline")
    expect(result.current.detections).toHaveLength(1)
  })

  it("trocar o filtro e a carga falhar NÃO mostra linhas nem contagens do filtro anterior", async () => {
    const { result, rerender } = renderHook(({ q }) => useDetections({ ...BASE, q }), { initialProps: { q: "" } })
    await waitFor(() => expect(result.current.detections).toHaveLength(1))
    await waitFor(() => expect(result.current.counts).not.toBeNull())
    mockedApi.listDetections.mockRejectedValueOnce(new Error("offline"))
    mockedApi.countDetections.mockRejectedValueOnce(new Error("offline"))
    rerender({ q: "brute" })
    await waitFor(() => expect(result.current.listError?.message).toBe("offline"))
    await waitFor(() => expect(result.current.countsError?.message).toBe("offline"))
    expect(result.current.detections).toEqual([])
    expect(result.current.counts).toBeNull()
    expect(result.current.activeTotal).toBeNull()
    expect(result.current.lastUpdatedAt).toBeNull()
  })
})

describe("useDetections — fallback de erro traduzido", () => {
  it("rejeição sem Error usa a mensagem traduzida (pt)", async () => {
    mockedApi.listDetections.mockRejectedValue("boom")
    const { result } = renderHook(() => useDetections(BASE))
    await waitFor(() => expect(result.current.listError?.message).toBe("Falha ao carregar detecções"))
  })

  it("a mesma rejeição usa a mensagem em espanhol quando o idioma é es", async () => {
    await i18n.changeLanguage("es")
    mockedApi.listDetections.mockRejectedValue("boom")
    const { result } = renderHook(() => useDetections(BASE))
    await waitFor(() => expect(result.current.listError?.message).toBe("Error al cargar las detecciones"))
  })
})

describe("useDetections — lote", () => {
  it("divide em blocos de 500 e soma o resultado", async () => {
    mockedApi.bulkUpdateDetectionStatus
      .mockResolvedValueOnce({ processed: 500, updated: 499, unchanged: 1, errors: [] })
      .mockResolvedValueOnce({ processed: 2, updated: 1, unchanged: 0, errors: [{ id: 502, code: "not_found", message: "Detecção não encontrada." }] })
    const { result } = renderHook(() => useDetections(BASE))
    const ids = Array.from({ length: 502 }, (_, i) => i + 1)
    let res: Awaited<ReturnType<typeof result.current.bulkSetStatus>> | undefined
    await act(async () => {
      res = await result.current.bulkSetStatus(ids, "ack")
    })
    expect(mockedApi.bulkUpdateDetectionStatus).toHaveBeenCalledTimes(2)
    expect(mockedApi.bulkUpdateDetectionStatus.mock.calls[0][0].ids).toHaveLength(500)
    expect(res).toEqual({
      processed: 502,
      updated: 500,
      unchanged: 1,
      errors: [{ id: 502, code: "not_found", message: "Detecção não encontrada." }],
    })
  })

  it("falha do pedido inteiro vira falha por item (com o motivo)", async () => {
    mockedApi.bulkUpdateDetectionStatus.mockRejectedValue(Object.assign(new Error("Sem permissão"), { code: "auth.forbidden" }))
    const { result } = renderHook(() => useDetections(BASE))
    let res: Awaited<ReturnType<typeof result.current.bulkSetStatus>> | undefined
    await act(async () => {
      res = await result.current.bulkSetStatus([1, 2], "closed")
    })
    expect(res?.errors).toEqual([
      { id: 1, code: "auth.forbidden", message: "Sem permissão" },
      { id: 2, code: "auth.forbidden", message: "Sem permissão" },
    ])
  })
})
