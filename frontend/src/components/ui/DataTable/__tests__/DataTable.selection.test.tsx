/**
 * DataTable — seleção (padrão 1), atualização em segundo plano (padrão 3) e
 * colunas numéricas. Viewport desktop forçado onde a tabela é o alvo.
 */
import { useState } from "react"
import { act, fireEvent, render, screen, within } from "@testing-library/react"
import { DataTable, type DataTableSelection } from "@/components/ui/DataTable/DataTable"
import type { TableColumn } from "@/types"
import { useBulkSelection } from "@/hooks/useBulkSelection"

interface Row {
  id: string
  name: string
  count: number
  locked?: boolean
}

const rows: Row[] = [
  { id: "a", name: "Regra A", count: 10 },
  { id: "b", name: "Regra B", count: 2000 },
  { id: "c", name: "Regra C", count: 3, locked: true },
]

const columns: TableColumn<Row>[] = [
  { key: "name", title: "Nome", dataIndex: "name", sortable: true },
  { key: "count", title: "Eventos", dataIndex: "count", numeric: true },
]

function mockViewport(desktop: boolean): () => void {
  const original = window.matchMedia
  window.matchMedia = ((query: string) => ({
    matches: desktop,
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

function Harness({
  data = rows,
  initial = [],
  withReason = true,
  mobileCard = false,
  onChangeSpy,
}: {
  data?: Row[]
  initial?: string[]
  withReason?: boolean
  mobileCard?: boolean
  onChangeSpy?: (next: Set<string>) => void
}) {
  const [selected, setSelected] = useState<Set<string>>(new Set(initial))
  const selection: DataTableSelection<Row, string> = {
    selectedIds: selected,
    onChange: (next) => {
      onChangeSpy?.(next)
      setSelected(next)
    },
    getRowId: (r) => r.id,
    getRowLabel: (r) => r.name,
    isSelectable: (r) => (r.locked ? (withReason ? { selectable: false, reason: "Regra do sistema" } : false) : true),
  }
  return (
    <>
      <DataTable
        data={data}
        columns={columns}
        rowKey="id"
        selection={selection as DataTableSelection<Row>}
        renderMobileCard={
          mobileCard
            ? (r) => (
                <button type="button" data-testid={`open-${r.id}`}>
                  {r.name}
                </button>
              )
            : undefined
        }
      />
      <output data-testid="selected">{[...selected].sort().join(",")}</output>
    </>
  )
}

describe("DataTable — seleção (tabela)", () => {
  let restore: () => void
  beforeEach(() => {
    restore = mockViewport(true)
  })
  afterEach(() => restore())

  it("checkbox por linha tem nome acessível 'Selecionar {rótulo}' e alterna por teclado (Espaço)", () => {
    render(<Harness />)
    const box = screen.getByRole("checkbox", { name: "Selecionar Regra A" })
    box.focus()
    expect(box).toHaveFocus()
    // Espaço num checkbox nativo dispara click → change.
    fireEvent.click(box)
    expect(screen.getByTestId("selected")).toHaveTextContent("a")
    expect(box).toBeChecked()
    expect(box.closest("tr")).toHaveAttribute("data-selected", "true")
  })

  it("cabeçalho: desmarcado → indeterminado → marcado; clicar seleciona só as visíveis selecionáveis", () => {
    render(<Harness />)
    const header = screen.getByRole("checkbox", { name: "Selecionar todas as linhas visíveis" })
    expect(header).not.toBeChecked()
    expect(header).toHaveAttribute("aria-checked", "false")

    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra A" }))
    expect(header).toHaveAttribute("aria-checked", "mixed")
    expect((header as HTMLInputElement).indeterminate).toBe(true)

    fireEvent.click(header)
    expect(screen.getByTestId("selected")).toHaveTextContent("a,b")
    expect(header).toHaveAttribute("aria-checked", "true")

    fireEvent.click(header)
    expect(screen.getByTestId("selected")).toHaveTextContent("")
  })

  it("cabeçalho preserva seleção de itens fora da página/filtro", () => {
    render(<Harness data={rows.slice(0, 2)} initial={["z-fora"]} />)
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar todas as linhas visíveis" }))
    expect(screen.getByTestId("selected")).toHaveTextContent("a,b,z-fora")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar todas as linhas visíveis" }))
    expect(screen.getByTestId("selected")).toHaveTextContent("z-fora")
  })

  it("linha não selecionável: focável (aria-disabled), motivo como descrição acessível, clique não seleciona", () => {
    render(<Harness />)
    const box = screen.getByRole("checkbox", { name: "Selecionar Regra C" })
    expect(box).not.toBeDisabled()
    expect(box).toHaveAttribute("aria-disabled", "true")
    expect(box).toHaveAccessibleDescription("Regra do sistema")
    act(() => box.focus())
    expect(box).toHaveFocus()
    // Foco abre o tooltip visual com o motivo.
    expect(screen.getByRole("tooltip", { hidden: true })).toHaveTextContent("Regra do sistema")
    fireEvent.click(box)
    expect(screen.getByTestId("selected")).toHaveTextContent("")
    expect(box).not.toBeChecked()
  })

  it("isSelectable=false sem motivo também bloqueia", () => {
    render(<Harness withReason={false} />)
    const box = screen.getByRole("checkbox", { name: "Selecionar Regra C" })
    fireEvent.click(box)
    expect(screen.getByTestId("selected")).toHaveTextContent("")
  })

  it("Shift+clique seleciona o intervalo (pulando não selecionáveis)", () => {
    const data = [...rows, { id: "d", name: "Regra D", count: 1 }]
    render(<Harness data={data} />)
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra A" }))
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra D" }), { shiftKey: true })
    expect(screen.getByTestId("selected")).toHaveTextContent("a,b,d")
  })

  it("âncora do Shift+clique não atravessa páginas: em outra página, Shift+clique vale só pela linha", () => {
    const page1 = [...rows, { id: "d", name: "Regra D", count: 1 }]
    const page2: Row[] = ["e", "f", "g", "h"].map((id) => ({ id, name: `Regra ${id.toUpperCase()}`, count: 1 }))
    const { rerender } = render(<Harness data={page1} />)
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra A" }))
    // Troca de página (servidor): mesma tabela, outras linhas.
    rerender(<Harness data={page2} />)
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra H" }), { shiftKey: true })
    // Antes: a âncora era o ÍNDICE 0 da página anterior → selecionava e,f,g,h.
    expect(screen.getByTestId("selected")).toHaveTextContent("a,h")
  })

  it("clicar no checkbox não propaga para a linha", () => {
    const onRowClick = vi.fn()
    render(
      // eslint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-static-element-interactions
      <div onClick={onRowClick}>
        <Harness />
      </div>,
    )
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar Regra A" }))
    expect(onRowClick).not.toHaveBeenCalled()
  })
})

describe("DataTable — seleção no cartão mobile", () => {
  it("checkbox é IRMÃO do cartão (que continua sendo o alvo de abrir)", () => {
    render(<Harness mobileCard />)
    const open = screen.getByTestId("open-a")
    const box = screen.getByRole("checkbox", { name: "Selecionar Regra A" })
    expect(open.contains(box)).toBe(false)
    expect(box.closest("button")).toBeNull()
    fireEvent.click(box)
    expect(screen.getByTestId("selected")).toHaveTextContent("a")
    expect(screen.queryByRole("table")).not.toBeInTheDocument()
  })
})

describe("DataTable — carga inicial vs. atualização", () => {
  let restore: () => void
  beforeEach(() => {
    restore = mockViewport(true)
  })
  afterEach(() => restore())

  it("refreshing mantém as linhas, marca aria-busy e mostra o indicador", () => {
    const { rerender } = render(<DataTable data={rows} columns={columns} rowKey="id" />)
    const firstRow = screen.getByText("Regra A").closest("tr")
    rerender(<DataTable data={rows} columns={columns} rowKey="id" refreshing />)
    expect(screen.getByRole("table")).toHaveAttribute("aria-busy", "true")
    expect(screen.getByTestId("data-table-refresh-indicator")).toBeInTheDocument()
    expect(screen.getAllByRole("status").some((s) => s.textContent === "Atualizando…")).toBe(true)
    // Mesmo nó DOM: nada desmontou (foco e rolagem preservados).
    expect(screen.getByText("Regra A").closest("tr")).toBe(firstRow)
  })

  it("loading COM dados é tratado como atualização (não troca por skeleton)", () => {
    render(<DataTable data={rows} columns={columns} rowKey="id" loading />)
    expect(screen.getByText("Regra B")).toBeInTheDocument()
    expect(screen.getByRole("table")).toHaveAttribute("aria-busy", "true")
  })

  it("loading SEM dados mostra skeleton", () => {
    const { container } = render(<DataTable data={[]} columns={columns} loading />)
    expect(container.querySelectorAll(".animate-pulse").length).toBeGreaterThan(0)
    expect(screen.queryByTestId("data-table-refresh-indicator")).not.toBeInTheDocument()
  })

  it("foco num checkbox sobrevive a uma atualização", () => {
    function Live({ refreshing }: { refreshing: boolean }) {
      const [sel, setSel] = useState<Set<string>>(new Set())
      return (
        <DataTable
          data={rows}
          columns={columns}
          rowKey="id"
          refreshing={refreshing}
          selection={{ selectedIds: sel, onChange: setSel, getRowId: (r) => r.id, getRowLabel: (r) => r.name }}
        />
      )
    }
    const { rerender } = render(<Live refreshing={false} />)
    const box = screen.getByRole("checkbox", { name: "Selecionar Regra B" })
    box.focus()
    rerender(<Live refreshing />)
    expect(box).toHaveFocus()
  })
})

describe("DataTable — cabeçalhos e colunas numéricas", () => {
  let restore: () => void
  beforeEach(() => {
    restore = mockViewport(true)
  })
  afterEach(() => restore())

  it("numeric alinha à direita com tabular-nums (célula e cabeçalho)", () => {
    render(<DataTable data={rows} columns={columns} rowKey="id" />)
    const header = screen.getByRole("columnheader", { name: "Eventos" })
    expect(header).toHaveStyle({ textAlign: "right" })
    const cell = within(screen.getByText("Regra B").closest("tr") as HTMLElement).getByText("2000")
    expect(cell).toHaveClass("tabular-nums")
    expect(cell).toHaveStyle({ textAlign: "right" })
  })

  it("todo <th> tem scope=col; ordenável tem aria-sort", () => {
    render(<DataTable data={rows} columns={columns} rowKey="id" />)
    for (const th of screen.getAllByRole("columnheader")) expect(th).toHaveAttribute("scope", "col")
    expect(screen.getByRole("columnheader", { name: /Nome/ })).toHaveAttribute("aria-sort", "none")
    fireEvent.click(screen.getByRole("button", { name: /Nome/ }))
    expect(screen.getByRole("columnheader", { name: /Nome/ })).toHaveAttribute("aria-sort", "ascending")
  })
})

describe("DataTable + useBulkSelection", () => {
  it("bulk.tableSelection encaixa direto em `selection`", () => {
    const restore = mockViewport(true)
    function Screen() {
      const bulk = useBulkSelection<Row>({ visibleItems: rows, getId: (r) => r.id })
      return (
        <>
          <DataTable data={rows} columns={columns} rowKey="id" selection={{ ...bulk.tableSelection, getRowLabel: (r) => r.name }} />
          <output data-testid="count">{bulk.selected.size}</output>
        </>
      )
    }
    try {
      render(<Screen />)
      fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar todas as linhas visíveis" }))
      expect(screen.getByTestId("count")).toHaveTextContent("3")
    } finally {
      restore()
    }
  })
})
