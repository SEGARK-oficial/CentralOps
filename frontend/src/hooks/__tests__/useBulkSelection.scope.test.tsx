/**
 * useBulkSelection — seleção que sobrevive a filtro/paginação, contagem fora
 * do escopo e integração com DataTable/runBulk.
 */
import { act, renderHook } from "@testing-library/react"
import { useBulkSelection } from "@/hooks/useBulkSelection"

interface Item {
  id: string
  locked?: boolean
}
const all: Item[] = [{ id: "a" }, { id: "b" }, { id: "c" }, { id: "d", locked: true }]
const getId = (i: Item) => i.id

describe("useBulkSelection — escopo", () => {
  it("seleção sobrevive à troca de página/filtro e conta o que ficou fora", () => {
    const { result, rerender } = renderHook(({ visible }) => useBulkSelection<Item>({ visibleItems: visible, getId }), {
      initialProps: { visible: all.slice(0, 2) },
    })
    act(() => result.current.toggleAllVisible())
    expect([...result.current.selected]).toEqual(["a", "b"])
    expect(result.current.outOfScopeCount).toBe(0)

    rerender({ visible: all.slice(2) })
    expect([...result.current.selected]).toEqual(["a", "b"])
    expect(result.current.outOfScopeCount).toBe(2)
    expect(result.current.headerCheckboxState).toBe("unchecked")
  })

  it("scopeItems (filtro em todas as páginas) define o que é 'fora do filtro'", () => {
    const { result } = renderHook(() =>
      useBulkSelection<Item>({ visibleItems: [all[0]], scopeItems: all.slice(0, 3), getId, initialSelected: ["b", "z"] }),
    )
    expect(result.current.outOfScopeCount).toBe(1)
  })

  it("isSelectable aceita { selectable: false, reason }", () => {
    const { result } = renderHook(() =>
      useBulkSelection<Item>({
        visibleItems: all,
        getId,
        isSelectable: (i) => (i.locked ? { selectable: false, reason: "bloqueado" } : true),
      }),
    )
    expect(result.current.visibleSelectableCount).toBe(3)
    act(() => result.current.toggleAllVisible())
    expect(result.current.selected.has("d")).toBe(false)
  })

  it("setSelection/selectIds/deselectIds e tableSelection.onChange", () => {
    const { result } = renderHook(() => useBulkSelection<Item>({ visibleItems: all, getId }))
    act(() => result.current.selectIds(["a", "b", "c"]))
    act(() => result.current.deselectIds(["b"]))
    expect([...result.current.selected]).toEqual(["a", "c"])
    // padrão pós-lote: manter só as falhas
    act(() => result.current.setSelection(["c"]))
    expect([...result.current.selected]).toEqual(["c"])
    act(() => result.current.tableSelection.onChange(new Set(["a"])))
    expect(result.current.tableSelection.selectedIds.has("a")).toBe(true)
    expect(result.current.tableSelection.getRowId(all[1])).toBe("b")
  })

  it("aceita ids numéricos", () => {
    const rows = [{ n: 1 }, { n: 2 }]
    const { result } = renderHook(() => useBulkSelection<{ n: number }, number>({ visibleItems: rows, getId: (r) => r.n }))
    act(() => result.current.toggleOne(2))
    expect(result.current.isSelected(2)).toBe(true)
  })
})

describe("useBulkSelection — poda do que deixou de existir", () => {
  it("com existingItems, id que sumiu da lista sai da seleção; 'fora do filtro' continua", () => {
    const { result, rerender } = renderHook(
      ({ existing }) => useBulkSelection<Item>({ visibleItems: all.slice(0, 2), scopeItems: all.slice(0, 2), existingItems: existing, getId }),
      { initialProps: { existing: all as Item[] | null } },
    )
    act(() => result.current.setSelection(["a", "c"]))
    // "c" existe mas está fora do filtro: continua.
    expect([...result.current.selected]).toEqual(["a", "c"])
    expect(result.current.outOfScopeCount).toBe(1)

    // "c" foi excluída (aqui ou por outro operador): sai.
    rerender({ existing: all.filter((i) => i.id !== "c") })
    expect([...result.current.selected]).toEqual(["a"])
    expect(result.current.outOfScopeCount).toBe(0)
  })

  it("existingItems null (carregando) não poda; setSelection com id inexistente é podado", () => {
    const { result, rerender } = renderHook(
      ({ existing }) => useBulkSelection<Item>({ visibleItems: [], existingItems: existing, getId, initialSelected: ["a", "z"] }),
      { initialProps: { existing: null as Item[] | null } },
    )
    expect([...result.current.selected]).toEqual(["a", "z"])
    rerender({ existing: all })
    expect([...result.current.selected]).toEqual(["a"])
    act(() => result.current.setSelection(["b", "fantasma"]))
    expect([...result.current.selected]).toEqual(["b"])
  })
})
