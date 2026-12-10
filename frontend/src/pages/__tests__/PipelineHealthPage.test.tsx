/**
 * Testes — PipelineHealthPage (composição-alvo da revisão de UI/UX, seção 8).
 *
 * Cobre os achados Altos (reproduzindo o defeito original):
 *   - falha de leitura vira "Sem leitura" com retry, nunca "Aguardando" com zeros;
 *   - o MOTIVO (stream parado, backlog, último erro) chega à tela;
 *   - veredito + ordem por severidade + destinos (breaker aberto) em "Exigem atenção";
 *   - caminho ao detalhe: drawer por etapas e registros filtrados;
 * e também: "Dados de" a partir de `cached_at`, auto-refresh/Atualizar
 * recarregando integrações E destinos, destinos em lote (sem N+1), filtros na
 * URL, ações em lote (pausar, reexecutar, testar) com confirmação, falha
 * parcial e permissão — e a pergunta de aceite da lição.
 */
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import PipelineHealthPage from "@/pages/PipelineHealthPage"
import * as api from "@/services/api"
import { useAuth } from "@/contexts/AuthContext"
import i18n from "@/i18n"
import { formatDateTime } from "@/lib/intl"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type {
  CollectionState,
  DestinationHealthItem,
  Integration,
  IntegrationPipelineHealth,
} from "@/types"

vi.mock("@/services/api")
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: vi.fn(),
  AuthProvider: ({ children }: { children: React.ReactNode }) => children,
}))

const mockedApi = vi.mocked(api)
const mockedUseAuth = vi.mocked(useAuth)

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

// ── fixtures ─────────────────────────────────────────────────────────────────

function integration(id: number, name: string, extra: Partial<Integration> = {}): Integration {
  return {
    id,
    organization_id: 10,
    organization_name: "Org Alpha",
    name,
    platform: "wazuh",
    is_active: true,
    is_authenticated: true,
    auth_status: "healthy",
    capabilities: [],
    ...extra,
  }
}

function health(id: number, extra: Partial<IntegrationPipelineHealth> = {}): IntegrationPipelineHealth {
  return {
    integration_id: id,
    status: "healthy",
    events_per_minute: 12,
    lag_seconds: 18,
    watermark_lag_seconds: 40,
    backlog_detected: false,
    last_error: null,
    last_success_at: "2026-12-09T12:00:00Z",
    mapped_field_ratio: 0.9,
    drift_count_24h: 0,
    quarantine_count_24h: 0,
    cached_at: "2026-12-09T12:00:00Z",
    stale_stream: null,
    stale_stream_lag_seconds: null,
    ...extra,
  }
}

const CACHED_AT = "2026-12-09T13:14:15Z"

const healthyInt = integration(1, "Wazuh Alpha")
// O incidente de ago/2026: "Indisponível" ao lado de "Última coleta há 18s".
const staleInt = integration(2, "Sophos Beta", { platform: "sophos", organization_id: 20, organization_name: "Org Beta" })
const newInt = integration(3, "Defender Novo")
const pausedInt = integration(4, "Okta Pausada", { collection_paused: true, collection_paused_at: "2026-12-09T10:00:00Z" })

const healthyH = health(1)
const staleH = health(2, {
  status: "unhealthy",
  lag_seconds: 18,
  stale_stream: "alerts",
  stale_stream_lag_seconds: 6 * 3600,
  watermark_lag_seconds: 6 * 3600,
  last_error: "HTTP 401 Unauthorized\nstack…",
  quarantine_count_24h: 7,
  drift_count_24h: 3,
})
const newH = health(3, { status: "unknown", lag_seconds: null, watermark_lag_seconds: null, last_success_at: null, events_per_minute: null })
const pausedH = health(4, { status: "paused", paused_at: "2026-12-09T10:00:00Z" })

const breakerOpen: DestinationHealthItem = {
  destination_id: "d-1",
  name: "Splunk HEC",
  kind: "splunk_hec",
  status: "unhealthy",
  enabled: true,
  breaker_state: "open",
  dlq_total: 4,
  dlq_24h: 4,
  eps: 0.5,
  bytes_per_min: null,
}
const okDest: DestinationHealthItem = {
  destination_id: "d-2",
  name: "Syslog Wazuh",
  kind: "syslog",
  status: "healthy",
  enabled: true,
  breaker_state: "closed",
  dlq_total: 0,
  dlq_24h: 0,
  eps: 2,
  bytes_per_min: 1000,
}

const streams: CollectionState[] = [
  {
    integration_id: 2,
    stream: "events",
    last_success_at: "2026-12-09T12:59:00Z",
    consecutive_failures: 0,
    events_collected_total: 10,
  },
  {
    integration_id: 2,
    stream: "alerts",
    last_success_at: "2026-12-09T07:00:00Z",
    last_error: "HTTP 401 Unauthorized",
    consecutive_failures: 5,
    events_collected_total: 3,
  },
]

const ALL_PERMS = ["integration.read", "integration.write", "integration.pause", "destination.read", "quarantine.read"]

function setAuth(permissions: string[] = ALL_PERMS, role = "admin") {
  mockedUseAuth.mockReturnValue({
    user: { id: "u1", username: "op", role, permissions },
    hasPermission: (p: string) => permissions.includes(p),
  } as never)
}

function setData({
  integrations = [healthyInt, staleInt, newInt, pausedInt],
  items = [healthyH, staleH, newH, pausedH],
  destinations = [breakerOpen, okDest],
}: {
  integrations?: Integration[]
  items?: IntegrationPipelineHealth[]
  destinations?: DestinationHealthItem[]
} = {}) {
  mockedApi.listIntegrations.mockResolvedValue(integrations)
  mockedApi.listPipelineHealthBatch.mockResolvedValue({ items, total: items.length, cached_at: CACHED_AT })
  mockedApi.listDestinationsHealth.mockResolvedValue({ total: destinations.length, items: destinations })
  mockedApi.listDestinations.mockResolvedValue([])
  mockedApi.listCollectionState.mockResolvedValue(streams)
  mockedApi.listPlatformsStreams.mockResolvedValue({ platforms: { wazuh: ["alerts", "events"], sophos: ["alerts", "events", "audit"] } })
}

function renderPage(initial = "/pipeline-health") {
  return renderWithDataRouter(<PipelineHealthPage />, { path: "/pipeline-health", initialEntries: [initial] })
}

async function ready() {
  await screen.findByTestId("pipeline-verdict")
}

beforeEach(() => {
  vi.clearAllMocks()
  setAuth()
  setData()
})

afterEach(() => {
  vi.useRealTimers()
})

// ── Resumo, motivo e ordem ───────────────────────────────────────────────────

describe("PipelineHealthPage — resumo e exigem atenção", () => {
  it("frase-veredito conta só o que exige atenção (Aguardando e Pausada ficam fora)", async () => {
    renderPage()
    await ready()
    expect(screen.getByTestId("pipeline-verdict")).toHaveTextContent("1 de 4 integrações exige atenção")
    expect(screen.getByTestId("pipeline-verdict")).toHaveTextContent("1 destino com problema")
    expect(screen.getByTestId("pipeline-counter-awaiting")).toHaveTextContent("Aguardando 1ª coleta1")
    expect(screen.getByTestId("pipeline-counter-paused")).toHaveTextContent("Pausada1")
  })

  it("mostra o MOTIVO do status: stream parado (antes `stale_stream` era descartado)", async () => {
    renderPage()
    await ready()
    const reason = screen.getByTestId("pipeline-reason-int:2")
    expect(reason).toHaveTextContent("Stream alerts parado há 6 h")
  })

  it("inclui o destino com breaker aberto em 'Exigem atenção', depois da integração indisponível de pior atraso", async () => {
    renderPage()
    await ready()
    const table = screen.getByTestId("pipeline-attention-table")
    const rows = within(table).getAllByTestId(/pipeline-attention-row-/)
    expect(rows.map((r) => r.getAttribute("data-testid"))).toEqual([
      "pipeline-attention-row-int:2",
      "pipeline-attention-row-dest:d-1",
    ])
    expect(within(rows[1]).getByText(/Circuit breaker aberto/)).toBeInTheDocument()
  })

  it("'Dados de' vem do `cached_at` do servidor, não do relógio do navegador", async () => {
    renderPage()
    await ready()
    const expected = formatDateTime(CACHED_AT, { hour: "2-digit", minute: "2-digit", second: "2-digit" })
    expect(screen.getByTestId("pipeline-data-time")).toHaveTextContent(`Dados de ${expected}`)
    expect(screen.getByTestId("pipeline-data-time")).toHaveTextContent("atualiza a cada 60 s")
  })

  it("links de contagem vão para Quarentena e Drift FILTRADOS (vendor = plataforma, não o id)", async () => {
    renderPage()
    await ready()
    expect(screen.getByTestId("pipeline-quarantine-link-2")).toHaveAttribute(
      "href",
      "/quarantine?integration_id=2&status=all",
    )
    expect(screen.getByTestId("pipeline-drift-link-2")).toHaveAttribute("href", "/drift?vendor=sophos&status=new")
    expect(screen.getByTestId("pipeline-quarantine-link-2")).toHaveAccessibleName(
      "Abrir 7 eventos em quarentena de Sophos Beta",
    )
  })
})

// ── Estados honestos ─────────────────────────────────────────────────────────

describe("PipelineHealthPage — estados honestos", () => {
  it("falha da leitura de saúde vira 'Sem leitura' com retry — nunca 'Aguardando coleta' com zeros", async () => {
    mockedApi.listPipelineHealthBatch.mockRejectedValueOnce(new Error("503 indisponível"))
    renderPage()
    await ready()

    expect(screen.getByTestId("pipeline-health-error")).toHaveTextContent("Não foi possível ler a saúde do pipeline")
    const table = screen.getByTestId("pipeline-integrations-table")
    // Pausada continua pausada (vem da integração); as demais: Sem leitura.
    expect(within(table).getAllByText("Sem leitura")).toHaveLength(3)
    expect(within(table).queryByText("Aguardando 1ª coleta")).not.toBeInTheDocument()
    // Nenhuma métrica sintética: sem "0" nas colunas de quarentena/drift.
    expect(within(screen.getByTestId("pipeline-row-1")).queryByText("0")).not.toBeInTheDocument()

    fireEvent.click(within(screen.getByTestId("pipeline-health-error")).getByRole("button", { name: "Tentar novamente" }))
    await waitFor(() => expect(screen.queryByTestId("pipeline-health-error")).not.toBeInTheDocument())
    expect(mockedApi.listPipelineHealthBatch).toHaveBeenCalledTimes(2)
  })

  it("integração ausente da leitura em lote é 'Sem leitura', não 'Aguardando 1ª coleta'", async () => {
    setData({ items: [healthyH, staleH, pausedH] })
    renderPage()
    await ready()
    expect(within(screen.getByTestId("pipeline-row-3")).getByText("Sem leitura")).toBeInTheDocument()
  })

  it("atualização que falha preserva o último dado e diz de quando ele é", async () => {
    renderPage()
    await ready()
    mockedApi.listPipelineHealthBatch.mockRejectedValueOnce(new Error("timeout"))
    fireEvent.click(screen.getByTestId("pipeline-refresh"))
    const notice = await screen.findByTestId("pipeline-health-error")
    expect(notice).toHaveTextContent("Não foi possível atualizar. Mostrando dados de")
    expect(screen.getByTestId("pipeline-reason-int:2")).toHaveTextContent("Stream alerts parado")
  })

  it("primeiro uso sem integrações explica como começar", async () => {
    setData({ integrations: [], items: [] })
    renderPage()
    expect(await screen.findByRole("heading", { level: 2, name: "Nenhuma integração para monitorar" })).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Ir para Integrações" })).toHaveAttribute("href", "/integrations")
  })

  it("sem permissão de destinos não chama a API (que redirecionaria) e diz por quê", async () => {
    setAuth(["integration.read"], "operator")
    renderPage()
    await ready()
    expect(mockedApi.listDestinationsHealth).not.toHaveBeenCalled()
    expect(screen.getByTestId("pipeline-destinations-no-access")).toBeInTheDocument()
  })
})

// ── Destinos, recarga e URL ──────────────────────────────────────────────────

describe("PipelineHealthPage — destinos, recarga e filtros", () => {
  it("destinos sempre visíveis, numa chamada em lote (acaba o N+1)", async () => {
    renderPage()
    await ready()
    expect(screen.getByTestId("pipeline-destinations-table")).toBeInTheDocument()
    expect(mockedApi.listDestinationsHealth).toHaveBeenCalledTimes(1)
    expect(mockedApi.getDestinationHealth).not.toHaveBeenCalled()
    // Unidade única: EPS do destino vira eventos/min (0,5 × 60 = 30).
    expect(within(screen.getByTestId("pipeline-destination-row-d-1")).getByText("30")).toBeInTheDocument()
  })

  it("'Atualizar' recarrega integrações, saúde E destinos sem desmontar as tabelas", async () => {
    renderPage()
    await ready()
    const table = screen.getByTestId("pipeline-integrations-table")
    fireEvent.click(screen.getByTestId("pipeline-refresh"))
    await waitFor(() => expect(mockedApi.listDestinationsHealth).toHaveBeenCalledTimes(2))
    expect(mockedApi.listIntegrations).toHaveBeenCalledTimes(2)
    expect(mockedApi.listPipelineHealthBatch).toHaveBeenCalledTimes(2)
    expect(screen.getByTestId("pipeline-integrations-table")).toBe(table)
  })

  it("auto-refresh a cada 60 s", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    renderPage()
    await ready()
    expect(mockedApi.listPipelineHealthBatch).toHaveBeenCalledTimes(1)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000)
    })
    expect(mockedApi.listPipelineHealthBatch).toHaveBeenCalledTimes(2)
    expect(mockedApi.listDestinationsHealth).toHaveBeenCalledTimes(2)
  })

  it("contador é filtro (aria-pressed) e o filtro vai para a URL", async () => {
    const { router } = renderPage()
    await ready()
    const counter = screen.getByTestId("pipeline-counter-paused")
    expect(counter).toHaveAttribute("aria-pressed", "false")
    fireEvent.click(counter)
    expect(counter).toHaveAttribute("aria-pressed", "true")
    expect(router.state.location.search).toBe("?status=paused")
    const table = screen.getByTestId("pipeline-integrations-table")
    expect(within(table).getByText("Okta Pausada")).toBeInTheDocument()
    expect(within(table).queryByText("Wazuh Alpha")).not.toBeInTheDocument()
    expect(screen.getByTestId("pipeline-active-filters")).toHaveTextContent("Pausada")
  })

  it("filtro de organização vem da URL e escopa o veredito", async () => {
    renderPage("/pipeline-health?org=10")
    await ready()
    expect(screen.getByTestId("pipeline-verdict")).toHaveTextContent("Nenhuma integração exige atenção")
    expect(screen.queryByTestId("pipeline-row-2")).not.toBeInTheDocument()
  })
})

// ── Pergunta de aceite da lição ──────────────────────────────────────────────

describe("PipelineHealthPage — pergunta de aceite", () => {
  it("aponta o primeiro atraso e abre os registros correspondentes", async () => {
    const { router } = renderPage()
    await ready()

    // 1. O problema sobe para o topo de "Exigem atenção", com o motivo.
    const firstRow = within(screen.getByTestId("pipeline-attention-table")).getAllByTestId(/pipeline-attention-row-/)[0]
    expect(firstRow).toHaveTextContent("Sophos Beta")

    // 2. Um clique abre o detalhe por etapas.
    fireEvent.click(within(firstRow).getByRole("button", { name: "Sophos Beta, abrir etapas" }))
    const drawer = await screen.findByTestId("pipeline-health-drawer")
    expect(router.state.location.search).toBe("?open=2")

    // 3. A etapa com o primeiro atraso está marcada, e o stream parado vem primeiro.
    const collection = within(drawer).getByTestId("pipeline-stage-collection")
    expect(collection).toHaveAttribute("data-first-delay", "true")
    expect(within(collection).getByText("Primeiro atraso")).toBeInTheDocument()
    const streamRows = await within(collection).findAllByTestId(/pipeline-stream-/)
    expect(streamRows[0]).toHaveAttribute("data-testid", "pipeline-stream-alerts")
    expect(within(streamRows[0]).getByText("parado")).toBeInTheDocument()

    // 4. Cada etapa abre os SEUS registros, filtrados.
    expect(within(drawer).getByTestId("pipeline-stage-link-quarantine")).toHaveAttribute(
      "href",
      "/quarantine?integration_id=2&status=all",
    )
    fireEvent.click(within(drawer).getByRole("link", { name: /Abrir registros da coleta/ }))
    await waitFor(() => expect(router.state.location.pathname).toBe("/integrations/2"))
    expect(router.state.location.search).toBe("?tab=pipeline-health")
  })

  it("drawer abre pela URL e fecha devolvendo o estado", async () => {
    const { router } = renderPage("/pipeline-health?open=2")
    await screen.findByTestId("pipeline-health-drawer")
    fireEvent.click(screen.getByRole("button", { name: "Fechar detalhes" }))
    await waitFor(() => expect(screen.queryByTestId("pipeline-health-drawer")).not.toBeInTheDocument())
    expect(router.state.location.search).toBe("")
  })
})

// ── Ações em lote ────────────────────────────────────────────────────────────

describe("PipelineHealthPage — ações em lote", () => {
  async function select(...names: string[]) {
    const table = screen.getByTestId("pipeline-integrations-table")
    for (const name of names) fireEvent.click(within(table).getByRole("checkbox", { name: `Selecionar ${name}` }))
  }

  it("Pausar: confirma com os nomes e o efeito; falha parcial lista o motivo e mantém só a falha selecionada", async () => {
    mockedApi.bulkPauseIntegrations.mockResolvedValue({
      processed: 2,
      updated: 1,
      unchanged: 0,
      errors: [{ id: 3, code: "not_collectable", message: "Esta integração não tem ciclo de coleta próprio para pausar." }],
      items: [],
    })
    renderPage()
    await ready()
    await select("Wazuh Alpha", "Defender Novo")
    fireEvent.click(screen.getByTestId("pipeline-bulk-pause"))

    const dialog = await screen.findByTestId("pipeline-bulk-confirm")
    expect(screen.getByText("Pausar a coleta de 2 integrações?")).toBeInTheDocument()
    expect(within(dialog).getByTestId("pipeline-bulk-confirm-names")).toHaveTextContent("Wazuh AlphaDefender Novo")
    expect(within(dialog).getByText(/Credencial, cursor e agendamento ficam intactos/)).toBeInTheDocument()
    expect(within(dialog).getByTestId("pipeline-bulk-confirm-confirm")).toHaveTextContent("Pausar coleta")
    fireEvent.click(within(dialog).getByTestId("pipeline-bulk-confirm-confirm"))

    await waitFor(() => expect(mockedApi.bulkPauseIntegrations).toHaveBeenCalledWith([1, 3]))
    const outcome = await screen.findByTestId("pipeline-bulk-outcome")
    expect(outcome).toHaveTextContent("Coleta pausada em 1 integração.")
    expect(outcome).toHaveTextContent("1 falhou.")
    fireEvent.click(within(outcome).getByRole("button", { name: /Mostrar falhas/ }))
    expect(within(outcome).getByText("Esta integração não tem ciclo de coleta próprio para pausar.")).toBeInTheDocument()
    expect(screen.getByTestId("bulk-action-bar-count")).toHaveTextContent("1 integração selecionada")
  })

  it("Pausar/Retomar ficam indisponíveis, com motivo, sem a permissão integration.pause", async () => {
    setAuth(["integration.read", "destination.read"], "operator")
    renderPage()
    await ready()
    await select("Wazuh Alpha")
    const pause = screen.getByTestId("pipeline-bulk-pause")
    expect(pause).toHaveAttribute("aria-disabled", "true")
    expect(pause).toHaveAccessibleDescription("Requer a permissão de pausar integrações.")
    fireEvent.click(pause)
    expect(screen.queryByTestId("pipeline-bulk-confirm")).not.toBeInTheDocument()
    expect(mockedApi.bulkPauseIntegrations).not.toHaveBeenCalled()
  })

  it("Reexecutar coleta: confirma com a contagem de streams; 'enfileirada' não é 'concluída' e recusas são listadas", async () => {
    mockedApi.bulkRunCollection.mockResolvedValue({
      processed: 2,
      enqueued_integrations: 1,
      enqueued_streams: 1,
      items: [
        {
          integration_id: 2,
          enqueued: [{ stream: "events", task_id: "t1", queue: "q" }],
          refused: [{ stream: "alerts", code: "enqueue_failed", message: "broker fora" }],
        },
      ],
      errors: [{ id: 4, code: "paused", message: "A coleta desta integração está pausada." }],
    })
    renderPage()
    await ready()
    await select("Sophos Beta", "Okta Pausada")
    fireEvent.click(screen.getByTestId("pipeline-bulk-run"))
    const dialog = await screen.findByTestId("pipeline-bulk-confirm")
    // Sophos tem 3 streams; a pausada não entra na conta.
    expect(await within(dialog).findByTestId("pipeline-bulk-run-streams")).toHaveTextContent("3 coletas serão enfileiradas.")
    expect(within(dialog).getByText(/1 integração pausada será recusada/)).toBeInTheDocument()
    fireEvent.click(within(dialog).getByTestId("pipeline-bulk-confirm-confirm"))

    const outcome = await screen.findByTestId("pipeline-bulk-outcome")
    expect(mockedApi.bulkRunCollection).toHaveBeenCalledWith([2, 4])
    expect(outcome).toHaveTextContent("1 coleta enfileirada em 1 integração(ões).")
    expect(outcome).toHaveTextContent("1 integração recusada.")
    expect(outcome).toHaveTextContent("Enfileirada não é concluída")
    expect(outcome).toHaveTextContent("Sophos Beta · alerts: broker fora")
  })

  it("Testar conexão: até 10 roda direto (fan-out), e um status ruim vira falha com motivo", async () => {
    mockedApi.testIntegrationConnection.mockImplementation(async (id: number) =>
      id === 2 ? { status: "error", details: { error: "token expirado" } } : { status: "healthy", details: {} },
    )
    renderPage()
    await ready()
    await select("Wazuh Alpha", "Sophos Beta")
    fireEvent.click(screen.getByTestId("pipeline-bulk-test"))
    expect(screen.queryByTestId("pipeline-bulk-confirm")).not.toBeInTheDocument()
    const outcome = await screen.findByTestId("pipeline-bulk-outcome")
    expect(mockedApi.testIntegrationConnection).toHaveBeenCalledTimes(2)
    expect(mockedApi.testIntegrationConnection).toHaveBeenCalledWith(1, expect.objectContaining({ redirectOnForbidden: false }))
    expect(outcome).toHaveTextContent("1 conexão respondeu.")
    fireEvent.click(within(outcome).getByRole("button", { name: /Mostrar falhas/ }))
    expect(within(outcome).getByText('O teste respondeu "error": token expirado')).toBeInTheDocument()
  })

  it("Testar conexão acima de 10 pede confirmação leve", async () => {
    const many = Array.from({ length: 11 }, (_, i) => integration(100 + i, `Int ${i}`))
    setData({ integrations: many, items: many.map((i) => health(i.id)), destinations: [] })
    mockedApi.testIntegrationConnection.mockResolvedValue({ status: "healthy", details: {} })
    renderPage()
    await ready()
    fireEvent.click(within(screen.getByTestId("pipeline-integrations-table")).getByRole("checkbox", { name: /Selecionar todas/ }))
    fireEvent.click(screen.getByTestId("pipeline-bulk-test"))
    const dialog = await screen.findByTestId("pipeline-bulk-confirm")
    expect(screen.getByText("Testar a conexão de 11 integrações?")).toBeInTheDocument()
    expect(within(dialog).getByText(/e mais 3/)).toBeInTheDocument()
    expect(mockedApi.testIntegrationConnection).not.toHaveBeenCalled()
  })

  it("destino em 'Exigem atenção' não é selecionável e explica por quê", async () => {
    renderPage()
    await ready()
    const destRow = screen.getByTestId("pipeline-attention-row-dest:d-1")
    const checkbox = within(destRow).getByRole("checkbox")
    expect(checkbox).toHaveAccessibleDescription("As ações em lote valem só para integrações.")
  })
})
