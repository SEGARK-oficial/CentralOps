/**
 * draftFieldErrors — campos do rascunho com texto INVÁLIDO (JSON do value_map,
 * número malformado num literal tipado…).
 *
 * O texto inválido não pode ir para a regra (seria gravado), mas também não
 * pode sumir em silêncio: antes, um `value_map` com JSON quebrado mantinha o
 * valor antigo na regra e o "Salvar" seguia liberado — a pessoa achava que
 * tinha gravado a correção. Este store guarda o texto digitado por
 * `${ruleId}:${campo}`, sobrevive ao recolher a linha (o corpo desmonta) e dá
 * à página a contagem que BLOQUEIA o salvar.
 *
 * Sem provider (componente isolado em teste), `useDraftFieldError` cai para
 * estado local — mesmo comportamento de campo, sem bloqueio global.
 */

import { createContext, useCallback, useContext, useState, useSyncExternalStore } from "react"

export interface DraftFieldErrorEntry {
  /** Texto digitado (inválido) a restaurar no campo. */
  text: string
  /** Mensagem já traduzida. */
  message: string
  /** Rótulo legível do campo para o resumo ("value_map de normalized.x"). */
  label: string
  /** Dado extra do campo para restaurar a edição (ex.: o tipo escolhido). */
  meta?: string
}

export interface DraftFieldErrorsStore {
  get: (key: string) => DraftFieldErrorEntry | undefined
  set: (key: string, entry: DraftFieldErrorEntry | undefined) => void
  /** Remove todas as chaves com o prefixo (ex.: `${ruleId}:` ao excluir a regra). */
  clearPrefix: (prefix: string) => void
  clear: () => void
  subscribe: (cb: () => void) => () => void
  getSnapshot: () => ReadonlyMap<string, DraftFieldErrorEntry>
}

export function createDraftFieldErrorsStore(): DraftFieldErrorsStore {
  let map: ReadonlyMap<string, DraftFieldErrorEntry> = new Map()
  const listeners = new Set<() => void>()
  const emit = () => listeners.forEach((l) => l())
  return {
    get: (key) => map.get(key),
    set: (key, entry) => {
      const current = map.get(key)
      if (!entry && !current) return
      if (entry && current && current.text === entry.text && current.message === entry.message && current.label === entry.label) return
      const next = new Map(map)
      if (entry) next.set(key, entry)
      else next.delete(key)
      map = next
      emit()
    },
    clearPrefix: (prefix) => {
      if (![...map.keys()].some((k) => k.startsWith(prefix))) return
      const next = new Map(map)
      for (const k of next.keys()) if (k.startsWith(prefix)) next.delete(k)
      map = next
      emit()
    },
    clear: () => {
      if (map.size === 0) return
      map = new Map()
      emit()
    },
    subscribe: (cb) => {
      listeners.add(cb)
      return () => listeners.delete(cb)
    },
    getSnapshot: () => map,
  }
}

export const DraftFieldErrorsContext = createContext<DraftFieldErrorsStore | null>(null)

const EMPTY: ReadonlyMap<string, DraftFieldErrorEntry> = new Map()
const noopSubscribe = () => () => undefined

/** Todos os erros (para o resumo/bloqueio da página). */
export function useDraftFieldErrors(store: DraftFieldErrorsStore | null): ReadonlyMap<string, DraftFieldErrorEntry> {
  return useSyncExternalStore(
    store?.subscribe ?? noopSubscribe,
    store ? store.getSnapshot : () => EMPTY,
    store ? store.getSnapshot : () => EMPTY,
  )
}

/** O store do provider mais próximo (null sem provider). */
export function useDraftFieldErrorsStore(): DraftFieldErrorsStore | null {
  return useContext(DraftFieldErrorsContext)
}

/**
 * Limpa as chaves com o prefixo. O erro NÃO é limpo ao desmontar o campo
 * (recolher a linha desmonta o corpo e o texto inválido precisa sobreviver);
 * quem tira o campo do rascunho — troca de operador, remoção da condição,
 * exclusão da regra, troca const→source — chama isto, senão o erro fica órfão
 * no store e bloqueia o salvar sem campo visível.
 */
export function useClearDraftFieldErrors(): (prefix: string) => void {
  const store = useContext(DraftFieldErrorsContext)
  return useCallback((prefix: string) => store?.clearPrefix(prefix), [store])
}

/** Erros de uma regra (para marcar a linha recolhida). */
export function useRuleHasFieldErrors(ruleId: string): boolean {
  const store = useContext(DraftFieldErrorsContext)
  const all = useDraftFieldErrors(store)
  const prefix = `${ruleId}:`
  for (const k of all.keys()) if (k.startsWith(prefix)) return true
  return false
}

/**
 * Estado de erro de UM campo. Com provider, vive no store (sobrevive ao
 * desmontar); sem, é local.
 */
export function useDraftFieldError(
  key: string,
): [DraftFieldErrorEntry | undefined, (entry: DraftFieldErrorEntry | undefined) => void] {
  const store = useContext(DraftFieldErrorsContext)
  const all = useDraftFieldErrors(store)
  const [local, setLocal] = useState<DraftFieldErrorEntry | undefined>(undefined)
  const set = useCallback(
    (entry: DraftFieldErrorEntry | undefined) => {
      if (store) store.set(key, entry)
      else setLocal(entry)
    },
    [store, key],
  )
  return [store ? all.get(key) : local, set]
}
