/**
 * Teste a seco: o resultado é por regra, com motivo.
 *
 * "+0 bytes" não separava "não está na tabela" de "o evento não tem o campo"
 * nem de "depende de consulta externa, que não é feita aqui".
 */
import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { DryRunPanel } from "@/components/enrichment/DryRunPanel"
import * as api from "@/services/api"
import type { EnrichmentPolicy, EnrichmentRule } from "@/services/api"
import { apiError } from "@/test/apiError"

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const policy = { id: "p1", organization_id: 7, name: "contexto" } as EnrichmentPolicy
const rules = [
  {
    id: "site",
    enricher: "table_cidr",
    table: "rede",
    key: { source: "normalized.src_endpoint.ip", kind: "ip" },
    outputs: [{ from: "site", target: "_centralops.enrichment.src.site" }],
    tags: [],
    on_miss: "skip",
  },
] as EnrichmentRule[]

const linha = (over: Record<string, unknown>) => ({
  rule_id: "site",
  rule_index: 0,
  enricher: "table_cidr",
  status: "hit",
  reason: null,
  message: "Achou 10.0.5.0/24 na tabela rede.",
  table: "rede",
  source: null,
  key_path: "normalized.src_endpoint.ip",
  key: "10.0.5.7",
  written: [],
  missing_fields: [],
  ...over,
})

function mount() {
  return render(
    <MemoryRouter>
      <DryRunPanel policy={policy} rules={rules} />
    </MemoryRouter>,
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  mockedApi.listEnrichmentSampleSources.mockResolvedValue({
    available: true,
    sources: [{ vendor: "fortinet", event_type: "traffic", sample_count: 12 }],
  } as never)
})

describe("DryRunPanel", () => {
  it("manda a política, para o servidor usar as tabelas publicadas dela, e mostra cada regra", async () => {
    mockedApi.dryRunEnrichment.mockResolvedValue({
      enriched: {},
      bytes_added: 20,
      rules: [
        linha({ written: [{ target: "_centralops.enrichment.src.site", value: "filial-sp" }] }),
        linha({
          rule_index: 1,
          rule_id: "vt",
          status: "not_tested",
          reason: "external",
          message: "Consulta externa não é feita no teste.",
        }),
        linha({
          rule_index: 2,
          rule_id: "usuario",
          status: "not_applicable",
          reason: "missing_key",
          message: "O evento não tem normalized.actor.user.name.",
        }),
      ],
    } as never)
    mount()
    fireEvent.click(screen.getByRole("button", { name: /^Testar/ }))

    expect(await screen.findByTestId("dry-run-rule-0")).toHaveTextContent(/src\.site = filial-sp/)
    expect(mockedApi.dryRunEnrichment).toHaveBeenCalledWith(
      expect.objectContaining({ policy_id: "p1" }),
    )
    expect(screen.getByTestId("dry-run-rule-1")).toHaveTextContent(/não testada/)
    expect(screen.getByTestId("dry-run-rule-2")).toHaveTextContent(/não tem normalized\.actor/)
    expect(screen.getByRole("status")).toHaveTextContent(/1 de 3/)
    // A consulta externa aponta para onde ela pode ser testada.
    expect(screen.getByRole("link")).toHaveAttribute("href", "/enrichment/sources")
  })

  it("evento real vem normalizado pelo mapeamento em vigor", async () => {
    mockedApi.getEnrichmentSampleEvent.mockResolvedValue({
      event: { normalized: { src_endpoint: { ip: "10.0.5.7" } } },
      mapping_version_number: 4,
    } as never)
    mount()
    fireEvent.click(await screen.findByRole("button", { name: /evento real/i }))

    await waitFor(() =>
      expect(mockedApi.getEnrichmentSampleEvent).toHaveBeenCalledWith({
        organization_id: 7,
        vendor: "fortinet",
        event_type: "traffic",
      }),
    )
    expect(await screen.findByTestId("sample-label")).toHaveTextContent(/v4/)
    expect((screen.getByLabelText(/Evento de exemplo/i) as HTMLTextAreaElement).value).toContain("10.0.5.7")
  })

  it("sem evento normalizado, diz por quê em vez de testar vazio", async () => {
    mockedApi.getEnrichmentSampleEvent.mockResolvedValue({
      event: null,
      message: "Não há mapeamento ativo para fortinet · traffic.",
    } as never)
    mount()
    fireEvent.click(await screen.findByRole("button", { name: /evento real/i }))
    expect(await screen.findByText(/Não há mapeamento ativo/)).toBeInTheDocument()
  })

  it("exemplo que não é JSON marca o campo e leva o foco até ele", async () => {
    mount()
    const campo = screen.getByLabelText(/Evento de exemplo/i)
    fireEvent.change(campo, { target: { value: "{ quebrado" } })
    fireEvent.click(screen.getByRole("button", { name: /^Testar/ }))
    await waitFor(() => expect(campo).toHaveFocus())
    expect(campo).toHaveAttribute("aria-invalid", "true")
    expect(mockedApi.dryRunEnrichment).not.toHaveBeenCalled()
  })

  it("recusa do servidor aparece no painel", async () => {
    mockedApi.dryRunEnrichment.mockRejectedValue(
      apiError(422, "enrichment.policy_invalid", "Regra site: destino inválido."),
    )
    mount()
    fireEvent.click(screen.getByRole("button", { name: /^Testar/ }))
    expect(await screen.findByText("Regra site: destino inválido.")).toBeInTheDocument()
  })
})
