/**
 * Renderiza uma árvore dentro de um DATA router em memória
 * (`createMemoryRouter` + `RouterProvider`) — o mesmo tipo de roteador do app
 * desde a migração do `<BrowserRouter>`. Necessário para testar o que depende
 * de `useBlocker` (ex.: `useUnsavedChangesGuard`); para o resto, `MemoryRouter`
 * continua valendo.
 *
 * Toda rota não declarada cai num destino neutro que mostra o caminho em
 * `data-testid="current-location"` — dá para afirmar "navegou / não navegou".
 *
 * @example
 *   const { router } = renderWithDataRouter(<Editor />, { path: "/mappings/:id", initialEntries: ["/mappings/7"] })
 *   fireEvent.click(screen.getByRole("link", { name: "Voltar" }))
 *   expect(router.state.location.pathname).toBe("/mappings/7") // bloqueou
 */
import type React from "react"
import { render, type RenderOptions, type RenderResult } from "@testing-library/react"
import { createMemoryRouter, RouterProvider, useLocation, type RouteObject } from "react-router-dom"

export interface RenderWithDataRouterOptions extends Omit<RenderOptions, "wrapper"> {
  /** Padrão do caminho do elemento sob teste. Padrão "/". */
  path?: string
  /** Histórico inicial. Padrão `[path]`. */
  initialEntries?: string[]
  /** Índice inicial no histórico (padrão: último). */
  initialIndex?: number
  /** Rotas extras (irmãs do elemento sob teste). */
  routes?: RouteObject[]
}

export type DataRouter = ReturnType<typeof createMemoryRouter>

export function CurrentLocation(): React.ReactElement {
  const location = useLocation()
  return <div data-testid="current-location">{`${location.pathname}${location.search}${location.hash}`}</div>
}

export function renderWithDataRouter(
  ui: React.ReactElement,
  { path = "/", initialEntries, initialIndex, routes = [], ...renderOptions }: RenderWithDataRouterOptions = {},
): RenderResult & { router: DataRouter } {
  const router = createMemoryRouter(
    [{ path, element: ui }, ...routes, { path: "*", element: <CurrentLocation /> }],
    { initialEntries: initialEntries ?? [path], initialIndex },
  )
  // Mesmo `useTransitions={false}` do App (ver App.tsx).
  const result = render(<RouterProvider router={router} useTransitions={false} />, renderOptions)
  return { ...result, router }
}
