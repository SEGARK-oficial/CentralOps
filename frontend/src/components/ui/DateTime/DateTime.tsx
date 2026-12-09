/**
 * DateTime — data/hora da API no fuso do usuário, com o UTC alcançável.
 *
 * - Interpreta ISO sem offset como UTC (`parseApiDate`, lib/intl).
 * - Renderiza `<time dateTime="…Z">` com o valor local.
 * - `zone="tooltip"` (padrão): foco/hover/toque abre o tooltip com o mesmo
 *   instante em UTC e o fuso local; o leitor de tela recebe isso como
 *   descrição do gatilho, sem precisar abrir nada.
 * - `zone="inline"`: acrescenta o fuso no próprio texto ("10:00 GMT-3"),
 *   sem parada de Tab — bom para tabelas densas e evidência exportável.
 * - `zone="none"`: só o valor local (equivale a `formatDateTime`).
 * - `relative`: mostra "há 5 minutos" e põe o absoluto no tooltip.
 *
 * Valor nulo/inválido mostra `fallback` (padrão "—").
 *
 * @example
 *   <DateTime value={detection.last_seen} />
 *   <DateTime value={job.created_at} relative />
 *   <DateTime value={row.ts} zone="inline" options={{ dateStyle: "short", timeStyle: "medium" }} />
 */
import type React from "react"
import { useTranslation } from "react-i18next"
import { formatDateTime, formatRelativeTime, parseApiDate, type DateInput } from "@/lib/intl"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"
import { cn } from "@/lib/utils"

export interface DateTimeProps {
  value: DateInput | null | undefined
  /** Onde mostrar o fuso. Padrão "tooltip". */
  zone?: "tooltip" | "inline" | "none"
  /** Texto relativo ("há 5 min") no lugar do absoluto. */
  relative?: boolean
  /** Opções do `Intl.DateTimeFormat` do valor exibido. */
  options?: Intl.DateTimeFormatOptions
  /** Texto para valor nulo/inválido. Padrão "—". */
  fallback?: React.ReactNode
  className?: string
  "data-testid"?: string
}

const DEFAULT_OPTS: Intl.DateTimeFormatOptions = { dateStyle: "short", timeStyle: "short" }

export const DateTime: React.FC<DateTimeProps> = ({
  value,
  zone = "tooltip",
  relative = false,
  options = DEFAULT_OPTS,
  fallback = "—",
  className,
  "data-testid": dataTestId,
}) => {
  const { t } = useTranslation("ui")
  const date = parseApiDate(value)
  if (!date) {
    return (
      <span className={className} data-testid={dataTestId}>
        {fallback}
      </span>
    )
  }

  const iso = date.toISOString()
  const absolute = formatDateTime(date, { ...options, withZone: zone === "inline" })
  const shown = relative ? formatRelativeTime(date) : absolute
  const timeEl = (
    <time dateTime={iso} className={cn("tabular-nums", className)} data-testid={dataTestId}>
      {shown}
    </time>
  )

  if (zone !== "tooltip" && !relative) return timeEl

  const local = formatDateTime(date, { ...options, withZone: true })
  const utc = formatDateTime(date, { dateStyle: "short", timeStyle: "medium", timeZone: "UTC" })
  const content = (
    <span className="flex flex-col gap-0.5">
      <span>{t("dateTime.local", { value: local })}</span>
      <span>{t("dateTime.utc", { value: utc })}</span>
    </span>
  )

  return <Tooltip content={content}>{timeEl}</Tooltip>
}

export default DateTime
