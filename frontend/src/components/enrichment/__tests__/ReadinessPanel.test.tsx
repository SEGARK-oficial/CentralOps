/**
 * Painel de prontidão — a aba que responde "está funcionando aqui?".
 *
 * O que estes testes protegem é a diferença entre um painel que ORIENTA e uma
 * lista de alarmes. Em ordem:
 *
 * 1. O passo bloqueado leva a uma ação, e a ação sabe se o operador consegue
 *    executá-la (um admin de organização não abre a tela de instalação).
 * 2. O que não se aplica à organização aparece em silêncio, sem cor de alerta.
 * 3. Métricas e falhas recentes são complemento: se elas falharem, o painel
 *    ainda responde a pergunta principal.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest"
import { ReadinessPanel } from "@/components/enrichment/ReadinessPanel"
import * as api from "@/services/api"
import type { EnrichmentReadiness } from "@/services/api"
import i18n from "@/i18n"

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

const navigate = vi.fn()
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>(
    "react-router-dom",
  )
  return { ...actual, useNavigate: () => navigate }
})

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const readyBase: EnrichmentReadiness = {
  organization_id: 1,
  ready: true,
  steps: [],
  active_policy_name: "contexto-de-ativo",
}

function mount(readiness: Partial<EnrichmentReadiness> = {}) {
  mockedApi.getEnrichmentReadiness.mockResolvedValue({ ...readyBase, ...readiness })
  return render(
    <MemoryRouter>
      <ReadinessPanel organizations={[{ id: 1, name: "Acme" }]} selectedOrgId={1} />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  mockedApi.getEnrichmentMetrics.mockResolvedValue({
    organization_id: 1,
    range_minutes: 60,
    policy_name: "contexto-de-ativo",
    rules: [],
  })
  mockedApi.getEnrichmentActivity.mockResolvedValue({
    organization_id: 1,
    entries: [],
  })
})

describe("ReadinessPanel", () => {
  it("diz que está pronto e nomeia a política que vale", async () => {
    mount()
    expect(await screen.findByText(/Tudo pronto nesta organização/i)).toBeInTheDocument()
    expect(screen.getByText(/contexto-de-ativo/)).toBeInTheDocument()
  })

  it("mostra o passo bloqueado com o motivo e a ação", async () => {
    mount({
      ready: false,
      steps: [
        {
          key: "cache_l2",
          status: "blocked",
          title: "Cache L2 dedicado (Redis)",
          detail: "Não configurado, e esta organização usa virustotal.",
          blocking: true,
          action: {
            label: "Configuração › Enriquecimento",
            route: "/config?tab=enrichment",
            scope: "global",
          },
        },
      ],
    })

    const step = await screen.findByTestId("readiness-step-cache_l2")
    expect(step).toHaveTextContent("virustotal")
    // Marca que o admin de organização não resolve sozinho: mandá-lo a uma
    // tela que ele não abre é pior do que não sugerir nada.
    expect(step).toHaveTextContent(/requer administrador global/i)
  })

  it("navega para outra página pelo router e para outra aba por callback", async () => {
    const onNavigateTab = vi.fn()
    mockedApi.getEnrichmentReadiness.mockResolvedValue({
      ...readyBase,
      ready: false,
      steps: [
        {
          key: "cache_l2",
          status: "blocked",
          title: "Cache",
          detail: "d",
          blocking: true,
          action: { label: "Ir para config", route: "/config?tab=enrichment", scope: "global" },
        },
        {
          key: "tables",
          status: "blocked",
          title: "Tabelas",
          detail: "d",
          blocking: true,
          action: { label: "Abrir tabelas", route: "/enrichment/tables", scope: "org" },
        },
        {
          // Formato antigo: link salvo ou API anterior à aba virar rota.
          key: "sources",
          status: "blocked",
          title: "Fontes",
          detail: "d",
          blocking: true,
          action: { label: "Abrir fontes", route: "/enrichment?tab=sources", scope: "org" },
        },
      ],
    })
    render(
      <MemoryRouter>
        <ReadinessPanel
          organizations={[{ id: 1, name: "Acme" }]}
          selectedOrgId={1}
          onNavigateTab={onNavigateTab}
        />
      </MemoryRouter>,
    )

    fireEvent.click(await screen.findByRole("button", { name: "Ir para config" }))
    expect(navigate).toHaveBeenCalledWith("/config?tab=enrichment")

    // Aba da MESMA página é troca local: recarregar o que já está em memória
    // seria desperdício e piscaria a tela.
    fireEvent.click(screen.getByRole("button", { name: "Abrir tabelas" }))
    expect(onNavigateTab).toHaveBeenCalledWith("tables")
    fireEvent.click(screen.getByRole("button", { name: "Abrir fontes" }))
    expect(onNavigateTab).toHaveBeenCalledWith("sources")
    expect(navigate).toHaveBeenCalledTimes(1)
  })

  it("o que não se aplica à organização não vira alerta", async () => {
    mount({
      steps: [
        {
          key: "cache_l2",
          status: "not_applicable",
          title: "Cache L2 dedicado (Redis)",
          detail: "Nenhuma regra desta organização usa enricher por lote.",
          blocking: false,
          action: null,
        },
      ],
    })

    const step = await screen.findByTestId("readiness-step-cache_l2")
    // Sem ação: não há o que o operador faça, e oferecer um botão seria
    // convidá-lo a mexer no que não está quebrado.
    expect(step.querySelector("button")).toBeNull()
    expect(await screen.findByText(/Tudo pronto nesta organização/i)).toBeInTheDocument()
  })

  it("responde a pergunta principal mesmo com métricas e falhas indisponíveis", async () => {
    // Prontidão é a promessa da tela; o resto é complemento. Derrubar o painel
    // inteiro porque o contador não respondeu trocaria uma resposta parcial por
    // nenhuma resposta. Mas "não consegui ler" não pode virar "nenhuma falha".
    mockedApi.getEnrichmentMetrics.mockRejectedValueOnce(new Error("obs fora do ar"))
    mockedApi.getEnrichmentActivity.mockRejectedValueOnce(new Error("obs fora do ar"))
    mount()

    expect(await screen.findByText(/Tudo pronto nesta organização/i)).toBeInTheDocument()
    const valor = screen.getByTestId("readiness-value")
    const falhas = screen.getByTestId("readiness-failures")
    expect(valor).toHaveTextContent(/Não foi possível carregar/i)
    expect(falhas).toHaveTextContent(/Não foi possível carregar/i)
    expect(falhas).not.toHaveTextContent(/Nenhuma falha/i)

    // Tentar de novo age só no bloco que falhou.
    const retry = within(falhas).getByRole("button", { name: /Tentar novamente/i })
    retry.focus()
    fireEvent.click(retry)
    await waitFor(() => expect(falhas).toHaveTextContent(/Nenhuma falha/i))
    // O botão sumiu com o aviso; quem usa teclado continua no mesmo bloco.
    expect(within(falhas).getByRole("heading")).toHaveFocus()
    expect(mockedApi.getEnrichmentReadiness).toHaveBeenCalledTimes(1)
  })

  it("servidor que avisa que não leu os contadores também não vira zero", async () => {
    mockedApi.getEnrichmentMetrics.mockResolvedValue({
      organization_id: 1,
      range_minutes: 60,
      policy_name: "p",
      available: false,
      rules: [],
    })
    mount()
    await waitFor(() =>
      expect(screen.getByTestId("readiness-value")).toHaveTextContent(/Não foi possível carregar/i),
    )
  })

  it.each([
    ["attention", "warning", /atenção/i],
    ["blocked", "blocked", /1 passo impede/i],
  ] as const)("estado %s nunca sai como pronto", async (state, status, texto) => {
    mount({
      ready: state === "attention",
      state,
      steps: [
        {
          key: "lookups",
          status,
          title: "Consultas",
          detail: "Todas as 12 tentativas de vt-prod falharam.",
          blocking: state === "blocked",
          action: null,
        },
      ],
    })
    const veredito = await screen.findByTestId("readiness-verdict")
    expect(veredito).toHaveTextContent(texto)
    expect(screen.queryByText(/Tudo pronto nesta organização/i)).not.toBeInTheDocument()
    expect(screen.getByTestId("readiness-step-lookups")).toHaveAttribute("data-status", status)
  })

  it("sem evento ainda é estado próprio: nem verde, nem alerta", async () => {
    mount({
      state: "attention",
      steps: [
        {
          key: "lookups",
          status: "no_data",
          title: "Consultas",
          detail: "Nenhuma consulta registrada na última hora.",
          blocking: false,
          action: null,
        },
      ],
    })
    expect(await screen.findByTestId("readiness-verdict")).toHaveTextContent(/ainda sem prova/i)
    expect(screen.queryByText(/Tudo pronto nesta organização/i)).not.toBeInTheDocument()
  })

  it("mostra ErrorState quando a própria prontidão falha", async () => {
    mockedApi.getEnrichmentReadiness.mockRejectedValue(new Error("sem permissão"))
    render(
      <MemoryRouter>
        <ReadinessPanel organizations={[{ id: 1, name: "Acme" }]} selectedOrgId={1} />
      </MemoryRouter>,
    )
    expect(await screen.findByText(/sem permissão/i)).toBeInTheDocument()
  })

  it("consulta a organização do filtro global, não a primeira da lista", async () => {
    // Num MSP as duas divergem, e reportar a saúde de um tenant enquanto o
    // resto da tela fala de outro é o pior desfecho possível deste painel.
    mockedApi.getEnrichmentReadiness.mockResolvedValue(readyBase)
    render(
      <MemoryRouter>
        <ReadinessPanel
          organizations={[
            { id: 1, name: "Matriz" },
            { id: 7, name: "Filial" },
          ]}
          selectedOrgId={7}
        />
      </MemoryRouter>,
    )
    await waitFor(() =>
      expect(mockedApi.getEnrichmentReadiness).toHaveBeenCalledWith({
        organization_id: 7,
      }),
    )
  })

  it("sem regra, diz que não há regra em vez de mostrar uma fileira de zeros", async () => {
    mount()
    await screen.findByText(/Tudo pronto nesta organização/i)
    expect(screen.queryByTestId("readiness-value-summary")).not.toBeInTheDocument()
  })

  it("responde por regra se vale a pena, sem média que esconda a regra que não acha nada", async () => {
    // A média dava "45% de acerto" para uma regra boa, uma muda e uma que só
    // falha. Cada uma pede uma ação diferente.
    mockedApi.getEnrichmentMetrics.mockResolvedValue({
      organization_id: 1,
      range_minutes: 60,
      policy_id: "p1",
      policy_name: "p",
      rules: [
        { rule_id: "a", enricher: "table_cidr", source: null, hit: 90, miss: 10, skipped: 0, error: 0 },
        { rule_id: "b", enricher: "virustotal", source: "vt", hit: 0, miss: 0, skipped: 0, degraded: 100, error: 0 },
        { rule_id: "c", enricher: "opencti", source: "cti", hit: 0, miss: 0, skipped: 0, error: 0 },
        {
          rule_id: "d",
          enricher: "table_exact",
          source: null,
          hit: 0,
          miss: 40,
          skipped: 0,
          error: 0,
          diagnosis: "A tabela hosts está vazia.",
        },
      ],
    })
    mount()

    expect(await screen.findByTestId("readiness-value-summary")).toHaveTextContent(/1 de 4/)
    expect(screen.getByTestId("readiness-metric-a")).toHaveTextContent(/90.*90%/)
    expect(screen.getByTestId("readiness-metric-b")).toHaveTextContent(/sem resposta/i)
    expect(screen.getByTestId("readiness-metric-c")).toHaveTextContent(/não disparou/i)
    expect(screen.getByTestId("readiness-metric-d")).toHaveTextContent("A tabela hosts está vazia.")
    expect(screen.queryByText("32%")).not.toBeInTheDocument()

    // O atalho abre a regra, não a lista.
    expect(within(screen.getByTestId("readiness-metric-d")).getByRole("link")).toHaveAttribute(
      "href",
      "/enrichment/policies/p1?rule=d",
    )
  })

  it("regra que acertou pouco e falhou muito não aparece como achando", async () => {
    mockedApi.getEnrichmentMetrics.mockResolvedValue({
      organization_id: 1,
      range_minutes: 60,
      policy_id: "p1",
      policy_name: "p",
      rules: [
        { rule_id: "a", enricher: "virustotal", source: "vt", hit: 5, miss: 0, skipped: 0, degraded: 5000, error: 0 },
      ],
    })
    mount()

    const row = await screen.findByTestId("readiness-metric-a")
    expect(row).toHaveTextContent(/quase sem resposta/i)
    expect(row).not.toHaveTextContent(/achando/i)
  })
})
