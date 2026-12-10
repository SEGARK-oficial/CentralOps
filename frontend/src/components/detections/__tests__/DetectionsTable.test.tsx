/**
 * DetectionsTable — layout por breakpoint, alvo do detalhe, coluna de
 * organização, status neutro com rótulo e datas com fuso (revisão de UI/UX,
 * Detecções: achados 1, 2, 5, 9, 10).
 */
import { render, screen, fireEvent, within } from "@testing-library/react"
import { DetectionsTable } from "@/components/detections/DetectionsTable"
import type { DetectionRead } from "@/types"

function makeDetection(overrides: Partial<DetectionRead> = {}): DetectionRead {
  return {
    id: 1,
    organization_id: 10,
    organization_name: "Acme Bank",
    source: "scheduled_query",
    rule_id: "rule-001",
    rule_name: "Brute Force Detectado",
    severity_id: 4,
    status: "open",
    dedup_key: "org10:rule-001:hash1",
    count: 3,
    last_seen: "2026-06-22T08:00:00Z",
    created_at: "2026-06-20T10:00:00Z",
    ...overrides,
  }
}

/** Força `useMediaQuery` a resolver "é desktop" — o mock global de
 *  matchMedia (test/setup.ts) sempre devolve `matches:false`. */
function mockDesktopViewport(): () => void {
  const original = window.matchMedia
  window.matchMedia = ((query: string) => ({
    matches: true,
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

describe("DetectionsTable — layout mobile (padrão em jsdom)", () => {
  it("cartão: nome acessível pelo título; organização, fonte e status na descrição", () => {
    const onRowClick = vi.fn()
    render(<DetectionsTable detections={[makeDetection()]} onRowClick={onRowClick} />)

    const card = screen.getByRole("button", { name: "Brute Force Detectado" })
    const describedId = card.getAttribute("aria-describedby")!
    const description = document.getElementById(describedId)!
    expect(description).toHaveTextContent("Acme Bank")
    expect(description).toHaveTextContent("Busca agendada")
    expect(description).toHaveTextContent("Aberta")

    fireEvent.click(card)
    expect(onRowClick).toHaveBeenCalledTimes(1)
  })

  it("não renderiza a tabela desktop junto (layout único)", () => {
    render(<DetectionsTable detections={[makeDetection()]} onRowClick={vi.fn()} />)
    expect(screen.queryByRole("table")).not.toBeInTheDocument()
  })
})

describe("DetectionsTable — layout desktop", () => {
  let restore: () => void
  beforeEach(() => {
    restore = mockDesktopViewport()
  })
  afterEach(() => restore())

  it("botão da regra tem nome único com a organização e abre o detalhe", () => {
    const onRowClick = vi.fn()
    render(<DetectionsTable detections={[makeDetection()]} onRowClick={onRowClick} />)

    expect(screen.getByRole("table")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Ver detalhes de Brute Force Detectado — Acme Bank (#1)" }))
    expect(onRowClick).toHaveBeenCalledTimes(1)
  })

  it("mesma regra e organização em duas linhas: nomes acessíveis distintos (id)", () => {
    render(<DetectionsTable detections={[makeDetection({ id: 1 }), makeDetection({ id: 2, dedup_key: "k2" })]} onRowClick={vi.fn()} />)
    const names = screen.getAllByRole("button", { name: /^Ver detalhes de Brute Force Detectado — Acme Bank/ }).map((b) => b.getAttribute("aria-label"))
    expect(names).toEqual(["Ver detalhes de Brute Force Detectado — Acme Bank (#1)", "Ver detalhes de Brute Force Detectado — Acme Bank (#2)"])
  })

  it("regra sem nome: alvo usa o id da regra ou 'Detecção #id', nunca '-'", () => {
    render(
      <DetectionsTable
        detections={[makeDetection({ id: 7, rule_name: null, rule_id: null })]}
        onRowClick={vi.fn()}
      />,
    )
    expect(screen.getByRole("button", { name: /Ver detalhes de Detecção #7/ })).toBeInTheDocument()
    expect(screen.queryByText("-")).not.toBeInTheDocument()
  })

  it("coluna Organização mostra o nome (achado 2)", () => {
    render(<DetectionsTable detections={[makeDetection()]} onRowClick={vi.fn()} />)
    expect(screen.getByRole("columnheader", { name: "Organização" })).toBeInTheDocument()
    const row = screen.getByTestId("detection-row-1")
    expect(within(row).getByText("Acme Bank")).toBeInTheDocument()
  })

  it("fonte inflight tem rótulo (achado 9) e status 'Encerrada' com rótulo", () => {
    render(
      <DetectionsTable
        detections={[makeDetection({ source: "inflight", severity_id: 5, status: "closed", count: 7 })]}
        onRowClick={vi.fn()}
      />,
    )
    expect(screen.getByText("Correlação em voo")).toBeInTheDocument()
    expect(screen.queryByText("inflight")).not.toBeInTheDocument()
    expect(screen.getByText("Crítica")).toBeInTheDocument()
    expect(screen.getByText("Encerrada")).toBeInTheDocument()
    expect(screen.getByText("7")).toBeInTheDocument()
  })

  it("status não usa a matiz de severidade (achado 10)", () => {
    render(<DetectionsTable detections={[makeDetection({ status: "open", severity_id: 4 })]} onRowClick={vi.fn()} />)
    const statusBadge = screen.getByText("Aberta").closest("[data-status]")!
    expect(statusBadge.className).not.toMatch(/warning|danger|success/)
  })

  it("horário sem 'Z' é lido como UTC (achado 1)", () => {
    render(
      <DetectionsTable detections={[makeDetection({ last_seen: "2026-06-22T08:00:00" })]} onRowClick={vi.fn()} />,
    )
    const time = screen.getByTestId("detection-row-1").querySelector("time")!
    expect(time.getAttribute("datetime")).toBe("2026-06-22T08:00:00.000Z")
  })

  it("seleção: checkbox por linha nomeado com regra e organização", () => {
    const onChange = vi.fn()
    render(
      <DetectionsTable
        detections={[makeDetection()]}
        onRowClick={vi.fn()}
        selection={{
          selectedIds: new Set<number>(),
          onChange,
          getRowId: (d) => d.id,
          getRowLabel: (d) => `${d.rule_name} — ${d.organization_name}`,
        }}
      />,
    )
    fireEvent.click(screen.getByRole("checkbox", { name: /Brute Force Detectado — Acme Bank/ }))
    expect(onChange).toHaveBeenCalledWith(new Set([1]))
  })
})

describe("DetectionsTable — estados", () => {
  it("skeleton na carga inicial (role=status)", () => {
    render(<DetectionsTable detections={[]} loading onRowClick={vi.fn()} />)
    expect(screen.getByRole("status")).toHaveAttribute("aria-busy", "true")
  })

  it("atualização mantém as linhas (sem skeleton)", () => {
    render(<DetectionsTable detections={[makeDetection()]} refreshing onRowClick={vi.fn()} />)
    expect(screen.getByRole("button", { name: "Brute Force Detectado" })).toBeInTheDocument()
  })
})
