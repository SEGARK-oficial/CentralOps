import type React from "react"
import { act, renderHook } from "@testing-library/react"
import { MemoryRouter, useBlocker, useLocation, type Location } from "react-router-dom"
import {
  booleanParam,
  enumListParam,
  enumParam,
  listParam,
  numberParam,
  optionalStringParam,
  stringParam,
  useSearchParamState,
  useUrlState,
} from "@/hooks/useUrlState"
import { renderWithDataRouter } from "@/test/renderWithDataRouter"

const schema = {
  q: stringParam(),
  status: enumParam(["open", "closed", "all"] as const, "open"),
  page: numberParam(1, { min: 1, integer: true }),
  tags: listParam(),
  sev: enumListParam(["low", "high"] as const),
  archived: booleanParam(false),
  item: optionalStringParam({ history: "push" }),
}

function setup(initial = "/list") {
  const seen: { location: Location | null } = { location: null }
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <MemoryRouter initialEntries={[initial]}>{children}</MemoryRouter>
  )
  const hook = renderHook(
    () => {
      seen.location = useLocation()
      return useUrlState(schema)
    },
    { wrapper },
  )
  return { ...hook, seen }
}

describe("useUrlState — leitura", () => {
  it("sem query: valores padrão", () => {
    const { result } = setup()
    expect(result.current[0]).toEqual({ q: "", status: "open", page: 1, tags: [], sev: [], archived: false, item: null })
  })

  it("lê e tipa a URL; inválido cai no padrão", () => {
    const { result } = setup("/list?q=erro&status=closed&page=3&tags=a&tags=b&sev=high&sev=bogus&archived=true&item=42")
    expect(result.current[0]).toEqual({ q: "erro", status: "closed", page: 3, tags: ["a", "b"], sev: ["high"], archived: true, item: "42" })
    const bad = setup("/list?status=nope&page=-2&archived=talvez")
    expect(bad.result.current[0]).toMatchObject({ status: "open", page: 1, archived: false })
  })
})

describe("useUrlState — escrita", () => {
  it("escreve com replace por padrão e remove a chave no valor padrão", () => {
    const { result, seen } = setup("/list?x=keep")
    act(() => result.current[1]({ q: "falha", page: 2 }))
    expect(seen.location?.search).toBe("?x=keep&q=falha&page=2")
    const keyAfterFirst = seen.location?.key
    act(() => result.current[1]({ q: "", page: 1 }))
    expect(seen.location?.search).toBe("?x=keep")
    // replace: a navegação substitui a entrada (key muda, mas o histórico não cresce)
    expect(seen.location?.key).not.toBe(keyAfterFirst)
  })

  it("replace para filtro, push para item aberto (Voltar fecha o item)", () => {
    let set!: ReturnType<typeof useUrlState<typeof schema>>[1]
    function Probe() {
      const [state, setter] = useUrlState(schema)
      set = setter
      return <span data-testid="item">{state.item ?? "none"}</span>
    }
    const { router } = renderWithDataRouter(<Probe />, { path: "/list" })
    act(() => set({ q: "x" }))
    expect(router.state.historyAction).toBe("REPLACE")
    act(() => set({ item: "7" }))
    expect(router.state.historyAction).toBe("PUSH")
    expect(router.state.location.search).toBe("?q=x&item=7")
    act(() => {
      void router.navigate(-1)
    })
    expect(router.state.location.search).toBe("?q=x")
    // opção por chamada vence o padrão do parâmetro
    act(() => set({ item: "8" }, { history: "replace" }))
    expect(router.state.historyAction).toBe("REPLACE")
  })

  it("duas escritas no mesmo tick compõem (filtro + voltar à página 1)", () => {
    const { result, seen } = setup("/list?page=4")
    act(() => {
      result.current[1]({ status: "closed" })
      result.current[1]({ page: 1 })
    })
    expect(seen.location?.search).toBe("?status=closed")
  })

  it("identidade estável: lista não muda se a chave não mudou", () => {
    const { result } = setup("/list?tags=a")
    const before = result.current[0].tags
    act(() => result.current[1]({ q: "novo" }))
    expect(result.current[0].tags).toBe(before)
  })

  it("sem mudança efetiva não navega", () => {
    const { result, seen } = setup("/list?q=a")
    const key = seen.location?.key
    act(() => result.current[1]({ q: "a" }))
    expect(seen.location?.key).toBe(key)
  })

  it("navegação BLOQUEADA (useBlocker) não contamina a próxima escrita", () => {
    const probe: { set?: ReturnType<typeof useUrlState<typeof schema>>[1]; blocker?: ReturnType<typeof useBlocker> } = {}
    function Probe() {
      const [, setter] = useUrlState(schema)
      probe.set = setter
      // Ex.: trabalho não salvo segura a troca de filtro.
      probe.blocker = useBlocker(({ nextLocation }) => nextLocation.search.includes("q=rascunho"))
      return null
    }
    const { router } = renderWithDataRouter(<Probe />, { path: "/list" })
    act(() => probe.set!({ q: "rascunho" }))
    expect(probe.blocker?.state).toBe("blocked")
    expect(router.state.location.search).toBe("")
    // Usuário cancela ("continuar editando"): a URL nunca mudou.
    act(() => probe.blocker!.reset!())
    act(() => probe.set!({ page: 2 }))
    // Antes: partia do pendente "?q=rascunho" → "?q=rascunho&page=2" (e era bloqueada de novo).
    expect(router.state.location.search).toBe("?page=2")
  })
})

describe("useSearchParamState", () => {
  it("um parâmetro só, tipado", () => {
    const wrapper = ({ children }: { children: React.ReactNode }) => (
      <MemoryRouter initialEntries={["/x?tab=versions"]}>{children}</MemoryRouter>
    )
    const { result } = renderHook(
      () => {
        const [tab, setTab] = useSearchParamState("tab", enumParam(["rules", "versions"] as const, "rules"))
        return { tab, setTab, location: useLocation() }
      },
      { wrapper },
    )
    expect(result.current.tab).toBe("versions")
    act(() => result.current.setTab("rules"))
    expect(result.current.tab).toBe("rules")
    expect(result.current.location.search).toBe("")
  })
})
