/**
 * DetectionDetailsDrawer — triagem com posições fixas, "Encerrar detecção"
 * com confirmação do efeito, aviso com "Desfazer", organização por nome,
 * datas com fuso, duração legível e card "Contexto" só quando há contexto
 * (revisão de UI/UX, Detecções: achados 1, 2, 4, 6, 10, 11).
 */
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { DetectionDetailsDrawer } from "@/components/detections/DetectionDetailsDrawer"
import * as permHooks from "@/hooks/usePermission"
import type { DetectionRead } from "@/types"
import i18n from "@/i18n"

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/hooks/usePermission")
const mockedUsePermission = vi.mocked(permHooks.usePermission)

const DETECTION: DetectionRead = {
  id: 42,
  organization_id: 1,
  organization_name: "Acme Bank",
  source: "correlation",
  severity_id: 5,
  status: "open",
  dedup_key: "dedup-abc",
  rule_name: "Login suspeito",
  rule_id: "rule-1",
  count: 3,
  suppression_window_seconds: 3600,
  first_seen: "2026-09-01T00:00:00",
  last_seen: "2026-09-01T02:00:00Z",
  created_at: "2026-09-01T00:00:00Z",
}

function renderDrawer(overrides: Partial<Parameters<typeof DetectionDetailsDrawer>[0]> = {}) {
  const onClose = vi.fn()
  const onTriage = vi.fn().mockResolvedValue(undefined)
  const utils = render(
    <DetectionDetailsDrawer open detection={DETECTION} onClose={onClose} onTriage={onTriage} {...overrides} />,
  )
  return { onClose, onTriage, ...utils }
}

describe("DetectionDetailsDrawer", () => {
  beforeEach(() => {
    mockedUsePermission.mockReturnValue(true)
  })

  it("nomeia o diálogo pelo título e mostra severidade, status e fonte", () => {
    renderDrawer()
    expect(screen.getByRole("dialog", { name: "Login suspeito" })).toBeInTheDocument()
    expect(screen.getByText("Crítica")).toBeInTheDocument()
    expect(screen.getByText("Aberta")).toBeInTheDocument()
    expect(screen.getByText("Correlação")).toBeInTheDocument()
  })

  it("mostra o NOME da organização, não o id (achado 2)", () => {
    renderDrawer()
    const field = screen.getByText("Organização").closest("div")!
    expect(within(field).getByText("Acme Bank")).toBeInTheDocument()
  })

  it("vocabulário pt-BR e duração legível (achado 11)", () => {
    renderDrawer()
    expect(screen.getByText("Chave de deduplicação")).toBeInTheDocument()
    expect(screen.getByText("Ocorrências")).toBeInTheDocument()
    expect(screen.getByText("1 h")).toBeInTheDocument()
    expect(screen.queryByText(/Dedup key|3600s/)).not.toBeInTheDocument()
  })

  it("data sem 'Z' é interpretada como UTC (achado 1)", () => {
    renderDrawer()
    const times = Array.from(document.querySelectorAll("time")).map((el) => el.getAttribute("datetime"))
    expect(times).toContain("2026-09-01T00:00:00.000Z")
  })

  it("card 'Contexto' fica oculto quando não há contexto (achado 10)", () => {
    renderDrawer()
    expect(screen.queryByRole("heading", { name: "Contexto" })).not.toBeInTheDocument()
  })

  it("card 'Contexto' aparece com integração por nome", () => {
    renderDrawer({ detection: { ...DETECTION, integration_id: 9 }, integrationName: "Wazuh Matriz" })
    expect(screen.getByRole("heading", { name: "Contexto" })).toBeInTheDocument()
    expect(screen.getByText("Wazuh Matriz")).toBeInTheDocument()
  })

  it("não renderiza nada quando fechado", () => {
    renderDrawer({ open: false })
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
  })

  it("esconde ações de triagem sem a permissão query.run", () => {
    mockedUsePermission.mockReturnValue(false)
    renderDrawer()
    expect(screen.queryByRole("button", { name: /reconhecer/i })).not.toBeInTheDocument()
  })

  it("três botões em posições fixas; indisponível vira aria-disabled, não some (achado 6)", () => {
    const { rerender, onClose, onTriage } = renderDrawer()
    const order = () =>
      ["detection-action-ack", "detection-action-close", "detection-action-reopen"].map((id) => screen.getByTestId(id))
    expect(order()).toHaveLength(3)
    expect(screen.getByTestId("detection-action-reopen")).toHaveAttribute("aria-disabled", "true")

    rerender(
      <DetectionDetailsDrawer open detection={{ ...DETECTION, status: "ack" }} onClose={onClose} onTriage={onTriage} />,
    )
    expect(order()).toHaveLength(3)
    expect(screen.getByTestId("detection-action-ack")).toHaveAttribute("aria-disabled", "true")
    expect(screen.getByTestId("detection-action-close")).not.toHaveAttribute("aria-disabled")
  })

  it("clicar num botão indisponível não dispara a triagem", () => {
    const { onTriage } = renderDrawer()
    fireEvent.click(screen.getByTestId("detection-action-reopen"))
    expect(onTriage).not.toHaveBeenCalled()
  })

  it("Reconhecer chama onTriage(ack)", async () => {
    const { onTriage } = renderDrawer()
    fireEvent.click(screen.getByRole("button", { name: "Reconhecer" }))
    await waitFor(() => expect(onTriage).toHaveBeenCalledWith(42, "ack"))
  })

  it("'Encerrar detecção' pede confirmação com o efeito antes de encerrar (achado 4)", async () => {
    const { onTriage } = renderDrawer()
    fireEvent.click(screen.getByRole("button", { name: "Encerrar detecção" }))
    expect(onTriage).not.toHaveBeenCalled()

    const dialog = await screen.findByRole("alertdialog")
    expect(dialog).toHaveTextContent("deixa de agrupar novos matches")
    expect(dialog).toHaveTextContent("evento de transição")
    expect(dialog).toHaveTextContent("Severidade crítica")
    fireEvent.click(within(dialog).getByRole("button", { name: "Encerrar detecção" }))
    await waitFor(() => expect(onTriage).toHaveBeenCalledWith(42, "closed"))
  })

  it("aviso de sucesso com 'Desfazer'", () => {
    const onUndo = vi.fn()
    renderDrawer({ feedback: { message: "Detecção reconhecida.", onUndo, onDismiss: vi.fn() } })
    expect(screen.getByText("Detecção reconhecida.")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Desfazer" }))
    expect(onUndo).toHaveBeenCalledTimes(1)
  })

  it("mostra o erro de triagem via Notice", () => {
    renderDrawer({ triageError: "falha ao mudar status" })
    expect(screen.getByText("Falha na triagem")).toBeInTheDocument()
    expect(screen.getByText("falha ao mudar status")).toBeInTheDocument()
  })

  it("link direto: carregando e erro de carga com nova tentativa", () => {
    const onRetryLoad = vi.fn()
    const { rerender, onClose, onTriage } = renderDrawer({ detection: null, loading: true })
    expect(screen.getByRole("status", { name: "Carregando detecção…" })).toBeInTheDocument()
    rerender(
      <DetectionDetailsDrawer
        open
        detection={null}
        loadError="Detecção não encontrada."
        onRetryLoad={onRetryLoad}
        onClose={onClose}
        onTriage={onTriage}
      />,
    )
    expect(screen.getByText("Detecção não encontrada.")).toBeInTheDocument()
  })

  it("fecha no Escape (herdado do primitivo ui/Drawer)", () => {
    const { onClose } = renderDrawer()
    fireEvent.keyDown(document, { key: "Escape" })
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it("chama onClose ao clicar no botão fechar", () => {
    const { onClose } = renderDrawer()
    fireEvent.click(screen.getByRole("button", { name: "Fechar detalhes" }))
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
