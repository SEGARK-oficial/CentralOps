/**
 * Testes de componente — OcsfGovernancePage (governança OCSF).
 *
 * Cobre a pergunta da tarefa: "qual organização gera inválidos, em que modo
 * está, e o que muda se eu mudar?" — tabela por organização, "Não medido
 * neste modo" no lugar de zero, rascunho + revisão (nada grava no clique),
 * nome digitado para fail_closed, voltar ao padrão global (DELETE), desfazer,
 * erro do servidor, validação desligada, lote e refresh sem desmontar.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import OcsfGovernancePage from "@/pages/OcsfGovernancePage"
import * as api from "@/services/api"
import { useAuth } from "@/contexts/AuthContext"
import i18n from "@/i18n"
import type { OcsfCompliance, OcsfPolicy } from "@/types"

vi.mock("@/services/api")
vi.mock("@/contexts/AuthContext", () => ({ useAuth: vi.fn() }))
const mockedApi = vi.mocked(api)
const mockedUseAuth = vi.mocked(useAuth)

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

const policies: OcsfPolicy[] = [
  { organization_id: 10, organization_name: "Org Alpha", enforcement_mode: "tag_and_pass", is_default: true, updated_at: null, updated_by: null },
  {
    organization_id: 20,
    organization_name: "Org Beta",
    enforcement_mode: "quarantine",
    is_default: false,
    updated_at: "2026-12-09T10:00:00Z",
    updated_by: { user_id: 1, username: "ana", display_name: "Ana Souza", email: null },
  },
  { organization_id: 30, organization_name: "Org Gamma", enforcement_mode: "fail_closed", is_default: false, updated_at: null, updated_by: null },
]

const compliance: OcsfCompliance = {
  validation_enabled: true,
  global_default: "tag_and_pass",
  ocsf_version: "1.8.0",
  generated_at: "2026-12-10T12:00:00Z",
  window_hours: 24,
  items: [
    { integration_id: 1, integration_name: "FortiGate", organization_id: 10, enforcement_mode: "tag_and_pass", invalid_quarantined_24h: 0, measured: false },
    { integration_id: 2, integration_name: "Okta", organization_id: 20, enforcement_mode: "quarantine", invalid_quarantined_24h: 5, measured: true },
    { integration_id: 3, integration_name: "Palo Alto", organization_id: 20, enforcement_mode: "quarantine", invalid_quarantined_24h: 2, measured: true },
    { integration_id: 4, integration_name: "Sophos", organization_id: 30, enforcement_mode: "fail_closed", invalid_quarantined_24h: 0, measured: false },
  ],
  organizations: [
    { organization_id: 20, organization_name: "Org Beta", enforcement_mode: "quarantine", is_default: false, measured: true, integrations: 2, invalid_quarantined_24h: 7 },
    { organization_id: 10, organization_name: "Org Alpha", enforcement_mode: "tag_and_pass", is_default: true, measured: false, integrations: 1, invalid_quarantined_24h: 0 },
    { organization_id: 30, organization_name: "Org Gamma", enforcement_mode: "fail_closed", is_default: false, measured: false, integrations: 1, invalid_quarantined_24h: 0 },
  ],
}

let lastLocation = ""
const LocationProbe = () => {
  const loc = useLocation()
  lastLocation = `${loc.pathname}${loc.search}`
  return null
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/admin/ocsf"]}>
      <Routes>
        <Route path="/admin/ocsf" element={<OcsfGovernancePage />} />
        <Route path="/quarantine" element={<div>Quarentena</div>} />
      </Routes>
      <LocationProbe />
    </MemoryRouter>,
  )
}

async function pickMode(orgId: number, label: string) {
  fireEvent.click(screen.getByTestId(`ocsf-mode-${orgId}`))
  fireEvent.click(await screen.findByRole("option", { name: label }))
}

beforeEach(() => {
  vi.clearAllMocks()
  const permissions = ["quarantine.read"]
  mockedUseAuth.mockReturnValue({
    user: { id: "u1", username: "admin", role: "admin", permissions },
    hasPermission: (p: string) => permissions.includes(p),
  } as never)
  mockedApi.listOcsfPolicies.mockResolvedValue(policies)
  mockedApi.getOcsfCompliance.mockResolvedValue(compliance)
})

describe("OcsfGovernancePage — leitura", () => {
  it("uma linha por organização, ordenada por inválidos, com modo, herança e autoria", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    expect(mockedApi.getOcsfCompliance).toHaveBeenCalledWith({ groupBy: "organization", sort: "invalid_desc" }, expect.anything())

    const names = screen.getAllByText(/^Org (Alpha|Beta|Gamma)$/).map((el) => el.textContent)
    expect(names).toEqual(["Org Beta", "Org Alpha", "Org Gamma"])

    expect(screen.getByTestId("ocsf-mode-cell-10")).toHaveTextContent("Etiquetar e passar")
    expect(screen.getByTestId("ocsf-mode-cell-10")).toHaveTextContent("padrão global")
    expect(screen.getByTestId("ocsf-mode-cell-20")).toHaveTextContent("definido para a organização")
    expect(screen.getByText(/Ana Souza/)).toBeInTheDocument()
    expect(screen.getAllByText("Nunca alterado").length).toBeGreaterThan(0)

    const summary = screen.getByTestId("ocsf-summary")
    expect(summary).toHaveTextContent("Validação ativa")
    expect(summary).toHaveTextContent("OCSF 1.8.0")
    expect(summary).toHaveTextContent("Padrão global: Etiquetar e passar")
    expect(screen.getByTestId("ocsf-data-time")).toHaveTextContent(/^Dados de /)
  })

  it("mostra a taxa de inválidos em qualquer modo, com os motivos por integração", async () => {
    const [okta, ...rest] = [compliance.items[0], ...compliance.items.slice(1)]
    mockedApi.getOcsfCompliance.mockResolvedValue({
      ...compliance,
      days: 7,
      items: [{ ...okta, checked: 2000, invalid: 30, reasons: { bad_time: 25, bad_severity_id: 5 } }, ...rest],
      organizations: compliance.organizations!.map((o) => {
        if (o.organization_id === 10) return { ...o, checked: 2000, invalid: 30, reasons: { bad_time: 25, bad_severity_id: 5 } }
        if (o.organization_id === 20) return { ...o, checked: 1_000_000, invalid: 1, reasons: { bad_type: 1 } }
        return o
      }),
    })
    renderPage()
    await screen.findByText("Org Beta")
    // tag_and_pass: antes era "não medido"; agora a taxa está lá e ordena a tabela.
    expect(screen.getByTestId("ocsf-rate-10")).toHaveTextContent(/1,50?\s?%.*30 de 2\.000/)
    expect(screen.getByTestId("ocsf-rate-20")).toHaveTextContent(/< 0,01\s?%/)
    expect(screen.getByTestId("ocsf-rate-30")).toHaveTextContent("Nenhum evento verificado")
    expect(screen.getAllByText(/^Org (Alpha|Beta|Gamma)$/).map((el) => el.textContent)).toEqual(["Org Alpha", "Org Beta", "Org Gamma"])

    fireEvent.click(screen.getByRole("button", { name: "Integrações de Org Alpha" }))
    expect(await screen.findByTestId("ocsf-integration-reasons-1")).toHaveTextContent(
      "Horário ausente ou inválido (25), Severidade inválida (5)",
    )
  })

  it("diz que o modo não usa quarentena em vez de mostrar 0", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    expect(screen.getByTestId("ocsf-not-measured-10")).toHaveTextContent("Este modo não usa quarentena")
    expect(screen.getByTestId("ocsf-not-measured-30")).toHaveTextContent("Este modo não usa quarentena")
    expect(screen.getByTestId("ocsf-invalid-20")).toHaveTextContent("7")
  })

  it("linha expandida lista integrações com link para a quarentena filtrada por validação", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    fireEvent.click(screen.getByRole("button", { name: "Integrações de Org Beta" }))
    const detail = await screen.findByTestId("ocsf-org-integrations-20")
    const link = within(detail).getByRole("link", { name: "Abrir 5 inválidos em quarentena de Okta" })
    expect(link).toHaveAttribute("href", "/quarantine?integration_id=2&error_kind=validate&status=all")
  })

  it("nome acessível do select inclui a organização", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    expect(screen.getByTestId("ocsf-mode-20")).toHaveAttribute("aria-label", "Modo de Org Beta")
  })

  it("ErrorState com retry quando a carga inicial falha", async () => {
    mockedApi.listOcsfPolicies.mockRejectedValueOnce(new Error("503 indisponível"))
    renderPage()
    await screen.findByText("503 indisponível")
    mockedApi.listOcsfPolicies.mockResolvedValueOnce(policies)
    fireEvent.click(screen.getByRole("button", { name: /tentar novamente/i }))
    expect(await screen.findByText("Org Alpha")).toBeInTheDocument()
  })

  it("Atualizar mantém a tabela montada e recarrega as duas fontes", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    let release: (v: OcsfPolicy[]) => void = () => {}
    mockedApi.listOcsfPolicies.mockReturnValueOnce(new Promise((r) => { release = r }))
    fireEvent.click(screen.getByTestId("ocsf-refresh"))
    expect(screen.getByText("Org Beta")).toBeInTheDocument()
    expect(mockedApi.getOcsfCompliance).toHaveBeenCalledTimes(2)
    release(policies)
    await waitFor(() => expect(mockedApi.listOcsfPolicies).toHaveBeenCalledTimes(2))
  })
})

describe("OcsfGovernancePage — mudança de modo", () => {
  it("o select só cria rascunho; escolher o valor atual desfaz o rascunho", async () => {
    renderPage()
    await screen.findByText("Org Alpha")
    await pickMode(10, "Quarentena")
    expect(mockedApi.setOcsfPolicy).not.toHaveBeenCalled()
    expect(screen.getByTestId("ocsf-review-10")).toBeInTheDocument()

    await pickMode(10, "Etiquetar e passar")
    expect(screen.queryByTestId("ocsf-review-10")).not.toBeInTheDocument()
    expect(mockedApi.setOcsfPolicy).not.toHaveBeenCalled()
  })

  it("revisar mostra de → para, efeito e evidência; confirmar grava, nomeia org e modo e permite desfazer", async () => {
    mockedApi.setOcsfPolicy.mockResolvedValue({ ...policies[0], enforcement_mode: "quarantine", is_default: false })
    mockedApi.resetOcsfPolicy.mockResolvedValue(policies[0])
    renderPage()
    await screen.findByText("Org Alpha")
    await pickMode(10, "Quarentena")
    fireEvent.click(screen.getByTestId("ocsf-review-10"))

    const dialog = await screen.findByTestId("ocsf-review-dialog")
    expect(within(dialog).getByTestId("ocsf-review-change")).toHaveTextContent(
      "Org Alpha: Etiquetar e passar (padrão global) → Quarentena",
    )
    expect(within(dialog).getByTestId("ocsf-review-next-hint")).toHaveTextContent("Envia à quarentena (recuperável)")
    expect(within(dialog).getByTestId("ocsf-review-evidence")).toHaveTextContent("Nenhum evento verificado em 7 dias · 1 integração")

    fireEvent.click(screen.getByTestId("ocsf-review-dialog-confirm"))
    await waitFor(() => expect(mockedApi.setOcsfPolicy).toHaveBeenCalledWith(10, "quarantine"))
    expect(await screen.findByText("Org Alpha: modo alterado para Quarentena.")).toBeInTheDocument()

    // Desfazer: a org era herdada → volta ao padrão global (DELETE), não grava "tag_and_pass" explícito.
    fireEvent.click(screen.getByTestId("ocsf-undo"))
    await waitFor(() => expect(mockedApi.resetOcsfPolicy).toHaveBeenCalledWith(10))
    expect(mockedApi.setOcsfPolicy).toHaveBeenCalledTimes(1)
    expect(await screen.findByText("Org Alpha: mudança desfeita.")).toBeInTheDocument()
  })

  it("fail_closed exige digitar o nome da organização", async () => {
    mockedApi.setOcsfPolicy.mockResolvedValue({ ...policies[1], enforcement_mode: "fail_closed" })
    renderPage()
    await screen.findByText("Org Beta")
    await pickMode(20, "Descartar (fail-closed)")
    fireEvent.click(screen.getByTestId("ocsf-review-20"))

    const dialog = await screen.findByTestId("ocsf-review-dialog")
    expect(within(dialog).getByTestId("ocsf-review-evidence")).toHaveTextContent("7 inválidos em quarentena nas últimas 24 h")
    const confirm = screen.getByTestId("ocsf-review-dialog-confirm")
    expect(confirm).toBeDisabled()
    fireEvent.change(screen.getByTestId("ocsf-review-dialog-typed"), { target: { value: "Org Beta" } })
    expect(confirm).not.toBeDisabled()
    fireEvent.click(confirm)
    await waitFor(() => expect(mockedApi.setOcsfPolicy).toHaveBeenCalledWith(20, "fail_closed"))
  })

  it("Desfazer que volta para fail_closed passa pelo diálogo com o nome digitado", async () => {
    mockedApi.setOcsfPolicy.mockImplementation(async (orgId, mode) => ({ ...policies[2], organization_id: orgId, enforcement_mode: mode }))
    renderPage()
    await screen.findByText("Org Gamma")
    await pickMode(30, "Quarentena")
    fireEvent.click(screen.getByTestId("ocsf-review-30"))
    fireEvent.click(await screen.findByTestId("ocsf-review-dialog-confirm"))
    await waitFor(() => expect(mockedApi.setOcsfPolicy).toHaveBeenCalledWith(30, "quarantine"))

    fireEvent.click(await screen.findByTestId("ocsf-undo"))
    // Nada grava no clique: abre a revisão para fail_closed, que exige o nome.
    const dialog = await screen.findByTestId("ocsf-review-dialog")
    expect(within(dialog).getByTestId("ocsf-review-change")).toHaveTextContent("Org Gamma: Quarentena → Descartar (fail-closed)")
    expect(mockedApi.setOcsfPolicy).toHaveBeenCalledTimes(1)
    const confirm = screen.getByTestId("ocsf-review-dialog-confirm")
    expect(confirm).toBeDisabled()
    fireEvent.change(screen.getByTestId("ocsf-review-dialog-typed"), { target: { value: "Org Gamma" } })
    fireEvent.click(confirm)
    await waitFor(() => expect(mockedApi.setOcsfPolicy).toHaveBeenLastCalledWith(30, "fail_closed"))
  })

  it("erro de gravação mostra a mensagem do servidor e mantém o rascunho", async () => {
    mockedApi.setOcsfPolicy.mockRejectedValue(new Error("organização bloqueada"))
    renderPage()
    await screen.findByText("Org Alpha")
    await pickMode(10, "Quarentena")
    fireEvent.click(screen.getByTestId("ocsf-review-10"))
    fireEvent.click(await screen.findByTestId("ocsf-review-dialog-confirm"))
    expect(
      await screen.findByText("Não foi possível alterar o modo de Org Alpha: organização bloqueada"),
    ).toBeInTheDocument()
    expect(screen.getByTestId("ocsf-review-10")).toBeInTheDocument()
  })

  it("Voltar ao padrão global usa DELETE e só aparece em org com modo explícito", async () => {
    mockedApi.resetOcsfPolicy.mockResolvedValue({ ...policies[1], enforcement_mode: "tag_and_pass", is_default: true })
    renderPage()
    await screen.findByText("Org Beta")
    expect(screen.queryByTestId("ocsf-reset-10")).not.toBeInTheDocument()
    fireEvent.click(screen.getByTestId("ocsf-reset-20"))
    const dialog = await screen.findByTestId("ocsf-reset-dialog")
    expect(dialog).toHaveTextContent("passa a seguir o padrão global: Etiquetar e passar")
    fireEvent.click(screen.getByTestId("ocsf-reset-dialog-confirm"))
    await waitFor(() => expect(mockedApi.resetOcsfPolicy).toHaveBeenCalledWith(20))
    expect(await screen.findByText("Org Beta: voltou ao padrão global (Etiquetar e passar).")).toBeInTheDocument()
  })

  it("validação desligada: aviso no topo e controles de modo desabilitados", async () => {
    mockedApi.getOcsfCompliance.mockResolvedValue({ ...compliance, validation_enabled: false })
    renderPage()
    await screen.findByText("Org Beta")
    expect(screen.getByTestId("ocsf-validation-off")).toHaveTextContent("A validação OCSF está desligada")
    expect(screen.getByTestId("ocsf-mode-20")).toBeDisabled()
    expect(screen.getByTestId("ocsf-mode-20")).toHaveAttribute("aria-describedby", expect.stringContaining("ocsf-validation-off"))
    expect(screen.getByTestId("ocsf-reset-20")).toBeDisabled()
    // Sem validação nada é medido — nem a org em modo quarentena.
    expect(screen.getByTestId("ocsf-not-measured-20")).toBeInTheDocument()
  })
})

describe("OcsfGovernancePage — lote", () => {
  it("aplica modo a N organizações e reporta o resultado por organização", async () => {
    mockedApi.bulkSetOcsfPolicies.mockResolvedValue({
      processed: 2,
      updated: 1,
      unchanged: 0,
      errors: [{ id: 30, code: "not_found", message: "organização removida" }],
      items: [],
    })
    renderPage()
    await screen.findByText("Org Beta")
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Alpha/ }))
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Gamma/ }))
    fireEvent.click(screen.getByTestId("ocsf-bulk-apply"))

    const dialog = await screen.findByTestId("ocsf-bulk-dialog")
    expect(within(dialog).getByTestId("ocsf-bulk-items")).toHaveTextContent("Org Alpha: Etiquetar e passar → Quarentena")
    expect(within(dialog).getByTestId("ocsf-bulk-items")).toHaveTextContent("Org Gamma: Descartar (fail-closed) → Quarentena")
    fireEvent.click(screen.getByTestId("ocsf-bulk-dialog-confirm"))

    await waitFor(() => expect(mockedApi.bulkSetOcsfPolicies).toHaveBeenCalledWith([10, 30], "quarantine"))
    const outcome = await screen.findByTestId("ocsf-bulk-outcome")
    expect(outcome).toHaveTextContent("1 organização alterada.")
    expect(outcome).toHaveTextContent("1 falhou.")
    expect(outcome).toHaveTextContent("Org Gamma")
    expect(outcome).toHaveTextContent("organização removida")
  })

  it("lote em fail_closed exige a frase digitada", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Alpha/ }))
    fireEvent.click(screen.getByTestId("ocsf-bulk-apply"))
    await screen.findByTestId("ocsf-bulk-dialog")
    fireEvent.click(screen.getByTestId("ocsf-bulk-mode"))
    fireEvent.click(await screen.findByRole("option", { name: "Descartar (fail-closed)" }))
    expect(screen.getByTestId("ocsf-bulk-dialog-confirm")).toBeDisabled()
    fireEvent.change(screen.getByTestId("ocsf-bulk-dialog-typed"), { target: { value: "DESCARTAR" } })
    expect(screen.getByTestId("ocsf-bulk-dialog-confirm")).not.toBeDisabled()
  })

  it("voltar ao padrão global em lote envia enforcement_mode null", async () => {
    mockedApi.bulkSetOcsfPolicies.mockResolvedValue({ processed: 1, updated: 1, unchanged: 0, errors: [], items: [] })
    renderPage()
    await screen.findByText("Org Beta")
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Beta/ }))
    fireEvent.click(screen.getByTestId("ocsf-bulk-reset"))
    fireEvent.click(await screen.findByTestId("ocsf-bulk-dialog-confirm"))
    await waitFor(() => expect(mockedApi.bulkSetOcsfPolicies).toHaveBeenCalledWith([20], null))
  })

  it("abrir quarentena das afetadas: explica quando há várias integrações e navega quando há uma", async () => {
    renderPage()
    await screen.findByText("Org Beta")
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Beta/ }))
    // Org Beta tem 2 integrações com inválidos: a quarentena só filtra uma.
    expect(screen.getByTestId("ocsf-bulk-quarantine")).toHaveAttribute("aria-disabled", "true")
  })

  it("abrir quarentena das afetadas navega quando há uma integração afetada", async () => {
    mockedApi.getOcsfCompliance.mockResolvedValue({
      ...compliance,
      items: compliance.items.map((i) => (i.integration_id === 3 ? { ...i, invalid_quarantined_24h: 0 } : i)),
      organizations: compliance.organizations!.map((o) => (o.organization_id === 20 ? { ...o, invalid_quarantined_24h: 5 } : o)),
    })
    renderPage()
    await screen.findByText("Org Beta")
    // Com uma integração afetada, a própria contagem da organização vira link.
    expect(screen.getByTestId("ocsf-invalid-link-20")).toHaveAttribute(
      "href",
      "/quarantine?integration_id=2&error_kind=validate&status=all",
    )
    fireEvent.click(screen.getByRole("checkbox", { name: /Org Beta/ }))
    fireEvent.click(screen.getByTestId("ocsf-bulk-quarantine"))
    await waitFor(() => expect(lastLocation).toBe("/quarantine?integration_id=2&error_kind=validate&status=all"))
  })
})
