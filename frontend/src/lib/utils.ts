import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"
import { formatDateTime as formatDateTimeIntl, parseApiDate } from "@/lib/intl"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/**
 * ARQ-09: delegado a `lib/intl` (locale ATIVO do i18n), em vez de "pt-BR"
 * fixo — esta função é usada em 8+ arquivos, incluindo o overlay EE, e um
 * usuário com o app em inglês/espanhol lia data em formato brasileiro.
 * Assinatura preservada (mesmos parâmetros, mesmo formato dd/mm/aaaa hh:mm)
 * para não quebrar quem já chama `formatDate` hoje.
 */
export function formatDate(date: string | Date): string {
  return formatDateTimeIntl(date, {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  })
}

export function roundDateToMinute(date: Date): Date {
  const rounded = new Date(date)
  rounded.setSeconds(0, 0)
  return rounded
}

export function formatDateTimeLocal(date: Date): string {
  return new Intl.DateTimeFormat("pt-BR", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  }).format(date)
}

export function toUtcZuluString(date: Date): string {
  return roundDateToMinute(date).toISOString()
}

// `(...args: any[]) => any` é o vínculo genérico padrão pra "função
// qualquer" (o mesmo das próprias .d.ts do TS/lodash pra HOFs como este) —
// `unknown[]`/`unknown` aqui quebra a variância de parâmetro e passa a
// rejeitar funções concretas com assinatura mais específica (ex.: `(a:
// string) => void` deixa de ser atribuível a `T`). `Parameters<T>`/`func`
// preservam o tipo PRECISO de quem chama; o `any` só existe no VÍNCULO.
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export function debounce<T extends (...args: any[]) => any>(func: T, wait: number): (...args: Parameters<T>) => void {
  // window.setTimeout/window.clearTimeout (não os globais bare): código de
  // browser, e o global `setTimeout` fica ambíguo (number vs NodeJS.Timeout)
  // assim que @types/node entra na compilação (caso dos testes, que leem
  // arquivos via fs/path).
  let timeout: number
  return (...args: Parameters<T>) => {
    window.clearTimeout(timeout)
    timeout = window.setTimeout(() => func(...args), wait)
  }
}

export function truncateText(text: string | null | undefined, maxLength: number, fallback = ""): string {
  if (typeof text !== "string") return fallback
  if (text.length <= maxLength) return text
  return text.slice(0, maxLength) + "..."
}

export function isValidEmail(email: string): boolean {
  const emailRegex = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
  return emailRegex.test(email)
}

export function generateId(): string {
  return Math.random().toString(36).substr(2, 9)
}

const BYTE_UNITS = ["Bytes", "KB", "MB", "GB", "TB", "PB"]

/**
 * Formata bytes na maior unidade que ainda deixa a parte inteira legível.
 *
 * O expoente é travado nos dois extremos porque as duas pontas escapam da tabela
 * de unidades. Abaixo de 1 byte o log fica negativo: `bytes_per_min` é
 * `bytes_window/300`, e um destino de baixo volume manda 0,5. O expoente vira
 * -1 e `BYTE_UNITS[-1]` renderizava "512 undefined" no card de saúde. Acima de
 * 1024 PB o expoente passa do fim do array e cai no mesmo undefined.
 */
export function formatBytes(bytes: number, decimals = 2): string {
  if (!Number.isFinite(bytes) || bytes === 0) return "0 Bytes"
  const k = 1024
  const dm = decimals < 0 ? 0 : decimals
  const exp = Math.floor(Math.log(Math.abs(bytes)) / Math.log(k))
  const i = Math.min(Math.max(exp, 0), BYTE_UNITS.length - 1)
  return Number.parseFloat((bytes / Math.pow(k, i)).toFixed(dm)) + " " + BYTE_UNITS[i]
}

export function formatRelativeDate(iso: string): string {
  // ISO sem offset vindo da API é UTC (ver `parseApiDate`).
  const diffMs = Date.now() - (parseApiDate(iso)?.getTime() ?? Number.NaN)
  const diffS = Math.floor(diffMs / 1000)
  if (diffS < 60) return "agora"
  const diffM = Math.floor(diffS / 60)
  if (diffM < 60) return `há ${diffM}min`
  const diffH = Math.floor(diffM / 60)
  if (diffH < 24) return `há ${diffH}h`
  const diffD = Math.floor(diffH / 24)
  if (diffD < 30) return `há ${diffD}d`
  return formatDate(iso)
}

export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    const textArea = document.createElement("textarea")
    textArea.value = text
    document.body.appendChild(textArea)
    textArea.focus()
    textArea.select()
    try {
      document.execCommand("copy")
      document.body.removeChild(textArea)
      return true
    } catch {
      document.body.removeChild(textArea)
      return false
    }
  }
}
