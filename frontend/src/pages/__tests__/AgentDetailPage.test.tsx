import { fireEvent, screen, waitFor, within } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@/services/api")

import * as api from "@/services/api"
import { makeAgent, makeDetail, makePendingAgent, minutesAgo, minutesAhead } from "@/components/agents/__tests__/agentFixtures"
import AgentDetailPage from "@/pages/AgentDetailPage"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type { Integration, ProviderPlatformRead } from "@/types"

const mocked = vi.mocked(api)

const origin: api.AgentUnknownSource = { peer: "10.0.0.9", transport: "udp", events: 12840, last_seen_at: minutesAgo(1) }
const source: api.SyslogSource = {
  id: 3, organization_id: 3, integration_id: 12, platform: "fortinet_fortigate", name: "Firewall da borda", source_cidr: "10.0.5.0/24", listen_port: null,
  transport: "any", default_stream: "traffic", classifier: { rules: [] }, enabled: true, agent_id: 7, agent_name: "Matriz",
  created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-01T00:00:00Z",
}

const renderPage = () => renderWithDataRouter(<AgentDetailPage />, { path: "/agents/:id", initialEntries: ["/agents/7"] })

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getAgent.mockResolvedValue(makeDetail({ unknown_sources: [origin] }))
  mocked.listSyslogSourcesByAgent.mockResolvedValue([source])
  mocked.listIntegrations.mockResolvedValue([{ id: 12, name: "Firewall", platform: "fortinet_fortigate" }] as Integration[])
  mocked.getProviderPlatforms.mockResolvedValue([
    { platform: "fortinet_fortigate", transport: "push", streams: [{ stream: "traffic" }] },
  ] as ProviderPlatformRead[])
})

describe("AgentDetailPage: leitura", () => {
  it("mostra estado, números, servidor e fontes ligadas", async () => {
    renderPage()
    expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent("MatrizNo ar")
    expect(screen.getByText("1.234")).toBeInTheDocument()
    expect(screen.getByText("coletor-01")).toBeInTheDocument()
    expect(screen.getByText("Debian GNU/Linux 12 (bookworm)")).toBeInTheDocument()
    expect(screen.getByText("10.0.0.5")).toBeInTheDocument()
    const linked = await screen.findByTestId("agent-source-3")
    expect(linked).toHaveTextContent("Firewall da borda")
    await waitFor(() => expect(within(linked).getByRole("link", { name: "Firewall" })).toHaveAttribute("href", "/integrations/12"))
  })

  it("sem sinal: diz desde quando, o que conferir e que os números são antigos", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ state: "silent", last_seen_at: minutesAgo(180), events_per_min: 310 }))
    renderPage()
    expect(await screen.findByText("Sem sinal. O último foi há 3 horas.")).toBeInTheDocument()
    expect(screen.getByText("sudo systemctl status centralops-agent")).toBeInTheDocument()
    expect(screen.getAllByText("no último sinal").length).toBeGreaterThan(0)
  })

  it("registrado que nunca deu sinal não inventa uma hora", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ state: "silent", last_seen_at: null, last_event_at: null }))
    renderPage()
    expect(await screen.findByText("Registrado, mas nunca deu sinal")).toBeInTheDocument()
  })

  it("nulo é 'sem dado', não zero", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ events_per_min: null, queue_bytes: null, dropped_events: null, os_name: null }))
    renderPage()
    await screen.findByText("Funcionamento")
    expect(screen.getAllByText("sem dado")).toHaveLength(4)
    expect(screen.queryByText("vazia")).not.toBeInTheDocument()
  })

  it("aguardando instalação: não mostra números que não existem", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail(makePendingAgent()))
    renderPage()
    expect(await screen.findByText("Falta instalar o agente")).toBeInTheDocument()
    expect(screen.queryByText("Funcionamento")).not.toBeInTheDocument()
    expect(screen.queryByText("sem dado")).not.toBeInTheDocument()
  })

  it("agente que não existe não oferece tentar de novo", async () => {
    mocked.getAgent.mockRejectedValue(Object.assign(new Error("not found"), { statusCode: 404 }))
    renderPage()
    expect(await screen.findByText("Agente não encontrado")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Tentar novamente" })).not.toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Voltar para Agentes" })).toHaveAttribute("href", "/agents")
  })

  it("falha ao carregar dá para tentar de novo", async () => {
    mocked.getAgent.mockRejectedValueOnce(new Error("Banco indisponível"))
    renderPage()
    expect(await screen.findByText("Banco indisponível")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByText("coletor-01")).toBeInTheDocument()
  })

  it("falha nas fontes ligadas não vira 'nenhuma fonte'", async () => {
    mocked.listSyslogSourcesByAgent.mockRejectedValue(new Error("rede"))
    renderPage()
    expect(await screen.findByText("Não deu para carregar as fontes")).toBeInTheDocument()
    expect(screen.queryByText(/Nenhuma fonte ligada/)).not.toBeInTheDocument()
  })
})

describe("AgentDetailPage: origens sem cadastro", () => {
  it("lista IP, transporte, quantidade e último evento", async () => {
    renderPage()
    const row = await screen.findByTestId("origin-10.0.0.9")
    expect(row).toHaveTextContent("10.0.0.9 UDP")
    expect(row).toHaveTextContent("12.840 eventos, último: há 1 minuto")
  })

  it("abre o cadastro já com o IP, o transporte e o agente, e salva", async () => {
    mocked.createSyslogSource.mockResolvedValue({ ...source, id: 50, name: "Switch", source_cidr: "10.0.0.9/32" })
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Cadastrar fonte para 10.0.0.9" }))
    const dialog = await screen.findByRole("dialog", { name: "Cadastrar fonte para 10.0.0.9" })
    expect(await within(dialog).findByTestId("syslog-cidr")).toHaveValue("10.0.0.9/32")
    expect(within(dialog).getByTestId("syslog-via")).toHaveTextContent("Agente Matriz")
    fireEvent.change(within(dialog).getByTestId("syslog-name"), { target: { value: "Switch" } })
    fireEvent.click(within(dialog).getByTestId("syslog-create"))
    await waitFor(() =>
      expect(mocked.createSyslogSource).toHaveBeenCalledWith(
        expect.objectContaining({ integration_id: 12, name: "Switch", source_cidr: "10.0.0.9/32", transport: "udp", agent_id: 7, listen_port: null }),
      ),
    )
    expect(await screen.findByText(/Fonte Switch cadastrada/)).toBeInTheDocument()
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole("heading", { name: "Fontes ligadas a este agente" })).toHaveFocus())
    expect(mocked.listSyslogSourcesByAgent.mock.calls.length).toBeGreaterThan(1)
  })

  it("origem que já ganhou fonte não oferece cadastrar de novo", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ unknown_sources: [{ ...origin, peer: "10.0.5.7" }] }))
    renderPage()
    const row = await screen.findByTestId("origin-10.0.5.7")
    expect(await within(row).findByText("já tem fonte")).toBeInTheDocument()
    expect(within(row).queryByRole("button", { name: /Cadastrar fonte/ })).not.toBeInTheDocument()
  })

  it("com integração padrão, explica para onde vai o que não casa", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ default_integration_id: 12, default_integration_name: "Firewall", default_stream: "traffic" }))
    renderPage()
    expect(await screen.findByText("O que chega sem fonte cadastrada vai para Firewall, a integração padrão.")).toBeInTheDocument()
  })

  it("cliente sem integração que receba syslog: diz o que fazer", async () => {
    mocked.listIntegrations.mockResolvedValue([])
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Cadastrar fonte para 10.0.0.9" }))
    expect(await screen.findByText(/ainda não tem integração que receba syslog/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Abrir Integrações" })).toHaveAttribute("href", "/integrations")
  })
})

describe("AgentDetailPage: ações", () => {
  it("edita só o que mudou, e tirar a integração padrão tira o stream", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ default_integration_id: 12, default_integration_name: "Firewall", default_stream: "traffic" }))
    mocked.updateAgent.mockResolvedValue(makeAgent({ name: "Matriz" }))
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Editar" }))
    expect(await screen.findByTestId("agent-integration")).toHaveTextContent("Firewall")
    fireEvent.click(screen.getByTestId("agent-integration"))
    fireEvent.click(await screen.findByRole("option", { name: "Nenhuma" }))
    fireEvent.click(screen.getByTestId("agent-submit"))
    await waitFor(() => expect(mocked.updateAgent).toHaveBeenCalledWith(7, { default_integration_id: null, default_stream: null }))
    expect(await screen.findByText("Matriz atualizado.")).toBeInTheDocument()
  })

  it("abrir e salvar sem mudar nada não troca a integração padrão", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ default_integration_id: 99, default_integration_name: "Desativada", default_stream: "antigo" }))
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Editar" }))
    expect(await screen.findByTestId("agent-integration")).toHaveTextContent("Desativada")
    fireEvent.click(screen.getByTestId("agent-submit"))
    expect(await screen.findByText("Matriz atualizado.")).toBeInTheDocument()
    expect(mocked.updateAgent).not.toHaveBeenCalled()
  })

  it("gera código novo e abre o passo a passo", async () => {
    mocked.createAgentEnrollCode.mockResolvedValue({ enroll_code: "coe_7_novo", enroll_expires_at: minutesAhead(60) })
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Gerar código novo" }))
    expect(await screen.findByTestId("cmd-enroll")).toHaveTextContent("coe_7_novo")
    expect(screen.getByText(/O agente atual continua funcionando/)).toBeInTheDocument()
  })

  it("revogar diz a consequência antes de agir", async () => {
    mocked.revokeAgent.mockResolvedValue(makeAgent({ state: "revoked" }))
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Revogar" }))
    const dialog = screen.getByRole("alertdialog", { name: "Revogar Matriz?" })
    expect(dialog).toHaveTextContent(/para de entregar na hora.+guarda os eventos no disco do servidor até o limite/)
    expect(mocked.revokeAgent).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole("button", { name: "Revogar agente" }))
    await waitFor(() => expect(mocked.revokeAgent).toHaveBeenCalledWith(7))
    expect(await screen.findByText("Matriz revogado.")).toBeInTheDocument()
  })

  it("agente revogado não oferece revogar de novo", async () => {
    mocked.getAgent.mockResolvedValue(makeDetail({ state: "revoked", revoked_at: minutesAgo(5) }))
    renderPage()
    expect(await screen.findByText(/Agente revogado em/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Revogar" })).not.toBeInTheDocument()
  })

  it("excluir com fonte ligada vira uma frase que diz o que fazer", async () => {
    mocked.deleteAgent.mockRejectedValue(Object.assign(new Error("agents.has_sources"), { statusCode: 409, code: "agents.has_sources" }))
    renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Excluir" }))
    fireEvent.click(screen.getByTestId("agent-delete-dialog-confirm"))
    const alert = await screen.findByRole("alert")
    expect(alert).toHaveTextContent(/ainda tem fontes ligadas.+mude "Por onde chega" ou remova a fonte/)
    expect(alert).not.toHaveTextContent("agents.has_sources")
    expect(screen.getByRole("alertdialog")).toBeInTheDocument()
  })

  it("excluir volta para a lista com o aviso", async () => {
    mocked.deleteAgent.mockResolvedValue(undefined)
    const { router } = renderPage()
    fireEvent.click(await screen.findByRole("button", { name: "Excluir" }))
    fireEvent.click(screen.getByTestId("agent-delete-dialog-confirm"))
    await waitFor(() => expect(router.state.location.pathname).toBe("/agents"))
    expect(router.state.location.state).toEqual({ notice: "Matriz excluído." })
  })
})
