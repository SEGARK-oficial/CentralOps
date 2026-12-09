/**
 * intl — locale-aware formatters driven by the active i18n language.
 *
 * Use these instead of `Number.toLocaleString("pt-BR", …)` / `Date.toLocaleString(…)`
 * so numbers, dates and percentages follow the user's chosen locale (decimal
 * separator, date order, etc.) instead of a hardcoded one.
 */
import i18n from "@/i18n"

/** The active locale, with a safe fallback for pre-init / SSR-less edge cases. */
export function currentLocale(): string {
  return i18n.language || "pt-BR"
}

// PERF-15: `Intl.DateTimeFormat`/`NumberFormat` fazem parse do locale + das
// opções na CONSTRUÇÃO (não no `.format()`) — tabelas densas chamam
// `formatDate`/`formatNumber` por linha e recriavam o formatter a cada
// chamada. O cache é por `(locale, JSON das opções)`: a combinação é finita
// (poucos locales × poucos conjuntos de opções usados no app), então não há
// risco de crescimento sem teto.
const numberFormatCache = new Map<string, Intl.NumberFormat>()
const dateTimeFormatCache = new Map<string, Intl.DateTimeFormat>()

function cacheKey(locale: string, opts?: object): string {
  return opts ? `${locale}|${JSON.stringify(opts)}` : locale
}

function getNumberFormat(locale: string, opts?: Intl.NumberFormatOptions): Intl.NumberFormat {
  const key = cacheKey(locale, opts)
  let formatter = numberFormatCache.get(key)
  if (!formatter) {
    formatter = new Intl.NumberFormat(locale, opts)
    numberFormatCache.set(key, formatter)
  }
  return formatter
}

function getDateTimeFormat(locale: string, opts?: Intl.DateTimeFormatOptions): Intl.DateTimeFormat {
  const key = cacheKey(locale, opts)
  let formatter = dateTimeFormatCache.get(key)
  if (!formatter) {
    formatter = new Intl.DateTimeFormat(locale, opts)
    dateTimeFormatCache.set(key, formatter)
  }
  return formatter
}

export function formatNumber(n: number, opts?: Intl.NumberFormatOptions): string {
  return getNumberFormat(currentLocale(), opts).format(n)
}

/** Percentage from a RATIO (0.42 → "42%"). Pass already-multiplied values with
 *  `{ style: "decimal" }` via formatNumber instead. */
export function formatPercent(ratio: number, fractionDigits = 1): string {
  return getNumberFormat(currentLocale(), {
    style: "percent",
    minimumFractionDigits: fractionDigits,
    maximumFractionDigits: fractionDigits,
  }).format(ratio)
}

// ── Datas da API ─────────────────────────────────────────────────────────────
//
// O backend serializa datetimes UTC com `isoformat()` SEM sufixo de fuso
// (`2026-12-09T13:00:00`). `new Date()` interpreta essa forma como HORA LOCAL,
// então um operador em UTC-3 via o evento 3 h "no futuro". `parseApiDate` é o
// único lugar que decide isso: string de data-hora sem `Z`/offset é UTC.
// Data pura (`2026-12-09`) já é UTC no `Date` nativo e fica como está.

const HAS_ZONE_SUFFIX = /(?:[zZ]|[+-]\d{2}(?::?\d{2})?)$/
const NAIVE_DATETIME = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/
const COMPACT_OFFSET = /([+-]\d{2})(\d{2})$/

/** Valor de data aceito pelos formatadores: `Date`, epoch em ms ou string ISO. */
export type DateInput = Date | string | number

/**
 * Converte um valor vindo da API em `Date`, tratando ISO sem offset como UTC.
 *
 * - `"2026-12-09T13:00:00"` → 13:00 UTC (não 13:00 local).
 * - `"2026-12-09 13:00:00"` (espaço) → idem.
 * - `"2026-12-09T13:00:00Z"`, `"…-03:00"`, `"…+0000"` → respeita o offset.
 * - `Date`/número → como estão.
 *
 * Devolve `null` para `null`/`undefined`/string vazia/valor inválido — o
 * chamador decide o texto de "sem data".
 */
export function parseApiDate(value: DateInput | null | undefined): Date | null {
  if (value == null) return null
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value
  if (typeof value === "number") {
    const d = new Date(value)
    return Number.isNaN(d.getTime()) ? null : d
  }
  const raw = value.trim()
  if (!raw) return null
  let normalized = raw
  if (NAIVE_DATETIME.test(raw)) {
    normalized = `${raw.replace(" ", "T")}Z`
  } else if (HAS_ZONE_SUFFIX.test(raw)) {
    // "+0000" → "+00:00": o parser nativo só garante a forma com dois-pontos.
    normalized = raw.replace(" ", "T").replace(COMPACT_OFFSET, "$1:$2")
  }
  const d = new Date(normalized)
  return Number.isNaN(d.getTime()) ? null : d
}

/** Opções dos formatadores de data: as do `Intl` mais `withZone`. */
export interface FormatDateTimeOptions extends Intl.DateTimeFormatOptions {
  /**
   * Acrescenta a abreviação do fuso exibido (ex.: "GMT-3", "UTC"). Use quando
   * a tela compara horários entre fontes ou quando o horário é evidência.
   */
  withZone?: boolean
}

const DEFAULT_DATETIME_OPTS: Intl.DateTimeFormatOptions = { dateStyle: "short", timeStyle: "short" }

/** Abreviação do fuso (`GMT-3`, `UTC`) para `date` no locale/fuso dados. */
export function timeZoneLabel(date: Date, timeZone?: string): string {
  const parts = getDateTimeFormat(currentLocale(), { hour: "numeric", timeZoneName: "short", timeZone }).formatToParts(date)
  return parts.find((p) => p.type === "timeZoneName")?.value ?? ""
}

/**
 * Data e hora no fuso do usuário. Strings ISO sem offset são tratadas como UTC
 * (ver `parseApiDate`). Valor inválido volta como texto cru.
 *
 * @example formatDateTime("2026-12-09T13:00:00")                    // "09/12/2026, 10:00" em UTC-3
 * @example formatDateTime(v, { withZone: true })                    // "09/12/2026, 10:00 GMT-3"
 * @example formatDateTime(v, { timeZone: "UTC", withZone: true })   // "09/12/2026, 13:00 UTC"
 */
export function formatDateTime(value: DateInput, opts: FormatDateTimeOptions = DEFAULT_DATETIME_OPTS): string {
  const date = parseApiDate(value)
  if (!date) return String(value)
  const { withZone, ...intlOpts } = opts
  const base = getDateTimeFormat(currentLocale(), intlOpts).format(date)
  if (!withZone) return base
  // `timeZoneName` não pode ser combinado com `dateStyle`/`timeStyle` no Intl
  // (lança TypeError), por isso o fuso é formatado à parte e anexado.
  const zone = timeZoneLabel(date, intlOpts.timeZone)
  return zone ? `${base} ${zone}` : base
}

export function formatDate(value: DateInput, opts: FormatDateTimeOptions = { dateStyle: "medium" }): string {
  return formatDateTime(value, opts)
}

/** ISO 8601 em UTC com `Z` (para `<time dateTime>` e cópia). `null` se inválido. */
export function toUtcIso(value: DateInput | null | undefined): string | null {
  return parseApiDate(value)?.toISOString() ?? null
}

const relativeFormatCache = new Map<string, Intl.RelativeTimeFormat>()

const RELATIVE_STEPS: Array<[Intl.RelativeTimeFormatUnit, number]> = [
  ["second", 60],
  ["minute", 60],
  ["hour", 24],
  ["day", 30],
  ["month", 12],
  ["year", Number.POSITIVE_INFINITY],
]

/**
 * Tempo relativo no idioma ativo ("há 5 minutos", "agora", "em 2 horas"),
 * com a mesma regra de UTC de `parseApiDate`. `now` é injetável para teste.
 */
export function formatRelativeTime(value: DateInput, opts: { now?: Date | number } = {}): string {
  const date = parseApiDate(value)
  if (!date) return String(value)
  const now = opts.now instanceof Date ? opts.now.getTime() : (opts.now ?? Date.now())
  let delta = (date.getTime() - now) / 1000
  const locale = currentLocale()
  let rtf = relativeFormatCache.get(locale)
  if (!rtf) {
    rtf = new Intl.RelativeTimeFormat(locale, { numeric: "auto" })
    relativeFormatCache.set(locale, rtf)
  }
  for (const [unit, size] of RELATIVE_STEPS) {
    if (Math.abs(delta) < size) {
      // Menos de 10 s vira "agora" (numeric: "auto" com 0).
      const rounded = unit === "second" && Math.abs(delta) < 10 ? 0 : Math.round(delta)
      return rtf.format(rounded, unit)
    }
    delta /= size
  }
  return rtf.format(Math.round(delta), "year")
}
