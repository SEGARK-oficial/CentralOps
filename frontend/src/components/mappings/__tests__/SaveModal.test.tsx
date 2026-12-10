/**
 * Testes de SaveModal
 * Cobre: submit bloqueado sem commit, < 10 chars, diff renderizado,
 *        on success chama callbacks, on error mostra notice.
 * Revisão de UI/UX: base_version_id, 409 com caminho de recuperação, salvar
 * mapping sem versão, escopo global, bloqueio por campo inválido, estatística
 * sobre N amostras (não "% das amostras" com n=1), erro de DSL → abrir regra.
 */

import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { SaveModal } from "@/components/mappings/SaveModal"
import * as api from "@/services/api"
import { ApiRequestError } from "@/services/api"
import type { MappingPayload, MappingRule, MappingVersion } from "@/types"
import i18n from "@/i18n"

// Testes fazem assertions no texto literal em pt (idioma padrão do produto).
beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return { ...actual, createMappingVersion: vi.fn(), postMappingDryRun: vi.fn() }
})

const mockedApi = vi.mocked(api)

const RULES_A: MappingRule[] = [
  { target: "event.action", source: "action" },
  { target: "event.user", source: "user" },
]
const RULES_B: MappingRule[] = [
  { target: "event.action", source: "action_new" },
  { target: "event.user", source: "user" },
  { target: "event.host", source: "host" },
]
const PAYLOAD_B: MappingPayload = { preprocess: [], rules: RULES_B }

// Fixture mínima real (não `{} as any`) — só pra satisfazer o tipo de
// retorno de `createMappingVersion`; o teste não observa o conteúdo.
const CREATED_VERSION: MappingVersion = {
  id: "v2",
  definition_id: "m1",
  version_number: 2,
  rules: PAYLOAD_B,
  author_user_id: null,
  author_label: null,
  commit_message: "Atualização de campos do evento",
  diff_from_previous: null,
  dry_run_stats: null,
  created_at: "2026-01-01T00:00:00Z",
}

function renderModal(overrides: Partial<Parameters<typeof SaveModal>[0]> = {}) {
  const defaults = {
    open: true,
    onClose: vi.fn(),
    mappingId: "m1",
    currentPayload: { preprocess: [], rules: RULES_A } as MappingPayload | null,
    draftPayload: PAYLOAD_B,
    currentVersionNumber: 1 as number | null,
    baseVersionId: "v1" as string | null,
    onSuccess: vi.fn(),
    ...overrides,
  }
  return { ...render(<SaveModal {...defaults} />), props: defaults }
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe("SaveModal", () => {
  it("renderiza o modal quando open=true", () => {
    renderModal()
    expect(screen.getByTestId("save-modal")).toBeInTheDocument()
  })

  it("não renderiza quando open=false", () => {
    renderModal({ open: false })
    expect(screen.queryByTestId("save-modal")).not.toBeInTheDocument()
  })

  it("exibe resumo do diff com adicionadas e modificadas", () => {
    renderModal()
    // 1 adicionada (event.host), 1 modificada (event.action)
    expect(screen.getByText(/\+1 adicionada/)).toBeInTheDocument()
    expect(screen.getByText(/~1 modificada/)).toBeInTheDocument()
  })

  it("submit bloqueado sem commit message — exibe erro de validação", async () => {
    renderModal()
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => {
      expect(screen.getByText("A mensagem do commit é obrigatória.")).toBeInTheDocument()
    })
    expect(mockedApi.createMappingVersion).not.toHaveBeenCalled()
  })

  it("submit bloqueado com commit < 10 chars — exibe erro de tamanho", async () => {
    renderModal()
    const input = screen.getByTestId("commit-message-input")
    fireEvent.change(input, { target: { value: "curto" } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => {
      expect(screen.getByText(/pelo menos 10 caracteres/)).toBeInTheDocument()
    })
    expect(mockedApi.createMappingVersion).not.toHaveBeenCalled()
  })

  it("chama createMappingVersion e onSuccess com commit válido", async () => {
    const onSuccess = vi.fn()
    mockedApi.createMappingVersion.mockResolvedValue(CREATED_VERSION)

    renderModal({ onSuccess })

    const input = screen.getByTestId("commit-message-input")
    fireEvent.change(input, { target: { value: "Atualização de campos do evento" } })
    fireEvent.click(screen.getByTestId("confirm-save"))

    await waitFor(() => {
      expect(mockedApi.createMappingVersion).toHaveBeenCalledWith("m1", {
        rules: PAYLOAD_B,
        commit_message: "Atualização de campos do evento",
        base_version_id: "v1",
      })
    })
    expect(onSuccess).toHaveBeenCalledWith(CREATED_VERSION)
  })

  it("exibe Notice de erro quando backend retorna erro", async () => {
    mockedApi.createMappingVersion.mockRejectedValue(new Error("Erro interno do servidor"))

    renderModal()

    const input = screen.getByTestId("commit-message-input")
    fireEvent.change(input, { target: { value: "Commit message válida aqui" } })
    fireEvent.click(screen.getByTestId("confirm-save"))

    await waitFor(() => {
      expect(screen.getByText("Erro ao salvar")).toBeInTheDocument()
      expect(screen.getByText("Erro interno do servidor")).toBeInTheDocument()
    })
  })

  it("exibe Notice 'Sem alterações' quando o rascunho é igual à versão atual", () => {
    renderModal({ currentPayload: { preprocess: [], rules: RULES_A }, draftPayload: { preprocess: [], rules: RULES_A } })
    expect(screen.getByText("Nenhuma alteração em relação à versão atual.")).toBeInTheDocument()
  })

  it("alteração só no pré-processamento aparece no resumo", () => {
    renderModal({
      currentPayload: { preprocess: [], rules: RULES_A },
      draftPayload: { preprocess: [{ op: "json_parse", source: "raw", target: "_p", tolerant: true }], rules: RULES_A },
    })
    expect(screen.getByTestId("save-diff-summary")).toHaveTextContent(/pré-processamento/i)
  })
})

describe("SaveModal — escopo, sem versão e conflito", () => {
  const VALID = "Commit message válida aqui"

  it("avisa que a versão passa a valer para todas as organizações imediatamente", () => {
    renderModal()
    expect(screen.getByTestId("save-scope")).toHaveTextContent(
      "Passa a normalizar eventos de todas as organizações imediatamente",
    )
  })

  it("mapping SEM versão: salva com base_version_id nulo e compara contra vazio", async () => {
    mockedApi.createMappingVersion.mockResolvedValue({ ...CREATED_VERSION, version_number: 1 })
    renderModal({ currentPayload: null, currentVersionNumber: null, baseVersionId: null })
    expect(screen.getByText(/\+3 adicionadas/)).toBeInTheDocument()
    fireEvent.change(screen.getByTestId("commit-message-input"), { target: { value: VALID } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() =>
      expect(mockedApi.createMappingVersion).toHaveBeenCalledWith("m1", expect.objectContaining({ base_version_id: null })),
    )
  })

  it("409 mapping.stale_base: mantém o rascunho, bloqueia e oferece recarregar + diff", async () => {
    mockedApi.createMappingVersion.mockRejectedValue(
      new ApiRequestError("stale", 409, "mapping.stale_base"),
    )
    const onReloadCurrent = vi.fn().mockResolvedValue(undefined)
    const onSuccess = vi.fn()
    renderModal({ onReloadCurrent, onSuccess })
    fireEvent.change(screen.getByTestId("commit-message-input"), { target: { value: VALID } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => expect(screen.getByTestId("save-conflict")).toBeInTheDocument())
    expect(onSuccess).not.toHaveBeenCalled()
    expect(screen.getByTestId("confirm-save")).toBeDisabled()
    expect(screen.getByTestId("commit-message-input")).toHaveValue(VALID)
    fireEvent.click(screen.getByTestId("save-conflict-reload"))
    await waitFor(() => expect(screen.getByTestId("save-conflict-reloaded")).toBeInTheDocument())
    expect(onReloadCurrent).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId("confirm-save")).not.toBeDisabled()
  })

  it("409: recarga que FALHA não declara sucesso — conflito fica, erro aparece e dá para tentar de novo", async () => {
    mockedApi.createMappingVersion.mockRejectedValue(new ApiRequestError("stale", 409, "mapping.stale_base"))
    const onReloadCurrent = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, message: "rede caiu" })
      .mockResolvedValueOnce({ ok: true })
    renderModal({ onReloadCurrent })
    fireEvent.change(screen.getByTestId("commit-message-input"), { target: { value: VALID } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => expect(screen.getByTestId("save-conflict")).toBeInTheDocument())

    fireEvent.click(screen.getByTestId("save-conflict-reload"))
    await waitFor(() => expect(screen.getByTestId("save-conflict-reload-error")).toHaveTextContent("rede caiu"))
    // Nada de "recarregada" nem diff: salvar continua bloqueado (daria 409 de novo).
    expect(screen.queryByTestId("save-conflict-reloaded")).not.toBeInTheDocument()
    expect(screen.getByTestId("save-conflict")).toBeInTheDocument()
    expect(screen.getByTestId("confirm-save")).toBeDisabled()
    expect(screen.getByTestId("save-conflict-reload")).toHaveTextContent("Tentar recarregar de novo")

    fireEvent.click(screen.getByTestId("save-conflict-reload"))
    await waitFor(() => expect(screen.getByTestId("save-conflict-reloaded")).toBeInTheDocument())
    expect(onReloadCurrent).toHaveBeenCalledTimes(2)
    expect(screen.queryByTestId("save-conflict")).not.toBeInTheDocument()
    expect(screen.getByTestId("confirm-save")).not.toBeDisabled()
  })

  it("409: recarga que LANÇA também mantém o conflito com erro", async () => {
    mockedApi.createMappingVersion.mockRejectedValue(new ApiRequestError("stale", 409, "mapping.stale_base"))
    const onReloadCurrent = vi.fn().mockRejectedValue(new Error("boom"))
    renderModal({ onReloadCurrent })
    fireEvent.change(screen.getByTestId("commit-message-input"), { target: { value: VALID } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => expect(screen.getByTestId("save-conflict")).toBeInTheDocument())
    fireEvent.click(screen.getByTestId("save-conflict-reload"))
    await waitFor(() => expect(screen.getByTestId("save-conflict-reload-error")).toHaveTextContent("boom"))
    expect(screen.queryByTestId("save-conflict-reloaded")).not.toBeInTheDocument()
    expect(screen.getByTestId("confirm-save")).toBeDisabled()
  })

  it("erro de DSL apontando rules[i] oferece abrir a regra culpada", async () => {
    mockedApi.createMappingVersion.mockRejectedValue(
      new ApiRequestError("rules[2].target: obrigatório", 400, "mapping.invalid_dsl"),
    )
    const onInvalidRule = vi.fn()
    renderModal({ onInvalidRule })
    fireEvent.change(screen.getByTestId("commit-message-input"), { target: { value: VALID } })
    fireEvent.click(screen.getByTestId("confirm-save"))
    await waitFor(() => expect(screen.getByRole("button", { name: "Abrir regra 3" })).toBeInTheDocument())
    fireEvent.click(screen.getByRole("button", { name: "Abrir regra 3" }))
    expect(onInvalidRule).toHaveBeenCalledWith(2)
  })

  it("campos inválidos no rascunho bloqueiam o salvar e são listados", () => {
    renderModal({ blockingErrors: [{ label: "value_map de event.sev", message: "JSON inválido" }] })
    expect(screen.getByTestId("save-blocked")).toHaveTextContent("value_map de event.sev")
    expect(screen.getByTestId("confirm-save")).toBeDisabled()
  })
})

describe("SaveModal — estatística sobre N amostras", () => {
  const COORDS = { vendor: "wazuh", eventType: "authentication", organizationId: 3 }

  it("simula nas amostras recentes (limit 100) e mostra contagem real", async () => {
    mockedApi.postMappingDryRun.mockResolvedValue({
      sample_size: 40,
      ok_count: 10,
      fail_count: 30,
      rule_failures: [],
      output_examples: [],
      default_hit_warnings: [],
    })
    renderModal(COORDS)
    await waitFor(() => expect(screen.getByTestId("save-sample-stat")).toHaveTextContent("40 amostras recentes"))
    expect(mockedApi.postMappingDryRun).toHaveBeenCalledWith(
      expect.objectContaining({ limit: 100, vendor: "wazuh", event_type: "authentication", organization_id: 3 }),
      expect.anything(),
    )
    expect(screen.getByTestId("save-high-fail")).toBeInTheDocument()
  })

  it("NÃO alerta alto índice quando a maioria normaliza", async () => {
    mockedApi.postMappingDryRun.mockResolvedValue({
      sample_size: 10,
      ok_count: 8,
      fail_count: 2,
      rule_failures: [],
      output_examples: [],
      default_hit_warnings: [],
    })
    renderModal(COORDS)
    await waitFor(() => expect(screen.getByTestId("save-sample-stat")).toHaveTextContent("10 amostras recentes"))
    expect(screen.queryByTestId("save-high-fail")).not.toBeInTheDocument()
  })

  it("sem organização escolhida (admin global) não simula e explica", () => {
    renderModal({ ...COORDS, canSimulate: false })
    expect(mockedApi.postMappingDryRun).not.toHaveBeenCalled()
    expect(screen.getByTestId("save-sample-stat")).toHaveTextContent(/Escolha uma organização/)
  })
})
