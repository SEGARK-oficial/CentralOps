import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { LicenseActivationForm } from "@/components/config/LicenseActivationForm"
import i18n from "@/i18n"

const api = vi.hoisted(() => ({
  getLicenseStatus: vi.fn(), activateLicense: vi.fn(), configureLicenseSync: vi.fn(),
}))
vi.mock("@/services/api", () => api)
vi.mock("@/contexts/EditionContext", () => ({ useEdition: () => ({ refresh: vi.fn() }) }))

const sync = { allowed: true, enabled: false, state: "offline", next_attempt: null, last_success: null }
const current = { source: "database", edition: "enterprise", sync }
beforeAll(async () => { await i18n.changeLanguage("pt") })
beforeEach(() => { vi.clearAllMocks() })

it("defaults to connected and sends a local-only decision with the first activation", async () => {
  api.getLicenseStatus.mockResolvedValue({ source: "none", edition: "community", sync })
  api.activateLicense.mockResolvedValue(current)
  render(<LicenseActivationForm />)
  const choice = await screen.findByRole("checkbox", { name: /Sincronizar a licença/ })
  expect(choice).toBeChecked()
  fireEvent.click(choice)
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "example" } })
  fireEvent.click(screen.getByRole("button", { name: "Ativar licença" }))
  await waitFor(() => expect(api.activateLicense).toHaveBeenCalledWith("example", false))
  expect(api.configureLicenseSync).not.toHaveBeenCalled()
})

it("preserves the local setting and allows opting in without re-entering the token", async () => {
  api.getLicenseStatus.mockResolvedValue(current)
  api.configureLicenseSync.mockResolvedValue({ ...current, sync: { ...sync, enabled: true, state: "pending" } })
  render(<LicenseActivationForm />)
  const choice = await screen.findByRole("checkbox")
  expect(choice).not.toBeChecked()
  fireEvent.click(choice)
  fireEvent.click(screen.getByRole("button", { name: "Salvar preferência" }))
  expect(await screen.findByText(/Aguardando envio/)).toBeInTheDocument()
  expect(api.configureLicenseSync).toHaveBeenCalledWith(true)
  expect(api.activateLicense).not.toHaveBeenCalled()
})

it("does not offer an override when the server blocks sync", async () => {
  api.getLicenseStatus.mockResolvedValue({ ...current, sync: { ...sync, allowed: false } })
  render(<LicenseActivationForm />)
  expect(await screen.findByText("Sincronização desativada no servidor")).toBeInTheDocument()
  expect(screen.queryByRole("checkbox")).toBeNull()
})
