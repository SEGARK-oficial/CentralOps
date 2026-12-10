/**
 * Queries salvas — erro inicial com retry, gate de escrita por `query.save`,
 * lote com falha parcial e confirmação digitada acima de 10 itens.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import { QueriesPage } from "@/pages/QueriesPage"
import * as api from "@/services/api"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type { Query } from "@/types"

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const permission = vi.hoisted(() => ({ canSave: true }))
vi.mock("@/hooks/usePermission", () => ({ usePermission: () => permission.canSave }))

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

function makeQuery(id: number, over: Partial<Query> = {}): Query {
  return { id, title: `Query ${String(id).padStart(2, "0")}`, statement: `SELECT ${id}`, table: "auth", schedule_count: 0, ...over }
}

const renderPage = (entry = "/queries") => renderWithDataRouter(<QueriesPage />, { path: "/queries", initialEntries: [entry] })

let restore: (() => void) | null = null

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
  permission.canSave = true
  mockedApi.listIntegrations.mockResolvedValue([])
  mockedApi.listQueryCapabilities.mockResolvedValue([])
  restore = mockDesktopViewport()
})

afterEach(() => {
  restore?.()
  restore = null
})

describe("QueriesPage — carregamento", () => {
  it("falha inicial mostra ErrorState com retry, não o estado vazio", async () => {
    mockedApi.listQueries.mockRejectedValueOnce(new Error("503"))
    renderPage()
    expect(await screen.findByText("503")).toBeInTheDocument()
    expect(screen.queryByText(/nenhuma query salva/i)).not.toBeInTheDocument()

    mockedApi.listQueries.mockResolvedValueOnce([makeQuery(1, { title: "Logins suspeitos" })])
    fireEvent.click(screen.getByRole("button", { name: /tentar novamente/i }))
    expect(await screen.findByTestId("query-row-1")).toBeInTheDocument()
    expect(screen.queryByText("503")).not.toBeInTheDocument()
  })

  it("busca e ordenação ficam na URL", async () => {
    mockedApi.listQueries.mockResolvedValue([makeQuery(1, { title: "Logins suspeitos" }), makeQuery(2, { title: "Malware" })])
    const { router } = renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "malw" } })
    await waitFor(() => expect(screen.queryByTestId("query-row-1")).not.toBeInTheDocument())
    expect(screen.getByTestId("query-row-2")).toBeInTheDocument()
    expect(router.state.location.search).toContain("q=malw")
  })
})

describe("QueriesPage — permissão", () => {
  it("sem query.save a leitura continua, mas não há criar, editar nem lote de escrita", async () => {
    permission.canSave = false
    mockedApi.listQueries.mockResolvedValue([makeQuery(1)])
    renderPage()
    const row = await screen.findByTestId("query-row-1")
    expect(screen.queryByRole("button", { name: "Nova query" })).not.toBeInTheDocument()
    expect(within(row).queryByRole("button", { name: /^Editar/ })).not.toBeInTheDocument()

    fireEvent.click(within(row).getByRole("checkbox"))
    expect(screen.getByRole("button", { name: "Exportar JSON" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Alterar severidade" })).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Excluir" })).not.toBeInTheDocument()
  })
})

describe("QueriesPage — exclusão", () => {
  it("Excluir de uma query com agendamento fica desabilitado com o motivo", async () => {
    mockedApi.listQueries.mockResolvedValue([makeQuery(1, { schedule_count: 2, schedule_ids: [5, 6] })])
    renderPage()
    const button = await screen.findByTestId("delete-query-1")
    expect(button).toHaveAttribute("aria-disabled", "true")
    fireEvent.click(button)
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument()
    expect(within(screen.getByTestId("query-row-1")).getByRole("link", { name: /2 agendamentos de Query 01/ })).toHaveAttribute(
      "href",
      "/schedules?query=1",
    )
  })

  it("lote com falha parcial mostra a falha e mantém só ela selecionada", async () => {
    mockedApi.listQueries.mockResolvedValue([makeQuery(1), makeQuery(2)])
    mockedApi.bulkDeleteQueries.mockResolvedValue({ processed: 2, deleted: 1, errors: [{ id: 2, code: "in_use", message: "Em uso" }] })
    renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.click(within(screen.getByTestId("query-row-1")).getByRole("checkbox"))
    fireEvent.click(within(screen.getByTestId("query-row-2")).getByRole("checkbox"))
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))

    const dialog = await screen.findByRole("alertdialog")
    fireEvent.click(within(dialog).getByRole("button", { name: "Excluir 2 queries" }))
    await waitFor(() => expect(mockedApi.bulkDeleteQueries).toHaveBeenCalledWith([1, 2]))
    expect(await screen.findByText(/Em uso/)).toBeInTheDocument()
    expect(screen.getByText("1 query selecionada")).toBeInTheDocument()
  })

  it("acima de 10 itens exige digitar a frase", async () => {
    const many = Array.from({ length: 12 }, (_, i) => makeQuery(i + 1))
    mockedApi.listQueries.mockResolvedValue(many)
    mockedApi.bulkDeleteQueries.mockResolvedValue({ processed: 12, deleted: 12, errors: [] })
    renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar as queries desta página" }))
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))

    const dialog = await screen.findByRole("alertdialog")
    const confirm = within(dialog).getByRole("button", { name: "Excluir 12 queries" })
    fireEvent.click(confirm)
    expect(mockedApi.bulkDeleteQueries).not.toHaveBeenCalled()

    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "excluir 12 queries" } })
    fireEvent.click(confirm)
    await waitFor(() => expect(mockedApi.bulkDeleteQueries).toHaveBeenCalledTimes(1))
  })

  it("a confirmação conta EXATAMENTE o que é enviado: as com agendamento são puladas e o motivo aparece", async () => {
    mockedApi.listQueries.mockResolvedValue([makeQuery(1), makeQuery(2, { schedule_count: 1, schedule_ids: [9] }), makeQuery(3)])
    mockedApi.bulkDeleteQueries.mockResolvedValue({ processed: 2, deleted: 2, errors: [] })
    renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar as queries desta página" }))
    expect(screen.getByText("3 queries selecionadas")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))

    const dialog = await screen.findByRole("alertdialog")
    expect(dialog).toHaveTextContent("1 selecionada é usada por agendamentos e não será excluída.")
    fireEvent.click(within(dialog).getByRole("button", { name: "Excluir 2 queries" }))
    // Antes: enviava [1, 2, 3] com "Excluir 2" na confirmação.
    await waitFor(() => expect(mockedApi.bulkDeleteQueries).toHaveBeenCalledWith([1, 3]))
  })

  it("id que o servidor não achou (`not_found`) sai da seleção", async () => {
    mockedApi.listQueries.mockResolvedValue([makeQuery(1), makeQuery(2)])
    mockedApi.bulkDeleteQueries.mockResolvedValue({
      processed: 2,
      deleted: 1,
      errors: [{ id: 2, code: "not_found", message: "Query não encontrada" }],
    })
    renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar as queries desta página" }))
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Excluir 2 queries" }))
    expect(await screen.findByText(/Query não encontrada/)).toBeInTheDocument()
    expect(screen.queryByText(/selecionada/)).not.toBeInTheDocument()
  })

  it("mais de 500: divide em blocos de 500 (o backend recusaria o pedido inteiro)", async () => {
    const many = Array.from({ length: 501 }, (_, i) => makeQuery(i + 1))
    mockedApi.listQueries.mockResolvedValue(many)
    mockedApi.bulkDeleteQueries.mockImplementation(async (ids) => {
      if (ids.length > 500) throw new Error("422")
      return { processed: ids.length, deleted: ids.length, errors: [] }
    })
    renderPage()
    await screen.findByTestId("query-row-1")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar as queries desta página" }))
    fireEvent.click(screen.getByRole("button", { name: "Selecionar as 501 queries do filtro" }))
    fireEvent.click(screen.getByRole("button", { name: "Excluir" }))
    const dialog = await screen.findByRole("alertdialog")
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "excluir 501 queries" } })
    fireEvent.click(within(dialog).getByRole("button", { name: "Excluir 501 queries" }))
    await waitFor(() => expect(mockedApi.bulkDeleteQueries).toHaveBeenCalledTimes(2))
    expect(mockedApi.bulkDeleteQueries.mock.calls.map(([ids]) => ids.length)).toEqual([500, 1])
    expect(screen.queryByText("422")).not.toBeInTheDocument()
  })
})
