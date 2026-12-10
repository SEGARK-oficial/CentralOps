/**
 * Testes de MappingsListPage
 * Cobre: render, classe OCSF, "sem versão" com explicação, filtros na URL,
 * `<Link>` Abrir (com a URL da lista no state), vazio por filtro com "buscar em
 * todos", entrada do Drift, lote (exportar e simular selecionados), erro e
 * carregamento.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import MappingsListPage from "@/pages/MappingsListPage"
import * as api from "@/services/api"
import type { MappingListItem } from "@/services/api"
import i18n from "@/i18n"

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

const platform = { selectedOrgId: 7 as number | null }
const auth = { user: { organization_id: 7 as number | null } }

vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => platform,
}))
vi.mock("@/contexts/AuthContext", () => ({
  useAuth: () => auth,
}))

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return {
    ...actual,
    listMappings: vi.fn(),
    getMapping: vi.fn(),
    postMappingDryRun: vi.fn(),
  }
})

const mockedListMappings = vi.mocked(api.listMappings)
const mockedGetMapping = vi.mocked(api.getMapping)
const mockedDryRun = vi.mocked(api.postMappingDryRun)

const MAPPINGS: MappingListItem[] = [
  {
    id: "map-001",
    vendor: "wazuh",
    event_type: "authentication",
    description: "Mapeamento de autenticação",
    current_version_id: "ver-001",
    rules_count: 5,
    ocsf_class_uid: 3002,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-03-15T10:30:00Z",
  },
  {
    id: "map-002",
    vendor: "crowdstrike",
    event_type: "network",
    description: null,
    current_version_id: "ver-002",
    rules_count: 3,
    ocsf_class_uid: 4001,
    created_at: "2026-02-01T00:00:00Z",
    updated_at: "2026-04-01T08:00:00Z",
  },
  {
    id: "map-003",
    vendor: "wazuh",
    event_type: "network",
    description: "Rede wazuh",
    current_version_id: null,
    rules_count: null,
    created_at: "2026-03-01T00:00:00Z",
    updated_at: "2026-04-10T12:00:00Z",
  },
]

function LocationProbe() {
  const loc = useLocation()
  return (
    <div data-testid="location" data-state={JSON.stringify(loc.state ?? null)}>
      {loc.pathname}
      {loc.search}
    </div>
  )
}

function renderPage(url = "/mappings") {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route
          path="/mappings"
          element={
            <>
              <MappingsListPage />
              <LocationProbe />
            </>
          }
        />
        <Route
          path="/mappings/:id"
          element={
            <>
              <div data-testid="mapping-editor">Editor</div>
              <LocationProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  platform.selectedOrgId = 7
  auth.user = { organization_id: 7 }
  mockedListMappings.mockResolvedValue(MAPPINGS)
})

describe("MappingsListPage — render padrão", () => {
  it("exibe título, eyebrow e testid", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByRole("heading", { name: "Mapeamentos" })).toBeInTheDocument())
    expect(screen.getByText("Normalização")).toBeInTheDocument()
    expect(screen.getByTestId("mappings-list-page")).toBeInTheDocument()
  })

  it("chama listMappings com include_rules_count e só ativos por padrão", async () => {
    renderPage()
    await waitFor(() =>
      expect(mockedListMappings).toHaveBeenCalledWith(expect.objectContaining({ include_rules_count: true, only_active: true })),
    )
  })

  it("renderiza linhas, descrição, contagem e a classe OCSF", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText("Mapeamento de autenticação")).toBeInTheDocument())
    expect(screen.getAllByText("crowdstrike").length).toBeGreaterThan(0)
    expect(screen.getByText("5")).toBeInTheDocument()
    expect(screen.getByText("3")).toBeInTheDocument()
    expect(screen.getByText("3002 · Authentication")).toBeInTheDocument()
    expect(screen.getByRole("columnheader", { name: /Classe OCSF/ })).toBeInTheDocument()
  })

  it("não mostra a coluna de versão enquanto o backend não devolve o número", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText("Mapeamento de autenticação")).toBeInTheDocument())
    expect(screen.queryByRole("columnheader", { name: /^Versão/ })).not.toBeInTheDocument()
  })

  it("mostra a coluna de versão quando current_version_number vem", async () => {
    mockedListMappings.mockResolvedValue([{ ...MAPPINGS[0], current_version_number: 4 }])
    renderPage()
    await waitFor(() => expect(screen.getByText("v4")).toBeInTheDocument())
  })
})

describe("MappingsListPage — sem versão", () => {
  it("badge 'sem versão' com explicação da quarentena", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByText("sem versão")).toBeInTheDocument())
    fireEvent.click(screen.getByRole("button", { name: /ajuda: sem versão/i }))
    await waitFor(() => expect(screen.getByText(/vão para a quarentena/)).toBeInTheDocument())
  })
})

describe("MappingsListPage — filtros na URL", () => {
  it("busca filtra e grava ?q na URL", async () => {
    renderPage()
    await waitFor(() => expect(screen.getAllByText("crowdstrike").length).toBeGreaterThan(0))
    fireEvent.change(screen.getByTestId("mappings-search"), { target: { value: "Rede wazuh" } })
    await waitFor(() => expect(screen.queryByText("Mapeamento de autenticação")).not.toBeInTheDocument())
    expect(screen.getByText("Rede wazuh")).toBeInTheDocument()
    expect(screen.getByTestId("location").textContent).toContain("q=Rede+wazuh")
  })

  it("lê filtros da URL ao abrir", async () => {
    renderPage("/mappings?vendor=crowdstrike")
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-002")).toBeInTheDocument())
    expect(screen.queryByTestId("edit-mapping-map-001")).not.toBeInTheDocument()
  })

  it("?all=true busca todos os vendors", async () => {
    renderPage("/mappings?all=true")
    await waitFor(() => expect(mockedListMappings).toHaveBeenCalledWith(expect.objectContaining({ only_active: false })))
  })

  it("campo de busca tem nome acessível", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByLabelText("Buscar mapping").tagName).toBe("INPUT"))
  })
})

describe("MappingsListPage — Abrir", () => {
  it("Abrir é um link para /mappings/:id com a URL da lista no state", async () => {
    renderPage("/mappings?q=wazuh")
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
    const link = screen.getByRole("link", { name: "Abrir mapping wazuh/authentication" })
    expect(link).toHaveAttribute("href", "/mappings/map-001")
    fireEvent.click(link)
    await waitFor(() => expect(screen.getByTestId("mapping-editor")).toBeInTheDocument())
    expect(screen.getByTestId("location").getAttribute("data-state")).toContain("/mappings?q=wazuh")
  })
})

describe("MappingsListPage — vazios", () => {
  it("lista vazia (só ativos) oferece 'Mostrar todos'", async () => {
    mockedListMappings.mockResolvedValue([])
    renderPage()
    await waitFor(() => expect(screen.getByText("Nenhum mapping para integrações ativas")).toBeInTheDocument())
    expect(screen.getByTestId("mappings-empty-show-all")).toBeInTheDocument()
  })

  it("vazio por filtro oferece buscar em todos os mappings", async () => {
    renderPage()
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
    fireEvent.change(screen.getByTestId("mappings-search"), { target: { value: "xxxxxxxxxxx" } })
    await waitFor(() => expect(screen.getByText("Nenhum mapping encontrado com os filtros aplicados.")).toBeInTheDocument())
    fireEvent.click(screen.getByTestId("mappings-empty-search-all"))
    await waitFor(() => expect(mockedListMappings).toHaveBeenCalledWith(expect.objectContaining({ only_active: false })))
    expect(screen.getByTestId("location").textContent).toContain("all=true")
  })
})

describe("MappingsListPage — vindo do Drift", () => {
  it("mapping existente: pré-filtra e oferece abrir com a regra pré-preenchida", async () => {
    renderPage("/mappings?action=create&vendor=wazuh&event_type=authentication&prefill_path=data.new_field")
    await waitFor(() => expect(screen.getByTestId("drift-notice")).toBeInTheDocument())
    expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument()
    expect(screen.queryByTestId("edit-mapping-map-002")).not.toBeInTheDocument()
    expect(screen.getByTestId("drift-open-mapping")).toHaveAttribute(
      "href",
      "/mappings/map-001?prefill_path=data.new_field",
    )
  })

  it("mapping inexistente: explica e oferece mostrar todos", async () => {
    renderPage("/mappings?action=create&vendor=acme&event_type=alert&prefill_path=x.y")
    await waitFor(() => expect(screen.getByText(/Não há mapping para acme\/alert/)).toBeInTheDocument())
    fireEvent.click(within(screen.getByTestId("drift-notice")).getByRole("button", { name: "Mostrar todos os disponíveis" }))
    await waitFor(() => expect(mockedListMappings).toHaveBeenCalledWith(expect.objectContaining({ only_active: false })))
  })
})

describe("MappingsListPage — lote", () => {
  const detail = (id: string, withVersion = true) =>
    ({
      id,
      vendor: "wazuh",
      event_type: "authentication",
      current_version_id: withVersion ? "v1" : null,
      created_at: "",
      updated_at: "",
      versions: [
        {
          id: "v1",
          definition_id: id,
          version_number: 1,
          rules: { preprocess: [], rules: [{ target: "a", source: "b" }] },
          commit_message: "x",
          created_at: "",
        },
      ],
    }) as unknown as Awaited<ReturnType<typeof api.getMapping>>

  it("simular selecionados mostra status por linha e falha parcial", async () => {
    mockedGetMapping.mockImplementation(async (id: string) => {
      if (id === "map-002") throw new Error("boom")
      return detail(id)
    })
    mockedDryRun.mockResolvedValue({
      sample_size: 10,
      ok_count: 9,
      fail_count: 1,
      rule_failures: [],
      output_examples: [],
      default_hit_warnings: [],
    })
    renderPage()
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
    fireEvent.click(screen.getByRole("checkbox", { name: /wazuh\/authentication/ }))
    fireEvent.click(screen.getByRole("checkbox", { name: /crowdstrike\/network/ }))
    fireEvent.click(screen.getByTestId("mappings-bulk-simulate"))
    await waitFor(() => expect(screen.getByTestId("sim-status")).toHaveTextContent("9/10 ok · 1 falha"))
    expect(screen.getByText("erro na simulação")).toBeInTheDocument()
    expect(mockedDryRun).toHaveBeenCalledWith(expect.objectContaining({ organization_id: 7, limit: 100 }), expect.anything())
    expect(screen.getByTestId("mappings-bulk-result")).toBeInTheDocument()
  })

  it("simular fica indisponível para admin global sem organização", async () => {
    platform.selectedOrgId = null
    auth.user = { organization_id: null }
    renderPage()
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
    fireEvent.click(screen.getByRole("checkbox", { name: /wazuh\/authentication/ }))
    expect(screen.getByTestId("mappings-bulk-simulate")).toHaveAttribute("aria-disabled", "true")
  })

  it("exportar selecionados baixa um pacote e reporta os sem versão", async () => {
    mockedGetMapping.mockImplementation(async (id: string) => detail(id, id !== "map-003"))
    const createObjectURL = vi.fn(() => "blob:x")
    const revokeObjectURL = vi.fn()
    Object.assign(URL, { createObjectURL, revokeObjectURL })
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {})
    renderPage()
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
    fireEvent.click(screen.getByRole("checkbox", { name: /wazuh\/authentication/ }))
    fireEvent.click(screen.getByRole("checkbox", { name: /wazuh\/network/ }))
    fireEvent.click(screen.getByTestId("mappings-bulk-export"))
    await waitFor(() => expect(screen.getByTestId("mappings-bulk-result")).toBeInTheDocument())
    expect(click).toHaveBeenCalledTimes(1)
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId("mappings-bulk-result")).toHaveTextContent("wazuh/network")
    click.mockRestore()
  })
})

describe("MappingsListPage — erro e carregamento", () => {
  it("erro de carga mostra ErrorState com tentar de novo", async () => {
    mockedListMappings.mockRejectedValue(new Error("Falha de rede"))
    renderPage()
    await waitFor(() => expect(screen.getByText("Erro ao carregar mappings")).toBeInTheDocument())
    expect(screen.getByText("Falha de rede")).toBeInTheDocument()
    expect(screen.queryByText("Carregando mappings...")).not.toBeInTheDocument()
    mockedListMappings.mockResolvedValue(MAPPINGS)
    fireEvent.click(screen.getByRole("button", { name: /tentar/i }))
    await waitFor(() => expect(screen.getByTestId("edit-mapping-map-001")).toBeInTheDocument())
  })

  it("exibe spinner enquanto carrega", () => {
    mockedListMappings.mockImplementation(() => new Promise(() => {}))
    renderPage()
    expect(screen.getByText("Carregando mappings...")).toBeInTheDocument()
  })
})
