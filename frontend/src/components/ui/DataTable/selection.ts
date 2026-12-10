/**
 * Contrato de seleção do `DataTable` (padrão 1 da revisão de UI/UX).
 *
 * A tabela NÃO guarda estado de seleção: recebe o conjunto de ids e devolve o
 * próximo por `onChange`. Use `useBulkSelection` para guardar o conjunto
 * (sobrevive a filtro e paginação) e ligar a `BulkActionBar`.
 */

/** Id de linha aceito pela seleção. */
export type RowId = string | number

/** Resultado de `isSelectable`: `true`/`false` ou "não, porque …". */
export type Selectability = boolean | { selectable: false; reason: string }

export interface DataTableSelection<T, Id extends RowId = RowId> {
  /** Ids selecionados (inclusive os que não estão na página/filtro atual). */
  selectedIds: ReadonlySet<Id>
  /**
   * Recebe o PRÓXIMO conjunto completo (nunca muta `selectedIds`).
   * Sintaxe de método de propósito: aceita `(next: Set<string>) => void`
   * onde a tabela é tipada com `RowId`.
   */
  onChange(next: Set<Id>): void
  /** Id estável da linha (o mesmo usado em `selectedIds`). */
  getRowId: (row: T) => Id
  /**
   * Nome humano da linha, usado no nome acessível do checkbox:
   * "Selecionar {rótulo}". Ex.: o nome da regra, não o id.
   */
  getRowLabel: (row: T) => string
  /**
   * Linha pode ser selecionada? Devolva `{ selectable: false, reason }` para
   * explicar o porquê — o checkbox continua focável (`aria-disabled`) e o
   * motivo é a descrição acessível + tooltip (teclado e toque).
   * Padrão: todas selecionáveis.
   */
  isSelectable?: (row: T) => Selectability
  /** Nome acessível do checkbox do cabeçalho. Padrão: "Selecionar todas as linhas visíveis". */
  headerLabel?: string
}

/** Normaliza `isSelectable` para `{ selectable, reason }`. */
export function selectionLabelFor<T, Id extends RowId>(
  selection: DataTableSelection<T, Id>,
  row: T,
): { selectable: true; reason?: undefined } | { selectable: false; reason: string } {
  const result = selection.isSelectable?.(row) ?? true
  if (result === true) return { selectable: true }
  if (result === false) return { selectable: false, reason: "" }
  return result
}
