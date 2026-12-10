/**
 * Agendamentos — lista com saúde, edição em drawer, criação com o resultado da
 * primeira execução, ações em lote e histórico em rota própria.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import { SchedulesPage } from "@/pages/SchedulesPage"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type { Integration, Query, Schedule, ScheduleRunPage } from "@/types"

vi.mock("@/services/api", () => ({
  listSchedules: vi.fn(),
  listQueries: vi.fn(),
  listIntegrations: vi.fn(),
  listEmails: vi.fn(),
  createSchedule: vi.fn(),
  updateSchedule: vi.fn(),
  deleteSchedule: vi.fn(),
  runScheduleNow: vi.fn(),
  bulkSchedules: vi.fn(),
  listScheduleRuns: vi.fn(),
  getScheduleRun: vi.fn(),
  downloadStoredCSV: vi.fn(),
}))

const permission = vi.hoisted(() => ({ canSave: true, role: "admin" }))
vi.mock("@/hooks/usePermission", () => ({ usePermission: () => permission.canSave }))
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: permission.role, permissions: [] } }) }))

import * as api from "@/services/api"
const mocked = vi.mocked(api)

const queries: Query[] = [
  { id: 10, title: "Logins suspeitos", statement: "SELECT *", table: "auth", client_ids: [1, 2] },
  { id: 11, title: "Malware bloqueado", statement: "SELECT 2", table: "events" },
]

const integrations = [
  { id: 1, name: "ACME", is_authenticated: true, tenant_id: "t1", is_active: true, platform: "sophos" },
  { id: 2, name: "Globex", is_authenticated: true, tenant_id: "t2", is_active: true, platform: "sophos" },
  { id: 3, name: "Initech", is_authenticated: false, tenant_id: "t3", is_active: true, platform: "sophos" },
] as unknown as Integration[]

function makeSchedule(over: Partial<Schedule> = {}): Schedule {
  return {
    id: 100,
    query_id: 10,
    query_title: "Logins suspeitos",
    client_ids: [1, 2],
    interval_value: 6,
    interval_unit: "hours",
    lookback_value: 1,
    lookback_unit: "days",
    notify_on_results: true,
    next_run: "2026-06-15T22:00:00Z",
    last_run_at: "2026-06-15T16:00:00Z",
    status: "healthy",
    consecutive_failures: 0,
    last_error: null,
    paused: false,
    ...over,
  } as Schedule
}

const healthy = makeSchedule()
const failing = makeSchedule({
  id: 101,
  query_id: 11,
  query_title: "Malware bloqueado",
  client_ids: [1, 3],
  status: "failing",
  consecutive_failures: 3,
  last_error: "Sophos devolveu 401 Unauthorized",
})
const paused = makeSchedule({ id: 102, paused: true, client_ids: [2] })

function mockDesktopViewport(): () => void {
  const original = window.matchMedia
  window.matchMedia = ((query: string) => ({
    matches: query.includes("min-width"),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  return () => {
    window.matchMedia = original
  }
}

function renderList(entry = "/schedules") {
  return renderWithDataRouter(<SchedulesPage />, {
    path: "/schedules",
    initialEntries: [entry],
    routes: [{ path: "/schedules/:id", element: <SchedulesPage /> }],
  })
}

async function pickOption(fieldLabel: RegExp, optionName: RegExp) {
  fireEvent.click(screen.getByRole("button", { name: fieldLabel }))
  fireEvent.click(await screen.findByRole("option", { name: optionName }))
}

let restoreViewport: (() => void) | null = null

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
  permission.canSave = true
  permission.role = "admin"
  mocked.listSchedules.mockResolvedValue([healthy, failing, paused])
  mocked.listQueries.mockResolvedValue(queries)
  mocked.listIntegrations.mockResolvedValue(integrations as never)
  mocked.listEmails.mockResolvedValue([])
  restoreViewport = mockDesktopViewport()
})

afterEach(() => {
  restoreViewport?.()
  restoreViewport = null
})

describe("SchedulesPage — lista", () => {
  it("no desktop, Editar existe em cada linha e a saúde aparece com rótulo e último erro", async () => {
    renderList()
    const row = await screen.findByTestId("schedule-row-101")
    expect(within(row).getByRole("button", { name: /^Editar Malware bloqueado/ })).toBeInTheDocument()
    expect(within(row).getByText("Falhando (3 seguidas)")).toBeInTheDocument()
    expect(within(row).getByTestId("schedule-last-error-101")).toHaveTextContent("401 Unauthorized")
    expect(within(screen.getByTestId("schedule-row-102")).getAllByText("Pausado").length).toBeGreaterThan(0)
    expect(screen.getByRole("columnheader", { name: "Última execução" })).toBeInTheDocument()
    expect(screen.getByRole("columnheader", { name: "Saúde" })).toBeInTheDocument()
  })

  it("filtro Com falha mostra só os agendamentos falhando e fica na URL", async () => {
    const { router } = renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(screen.getByRole("button", { name: "Com falha (1)" }))
    await waitFor(() => expect(screen.queryByTestId("schedule-row-100")).not.toBeInTheDocument())
    expect(screen.getByTestId("schedule-row-101")).toBeInTheDocument()
    expect(router.state.location.search).toContain("filter=failing")
  })

  it("?query= filtra pela query vinda da tela de Queries", async () => {
    renderList("/schedules?query=11")
    await screen.findByTestId("schedule-row-101")
    expect(screen.queryByTestId("schedule-row-100")).not.toBeInTheDocument()
    expect(screen.getByText(/Mostrando os agendamentos da query “Malware bloqueado”/)).toBeInTheDocument()
  })

  it("sem query.save não mostra ações de escrita nem seleção", async () => {
    permission.canSave = false
    renderList()
    const row = await screen.findByTestId("schedule-row-100")
    expect(within(row).queryByRole("button", { name: /^Editar/ })).not.toBeInTheDocument()
    expect(within(row).queryByRole("checkbox")).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Novo agendamento" })).not.toBeInTheDocument()
  })

  it("falha no carregamento inicial mostra ErrorState com retry, não o estado vazio", async () => {
    mocked.listSchedules.mockRejectedValueOnce(new Error("503 indisponível"))
    renderList()
    expect(await screen.findByText("503 indisponível")).toBeInTheDocument()
    expect(screen.queryByText("Nenhum agendamento")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByTestId("schedule-row-100")).toBeInTheDocument()
  })
})

describe("SchedulesPage — edição em drawer", () => {
  it("identifica o alvo, avisa cliente não autenticado e não envia client_ids inalterados", async () => {
    mocked.updateSchedule.mockResolvedValue(failing)
    renderList()
    const row = await screen.findByTestId("schedule-row-101")
    fireEvent.click(within(row).getByRole("button", { name: /^Editar/ }))

    const drawer = await screen.findByTestId("schedule-form-drawer")
    expect(within(drawer).getByTestId("schedule-form-target")).toHaveTextContent("Malware bloqueado · ACME, Initech · a cada 6 horas")
    expect(within(drawer).getByTestId("schedule-form-unavailable-clients")).toHaveTextContent("Initech")

    fireEvent.change(within(drawer).getByLabelText(/^Janela de busca/), { target: { value: "2" } })
    fireEvent.click(within(drawer).getByRole("button", { name: "Salvar alterações" }))

    await waitFor(() => expect(mocked.updateSchedule).toHaveBeenCalledTimes(1))
    const [id, payload] = mocked.updateSchedule.mock.calls[0]
    expect(id).toBe(101)
    expect(payload).toEqual({ lookback_value: 2, lookback_unit: "days" })
    expect(payload).not.toHaveProperty("client_ids")
    expect(await screen.findByText(/Agendamento atualizado/)).toBeInTheDocument()
  })
})

describe("SchedulesPage — criação", () => {
  it("abre o drawer vazio e informa a falha da primeira execução", async () => {
    mocked.createSchedule.mockResolvedValue({
      ...makeSchedule({ id: 200, query_id: 11, query_title: "Malware bloqueado" }),
      first_run: { success: false, error: "cota esgotada", results_count: 0, runs: [] },
    } as never)
    renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(screen.getByRole("button", { name: "Novo agendamento" }))
    const drawer = await screen.findByTestId("schedule-form-drawer")

    // Nada pré-selecionado: enviar direto não cria.
    fireEvent.click(within(drawer).getByRole("button", { name: "Criar e executar" }))
    await waitFor(() => expect(within(drawer).getByRole("button", { name: /^Query/ })).toHaveAttribute("aria-invalid", "true"))
    expect(mocked.createSchedule).not.toHaveBeenCalled()

    await pickOption(/^Query/, /Malware bloqueado/)
    await pickOption(/^Clientes/, /ACME/)
    fireEvent.click(within(drawer).getByRole("button", { name: "Criar e executar" }))

    await waitFor(() => expect(mocked.createSchedule).toHaveBeenCalledTimes(1))
    expect(mocked.createSchedule.mock.calls[0][0]).toMatchObject({ query_id: 11, client_ids: [1] })
    expect(await screen.findByText("Agendamento de “Malware bloqueado” criado.")).toBeInTheDocument()
    expect(screen.getByText("Primeira execução: falhou: cota esgotada")).toBeInTheDocument()
  })
})

describe("SchedulesPage — lote", () => {
  it("pausa em lote com falha parcial mantém só as falhas selecionadas", async () => {
    mocked.bulkSchedules.mockResolvedValue({
      action: "pause",
      processed: 2,
      updated: 1,
      unchanged: 0,
      errors: [{ id: 101, code: "x", message: "bloqueado" }],
      items: [],
    } as never)
    renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(within(screen.getByTestId("schedule-row-100")).getByRole("checkbox"))
    fireEvent.click(within(screen.getByTestId("schedule-row-101")).getByRole("checkbox"))
    fireEvent.click(screen.getByRole("button", { name: "Pausar" }))

    await waitFor(() => expect(mocked.bulkSchedules).toHaveBeenCalledWith({ ids: [100, 101], action: "pause", params: {} }))
    expect(await screen.findByText("bloqueado")).toBeInTheDocument()
    expect(screen.getByText("1 agendamento selecionado")).toBeInTheDocument()
  })

  it("agendamento que sumiu (excluído por outro operador) sai da seleção: contagem == ids enviados", async () => {
    mocked.bulkSchedules.mockResolvedValue({ action: "delete", processed: 1, updated: 1, unchanged: 0, errors: [], items: [] } as never)
    renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(within(screen.getByTestId("schedule-row-100")).getByRole("checkbox"))
    fireEvent.click(within(screen.getByTestId("schedule-row-101")).getByRole("checkbox"))
    expect(screen.getByText("2 agendamentos selecionados")).toBeInTheDocument()

    mocked.listSchedules.mockResolvedValue([healthy, paused])
    fireEvent.click(screen.getByRole("button", { name: "Atualizar" }))
    await waitFor(() => expect(screen.queryByTestId("schedule-row-101")).not.toBeInTheDocument())
    expect(await screen.findByText("1 agendamento selecionado")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))
    const dialog = await screen.findByRole("alertdialog")
    fireEvent.click(within(dialog).getByRole("button", { name: "Excluir 1 agendamento" }))
    // Antes: confirmava "1" e enviava [100, 101].
    await waitFor(() => expect(mocked.bulkSchedules).toHaveBeenCalledWith({ ids: [100], action: "delete", params: {} }))
  })

  it("mais de 500 selecionados: um pedido por bloco de 500", async () => {
    const many = Array.from({ length: 501 }, (_, i) => makeSchedule({ id: 1000 + i }))
    mocked.listSchedules.mockResolvedValue(many)
    mocked.bulkSchedules.mockImplementation(async ({ ids, action }) => {
      if (ids.length > 500) throw new Error("422")
      return { action, processed: ids.length, updated: ids.length, unchanged: 0, errors: [], items: [] } as never
    })
    renderList()
    await screen.findByTestId("schedule-row-1000")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar os agendamentos desta página" }))
    fireEvent.click(screen.getByRole("button", { name: /Selecionar os 501/ }))
    fireEvent.click(screen.getByRole("button", { name: "Pausar" }))
    await waitFor(() => expect(mocked.bulkSchedules).toHaveBeenCalledTimes(2))
    expect(mocked.bulkSchedules.mock.calls.map(([req]) => req.ids.length)).toEqual([500, 1])
    expect(screen.queryByText("422")).not.toBeInTheDocument()
  })

  it("exclusão em lote confirma listando os agendamentos", async () => {
    mocked.bulkSchedules.mockResolvedValue({ action: "delete", processed: 1, updated: 1, unchanged: 0, errors: [], items: [] } as never)
    renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(within(screen.getByTestId("schedule-row-100")).getByRole("checkbox"))
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))
    const dialog = await screen.findByRole("alertdialog")
    expect(within(dialog).getByText(/Logins suspeitos · ACME, Globex · a cada 6 horas/)).toBeInTheDocument()
    expect(mocked.bulkSchedules).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole("button", { name: "Excluir 1 agendamento" }))
    await waitFor(() => expect(mocked.bulkSchedules).toHaveBeenCalledWith({ ids: [100], action: "delete", params: {} }))
  })

  it("alterar recorrência avisa que as próximas execuções são espalhadas", async () => {
    mocked.bulkSchedules.mockResolvedValue({ action: "set_interval", processed: 2, updated: 2, unchanged: 0, errors: [], items: [] } as never)
    renderList()
    await screen.findByTestId("schedule-row-100")
    fireEvent.click(within(screen.getByTestId("schedule-row-100")).getByRole("checkbox"))
    fireEvent.click(within(screen.getByTestId("schedule-row-101")).getByRole("checkbox"))
    fireEvent.click(screen.getByRole("button", { name: "Alterar recorrência" }))
    const dialog = await screen.findByRole("dialog")
    expect(within(dialog).getByText(/espalhadas em até 10 minutos/)).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole("button", { name: "Aplicar a 2 agendamentos" }))
    await waitFor(() =>
      expect(mocked.bulkSchedules).toHaveBeenCalledWith({ ids: [100, 101], action: "set_interval", params: { interval_value: 1, interval_unit: "hours" } }),
    )
  })
})

describe("SchedulesPage — histórico em rota própria", () => {
  const runs: ScheduleRunPage = {
    total: 2,
    limit: 20,
    offset: 0,
    items: [
      { id: 1, search_id: "s1", schedule_id: 101, integration_id: 1, status: "failed", error_message: "timeout", result_count: 0, from_ts: "2026-06-10T00:00:00Z", to_ts: "2026-06-11T00:00:00Z", created_at: "2026-06-11T00:00:00Z" },
      { id: 2, search_id: "s2", schedule_id: 101, integration_id: 1, status: "completed", error_message: null, result_count: 7, from_ts: "2026-06-11T00:00:00Z", to_ts: "2026-06-12T00:00:00Z", created_at: "2026-06-12T00:00:00Z" },
    ] as never,
  }

  it("Histórico navega para /schedules/:id e uma execução com erro não mostra 0 resultados", async () => {
    mocked.listScheduleRuns.mockResolvedValue(runs)
    const { router } = renderList()
    const row = await screen.findByTestId("schedule-row-101")
    fireEvent.click(within(row).getByRole("link", { name: /^Histórico de/ }))
    await waitFor(() => expect(router.state.location.pathname).toBe("/schedules/101"))

    const failedRow = await screen.findByTestId("run-row-1")
    expect(mocked.listScheduleRuns).toHaveBeenCalledWith(101, { limit: 20, offset: 0 }, expect.anything())
    expect(within(failedRow).queryByText("0")).not.toBeInTheDocument()
    expect(within(failedRow).getByText("Sem leitura")).toBeInTheDocument()
    expect(within(screen.getByTestId("run-row-2")).getByText("7")).toBeInTheDocument()
  })

  it("não-admin vê o aviso de visibilidade das execuções", async () => {
    permission.role = "engineer"
    mocked.listScheduleRuns.mockResolvedValue({ total: 0, limit: 20, offset: 0, items: [] })
    renderWithDataRouter(<SchedulesPage />, { path: "/schedules/:id", initialEntries: ["/schedules/101"] })
    expect(await screen.findByText(/Nenhuma execução disparada por você/)).toBeInTheDocument()
    expect(mocked.listEmails).not.toHaveBeenCalled()
  })
})
