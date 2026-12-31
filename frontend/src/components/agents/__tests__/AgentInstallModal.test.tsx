/**
 * Passo a passo de instalação: o código só existe aqui, então nada que
 * recarregue pode tirá-lo da tela, e "no ar" só vale para quem usou ESTE código.
 */
import { act, fireEvent, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"

vi.mock("@/services/api")

import * as api from "@/services/api"
import { AgentInstallModal, type InstallSession } from "../AgentInstallModal"
import { makeAgent, makeDetail, makePendingAgent, minutesAhead } from "./agentFixtures"

const mocked = vi.mocked(api)
/** O teste roda em http; o comando sai em https, o único que o agente aceita. */
const HTTPS_ORIGIN = window.location.origin.replace("http://", "https://")

const session = (overrides: Partial<InstallSession> = {}): InstallSession => ({
  agent: makePendingAgent(),
  enroll_code: "coe_7_primeiro",
  enroll_expires_at: minutesAhead(60),
  ...overrides,
})

const flush = (ms = 0) => act(() => vi.advanceTimersByTimeAsync(ms))
const progress = () => screen.getByTestId("install-progress")

describe("AgentInstallModal", () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.useFakeTimers()
    mocked.getAgent.mockResolvedValue(makeDetail(makePendingAgent()))
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it("mostra os comandos com a origem do navegador, o código, o prazo e o aviso de uma vez só", async () => {
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    expect(screen.getByRole("dialog", { name: "Instalar Matriz" })).toBeInTheDocument()
    expect(screen.getByTestId("cmd-install")).toHaveTextContent("sudo apt install ./centralops-agent_*_linux_amd64.deb")
    expect(screen.getByTestId("cmd-enroll").textContent).toBe(`sudo centralops-agent enroll --url ${HTTPS_ORIGIN} --code coe_7_primeiro`)
    expect(screen.getByTestId("cmd-start")).toHaveTextContent("sudo systemctl enable --now centralops-agent")
    expect(screen.getByTestId("enroll-deadline")).toHaveTextContent(/vale até .+faltam 60 minutos.+só desta vez/)
    expect(screen.getByRole("link", { name: /Abrir downloads/ })).toHaveAttribute("href", "https://github.com/SEGARK-oficial/centralops-agent/releases/latest")
    expect(progress()).toHaveTextContent("Aguardando o registro")
  })

  it("troca o pacote conforme o sistema e o processador", async () => {
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    fireEvent.click(screen.getByTestId("install-distro"))
    fireEvent.click(screen.getByRole("option", { name: "RHEL ou Rocky Linux" }))
    fireEvent.click(screen.getByTestId("install-arch"))
    fireEvent.click(screen.getByRole("option", { name: /arm64/ }))
    expect(screen.getByTestId("cmd-install")).toHaveTextContent("sudo dnf install ./centralops-agent_*_linux_arm64.rpm")
    expect(screen.getByText("centralops-agent_<versão>_linux_arm64.rpm")).toBeInTheDocument()
  })

  it("consulta o agente até ele aparecer no ar e para de consultar", async () => {
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    mocked.getAgent.mockResolvedValue(makeDetail({ state: "silent", enrolled_at: "2026-12-31T12:00:00Z", last_seen_at: null }))
    await flush(5000)
    expect(progress()).toHaveTextContent("Agente registrado. Falta iniciar o serviço.")
    mocked.getAgent.mockResolvedValue(makeDetail({ state: "online", enrolled_at: "2026-12-31T12:00:00Z", hostname: "coletor-01" }))
    await flush(5000)
    expect(progress()).toHaveTextContent("O agente está no ar em coletor-01.")
    const calls = mocked.getAgent.mock.calls.length
    await flush(20000)
    expect(mocked.getAgent.mock.calls.length).toBe(calls)
    expect(screen.getByRole("button", { name: "Concluir" })).toBeInTheDocument()
  })

  it("falha na consulta não apaga o código nem as instruções", async () => {
    mocked.getAgent.mockRejectedValue(new Error("rede"))
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    expect(screen.getByTestId("cmd-enroll")).toHaveTextContent("coe_7_primeiro")
    expect(progress()).toHaveTextContent(/Não deu para consultar/)
  })

  it("numa reinstalação, o agente antigo no ar não conta como instalado", async () => {
    const before = makeAgent({ state: "online", enrolled_at: "2026-12-01T10:00:00Z" })
    mocked.getAgent.mockResolvedValue(makeDetail(before))
    render(<AgentInstallModal session={session({ agent: before })} onClose={vi.fn()} />)
    await flush(5000)
    expect(screen.getByText(/O agente atual continua funcionando/)).toBeInTheDocument()
    expect(progress()).toHaveAttribute("data-progress", "waiting")
    mocked.getAgent.mockResolvedValue(makeDetail({ ...before, enrolled_at: "2026-12-31T12:00:00Z" }))
    await flush(5000)
    expect(progress()).toHaveAttribute("data-progress", "online")
  })

  it("código vencido some da tela e dá lugar a gerar outro", async () => {
    mocked.createAgentEnrollCode.mockResolvedValue({ enroll_code: "coe_7_segundo", enroll_expires_at: minutesAhead(120) })
    render(<AgentInstallModal session={session({ enroll_expires_at: minutesAhead(2) })} onClose={vi.fn()} />)
    await flush()
    expect(screen.getByTestId("enroll-deadline")).toHaveTextContent("faltam 2 minutos")
    await flush(2 * 60_000 + 1000)
    expect(screen.getByText("O código venceu")).toBeInTheDocument()
    expect(screen.queryByTestId("cmd-enroll")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Gerar outro código" }))
    await flush()
    expect(mocked.createAgentEnrollCode).toHaveBeenCalledWith(7)
    expect(screen.getByTestId("cmd-enroll")).toHaveTextContent("coe_7_segundo")
    expect(screen.getByText(/Código novo gerado/)).toBeInTheDocument()
  })

  it("falha ao gerar outro código mantém o atual e diz o motivo", async () => {
    mocked.createAgentEnrollCode.mockRejectedValue(new Error("Banco indisponível"))
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    fireEvent.click(screen.getByRole("button", { name: "Gerar outro código" }))
    await flush()
    expect(screen.getByRole("alert")).toHaveTextContent("Banco indisponível")
    expect(screen.getByTestId("cmd-enroll")).toHaveTextContent("coe_7_primeiro")
  })

  it("copia o comando inteiro", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: { writeText } }))
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    fireEvent.click(screen.getByRole("button", { name: "Copiar o comando de registro" }))
    await flush()
    expect(writeText).toHaveBeenCalledWith(`sudo centralops-agent enroll --url ${HTTPS_ORIGIN} --code coe_7_primeiro`)
    expect(screen.getAllByText("Copiado").length).toBeGreaterThan(0)
  })

  it("quando o navegador não copia, diz isso e deixa o comando selecionado", async () => {
    vi.stubGlobal("navigator", Object.assign(Object.create(navigator), { clipboard: undefined }))
    render(<AgentInstallModal session={session()} onClose={vi.fn()} />)
    await flush()
    fireEvent.click(screen.getByRole("button", { name: "Copiar o comando que inicia o serviço" }))
    await flush()
    expect(screen.getByText(/O navegador não deixou copiar/)).toBeInTheDocument()
    expect(window.getSelection()?.toString()).toBe("sudo systemctl enable --now centralops-agent")
    expect(screen.queryByText("Copiado")).not.toBeInTheDocument()
  })
})
