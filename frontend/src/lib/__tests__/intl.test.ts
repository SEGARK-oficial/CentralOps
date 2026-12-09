/**
 * lib/intl — datas da API sem offset são UTC (padrão 10 da revisão de UI/UX).
 *
 * O backend serializa `isoformat()` sem `Z`; `new Date()` lia isso como hora
 * local. Os testes usam `timeZone` explícito para não depender do fuso da
 * máquina que roda a suíte.
 */
import i18n from "@/i18n"
import { formatDate, formatDateTime, formatRelativeTime, parseApiDate, timeZoneLabel, toUtcIso } from "@/lib/intl"

const SP = "America/Sao_Paulo" // UTC-3 fixo (sem horário de verão desde 2019)

describe("parseApiDate", () => {
  it("ISO sem offset é UTC", () => {
    expect(parseApiDate("2026-12-09T13:00:00")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
  })

  it("aceita fração de segundo e separador por espaço", () => {
    expect(parseApiDate("2026-12-09T13:00:00.123456")?.toISOString()).toBe("2026-12-09T13:00:00.123Z")
    expect(parseApiDate("2026-12-09 13:00:00")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
    expect(parseApiDate("2026-12-09T13:00")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
  })

  it("respeita Z e offsets explícitos (inclusive sem dois-pontos)", () => {
    expect(parseApiDate("2026-12-09T13:00:00Z")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
    expect(parseApiDate("2026-12-09T10:00:00-03:00")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
    expect(parseApiDate("2026-12-09T13:00:00+0000")?.toISOString()).toBe("2026-12-09T13:00:00.000Z")
  })

  it("data pura continua meia-noite UTC", () => {
    expect(parseApiDate("2026-12-09")?.toISOString()).toBe("2026-12-09T00:00:00.000Z")
  })

  it("Date e epoch passam direto; vazio/inválido vira null", () => {
    const d = new Date("2026-12-09T13:00:00Z")
    expect(parseApiDate(d)).toBe(d)
    expect(parseApiDate(d.getTime())?.toISOString()).toBe(d.toISOString())
    expect(parseApiDate(null)).toBeNull()
    expect(parseApiDate(undefined)).toBeNull()
    expect(parseApiDate("")).toBeNull()
    expect(parseApiDate("não é data")).toBeNull()
  })
})

describe("formatDateTime / formatDate com fuso fixo", () => {
  beforeAll(async () => {
    await i18n.changeLanguage("pt")
  })

  it("string sem Z é exibida convertida de UTC para o fuso pedido", () => {
    const out = formatDateTime("2026-12-09T13:00:00", { dateStyle: "short", timeStyle: "short", timeZone: SP })
    expect(out).toContain("10:00")
    expect(out).toContain("09/12/2026")
  })

  it("mesma instante com e sem Z produz o mesmo texto", () => {
    const opts = { dateStyle: "short", timeStyle: "short", timeZone: SP } as const
    expect(formatDateTime("2026-12-09T13:00:00", opts)).toBe(formatDateTime("2026-12-09T13:00:00Z", opts))
  })

  it("withZone anexa a abreviação do fuso (não lança com dateStyle)", () => {
    const local = formatDateTime("2026-12-09T13:00:00", { dateStyle: "short", timeStyle: "short", timeZone: SP, withZone: true })
    expect(local).toMatch(/10:00 .*(GMT-3|BRT|-03)/)
    const utc = formatDateTime("2026-12-09T13:00:00", { dateStyle: "short", timeStyle: "short", timeZone: "UTC", withZone: true })
    expect(utc).toMatch(/13:00 UTC/)
  })

  it("formatDate usa a mesma regra", () => {
    expect(formatDate("2026-12-09T01:00:00", { day: "2-digit", month: "2-digit", timeZone: SP })).toBe("08/12")
  })

  it("valor inválido volta como texto cru", () => {
    expect(formatDateTime("lixo")).toBe("lixo")
  })

  it("timeZoneLabel e toUtcIso", () => {
    expect(timeZoneLabel(new Date("2026-12-09T13:00:00Z"), "UTC")).toBe("UTC")
    expect(toUtcIso("2026-12-09T13:00:00")).toBe("2026-12-09T13:00:00.000Z")
    expect(toUtcIso(null)).toBeNull()
  })
})

describe("formatRelativeTime", () => {
  const now = new Date("2026-12-09T13:00:00Z")

  beforeAll(async () => {
    await i18n.changeLanguage("pt")
  })

  it("ISO sem offset é UTC também no relativo (não 3 h de deriva)", () => {
    expect(formatRelativeTime("2026-12-09T12:55:00", { now })).toBe("há 5 minutos")
  })

  it("menos de 10 s é 'agora'", () => {
    expect(formatRelativeTime("2026-12-09T12:59:55Z", { now })).toBe("agora")
  })

  it("horas, dias e futuro", () => {
    expect(formatRelativeTime("2026-12-09T10:00:00Z", { now })).toBe("há 3 horas")
    expect(formatRelativeTime("2026-12-07T13:00:00Z", { now })).toBe("anteontem")
    expect(formatRelativeTime("2026-12-09T15:00:00Z", { now })).toBe("em 2 horas")
  })

  it("segue o idioma ativo", async () => {
    await i18n.changeLanguage("en")
    expect(formatRelativeTime("2026-12-09T12:55:00", { now })).toBe("5 minutes ago")
    await i18n.changeLanguage("pt")
  })
})
