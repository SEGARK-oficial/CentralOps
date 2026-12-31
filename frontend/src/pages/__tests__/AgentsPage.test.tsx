import { act, fireEvent, screen, waitFor, within } from "@testing-library/react"
import { beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@/services/api")
vi.mock("@/contexts/PlatformContext", () => ({ usePlatform: vi.fn() }))

import * as api from "@/services/api"
import { makeAgent, makeDetail, makePendingAgent, minutesAgo, minutesAhead } from "@/components/agents/__tests__/agentFixtures"
import { usePlatform } from "@/contexts/PlatformContext"
import AgentsPage from "@/pages/AgentsPage"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type { Integration, Organization, ProviderPlatformRead } from "@/types"

const mocked = vi.mocked(api)
const setSelectedOrgId = vi.fn()

function withOrg(selectedOrgId: number | null) {
  vi.mocked(usePlatform).mockReturnValue({
    selectedOrgId,
    selectedOrganization: selectedOrgId ? ({ id: selectedOrgId, name: "Cliente A" } as Organization) : null,
    setSelectedOrgId,
  } as unknown as ReturnType<typeof usePlatform>)
}

const renderPage = (entry: string | { pathname: string; state?: unknown } = "/agents") =>
  renderWithDataRouter(<AgentsPage />, { path: "/agents", initialEntries: [entry as string] })

const pick = async (testId: string, option: string | RegExp) => {
  fireEvent.click(screen.getByTestId(testId))
  fireEvent.click(await screen.findByRole("option", { name: option }))
}

const fleet = [
  makeAgent({ id: 1, name: "Matriz" }),
  makeAgent({ id: 2, name: "Filial", state: "silent", last_seen_at: minutesAgo(90), events_per_min: 310 }),
  makeAgent({ id: 3, name: "Depósito", dropped_events: 18422, last_drop_at: minutesAgo(7), queue_bytes: 512 * 1024 ** 2, oldest_batch_age_s: 340 }),
  makePendingAgent({ id: 4, name: "Loja" }),
  makeAgent({ id: 5, name: "Antigo", state: "revoked" }),
]

beforeEach(() => {
  vi.clearAllMocks()
  withOrg(null)
  mocked.listAgents.mockResolvedValue(fleet)
  mocked.listOrganizations.mockResolvedValue([{ id: 3, name: "Cliente A" }, { id: 4, name: "Cliente B" }] as Organization[])
  mocked.listIntegrations.mockResolvedValue([
    { id: 12, name: "Firewall", platform: "fortinet_fortigate" },
    { id: 14, name: "Antivírus", platform: "sophos" },
  ] as Integration[])
  mocked.getProviderPlatforms.mockResolvedValue([
    { platform: "fortinet_fortigate", transport: "push", streams: [{ stream: "traffic" }, { stream: "event" }] },
    { platform: "sophos", transport: "pull", streams: [{ stream: "alerts" }] },
  ] as ProviderPlatformRead[])
})

describe("AgentsPage: lista", () => {
  it("põe primeiro quem pede ação e escreve o estado em texto", async () => {
    renderPage()
    await screen.findByText("Matriz")
    expect(screen.getAllByRole("article").map((c) => c.getAttribute("aria-label"))).toEqual(["Filial", "Depósito", "Matriz", "Loja", "Antigo"])
    expect(screen.getByTestId("agent-2")).toHaveTextContent("Sem sinal")
    expect(screen.getByTestId("agent-2")).toHaveTextContent("310no último sinal")
    expect(screen.getByTestId("agent-3")).toHaveTextContent("No arPerdeu eventos")
    expect(screen.getByTestId("agent-3")).toHaveTextContent("18.422 eventos")
    expect(screen.getByTestId("agent-3")).toHaveTextContent("512 MiB de 1 GiBlote mais antigo: 5 min")
    expect(screen.getByTestId("agent-4")).toHaveTextContent(/Aguardando instalaçãocódigo vale até/)
    expect(screen.getByRole("link", { name: "Matriz" })).toHaveAttribute("href", "/agents/1")
  })

  it("campo nulo é 'sem dado', e zero continua sendo zero", async () => {
    mocked.listAgents.mockResolvedValue([
      makeAgent({ id: 1, name: "Sem medida", events_per_min: null, queue_bytes: null, dropped_events: null, version: null }),
      makeAgent({ id: 2, name: "Parado", events_per_min: 0, queue_bytes: 0, dropped_events: 0 }),
    ])
    renderPage()
    const unmeasured = await screen.findByTestId("agent-1")
    expect(within(unmeasured).getAllByText("sem dado")).toHaveLength(4)
    expect(unmeasured).not.toHaveTextContent(/\b0\b(?!\.)|vazia|nenhum/)
    const idle = screen.getByTestId("agent-2")
    expect(idle).toHaveTextContent("Eventos por minuto0")
    expect(idle).toHaveTextContent("vazia")
    expect(idle).toHaveTextContent("nenhum")
    expect(idle).not.toHaveTextContent("sem dado")
  })

  it("código vencido aparece na linha de quem falta instalar", async () => {
    mocked.listAgents.mockResolvedValue([makePendingAgent({ enroll_expires_at: null })])
    renderPage()
    expect(await screen.findByTestId("agent-7")).toHaveTextContent("código vencido")
  })

  it("filtra por estado pela URL, com a contagem igual à lista", async () => {
    const { router } = renderPage()
    await screen.findByText("Matriz")
    await pick("agents-filter", "Precisam de atenção (2)")
    expect(screen.getAllByRole("article")).toHaveLength(2)
    expect(router.state.location.search).toBe("?state=attention")
    await pick("agents-filter", "Todos (5)")
    expect(screen.getAllByRole("article")).toHaveLength(5)
  })

  it("filtro sem resultado não diz que não há agentes", async () => {
    mocked.listAgents.mockResolvedValue([makeAgent()])
    renderPage("/agents?state=revoked")
    expect(await screen.findByText('Nenhum agente em "Revogado"')).toBeInTheDocument()
    expect(screen.queryByText("Nenhum agente cadastrado")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Ver todos os estados" }))
    expect(await screen.findByText("Matriz")).toBeInTheDocument()
  })

  it("usa o cliente escolhido no topo e oferece ver todos", async () => {
    withOrg(3)
    mocked.listAgents.mockResolvedValue([])
    renderPage()
    expect(await screen.findByText("Cliente A não tem agente")).toBeInTheDocument()
    expect(mocked.listAgents).toHaveBeenCalledWith(3, expect.anything())
    fireEvent.click(screen.getByRole("button", { name: "Ver todos os clientes" }))
    expect(setSelectedOrgId).toHaveBeenCalledWith(null)
  })
})

describe("AgentsPage: carregando, erro e vazio", () => {
  it("enquanto a resposta não chega, não afirma que está vazio", async () => {
    let answer: (v: api.Agent[]) => void = () => undefined
    mocked.listAgents.mockReturnValue(new Promise((r) => (answer = r)))
    renderPage()
    expect(screen.getByRole("status")).toBeInTheDocument()
    expect(screen.queryByText(/Nenhum agente/)).not.toBeInTheDocument()
    await act(async () => answer([]))
    expect(screen.getByText("Nenhum agente cadastrado")).toBeInTheDocument()
  })

  it("erro da API não vira lista vazia, e dá para tentar de novo", async () => {
    mocked.listAgents.mockRejectedValueOnce(new Error("Banco indisponível"))
    renderPage()
    expect(await screen.findByRole("alert")).toHaveTextContent("Não deu para carregar os agentesBanco indisponível")
    expect(screen.queryByText(/Nenhum agente/)).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByText("Matriz")).toBeInTheDocument()
  })

  it("falha ao atualizar mantém a lista e avisa de quando são os dados", async () => {
    renderPage()
    await screen.findByText("Matriz")
    mocked.listAgents.mockRejectedValue(new Error("rede"))
    fireEvent.click(screen.getByRole("button", { name: "Atualizar" }))
    expect(await screen.findByText("Não deu para atualizar")).toBeInTheDocument()
    expect(screen.getByText(/Os dados na tela são de \d/)).toBeInTheDocument()
    expect(screen.getByText("Matriz")).toBeInTheDocument()
  })
})

describe("AgentsPage: cadastro", () => {
  const created = {
    agent: makePendingAgent({ id: 9, name: "Nova" }),
    enroll_code: "coe_9_unico",
    enroll_expires_at: minutesAhead(60),
  }

  it("aponta o campo que falta, no próprio campo", async () => {
    renderPage()
    fireEvent.click(screen.getByTestId("agent-new"))
    fireEvent.click(await screen.findByTestId("agent-submit"))
    expect(screen.getByTestId("agent-name")).toHaveFocus()
    expect(screen.getByTestId("agent-name")).toHaveAccessibleDescription("Dê um nome ao agente.")
    fireEvent.change(screen.getByTestId("agent-name"), { target: { value: "Nova" } })
    fireEvent.click(screen.getByTestId("agent-submit"))
    expect(screen.getByTestId("agent-organization")).toHaveFocus()
    expect(screen.getByTestId("agent-organization")).toHaveAccessibleDescription("Escolha o cliente.")
    expect(mocked.createAgent).not.toHaveBeenCalled()
  })

  it("abre com o foco no nome e, ao fechar, devolve o foco ao botão", async () => {
    renderPage()
    const trigger = screen.getByTestId("agent-new")
    trigger.focus()
    fireEvent.click(trigger)
    await waitFor(() => expect(screen.getByTestId("agent-name")).toHaveFocus())
    fireEvent.keyDown(document, { key: "Escape" })
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument())
    await waitFor(() => expect(trigger).toHaveFocus())
  })

  it("só oferece integração que recebe por envio e manda o stream junto", async () => {
    mocked.createAgent.mockResolvedValue(created)
    mocked.getAgent.mockResolvedValue(makeDetail(created.agent))
    renderPage()
    fireEvent.click(screen.getByTestId("agent-new"))
    fireEvent.change(await screen.findByTestId("agent-name"), { target: { value: " Nova " } })
    await waitFor(() => expect(mocked.listOrganizations).toHaveBeenCalled())
    await pick("agent-organization", "Cliente A")
    await screen.findByText(/Recebe o que chegar de um equipamento sem fonte/)
    fireEvent.click(screen.getByTestId("agent-integration"))
    expect(screen.getAllByRole("option").map((o) => o.textContent)).toEqual(["Nenhuma", "Firewall"])
    fireEvent.click(screen.getByRole("option", { name: "Firewall" }))
    await pick("agent-stream", "event")
    fireEvent.click(screen.getByTestId("agent-submit"))
    await waitFor(() =>
      expect(mocked.createAgent).toHaveBeenCalledWith({ name: "Nova", organization_id: 3, default_integration_id: 12, default_stream: "event" }),
    )
  })

  it("sem integração padrão, não manda os campos", async () => {
    withOrg(3)
    mocked.createAgent.mockResolvedValue(created)
    renderPage()
    fireEvent.click(screen.getByTestId("agent-new"))
    fireEvent.change(await screen.findByTestId("agent-name"), { target: { value: "Nova" } })
    fireEvent.click(screen.getByTestId("agent-submit"))
    await waitFor(() => expect(mocked.createAgent).toHaveBeenCalledWith({ name: "Nova", organization_id: 3 }))
  })

  it("o código continua no passo a passo quando a lista recarrega, com sucesso ou com erro", async () => {
    withOrg(3)
    mocked.createAgent.mockResolvedValue(created)
    mocked.getAgent.mockResolvedValue(makeDetail(created.agent))
    renderPage()
    await screen.findByText("Matriz")
    fireEvent.click(screen.getByTestId("agent-new"))
    fireEvent.change(await screen.findByTestId("agent-name"), { target: { value: "Nova" } })
    const before = mocked.listAgents.mock.calls.length
    mocked.listAgents.mockResolvedValueOnce([...fleet, created.agent])
    fireEvent.click(screen.getByTestId("agent-submit"))
    expect(await screen.findByTestId("cmd-enroll")).toHaveTextContent("coe_9_unico")
    await waitFor(() => expect(mocked.listAgents.mock.calls.length).toBe(before + 1))
    expect(await screen.findByTestId("agent-9")).toBeInTheDocument()
    expect(screen.getByTestId("cmd-enroll")).toHaveTextContent("coe_9_unico")

    mocked.listAgents.mockRejectedValue(new Error("rede"))
    // O foco fica preso no Modal; a atualização vem do intervalo, aqui pelo botão por trás dele.
    fireEvent.click(screen.getByRole("button", { name: "Atualizar", hidden: true }))
    await screen.findByText("Não deu para atualizar")
    expect(screen.getByTestId("cmd-enroll")).toHaveTextContent("coe_9_unico")
  })

  it("erro ao salvar mantém o que foi digitado", async () => {
    withOrg(3)
    mocked.createAgent.mockRejectedValue(new Error("Já existe um agente com este nome"))
    renderPage()
    fireEvent.click(screen.getByTestId("agent-new"))
    fireEvent.change(await screen.findByTestId("agent-name"), { target: { value: "Matriz" } })
    fireEvent.click(screen.getByTestId("agent-submit"))
    expect(await screen.findByRole("alert")).toHaveTextContent("Já existe um agente com este nome")
    expect(screen.getByTestId("agent-name")).toHaveValue("Matriz")
    expect(screen.queryByTestId("agent-install")).not.toBeInTheDocument()
  })

  it("falha ao carregar as integrações não vira 'cliente sem integração'", async () => {
    withOrg(3)
    mocked.listIntegrations.mockRejectedValueOnce(new Error("rede"))
    renderPage()
    fireEvent.click(screen.getByTestId("agent-new"))
    const failure = await screen.findByText("Não deu para carregar as integrações.")
    expect(screen.queryByText(/não tem integração/)).not.toBeInTheDocument()
    fireEvent.click(within(failure).getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByText(/Recebe o que chegar de um equipamento sem fonte/)).toBeInTheDocument()
  })
})

it("mostra uma vez o aviso trazido do detalhe", async () => {
  const { router } = renderPage({ pathname: "/agents", state: { notice: "Matriz excluído." } })
  expect(await screen.findByText("Matriz excluído.")).toBeInTheDocument()
  await waitFor(() => expect(router.state.location.state).toBeNull())
  expect(router.state.location.pathname).toBe("/agents")
  fireEvent.click(screen.getByRole("button", { name: "Dispensar aviso" }))
  expect(screen.queryByText("Matriz excluído.")).not.toBeInTheDocument()
})
