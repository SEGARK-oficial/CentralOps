/**
 * TableVersionsModal tests.
 *
 * Cobre:
 * - Carrega e mostra o histórico de versões ao abrir.
 * - Estado vazio quando não há versão publicada.
 * - JSON inválido nas linhas é rejeitado sem chamar a API.
 * - Mensagem de commit obrigatória.
 * - Publicação bem-sucedida chama onChanged e mostra Notice de sucesso.
 * - Rollback pede confirmação com o efeito; versão vigente não mostra botão de reverter.
 * - Descarte, versão vigente ilegível e publicação de outra pessoa no meio.
 */

import { render, screen, fireEvent, waitFor, within } from "@testing-library/react"
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest"
import { TableVersionsModal } from "../TableVersionsModal"
import * as api from "@/services/api"
import type { EnrichmentTable, EnrichmentTableVersion } from "@/services/api"
import i18n from "@/i18n"
import { apiError } from "@/test/apiError"

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

/**
 * Seleciona a entrada por JSON.
 *
 * O modo padrão passou a ser a planilha, porque é o formato em que CMDB, plano
 * de rede e allowlist de fato existem. O JSON continua, para quem automatiza ou
 * já exporta assim — e é o que estes três testes exercitam.
 */
const escolheJson = () => {
  fireEvent.click(screen.getByRole("tab", { name: "JSON" }))
}

beforeEach(() => {
  // Limpa o HISTÓRICO de chamadas (não as implementações — isso seria
  // `resetAllMocks`). Sem isto os casos acumulam chamadas entre si, e uma
  // asserção sobre `mock.calls[0]` lê a requisição de OUTRO teste. Custou dois
  // falsos negativos ao acrescentar os testes de publicação por planilha.
  vi.clearAllMocks()
  // O modal passou a buscar o CORPO da versão vigente para diferenciar contra o
  // arquivo importado. Sem este default o auto-mock devolve `undefined` e o
  // `.then` estoura — falha de teste, não de produto, mas que mascararia as
  // outras seis asserções deste arquivo.
  mockedApi.getEnrichmentTableVersion.mockResolvedValue({
    id: "v2",
    version_number: 2,
    entry_count: 10,
    approx_bytes: 100,
    rows: { "10.0.5.7": { site: "filial-sp" } },
  })
})

const table: EnrichmentTable = {
  id: "t1",
  organization_id: 1,
  name: "rede-corp",
  description: null,
  match_mode: "exact",
  key_kind: "ip",
  current_version_id: "v2",
  entry_count: 10,
  approx_bytes: 100,
}

const versions: EnrichmentTableVersion[] = [
  {
    id: "v2",
    version_number: 2,
    entry_count: 10,
    approx_bytes: 100,
    commit_message: "atualização de inventário",
    author_user_id: 1,
    created_at: "2026-08-01T00:00:00Z",
    is_current: true,
    invalid_rows: 0,
  },
  {
    id: "v1",
    version_number: 1,
    entry_count: 8,
    approx_bytes: 80,
    commit_message: "inventário inicial",
    author_user_id: 1,
    created_at: "2026-07-01T00:00:00Z",
    is_current: false,
    invalid_rows: 1,
  },
]

describe("TableVersionsModal", () => {
  it("carrega e mostra o histórico de versões ao abrir", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue(versions)
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={vi.fn()} />)

    expect(await screen.findByText("inventário inicial")).toBeInTheDocument()
    expect(screen.getByText("atualização de inventário")).toBeInTheDocument()
    expect(screen.getByText("vigente")).toBeInTheDocument()
  })

  it("mostra estado vazio quando não há versão publicada", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={vi.fn()} />)

    expect(await screen.findByText("Nenhuma versão publicada ainda.")).toBeInTheDocument()
  })

  it("rejeita JSON inválido sem chamar a API", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={vi.fn()} />)
    await screen.findByText("Nenhuma versão publicada ainda.")
    escolheJson()

    fireEvent.change(screen.getByLabelText("Linhas (JSON)"), { target: { value: "{ not valid json" } })
    fireEvent.change(screen.getByLabelText("Mensagem do commit"), { target: { value: "teste" } })
    fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))

    expect(await screen.findByText(/JSON inválido/i)).toBeInTheDocument()
    expect(mockedApi.commitEnrichmentTableVersion).not.toHaveBeenCalled()
  })

  it("exige mensagem de commit antes de publicar", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={vi.fn()} />)
    await screen.findByText("Nenhuma versão publicada ainda.")
    escolheJson()

    fireEvent.change(screen.getByLabelText("Linhas (JSON)"), {
      target: { value: '{"10.0.5.7": {"site": "filial-sp"}}' },
    })
    fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))

    expect(await screen.findByText(/Descreva a mudança antes de publicar/i)).toBeInTheDocument()
    expect(mockedApi.commitEnrichmentTableVersion).not.toHaveBeenCalled()
  })

  it("publica com sucesso e chama onChanged", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    mockedApi.commitEnrichmentTableVersion.mockResolvedValue({
      id: "v3",
      version_number: 3,
      entry_count: 1,
      approx_bytes: 10,
      commit_message: "teste",
      author_user_id: 1,
      created_at: "2026-08-09T00:00:00Z",
      is_current: true,
      invalid_rows: 0,
    })
    const onChanged = vi.fn()
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={onChanged} />)
    await screen.findByText("Nenhuma versão publicada ainda.")
    escolheJson()

    fireEvent.change(screen.getByLabelText("Linhas (JSON)"), {
      target: { value: '{"10.0.5.7": {"site": "filial-sp"}}' },
    })
    fireEvent.change(screen.getByLabelText("Mensagem do commit"), { target: { value: "teste" } })
    fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))

    await waitFor(() => expect(onChanged).toHaveBeenCalled())
    expect(mockedApi.commitEnrichmentTableVersion).toHaveBeenCalledWith("t1", {
      rows: { "10.0.5.7": { site: "filial-sp" } },
      commit_message: "teste",
      base_version_id: "v2",
    })
    // O aviso diz o que passou a valer e recebe o foco: num arquivo grande ele
    // ficava fora da vista.
    const aviso = await screen.findByTestId("table-published")
    expect(aviso).toHaveTextContent(/Versão publicada.*v3.*1 entrada/)
    await waitFor(() => expect(aviso.parentElement).toHaveFocus())
  })

  it("reverte para uma versão antiga e não mostra reverter na vigente", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue(versions)
    mockedApi.rollbackEnrichmentTable.mockResolvedValue(table)
    const onChanged = vi.fn()
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={onChanged} />)
    await screen.findByText("inventário inicial")

    const rollbackButtons = screen.getAllByRole("button", { name: "Reverter para esta" })
    expect(rollbackButtons).toHaveLength(1)
    fireEvent.click(rollbackButtons[0])

    // Reverter vale para todas as regras que usam a tabela, e por isso pergunta
    // dizendo o efeito antes.
    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/8 entradas da v1/)
    expect(mockedApi.rollbackEnrichmentTable).not.toHaveBeenCalled()
    fireEvent.click(within(dialogo).getByRole("button", { name: "Voltar para a v1" }))

    await waitFor(() =>
      expect(mockedApi.rollbackEnrichmentTable).toHaveBeenCalledWith("t1", "v1", "v2"),
    )
    expect(onChanged).toHaveBeenCalled()
  })
  it("publica a partir da planilha, que é o caminho padrão", async () => {
    // Os testes acima exercitam o modo JSON, que agora é a alternativa. Sem
    // este, o caminho que o operador de fato usa ficaria sem cobertura de
    // ponta a ponta — e é nele que o corpo é montado no cliente, não colado.
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    mockedApi.commitEnrichmentTableVersion.mockResolvedValue({
      id: "v3",
      version_number: 3,
      entry_count: 2,
      approx_bytes: 80,
      commit_message: "plano de setembro",
      author_user_id: 1,
      created_at: "2026-09-07T00:00:00Z",
      is_current: true,
      invalid_rows: 0,
    })
    const onChanged = vi.fn()
    render(
      <TableVersionsModal open table={table} onClose={vi.fn()} onChanged={onChanged} />,
    )
    await screen.findByText("Nenhuma versão publicada ainda.")

    fireEvent.change(screen.getByLabelText(/Ou cole o conteúdo/i), {
      target: { value: "chave;dono\nservidor-01;infra\nservidor-02;seguranca" },
    })
    fireEvent.change(screen.getByLabelText("Mensagem do commit"), {
      target: { value: "plano de setembro" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))

    await waitFor(() =>
      expect(mockedApi.commitEnrichmentTableVersion).toHaveBeenCalled(),
    )
    // O corpo enviado é o `{chave: {campo: valor}}` que a API espera, montado
    // a partir das colunas — não o texto cru da planilha.
    const [, payload] = mockedApi.commitEnrichmentTableVersion.mock.calls[0]
    expect(payload.rows).toEqual({
      "servidor-01": { dono: "infra" },
      "servidor-02": { dono: "seguranca" },
    })
    expect(onChanged).toHaveBeenCalled()
  })

  it("não publica planilha sem nenhuma linha válida", async () => {
    mockedApi.listEnrichmentTableVersions.mockResolvedValue([])
    render(<TableVersionsModal open table={table} onClose={vi.fn()} onChanged={vi.fn()} />)
    await screen.findByText("Nenhuma versão publicada ainda.")

    fireEvent.change(screen.getByLabelText("Mensagem do commit"), {
      target: { value: "vazio" },
    })
    fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))

    expect(
      await screen.findByText(/Nenhuma linha válida para publicar/i),
    ).toBeInTheDocument()
    expect(mockedApi.commitEnrichmentTableVersion).not.toHaveBeenCalled()
  })
})

describe("TableVersionsModal: o que fica de fora e quem publicou no meio", () => {
  const cola = (texto: string) =>
    fireEvent.change(screen.getByLabelText(/Ou cole o conteúdo/i), { target: { value: texto } })
  const mensagem = (texto: string) =>
    fireEvent.change(screen.getByLabelText("Mensagem do commit"), { target: { value: texto } })
  const publica = () => fireEvent.click(screen.getByRole("button", { name: "Publicar versão" }))
  const publicada = (over: Partial<EnrichmentTableVersion> = {}): EnrichmentTableVersion => ({
    ...versions[0],
    id: "v3",
    version_number: 3,
    entry_count: 1,
    ...over,
  })

  async function abre(over: Partial<EnrichmentTable> = {}) {
    const onClose = vi.fn()
    const onChanged = vi.fn()
    mockedApi.listEnrichmentTableVersions.mockResolvedValue(versions)
    render(
      <TableVersionsModal
        open
        table={{ ...table, ...over }}
        organizationName="Cliente A"
        onClose={onClose}
        onChanged={onChanged}
        nextStep={<button type="button">Criar regra com esta tabela</button>}
      />,
    )
    await screen.findByText("inventário inicial")
    return { onClose, onChanged }
  }

  it("publicar com linha descartada pede confirmação com o número, e o total final soma as duas contas", async () => {
    // O navegador descartava e a mensagem final dizia "0 inválida", porque só
    // contava o que o servidor recusou.
    mockedApi.commitEnrichmentTableVersion.mockResolvedValue(publicada({ invalid_rows: 1 }))
    await abre({ match_mode: "cidr" })
    cola("rede;site\n10.0.0.0/16;matriz\n10.0.300.0/24;bh\n;vazia")
    mensagem("plano")
    publica()

    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/Publicar sem 2 linhas/)
    expect(mockedApi.commitEnrichmentTableVersion).not.toHaveBeenCalled()
    fireEvent.click(within(dialogo).getByRole("button", { name: "Publicar mesmo assim" }))

    expect(await screen.findByTestId("table-published")).toHaveTextContent(
      /3 linhas do arquivo ficaram de fora/,
    )
  })

  it("versão vigente que não carregou avisa e não diz que nada é removido", async () => {
    mockedApi.getEnrichmentTableVersion.mockRejectedValueOnce(new Error("500"))
    await abre()
    expect(await screen.findByText(/Não foi possível ler a versão vigente/)).toBeInTheDocument()
    cola("chave;dono\nservidor-01;infra")
    expect(screen.queryByText(/removida/)).not.toBeInTheDocument()

    mensagem("às cegas")
    publica()
    expect(await screen.findByRole("alertdialog")).toHaveTextContent(/Publicar sem comparar/)
    expect(mockedApi.commitEnrichmentTableVersion).not.toHaveBeenCalled()
  })

  it("quem publicou no meio aparece, o arquivo continua carregado e publicar por cima pergunta", async () => {
    mockedApi.commitEnrichmentTableVersion.mockRejectedValueOnce(
      apiError(409, "enrichment.stale_base", "A versão vigente mudou.", {
        current_version_id: "v9",
        current_version_number: 9,
        author: "Ana",
        created_at: "2026-08-02T12:00:00Z",
        commit_message: "ajuste urgente",
      }),
    )
    await abre()
    // Partida e vigente: a diferença é o que a outra pessoa mudou.
    mockedApi.getEnrichmentTableVersion.mockResolvedValue({
      ...versions[0],
      id: "v9",
      version_number: 9,
      rows: { "10.0.5.7": { site: "filial-sp" }, "10.0.5.8": { site: "filial-rj" } },
    })
    cola("chave;dono\nservidor-01;infra")
    mensagem("minha")
    publica()

    const aviso = await screen.findByTestId("stale-base")
    expect(aviso).toHaveTextContent(/v9/)
    expect(aviso).toHaveTextContent(/Ana/)
    expect(aviso).toHaveTextContent(/ajuste urgente/)
    await waitFor(() => expect(aviso).toHaveTextContent(/adicionou 1, alterou 0 e removeu 0/))
    expect(screen.getByLabelText(/Ou cole o conteúdo/i)).toHaveValue("chave;dono\nservidor-01;infra")
    expect(screen.getByLabelText("Mensagem do commit")).toHaveValue("minha")

    mockedApi.commitEnrichmentTableVersion.mockResolvedValue(publicada({ version_number: 10 }))
    fireEvent.click(within(aviso).getByRole("button", { name: "Publicar por cima" }))
    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/Ana/)
    fireEvent.click(within(dialogo).getByRole("button", { name: "Publicar por cima" }))

    await screen.findByTestId("table-published")
    expect(mockedApi.commitEnrichmentTableVersion).toHaveBeenLastCalledWith(
      "t1",
      expect.objectContaining({ base_version_id: "v9" }),
    )
  })

  it("fechar com arquivo carregado pergunta antes de jogar fora", async () => {
    const { onClose } = await abre()
    cola("chave;dono\nservidor-01;infra")
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" })

    const dialogo = await screen.findByRole("alertdialog")
    expect(dialogo).toHaveTextContent(/Nada foi publicado/)
    expect(onClose).not.toHaveBeenCalled()
    fireEvent.click(within(dialogo).getByRole("button", { name: /Descartar/ }))
    await waitFor(() => expect(onClose).toHaveBeenCalled())
  })

  it("fechar sem nada digitado não pergunta", async () => {
    const { onClose } = await abre()
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" })
    await waitFor(() => expect(onClose).toHaveBeenCalled())
  })

  it("diz de quem é a tabela e oferece o próximo passo quando nenhuma regra a usa", async () => {
    mockedApi.commitEnrichmentTableVersion.mockResolvedValue(publicada())
    await abre({ used_by: [] })
    expect(screen.getByTestId("table-organization")).toHaveTextContent("Cliente A")
    cola("chave;dono\nservidor-01;infra")
    mensagem("primeira")
    publica()
    const aviso = await screen.findByTestId("table-published")
    expect(within(aviso).getByRole("button", { name: /Criar regra/ })).toBeInTheDocument()
  })
})
