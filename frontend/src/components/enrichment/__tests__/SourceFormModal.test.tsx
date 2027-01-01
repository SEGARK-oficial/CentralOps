/**
 * Cadastro de fonte: testar antes de salvar e consentir o egresso.
 *
 * Duas propriedades, e as duas existem porque o custo do erro é assimétrico:
 *
 * 1. **Testar antes de salvar.** Sem isso, o único jeito de descobrir que a
 *    chave está errada era gravar, esperar o ciclo e ler a aba de Execução —
 *    o operador só sabia que errou depois de a credencial já estar no banco e
 *    a política já publicada.
 * 2. **Consentimento explícito de egresso.** O selo do catálogo *informa* que a
 *    fonte manda indicador para fora; cadastrar a credencial é o que de fato
 *    *faz* isso acontecer. Em ambiente regulado, essa decisão precisa ser
 *    deliberada, não efeito colateral de preencher um formulário.
 */

import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest"
import { SourceFormModal } from "@/components/enrichment/SourceFormModal"
import * as api from "@/services/api"
import type { EnricherCatalogItem, EnrichmentSource } from "@/services/api"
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

function enricher(over: Partial<EnricherCatalogItem> = {}): EnricherCatalogItem {
  return {
    name: "virustotal",
    label: "VirusTotal",
    category: "Threat Intel",
    description: "Reputação.",
    icon_id: null,
    docs_url: null,
    tier: "beta",
    order: 0,
    mode: "remote",
    key_kinds: ["ip", "file_hash"],
    supports_bulk: true,
    suggested_ttl_s: 3600,
    license: "core",
    egress: "third_party",
    required_secrets: ["api_key"],
    output_fields: {},
    ...over,
  } as EnricherCatalogItem
}

const semEgresso = enricher({
  name: "table_cidr",
  label: "Tabela CIDR",
  egress: "none",
  required_secrets: [],
  mode: "local",
})

const fonteSalva: EnrichmentSource = {
  id: "s1",
  organization_id: 1,
  name: "vt-prod",
  enricher: "virustotal",
  description: null,
  config: {},
  secret_configured: true,
  enabled: true,
  shared_organization_ids: [],
  last_test_at: null,
  last_test_ok: null,
  last_test_message: null,
}

function mount(source: EnrichmentSource | null = null) {
  const onSaved = vi.fn()
  render(
    <SourceFormModal
      open
      source={source}
      enrichers={[enricher(), semEgresso]}
      organizations={[{ id: 1, name: "Acme" }]}
      onClose={vi.fn()}
      onSaved={onSaved}
    />,
  )
  return onSaved
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe("SourceFormModal", () => {
  it("testa com a credencial digitada, sem gravar a fonte", async () => {
    mockedApi.testEnrichmentSourceDraft.mockResolvedValue({
      ok: true,
      message: "Credencial aceita pelo provedor.",
    })
    mount()

    fireEvent.change(screen.getByLabelText(/^Credencial/i), {
      target: { value: "chave-nova" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Testar" }))

    await waitFor(() =>
      expect(mockedApi.testEnrichmentSourceDraft).toHaveBeenCalled(),
    )
    expect(mockedApi.testEnrichmentSourceDraft.mock.calls[0][0].secret).toBe(
      "chave-nova",
    )
    expect(await screen.findByText(/Credencial aceita/i)).toBeInTheDocument()
    // Testar não cria fonte nenhuma.
    expect(mockedApi.createEnrichmentSource).not.toHaveBeenCalled()
  })

  it("na edição sem mexer na credencial, sonda a fonte GRAVADA", async () => {
    // É a sondagem mais fiel: usa exatamente o que o worker usaria.
    mockedApi.testEnrichmentSource.mockResolvedValue({ ok: true, message: "Conexão ok." })
    mount(fonteSalva)

    fireEvent.click(screen.getByRole("button", { name: "Testar" }))

    await waitFor(() => expect(mockedApi.testEnrichmentSource).toHaveBeenCalledWith("s1"))
    expect(mockedApi.testEnrichmentSourceDraft).not.toHaveBeenCalled()
  })

  it("na edição COM credencial nova, sonda o rascunho e cita a fonte", async () => {
    mockedApi.testEnrichmentSourceDraft.mockResolvedValue({ ok: true, message: "ok" })
    mount(fonteSalva)

    fireEvent.change(screen.getByLabelText(/^Credencial/i), {
      target: { value: "chave-rotacionada" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Testar" }))

    await waitFor(() =>
      expect(mockedApi.testEnrichmentSourceDraft).toHaveBeenCalled(),
    )
    const payload = mockedApi.testEnrichmentSourceDraft.mock.calls[0][0]
    expect(payload.secret).toBe("chave-rotacionada")
    expect(payload.source_id).toBe("s1")
    // A fonte gravada NÃO é sondada: ela ainda tem a credencial antiga.
    expect(mockedApi.testEnrichmentSource).not.toHaveBeenCalled()
  })

  it("não salva fonte com egresso a terceiro sem consentimento", async () => {
    mount()

    fireEvent.change(screen.getByLabelText(/^Nome/i), { target: { value: "vt-prod" } })
    fireEvent.change(screen.getByLabelText(/^Credencial/i), {
      target: { value: "chave" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Nova fonte" }))

    expect(
      await screen.findByText(/Confirme o envio de indicadores a terceiro/i),
    ).toBeInTheDocument()
    expect(mockedApi.createEnrichmentSource).not.toHaveBeenCalled()
    // R2-8.3: foco vai para o checkbox de consentimento, não fica preso no topo.
    expect(document.activeElement).toBe(screen.getByTestId("egress-ack").querySelector("input"))
  })

  it("R2-8.3: nome vazio foca o campo Nome (não só o banner genérico)", async () => {
    mount()
    fireEvent.click(screen.getByRole("button", { name: "Nova fonte" }))

    expect(await screen.findByText(/Informe um nome/i)).toBeInTheDocument()
    expect(document.activeElement).toBe(screen.getByLabelText(/^Nome/i))
    expect(screen.getByLabelText(/^Nome/i)).toHaveAttribute("aria-invalid", "true")
  })

  it("salva depois do consentimento, e diz quais indicadores saem", async () => {
    mockedApi.createEnrichmentSource.mockResolvedValue(fonteSalva)
    const onSaved = mount()

    // A consequência é nomeada: não "egresso", mas quais tipos de indicador.
    expect(screen.getByTestId("egress-ack")).toHaveTextContent(/Endereço IP, Hash de arquivo/)

    fireEvent.change(screen.getByLabelText(/^Nome/i), { target: { value: "vt-prod" } })
    fireEvent.change(screen.getByLabelText(/^Credencial/i), {
      target: { value: "chave" },
    })
    fireEvent.click(screen.getByTestId("egress-ack").querySelector("input")!)
    fireEvent.click(screen.getByRole("button", { name: "Nova fonte" }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
  })

  it("enricher sem egresso não pede consentimento nenhum", async () => {
    // Pedir autorização para uma tabela local seria ruído, e ruído treina o
    // operador a marcar caixas sem ler.
    mockedApi.createEnrichmentSource.mockResolvedValue({
      ...fonteSalva,
      enricher: "table_cidr",
    })
    const onSaved = mount()

    // O Select do design system é botão + listbox, não `<select>` nativo:
    // `fireEvent.change` não dispara nada e o teste passaria medindo o
    // enricher anterior.
    fireEvent.click(screen.getByLabelText(/^Provedor/i))
    fireEvent.click(await screen.findByRole("option", { name: /table_cidr/i }))
    await waitFor(() => {
      expect(screen.queryByTestId("egress-ack")).not.toBeInTheDocument()
    })

    fireEvent.change(screen.getByLabelText(/^Nome/i), { target: { value: "rede" } })
    fireEvent.click(screen.getByRole("button", { name: "Nova fonte" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
  })

  it("editar fonte existente não reapresenta o consentimento em branco", async () => {
    // O consentimento foi dado na criação. Reapresentá-lo vazio faria toda
    // edição de porta parecer uma autorização nova.
    mockedApi.updateEnrichmentSource.mockResolvedValue(fonteSalva)
    const onSaved = mount(fonteSalva)

    expect(screen.getByTestId("egress-ack").querySelector("input")).toBeChecked()
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
  })
})

describe("SourceFormModal — toda a subárvore", () => {
  const orgs = [
    { id: 1, name: "Matriz" },
    { id: 2, name: "Filha A" },
    { id: 3, name: "Filha B" },
  ]

  function mountMsp(source: EnrichmentSource | null = null) {
    const onSaved = vi.fn()
    render(
      <SourceFormModal
        open
        source={source}
        enrichers={[enricher(), semEgresso]}
        organizations={orgs}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    )
    return onSaved
  }

  it("marcar 'todas as filhas' envia o flag na criação", async () => {
    mockedApi.createEnrichmentSource.mockResolvedValue(fonteSalva)
    const onSaved = mountMsp()
    fireEvent.change(screen.getByLabelText(/^Nome/i), { target: { value: "vt-prod" } })
    fireEvent.change(screen.getByLabelText(/^Credencial/i), { target: { value: "chave" } })
    fireEvent.click(screen.getByTestId("egress-ack").querySelector("input")!)

    const todas = screen.getByRole("checkbox", { name: /inclusive as criadas depois/i })
    expect(todas).not.toBeChecked()
    fireEvent.click(todas)
    fireEvent.click(screen.getByRole("button", { name: "Nova fonte" }))

    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(mockedApi.createEnrichmentSource).toHaveBeenCalledWith(
      expect.objectContaining({ share_with_descendants: true }),
    )
  })

  it("editar fonte que já atende a subárvore mostra e preserva o flag", async () => {
    mockedApi.updateEnrichmentSource.mockResolvedValue(fonteSalva)
    const onSaved = mountMsp({
      ...fonteSalva,
      shared_organization_ids: [2, 3],
      share_with_descendants: true,
    })
    expect(screen.getByRole("checkbox", { name: /inclusive as criadas depois/i })).toBeChecked()
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    expect(mockedApi.updateEnrichmentSource).toHaveBeenCalledWith(
      "s1",
      expect.objectContaining({ share_with_descendants: true, shared_organization_ids: [2, 3] }),
    )
  })
})

describe("SourceFormModal: endereço, credencial e recusas", () => {
  const comEndereco = enricher({
    name: "opencti",
    label: "OpenCTI",
    egress: "internal",
    config_schema: {
      type: "object",
      required: ["url"],
      properties: {
        url: { type: "string", title: "Url" },
        requests_per_minute: { type: "integer", title: "Requests Per Minute", default: 60 },
      },
    },
  } as Partial<EnricherCatalogItem>)
  const fonte: EnrichmentSource = {
    ...fonteSalva,
    name: "cti",
    enricher: "opencti",
    config: { url: "https://cti.example.com" },
  }

  function abre(source: EnrichmentSource | null = fonte) {
    const onSaved = vi.fn()
    render(
      <SourceFormModal
        open
        source={source}
        enrichers={[comEndereco]}
        organizations={[{ id: 1, name: "Cliente A" }]}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    )
    return onSaved
  }

  it("campo da fonte tem rótulo e ajuda, não o nome técnico do servidor", () => {
    abre()
    expect(screen.getByLabelText(/^Endereço/i)).toHaveValue("https://cti.example.com")
    expect(screen.queryByText("Requests Per Minute")).not.toBeInTheDocument()
  })

  it("mudar o endereço sem redigitar a credencial leva o foco ao campo dela", async () => {
    mockedApi.updateEnrichmentSource.mockRejectedValue(
      apiError(422, "enrichment.secret_required_for_new_address", "Digite a credencial de novo.", {
        field: "secret",
      }),
    )
    const onSaved = abre()
    fireEvent.change(screen.getByLabelText(/^Endereço/i), {
      target: { value: "https://outro.example.com" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))

    await waitFor(() => expect(screen.getByLabelText(/^Credencial/i)).toHaveFocus())
    expect(screen.getByLabelText(/^Credencial/i)).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByRole("alert")).toHaveTextContent("Digite a credencial de novo.")
    expect(onSaved).not.toHaveBeenCalled()
  })

  it("endereço mexido não é testado com a fonte gravada", async () => {
    mockedApi.testEnrichmentSourceDraft.mockResolvedValue({ ok: true, message: "ok" })
    abre()
    fireEvent.change(screen.getByLabelText(/^Endereço/i), {
      target: { value: "https://outro.example.com" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Testar" }))

    await waitFor(() => expect(mockedApi.testEnrichmentSourceDraft).toHaveBeenCalled())
    expect(mockedApi.testEnrichmentSource).not.toHaveBeenCalled()
  })

  it("configuração recusada marca o campo culpado", async () => {
    mockedApi.updateEnrichmentSource.mockRejectedValue(
      apiError(422, "enrichment.invalid_source_config", "Configuração inválida.", {
        field: "config.url",
        problems: [{ field: "config.url", message: "Use http ou https." }],
      }),
    )
    abre()
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))

    expect(await screen.findByText("Use http ou https.")).toBeInTheDocument()
    const campo = screen.getByLabelText(/^Endereço/i)
    expect(campo).toHaveAttribute("aria-invalid", "true")
    expect(campo).toHaveFocus()
  })

  it("avisa quem chamou que os valores salvos foram os que passaram no teste", async () => {
    mockedApi.testEnrichmentSourceDraft.mockResolvedValue({ ok: true, message: "ok" })
    mockedApi.updateEnrichmentSource.mockResolvedValue(fonte)
    const onSaved = abre()
    fireEvent.change(screen.getByLabelText(/^Credencial/i), { target: { value: "nova" } })
    fireEvent.click(screen.getByRole("button", { name: "Testar" }))
    await screen.findByText("ok")
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))

    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(fonte, { tested: true }))
  })

  it("editar mostra por que o último teste falhou", () => {
    abre({
      ...fonte,
      last_test_ok: false,
      last_test_at: new Date().toISOString(),
      last_test_message: "401: credencial recusada",
    })
    expect(screen.getByTestId("source-last-failure")).toHaveTextContent("401: credencial recusada")
  })

  it("rede fora não aparece como mensagem do navegador", async () => {
    mockedApi.updateEnrichmentSource.mockRejectedValue(new TypeError("Failed to fetch"))
    abre()
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))
    expect(await screen.findByRole("alert")).not.toHaveTextContent("Failed to fetch")
  })
})
