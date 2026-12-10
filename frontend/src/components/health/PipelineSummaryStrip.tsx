/**
 * Faixa-resumo da Saúde do pipeline: frase-veredito + contadores que SÃO os
 * filtros (`aria-pressed`). Sem cards de KPI: o operador lê uma frase e
 * decide, e cada contador leva à lista correspondente.
 */
import type React from "react"
import { useTranslation } from "react-i18next"
import {
  AlertTriangleIcon,
  CircleSlashIcon,
  HelpCircleIcon,
  PauseCircleIcon,
  ServerCrashIcon,
  XCircleIcon,
  type LucideIcon,
} from "lucide-react"
import { cn } from "@/lib/utils"
import { formatNumber } from "@/lib/intl"
import type { PipelineRowState } from "./pipelineHealthModel"

export type SummaryFilter = Exclude<PipelineRowState, "healthy"> | "destinations"

export const SUMMARY_FILTERS: readonly SummaryFilter[] = [
  "unhealthy",
  "degraded",
  "no_reading",
  "paused",
  "awaiting",
  "destinations",
] as const

const ICON: Record<SummaryFilter, { Icon: LucideIcon; className: string }> = {
  unhealthy: { Icon: XCircleIcon, className: "text-danger-600" },
  degraded: { Icon: AlertTriangleIcon, className: "text-warning-600" },
  no_reading: { Icon: CircleSlashIcon, className: "text-text-secondary" },
  paused: { Icon: PauseCircleIcon, className: "text-text-secondary" },
  awaiting: { Icon: HelpCircleIcon, className: "text-text-secondary" },
  destinations: { Icon: ServerCrashIcon, className: "text-danger-600" },
}

export interface PipelineSummaryStripProps {
  total: number
  attention: number
  healthy: number
  counts: Record<SummaryFilter, number>
  /** `null` = sem acesso/sem leitura dos destinos — o contador some. */
  destinationsKnown: boolean
  active: readonly SummaryFilter[]
  onToggle: (filter: SummaryFilter) => void
  /** Id da região filtrada (`aria-controls`). */
  controlsId: string
  destinationsControlsId: string
}

export const PipelineSummaryStrip: React.FC<PipelineSummaryStripProps> = ({
  total,
  attention,
  healthy,
  counts,
  destinationsKnown,
  active,
  onToggle,
  controlsId,
  destinationsControlsId,
}) => {
  const { t } = useTranslation("dashboard")

  const verdict =
    attention > 0
      ? t("pipelineHealthPage.verdict.attention", { count: attention, total: formatNumber(total) })
      : healthy === total
        ? t("pipelineHealthPage.verdict.allGood", { count: total })
        : t("pipelineHealthPage.verdict.noneAttention")
  const destinationsClause =
    destinationsKnown && counts.destinations > 0
      ? t("pipelineHealthPage.verdict.destinations", { count: counts.destinations })
      : null

  return (
    <section
      aria-labelledby="pipeline-verdict"
      className="flex flex-col gap-3 border-y border-border py-3 lg:flex-row lg:items-center lg:justify-between"
    >
      <p id="pipeline-verdict" className="text-base font-semibold text-text" data-testid="pipeline-verdict">
        {verdict}
        {destinationsClause && <span className="font-normal text-text-secondary"> · {destinationsClause}</span>}
      </p>
      <div
        role="group"
        aria-label={t("pipelineHealthPage.counters.groupLabel")}
        className="flex flex-wrap gap-1.5"
      >
        {SUMMARY_FILTERS.filter((f) => f !== "destinations" || destinationsKnown).map((filter) => {
          const { Icon, className } = ICON[filter]
          const pressed = active.includes(filter)
          const count = counts[filter]
          return (
            <button
              key={filter}
              type="button"
              aria-pressed={pressed}
              aria-controls={filter === "destinations" ? destinationsControlsId : controlsId}
              onClick={() => onToggle(filter)}
              data-testid={`pipeline-counter-${filter}`}
              className={cn(
                "inline-flex min-h-[28px] items-center gap-1.5 rounded-md border px-2.5 py-1 text-sm transition-colors",
                "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-500",
                pressed
                  ? "border-primary-600 bg-primary-50 text-primary-800"
                  : "border-border bg-surface text-text-secondary hover:bg-surface-hover hover:text-text",
                count === 0 && !pressed && "opacity-70",
              )}
            >
              <Icon size={14} aria-hidden="true" className={cn("shrink-0", count > 0 ? className : "text-text-tertiary")} />
              <span>{t(`pipelineHealthPage.counters.${filter}`)}</span>
              <span className="font-semibold tabular-nums text-text">{formatNumber(count)}</span>
            </button>
          )
        })}
      </div>
    </section>
  )
}

export default PipelineSummaryStrip
