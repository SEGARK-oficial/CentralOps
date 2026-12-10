/**
 * Testes de MappingAuditTable
 * Cobre: render de entries, filtros por ação e username.
 * Revisão de UI/UX: erro de carga separado de vazio (com tentar de novo),
 * erro de recarga mantém as linhas, paginação no servidor com "N de M",
 * filtro de usuário com debounce.
 */

import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { MappingAuditTable } from "@/components/mappings/MappingAuditTable"
import * as auditHooks from "@/hooks/useMappingAudit"
import type { MappingAuditEntry } from "@/types"
import i18n from "@/i18n"

// Testes fazem assertions no texto literal em pt (idioma padrão do produto).
beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/hooks/useMappingAudit")
const mockedUseAudit = vi.mocked(auditHooks.useMappingAudit)

const AVAILABLE = ["create_version", "rollback", "ignore_field"]

const ENTRIES: MappingAuditEntry[] = [
  {
    id: "a1",
    mapping_definition_id: "m1",
    mapping_version_id: "v1",
    action: "create_version",
    user_id: 1,
    username: "alice",
    user_role: "engineer",
    diff: null,
    detail: "Criou versão v1",
    created_at: "2026-01-01T00:00:00Z",
  },
  {
    id: "a2",
    mapping_definition_id: "m1",
    mapping_version_id: "v2",
    action: "rollback",
    user_id: 2,
    username: "bob",
    user_role: "admin",
    diff: null,
    detail: "Rollback para v1",
    created_at: "2026-01-02T00:00:00Z",
  },
]

type AuditReturn = ReturnType<typeof auditHooks.useMappingAudit>
function auditState(overrides: Partial<AuditReturn> = {}): AuditReturn {
  return {
    entries: ENTRIES,
    total: ENTRIES.length,
    isLoading: false,
    isRefreshing: false,
    error: null,
    availableActions: AVAILABLE,
    refetch: vi.fn(),
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  mockedUseAudit.mockReturnValue(auditState())
})

describe("MappingAuditTable", () => {
  it("renderiza entradas de auditoria", () => {
    render(<MappingAuditTable mappingId="m1" />)

    // Ação traduzida (o identificador cru é só fallback).
    expect(screen.getByText("Versão criada")).toBeInTheDocument()
    expect(screen.getByText("Restauração")).toBeInTheDocument()
    expect(screen.getByText("alice")).toBeInTheDocument()
    expect(screen.getByText("bob")).toBeInTheDocument()
  })

  it("exibe papéis dos usuários", () => {
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByText("engineer")).toBeInTheDocument()
    expect(screen.getByText("admin")).toBeInTheDocument()
  })

  it("exibe detalhes (truncado)", () => {
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByText("Criou versão v1")).toBeInTheDocument()
  })

  it("filtro por username chama hook com username correto (com debounce)", async () => {
    render(<MappingAuditTable mappingId="m1" />)

    const usernameInput = screen.getByPlaceholderText("Filtrar por usuário...")
    fireEvent.change(usernameInput, { target: { value: "alice" } })

    // Uma requisição por tecla não: só depois da pausa de digitação.
    expect(mockedUseAudit).not.toHaveBeenLastCalledWith("m1", expect.objectContaining({ username: "alice" }))
    await waitFor(() =>
      expect(mockedUseAudit).toHaveBeenLastCalledWith("m1", expect.objectContaining({ username: "alice", offset: 0 })),
    )
  })

  it("exibe loading spinner quando isLoading=true", () => {
    mockedUseAudit.mockReturnValue(auditState({ entries: [], total: 0, isLoading: true }))
    render(<MappingAuditTable mappingId="m1" />)
    // O DataTable não escreve mais "Carregando dados..." ao lado do spinner:
    // o spinner já diz isso. O anúncio para leitor de tela continua, via o
    // texto sr-only dentro do role="status" (que NÃO deriva nome do conteúdo,
    // por isso a asserção é no conteúdo e não no accessible name).
    const status = screen.getByRole("status")
    expect(status).toHaveAttribute("aria-busy", "true")
    expect(status).toHaveTextContent(/carregando/i)
  })

  it("exibe notice de erro quando error está presente", () => {
    const refetch = vi.fn()
    mockedUseAudit.mockReturnValue(auditState({ entries: [], total: 0, error: new Error("Falha ao carregar"), refetch }))
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByText("Erro ao carregar auditoria")).toBeInTheDocument()
    expect(screen.getByText("Falha ao carregar")).toBeInTheDocument()
    // erro NÃO é apresentado como "nenhum registro"
    expect(screen.queryByText("Nenhum registro de auditoria encontrado")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: /tentar/i }))
    expect(refetch).toHaveBeenCalled()
  })

  it("erro de recarga mantém as linhas e oferece tentar de novo", () => {
    mockedUseAudit.mockReturnValue(auditState({ error: new Error("timeout") }))
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByText("Não foi possível atualizar a auditoria")).toBeInTheDocument()
    expect(screen.getByText("alice")).toBeInTheDocument()
  })

  it("mostra 'N de M' e pagina no servidor", async () => {
    mockedUseAudit.mockReturnValue(auditState({ total: 120 }))
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByTestId("audit-count")).toHaveTextContent("2 de 120 registros")
    fireEvent.click(screen.getByRole("button", { name: "Próxima página" }))
    await waitFor(() =>
      expect(mockedUseAudit).toHaveBeenLastCalledWith("m1", expect.objectContaining({ limit: 50, offset: 50 })),
    )
  })

  it("exibe mensagem de vazio quando sem entries", () => {
    mockedUseAudit.mockReturnValue(auditState({ entries: [], total: 0 }))
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByText("Nenhum registro de auditoria encontrado")).toBeInTheDocument()
  })

  it("monta o seletor de ação a partir do backend, não de uma lista local", () => {
    render(<MappingAuditTable mappingId="m1" />)
    fireEvent.click(screen.getByLabelText("Filtrar por ação"))
    const labels = screen.getAllByRole("option").map((o) => o.textContent?.trim())

    // Uma opção por ação servida pelo backend, mais "todas".
    expect(labels).toHaveLength(AVAILABLE.length + 1)
    expect(labels).toContain("Versão criada") // create_version, traduzido
    expect(labels).toContain("Campo ignorado") // ignore_field, traduzido

    // E nenhuma das três que o backend NUNCA grava. Como o filtro é igualdade
    // exata server-side, oferecê-las devolvia tabela vazia com HTTP 200 —
    // lido pelo operador como "não houve atividade".
    expect(labels).not.toContain("version_created")
    expect(labels).not.toContain("drift_detected")
    expect(labels).not.toContain("quarantine")
  })

  it("não quebra quando o backend não serve available_actions", () => {
    // Backend antigo (campo ausente) → só a opção "todas", sem crash.
    mockedUseAudit.mockReturnValue(auditState({ availableActions: [] }))
    render(<MappingAuditTable mappingId="m1" />)
    expect(screen.getByLabelText("Filtrar por ação")).toBeInTheDocument()
  })
})
