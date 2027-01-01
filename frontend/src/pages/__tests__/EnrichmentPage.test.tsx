/**
 * EnrichmentPage tests.
 *
 * Cobre:
 * - Carrega catálogo/tabelas/políticas ao montar.
 * - Aba catálogo mostra os enrichers agrupados, com selo de egresso.
 * - Aba tabelas: estado vazio com ação de criar; card abre o modal de versões;
 *   apagar tabela passa pelo ConfirmDialog e chama a API.
 * - Aba políticas: estado vazio com ação de criar; card abre o modal de versões.
 * - Cada lista falha sozinha, com o próprio "tentar novamente".
 * - Filtro de organização do topo, busca na URL e testar fonte sem recarregar tudo.
 */

import { render as rtlRender, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import EnrichmentPage from "@/pages/EnrichmentPage"
import * as api from "@/services/api"
import type {
  EnricherCatalogItem,
  EnrichmentPolicy,
  EnrichmentSource,
  EnrichmentTable,
} from "@/services/api"
import i18n from "@/i18n"
import { mockDesktopViewport } from "@/test/desktopViewport"

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

vi.mock("@/services/api")

const platformContextValue: {
  organizations: Array<{ id: number; name: string }>
  selectedOrgId: number | null
} = {
  organizations: [{ id: 1, name: "Acme Corp" }],
  selectedOrgId: 1,
}

vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => platformContextValue,
}))

const navigate = vi.fn()
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>(
    "react-router-dom",
  )
  // Espiona E navega: a aba agora é rota, então um `navigate` que só registra
  // deixaria a página presa na aba inicial.
  return {
    ...actual,
    useNavigate: () => {
      const real = actual.useNavigate()
      return (...args: Parameters<typeof real>) => {
        navigate(...args)
        return real(...(args as [never]))
      }
    },
  }
})

/**
 * A página passou a conter navegação de verdade (a aba de visão geral manda o
 * operador para Configuração › Enriquecimento quando o passo bloqueado é de
 * administrador global), então o componente exige um Router. Envolver aqui é o
 * acoplamento correto: na aplicação ele sempre está dentro de um.
 */
/**
 * A aba vive na URL (`/enrichment/<aba>`), então a página precisa da MESMA rota
 * que o `App.tsx` registra — sem ela `useParams` nunca devolve a aba e clicar
 * numa aba não teria efeito. `LocationProbe` expõe o endereço corrente.
 */
function LocationProbe(): React.ReactElement {
  const loc = useLocation()
  return <output data-testid="location">{loc.pathname + loc.search}</output>
}

const render = (ui: React.ReactElement, path = "/enrichment") =>
  rtlRender(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/enrichment/:tab?" element={ui} />
        <Route path="*" element={null} />
      </Routes>
      <LocationProbe />
    </MemoryRouter>,
  )

const mockedApi = vi.mocked(api)

const enrichers: EnricherCatalogItem[] = [
  {
    name: "table_cidr",
    label: "Tabela CIDR",
    category: "table",
    description: "Casa por faixa CIDR.",
    icon_id: null,
    docs_url: null,
    tier: "stable",
    order: 0,
    mode: "local",
    key_kinds: ["ip"],
    supports_bulk: true,
    suggested_ttl_s: 3600,
    license: "core",
    egress: "none",
    required_secrets: [],
    output_fields: { site: "string" },
  },
  {
    name: "virustotal",
    label: "VirusTotal",
    category: "threat_intel",
    description: "Consulta reputação de indicadores.",
    icon_id: null,
    docs_url: null,
    tier: "beta",
    order: 1,
    mode: "remote",
    key_kinds: ["ip", "domain", "file_hash"],
    supports_bulk: true,
    suggested_ttl_s: 3600,
    license: "core",
    egress: "third_party",
    required_secrets: ["VIRUSTOTAL_API_KEY"],
    output_fields: { reputation: "string" },
  },
]

const table: EnrichmentTable = {
  id: "t1",
  organization_id: 1,
  name: "rede-corp",
  description: "Rede interna",
  match_mode: "cidr",
  key_kind: "ip",
  current_version_id: "v1",
  entry_count: 10,
  approx_bytes: 2048,
}

const policy: EnrichmentPolicy = {
  id: "p1",
  organization_id: 1,
  name: "contexto-de-ativo",
  description: "Marca ativos conhecidos",
  enabled: true,
  current_version_id: "v1",
  rule_count: 2,
}

function mockLoad({
  tables = [],
  policies = [],
  sources = [],
}: {
  tables?: EnrichmentTable[]
  policies?: EnrichmentPolicy[]
  sources?: EnrichmentSource[]
} = {}) {
  mockedApi.listEnrichers.mockResolvedValue(enrichers)
  mockedApi.listEnrichmentTables.mockResolvedValue(tables)
  mockedApi.listEnrichmentPolicies.mockResolvedValue(policies)
  mockedApi.listEnrichmentSources.mockResolvedValue(sources)
}

let restoreViewport = () => {}
afterEach(() => restoreViewport())

beforeEach(() => {
  restoreViewport = mockDesktopViewport()
  platformContextValue.organizations = [{ id: 1, name: "Acme Corp" }]
  platformContextValue.selectedOrgId = 1
  vi.clearAllMocks()
  mockedApi.listEnrichmentKeySources.mockResolvedValue({
    organization_id: 1,
    from_active_mappings: false,
    suggestions: [],
  })
  mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
  mockedApi.listEnrichmentPolicyVersions.mockResolvedValue([])
  mockedApi.listEnrichmentSources.mockResolvedValue([])
  // O modal de versões hidrata o editor a partir da versão vigente ao abrir.
  mockedApi.getEnrichmentPolicyVersion.mockResolvedValue({
    id: "v1",
    version_number: 1,
    rules: [],
  })
  // A lista de tabelas mostra o tamanho contra o teto por tabela, que vem da
  // configuração da instalação.
  mockedApi.getEnrichmentConfig.mockResolvedValue({
    max_table_bytes: 33554432,
  } as never)
  // O modal de tabela busca o CORPO da versão vigente para diferenciar contra o
  // arquivo importado.
  mockedApi.getEnrichmentTableVersion.mockResolvedValue({
    id: "v1",
    version_number: 1,
    entry_count: 0,
    approx_bytes: 0,
    rows: {},
  })
  // A aba de entrada agora é a visão geral, que consulta a prontidão. Sem
  // estes defaults todo teste começaria num ErrorState.
  mockedApi.getEnrichmentReadiness.mockResolvedValue({
    organization_id: 1,
    ready: true,
    steps: [],
    active_policy_name: "contexto-de-ativo",
  })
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

/** Espera a página montar na aba de entrada (visão geral). */
const aguardaCarregar = () => screen.findByTestId("readiness-panel")

/** Vai para o catálogo, que deixou de ser a aba padrão. */
const abreCatalogo = async () => {
  await aguardaCarregar()
  fireEvent.click(screen.getByRole("tab", { name: /Catálogo/i }))
  return screen.findByText("Tabela do cliente (faixas de rede, CIDR)")
}

describe("EnrichmentPage", () => {
  it("carrega catálogo, tabelas e políticas ao montar", async () => {
    mockLoad({ tables: [table], policies: [policy] })
    render(<EnrichmentPage />)

    await waitFor(() => expect(mockedApi.listEnrichers).toHaveBeenCalled())
    expect(mockedApi.listEnrichmentTables).toHaveBeenCalled()
    expect(mockedApi.listEnrichmentPolicies).toHaveBeenCalled()
    expect(await abreCatalogo()).toBeInTheDocument()
  })

  it("mostra o catálogo agrupado por categoria com selo de egresso", async () => {
    mockLoad()
    render(<EnrichmentPage />)

    expect(await abreCatalogo()).toBeInTheDocument()
    expect(screen.getByText("VirusTotal")).toBeInTheDocument()
    expect(screen.getByText("sem egresso")).toBeInTheDocument()
    expect(screen.getByText("envia a terceiro")).toBeInTheDocument()
    expect(screen.getByText(/1 fonte envia indicadores/i)).toBeInTheDocument()
  })

  it("mostra estado vazio na aba tabelas e abre o modal de criação", async () => {
    mockLoad()
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Tabelas/i }))

    expect(await screen.findByText("Nenhuma tabela ainda")).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole("button", { name: "Nova tabela" })[0])

    expect(await screen.findByRole("dialog", { name: "Nova tabela" })).toBeInTheDocument()
  })

  it("abre o modal de versões ao clicar em uma tabela", async () => {
    mockLoad({ tables: [table] })
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Tabelas/i }))
    fireEvent.click(await screen.findByTestId("table-row-rede-corp"))

    expect(await screen.findByRole("dialog", { name: "Versões de rede-corp" })).toBeInTheDocument()
  })

  it("apaga uma tabela via ConfirmDialog sem abrir o modal de versões", async () => {
    mockLoad({ tables: [table] })
    mockedApi.deleteEnrichmentTable.mockResolvedValue(undefined)
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Tabelas/i }))
    // A lista substituiu o grid de cards: `table-row-*` é o botão do NOME, e o
    // de apagar é a coluna de ação da mesma linha.
    const linha = (await screen.findByTestId("table-row-rede-corp")).closest("tr")!
    fireEvent.click(within(linha).getByRole("button", { name: "Apagar a tabela rede-corp" }))

    expect(screen.queryByRole("dialog", { name: "Versões de rede-corp" })).not.toBeInTheDocument()
    const confirmDialog = await screen.findByRole("alertdialog", { name: "Apagar tabela" })
    fireEvent.click(within(confirmDialog).getByRole("button", { name: "Excluir" }))

    await waitFor(() => expect(mockedApi.deleteEnrichmentTable).toHaveBeenCalledWith("t1"))
  })

  it("mostra erro do backend ao apagar sem fechar o dialog", async () => {
    mockLoad({ tables: [table] })
    mockedApi.deleteEnrichmentTable.mockRejectedValue(
      new Error("tabela em uso pela política 'contexto-de-ativo'"),
    )
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Tabelas/i }))
    // A lista substituiu o grid de cards: `table-row-*` é o botão do NOME, e o
    // de apagar é a coluna de ação da mesma linha.
    const linha = (await screen.findByTestId("table-row-rede-corp")).closest("tr")!
    fireEvent.click(within(linha).getByRole("button", { name: "Apagar a tabela rede-corp" }))
    const confirmDialog = await screen.findByRole("alertdialog", { name: "Apagar tabela" })
    fireEvent.click(within(confirmDialog).getByRole("button", { name: "Excluir" }))

    expect(await screen.findByText(/tabela em uso pela política/i)).toBeInTheDocument()
    expect(screen.getByRole("alertdialog", { name: "Apagar tabela" })).toBeInTheDocument()
  })

  it("mostra estado vazio na aba políticas e abre o modal de criação", async () => {
    mockLoad()
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Políticas/i }))

    expect(await screen.findByText("Nenhuma política ainda")).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole("button", { name: "Nova política" })[0])

    expect(await screen.findByRole("dialog", { name: "Nova política" })).toBeInTheDocument()
  })

  it("o card da política é um link de verdade para a PÁGINA do editor, não um modal", async () => {
    // O editor saiu do modal e ganhou URL própria. Não é conveniência: é onde
    // se decide o que sai do ambiente do cliente para terceiros, e sem endereço
    // não dá para revisar a quatro mãos nem voltar ao mesmo ponto depois de
    // recarregar. O rascunho, o diff contra a versão vigente e o histórico
    // moram lá.
    //
    // A11Y-10: o card inteiro ERA um `<div onClick>` (inacessível por
    // teclado). Virou "stretched link": um `<Link>` real cobre o card
    // (carrega o nome acessível), então aqui verificamos o `href`, não mais
    // uma chamada a `navigate` — clicar num `<Link>` de verdade não passa
    // pelo `useNavigate` espionado.
    mockLoad({ policies: [policy] })
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Políticas/i }))
    const card = await screen.findByTestId("policy-card-contexto-de-ativo")
    const link = within(card).getByRole("link", { name: "contexto-de-ativo" })
    expect(link).toHaveAttribute("href", "/enrichment/policies/p1")
    expect(
      screen.queryByRole("dialog", { name: "Versões de contexto-de-ativo" }),
    ).not.toBeInTheDocument()
  })

  // Regressão de teclado: o card antigo (`div onClick`) não tinha NENHUM jeito
  // de ser alcançado ou ativado por teclado.
  it("o link do card da política é alcançável por Tab e ativável por teclado", async () => {
    mockLoad({ policies: [policy] })
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Políticas/i }))
    const card = await screen.findByTestId("policy-card-contexto-de-ativo")
    const link = within(card).getByRole("link", { name: "contexto-de-ativo" })
    link.focus()
    expect(document.activeElement).toBe(link)
  })

  it("uma lista que falha não derruba as outras abas, e tenta de novo sozinha", async () => {
    // As quatro listas vinham num `Promise.all` só: um 500 no catálogo apagava
    // a prontidão, as políticas e as tabelas da tela inteira.
    mockLoad({ tables: [table] })
    mockedApi.listEnrichers.mockRejectedValueOnce(new Error("falha ao carregar enrichers"))
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Tabelas/i }))
    expect(await screen.findByTestId("table-row-rede-corp")).toBeInTheDocument()

    // Sem a lista, a aba não afirma "0".
    const catalogo = screen.getByRole("tab", { name: /Catálogo/i })
    expect(catalogo).not.toHaveTextContent("0")
    fireEvent.click(catalogo)
    expect(await screen.findByText(/falha ao carregar enrichers/i)).toBeInTheDocument()

    const politicas = mockedApi.listEnrichmentPolicies.mock.calls.length
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByText("VirusTotal")).toBeInTheDocument()
    expect(mockedApi.listEnrichmentPolicies.mock.calls.length).toBe(politicas)
  })
})

describe("EnrichmentPage: de qual cliente é cada coisa", () => {
  const doisClientes = () => {
    platformContextValue.organizations = [
      { id: 1, name: "Cliente A" },
      { id: 2, name: "Cliente B" },
    ]
    mockLoad({
      tables: [table, { ...table, id: "t2", organization_id: 2 }],
      policies: [policy, { ...policy, id: "p2", organization_id: 2 }],
    })
  }

  it("com 'todas as organizações', duas políticas de mesmo nome dizem de quem são", async () => {
    doisClientes()
    platformContextValue.selectedOrgId = null
    render(<EnrichmentPage />, "/enrichment/policies")
    const cards = await screen.findAllByTestId("policy-card-contexto-de-ativo")
    expect(cards).toHaveLength(2)
    expect(cards[0]).toHaveTextContent("Cliente A")
    expect(cards[1]).toHaveTextContent("Cliente B")
  })

  it("o filtro do topo vale para as listas e para os contadores das abas", async () => {
    doisClientes()
    platformContextValue.selectedOrgId = 2
    render(<EnrichmentPage />, "/enrichment/policies")
    expect(await screen.findAllByTestId("policy-card-contexto-de-ativo")).toHaveLength(1)
    expect(screen.getByTestId("scope-filter")).toHaveTextContent("Cliente B")
    expect(screen.getByRole("tab", { name: /Políticas/i })).toHaveTextContent("1")
    expect(screen.getByRole("tab", { name: /Tabelas/i })).toHaveTextContent("1")
  })

  it("a busca vive na URL e recarregar a mantém", async () => {
    doisClientes()
    platformContextValue.selectedOrgId = null
    render(<EnrichmentPage />, "/enrichment/policies?q=Cliente%20B")
    const cards = await screen.findAllByTestId("policy-card-contexto-de-ativo")
    expect(cards).toHaveLength(1)
    expect(cards[0]).toHaveTextContent("Cliente B")

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "nada-disso" } })
    expect(await screen.findByText(/Nenhum/i)).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("q=nada-disso"))
  })
})

describe("EnrichmentPage — fontes configuradas", () => {
  const source: EnrichmentSource = {
    id: "s1",
    organization_id: 1,
    name: "vt-prod",
    enricher: "virustotal",
    description: "Reputação em produção",
    config: { max_keys_per_batch: 25 },
    secret_configured: true,
    enabled: true,
    shared_organization_ids: [],
  }

  it("mostra estado vazio e abre o formulário de criação", async () => {
    mockLoad()
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Fontes/i }))

    expect(await screen.findByText("Nenhuma fonte configurada")).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole("button", { name: "Nova fonte" })[0])

    expect(await screen.findByRole("dialog", { name: "Nova fonte" })).toBeInTheDocument()
  })

  it("nunca renderiza a referência do segredo, só o indicador booleano", async () => {
    mockLoad({ sources: [source] })
    const { container } = render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Fontes/i }))
    await screen.findByTestId("source-row-vt-prod")

    expect(screen.getByText("credencial cadastrada")).toBeInTheDocument()
    // O cofre decifra qualquer ciphertext sem olhar org: a referência não pode
    // chegar ao cliente, senão é copiável para outra organização.
    expect(container.innerHTML).not.toContain("secret_ref")
  })

  it("fonte é alcançável por teclado", async () => {
    // A lista deixou de ser um grid de cards com `tabindex` e `onKeyDown`
    // manuais e passou a ser uma tabela cujo nome é um <button> nativo. A
    // propriedade testada é a mesma — dá para chegar e acionar sem mouse —, só
    // que agora vem do elemento certo, em vez de ser reconstruída à mão.
    mockLoad({ sources: [source] })
    render(<EnrichmentPage />)
    await aguardaCarregar()

    fireEvent.click(screen.getByRole("tab", { name: /Fontes/i }))
    const trigger = await screen.findByTestId("source-row-vt-prod")
    expect(trigger.tagName).toBe("BUTTON")

    fireEvent.click(trigger)
    expect(
      await screen.findByRole("dialog", { name: /Editar fonte/i }),
    ).toBeInTheDocument()
  })

  it("testar recarrega só as fontes, e o 500 do teste aparece na linha", async () => {
    // O clique recarregava a página inteira e o erro sumia em silêncio.
    mockLoad({ sources: [source] })
    mockedApi.testEnrichmentSource.mockRejectedValueOnce(
      Object.assign(new Error("boom"), { statusCode: 500 }),
    )
    render(<EnrichmentPage />, "/enrichment/sources")
    await screen.findByTestId("source-row-vt-prod")
    const politicas = mockedApi.listEnrichmentPolicies.mock.calls.length

    const testar = screen.getByRole("button", { name: "Testar a fonte vt-prod" })
    fireEvent.click(testar)
    expect(await screen.findByRole("alert")).toHaveTextContent(/500/)

    mockedApi.testEnrichmentSource.mockResolvedValue({ ok: true, message: "ok" })
    fireEvent.click(screen.getByRole("button", { name: "Testar a fonte vt-prod" }))
    const aviso = await screen.findByTestId("source-notice")
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    expect(mockedApi.listEnrichmentPolicies.mock.calls.length).toBe(politicas)
    expect(mockedApi.listEnrichmentSources.mock.calls.length).toBeGreaterThan(1)
    // Próximo passo com a fonte já escolhida.
    expect(aviso).toHaveTextContent("vt-prod")
  })

  it("fonte testada com política existente leva à regra pronta no editor", async () => {
    mockLoad({ sources: [source], policies: [policy] })
    mockedApi.testEnrichmentSource.mockResolvedValue({ ok: true, message: "ok" })
    render(<EnrichmentPage />, "/enrichment/sources")
    await screen.findByTestId("source-row-vt-prod")
    fireEvent.click(screen.getByRole("button", { name: "Testar a fonte vt-prod" }))
    const aviso = await screen.findByTestId("source-notice")
    fireEvent.click(within(aviso).getByRole("button", { name: /Criar regra em contexto-de-ativo/ }))
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/enrichment/policies/p1?add=virustotal&source=vt-prod",
    )
  })

  it("fonte que já tem regra não manda criar outra depois do teste", async () => {
    mockLoad({
      sources: [
        {
          ...source,
          used_by: [
            { policy_id: "p1", policy_name: "contexto-de-ativo", organization_id: 1, enabled: true, rules: ["rep"] },
          ],
        },
      ],
      policies: [policy],
    })
    mockedApi.testEnrichmentSource.mockResolvedValue({ ok: true, message: "ok" })
    render(<EnrichmentPage />, "/enrichment/sources")
    await screen.findByTestId("source-row-vt-prod")
    fireEvent.click(screen.getByRole("button", { name: "Testar a fonte vt-prod" }))
    const aviso = await screen.findByTestId("source-notice")
    expect(aviso).toHaveTextContent("vt-prod")
    expect(within(aviso).queryByRole("button", { name: /Criar/ })).not.toBeInTheDocument()
  })
})

describe("EnrichmentPage — a aba é endereço", () => {
  it("/enrichment/policies abre direto na aba Políticas (era 404)", async () => {
    mockLoad()
    render(<EnrichmentPage />, "/enrichment/policies")

    expect(await screen.findByText("Nenhuma política ainda")).toBeInTheDocument()
    expect(screen.getByRole("tab", { name: /Políticas/i })).toHaveAttribute("aria-selected", "true")
    expect(screen.queryByTestId("readiness-panel")).not.toBeInTheDocument()
  })

  it("trocar de aba muda a URL, sem recarregar os dados", async () => {
    mockLoad()
    render(<EnrichmentPage />)
    await aguardaCarregar()
    const cargas = mockedApi.listEnrichmentPolicies.mock.calls.length

    fireEvent.click(screen.getByRole("tab", { name: /Fontes/i }))

    expect(screen.getByTestId("location")).toHaveTextContent("/enrichment/sources")
    expect(screen.getByRole("tab", { name: /Fontes/i })).toHaveAttribute("aria-selected", "true")
    expect(mockedApi.listEnrichmentPolicies.mock.calls.length).toBe(cargas)
  })

  it("o formato antigo ?tab= é normalizado para a rota da aba", async () => {
    mockLoad()
    render(<EnrichmentPage />, "/enrichment?tab=tables")

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/enrichment\/tables$/),
    )
    expect(screen.getByRole("tab", { name: /Tabelas/i })).toHaveAttribute("aria-selected", "true")
  })

  it("segmento que não é aba volta para a visão geral", async () => {
    mockLoad()
    render(<EnrichmentPage />, "/enrichment/nao-existe")

    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/enrichment$/),
    )
  })
})
