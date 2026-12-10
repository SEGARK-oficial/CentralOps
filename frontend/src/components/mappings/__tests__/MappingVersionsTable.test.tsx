/**
 * Testes de MappingVersionsTable
 * Cobre: render de N versões, badge "atual" no current, rollback gating,
 *        seleção de 2 versões para comparar.
 */

import type React from "react"
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MappingVersionsTable } from "@/components/mappings/MappingVersionsTable"
import * as permissionHooks from "@/hooks/usePermission"
import * as api from "@/services/api"
import type { MappingVersion } from "@/types"
import i18n from "@/i18n"

// Testes fazem assertions no texto literal em pt (idioma padrão do produto).
beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/hooks/usePermission")
vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return { ...actual, rollbackMapping: vi.fn() }
})

const mockedUsePermission = vi.mocked(permissionHooks.usePermission)
const mockedApi = vi.mocked(api)

const V1: MappingVersion = {
  id: "v1",
  definition_id: "m1",
  version_number: 1,
  rules: { preprocess: [], rules: [{ target: "a", source: "x" }] },
  author_user_id: null,
  author_label: null,
  commit_message: "Versão inicial",
  diff_from_previous: null,
  dry_run_stats: null,
  created_at: "2026-01-01T00:00:00Z",
}

const V2: MappingVersion = {
  id: "v2",
  definition_id: "m1",
  version_number: 2,
  rules: { preprocess: [], rules: [{ target: "b", source: "y" }] },
  author_user_id: 1,
  author_label: "Ana Diretora",
  commit_message: "Segunda versão",
  diff_from_previous: null,
  dry_run_stats: null,
  created_at: "2026-01-02T00:00:00Z",
}

function renderTable(
  currentVersionId: string | null = "v2",
  extra: Partial<React.ComponentProps<typeof MappingVersionsTable>> = {},
) {
  return render(
    <MappingVersionsTable
      mappingId="m1"
      versions={[V1, V2]}
      currentVersionId={currentVersionId}
      onRefetch={vi.fn()}
      {...extra}
    />,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  mockedUsePermission.mockReturnValue(false)
})

describe("MappingVersionsTable", () => {
  it("renderiza todas as versões", () => {
    renderTable()
    expect(screen.getByText("v1")).toBeInTheDocument()
    expect(screen.getByText("v2")).toBeInTheDocument()
  })

  it("badge 'atual' aparece na versão corrente", () => {
    renderTable("v2")
    // v2 é a atual
    expect(screen.getByText("atual")).toBeInTheDocument()
  })

  it("badge 'atual' aparece em v1 quando currentVersionId=v1", () => {
    renderTable("v1")
    expect(screen.getByText("atual")).toBeInTheDocument()
  })

  it("R3-6.4: badge 'atual' não usa violeta decorativo (Badge variant=primary)", () => {
    renderTable("v2")
    const badge = screen.getByText("atual")
    // R3-6.4: violeta (`bg-primary-100`) é o estágio "normalizado" do
    // pipeline — marcar "atual" é estado de UI, não sinal de dado.
    expect(badge.className).not.toMatch(/bg-primary-100/)
    expect(badge.className).toMatch(/bg-surface-tertiary/)
  })

  it("botão rollback NÃO aparece sem permissão mapping.rollback", () => {
    mockedUsePermission.mockReturnValue(false)
    renderTable("v2")
    expect(screen.queryByTestId("rollback-v1")).not.toBeInTheDocument()
  })

  it("botão rollback aparece com permissão mapping.rollback", () => {
    mockedUsePermission.mockReturnValue(true)
    renderTable("v2")
    // v1 não é a current, então deve ter botão
    expect(screen.getByTestId("rollback-v1")).toBeInTheDocument()
    // v2 é a current — sem botão
    expect(screen.queryByTestId("rollback-v2")).not.toBeInTheDocument()
  })

  it("clique em rollback abre ConfirmDialog", () => {
    mockedUsePermission.mockReturnValue(true)
    renderTable("v2")

    fireEvent.click(screen.getByTestId("rollback-v1"))

    // O título do dialog deve aparecer
    expect(screen.getByText("Restaurar a v1?")).toBeInTheDocument()
  })

  it("rollback com commit message curto exibe erro de validação", async () => {
    mockedUsePermission.mockReturnValue(true)
    renderTable("v2")

    fireEvent.click(screen.getByTestId("rollback-v1"))

    // Preenche com mensagem curta
    const textarea = screen.getByPlaceholderText(/Motivo da restauração/)
    fireEvent.change(textarea, { target: { value: "curto" } })

    // Clica no botão de confirmação
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))

    await waitFor(() => {
      expect(screen.getByText(/pelo menos 10 caracteres/)).toBeInTheDocument()
    })
    expect(mockedApi.rollbackMapping).not.toHaveBeenCalled()
  })

  it("rollback com commit válido chama rollbackMapping", async () => {
    mockedUsePermission.mockReturnValue(true)
    // `V2` real (não `{} as any`) — o teste só verifica a CHAMADA, mas o
    // mock precisa devolver um `MappingVersion` de verdade pro tipo do
    // retorno de `rollbackMapping` ficar são.
    mockedApi.rollbackMapping.mockResolvedValue(V2)
    renderTable("v2")

    fireEvent.click(screen.getByTestId("rollback-v1"))

    const textarea = screen.getByPlaceholderText(/Motivo da restauração/)
    fireEvent.change(textarea, { target: { value: "Rollback para versão anterior estável" } })

    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))

    await waitFor(() => {
      expect(mockedApi.rollbackMapping).toHaveBeenCalledWith("m1", {
        version_id: "v1",
        commit_message: "Rollback para versão anterior estável",
      })
    })
  })

  it("mensagem de commit exibida na coluna Mensagem", () => {
    renderTable()
    expect(screen.getByText("Versão inicial")).toBeInTheDocument()
    expect(screen.getByText("Segunda versão")).toBeInTheDocument()
  })

  it("coluna Autor mostra o rótulo humano, nunca o id numérico", () => {
    renderTable()
    expect(screen.getByText("Ana Diretora")).toBeInTheDocument()
    // author_user_id=1 não pode vazar como texto da coluna.
    expect(screen.queryByText("1")).not.toBeInTheDocument()
  })

  it("coluna Autor cai no fallback quando não há autor resolvido", () => {
    // author_label null = versão de seed, ou usuário deletado.
    renderTable()
    expect(screen.getByText("Sistema")).toBeInTheDocument()
  })

  it("seleção de 2 versões mostra botão 'Comparar selecionadas'", () => {
    renderTable("v2")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar versão 1" }))
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar versão 2" }))
    expect(screen.getByText("Comparar selecionadas")).toBeInTheDocument()
  })
})

describe("MappingVersionsTable — diff e restauração (revisão de UI/UX)", () => {
  it("comparar selecionadas sempre mostra antiga → nova, mesmo selecionando de trás pra frente", () => {
    renderTable("v2")
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar versão 2" }))
    fireEvent.click(screen.getByRole("checkbox", { name: "Selecionar versão 1" }))
    fireEvent.click(screen.getByTestId("compare-selected"))
    const modal = screen.getByTestId("diff-modal")
    expect(screen.getByText(/v1 → v2/)).toBeInTheDocument()
    // regra 'b' entrou na v2, 'a' saiu
    expect(within(modal).getByText("Adicionadas")).toBeInTheDocument()
    expect(within(modal).getByText("Removidas")).toBeInTheDocument()
  })

  it("comparar com a atual destaca o campo que mudou", () => {
    const V1b: MappingVersion = { ...V1, rules: { preprocess: [], rules: [{ target: "b", source: "old" }] } }
    render(<MappingVersionsTable mappingId="m1" versions={[V1b, V2]} currentVersionId="v2" onRefetch={vi.fn()} />)
    fireEvent.click(screen.getByTestId("compare-v1"))
    expect(screen.getByTestId("diff-modified-rule")).toBeInTheDocument()
    expect(screen.getByTestId("diff-field-source")).toHaveTextContent("old")
    expect(screen.getByTestId("diff-field-source")).toHaveTextContent("y")
  })

  it("diff inclui mudança só no pré-processamento", () => {
    const V1p: MappingVersion = { ...V1, rules: { preprocess: [{ op: "json_parse", source: "r", target: "_p", tolerant: true }], rules: V2.rules.rules } }
    render(<MappingVersionsTable mappingId="m1" versions={[V1p, V2]} currentVersionId="v2" onRefetch={vi.fn()} />)
    fireEvent.click(screen.getByTestId("compare-v1"))
    expect(screen.getByTestId("diff-preprocess")).toBeInTheDocument()
  })

  it("rascunho aberto: a confirmação abre direto e avisa que o rascunho será descartado; cancelar não descarta", () => {
    mockedUsePermission.mockReturnValue(true)
    const onRollbackSuccess = vi.fn()
    renderTable("v2", { hasUnsavedDraft: true, onRollbackSuccess })
    fireEvent.click(screen.getByTestId("rollback-v1"))
    expect(screen.getByText("Restaurar a v1?")).toBeInTheDocument()
    expect(screen.getByTestId("rollback-discards-draft")).toHaveTextContent(/descarta esse rascunho/)
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    expect(screen.queryByText("Restaurar a v1?")).not.toBeInTheDocument()
    expect(onRollbackSuccess).not.toHaveBeenCalled()
  })

  it("sem rascunho a confirmação não fala em descarte", () => {
    mockedUsePermission.mockReturnValue(true)
    renderTable("v2")
    fireEvent.click(screen.getByTestId("rollback-v1"))
    expect(screen.queryByTestId("rollback-discards-draft")).not.toBeInTheDocument()
  })

  it("rascunho só é descartado DEPOIS que a restauração dá certo (falha mantém)", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockedApi.rollbackMapping.mockRejectedValueOnce(new Error("sem permissão"))
    mockedApi.rollbackMapping.mockResolvedValueOnce({ ...V1, id: "v3", version_number: 3 })
    const onRollbackSuccess = vi.fn()
    renderTable("v2", { hasUnsavedDraft: true, onRollbackSuccess })
    fireEvent.click(screen.getByTestId("rollback-v1"))
    fireEvent.change(screen.getByPlaceholderText(/Motivo da restauração/), {
      target: { value: "Volta para a versão estável" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByText("sem permissão")).toBeInTheDocument())
    expect(onRollbackSuccess).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByTestId("rollback-success")).toBeInTheDocument())
    expect(onRollbackSuccess).toHaveBeenCalledTimes(1)
  })

  it("confirmação de sucesso sobrevive ao refetch (nova lista de versões)", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockedApi.rollbackMapping.mockResolvedValue({ ...V1, id: "v3", version_number: 3 })
    const onRefetch = vi.fn()
    const { rerender } = renderTable("v2", { onRefetch })
    fireEvent.click(screen.getByTestId("rollback-v1"))
    fireEvent.change(screen.getByPlaceholderText(/Motivo da restauração/), {
      target: { value: "Volta para a versão estável" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByTestId("rollback-success")).toHaveTextContent("v1 restaurada"))
    expect(onRefetch).toHaveBeenCalled()
    const V3: MappingVersion = { ...V1, id: "v3", version_number: 3, commit_message: "Volta para a versão estável" }
    rerender(<MappingVersionsTable mappingId="m1" versions={[V1, V2, V3]} currentVersionId="v3" onRefetch={onRefetch} />)
    expect(screen.getByTestId("rollback-success")).toBeInTheDocument()
  })

  it("erro na restauração aparece dentro da confirmação e a mantém aberta", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockedApi.rollbackMapping.mockRejectedValue(new Error("sem permissão"))
    renderTable("v2")
    fireEvent.click(screen.getByTestId("rollback-v1"))
    fireEvent.change(screen.getByPlaceholderText(/Motivo da restauração/), {
      target: { value: "Volta para a versão estável" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByText("sem permissão")).toBeInTheDocument())
    expect(screen.getByText("Restaurar a v1?")).toBeInTheDocument()
  })
})
