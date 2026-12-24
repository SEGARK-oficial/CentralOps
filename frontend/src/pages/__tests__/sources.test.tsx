/** Catálogo de fontes e conectores REST: busca, edição, prévia, importação e permissão. */
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import SourceCatalogPage from "@/pages/SourceCatalogPage"
import RestConnectorsPage from "@/pages/RestConnectorsPage"
import RestConnectorEditorPage from "@/pages/RestConnectorEditorPage"
import { canManageConnectors, cleanSpec, emptySpec, newStream, parsePairs } from "@/components/sources/connectorModel"
import * as api from "@/services/api"
import { useAuth } from "@/contexts/AuthContext"
import i18n from "@/i18n"
import type { CatalogEntry, RestConnector } from "@/services/api"

vi.mock("@/services/api")
vi.mock("@/contexts/AuthContext", () => ({ useAuth: vi.fn() }))
const mocked = vi.mocked(api)

const PERMS = ["mapping.read", "mapping.write", "integration.write"]
function as(user: Record<string, unknown>) {
  vi.mocked(useAuth).mockReturnValue({ user: { id: 1, role: "admin", organization_id: null, permissions: PERMS, ...user } } as never)
}

beforeAll(async () => {
  await i18n.changeLanguage("pt")
  await i18n.loadNamespaces("sources")
})
beforeEach(() => {
  vi.resetAllMocks()
  as({})
})

let where = ""
const Probe = () => {
  const l = useLocation()
  where = l.pathname + l.search
  return null
}
const open = (path: string) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <Probe />
      <Routes>
        <Route path="/catalog" element={<SourceCatalogPage />} />
        <Route path="/rest-connectors" element={<RestConnectorsPage />} />
        <Route path="/rest-connectors/new" element={<RestConnectorEditorPage />} />
        <Route path="/rest-connectors/:id" element={<RestConnectorEditorPage />} />
      </Routes>
    </MemoryRouter>,
  )

const entry: CatalogEntry = {
  platform: "okta", display_name: "Okta", category: "Identity", description: "", icon_id: "okta", docs_url: null,
  transport: "pull", stream: "system_log", event_type: "okta.system_log", ocsf_class_uid: 3002,
  ocsf_class_name: "Authentication", definition_id: "d1", mapped_fields: 12, unmapped_fields: 1, integrations: 2,
  samples: null, match_count: 14,
  matches: [
    { source: "actor.alternateId", target: "user.name", mapped: true },
    { source: "debug.risk", target: null, mapped: false },
  ],
}
const connector: RestConnector = {
  id: 7, slug: "acme", platform: "rest_acme", display_name: "Acme", description: null, docs_url: null,
  spec: { ...emptySpec(), streams: [{ ...newStream("audit"), path: "/v1/audit" }] },
  revision: 3, integrations: 1, mappings: [{ stream: "audit", definition_id: "m1" }], updated_at: "2026-12-24T10:00:00Z",
}

describe("catálogo de fontes", () => {
  it("busca pela URL e mostra para onde o campo vai", async () => {
    mocked.searchSourceCatalog.mockResolvedValue({ entries: [entry], total: 1, categories: ["Identity"] })
    open("/catalog?q=user.name")
    expect(await screen.findByText("actor.alternateId")).toBeInTheDocument()
    expect(mocked.searchSourceCatalog.mock.calls[0][0]).toMatchObject({ q: "user.name", only: "all", offset: 0 })
    expect(screen.getByText("Sem mapping")).toBeInTheDocument()
    expect(screen.getByText("Mais 12 campos; refine a busca.")).toBeInTheDocument()
    expect(screen.getByText(/Amostras indisponíveis agora/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Abrir mapping de okta.system_log" })).toHaveAttribute("href", "/mappings/d1")
  })

  it("digitar atualiza a URL e volta para a primeira página", async () => {
    mocked.searchSourceCatalog.mockResolvedValue({ entries: [entry], total: 60, categories: [] })
    open("/catalog?page=2")
    fireEvent.change(await screen.findByRole("searchbox"), { target: { value: "risk" } })
    await waitFor(() => expect(where).toBe("/catalog?q=risk"))
    await waitFor(() => expect(mocked.searchSourceCatalog.mock.lastCall?.[0]).toMatchObject({ q: "risk", offset: 0 }))
  })

  it("vazio oferece limpar; erro oferece tentar de novo", async () => {
    mocked.searchSourceCatalog.mockResolvedValue({ entries: [], total: 0, categories: [] })
    const { unmount } = open("/catalog?q=nada&only=in_use")
    fireEvent.click(await screen.findByRole("button", { name: "Limpar filtros" }))
    await waitFor(() => expect(where).toBe("/catalog"))
    unmount()
    mocked.searchSourceCatalog.mockRejectedValue(new Error("fora do ar"))
    open("/catalog")
    expect(await screen.findByText("fora do ar")).toBeInTheDocument()
  })
})

describe("conectores REST", () => {
  it("quem é de uma organização só consulta", async () => {
    as({ organization_id: 5 })
    mocked.listRestConnectors.mockResolvedValue([connector])
    open("/rest-connectors")
    expect(await screen.findByText("Acme")).toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Novo conector" })).toBeNull()
    expect(screen.queryByRole("button", { name: /Remover/ })).toBeNull()
    expect(canManageConnectors({ role: "engineer", organization_id: null, permissions: PERMS } as never)).toBe(false)
    expect(canManageConnectors({ role: "engineer", organization_id: 5, is_global: true, permissions: PERMS } as never)).toBe(true)
  })

  it("remover pede confirmação e mostra a recusa do servidor", async () => {
    mocked.listRestConnectors.mockResolvedValue([connector])
    mocked.deleteRestConnector.mockRejectedValue(new Error("1 integração(ões) usam este conector."))
    open("/rest-connectors")
    fireEvent.click(await screen.findByRole("button", { name: "Remover o conector Acme" }))
    expect(mocked.deleteRestConnector).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole("button", { name: "Remover" }))
    expect(await screen.findByText(/usam este conector/)).toBeInTheDocument()
  })

  it("salva com a revisão aberta e trava a autenticação em uso", async () => {
    mocked.listRestConnectors.mockResolvedValue([connector])
    mocked.updateRestConnector.mockResolvedValue({ ...connector, revision: 4 })
    open("/rest-connectors/7")
    fireEvent.change(await screen.findByLabelText("Caminho"), { target: { value: "/v2/audit" } })
    expect(screen.getByText(/O tipo de autenticação não muda/)).toBeInTheDocument()
    expect(screen.getByLabelText("Identificador")).toBeDisabled()
    fireEvent.click(screen.getByRole("button", { name: "Salvar conector" }))
    expect(await screen.findByText("Conector salvo")).toBeInTheDocument()
    const [id, body] = mocked.updateRestConnector.mock.calls[0]
    expect(id).toBe(7)
    expect(body.revision).toBe(3)
    expect(body.spec.streams[0].path).toBe("/v2/audit")
    expect(screen.getByRole("button", { name: "Salvar conector" })).toBeDisabled()
  })

  it("remover o primeiro stream não deixa os parâmetros dele no que sobrou", async () => {
    const streams = [{ ...newStream("audit"), query: { kind: "audit" } }, { ...newStream("users"), query: { kind: "users" } }]
    mocked.listRestConnectors.mockResolvedValue([{ ...connector, spec: { ...emptySpec(), streams } }])
    open("/rest-connectors/7")
    expect(await screen.findByLabelText("Parâmetros fixos")).toHaveValue("kind=audit")
    fireEvent.click(screen.getByRole("button", { name: "Remover este stream" }))
    expect(screen.getByLabelText("Parâmetros fixos")).toHaveValue("kind=users")
  })

  it("identificador inválido não chega ao servidor", async () => {
    open("/rest-connectors/new")
    fireEvent.change(await screen.findByLabelText("Identificador"), { target: { value: "Acme API" } })
    fireEvent.click(screen.getByRole("button", { name: "Salvar conector" }))
    expect(await screen.findByText(/começa por letra/)).toBeInTheDocument()
    expect(mocked.createRestConnector).not.toHaveBeenCalled()
  })

  it("importa, manda conferir o que foi deduzido e cria", async () => {
    const stream = { ...newStream("list_logs"), path: "/v1/logs", id_path: "id", query: { tenant: "" } }
    mocked.importOpenApi.mockResolvedValue({
      slug: "acme", display_name: "Acme API", description: "", base_url: "https://api.acme.example",
      auth: { type: "header", name: "Authorization", prefix: "" }, auth_review: ["auth_prefix"],
      candidates: [
        { stream, review: ["pagination", "query"], suggested: true },
        { stream: { ...newStream("settings"), path: "/v1/settings" }, review: [], suggested: false },
      ],
      skipped: { path_params: 2, invalid: 0 }, truncated: false,
    })
    mocked.createRestConnector.mockResolvedValue(connector)
    mocked.listRestConnectors.mockResolvedValue([connector])
    open("/rest-connectors/new")
    fireEvent.change(await screen.findByLabelText("Ou cole o conteúdo"), { target: { value: "{}" } })
    fireEvent.click(screen.getByRole("button", { name: "Ler documento" }))
    fireEvent.click(await screen.findByRole("button", { name: "Usar 1 endpoint" }))
    expect(screen.getByLabelText("Identificador")).toHaveValue("acme")
    expect(screen.getByLabelText("Caminho")).toHaveValue("/v1/logs")
    expect(screen.getByLabelText("Parâmetros fixos")).toHaveValue("tenant=")
    expect(screen.getByLabelText("URL base")).toHaveValue("https://api.acme.example")
    expect(screen.getByText("Há parâmetro obrigatório sem valor.")).toBeInTheDocument()
    expect(screen.getByText(/texto que vem antes da chave/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Salvar conector" }))
    await waitFor(() => expect(where).toBe("/rest-connectors/7"))
    expect(await screen.findByText("Conector salvo")).toBeInTheDocument()
    expect(mocked.createRestConnector.mock.calls[0][0].spec.streams).toHaveLength(1)
  })

  it("a prévia mostra registros e avisos, e a credencial não entra na definição", async () => {
    mocked.listRestConnectors.mockResolvedValue([{ ...connector, integrations: 0 }])
    mocked.previewRestConnector.mockResolvedValue({
      ok: true, detail: "", records: [{ id: "e1" }], record_count: 1, has_next_page: false,
      warnings: ["records_missing"], top_level_keys: ["items", "next"], latency_ms: 10,
    })
    open("/rest-connectors/7")
    const run = await screen.findByRole("button", { name: "Testar audit" })
    expect(run).toBeDisabled()
    fireEvent.change(screen.getByLabelText("URL base"), { target: { value: "https://api.acme.example" } })
    const key = screen.getByLabelText("Chave ou token")
    expect(key).toHaveAttribute("type", "password")
    fireEvent.change(key, { target: { value: "k3y" } })
    fireEvent.click(run)
    expect(await screen.findByText(/items, next/)).toBeInTheDocument()
    expect(screen.getByLabelText("Amostra da resposta")).toHaveTextContent("e1")
    const [spec, stream, config] = mocked.previewRestConnector.mock.calls[0]
    expect(stream).toBe("audit")
    expect(config).toEqual({ base_url: "https://api.acme.example", api_token: "k3y" })
    expect(JSON.stringify(spec)).not.toContain("k3y")
  })
})

describe("connectorModel", () => {
  it("limpa sobra de campo da paginação trocada", () => {
    const spec = emptySpec()
    spec.streams[0].pagination = { type: "none", param: "page", next_path: "next", size_param: " ", page_size: 100, first_page: 1 }
    expect(cleanSpec(spec).streams[0].pagination).toMatchObject({ param: null, next_path: null, size_param: null })
  })
  it("lê pares com '=' dentro do valor", () => {
    expect(parsePairs("a=b=c\n\nsolto\n x = 1 ")).toEqual({ a: "b=c", solto: "", x: "1" })
  })
})
