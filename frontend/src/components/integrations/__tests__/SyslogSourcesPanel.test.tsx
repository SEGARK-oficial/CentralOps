/**
 * SyslogSourcesPanel — fontes do receptor nativo por integração push.
 * Prova: auto-oculta para pull; estado vazio avisa que 514 descarta tudo;
 * cadastro manda CIDR/stream/regras certos; o testador mostra o stream escolhido.
 */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@/services/api")

import * as api from "@/services/api"
import { SyslogSourcesPanel } from "../SyslogSourcesPanel"

const mocked = vi.mocked(api)

const info = (transport: string, streams: string[]): api.IngestInfo => ({
  integration_id: 7, platform: "fortinet_fortigate", transport, streams, has_token: true, endpoint_base: "/api/ingest", icon_id: null,
})

const source: api.SyslogSource = {
  id: 3, organization_id: 1, integration_id: 7, platform: "fortinet_fortigate", name: "fw-edge", source_cidr: "10.0.5.7/32",
  listen_port: null, transport: "any", default_stream: "traffic", classifier: { rules: [{ when: "@fortigate", stream: "traffic" }] },
  enabled: true, created_at: "2026-09-06T00:00:00Z", updated_at: "2026-09-06T00:00:00Z",
}

/** O painel aparece antes de a lista chegar: espera o "carregando" sair. */
const loadedPanel = async () => {
  const panel = await screen.findByTestId("syslog-sources")
  await waitFor(() => expect(within(panel).queryByRole("status", { name: "Carregando as fontes" })).toBeNull())
  return panel
}

describe("SyslogSourcesPanel", () => {
  beforeEach(() => vi.clearAllMocks())

  it("não renderiza para integração pull", async () => {
    mocked.getIngestInfo.mockRejectedValue(new Error("422"))
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    // O painel nasce visível e só some quando a rejeição do getIngestInfo
    // assenta: esperar só a CHAMADA deixava o assert correr antes disso.
    expect(screen.getByTestId("syslog-sources")).toBeTruthy()
    await waitFor(() => expect(screen.queryByTestId("syslog-sources")).toBeNull())
    expect(mocked.listSyslogSources).not.toHaveBeenCalled()
  })

  it("sem fontes: avisa que a porta descarta tudo, e lista quando há", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([])
    const { unmount } = render(<SyslogSourcesPanel integrationId={7} canManage />)
    expect((await loadedPanel()).textContent).toContain("Nenhuma fonte cadastrada")
    unmount()
    mocked.listSyslogSources.mockResolvedValue([source])
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    const row = await screen.findByTestId("syslog-source-3")
    expect(row.textContent).toContain("fw-edge")
    expect(row.textContent).toContain("10.0.5.7/32")
    expect(row.textContent).toContain("qualquer")
  })

  it("cadastra a fonte com CIDR, stream padrão e regra de classificação", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([])
    mocked.createSyslogSource.mockResolvedValue(source)
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    await loadedPanel()
    fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
    expect(screen.getByTestId("syslog-create")).toBeDisabled() // sem CIDR
    fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
    fireEvent.click(screen.getByTestId("syslog-add-rule"))
    fireEvent.change(screen.getByLabelText("Condição da regra 1"), { target: { value: "@fortigate" } })
    expect(screen.getByTestId("syslog-create")).not.toBeDisabled()
    fireEvent.click(screen.getByTestId("syslog-create"))
    await waitFor(() => expect(mocked.createSyslogSource).toHaveBeenCalledTimes(1))
    expect(mocked.createSyslogSource).toHaveBeenCalledWith({
      integration_id: 7, name: "fw-edge", source_cidr: "10.0.5.7/32", listen_port: null, transport: "any",
      default_stream: "traffic", classifier: { rules: [{ when: "@fortigate", stream: "traffic" }] },
    })
    await screen.findByTestId("syslog-source-3")
    expect(screen.getByText(/Fonte fw-edge cadastrada/)).toBeInTheDocument()
  })

  it("mostra o certificado exigido e só oferece o campo em TLS", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([
      { ...source, transport: "tls", client_cert: { sha256: "ab", subject: "CN=cliente-a", expires_at: "2027-01-10T12:00:00" } },
    ])
    mocked.createSyslogSource.mockResolvedValue({ ...source, id: 4 })
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    expect((await screen.findByTestId("syslog-source-3")).textContent).toContain("CN=cliente-a")
    expect(screen.queryByLabelText(/Certificado de cliente/)).toBeNull()
    fireEvent.click(screen.getByLabelText(/^Transporte/))
    fireEvent.click(await screen.findByRole("option", { name: "TLS" }))
    fireEvent.change(screen.getByLabelText(/Certificado de cliente/), { target: { value: " PEM " } })
    fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "ksc" } })
    fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "192.0.2.7/32" } })
    fireEvent.click(screen.getByTestId("syslog-create"))
    await waitFor(() =>
      expect(mocked.createSyslogSource).toHaveBeenCalledWith(expect.objectContaining({ transport: "tls", client_cert_pem: "PEM" })),
    )
  })

  it("manda o fuso do equipamento e o mostra na lista", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([])
    mocked.createSyslogSource.mockResolvedValue({ ...source, timezone: "America/Sao_Paulo" })
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    await loadedPanel()
    fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
    fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "192.0.2.7/32" } })
    fireEvent.change(screen.getByTestId("syslog-timezone"), { target: { value: " America/Sao_Paulo " } })
    fireEvent.click(screen.getByTestId("syslog-create"))
    await waitFor(() =>
      expect(mocked.createSyslogSource).toHaveBeenCalledWith(expect.objectContaining({ timezone: "America/Sao_Paulo" })),
    )
    expect((await screen.findByTestId("syslog-source-3")).textContent).toContain("America/Sao_Paulo")
    expect((screen.getByTestId("syslog-timezone") as HTMLInputElement).value).toBe("")
  })

  it("testa uma linha e mostra o stream escolhido", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([])
    mocked.testSyslogClassifier.mockResolvedValue({
      parsed: { format: "rfc3164", host: "fw01", app: null }, stream: "traffic", matched_rule: true, trace: [],
    })
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    await loadedPanel()
    fireEvent.change(screen.getByTestId("syslog-test-line"), { target: { value: '<134>Sep  6 01:02:03 fw01 devname="fw" logid="1"' } })
    fireEvent.click(screen.getByTestId("syslog-test-run"))
    const res = await screen.findByTestId("syslog-test-result")
    expect(res.textContent).toContain("traffic")
    expect(res.textContent).toContain("casou a regra")
    expect(res.textContent).toContain("rfc3164")
    expect(mocked.testSyslogClassifier).toHaveBeenCalledWith({ line: expect.stringContaining("devname"), classifier: undefined, default_stream: "traffic" })
  })

  // R2-8.3: o botão "Cadastrar fonte" já ficava desabilitado enquanto
  // inválido (bom!), mas o submit NATIVO do form (Enter/`fireEvent.submit`)
  // não passa pelo `disabled` do botão — sem a guarda defensiva, o clique
  // silenciosamente não fazia nada. Cobrimos essa via de bypass diretamente.
  describe("R2-8.3 (foco defensivo / banner acessível)", () => {
    it("submit nativo com nome vazio foca o campo Nome (não fica mudo)", async () => {
      mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
      mocked.listSyslogSources.mockResolvedValue([])
      render(<SyslogSourcesPanel integrationId={7} canManage />)
      const panel = await loadedPanel()

      fireEvent.submit(panel.querySelector("form")!)

      expect(await screen.findByRole("alert")).toHaveTextContent(/nome/i)
      expect(document.activeElement).toBe(screen.getByTestId("syslog-name"))
      expect(screen.getByTestId("syslog-name")).toHaveAttribute("aria-invalid", "true")
      expect(mocked.createSyslogSource).not.toHaveBeenCalled()
    })

    it("nome preenchido mas CIDR inválido foca o campo CIDR", async () => {
      mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
      mocked.listSyslogSources.mockResolvedValue([])
      render(<SyslogSourcesPanel integrationId={7} canManage />)
      const panel = await loadedPanel()
      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })

      fireEvent.submit(panel.querySelector("form")!)

      expect(await screen.findByRole("alert")).toHaveTextContent(/CIDR/i)
      expect(document.activeElement).toBe(screen.getByTestId("syslog-cidr"))
      expect(screen.getByTestId("syslog-cidr")).toHaveAttribute("aria-invalid", "true")
    })

    it("erro do servidor ao cadastrar aparece como alert assertivo (antes era um <p> mudo)", async () => {
      mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
      mocked.listSyslogSources.mockResolvedValue([])
      mocked.createSyslogSource.mockRejectedValue(new Error("CIDR já cadastrado por outra fonte"))
      render(<SyslogSourcesPanel integrationId={7} canManage />)
      await loadedPanel()
      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
      fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
      fireEvent.click(screen.getByTestId("syslog-create"))

      const alert = await screen.findByRole("alert")
      expect(alert).toHaveTextContent(/CIDR já cadastrado/)
      expect(alert).toHaveAttribute("aria-live", "assertive")
    })

    it("corrigir e reenviar limpa o erro anterior", async () => {
      mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
      mocked.listSyslogSources.mockResolvedValue([])
      mocked.createSyslogSource.mockResolvedValue(source)
      render(<SyslogSourcesPanel integrationId={7} canManage />)
      const panel = await loadedPanel()
      fireEvent.submit(panel.querySelector("form")!)
      await screen.findByRole("alert")

      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
      fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
      fireEvent.click(screen.getByTestId("syslog-create"))

      await waitFor(() => expect(mocked.createSyslogSource).toHaveBeenCalledTimes(1))
      expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    })
  })

  it("falha ao carregar não vira 'nenhuma fonte', e dá para tentar de novo", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockRejectedValueOnce(new Error("Banco indisponível")).mockResolvedValue([source])
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    expect(await screen.findByText("Banco indisponível")).toBeInTheDocument()
    expect(screen.queryByText(/Nenhuma fonte cadastrada/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByTestId("syslog-source-3")).toBeInTheDocument()
  })

  it("edita o fuso de uma fonte existente sem recriá-la", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([source])
    mocked.updateSyslogSource.mockResolvedValue({ ...source, timezone: "America/Sao_Paulo" })
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    expect((await screen.findByTestId("syslog-source-3")).textContent).toContain("fuso UTC")
    fireEvent.click(screen.getByRole("button", { name: "Editar a fonte fw-edge" }))
    expect(screen.getByTestId("syslog-name")).toHaveValue("fw-edge")
    expect(screen.getByTestId("syslog-name")).toHaveFocus()
    fireEvent.change(screen.getByTestId("syslog-timezone"), { target: { value: "America/Sao_Paulo" } })
    fireEvent.click(screen.getByRole("button", { name: "Salvar alterações" }))
    await waitFor(() => expect(screen.getByTestId("syslog-source-3").textContent).toContain("fuso America/Sao_Paulo"))
    expect(mocked.updateSyslogSource).toHaveBeenCalledWith(3, {
      name: "fw-edge", source_cidr: "10.0.5.7/32", listen_port: null, transport: "any", default_stream: "traffic",
      classifier: { rules: [{ when: "@fortigate", stream: "traffic" }] }, timezone: "America/Sao_Paulo",
    })
    expect(mocked.createSyslogSource).not.toHaveBeenCalled()
    expect(screen.getByRole("button", { name: "Editar a fonte fw-edge" })).toHaveFocus()
    expect(screen.getByTestId("syslog-name")).toHaveValue("")
  })

  it("tirar o TLS de uma fonte com certificado apaga o certificado junto", async () => {
    const tls: api.SyslogSource = { ...source, transport: "tls", client_cert: { sha256: "ab", subject: "CN=fw", expires_at: "2027-01-01T00:00:00Z" } }
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([tls])
    mocked.updateSyslogSource.mockResolvedValue(source)
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    fireEvent.click(await screen.findByRole("button", { name: "Editar a fonte fw-edge" }))
    expect(screen.getByText(/Já existe o certificado de CN=fw/)).toBeInTheDocument()
    fireEvent.click(screen.getByLabelText(/^Transporte/))
    fireEvent.click(await screen.findByRole("option", { name: "TCP" }))
    fireEvent.click(screen.getByRole("button", { name: "Salvar alterações" }))
    await waitFor(() => expect(mocked.updateSyslogSource).toHaveBeenCalledTimes(1))
    expect(mocked.updateSyslogSource.mock.calls[0][1]).toMatchObject({ transport: "tcp", client_cert_pem: "" })
  })

  it("aponta o fuso inválido no próprio campo, venha do navegador ou do servidor", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([])
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    await screen.findByText(/Nenhuma fonte cadastrada/)
    fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
    fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
    const tz = screen.getByTestId("syslog-timezone")
    fireEvent.change(tz, { target: { value: "Brasilia" } })
    fireEvent.click(screen.getByTestId("syslog-create"))
    expect(tz).toHaveAttribute("aria-invalid", "true")
    expect(tz).toHaveFocus()
    expect(tz).toHaveAccessibleDescription(/Fuso inválido/)
    expect(mocked.createSyslogSource).not.toHaveBeenCalled()

    // O servidor é mais estrito (diferencia maiúsculas): o erro dele cai no mesmo campo.
    mocked.createSyslogSource.mockRejectedValue(Object.assign(new Error("fuso inválido: america/sao_paulo"), { code: "syslog.invalid_timezone" }))
    fireEvent.change(tz, { target: { value: "america/sao_paulo" } })
    fireEvent.click(screen.getByTestId("syslog-create"))
    await waitFor(() => expect(tz).toHaveAccessibleDescription("fuso inválido: america/sao_paulo"))
    expect(screen.getByTestId("syslog-name")).toHaveValue("fw-edge") // nada a redigitar
  })

  it("remover pede confirmação com o nome da fonte", async () => {
    mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
    mocked.listSyslogSources.mockResolvedValue([source])
    mocked.deleteSyslogSource.mockResolvedValue(undefined)
    render(<SyslogSourcesPanel integrationId={7} canManage />)
    fireEvent.click(await screen.findByRole("button", { name: "Remover a fonte fw-edge" }))
    expect(screen.getByRole("alertdialog")).toHaveTextContent("fw-edge")
    expect(mocked.deleteSyslogSource).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId("syslog-delete-dialog-confirm"))
    await waitFor(() => expect(screen.queryByTestId("syslog-source-3")).not.toBeInTheDocument())
    expect(mocked.deleteSyslogSource).toHaveBeenCalledWith(3)
  })

  describe("fonte que chega por um agente", () => {
    const agents = [
      { id: 7, name: "Matriz", state: "online" },
      { id: 8, name: "Antigo", state: "revoked" },
    ] as api.Agent[]
    const viaAgent: api.SyslogSource = { ...source, agent_id: 7, agent_name: "Matriz" }

    beforeEach(() => {
      mocked.getIngestInfo.mockResolvedValue(info("push", ["traffic"]))
      mocked.listSyslogSources.mockResolvedValue([])
      mocked.listAgents.mockResolvedValue(agents)
    })

    const pickVia = async (option: string) => {
      fireEvent.click(screen.getByTestId("syslog-via"))
      fireEvent.click(await screen.findByRole("option", { name: option }))
    }

    it("mostra na lista por onde cada fonte chega", async () => {
      mocked.listSyslogSources.mockResolvedValue([viaAgent, { ...source, id: 4, listen_port: 514 }])
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      expect((await screen.findByTestId("syslog-source-3")).textContent).toContain("agente Matriznão se aplica")
      expect(screen.getByTestId("syslog-source-4").textContent).toContain("direto514")
    })

    it("com agente, esconde porta e certificado e manda o agente", async () => {
      mocked.createSyslogSource.mockResolvedValue(viaAgent)
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      await waitFor(() => expect(mocked.listAgents).toHaveBeenCalledWith(1, expect.anything()))
      fireEvent.change(await screen.findByLabelText(/Porta de escuta/), { target: { value: "514" } })
      fireEvent.click(screen.getByLabelText(/^Transporte/))
      fireEvent.click(await screen.findByRole("option", { name: "TLS" }))
      fireEvent.change(screen.getByLabelText(/Certificado de cliente/), { target: { value: "PEM" } })
      await pickVia("Agente Matriz")
      expect(screen.queryByLabelText(/Porta de escuta/)).toBeNull()
      expect(screen.queryByLabelText(/Certificado de cliente/)).toBeNull()
      expect(screen.getByText(/Qualquer rede é aceita/)).toBeInTheDocument()
      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
      fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.0.0/24" } })
      fireEvent.click(screen.getByTestId("syslog-create"))
      await waitFor(() => expect(mocked.createSyslogSource).toHaveBeenCalledTimes(1))
      const payload = mocked.createSyslogSource.mock.calls[0][0]
      expect(payload).toMatchObject({ agent_id: 7, listen_port: null, transport: "tls", source_cidr: "10.0.0.0/24" })
      expect(payload).not.toHaveProperty("client_cert_pem")
      expect(await screen.findByText(/Vale para os próximos eventos do agente/)).toBeInTheDocument()
    })

    it("não oferece agente revogado", async () => {
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      await screen.findByText(/Escolha um agente quando/)
      fireEvent.click(screen.getByTestId("syslog-via"))
      expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual(["Direto no CentralOps", "Agente Matriz"])
    })

    it("voltar uma fonte de agente para direto manda agent_id nulo", async () => {
      mocked.listSyslogSources.mockResolvedValue([viaAgent])
      mocked.updateSyslogSource.mockResolvedValue(source)
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      fireEvent.click(await screen.findByRole("button", { name: "Editar a fonte fw-edge" }))
      expect(screen.getByTestId("syslog-via")).toHaveTextContent("Agente Matriz")
      await pickVia("Direto no CentralOps")
      fireEvent.click(screen.getByRole("button", { name: "Salvar alterações" }))
      await waitFor(() => expect(mocked.updateSyslogSource).toHaveBeenCalledWith(3, expect.objectContaining({ agent_id: null })))
    })

    it("passar uma fonte com certificado para um agente apaga o certificado", async () => {
      mocked.listSyslogSources.mockResolvedValue([
        { ...source, transport: "tls", client_cert: { sha256: "ab", subject: "CN=fw", expires_at: "2027-01-01T00:00:00Z" } },
      ])
      mocked.updateSyslogSource.mockResolvedValue(viaAgent)
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      fireEvent.click(await screen.findByRole("button", { name: "Editar a fonte fw-edge" }))
      await pickVia("Agente Matriz")
      fireEvent.click(screen.getByRole("button", { name: "Salvar alterações" }))
      await waitFor(() =>
        expect(mocked.updateSyslogSource).toHaveBeenCalledWith(3, expect.objectContaining({ agent_id: 7, client_cert_pem: "", transport: "tls" })),
      )
    })

    it("falha ao carregar os agentes não impede a fonte direta nem diz que não há agente", async () => {
      mocked.listAgents.mockRejectedValueOnce(new Error("rede"))
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      await loadedPanel()
      expect(await screen.findByText("Não deu para carregar os agentes.")).toBeInTheDocument()
      expect(screen.queryByText(/não tem agente/)).not.toBeInTheDocument()
      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
      fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
      expect(screen.getByTestId("syslog-create")).toBeEnabled()
      fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
      expect(await screen.findByText(/Escolha um agente quando/)).toBeInTheDocument()
      expect(screen.getByTestId("syslog-name")).toHaveValue("fw-edge")
    })

    it("sem os agentes em mãos, a fonte em edição continua dizendo de qual agente é", async () => {
      mocked.listAgents.mockRejectedValue(new Error("rede"))
      mocked.listSyslogSources.mockResolvedValue([viaAgent])
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      fireEvent.click(await screen.findByRole("button", { name: "Editar a fonte fw-edge" }))
      expect(screen.getByTestId("syslog-via")).toHaveTextContent("Agente Matriz")
    })

    it("origem repetida aparece no campo da rede", async () => {
      mocked.createSyslogSource.mockRejectedValue(Object.assign(new Error("origem já usada por outra fonte"), { code: "syslog.origin_in_use" }))
      render(<SyslogSourcesPanel integrationId={7} organizationId={1} canManage />)
      await screen.findByText(/Nenhuma fonte cadastrada/)
      fireEvent.change(screen.getByTestId("syslog-name"), { target: { value: "fw-edge" } })
      fireEvent.change(screen.getByTestId("syslog-cidr"), { target: { value: "10.0.5.7/32" } })
      fireEvent.click(screen.getByTestId("syslog-create"))
      await waitFor(() => expect(screen.getByTestId("syslog-cidr")).toHaveAccessibleDescription("origem já usada por outra fonte"))
      expect(screen.getByTestId("syslog-cidr")).toHaveFocus()
    })
  })
})
