/**
 * Textos derivados da Saúde do pipeline (namespace `dashboard`), num só lugar
 * para a tabela, o drawer e o resumo dizerem a mesma coisa do mesmo jeito.
 */
import { useCallback, useMemo } from "react"
import { useTranslation } from "react-i18next"
import { formatDateTime, formatNumber } from "@/lib/intl"
import type { DestinationRow, DestinationRowState, PipelineReason, PipelineRowState } from "./pipelineHealthModel"

export interface PipelineText {
  duration: (seconds: number) => string
  /** "há 18 s" — instante relativo de um atraso em segundos. */
  ago: (seconds: number | null | undefined) => string
  stateLabel: (state: PipelineRowState) => string
  destinationStateLabel: (state: DestinationRowState) => string
  reasonText: (reason: PipelineReason | null) => string
  destinationReasonText: (row: DestinationRow) => string
  eventsPerMinute: (value: number | null) => string
}

export function usePipelineText(): PipelineText {
  const { t } = useTranslation("dashboard")

  const duration = useCallback(
    (seconds: number) => {
      const s = Math.max(0, Math.floor(seconds))
      if (s < 60) return t("pipelineHealthPage.duration.seconds", { value: s })
      const minutes = Math.floor(s / 60)
      if (minutes < 60) return t("pipelineHealthPage.duration.minutes", { value: minutes })
      const hours = Math.floor(minutes / 60)
      if (hours < 24) return t("pipelineHealthPage.duration.hours", { value: hours })
      return t("pipelineHealthPage.duration.days", { value: Math.floor(hours / 24) })
    },
    [t],
  )

  const ago = useCallback(
    (seconds: number | null | undefined) => {
      if (seconds == null || !Number.isFinite(seconds)) return t("pipelineHealthPage.values.never")
      return t("pipelineHealthPage.values.ago", { duration: duration(seconds) })
    },
    [duration, t],
  )

  const stateLabel = useCallback((state: PipelineRowState) => t(`pipelineHealthPage.state.${state}`), [t])
  const destinationStateLabel = useCallback(
    (state: DestinationRowState) => t(`pipelineHealthPage.destinationState.${state}`),
    [t],
  )

  const reasonText = useCallback(
    (reason: PipelineReason | null) => {
      if (!reason) return ""
      switch (reason.code) {
        case "stale_stream":
          return reason.seconds != null
            ? t("pipelineHealthPage.reason.staleStream", { stream: reason.stream, duration: duration(reason.seconds) })
            : t("pipelineHealthPage.reason.staleStreamNoLag", { stream: reason.stream })
        case "no_recent_collection":
          return t("pipelineHealthPage.reason.noRecentCollection", { duration: duration(reason.seconds) })
        case "backlog":
          return reason.seconds != null
            ? t("pipelineHealthPage.reason.backlog", { duration: duration(reason.seconds) })
            : t("pipelineHealthPage.reason.backlogNoLag")
        case "last_error":
          return t("pipelineHealthPage.reason.lastError", { message: reason.message })
        case "repeated_failures":
          return t("pipelineHealthPage.reason.repeatedFailures")
        case "degraded_generic":
          return t("pipelineHealthPage.reason.degradedGeneric")
        case "no_reading":
          return reason.message
            ? t("pipelineHealthPage.reason.noReadingWithError", { message: reason.message })
            : t("pipelineHealthPage.reason.noReading")
        case "paused":
          return reason.since
            ? t("pipelineHealthPage.reason.paused", { date: formatDateTime(reason.since) })
            : t("pipelineHealthPage.reason.pausedNoDate")
        case "awaiting":
          return t("pipelineHealthPage.reason.awaiting")
        default:
          return ""
      }
    },
    [duration, t],
  )

  const destinationReasonText = useCallback(
    (row: DestinationRow) => {
      const parts: string[] = []
      if (row.breaker === "open") parts.push(t("pipelineHealthPage.reason.destBreakerOpen"))
      if (row.dlq24h > 0) parts.push(t("pipelineHealthPage.reason.destDlq", { count: row.dlq24h }))
      if (parts.length === 0) {
        if (row.state === "no_reading") parts.push(t("pipelineHealthPage.reason.destNoReading"))
        else if (row.state === "unhealthy") parts.push(t("pipelineHealthPage.reason.destUnhealthy"))
        else if (row.state === "degraded") parts.push(t("pipelineHealthPage.reason.destDegraded"))
      }
      return parts.join(" · ")
    },
    [t],
  )

  const eventsPerMinute = useCallback(
    (value: number | null) =>
      value == null || !Number.isFinite(value)
        ? t("pipelineHealthPage.values.notMeasured")
        : formatNumber(value, { maximumFractionDigits: value < 10 ? 1 : 0 }),
    [t],
  )

  return useMemo(
    () => ({ duration, ago, stateLabel, destinationStateLabel, reasonText, destinationReasonText, eventsPerMinute }),
    [duration, ago, stateLabel, destinationStateLabel, reasonText, destinationReasonText, eventsPerMinute],
  )
}
