/**
 * useBulkSelection
 * ----------------
 * Hook genérico de seleção em massa para listas paginadas/filtradas.
 *
 * Conceitos:
 * - "Visíveis" = `visibleItems` passados pelo caller (já filtrados/paginados).
 * - "No escopo" = `scopeItems` (opcional): itens que batem com o filtro atual
 *   em TODAS as páginas. Sem isto, o escopo é a própria página visível.
 * - "Selecionável" = item para o qual `isSelectable` retorna `true`. Aceita o
 *   mesmo `Selectability` do `DataTable` (`{ selectable: false, reason }`).
 * - A seleção persiste IDs entre filtros e páginas (intencional): o que sai
 *   da vista continua selecionado e é contado em `outOfScopeCount`, para a
 *   `BulkActionBar` avisar "2 fora do filtro" em vez de agir às cegas.
 * - Com `existingItems`, o que deixou de EXISTIR é podado da seleção — "fora
 *   do filtro" continua selecionado; "excluído" não.
 *
 * O hook retorna `headerCheckboxState`:
 *   - 'checked'        — todos os visíveis selecionáveis estão selecionados
 *   - 'indeterminate'  — alguns dos visíveis selecionáveis estão selecionados
 *   - 'unchecked'      — nenhum visível selecionável está selecionado
 *
 * `toggleAllVisible`:
 *   - se algum visível-selecionável já está selecionado, remove TODOS os
 *     visíveis-selecionáveis da seleção
 *   - caso contrário, adiciona todos os visíveis-selecionáveis à seleção
 *
 * Integração com o `DataTable`:
 *
 *   const bulk = useBulkSelection({ visibleItems: rows, getId: (r) => r.id })
 *   <DataTable selection={{ ...bulk.tableSelection, getRowLabel: (r) => r.name }} … />
 *
 * Depois de um lote (`runBulk`), o padrão é manter só as falhas selecionadas:
 *   bulk.setSelection(result.failed.map((f) => f.id))
 */

import { useCallback, useEffect, useMemo, useState } from "react"
import type { Selectability } from "@/components/ui/DataTable/selection"

export type HeaderCheckboxState = "unchecked" | "checked" | "indeterminate"

export interface UseBulkSelectionOptions<T, Id extends string | number = string> {
  /** Items currently visible (after filters/pagination). */
  visibleItems: T[]
  /** Stable ID extractor for each item. */
  getId: (item: T) => Id
  /** Optional predicate. Items returning anything other than `true` are
   *  excluded from `toggleAllVisible` and from header-state counting.
   *  Default: always true. */
  isSelectable?: (item: T) => Selectability
  /**
   * Itens que batem com o filtro atual em todas as páginas (client-side).
   * Usado para `outOfScopeCount`. Padrão: `visibleItems`.
   */
  scopeItems?: T[]
  /**
   * Universo do que EXISTE (lista inteira carregada, client-side). Quando
   * informado, ids selecionados que não estão nele (excluídos aqui ou por
   * outro operador) são PODADOS da seleção a cada mudança — não são contados
   * nem enviados num lote. `null`/ausente = não poda (ex.: ainda carregando,
   * ou lista paginada no servidor, em que o universo não é conhecido).
   */
  existingItems?: T[] | null
  /** Seleção inicial (ex.: restaurada da URL). */
  initialSelected?: Iterable<Id>
}

export interface UseBulkSelectionResult<T = unknown, Id extends string | number = string> {
  /** Selected ID set (immutable from caller's POV — use the returned helpers). */
  selected: Set<Id>
  /** Convenience predicate. */
  isSelected: (id: Id) => boolean
  /** Toggle a single id in/out of the selection. */
  toggleOne: (id: Id) => void
  /** Bulk-toggle all visible-selectable items.
   *  - If any visible-selectable is selected, REMOVE all visible-selectable.
   *  - Otherwise, ADD all visible-selectable. */
  toggleAllVisible: () => void
  /** Clear the entire selection (including items not in `visibleItems`). */
  clearSelection: () => void
  /** Substitui a seleção inteira (ex.: manter só as falhas de um lote). */
  setSelection: (ids: Iterable<Id>) => void
  /** Acrescenta ids (ex.: "Selecionar todas as N" vindas do servidor). */
  selectIds: (ids: Iterable<Id>) => void
  /** Remove ids. */
  deselectIds: (ids: Iterable<Id>) => void
  /** How many of the visible-selectable items are currently selected. */
  selectedVisibleCount: number
  /** How many visible items are selectable (= visibleItems.filter(isSelectable).length). */
  visibleSelectableCount: number
  /** Selecionados que NÃO estão no escopo atual (filtro/página) — "N fora do filtro". */
  outOfScopeCount: number
  /** Tri-state for the header checkbox UI. */
  headerCheckboxState: HeaderCheckboxState
  /**
   * Pronto para `DataTable.selection` (falta só `getRowLabel` e, se quiser,
   * `isSelectable` com motivo): `{ selectedIds, onChange, getRowId }`.
   */
  tableSelection: {
    selectedIds: ReadonlySet<Id>
    onChange: (next: Set<Id>) => void
    getRowId: (item: T) => Id
  }
}

const isTrue = (s: Selectability) => s === true

export function useBulkSelection<T, Id extends string | number = string>(
  opts: UseBulkSelectionOptions<T, Id>,
): UseBulkSelectionResult<T, Id> {
  const { visibleItems, getId, isSelectable, scopeItems, existingItems, initialSelected } = opts

  const [selected, setSelected] = useState<Set<Id>>(() => new Set(initialSelected ?? []))

  // Poda: o que deixou de existir sai da seleção (mesma identidade se nada saiu).
  useEffect(() => {
    if (!existingItems) return
    const exists = new Set(existingItems.map(getId))
    setSelected((prev) => {
      let removed = false
      const next = new Set<Id>()
      for (const id of prev) {
        if (exists.has(id)) next.add(id)
        else removed = true
      }
      return removed ? next : prev
    })
  }, [existingItems, getId, selected])

  // IDs of currently-visible-AND-selectable items.
  const visibleSelectableIds = useMemo(() => {
    if (!isSelectable) return visibleItems.map(getId)
    const ids: Id[] = []
    for (const item of visibleItems) {
      if (isTrue(isSelectable(item))) ids.push(getId(item))
    }
    return ids
  }, [visibleItems, getId, isSelectable])

  const visibleSelectableCount = visibleSelectableIds.length

  const selectedVisibleCount = useMemo(() => {
    let n = 0
    for (const id of visibleSelectableIds) {
      if (selected.has(id)) n += 1
    }
    return n
  }, [visibleSelectableIds, selected])

  const outOfScopeCount = useMemo(() => {
    if (selected.size === 0) return 0
    const inScope = new Set((scopeItems ?? visibleItems).map(getId))
    let n = 0
    for (const id of selected) if (!inScope.has(id)) n += 1
    return n
  }, [selected, scopeItems, visibleItems, getId])

  const headerCheckboxState: HeaderCheckboxState = useMemo(() => {
    if (visibleSelectableCount === 0 || selectedVisibleCount === 0) return "unchecked"
    if (selectedVisibleCount >= visibleSelectableCount) return "checked"
    return "indeterminate"
  }, [visibleSelectableCount, selectedVisibleCount])

  const isSelected = useCallback((id: Id) => selected.has(id), [selected])

  const toggleOne = useCallback((id: Id) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  const toggleAllVisible = useCallback(() => {
    setSelected((prev) => {
      // Snapshot the visible-selectable set at call time.
      const next = new Set(prev)
      let anyVisibleSelected = false
      for (const id of visibleSelectableIds) {
        if (next.has(id)) {
          anyVisibleSelected = true
          break
        }
      }
      if (anyVisibleSelected) {
        for (const id of visibleSelectableIds) next.delete(id)
      } else {
        for (const id of visibleSelectableIds) next.add(id)
      }
      return next
    })
  }, [visibleSelectableIds])

  const clearSelection = useCallback(() => {
    setSelected((prev) => (prev.size === 0 ? prev : new Set()))
  }, [])

  const setSelection = useCallback((ids: Iterable<Id>) => {
    setSelected(new Set(ids))
  }, [])

  const selectIds = useCallback((ids: Iterable<Id>) => {
    setSelected((prev) => {
      const next = new Set(prev)
      for (const id of ids) next.add(id)
      return next
    })
  }, [])

  const deselectIds = useCallback((ids: Iterable<Id>) => {
    setSelected((prev) => {
      const next = new Set(prev)
      for (const id of ids) next.delete(id)
      return next
    })
  }, [])

  const tableSelection = useMemo(
    () => ({ selectedIds: selected as ReadonlySet<Id>, onChange: setSelection as (next: Set<Id>) => void, getRowId: getId }),
    [selected, setSelection, getId],
  )

  return {
    selected,
    isSelected,
    toggleOne,
    toggleAllVisible,
    clearSelection,
    setSelection,
    selectIds,
    deselectIds,
    selectedVisibleCount,
    visibleSelectableCount,
    outOfScopeCount,
    headerCheckboxState,
    tableSelection,
  }
}

export default useBulkSelection
