/**
 * Fonte já conectada: o 409 vira uma confirmação, e só o "mesmo assim" reenvia o
 * pedido com `allowDuplicateSource`.
 */

import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest"
import { MemoryRouter } from "react-router-dom"
import IntegrationsPage from "@/pages/IntegrationsPage"
import * as api from "@/services/api"
import i18n from "@/i18n"
import type { Integration } from "@/types"

const PAYLOAD = { organization_id: 10, name: "Okta 2", platform: "okta" }

vi.mock("@/services/api")
vi.mock("@/contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "admin" } }) }))
vi.mock("@/contexts/PlatformContext", () => ({
  usePlatform: () => ({
    organizations: [{ id: 10, name: "Tenant Alpha" }],
    refreshData: vi.fn().mockResolvedValue(undefined),
    selectedOrgId: null,
    selectedPlatform: null,
  }),
}))
vi.mock("@/components/integrations/IntegrationForm", () => ({
  IntegrationForm: ({ onSubmit }: { onSubmit: (p: unknown) => Promise<void> }) => (
    <button type="button" onClick={() => void onSubmit(PAYLOAD)}>
      enviar
    </button>
  ),
}))

const mockedApi = vi.mocked(api)

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
  mockedApi.listIntegrations.mockResolvedValue([])
  mockedApi.createIntegration.mockRejectedValueOnce(
    Object.assign(new Error("Esta fonte já está conectada (integração 7)."), {
      code: "integration.source_already_connected",
    }),
  )
})

async function submitForm() {
  render(
    <MemoryRouter>
      <IntegrationsPage />
    </MemoryRouter>,
  )
  fireEvent.click((await screen.findAllByRole("button", { name: /nova integração/i }))[0])
  fireEvent.click(await screen.findByRole("button", { name: "enviar" }))
  await screen.findByText(/integração 7/)
}

describe("IntegrationsPage — fonte já conectada", () => {
  it("confirmar reenvia o mesmo pedido forçando", async () => {
    await submitForm()
    expect(mockedApi.createIntegration).toHaveBeenLastCalledWith(PAYLOAD, { allowDuplicateSource: false })

    mockedApi.createIntegration.mockResolvedValueOnce({ id: 8 } as Integration)
    fireEvent.click(screen.getByRole("button", { name: "Cadastrar mesmo assim" }))

    await waitFor(() =>
      expect(mockedApi.createIntegration).toHaveBeenLastCalledWith(PAYLOAD, { allowDuplicateSource: true }),
    )
    await waitFor(() => expect(screen.queryByText(/integração 7/)).not.toBeInTheDocument())
  })

  it("cancelar não reenvia e mantém o formulário aberto", async () => {
    await submitForm()
    fireEvent.click(screen.getByRole("button", { name: /cancelar/i }))

    await waitFor(() => expect(screen.queryByText(/integração 7/)).not.toBeInTheDocument())
    expect(mockedApi.createIntegration).toHaveBeenCalledTimes(1)
    expect(screen.getByRole("button", { name: "enviar" })).toBeInTheDocument()
  })
})
