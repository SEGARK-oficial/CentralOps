/**
 * useUnsavedChangesGuard — bloqueia/permite navegação no data router, arma
 * beforeunload, confirma descartes que não são navegação e degrada para
 * no-op fora de um data router (MemoryRouter).
 */
import { useState } from "react"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { Link, MemoryRouter, useNavigate } from "react-router-dom"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"

function Editor({ initialDirty = true, scope }: { initialDirty?: boolean; scope?: "path" | "location" }) {
  const [dirty, setDirty] = useState(initialDirty)
  const [drawerOpen, setDrawerOpen] = useState(true)
  const navigate = useNavigate()
  const guard = useUnsavedChangesGuard({ when: dirty, scope })
  return (
    <div>
      <Link to="/elsewhere">Sair</Link>
      <Link to="?tab=2">Outra aba</Link>
      <button type="button" onClick={() => setDirty(false)}>
        Salvar
      </button>
      <button
        type="button"
        onClick={() => {
          guard.allowNextNavigation()
          navigate("/saved")
        }}
      >
        Salvar e sair
      </button>
      {drawerOpen && <div data-testid="drawer">drawer</div>}
      <button type="button" onClick={() => guard.requestDiscard(() => setDrawerOpen(false))}>
        Cancelar
      </button>
      <span data-testid="blocks">{String(guard.blocksNavigation)}</span>
      {guard.dialog}
    </div>
  )
}

const location = () => screen.getByTestId("current-location").textContent

describe("useUnsavedChangesGuard — data router", () => {
  it("com alterações: bloqueia a navegação e pergunta; 'Continuar editando' fica", async () => {
    const { router } = renderWithDataRouter(<Editor />, { path: "/edit" })
    expect(screen.getByTestId("blocks")).toHaveTextContent("true")
    fireEvent.click(screen.getByRole("link", { name: "Sair" }))
    const dialog = await screen.findByRole("alertdialog", { name: "Descartar alterações?" })
    expect(dialog).toHaveTextContent("As alterações não salvas serão perdidas.")
    expect(router.state.location.pathname).toBe("/edit")
    fireEvent.click(screen.getByRole("button", { name: "Continuar editando" }))
    await waitFor(() => expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument())
    expect(router.state.location.pathname).toBe("/edit")
  })

  it("'Descartar' segue a navegação", async () => {
    renderWithDataRouter(<Editor />, { path: "/edit" })
    fireEvent.click(screen.getByRole("link", { name: "Sair" }))
    fireEvent.click(await screen.findByRole("button", { name: "Descartar" }))
    await waitFor(() => expect(location()).toBe("/elsewhere"))
  })

  it("sem alterações: navega direto", async () => {
    renderWithDataRouter(<Editor initialDirty={false} />, { path: "/edit" })
    fireEvent.click(screen.getByRole("link", { name: "Sair" }))
    await waitFor(() => expect(location()).toBe("/elsewhere"))
  })

  it("depois de salvar (when=false), navega direto", async () => {
    renderWithDataRouter(<Editor />, { path: "/edit" })
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))
    fireEvent.click(screen.getByRole("link", { name: "Sair" }))
    await waitFor(() => expect(location()).toBe("/elsewhere"))
  })

  it("allowNextNavigation libera a navegação do próprio fluxo de salvar", async () => {
    renderWithDataRouter(<Editor />, { path: "/edit" })
    fireEvent.click(screen.getByRole("button", { name: "Salvar e sair" }))
    await waitFor(() => expect(location()).toBe("/saved"))
  })

  it("scope=path (padrão) não bloqueia troca só de query; scope=location bloqueia", async () => {
    const a = renderWithDataRouter(<Editor />, { path: "/edit" })
    fireEvent.click(screen.getByRole("link", { name: "Outra aba" }))
    await waitFor(() => expect(a.router.state.location.search).toBe("?tab=2"))
    a.unmount()

    const b = renderWithDataRouter(<Editor scope="location" />, { path: "/edit" })
    fireEvent.click(screen.getByRole("link", { name: "Outra aba" }))
    await screen.findByRole("alertdialog")
    expect(b.router.state.location.search).toBe("")
  })

  it("arma beforeunload só com alterações", () => {
    const { unmount } = renderWithDataRouter(<Editor />, { path: "/edit" })
    const armed = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(armed)
    expect(armed.defaultPrevented).toBe(true)
    fireEvent.click(screen.getByRole("button", { name: "Salvar" }))
    const disarmed = new Event("beforeunload", { cancelable: true })
    window.dispatchEvent(disarmed)
    expect(disarmed.defaultPrevented).toBe(false)
    unmount()
  })

  it("requestDiscard pede confirmação para descarte que não é navegação", async () => {
    renderWithDataRouter(<Editor />, { path: "/edit" })
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    await screen.findByRole("alertdialog", { name: "Descartar alterações?" })
    fireEvent.click(screen.getByRole("button", { name: "Continuar editando" }))
    expect(screen.getByTestId("drawer")).toBeInTheDocument()
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    fireEvent.click(await screen.findByRole("button", { name: "Descartar" }))
    await waitFor(() => expect(screen.queryByTestId("drawer")).not.toBeInTheDocument())
  })
})

describe("useUnsavedChangesGuard — fora de data router", () => {
  it("MemoryRouter: não lança, não bloqueia navegação, requestDiscard continua funcionando", async () => {
    render(
      <MemoryRouter initialEntries={["/edit"]}>
        <Editor />
      </MemoryRouter>,
    )
    expect(screen.getByTestId("blocks")).toHaveTextContent("false")
    fireEvent.click(screen.getByRole("link", { name: "Sair" }))
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument()
  })

  it("requestDiscard sem alterações executa direto", () => {
    render(
      <MemoryRouter>
        <Editor initialDirty={false} />
      </MemoryRouter>,
    )
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    expect(screen.queryByTestId("drawer")).not.toBeInTheDocument()
  })
})
