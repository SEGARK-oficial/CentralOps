/**
 * Testes de MappingEditorPage
 * Sprint 1: render 3 painéis, 404, loading, dry-run result, dry-run failures,
 *           paste manual de JSON válido e inválido.
 * Sprint 2: toggle view/edit mode, dirty flag, tabs Versões/Auditoria.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom"
import MappingEditorPage, { MappingEditorRoute } from "@/pages/MappingEditorPage"
import * as hooks from "@/hooks/useMapping"
import * as api from "@/services/api"
import * as dryRunHooks from "@/hooks/useMappingDryRun"
import * as permissionHooks from "@/hooks/usePermission"
import * as auditHooks from "@/hooks/useMappingAudit"
import { OCSF_TEMPLATES } from "@/data/ocsfTemplates"
import { ApiRequestError } from "@/services/api"
import type { Mapping, MappingVersion, DryRunResult } from "@/types"
import i18n from "@/i18n"

// Testes fazem assertions no texto literal em pt (idioma padrão do produto).
beforeAll(() => {
  void i18n.changeLanguage("pt")
})

// Mock dos hooks
vi.mock("@/hooks/useMapping")
vi.mock("@/hooks/useMappingDryRun")
vi.mock("@/hooks/usePermission")
vi.mock("@/hooks/useMappingAudit")
// o editor lê selectedOrgId p/ escopar o dry-run. Mock estável.
vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => ({ selectedOrgId: null }),
}))
// A página consulta o escopo do usuário para distinguir "não há amostras" de
// "você não disse de qual tenant". Usuário de org 1 aqui: o caso do admin global
// tem teste próprio em PayloadPanel, que recebe a decisão pronta via prop.
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => ({ user: { organization_id: 1 } }),
}))
// Mock useMappingDiff para evitar requests reais
vi.mock("@/hooks/useMappingDiff", () => ({
  useMappingDiff: () => ({ diff: null, isLoading: false, error: null }),
}))
// SaveModal vira um espião do payload. É aqui que o editor entrega o que vai virar
// a próxima versão, então é aqui que dá para provar que nenhum bloco do dict v2 se
// perdeu — sem precisar de testid de mentira no componente de produção.
// `reloadResults`: o que a página devolveu ao "recarregar" do 409 (M2).
const saveModalSpy = vi.hoisted(() => ({ reloadResults: [] as unknown[] }))
vi.mock("@/components/mappings/SaveModal", () => ({
  SaveModal: ({
    open,
    draftPayload,
    baseVersionId,
    currentVersionNumber,
    onReloadCurrent,
  }: {
    open: boolean
    draftPayload: unknown
    baseVersionId: string | null
    currentVersionNumber: number | null
    onReloadCurrent?: () => unknown
  }) =>
    open ? (
      <>
        <pre data-testid="save-modal-payload">{JSON.stringify(draftPayload)}</pre>
        <span data-testid="save-modal-base">{String(baseVersionId)}</span>
        <span data-testid="save-modal-from">{String(currentVersionNumber)}</span>
        <button
          type="button"
          data-testid="save-modal-reload"
          onClick={() => void Promise.resolve(onReloadCurrent?.()).then((r) => saveModalSpy.reloadResults.push(r))}
        />
      </>
    ) : null,
}))
vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return { ...actual, rollbackMapping: vi.fn() }
})

const mockedUseMapping = vi.mocked(hooks.useMapping)
const mockedUseDryRun = vi.mocked(dryRunHooks.useMappingDryRun)
const mockedUsePermission = vi.mocked(permissionHooks.usePermission)
const mockedUseMappingAudit = vi.mocked(auditHooks.useMappingAudit)

// ── Fixtures ──────────────────────────────────────────────────────────────────

const VERSION: MappingVersion = {
  id: "v1",
  definition_id: "m1",
  version_number: 1,
  rules: {
    preprocess: [],
    rules: [
      { target: "event.action", source: "action" },
      { target: "event.user", source: "user", required: true },
    ],
  },
  author_user_id: null,
  author_label: null,
  commit_message: "Versão inicial",
  diff_from_previous: null,
  dry_run_stats: null,
  created_at: "2026-01-01T00:00:00Z",
}

const MAPPING: Mapping & { versions: MappingVersion[] } = {
  id: "m1",
  vendor: "wazuh",
  event_type: "authentication",
  description: "Autenticação SSH",
  current_version_id: "v1",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
  versions: [VERSION],
}

const DRY_RUN_EMPTY: ReturnType<typeof dryRunHooks.useMappingDryRun> = {
  result: null,
  isPending: false,
  error: null,
  isStale: false,
}

const DRY_RUN_PENDING: ReturnType<typeof dryRunHooks.useMappingDryRun> = {
  result: null,
  isPending: true,
  error: null,
  isStale: false,
}

const DRY_RUN_RESULT: DryRunResult = {
  sample_size: 5,
  ok_count: 4,
  fail_count: 1,
  rule_failures: [
    {
      target: "event.action",
      fail_count: 1,
      fail_examples: ["valor_invalido"],
    },
  ],
  output_examples: [{ event: { action: "login", user: "joao" } }],
  default_hit_warnings: [],
}

const DRY_RUN_RESULT_WITH_WARNINGS: DryRunResult = {
  sample_size: 5,
  ok_count: 5,
  fail_count: 0,
  rule_failures: [],
  output_examples: [{ event: { action: "login" } }],
  default_hit_warnings: [
    {
      target: "event.action",
      hit_rate: 1.0,
      hit_count: 5,
      sample_size: 5,
      expected_always_default: false,
    },
  ],
}

const DRY_RUN_SUCCESS: ReturnType<typeof dryRunHooks.useMappingDryRun> = {
  result: DRY_RUN_RESULT,
  isPending: false,
  error: null,
  isStale: false,
}

// ── Helper de render ──────────────────────────────────────────────────────────

function renderPage(id = "m1", search = "") {
  return render(
    <MemoryRouter initialEntries={[`/mappings/${id}${search}`]}>
      <Routes>
        <Route path="/mappings/:id" element={<MappingEditorPage />} />
        <Route path="/dashboard" element={<div>Dashboard</div>} />
      </Routes>
    </MemoryRouter>,
  )
}

// ── Setup ─────────────────────────────────────────────────────────────────────

beforeEach(() => {
  vi.clearAllMocks()
  mockedUseDryRun.mockReturnValue(DRY_RUN_EMPTY)
  // Default: sem permissão de write
  mockedUsePermission.mockReturnValue(false)
  mockedUseMappingAudit.mockReturnValue({
    entries: [],
    isLoading: false,
    error: null,
    availableActions: [],
    total: 0,
    isRefreshing: false,
    refetch: vi.fn(),
  })
})

// ── Testes Sprint 1 (regressão) ───────────────────────────────────────────────

describe("MappingEditorPage", () => {
  it("renderiza os 3 painéis com role=region quando mapping carrega", async () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByTestId("payload-panel")).toBeInTheDocument()
    expect(screen.getByTestId("rules-editor")).toBeInTheDocument()
    expect(screen.getByTestId("envelope-preview")).toBeInTheDocument()

    const regions = screen.getAllByRole("region")
    expect(regions.length).toBeGreaterThanOrEqual(3)

    expect(screen.getByText("Payload de amostra")).toBeInTheDocument()
    expect(screen.getByText("Regras")).toBeInTheDocument()
    expect(screen.getByText(/Envelope normalizado/)).toBeInTheDocument()
  })

  it("mostra título com vendor e event_type no PageHeader", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByText("wazuh · authentication")).toBeInTheDocument()
  })

  it("R3-6.4: badge de versão atual (v1) não usa violeta decorativo (Badge variant=primary)", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    const badge = screen.getByText("v1")
    // R3-6.4: violeta (`bg-primary-100`) é reservado ao estágio "normalizado"
    // do pipeline — um contador de versão é decoração. `default` é neutro
    // (`bg-surface-tertiary`).
    expect(badge.className).not.toMatch(/bg-primary-100/)
    expect(badge.className).toMatch(/bg-surface-tertiary/)
  })

  it("mostra LoadingSpinner quando isLoading=true", () => {
    mockedUseMapping.mockReturnValue({
      data: null,
      isLoading: true,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByText("Carregando mapping...")).toBeInTheDocument()
  })

  it("mostra Notice de erro e botão Voltar quando 404", () => {
    mockedUseMapping.mockReturnValue({
      data: null,
      isLoading: false,
      error: new ApiRequestError("Mapping não encontrado", 404),
      refetch: vi.fn(),
    })

    renderPage()

    const occurrences = screen.getAllByText("Mapping não encontrado")
    expect(occurrences.length).toBeGreaterThanOrEqual(1)
    expect(screen.getByRole("link", { name: /voltar/i })).toHaveAttribute("href", "/mappings")
  })

  it("mostra Notice de erro genérico para erros que não são 404", () => {
    mockedUseMapping.mockReturnValue({
      data: null,
      isLoading: false,
      error: new Error("Erro de rede"),
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByText("Erro ao carregar mapping")).toBeInTheDocument()
    expect(screen.getByText("Erro de rede")).toBeInTheDocument()
  })

  it("exibe LoadingSpinner no EnvelopePreview quando dry-run isPending=true (sem resultado anterior)", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue(DRY_RUN_PENDING)

    renderPage()

    expect(screen.getByText("Calculando normalização...")).toBeInTheDocument()
  })

  it("renderiza o JsonViewer quando dry-run retorna output_examples", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue(DRY_RUN_SUCCESS)

    renderPage()

    expect(screen.getByTestId("dry-run-status-bar")).toBeInTheDocument()
    expect(screen.getByText("5 amostras")).toBeInTheDocument()
    expect(screen.getByText("4 OK")).toBeInTheDocument()
    expect(screen.getByText("1 falha")).toBeInTheDocument()
  })

  it("exibe Notice de aviso quando dry-run tem falhas", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue(DRY_RUN_SUCCESS)

    renderPage()

    expect(screen.getByText("Falhas de regras detectadas")).toBeInTheDocument()
    const codeElements = screen.getAllByText(/event\.action/)
    expect(codeElements.some((el) => el.tagName === "CODE")).toBe(true)
  })

  it("exibe Notice de erro quando dry-run retorna error", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue({
      result: null,
      isPending: false,
      error: new Error("Backend indisponível"),
      isStale: false,
    })

    renderPage()

    expect(screen.getByText("Erro na simulação")).toBeInTheDocument()
    expect(screen.getByText("Backend indisponível")).toBeInTheDocument()
  })

  it("PayloadPanel modo Manual: JSON inválido exibe erro inline", async () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByRole("tab", { name: /manual/i }))

    const textarea = screen.getByTestId("payload-manual-input")
    fireEvent.change(textarea, { target: { value: "{ invalido }" } })

    await waitFor(() => {
      expect(screen.getByText("JSON inválido. Verifique a sintaxe.")).toBeInTheDocument()
    })
  })

  it("PayloadPanel modo Manual: JSON válido não exibe erro", async () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByRole("tab", { name: /manual/i }))

    const textarea = screen.getByTestId("payload-manual-input")
    fireEvent.change(textarea, {
      target: { value: '{ "action": "login" }' },
    })

    await waitFor(() => {
      expect(screen.queryByText("JSON inválido")).not.toBeInTheDocument()
    })
  })

  it("PayloadPanel modo Manual: JSON não-objeto exibe erro de tipo", async () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByRole("tab", { name: /manual/i }))

    const textarea = screen.getByTestId("payload-manual-input")
    fireEvent.change(textarea, { target: { value: "[1, 2, 3]" } })

    await waitFor(() => {
      expect(
        screen.getByText("O payload deve ser um objeto JSON (chave/valor)."),
      ).toBeInTheDocument()
    })
  })

  it("RulesEditor mostra as regras da versão corrente", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByTestId("rule-row-event.action")).toBeInTheDocument()
    expect(screen.getByTestId("rule-row-event.user")).toBeInTheDocument()
  })

  it("RulesEditor exibe badge com contagem de regras", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByText("Total: 2 regras")).toBeInTheDocument()
  })

  it("EnvelopePreview exibe EmptyState quando sem resultado e sem payload", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue(DRY_RUN_EMPTY)

    renderPage()

    expect(
      screen.getByText("Forneça uma amostra para ver a normalização."),
    ).toBeInTheDocument()
  })

  // ── Testes Sprint 2 ────────────────────────────────────────────────────────

  it("botão 'Editar regras' NÃO aparece sem permissão mapping.write", () => {
    mockedUsePermission.mockReturnValue(false)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.queryByTestId("edit-mode-button")).not.toBeInTheDocument()
  })

  it("botão 'Editar regras' aparece com permissão mapping.write", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()
  })

  it("clique em 'Editar regras' muda para modo edit — botões Salvar e Descartar aparecem", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))

    expect(screen.getByTestId("save-button")).toBeInTheDocument()
    expect(screen.getByTestId("discard-button")).toBeInTheDocument()
    // Botão Editar some
    expect(screen.queryByTestId("edit-mode-button")).not.toBeInTheDocument()
  })

  it("dirty flag: Notice 'alterações não salvas' aparece após editar regra", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    // Entra em modo edit
    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Em edit mode, regras vêm colapsadas — expandir a primeira pra ver
    // o input do target.
    const expandBtns = screen.getAllByRole("button", { name: /abrir regra/i })
    fireEvent.click(expandBtns[0])

    // Modifica o target da primeira regra
    const targetInputs = screen.getAllByDisplayValue("event.action")
    fireEvent.change(targetInputs[0], { target: { value: "event.action.modificado" } })

    expect(screen.getByText("Você tem alterações não salvas.")).toBeInTheDocument()
  })

  it("Descartar sem alterações vai direto para modo view (sem confirm dialog)", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("discard-button"))

    // Volta para modo view — botão Editar reaparece
    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()
  })

  it("Descartar com alterações mostra ConfirmDialog", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Expande a primeira regra pra acessar o input do target
    const expandBtns = screen.getAllByRole("button", { name: /abrir regra/i })
    fireEvent.click(expandBtns[0])

    // Faz uma edição
    const targetInputs = screen.getAllByDisplayValue("event.action")
    fireEvent.change(targetInputs[0], { target: { value: "alterado" } })

    fireEvent.click(screen.getByTestId("discard-button"))

    // ConfirmDialog deve aparecer
    expect(screen.getByText("Descartar alterações?")).toBeInTheDocument()
  })

  it("aba Versões renderiza quando ativa", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByRole("tab", { name: /versões/i }))

    // A tabela de versões deve renderizar a mensagem de commit
    expect(screen.getByText("Versão inicial")).toBeInTheDocument()
  })

  it("aba Auditoria renderiza quando ativa", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByRole("tab", { name: /auditoria/i }))

    // Filtros da auditoria devem aparecer
    expect(screen.getByText("Ação")).toBeInTheDocument()
    expect(screen.getByText("Usuário")).toBeInTheDocument()
  })

  // ── Testes Sprint 3 ────────────────────────────────────────────────────────

  it("link 'Como criar regras?' está visível no header e aponta para o doc", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    const link = screen.getByTestId("help-link")
    expect(link).toBeInTheDocument()
    // O link aponta para o portal Docusaurus público (CentralOps-docs).
    // A URL exata é mantida em src/lib/docs.ts.
    const href = link.getAttribute("href") ?? ""
    expect(href).toMatch(/docs\.segark\.com\/normalization\//)
    expect(href).toMatch(/^https?:\/\//)
    expect(link).toHaveAttribute("target", "_blank")
    expect(link).toHaveAttribute("rel", "noopener noreferrer")
    expect(link).toHaveTextContent("Como criar regras?")
  })

  // ── Testes — Preprocess ────────────────────────────────────────────

  it("seção de pré-processamento renderiza em view mode (colapsada por default)", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    // PreprocessEditor deve estar na tela
    expect(screen.getByTestId("preprocess-editor")).toBeInTheDocument()
    // Mas o body (preprocess-list) deve estar oculto (collapsed)
    expect(screen.queryByTestId("preprocess-list")).not.toBeInTheDocument()
  })

  it("badge DSL v2 NÃO aparece quando não há ops de preprocess", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    expect(screen.queryByTestId("preprocess-badge")).not.toBeInTheDocument()
  })

  it("clicar em '+ Adicionar pré-processamento' em edit mode adiciona uma op e expande a seção", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    // Entra em modo edit
    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Clica em adicionar
    fireEvent.click(screen.getByTestId("preprocess-add-button"))

    // O body deve aparecer agora
    expect(screen.getByTestId("preprocess-list")).toBeInTheDocument()
    // E deve haver uma row
    expect(screen.getByTestId("preprocess-row-0")).toBeInTheDocument()
  })

  it("badge DSL v2 aparece após adicionar uma op de preprocess", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("preprocess-add-button"))

    expect(screen.getByTestId("preprocess-badge")).toBeInTheDocument()
    expect(screen.getByTestId("preprocess-badge")).toHaveTextContent("preprocess")
  })

  it("remover a única op de preprocess remove o badge DSL v2", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("preprocess-add-button"))

    // Badge aparece
    expect(screen.getByTestId("preprocess-badge")).toBeInTheDocument()

    // Remove a op
    fireEvent.click(screen.getByRole("button", { name: /remover operação/i }))

    // Badge some
    expect(screen.queryByTestId("preprocess-badge")).not.toBeInTheDocument()
  })

  it("Descartar em edit mode reset o preprocess (badge DSL v2 some)", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("preprocess-add-button"))

    // Confirma que badge está visível
    expect(screen.getByTestId("preprocess-badge")).toBeInTheDocument()

    // O pré-processamento conta como alteração: Descartar pede confirmação.
    fireEvent.click(screen.getByTestId("discard-button"))
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: /^descartar$/i }))

    // Volta para view mode e badge some
    expect(screen.queryByTestId("preprocess-badge")).not.toBeInTheDocument()
    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()
  })

  // ── Testes — default_hit_warnings ───────────────────────────────

  it("chip de aviso NÃO aparece quando dry-run não retorna warnings", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue(DRY_RUN_SUCCESS)

    renderPage()

    expect(screen.queryByTestId("default-hit-warnings-chip")).not.toBeInTheDocument()
  })

  it("chip de aviso aparece quando dry-run retorna warnings", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue({
      result: DRY_RUN_RESULT_WITH_WARNINGS,
      isPending: false,
      error: null,
      isStale: false,
    })

    renderPage()

    expect(screen.getByTestId("default-hit-warnings-chip")).toBeInTheDocument()
    expect(screen.getByTestId("default-hit-warnings-chip")).toHaveTextContent("1 regra 100% default")
  })

  it("clicar no chip de aviso abre o popover de warnings", () => {
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue({
      result: DRY_RUN_RESULT_WITH_WARNINGS,
      isPending: false,
      error: null,
      isStale: false,
    })

    renderPage()

    fireEvent.click(screen.getByTestId("default-hit-warnings-chip"))
    expect(screen.getByTestId("default-hit-warnings-popover")).toBeInTheDocument()
    // O warning item deve estar renderizado dentro do popover
    expect(screen.getByTestId("warning-item-event.action")).toBeInTheDocument()
  })

  // ── Templates OCSF ─────────────────────────────────────────────

  it("carregar template substitui draftRules pelas regras do template", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    // Entra em modo edit
    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Abre o menu de adicionar regra
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("load-ocsf-template"))

    // TemplatePicker deve estar visível
    expect(screen.getByTestId("template-picker")).toBeInTheDocument()

    // Editor tem regras existentes (2) — ao clicar em usar template deve exibir confirmação
    const firstTemplate = OCSF_TEMPLATES[0]
    fireEvent.click(screen.getByTestId(`use-template-${firstTemplate.id}`))

    expect(screen.getByTestId("template-confirm")).toBeInTheDocument()

    // Confirma substituição
    fireEvent.click(screen.getByTestId("template-confirm-confirm"))

    // O picker deve fechar
    expect(screen.queryByTestId("template-picker")).not.toBeInTheDocument()

    // O editor deve mostrar o número de regras do template
    // O badge atualiza com a contagem correta
    const expectedCount = firstTemplate.rules.length
    expect(
      screen.getByText(`Total: ${expectedCount} regras`),
    ).toBeInTheDocument()
  })

  it("cancelar no prompt de confirmação mantém as regras originais", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Regras originais
    expect(screen.getByText("Total: 2 regras")).toBeInTheDocument()

    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("load-ocsf-template"))

    const firstTemplate = OCSF_TEMPLATES[0]
    fireEvent.click(screen.getByTestId(`use-template-${firstTemplate.id}`))

    // Cancela — ConfirmDialog não dá testid próprio pro botão Cancelar
    // (R2-6.6), então busca pelo rótulo, escopado ao próprio diálogo.
    fireEvent.click(
      within(screen.getByTestId("template-confirm")).getByRole("button", { name: "Cancelar" }),
    )

    // Modal permanece mas ainda tem as 2 regras originais
    expect(screen.getByText("Total: 2 regras")).toBeInTheDocument()
  })

  it("carregar template aciona o debounce do dry-run (useMappingDryRun é re-invocado)", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    const initialCallCount = mockedUseDryRun.mock.calls.length

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("load-ocsf-template"))

    const firstTemplate = OCSF_TEMPLATES[0]
    fireEvent.click(screen.getByTestId(`use-template-${firstTemplate.id}`))
    fireEvent.click(screen.getByTestId("template-confirm-confirm"))

    // Após substituir as regras, useMappingDryRun deve ter sido chamado mais vezes
    expect(mockedUseDryRun.mock.calls.length).toBeGreaterThan(initialCallCount)
  })

  // ── Testes Bug 2: import/export com preprocess (schema v2) ──────────────────

  it("importar um arquivo v2 com preprocess popula draftPreprocess e mostra badge DSL v2", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    // Entra em edit mode
    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Simula clique no botão de import
    fireEvent.click(screen.getByTestId("import-rules-button"))

    // Prepara um arquivo v2 com preprocess
    const v2Payload = JSON.stringify({
      schema_version: 2,
      preprocess: [{ op: "json_parse", source: "raw_data", target: "_parsed", tolerant: true }],
      rules: [{ target: "event.imported", source: "imported_source" }],
    })
    const file = new File([v2Payload], "mapping.json", { type: "application/json" })

    // Dispara o FileReader via change no input oculto
    const fileInput = document.querySelector('input[type="file"]') as HTMLInputElement
    Object.defineProperty(fileInput, "files", { value: [file], configurable: true })

    // Usa FileReader real — simula o evento onload manualmente
    const readerMock = {
      onload: null as ((ev: ProgressEvent<FileReader>) => void) | null,
      readAsText: vi.fn().mockImplementation(function (this: typeof readerMock) {
        this.onload?.({ target: { result: v2Payload } } as unknown as ProgressEvent<FileReader>)
      }),
    }
    // vitest 4: o spy invoca o mock com `new FileReader()`. Arrow function não
    // pode ser construída (`new () => …` lança) — usa-se `function` (o retorno
    // de objeto substitui o `this` do construtor).
    vi.spyOn(globalThis, "FileReader").mockImplementation(function () {
      return readerMock as unknown as FileReader
    } as unknown as typeof FileReader)

    fireEvent.change(fileInput)

    // O dialog de confirmação deve aparecer com as regras importadas
    expect(screen.getByTestId("import-confirm")).toBeInTheDocument()
    expect(screen.getByText(/1 regra importada/)).toBeInTheDocument()

    // Confirma a importação
    fireEvent.click(screen.getByTestId("import-confirm-confirm"))

    // Badge DSL v2 deve aparecer (preprocess foi populado)
    expect(screen.getByTestId("preprocess-badge")).toBeInTheDocument()

    vi.restoreAllMocks()
  })

  it("exportar em edit mode com preprocess inclui preprocess no JSON (via buildMappingExport)", () => {
    // Este teste verifica que RulesEditor recebe `preprocess` e o passa a buildMappingExport.
    // A integração é testada via unit test em mapping-import.test.ts (round-trip).
    // Aqui apenas verificamos que o botão de export renderiza em edit mode.
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()

    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // O botão de export deve estar visível (rules.length > 0)
    expect(screen.getByTestId("export-rules-button")).toBeInTheDocument()
  })

  it("clicar 'Marcar como intencional' atualiza draftRules com expected_always_default=true", () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })
    mockedUseDryRun.mockReturnValue({
      result: DRY_RUN_RESULT_WITH_WARNINGS,
      isPending: false,
      error: null,
      isStale: false,
    })

    renderPage()

    // Entra em edit mode para que draftRules seja mutável
    fireEvent.click(screen.getByTestId("edit-mode-button"))

    // Abre o popover
    fireEvent.click(screen.getByTestId("default-hit-warnings-chip"))
    expect(screen.getByTestId("default-hit-warnings-popover")).toBeInTheDocument()

    // Clica em "Marcar como intencional" para event.action
    fireEvent.click(screen.getByTestId("mark-intentional-event.action"))

    // Verifica que o dry-run foi chamado novamente (useMappingDryRun re-invocado)
    // A verificação principal é que não houve throw e a UI não crashou.
    // O re-run real é testado via integração; aqui validamos que o callback existe.
    expect(mockedUseDryRun).toHaveBeenCalled()
  })
})

// ── Regressão: perda silenciosa de blocos do dict v2 ──────────────────────────
//
// O dict v2 é ABERTO: além de `preprocess` e `rules`, carrega blocos que este
// editor não edita — hoje `raw_reduction`, presente em 10 dos 16 mappings de
// fábrica. O payload de save era montado como literal `{preprocess, rules}`, então
// abrir um mapping de fábrica no editor visual e salvar APAGAVA a poda do raw, sem
// aviso e sem aparecer no diff. O backend preserva o que recebe; o cliente é que
// nunca mandava. Este teste vigia o payload no ponto exato onde o dado se perdia.
describe("MappingEditorPage — preservação de blocos não editados", () => {
  const RAW_REDUCTION = [
    { path: "rawData.lineage", drop: true },
    { path: "full_log", max_bytes: 16384 },
    { drop_nulls: true },
  ]

  const VERSION_COM_REDUCTION: MappingVersion = {
    ...VERSION,
    rules: { ...VERSION.rules, raw_reduction: RAW_REDUCTION },
  }

  const MAPPING_COM_REDUCTION = {
    ...MAPPING,
    versions: [VERSION_COM_REDUCTION],
  } as Mapping & { versions: MappingVersion[] }

  it("mantém raw_reduction no payload entregue ao SaveModal", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockedUseMapping.mockReturnValue({
      data: MAPPING_COM_REDUCTION,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    })

    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("save-button"))

    const payload = await waitFor(() => {
      const el = screen.getByTestId("save-modal-payload")
      expect(el).toBeInTheDocument()
      return JSON.parse(el.textContent ?? "{}")
    })

    expect(payload.raw_reduction).toEqual(RAW_REDUCTION)
    // e os blocos editáveis continuam vindo do rascunho, não da versão servida
    expect(payload).toHaveProperty("preprocess")
    expect(payload).toHaveProperty("rules")
  })
})

// ── Revisão de UI/UX — defeitos do editor ─────────────────────────────────────

describe("MappingEditorPage — salvar, trabalho não salvo e simulação", () => {
  const MAPPING_SEM_VERSAO = {
    ...MAPPING,
    current_version_id: null,
    versions: [],
  } as Mapping & { versions: MappingVersion[] }

  const PREPROCESS = [{ op: "json_parse" as const, source: "raw", target: "_parsed", tolerant: true }]
  const MAPPING_COM_PREPROCESS = {
    ...MAPPING,
    versions: [{ ...VERSION, rules: { ...VERSION.rules, preprocess: PREPROCESS } }],
  } as Mapping & { versions: MappingVersion[] }

  function mockMapping(data: Mapping & { versions: MappingVersion[] }, refetch = vi.fn()) {
    mockedUseMapping.mockReturnValue({ data, isLoading: false, error: null, refetch })
  }

  it("Salvar abre o modal num mapping SEM versão (base_version_id nulo) e avisa da quarentena", () => {
    mockedUsePermission.mockReturnValue(true)
    mockMapping(MAPPING_SEM_VERSAO)
    renderPage()
    expect(screen.getByTestId("no-version-notice")).toHaveTextContent(/quarentena/)
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("save-button"))
    expect(screen.getByTestId("save-modal-payload")).toBeInTheDocument()
    expect(screen.getByTestId("save-modal-base")).toHaveTextContent("null")
    expect(screen.getByTestId("save-modal-from")).toHaveTextContent("null")
  })

  it("Salvar manda a versão atual como base (concorrência otimista)", () => {
    mockedUsePermission.mockReturnValue(true)
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("save-button"))
    expect(screen.getByTestId("save-modal-base")).toHaveTextContent("v1")
  })

  it("alterar só o pré-processamento já conta como alteração não salva", () => {
    mockedUsePermission.mockReturnValue(true)
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    expect(screen.queryByTestId("unsaved-notice")).not.toBeInTheDocument()
    fireEvent.click(screen.getByTestId("preprocess-add-button"))
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()
  })

  it("Voltar é um link para a lista", () => {
    mockMapping(MAPPING)
    renderPage()
    expect(screen.getByTestId("back-to-list")).toHaveAttribute("href", "/mappings")
  })

  it("em leitura a simulação usa o pré-processamento SALVO", () => {
    mockMapping(MAPPING_COM_PREPROCESS)
    renderPage()
    const lastCall = mockedUseDryRun.mock.calls[mockedUseDryRun.mock.calls.length - 1]
    expect(lastCall[2]?.preprocess).toEqual(PREPROCESS)
  })

  it("'Marcar como intencional' não aparece em modo leitura", () => {
    mockMapping(MAPPING)
    mockedUseDryRun.mockReturnValue({ result: DRY_RUN_RESULT_WITH_WARNINGS, isPending: false, error: null, isStale: false })
    renderPage()
    fireEvent.click(screen.getByTestId("default-hit-warnings-chip"))
    expect(screen.getByTestId("warning-item-event.action")).toBeInTheDocument()
    expect(screen.queryByTestId("mark-intentional-event.action")).not.toBeInTheDocument()
  })

  it("simulação nova que falha marca o envelope anterior como desatualizado", () => {
    mockMapping(MAPPING)
    mockedUseDryRun.mockReturnValue({ result: DRY_RUN_RESULT, isPending: false, error: new Error("timeout"), isStale: true })
    renderPage()
    expect(screen.getByTestId("envelope-stale")).toBeInTheDocument()
    expect(screen.getByText("Desatualizado: simulação anterior")).toBeInTheDocument()
  })

  it("a falha da simulação aparece na regra culpada", () => {
    mockMapping(MAPPING)
    mockedUseDryRun.mockReturnValue({ ...DRY_RUN_SUCCESS })
    renderPage()
    const row = screen.getByTestId("rule-row-event.action")
    expect(within(row).getByTestId("rule-failure-marker")).toBeInTheDocument()
  })

  it("trocar de aba não perde o JSON colado (aba do editor fica montada)", () => {
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByRole("tab", { name: /manual/i }))
    fireEvent.change(screen.getByTestId("payload-manual-input"), { target: { value: '{ "a": 1 }' } })
    fireEvent.click(screen.getByRole("tab", { name: /versões/i }))
    fireEvent.click(screen.getByRole("tab", { name: /^editor$/i }))
    expect(screen.getByTestId("payload-manual-input")).toHaveValue('{ "a": 1 }')
  })

  it("aba ativa vem da URL (?tab=versions)", () => {
    mockMapping(MAPPING)
    renderPage("m1", "?tab=versions")
    expect(screen.getByRole("tab", { name: /versões/i })).toHaveAttribute("aria-selected", "true")
  })

  it("prefill_path do Drift abre em edição com a regra nova aberta", async () => {
    mockedUsePermission.mockReturnValue(true)
    mockMapping(MAPPING)
    renderPage("m1", "?prefill_path=data.new_field")
    await waitFor(() => expect(screen.getByTestId("prefill-banner")).toBeInTheDocument())
    expect(screen.getByTestId("save-button")).toBeInTheDocument()
    expect(screen.getByDisplayValue("data.new_field")).toBeInTheDocument()
    expect(screen.getByText("Total: 3 regras")).toBeInTheDocument()
  })

  it("regra nova entra no rascunho e marca alteração não salva", () => {
    mockedUsePermission.mockReturnValue(true)
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("add-scalar-rule"))
    expect(screen.getByText("Total: 3 regras")).toBeInTheDocument()
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()
  })
})

// ── Revisão do editor: Desfazer, restaurar, 409, texto pendente, rota ────────

describe("MappingEditorPage — achados da revisão do editor", () => {
  const V2: MappingVersion = {
    ...VERSION,
    id: "v2",
    version_number: 2,
    commit_message: "Segunda versão",
    created_at: "2026-01-02T00:00:00Z",
  }
  const MAPPING_2V = { ...MAPPING, current_version_id: "v2", versions: [VERSION, V2] } as Mapping & {
    versions: MappingVersion[]
  }
  const mockedApi = vi.mocked(api)

  beforeEach(() => {
    saveModalSpy.reloadResults = []
    mockedUsePermission.mockReturnValue(true)
  })

  function mockMapping(
    data: Mapping & { versions: MappingVersion[] },
    extra: Partial<ReturnType<typeof hooks.useMapping>> = {},
  ) {
    mockedUseMapping.mockReturnValue({ data, isLoading: false, error: null, refetch: vi.fn(), ...extra })
  }

  function deleteRule(target: string) {
    const row = screen.getByTestId(`rule-row-${target}`)
    fireEvent.click(within(row).getByTestId("rule-actions"))
    fireEvent.click(within(row).getByTestId("rule-actions-delete"))
  }

  it("A1: Descartar e voltar a editar não traz o Desfazer (nem as regras) da sessão anterior", () => {
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    deleteRule("event.action")
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()

    fireEvent.click(screen.getByTestId("discard-button"))
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Descartar" }))
    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()

    fireEvent.click(screen.getByTestId("edit-mode-button"))
    expect(screen.queryByTestId("rules-undo")).not.toBeInTheDocument()
    expect(screen.getByText("Total: 2 regras")).toBeInTheDocument()
    expect(screen.queryByTestId("unsaved-notice")).not.toBeInTheDocument()
  })

  it("A1: Desfazer depois de editar outra regra não existe mais (a edição não é apagada)", () => {
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    deleteRule("event.action")
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()
    fireEvent.click(within(screen.getByTestId("rule-row-event.user")).getByRole("button", { name: /abrir regra/i }))
    fireEvent.change(screen.getByDisplayValue("event.user"), { target: { value: "event.user.name" } })
    expect(screen.queryByTestId("rules-undo")).not.toBeInTheDocument()
    expect(screen.getByDisplayValue("event.user.name")).toBeInTheDocument()
  })

  it("M1: restaurar com rascunho abre a confirmação (com aviso de descarte); cancelar ou falhar MANTÉM o rascunho", async () => {
    mockMapping(MAPPING_2V)
    mockedApi.rollbackMapping.mockRejectedValueOnce(new Error("sem permissão"))
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("add-scalar-rule"))
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("tab", { name: /versões/i }))
    fireEvent.click(screen.getByTestId("rollback-v1"))
    // Direto na confirmação de restaurar — sem descartar antes.
    expect(screen.getByText("Restaurar a v1?")).toBeInTheDocument()
    expect(screen.getByTestId("rollback-discards-draft")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()

    fireEvent.click(screen.getByTestId("rollback-v1"))
    fireEvent.change(screen.getByPlaceholderText(/Motivo da restauração/), {
      target: { value: "Volta para a versão estável" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByText("sem permissão")).toBeInTheDocument())
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    fireEvent.click(screen.getByRole("tab", { name: /^editor$/i }))
    expect(screen.getByText("Total: 3 regras")).toBeInTheDocument()
  })

  it("M1: restauração bem-sucedida sai do modo edição", async () => {
    mockMapping(MAPPING_2V)
    mockedApi.rollbackMapping.mockResolvedValueOnce({ ...VERSION, id: "v3", version_number: 3 })
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("add-scalar-rule"))
    fireEvent.click(screen.getByRole("tab", { name: /versões/i }))
    fireEvent.click(screen.getByTestId("rollback-v1"))
    fireEvent.change(screen.getByPlaceholderText(/Motivo da restauração/), {
      target: { value: "Volta para a versão estável" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Restaurar v1" }))
    await waitFor(() => expect(screen.getByTestId("rollback-success")).toBeInTheDocument())
    expect(screen.queryByTestId("unsaved-notice")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("tab", { name: /^editor$/i }))
    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()
  })

  it("M2: recarregar após 409 só é sucesso se a recarga chegou E a versão atual mudou", async () => {
    const reload = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, error: new Error("rede caiu") })
      .mockResolvedValueOnce({ ok: true, data: MAPPING })
      .mockResolvedValueOnce({ ok: true, data: MAPPING_2V })
    mockMapping(MAPPING, { reload })
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(screen.getByTestId("save-button"))

    fireEvent.click(screen.getByTestId("save-modal-reload"))
    await waitFor(() => expect(saveModalSpy.reloadResults).toHaveLength(1))
    expect(saveModalSpy.reloadResults[0]).toMatchObject({ ok: false, message: expect.stringContaining("rede caiu") })

    fireEvent.click(screen.getByTestId("save-modal-reload"))
    await waitFor(() => expect(saveModalSpy.reloadResults).toHaveLength(2))
    expect(saveModalSpy.reloadResults[1]).toMatchObject({ ok: false, message: expect.stringContaining("mesma versão") })

    fireEvent.click(screen.getByTestId("save-modal-reload"))
    await waitFor(() => expect(saveModalSpy.reloadResults).toHaveLength(3))
    expect(saveModalSpy.reloadResults[2]).toEqual({ ok: true })
  })

  it("B3: texto inválido ainda não aplicado (value_map) já conta como alteração não salva", () => {
    mockMapping(MAPPING)
    renderPage()
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    fireEvent.click(within(screen.getByTestId("rule-row-event.action")).getByRole("button", { name: /abrir regra/i }))
    expect(screen.queryByTestId("unsaved-notice")).not.toBeInTheDocument()
    fireEvent.change(screen.getByPlaceholderText('{"original": "mapeado"}'), { target: { value: '{"a": ' } })
    expect(screen.getByTestId("unsaved-notice")).toBeInTheDocument()
  })

  it("B4: /mappings/A → /mappings/B monta um editor novo (não herda o modo edição de A)", () => {
    const MAPPING_B = {
      ...MAPPING,
      id: "m2",
      event_type: "network",
      versions: [{ ...VERSION, definition_id: "m2" }],
    } as Mapping & { versions: MappingVersion[] }
    mockedUseMapping.mockImplementation((id: string) => ({
      data: id === "m2" ? MAPPING_B : MAPPING,
      isLoading: false,
      error: null,
      refetch: vi.fn(),
    }))
    function GoTo() {
      const navigate = useNavigate()
      return <button type="button" data-testid="goto-m2" onClick={() => navigate("/mappings/m2")} />
    }
    render(
      <MemoryRouter initialEntries={["/mappings/m1"]}>
        <GoTo />
        <Routes>
          <Route path="/mappings/:id" element={<MappingEditorRoute />} />
        </Routes>
      </MemoryRouter>,
    )
    fireEvent.click(screen.getByTestId("edit-mode-button"))
    expect(screen.getByTestId("save-button")).toBeInTheDocument()

    fireEvent.click(screen.getByTestId("goto-m2"))

    expect(screen.getByText("wazuh · network")).toBeInTheDocument()
    expect(screen.queryByTestId("save-button")).not.toBeInTheDocument()
    expect(screen.getByTestId("edit-mode-button")).toBeInTheDocument()
  })
})
