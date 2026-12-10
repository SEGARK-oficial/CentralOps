/**
 * Formulário de query: a edição manda só o que mudou e `null` para limpar
 * (Sigma → passthrough grava), e o aviso de impacto diz quantos agendamentos.
 */
import { fireEvent, screen, waitFor } from "@testing-library/react"
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import i18n from "@/i18n"
import * as api from "@/services/api"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"
import type { Query } from "@/types"
import { buildQueryUpdatePayload, QueryFormDrawer, queryToFormValues } from "../QueryFormDrawer"

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const sigmaQuery: Query = {
  id: 7,
  title: "Sigma — PowerShell codificado",
  description: "Regra Sigma",
  statement: "title: x",
  table: "events",
  dialect: "fql",
  spec_kind: "sigma",
  schedule_count: 3,
}

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
  mockedApi.listQueryCapabilities.mockResolvedValue([])
})

describe("buildQueryUpdatePayload", () => {
  it("Sigma voltando a passthrough envia spec_kind: null", () => {
    const initial = queryToFormValues(sigmaQuery)
    expect(buildQueryUpdatePayload(initial, { ...initial, spec_kind: "" })).toEqual({ spec_kind: null })
  })

  it("limpar descrição e dialeto envia null; nada mudou envia objeto vazio", () => {
    const initial = queryToFormValues(sigmaQuery)
    expect(buildQueryUpdatePayload(initial, { ...initial, description: "", dialect: "" })).toEqual({ description: null, dialect: null })
    expect(buildQueryUpdatePayload(initial, initial)).toEqual({})
  })
})

describe("QueryFormDrawer", () => {
  it("edição mostra o impacto real e Sigma → passthrough grava null", async () => {
    const onSubmit = vi.fn().mockResolvedValue(undefined)
    renderWithDataRouter(<QueryFormDrawer open mode="edit" query={sigmaQuery} clients={[]} onClose={vi.fn()} onSubmit={onSubmit} />)

    expect(
      await screen.findByText("Esta query alimenta 3 agendamentos; a alteração vale na próxima execução de cada um."),
    ).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: /^Formato da consulta/ }))
    fireEvent.click(await screen.findByRole("option", { name: /Passthrough/ }))
    fireEvent.click(screen.getByRole("button", { name: "Salvar alterações" }))

    await waitFor(() => expect(onSubmit).toHaveBeenCalledWith({ spec_kind: null }))
  })

  it("fechar com alteração pede confirmação antes de descartar", async () => {
    const onClose = vi.fn()
    renderWithDataRouter(<QueryFormDrawer open mode="create" clients={[]} onClose={onClose} onSubmit={vi.fn()} />)
    fireEvent.change(await screen.findByLabelText(/^Título/), { target: { value: "Rascunho" } })
    fireEvent.click(screen.getByRole("button", { name: "Fechar" }))
    expect(onClose).not.toHaveBeenCalled()
    expect(await screen.findByRole("alertdialog")).toBeInTheDocument()
  })
})
