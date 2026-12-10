/**
 * DetectionsPage — fila de triagem (revisão de UI/UX, seção 1. Detecções).
 *
 * Cada bloco reproduz um achado: totais do servidor nas abas (nunca 0 durante
 * a carga), paginação com offset, escopo da barra global de organização,
 * estado na URL (filtro, ordenação, item aberto por link direto), triagem com
 * "Desfazer" e ações em lote (sucesso, falha parcial, confirmação, permissão).
 */
import { render, screen, fireEvent, waitFor, within, act } from "@testing-library/react"
import { MemoryRouter, useLocation } from "react-router-dom"
import { useSyncExternalStore } from "react"
import DetectionsPage from "@/pages/DetectionsPage"
import * as api from "@/services/api"
import type { DetectionCountsResponse, DetectionRead } from "@/types"

vi.mock("@/services/api")

const perms = vi.hoisted(() => ({ list: ["query.run", "query.save"] as string[] }))
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { permissions: perms.list } }),
}))

// Barra global de filtros: store mínima reativa no lugar do PlatformProvider.
const platform = vi.hoisted(() => {
  let state = { selectedOrgId: null as number | null, selectedPlatform: null as string | null, selectedIntegrationId: null as number | null }
  const listeners = new Set<() => void>()
  return {
    get: () => state,
    set: (patch: Partial<typeof state>) => {
      state = { ...state, ...patch }
      listeners.forEach((l) => l())
    },
    reset: () => {
      state = { selectedOrgId: null, selectedPlatform: null, selectedIntegrationId: null }
    },
    subscribe: (l: () => void) => {
      listeners.add(l)
      return () => listeners.delete(l)
    },
  }
})
vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => {
    const s = useSyncExternalStore(platform.subscribe, platform.get)
    return {
      organizations: [
        { id: 7, name: "Acme Bank" },
        { id: 8, name: "Globex" },
      ],
      integrations: [],
      ...s,
      setSelectedOrgId: (id: number | null) => platform.set({ selectedOrgId: id }),
    }
  },
}))

const mockedApi = vi.mocked(api)

const OPEN_HIGH: DetectionRead = {
  id: 1,
  organization_id: 7,
  organization_name: "Acme Bank",
  source: "scheduled_query",
  rule_id: "rule-001",
  rule_name: "Brute Force Detectado",
  severity_id: 4,
  status: "open",
  dedup_key: "org7:rule-001:hash1",
  count: 3,
  first_seen: "2026-06-20T10:00:00Z",
  last_seen: "2026-06-22T08:00:00Z",
  created_at: "2026-06-20T10:00:00Z",
}
const OPEN_CRITICAL: DetectionRead = {
  ...OPEN_HIGH,
  id: 2,
  organization_id: 8,
  organization_name: "Globex",
  rule_name: "Movimento lateral",
  rule_id: "corr-002",
  source: "inflight",
  severity_id: 5,
  dedup_key: "org8:corr-002",
}
const ACK: DetectionRead = { ...OPEN_HIGH, id: 3, rule_name: "Acesso indevido", status: "ack", dedup_key: "k3" }

const COUNTS: DetectionCountsResponse = {
  total: 130,
  by_status: { open: 120, ack: 6, closed: 4 },
  generated_at: "2026-12-09T13:00:00Z",
}

function Location() {
  const loc = useLocation()
  return <div data-testid="location">{loc.search}</div>
}

function renderPage(initial = "/detections") {
  return render(
    <MemoryRouter initialEntries={[initial]}>
      <DetectionsPage />
      <Location />
    </MemoryRouter>,
  )
}

const search = () => new URLSearchParams(screen.getByTestId("location").textContent ?? "")

function mockDesktop(matches: boolean) {
  window.matchMedia = ((query: string) => ({
    matches,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
}

beforeEach(() => {
  vi.clearAllMocks()
  perms.list = ["query.run", "query.save"]
  platform.reset()
  mockDesktop(true)
  mockedApi.listDetections.mockResolvedValue([OPEN_HIGH, OPEN_CRITICAL])
  mockedApi.countDetections.mockResolvedValue(COUNTS)
})

afterEach(() => mockDesktop(false))

describe("abas de status com total do servidor (achado 3)", () => {
  it("mostra '—' durante a carga, nunca 0, e depois o total do /counts", async () => {
    let resolveCounts: (v: DetectionCountsResponse) => void = () => {}
    mockedApi.countDetections.mockImplementation(() => new Promise((r) => (resolveCounts = r)))
    renderPage()
    expect(screen.getByTestId("detections-count-open")).toHaveTextContent("—")
    expect(screen.getByTestId("detections-count-open")).not.toHaveTextContent("0")
    await act(async () => resolveCounts(COUNTS))
    expect(screen.getByTestId("detections-count-open")).toHaveTextContent("120")
    expect(screen.getByTestId("detections-count-all")).toHaveTextContent("130")
  })

  it("'—' também quando o /counts falha, com aviso e nova tentativa", async () => {
    mockedApi.countDetections.mockRejectedValue(new Error("down"))
    renderPage()
    expect(await screen.findByText("Não foi possível carregar os totais por status.")).toBeInTheDocument()
    expect(screen.getByTestId("detections-count-open")).toHaveTextContent("—")
  })

  it("trocar de aba filtra no servidor e vai para a URL", async () => {
    renderPage()
    await screen.findByTestId("detection-row-1")
    fireEvent.click(screen.getByTestId("detections-tab-ack"))
    await waitFor(() =>
      expect(mockedApi.listDetections).toHaveBeenLastCalledWith(
        expect.objectContaining({ status_filter: "ack" }),
        expect.anything(),
      ),
    )
    expect(search().get("status")).toBe("ack")
  })

  it("paginação real: próxima página pede offset sobre o total do status ativo", async () => {
    renderPage()
    await screen.findByText(/1–50 de 120|1-50 de 120|de 120/)
    fireEvent.click(screen.getByRole("button", { name: /próxima/i }))
    await waitFor(() =>
      expect(mockedApi.listDetections).toHaveBeenLastCalledWith(
        expect.objectContaining({ offset: 50, limit: 50, sort: "-last_seen" }),
        expect.anything(),
      ),
    )
    expect(search().get("page")).toBe("2")
  })
})

describe("escopo de organização (achado 2)", () => {
  it("a organização da barra global vai para o pedido e para a URL", async () => {
    platform.set({ selectedOrgId: 7 })
    renderPage()
    await waitFor(() =>
      expect(mockedApi.listDetections).toHaveBeenCalledWith(expect.objectContaining({ organization_id: 7 }), expect.anything()),
    )
    expect(mockedApi.countDetections).toHaveBeenCalledWith(expect.objectContaining({ organization_id: 7 }), expect.anything())
    await waitFor(() => expect(search().get("org")).toBe("7"))
    expect(screen.getByTestId("detections-scope")).toHaveTextContent("Acme Bank")
  })

  it("link direto com ?org= ajusta a barra global", async () => {
    renderPage("/detections?org=8")
    await waitFor(() => expect(platform.get().selectedOrgId).toBe(8))
    expect(mockedApi.listDetections).toHaveBeenCalledWith(expect.objectContaining({ organization_id: 8 }), expect.anything())
  })

  it("mudar a organização na barra global refaz a busca", async () => {
    renderPage()
    await screen.findByTestId("detection-row-1")
    act(() => platform.set({ selectedOrgId: 8 }))
    await waitFor(() =>
      expect(mockedApi.listDetections).toHaveBeenLastCalledWith(expect.objectContaining({ organization_id: 8 }), expect.anything()),
    )
    expect(search().get("org")).toBe("8")
  })

  it("avisa que plataforma/integração da barra não se aplicam", async () => {
    platform.set({ selectedPlatform: "wazuh" })
    renderPage()
    expect(await screen.findByTestId("detections-scope")).toHaveTextContent("não se aplicam a detecções")
  })
})

describe("filtros e ordenação na URL (achado 7)", () => {
  it("lê severidade, fonte, busca e ordenação da URL", async () => {
    renderPage("/detections?sev=5&sev=6&source=inflight&q=lateral&sort=-severity")
    await waitFor(() =>
      expect(mockedApi.listDetections).toHaveBeenCalledWith(
        expect.objectContaining({ severity_id: [5, 6], source: ["inflight"], q: "lateral", sort: "-severity" }),
        expect.anything(),
      ),
    )
  })

  it("busca por regra vai para a URL (com debounce) e volta à página 1", async () => {
    renderPage("/detections?page=2")
    await screen.findByTestId("detection-row-1")
    fireEvent.change(screen.getByLabelText("Buscar regra"), { target: { value: "brute" } })
    await waitFor(() => expect(search().get("q")).toBe("brute"))
    expect(search().get("page")).toBeNull()
  })

  it("filtro sem resultado: diz quais filtros atuam e oferece 'Limpar filtros'", async () => {
    mockedApi.listDetections.mockResolvedValue([])
    renderPage("/detections?sev=6&q=nada")
    expect(await screen.findByText("Nenhuma detecção corresponde aos filtros")).toBeInTheDocument()
    expect(screen.getByText(/severidade Fatal/)).toBeInTheDocument()
    fireEvent.click(screen.getByTestId("detections-clear-filters"))
    await waitFor(() => expect(search().get("sev")).toBeNull())
    expect(search().get("q")).toBeNull()
  })

  it("primeiro uso: explica como começar", async () => {
    mockedApi.listDetections.mockResolvedValue([])
    mockedApi.countDetections.mockResolvedValue({ total: 0, by_status: { open: 0, ack: 0, closed: 0 }, generated_at: "" })
    renderPage()
    expect(await screen.findByText("Nenhuma detecção ainda")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Ver agendamentos" })).toHaveAttribute("href", "/schedules")
  })
})

describe("detecção aberta na URL", () => {
  it("abrir uma linha grava ?open= e o drawer mostra a organização por nome", async () => {
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Ver detalhes de Brute Force Detectado — Acme Bank (#1)" }))
    expect(search().get("open")).toBe("1")
    const dialog = await screen.findByRole("dialog", { name: "Brute Force Detectado" })
    expect(within(dialog).getAllByText("Acme Bank").length).toBeGreaterThan(0)
  })

  it("link direto para item fora da página busca com getDetection", async () => {
    mockedApi.getDetection.mockResolvedValue({ ...ACK, id: 99, rule_name: "Exfiltração" })
    renderPage("/detections?open=99")
    expect(await screen.findByRole("dialog", { name: "Exfiltração" })).toBeInTheDocument()
    expect(mockedApi.getDetection).toHaveBeenCalledWith(99, expect.anything())
  })

  it("reconhecer no drawer mostra sucesso com 'Desfazer', que volta ao status anterior", async () => {
    mockedApi.updateDetectionStatus.mockImplementation(async (id, { status }) => ({ ...OPEN_HIGH, id, status }))
    // Link direto: o drawer busca o item antes de a lista chegar.
    mockedApi.getDetection.mockResolvedValue(OPEN_HIGH)
    renderPage("/detections?open=1")
    const dialog = await screen.findByRole("dialog", { name: "Brute Force Detectado" })
    fireEvent.click(within(dialog).getByRole("button", { name: "Reconhecer" }))
    expect(await within(dialog).findByText("Detecção reconhecida.")).toBeInTheDocument()
    expect(mockedApi.updateDetectionStatus).toHaveBeenCalledWith(1, { status: "ack" })
    fireEvent.click(within(dialog).getByRole("button", { name: "Desfazer" }))
    await waitFor(() => expect(mockedApi.updateDetectionStatus).toHaveBeenLastCalledWith(1, { status: "open" }))
    expect(await within(dialog).findByText(/Ação desfeita/)).toBeInTheDocument()
  })
})

describe("ações em lote", () => {
  async function selectRows(...ids: number[]) {
    await screen.findByTestId("detection-row-1")
    for (const id of ids) fireEvent.click(screen.getByTestId(`row-select-${id}`))
  }

  it("Reconhecer: envia só as abertas, mostra o resultado e oferece 'Desfazer'", async () => {
    mockedApi.listDetections.mockResolvedValue([OPEN_HIGH, OPEN_CRITICAL, ACK])
    mockedApi.bulkUpdateDetectionStatus.mockResolvedValue({ processed: 2, updated: 2, unchanged: 0, errors: [] })
    renderPage("/detections?status=all")
    await selectRows(1, 2, 3)
    expect(screen.getByTestId("bulk-action-bar-count")).toHaveTextContent("3 detecções selecionadas")
    fireEvent.click(screen.getByTestId("bulk-ack"))
    await waitFor(() => expect(mockedApi.bulkUpdateDetectionStatus).toHaveBeenCalledWith({ ids: [1, 2], status: "ack" }))
    const outcome = await screen.findByTestId("bulk-outcome")
    expect(outcome).toHaveTextContent("2 detecções reconhecidas")
    expect(outcome).toHaveTextContent("1 não estava aberta")

    fireEvent.click(screen.getByTestId("bulk-undo"))
    await waitFor(() =>
      expect(mockedApi.bulkUpdateDetectionStatus).toHaveBeenLastCalledWith({ ids: [1, 2], status: "open" }),
    )
  })

  it("lote com itens 'unchanged': sem 'Desfazer' (poderia reverter a ação de outro operador) e com explicação", async () => {
    // O cache local diz que 1 e 2 estão abertas, mas outro operador já tinha
    // reconhecido a 2: o servidor conta 1 alterada e 1 inalterada.
    mockedApi.bulkUpdateDetectionStatus.mockResolvedValue({ processed: 2, updated: 1, unchanged: 1, errors: [] })
    renderPage()
    await selectRows(1, 2)
    fireEvent.click(screen.getByTestId("bulk-ack"))
    const outcome = await screen.findByTestId("bulk-outcome")
    expect(outcome).toHaveTextContent("1 já estava nesse status.")
    expect(screen.queryByTestId("bulk-undo")).not.toBeInTheDocument()
    expect(outcome).toHaveTextContent("Sem “Desfazer”")
  })

  it("lote com falha: sem 'Desfazer' para as que mudaram", async () => {
    mockedApi.bulkUpdateDetectionStatus.mockResolvedValue({
      processed: 2,
      updated: 1,
      unchanged: 0,
      errors: [{ id: 2, code: "not_found", message: "Detecção não encontrada." }],
    })
    renderPage()
    await selectRows(1, 2)
    fireEvent.click(screen.getByTestId("bulk-ack"))
    await screen.findByTestId("bulk-outcome")
    expect(screen.queryByTestId("bulk-undo")).not.toBeInTheDocument()
    expect(screen.getByText(/Sem “Desfazer”/)).toBeInTheDocument()
  })

  it("'Selecionar todas' descarta a resposta (e aborta) se o filtro mudou durante a carga", async () => {
    let resolveAll: (rows: DetectionRead[]) => void = () => {}
    let allSignal: AbortSignal | undefined
    mockedApi.listDetections.mockImplementation(async (params, opts) => {
      if (params?.limit === 500) {
        allSignal = opts?.signal
        return new Promise<DetectionRead[]>((r) => (resolveAll = r))
      }
      return [OPEN_HIGH, OPEN_CRITICAL]
    })
    renderPage()
    await selectRows(1)
    fireEvent.click(screen.getByRole("button", { name: /Selecionar todas/ }))
    await waitFor(() => expect(allSignal).toBeDefined())
    fireEvent.click(screen.getByTestId("detections-tab-ack"))
    await waitFor(() => expect(allSignal?.aborted).toBe(true))
    await act(async () => resolveAll([OPEN_HIGH, OPEN_CRITICAL, { ...ACK, id: 50 }]))
    expect(screen.getByTestId("bulk-action-bar-count")).toHaveTextContent(/^1 /)
  })

  it("falha parcial: lista o motivo por item e mantém as falhas selecionadas", async () => {
    mockedApi.bulkUpdateDetectionStatus.mockResolvedValue({
      processed: 2,
      updated: 1,
      unchanged: 0,
      errors: [{ id: 2, code: "not_found", message: "Detecção não encontrada." }],
    })
    renderPage()
    await selectRows(1, 2)
    fireEvent.click(screen.getByTestId("bulk-ack"))
    const outcome = await screen.findByTestId("bulk-outcome")
    expect(outcome).toHaveTextContent("1 falhou")
    fireEvent.click(within(outcome).getByRole("button", { name: /Mostrar falhas/ }))
    expect(within(outcome).getByText(/Movimento lateral \(Globex\)/)).toBeInTheDocument()
    expect(within(outcome).getByText("Detecção não encontrada.")).toBeInTheDocument()
    expect(screen.getByTestId("row-select-2")).toBeChecked()
    expect(screen.getByTestId("row-select-1")).not.toBeChecked()
  })

  it("Encerrar pede confirmação com quantidade, críticas e organizações", async () => {
    mockedApi.bulkUpdateDetectionStatus.mockResolvedValue({ processed: 2, updated: 2, unchanged: 0, errors: [] })
    renderPage()
    await selectRows(1, 2)
    fireEvent.click(screen.getByTestId("bulk-close"))
    const dialog = await screen.findByRole("alertdialog")
    expect(dialog).toHaveTextContent("Encerrar 2 detecções?")
    expect(dialog).toHaveTextContent("1 tem severidade Crítica ou Fatal")
    expect(dialog).toHaveTextContent("Acme Bank, Globex")
    expect(dialog).toHaveTextContent("evento de transição")
    expect(mockedApi.bulkUpdateDetectionStatus).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole("button", { name: "Encerrar 2 detecções" }))
    await waitFor(() => expect(mockedApi.bulkUpdateDetectionStatus).toHaveBeenCalledWith({ ids: [1, 2], status: "closed" }))
    expect(await screen.findByTestId("bulk-outcome")).toHaveTextContent("2 detecções encerradas")
  })

  it("sem query.run: ações de triagem indisponíveis com motivo; exportar continua", async () => {
    perms.list = []
    renderPage()
    await selectRows(1)
    const ack = screen.getByTestId("bulk-ack")
    expect(ack).toHaveAttribute("aria-disabled", "true")
    fireEvent.click(ack)
    expect(mockedApi.bulkUpdateDetectionStatus).not.toHaveBeenCalled()
    expect(screen.getByTestId("bulk-export")).not.toBeDisabled()
  })

  it("Exportar CSV baixa as selecionadas", async () => {
    const createObjectURL = vi.fn(() => "blob:x")
    const revokeObjectURL = vi.fn()
    Object.assign(URL, { createObjectURL, revokeObjectURL })
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {})
    renderPage()
    await selectRows(2)
    fireEvent.click(screen.getByTestId("bulk-export"))
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    const blob = (createObjectURL.mock.calls[0] as unknown as [Blob])[0]
    const text = await new Promise<string>((resolve) => {
      const reader = new FileReader()
      reader.onload = () => resolve(String(reader.result))
      reader.readAsText(blob)
    })
    expect(text).toContain("Movimento lateral")
    expect(text).toContain("Correlação em voo")
    expect(text).not.toContain("Brute Force")
    click.mockRestore()
  })
})

describe("erros e atualização", () => {
  it("falha na carga inicial mostra ErrorState com nova tentativa", async () => {
    mockedApi.listDetections.mockRejectedValue(new Error("Servidor indisponível"))
    renderPage()
    expect(await screen.findByText("Falha ao carregar detecções")).toBeInTheDocument()
    expect(screen.getByText("Servidor indisponível")).toBeInTheDocument()
  })

  it("falha numa atualização mantém a lista e avisa (último resultado válido)", async () => {
    renderPage()
    await screen.findByTestId("detection-row-1")
    mockedApi.listDetections.mockRejectedValueOnce(new Error("offline"))
    fireEvent.click(screen.getByRole("button", { name: "Atualizar" }))
    expect(await screen.findByText("Não foi possível atualizar a lista.")).toBeInTheDocument()
    expect(screen.getByTestId("detection-row-1")).toBeInTheDocument()
  })
})
