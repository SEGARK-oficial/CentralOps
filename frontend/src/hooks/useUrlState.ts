/**
 * useUrlState / useSearchParamState — estado de tela na URL (padrão 4 da
 * revisão de UI/UX: filtro, busca, página, ordenação e item aberto viviam em
 * `useState`; Voltar, recarregar e compartilhar link perdiam o contexto).
 *
 * - Lê da query string com codecs tipados (texto, número, booleano, enum,
 *   lista, texto opcional).
 * - Escreve com `replace` por padrão (digitação/filtro não enchem o
 *   histórico) e `push` para o que deve voltar com o botão Voltar (abrir
 *   item: declare `history: "push"` no parâmetro).
 * - Remove a chave quando o valor volta ao padrão — URL limpa.
 * - Preserva as outras chaves e compõe várias escritas no mesmo tick
 *   (ex.: mudar filtro E voltar para a página 1) sem uma apagar a outra.
 * - Valor inválido na URL (enum desconhecido, número torto) cai no padrão.
 * - Identidade estável: arrays/objetos só mudam quando a URL daquela chave
 *   muda — seguro em dependências de `useEffect`.
 *
 * Funciona em qualquer roteador (`<MemoryRouter>` nos testes, data router no app).
 *
 * @example
 *   const [f, setF] = useUrlState({
 *     q: stringParam(),
 *     status: enumListParam(["new", "acknowledged", "closed"] as const),
 *     page: numberParam(1, { min: 1, integer: true }),
 *     sort: stringParam("last_seen:desc"),
 *     open: optionalStringParam({ history: "push" }),
 *   })
 *   setF({ q: text, page: 1 })            // replace
 *   setF({ open: String(row.id) })        // push (definido no parâmetro)
 *
 *   const [tab, setTab] = useSearchParamState("tab", enumParam(["rules", "versions"] as const, "rules"))
 */
import { useCallback, useContext, useMemo, useRef } from "react"
import { UNSAFE_DataRouterContext, UNSAFE_NavigationContext, useLocation, useNavigate } from "react-router-dom"

export type HistoryMode = "replace" | "push"

/** Como um parâmetro é lido/escrito na URL. */
export interface UrlParam<T> {
  /** Valor quando a chave falta ou é inválida. */
  defaultValue: T
  /** `values` = todos os valores da chave (`getAll`); `undefined` = inválido. */
  parse: (values: string[]) => T | undefined
  /** Valores a gravar; `[]` remove a chave. (Sintaxe de método: bivariante,
   *  para `UrlParam<T>` caber num schema de `UrlParam<unknown>`.) */
  serialize(value: T): string[]
  /** Histórico padrão ao mudar ESTE parâmetro. Padrão "replace". */
  history?: HistoryMode
}

type Schema = Record<string, UrlParam<unknown>>
type StateOf<S extends Schema> = { [K in keyof S]: S[K] extends UrlParam<infer T> ? T : never }

export interface SetUrlStateOptions {
  /** Força o modo de histórico desta escrita. */
  history?: HistoryMode
}

// ── Codecs ────────────────────────────────────────────────────────────────────

interface ParamOpts {
  history?: HistoryMode
}

export function stringParam(defaultValue = "", opts: ParamOpts = {}): UrlParam<string> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => (v.length ? v[0] : undefined),
    serialize: (value) => (value === "" ? [] : [value]),
  }
}

/** Texto opcional (`null` = ausente). Bom para "item aberto". */
export function optionalStringParam(opts: ParamOpts = {}): UrlParam<string | null> {
  return {
    defaultValue: null,
    history: opts.history,
    parse: (v) => (v.length && v[0] !== "" ? v[0] : undefined),
    serialize: (value) => (value == null || value === "" ? [] : [value]),
  }
}

export function numberParam(
  defaultValue: number,
  opts: ParamOpts & { min?: number; max?: number; integer?: boolean } = {},
): UrlParam<number> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => {
      if (!v.length || v[0].trim() === "") return undefined
      const n = Number(v[0])
      if (!Number.isFinite(n)) return undefined
      if (opts.integer && !Number.isInteger(n)) return undefined
      if (opts.min != null && n < opts.min) return undefined
      if (opts.max != null && n > opts.max) return undefined
      return n
    },
    serialize: (value) => [String(value)],
  }
}

export function booleanParam(defaultValue = false, opts: ParamOpts = {}): UrlParam<boolean> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => (v[0] === "true" || v[0] === "1" ? true : v[0] === "false" || v[0] === "0" ? false : undefined),
    serialize: (value) => [value ? "true" : "false"],
  }
}

export function enumParam<const V extends string>(values: readonly V[], defaultValue: V, opts: ParamOpts = {}): UrlParam<V> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => (v.length && (values as readonly string[]).includes(v[0]) ? (v[0] as V) : undefined),
    serialize: (value) => [value],
  }
}

/** Lista de textos como chave repetida (`?tag=a&tag=b`). */
export function listParam(defaultValue: string[] = [], opts: ParamOpts = {}): UrlParam<string[]> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => (v.length ? v.filter((x) => x !== "") : undefined),
    serialize: (value) => [...value],
  }
}

/** Lista de valores de enum; valores desconhecidos na URL são descartados. */
export function enumListParam<const V extends string>(values: readonly V[], defaultValue: V[] = [], opts: ParamOpts = {}): UrlParam<V[]> {
  return {
    defaultValue,
    history: opts.history,
    parse: (v) => (v.length ? (v.filter((x) => (values as readonly string[]).includes(x)) as V[]) : undefined),
    serialize: (value) => [...value],
  }
}

// ── Núcleo ────────────────────────────────────────────────────────────────────

const sameValues = (a: string[], b: string[]) => a.length === b.length && a.every((x, i) => x === b[i])

// Escritas no mesmo tick (antes do roteador re-renderizar) partem da última
// query PENDENTE, não da `location` ainda velha — senão a 2ª apaga a 1ª.
// Por navegador (roteador), invalidada quando a location muda de `key` — ou
// descartada na hora se a navegação foi bloqueada (ver `setState`).
const pendingSearch = new WeakMap<object, { key: string; search: string }>()

export function useUrlState<S extends Schema>(
  schema: S,
): [StateOf<S>, (patch: Partial<StateOf<S>>, opts?: SetUrlStateOptions) => void] {
  const location = useLocation()
  const navigate = useNavigate()
  const { navigator } = useContext(UNSAFE_NavigationContext)
  // Só existe no data router (onde `useBlocker` funciona); `null` no MemoryRouter/BrowserRouter.
  const dataRouter = useContext(UNSAFE_DataRouterContext)
  const schemaRef = useRef(schema)
  schemaRef.current = schema
  const locationRef = useRef(location)
  locationRef.current = location

  // Cache por chave: o valor só troca de identidade quando a serialização
  // daquela chave na URL muda.
  const cacheRef = useRef(new Map<string, { raw: string; value: unknown }>())

  const state = useMemo(() => {
    const params = new URLSearchParams(location.search)
    const out: Record<string, unknown> = {}
    for (const [key, param] of Object.entries(schema)) {
      const values = params.getAll(key)
      const raw = JSON.stringify(values)
      const cached = cacheRef.current.get(key)
      if (cached && cached.raw === raw) {
        out[key] = cached.value
        continue
      }
      const parsed = values.length ? param.parse(values) : undefined
      const value = parsed === undefined ? param.defaultValue : parsed
      cacheRef.current.set(key, { raw, value })
      out[key] = value
    }
    return out as StateOf<S>
    // `schema` costuma ser literal inline (nova identidade a cada render); o
    // que importa é a query string — as definições são estáveis por natureza.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.search])

  const setState = useCallback(
    (patch: Partial<StateOf<S>>, opts: SetUrlStateOptions = {}) => {
      const loc = locationRef.current
      const pending = pendingSearch.get(navigator)
      const base = pending && pending.key === loc.key ? pending.search : loc.search
      const params = new URLSearchParams(base)
      let history: HistoryMode = "replace"
      let changed = false
      for (const [key, value] of Object.entries(patch)) {
        const param = schemaRef.current[key]
        if (!param) continue
        const nextValues = param.serialize(value)
        const isDefault = sameValues(nextValues, param.serialize(param.defaultValue))
        const before = params.getAll(key)
        params.delete(key)
        if (!isDefault) for (const v of nextValues) params.append(key, v)
        const after = params.getAll(key)
        if (!sameValues(before, after)) {
          changed = true
          if (param.history === "push") history = "push"
        }
      }
      if (!changed) return
      const qs = params.toString()
      const search = qs ? `?${qs}` : ""
      const entry = { key: loc.key, search }
      pendingSearch.set(navigator, entry)
      navigate(
        { pathname: loc.pathname, search, hash: loc.hash },
        { replace: (opts.history ?? history) === "replace", state: loc.state },
      )
      // Navegação BLOQUEADA (`useBlocker`, ex.: trabalho não salvo): a
      // location não muda de `key`, e o pendente contaminaria a próxima
      // escrita (ela partiria de uma query que nunca vigorou). No data router
      // o bloqueio é síncrono dentro de `navigate()`: se algum blocker ficou
      // "blocked" com ESTE destino, descarta o pendente. Se o usuário
      // prosseguir, o roteador refaz a mesma navegação (e a `key` muda).
      const blockers = dataRouter?.router.state.blockers
      if (blockers && pendingSearch.get(navigator) === entry) {
        for (const blocker of blockers.values()) {
          if (
            blocker.state === "blocked" &&
            blocker.location.pathname === loc.pathname &&
            new URLSearchParams(blocker.location.search).toString() === qs
          ) {
            pendingSearch.delete(navigator)
            break
          }
        }
      }
    },
    [navigate, navigator, dataRouter],
  )

  return [state, setState]
}

/** Um parâmetro só: `[valor, setValor]`. */
export function useSearchParamState<T>(
  key: string,
  param: UrlParam<T>,
): [T, (next: T, opts?: SetUrlStateOptions) => void] {
  const [state, setState] = useUrlState({ [key]: param } as Record<string, UrlParam<T>>)
  const set = useCallback(
    (next: T, opts?: SetUrlStateOptions) => setState({ [key]: next } as Partial<Record<string, T>>, opts),
    [key, setState],
  )
  return [state[key] as T, set]
}

export default useUrlState
