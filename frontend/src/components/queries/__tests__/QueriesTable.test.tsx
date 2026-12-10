/**
 * QueriesTable — colunas Severidade/Dialeto/Agendamentos, linha expansível com
 * o SQL completo e ações condicionadas a `query.save`.
 */
import { fireEvent, render, screen, within } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { QueriesTable, type QueriesTableProps } from "@/components/queries/QueriesTable"
import i18n from "@/i18n"
import type { Query } from "@/types"

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

let restoreViewport: () => void
beforeEach(() => {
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
  restoreViewport = () => {
    window.matchMedia = original
  }
})
afterEach(() => restoreViewport())

function query(over: Partial<Query> = {}): Query {
  return { id: 1, title: "Logins suspeitos", statement: "SELECT * FROM auth WHERE result = 'fail'", table: "auth", severity_id: 4, schedule_count: 0, ...over }
}

function renderTable(props: Partial<QueriesTableProps> = {}) {
  const handlers = { onEdit: vi.fn(), onDuplicate: vi.fn(), onDelete: vi.fn(), onToggleExpand: vi.fn() }
  render(
    <MemoryRouter>
      <QueriesTable
        queries={[query()]}
        canSave
        canOpenSchedules
        clientsById={new Map()}
        expandedId={null}
        {...handlers}
        {...props}
      />
    </MemoryRouter>,
  )
  return handlers
}

describe("QueriesTable", () => {
  it("mostra as colunas e '—' acessível quando não há dialeto", () => {
    renderTable()
    for (const name of ["Query", "Severidade", "Dialeto", "Agendamentos"]) {
      expect(screen.getByRole("columnheader", { name })).toBeInTheDocument()
    }
    expect(screen.getByText("Sem dialeto")).toHaveClass("sr-only")
  })

  it("linha expandida mostra o SQL completo", () => {
    renderTable({ expandedId: 1 })
    expect(screen.getByText("SELECT * FROM auth WHERE result = 'fail'", { selector: "pre, pre *" })).toBeInTheDocument()
  })

  it("agendamentos viram link filtrado e bloqueiam Excluir com motivo", () => {
    const handlers = renderTable({ queries: [query({ schedule_count: 2 })] })
    const row = screen.getByTestId("query-row-1")
    expect(within(row).getByRole("link", { name: /2 agendamentos de Logins suspeitos/ })).toHaveAttribute("href", "/schedules?query=1")
    const del = screen.getByTestId("delete-query-1")
    expect(del).toHaveAttribute("aria-disabled", "true")
    fireEvent.click(del)
    expect(handlers.onDelete).not.toHaveBeenCalled()
  })

  it("Editar e Excluir chamam os handlers com a query", () => {
    const handlers = renderTable()
    fireEvent.click(screen.getByRole("button", { name: "Editar Logins suspeitos" }))
    fireEvent.click(screen.getByTestId("delete-query-1"))
    expect(handlers.onEdit).toHaveBeenCalledWith(expect.objectContaining({ id: 1 }))
    expect(handlers.onDelete).toHaveBeenCalledWith(expect.objectContaining({ id: 1 }))
  })

  it("sem query.save não há ações de escrita", () => {
    renderTable({ canSave: false })
    expect(screen.queryByRole("button", { name: /^Editar/ })).not.toBeInTheDocument()
    expect(screen.queryByTestId("delete-query-1")).not.toBeInTheDocument()
  })
})
