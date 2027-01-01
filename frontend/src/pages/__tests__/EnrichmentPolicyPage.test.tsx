/**
 * Editor de política em página própria.
 *
 * O foco destes testes é o RASCUNHO, que é a parte com mais formas de dar
 * errado em silêncio:
 *
 * - Um rascunho feito sobre a v2 e publicado por cima da v3 apagaria o que a
 *   v3 trouxe, com 201 e sem nenhum aviso. Ele volta à tela, mas em conflito.
 * - Um rascunho que sobrevive à publicação faria a página anunciar alterações
 *   pendentes segundos depois de publicá-las.
 * - Um rascunho gravado quando nada mudou faria toda abertura da página
 *   anunciar alterações que não existem.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom"
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest"
import EnrichmentPolicyPage from "@/pages/EnrichmentPolicyPage"
import * as api from "@/services/api"
import type { EnrichmentPolicy, EnrichmentRule } from "@/services/api"
import i18n from "@/i18n"
import { apiError } from "@/test/apiError"

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => ({
    organizations: [{ id: 1, name: "Acme" }],
    selectedOrgId: 1,
  }),
}))

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const POLICY_ID = "p1"
const DRAFT_KEY = `centralops:enrich:policy-draft:${POLICY_ID}`

function rule(id: string, over: Partial<EnrichmentRule> = {}): EnrichmentRule {
  return {
    id,
    enricher: "table_cidr",
    table: "rede",
    key: { source: "normalized.src_endpoint.ip", kind: "ip" },
    outputs: [{ from: "site", target: "_centralops.enrichment.src.site" }],
    tags: [],
    on_miss: "skip",
    ...over,
  }
}

function policy(over: Partial<EnrichmentPolicy> = {}): EnrichmentPolicy {
  return {
    id: POLICY_ID,
    organization_id: 1,
    name: "contexto-de-ativo",
    description: null,
    enabled: true,
    current_version_id: "v3",
    rule_count: 1,
    is_active: true,
    ...over,
  }
}

function Endereco() {
  return <output data-testid="location">{useLocation().search}</output>
}

function mount(search = "") {
  return render(
    <MemoryRouter initialEntries={[`/enrichment/policies/${POLICY_ID}${search}`]}>
      <Routes>
        <Route path="/enrichment/policies/:id" element={<EnrichmentPolicyPage />} />
      </Routes>
      <Endereco />
    </MemoryRouter>,
  )
}

/** A v3 tirou a regra que a v2 tinha e trouxe outra, por outra pessoa. */
const V3_DA_ANA = {
  id: "v3",
  version_number: 3,
  commit_message: "troca a regra",
  author_user_id: 7,
  author: "Ana",
  created_at: "2026-09-01T12:00:00Z",
  is_current: true,
  summary: { rule_count: 1 },
}

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.clear()
  mockedApi.listEnrichmentPolicies.mockResolvedValue([policy()])
  mockedApi.listEnrichers.mockResolvedValue([])
  mockedApi.listEnrichmentTables.mockResolvedValue([])
  mockedApi.listEnrichmentSources.mockResolvedValue([])
  mockedApi.listMappings.mockResolvedValue([])
  mockedApi.listEnrichmentPolicyVersions.mockResolvedValue([
    {
      id: "v3",
      version_number: 3,
      commit_message: "vigente",
      author_user_id: 1,
      created_at: "2026-09-01T00:00:00Z",
      is_current: true,
      summary: { rule_count: 1 },
    },
  ] as never)
  mockedApi.getEnrichmentPolicyVersion.mockResolvedValue({
    id: "v3",
    version_number: 3,
    rules: [rule("regra-site")],
  } as never)
  mockedApi.listEnrichmentKeySources.mockResolvedValue({
    organization_id: 1,
    from_active_mappings: true,
    suggestions: [{ path: "normalized.src_endpoint.ip" }],
  } as never)
})

describe("EnrichmentPolicyPage", () => {
  it("abre com as regras da versão vigente e sem alterações pendentes", async () => {
    mount()
    await screen.findByText("contexto-de-ativo")

    // O editor abre hidratado porque publicar substitui a lista inteira: abrir
    // vazio publicaria uma versão com uma regra só.
    expect(await screen.findByTestId("policy-rule-editor")).toBeInTheDocument()
    expect(screen.queryByTestId("unpublished-badge")).not.toBeInTheDocument()
    expect(screen.getByTestId("policy-diff-empty")).toBeInTheDocument()
  })

  it("não grava rascunho quando nada foi alterado", async () => {
    // Gravar um rascunho idêntico ao publicado faria toda abertura da página
    // anunciar alterações que não existem.
    mount()
    await screen.findByTestId("policy-rule-editor")
    await waitFor(() => {
      expect(window.localStorage.getItem(DRAFT_KEY)).toBeNull()
    })
  })

  it("grava o rascunho ao editar e o anuncia no cabeçalho", async () => {
    mount()
    await screen.findByTestId("policy-rule-editor")

    fireEvent.click(screen.getByTestId("add-rule"))

    expect(await screen.findByTestId("unpublished-badge")).toBeInTheDocument()
    await waitFor(() => {
      expect(window.localStorage.getItem(DRAFT_KEY)).not.toBeNull()
    })
    const saved = JSON.parse(window.localStorage.getItem(DRAFT_KEY)!)
    expect(saved.baseVersionId).toBe("v3")
    expect(saved.rules).toHaveLength(2)
  })

  it("restaura o rascunho e AVISA que não é o que está valendo", async () => {
    window.localStorage.setItem(
      DRAFT_KEY,
      JSON.stringify({
        rules: [rule("regra-site"), rule("rascunho")],
        baseVersionId: "v3",
        savedAt: Date.now(),
      }),
    )
    mount()

    // Sem o aviso o operador acha que está vendo produção e publica um
    // rascunho que já tinha esquecido.
    expect(
      await screen.findByText(/tinha alterações não publicadas aqui/i),
    ).toBeInTheDocument()
    expect(screen.getByTestId("unpublished-badge")).toBeInTheDocument()
  })

  it("rascunho feito sobre uma versão que não é mais a vigente volta em conflito, sem ser apagado", async () => {
    // Aplicar calado por cima da v3 apagaria o que ela trouxe; apagar o
    // rascunho calado, como era, jogava fora o trabalho da pessoa.
    window.localStorage.setItem(
      DRAFT_KEY,
      JSON.stringify({ rules: [rule("antiga"), rule("minha")], baseVersionId: "v2", savedAt: Date.now() }),
    )
    mockedApi.listEnrichmentPolicyVersions.mockResolvedValue([
      V3_DA_ANA,
      { ...V3_DA_ANA, id: "v2", version_number: 2, is_current: false, author: "Bruno" },
    ] as never)
    mockedApi.getEnrichmentPolicyVersion.mockImplementation((async (_p: string, v: string) =>
      v === "v2"
        ? { id: "v2", version_number: 2, rules: [rule("antiga")] }
        : { id: "v3", version_number: 3, rules: [rule("regra-site")] }) as never)
    mount()

    const aviso = await screen.findByTestId("stale-base")
    expect(aviso).toHaveTextContent(/v3/)
    expect(aviso).toHaveTextContent(/Ana/)
    expect(aviso).toHaveTextContent(/troca a regra/)
    expect(screen.getByDisplayValue("minha")).toBeInTheDocument()
    expect(window.localStorage.getItem(DRAFT_KEY)).not.toBeNull()
    // Publicar direto fica fechado: a saída é pelas duas opções do aviso.
    expect(screen.getByRole("button", { name: /^Publicar v4/i })).toBeDisabled()
  })

  it("publicar limpa o rascunho e zera o diff", async () => {
    mockedApi.commitEnrichmentPolicyVersion.mockResolvedValue({
      id: "v4",
      version_number: 4,
      summary: { rule_count: 2 },
    } as never)
    mount()
    await screen.findByTestId("policy-rule-editor")

    fireEvent.click(screen.getByTestId("add-rule"))
    await screen.findByTestId("unpublished-badge")

    fireEvent.change(screen.getByLabelText(/Mensagem do commit/i), {
      target: { value: "adiciona regra" },
    })
    fireEvent.click(screen.getByRole("button", { name: /Publicar v/i }))

    await waitFor(() => {
      expect(mockedApi.commitEnrichmentPolicyVersion).toHaveBeenCalled()
    })
    // Manter o rascunho faria a página anunciar alterações pendentes segundos
    // depois de publicá-las.
    //
    // Este teste prova a PROPRIEDADE, não uma linha: ela é sustentada por dois
    // mecanismos (a limpeza explícita no fluxo de publicação e o efeito que
    // apaga o rascunho quando o editor volta a ficar igual ao publicado).
    // Mutar qualquer um dos dois isoladamente mantém o teste verde, e isso é o
    // resultado esperado de uma defesa em profundidade — não um teste fraco.
    await waitFor(() => {
      expect(window.localStorage.getItem(DRAFT_KEY)).toBeNull()
    })
    expect(await screen.findByTestId("policy-diff-empty")).toBeInTheDocument()
  })

  it("descartar alterações volta para a versão vigente", async () => {
    mount()
    await screen.findByTestId("policy-rule-editor")

    fireEvent.click(screen.getByTestId("add-rule"))
    await screen.findByTestId("unpublished-badge")

    fireEvent.click(screen.getByRole("button", { name: /Descartar alterações/i }))
    // Jogar fora o que foi escrito não tem volta, e por isso pergunta.
    const dialogo = await screen.findByRole("alertdialog")
    expect(screen.getByTestId("unpublished-badge")).toBeInTheDocument()
    fireEvent.click(within(dialogo).getByRole("button", { name: /Descartar alterações/i }))

    await waitFor(() => {
      expect(screen.queryByTestId("unpublished-badge")).not.toBeInTheDocument()
    })
    expect(window.localStorage.getItem(DRAFT_KEY)).toBeNull()
  })

  it("exige mensagem de commit antes de publicar", async () => {
    mount()
    await screen.findByTestId("policy-rule-editor")
    fireEvent.click(screen.getByTestId("add-rule"))

    fireEvent.click(screen.getByRole("button", { name: /Publicar v/i }))

    expect(await screen.findByText(/Descreva a mudança antes de publicar/i)).toBeInTheDocument()
    expect(mockedApi.commitEnrichmentPolicyVersion).not.toHaveBeenCalled()
  })

  it("política inexistente mostra erro em vez de tela vazia", async () => {
    mockedApi.listEnrichmentPolicies.mockResolvedValue([])
    mount()
    expect(await screen.findByText(/Política não encontrada/i)).toBeInTheDocument()
  })
})

describe("EnrichmentPolicyPage: publicar, conflito e situação", () => {
  async function adicionaEDescreve(texto = "minha mudança") {
    await screen.findByTestId("policy-rule-editor")
    fireEvent.click(screen.getByTestId("add-rule"))
    await screen.findByTestId("unpublished-badge")
    fireEvent.change(screen.getByLabelText(/Mensagem do commit/i), { target: { value: texto } })
  }

  it("409 ao publicar preserva o rascunho, e publicar por cima vai com a base nova", async () => {
    mockedApi.commitEnrichmentPolicyVersion.mockRejectedValueOnce(
      apiError(409, "enrichment.stale_base", "A versão vigente mudou.", {
        current_version_id: "v5",
        current_version_number: 5,
        author: "Ana",
        created_at: "2026-09-02T12:00:00Z",
      }),
    )
    mount()
    await adicionaEDescreve()
    mockedApi.listEnrichmentPolicies.mockResolvedValue([policy({ current_version_id: "v5" })])
    mockedApi.listEnrichmentPolicyVersions.mockResolvedValue([
      { ...V3_DA_ANA, id: "v5", version_number: 5 },
    ] as never)
    mockedApi.getEnrichmentPolicyVersion.mockResolvedValue({
      id: "v5",
      version_number: 5,
      rules: [rule("regra-site"), rule("da-ana")],
    } as never)
    fireEvent.click(screen.getByRole("button", { name: /^Publicar v4/i }))

    const aviso = await screen.findByTestId("stale-base")
    expect(mockedApi.commitEnrichmentPolicyVersion.mock.calls[0][1]).toMatchObject({
      base_version_id: "v3",
    })
    expect(aviso).toHaveTextContent(/da-ana/)
    expect(screen.getAllByTestId(/^rule-card-/)).toHaveLength(2)
    expect(screen.getByLabelText(/Mensagem do commit/i)).toHaveValue("minha mudança")

    mockedApi.commitEnrichmentPolicyVersion.mockResolvedValue({
      id: "v6",
      version_number: 6,
      summary: { rule_count: 2 },
    } as never)
    fireEvent.click(within(aviso).getByRole("button", { name: "Publicar por cima" }))
    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/Ana/)
    fireEvent.click(within(dialogo).getByRole("button", { name: "Publicar por cima" }))
    await waitFor(() =>
      expect(mockedApi.commitEnrichmentPolicyVersion.mock.calls[1][1]).toMatchObject({
        base_version_id: "v5",
      }),
    )
  })

  it("sem nada a publicar, o botão fica desabilitado", async () => {
    mount()
    await screen.findByTestId("policy-rule-editor")
    expect(screen.getByRole("button", { name: /^Publicar v4/i })).toBeDisabled()
  })

  it("o número da próxima versão conta a partir da maior, não da vigente", async () => {
    // Depois de voltar para a v1, a próxima é a v4, não a v2.
    mockedApi.listEnrichmentPolicies.mockResolvedValue([policy({ current_version_id: "v1" })])
    mockedApi.listEnrichmentPolicyVersions.mockResolvedValue([
      { ...V3_DA_ANA, is_current: false },
      { ...V3_DA_ANA, id: "v1", version_number: 1 },
    ] as never)
    mockedApi.getEnrichmentPolicyVersion.mockResolvedValue({
      id: "v1",
      version_number: 1,
      rules: [rule("regra-site")],
    } as never)
    mount()
    expect(await screen.findByRole("button", { name: /^Publicar v4/i })).toBeInTheDocument()
  })

  it("política desligada oferece publicar e habilitar num passo só", async () => {
    mockedApi.listEnrichmentPolicies.mockResolvedValue([policy({ enabled: false, is_active: false })])
    mockedApi.commitEnrichmentPolicyVersion.mockResolvedValue({ id: "v4", version_number: 4 } as never)
    mount()
    await adicionaEDescreve()
    fireEvent.click(screen.getByRole("button", { name: /Publicar a v4 e habilitar/i }))

    await waitFor(() =>
      expect(mockedApi.setEnrichmentPolicyEnabled).toHaveBeenCalledWith(POLICY_ID, true),
    )
    expect(mockedApi.commitEnrichmentPolicyVersion).toHaveBeenCalledTimes(1)
  })

  it("publicou e não habilitou: diz as duas coisas", async () => {
    mockedApi.listEnrichmentPolicies.mockResolvedValue([policy({ enabled: false, is_active: false })])
    mockedApi.commitEnrichmentPolicyVersion.mockResolvedValue({ id: "v4", version_number: 4 } as never)
    mockedApi.setEnrichmentPolicyEnabled.mockRejectedValueOnce(new Error("já existe outra"))
    mount()
    await adicionaEDescreve()
    fireEvent.click(screen.getByRole("button", { name: /Publicar a v4 e habilitar/i }))

    expect(await screen.findByText(/já existe outra/)).toBeInTheDocument()
    expect(screen.getByText(/v4.*publicada/i)).toBeInTheDocument()
  })

  it("com outra política valendo na organização, não oferece habilitar e diz qual é", async () => {
    mockedApi.listEnrichmentPolicies.mockResolvedValue([
      policy({ enabled: false, is_active: false }),
      policy({ id: "p2", name: "outra-politica" }),
    ])
    mount()
    await screen.findByTestId("policy-rule-editor")
    expect(screen.queryByRole("button", { name: /e habilitar/i })).not.toBeInTheDocument()
    expect(screen.getByTestId("publish-bar")).toHaveTextContent("outra-politica")
  })

  it("desabilitar pergunta com o efeito antes, e guarda o rascunho", async () => {
    mount()
    await screen.findByTestId("policy-rule-editor")
    fireEvent.click(screen.getByTestId("add-rule"))
    fireEvent.click(screen.getByRole("button", { name: "Desabilitar" }))
    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/Acme/)
    expect(mockedApi.setEnrichmentPolicyEnabled).not.toHaveBeenCalled()
    fireEvent.click(within(dialogo).getByRole("button", { name: "Desabilitar" }))

    await waitFor(() =>
      expect(mockedApi.setEnrichmentPolicyEnabled).toHaveBeenCalledWith(POLICY_ID, false),
    )
    expect(screen.getAllByTestId(/^rule-card-/)).toHaveLength(2)
  })

  it("recusa por regra marca o campo e diz qual regra", async () => {
    mockedApi.commitEnrichmentPolicyVersion.mockRejectedValueOnce(
      apiError(422, "enrichment.policy_invalid", "Regra regra-site: caminho inválido.", {
        field: "key.source",
        rule_index: 0,
        problems: [{ rule_index: 0, field: "key.source", message: "Regra regra-site: caminho inválido." }],
      }),
    )
    mount()
    await adicionaEDescreve()
    fireEvent.click(screen.getByRole("button", { name: /^Publicar v4/i }))

    await waitFor(() =>
      expect(screen.getAllByLabelText("Origem da chave")[0]).toHaveAttribute("aria-invalid", "true"),
    )
    // A causa é dita no campo, uma vez só; perto do botão fica o resumo.
    expect(screen.getAllByText(/caminho inválido/)).toHaveLength(1)
    expect(screen.getByTestId("publish-bar")).toHaveTextContent(/Não publicado/)
  })

  it("política em vigor que não roda diz o que impede", async () => {
    mockedApi.listEnrichmentPolicies.mockResolvedValue([policy({ enabled: true, is_active: true })])
    mockedApi.getEnrichmentReadiness.mockResolvedValue({
      organization_id: 1,
      ready: false,
      state: "blocked",
      steps: [
        { key: "policy", status: "ok", title: "Política em vigor", detail: "1 regra.", blocking: false },
        { key: "cache_l2", status: "blocked", title: "Cache dedicado (Redis)", detail: "Não configurado.", blocking: true },
      ],
    } as never)
    mount()

    const aviso = await screen.findByTestId("active-blocked")
    expect(aviso).toHaveTextContent("Cache dedicado (Redis): Não configurado.")
    expect(aviso).not.toHaveTextContent("1 regra.")
    expect(within(aviso).getByRole("link")).toHaveAttribute("href", "/enrichment")
    expect(mockedApi.getEnrichmentReadiness).toHaveBeenCalledWith({ organization_id: 1 })
  })

  it("falha sem campo culpado leva o foco ao aviso, e não ao começo da página", async () => {
    mockedApi.commitEnrichmentPolicyVersion.mockRejectedValueOnce(new TypeError("Failed to fetch"))
    mount()
    await adicionaEDescreve()
    fireEvent.click(screen.getByRole("button", { name: /^Publicar v4/i }))

    const aviso = await screen.findByText(/Não foi possível falar com o servidor/i)
    await waitFor(() => expect(document.activeElement).toContainElement(aviso))
  })

  it("?add= abre com a regra pronta para a tabela publicada, uma vez só", async () => {
    mockedApi.listEnrichers.mockResolvedValue([
      {
        name: "table_cidr",
        label: "Tabela",
        category: "table",
        mode: "local",
        key_kinds: ["ip"],
        egress: "none",
        required_secrets: [],
        output_fields: {},
      },
    ] as never)
    mockedApi.listEnrichmentTables.mockResolvedValue([
      { id: "t1", organization_id: 1, name: "rede", match_mode: "cidr", current_version_id: "tv1" },
      { id: "t2", organization_id: 2, name: "de-outro-cliente", match_mode: "cidr", current_version_id: "x" },
    ] as never)
    mockedApi.getEnrichmentTableFields.mockResolvedValue({ fields: ["site"] } as never)
    mount("?add=table_cidr&table=rede")

    await waitFor(() => expect(screen.getAllByTestId(/^rule-card-/)).toHaveLength(2))
    await waitFor(() => expect(screen.getByTestId("location")).toBeEmptyDOMElement())
    expect(screen.getByTestId("rule-card-1")).toHaveTextContent("rede")

    // Opção de tabela é só da organização da política.
    fireEvent.click(within(screen.getByTestId("rule-card-1")).getByLabelText("Tabela"))
    expect(screen.queryByRole("option", { name: /de-outro-cliente/ })).not.toBeInTheDocument()
  })

  it("?rule= de regra que não está mais na política avisa", async () => {
    mount("?rule=sumiu")
    expect(await screen.findByText(/sumiu/)).toBeInTheDocument()
  })

  it("opções que não carregaram não escondem a política nem afirmam que as tabelas sumiram", async () => {
    mockedApi.listEnrichmentTables.mockRejectedValueOnce(new Error("500"))
    mount()
    expect(await screen.findByTestId("load-failure")).toBeInTheDocument()
    expect(screen.queryByTestId("policy-rule-editor")).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Tentar novamente" }))
    expect(await screen.findByTestId("policy-rule-editor")).toBeInTheDocument()
  })
})
