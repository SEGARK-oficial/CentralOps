import { useState } from "react"

/** Busca, filtro e página de uma lista. A página os guarda na URL. */
export interface ListState {
  q: string
  filter: string
  page: number
}

export interface ListStateProps {
  listState?: ListState
  onListStateChange?: (patch: Partial<ListState>) => void
}

export const LIST_PAGE_SIZE = 25

export function useListState(
  { listState, onListStateChange }: ListStateProps,
  /** O filtro vem da URL: valor que esta lista não conhece vale "todos". */
  filters: readonly string[],
) {
  const [local, setLocal] = useState<ListState>({ q: "", filter: "all", page: 1 })
  const state = listState ?? local
  const update =
    onListStateChange ?? ((patch: Partial<ListState>) => setLocal((prev) => ({ ...prev, ...patch })))
  return {
    ...state,
    filter: filters.includes(state.filter) ? state.filter : "all",
    /** Buscar ou filtrar volta à primeira página: a atual pode não existir mais. */
    setQuery: (q: string) => update({ q, page: 1 }),
    setFilter: (filter: string) => update({ filter, page: 1 }),
    setPage: (page: number) => update({ page }),
    reset: () => update({ q: "", filter: "all", page: 1 }),
  }
}

/** Busca sem acento e sem caixa: "producao" acha "Produção". */
export function matchesQuery(query: string, ...fields: (string | null | undefined)[]): boolean {
  const norm = (s: string) =>
    s
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
  const q = norm(query.trim())
  return !q || norm(fields.filter(Boolean).join(" ")).includes(q)
}
