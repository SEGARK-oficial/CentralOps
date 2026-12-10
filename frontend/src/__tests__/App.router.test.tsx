/**
 * Migração para data router (createBrowserRouter + RouterProvider): a árvore
 * de rotas continua a mesma, o seam `@/ee/routes` (array de `<Route>`) é
 * aceito por `createRoutesFromElements`, guards redirecionam e erro de render
 * numa rota ainda chega ao `ErrorBoundary` de página (não à tela padrão do
 * react-router).
 */
import { render, screen } from "@testing-library/react"
import { createMemoryRouter, createRoutesFromElements, Route, RouterProvider, type RouteObject } from "react-router-dom"
import { appRoutes } from "@/App"
import { ErrorBoundary } from "@/components/shared/ErrorBoundary"
import { useAuth } from "@/contexts/AuthContext"

vi.mock("@/contexts/AuthContext")
vi.mock("@/pages/LoginPage", () => ({ default: () => <h1>tela de login</h1> }))

const mockedUseAuth = vi.mocked(useAuth)

function mockLoggedOut() {
  mockedUseAuth.mockReturnValue({
    user: null,
    loading: false,
    companyName: "ACME",
  } as unknown as ReturnType<typeof useAuth>)
}

function childPaths(route: RouteObject | undefined): Array<string | undefined> {
  return (route?.children ?? []).map((r) => (r.index ? "(index)" : r.path))
}

describe("appRoutes — estrutura", () => {
  it("rota raiz sem path, com errorElement, contendo /login e o shell /", () => {
    expect(appRoutes).toHaveLength(1)
    const root = appRoutes[0]
    expect(root.path).toBeUndefined()
    expect(root.errorElement).toBeTruthy()
    expect(childPaths(root)).toEqual(["/login", "/"])
    const shell = root.children?.find((r) => r.path === "/")
    const paths = childPaths(shell)
    expect(paths[0]).toBe("(index)")
    expect(paths).toEqual(expect.arrayContaining(["dashboard", "mappings/:id", "detections", "admin/ocsf", "pipeline-health"]))
    // catch-all por último (as rotas EE entram antes dele)
    expect(paths[paths.length - 1]).toBe("*")
  })

  it("seam EE: array de <Route key> dentro de <Route> vira filhos do data router", () => {
    const eeLike = [
      <Route key="query-jobs" path="query-jobs" element={<div />} />,
      <Route key="correlation-rules" path="correlation-rules" element={<div />} />,
    ]
    const routes = createRoutesFromElements(
      <Route path="/" element={<div />}>
        <Route path="dashboard" element={<div />} />
        {eeLike}
        <Route path="*" element={<div />} />
      </Route>,
    )
    expect(childPaths(routes[0])).toEqual(["dashboard", "query-jobs", "correlation-rules", "*"])
  })
})

describe("appRoutes — navegação", () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it("/login renderiza a tela de login (deslogado)", async () => {
    mockLoggedOut()
    const router = createMemoryRouter(appRoutes, { initialEntries: ["/login"] })
    render(<RouterProvider router={router} />)
    expect(await screen.findByRole("heading", { name: "tela de login" })).toBeInTheDocument()
  })

  it("rota protegida sem sessão redireciona para /login", async () => {
    mockLoggedOut()
    const router = createMemoryRouter(appRoutes, { initialEntries: ["/dashboard"] })
    render(<RouterProvider router={router} />)
    expect(await screen.findByRole("heading", { name: "tela de login" })).toBeInTheDocument()
    expect(router.state.location.pathname).toBe("/login")
  })

  it("erro de render numa rota chega ao ErrorBoundary de página", async () => {
    mockedUseAuth.mockImplementation(() => {
      throw new Error("auth quebrou")
    })
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => {})
    const router = createMemoryRouter(appRoutes, { initialEntries: ["/login"] })
    render(
      <ErrorBoundary variant="page">
        <RouterProvider router={router} />
      </ErrorBoundary>,
    )
    expect(await screen.findByRole("alert")).toBeInTheDocument()
    // não é a tela padrão do react-router
    expect(screen.queryByText(/Unexpected Application Error/i)).not.toBeInTheDocument()
    errorSpy.mockRestore()
    warnSpy.mockRestore()
  })
})
