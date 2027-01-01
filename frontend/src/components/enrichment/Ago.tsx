import type React from "react"
import { formatDateTime, formatRelativeTime, parseApiDate, type DateInput } from "@/lib/intl"

/**
 * "há 5 minutos (10:00 GMT-3)", por extenso e sem parada de Tab.
 *
 * O `DateTime` com tooltip serve para uma data; numa lista de cem linhas ele
 * vira cem paradas de teclado entre um botão e o próximo.
 */
export const Ago: React.FC<{ value: DateInput | null | undefined }> = ({ value }) => {
  const date = parseApiDate(value)
  if (!date) return null
  const sameDay = Date.now() - date.getTime() < 12 * 3600 * 1000
  return (
    <time dateTime={date.toISOString()} className="tabular-nums">
      {formatRelativeTime(date)}{" "}
      <span className="text-text-tertiary">
        ({formatDateTime(date, {
          ...(sameDay ? { timeStyle: "short" } : { dateStyle: "short", timeStyle: "short" }),
          withZone: true,
        })})
      </span>
    </time>
  )
}

export default Ago
