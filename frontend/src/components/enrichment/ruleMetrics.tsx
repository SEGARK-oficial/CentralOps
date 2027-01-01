import type React from "react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import { Notice } from "@/components/ui/Notice/Notice"
import { formatNumber } from "@/lib/intl"
import type {
  EnrichmentActivityEntry,
  EnrichmentRuleMetrics,
  EnrichmentRuleState,
} from "@/services/api"

/** Um servidor anterior não manda `state`; a regra é a mesma do servidor. */
export function ruleStateOf(m: EnrichmentRuleMetrics): EnrichmentRuleState {
  if (m.state) return m.state
  const answered = m.hit + m.miss
  if (answered > 0 && unansweredOf(m) > answered) return "mostly_no_answer"
  if (m.hit > 0) return "hit"
  if (m.miss > 0) return "no_hit"
  if (unansweredOf(m) > 0) return "no_answer"
  return m.skipped > 0 ? "not_applicable" : "idle"
}

/** Consultas que deviam ter respondido e não responderam. */
export function unansweredOf(m: EnrichmentRuleMetrics): number {
  return (m.degraded ?? 0) + m.error
}

const STATE_VARIANT = {
  hit: "success",
  no_hit: "warning",
  mostly_no_answer: "danger",
  no_answer: "danger",
  not_applicable: "default",
  idle: "default",
} as const

export const RuleStateBadge: React.FC<{ state: EnrichmentRuleState }> = ({ state }) => {
  const { t } = useTranslation("enrichment")
  return <Badge variant={STATE_VARIANT[state]}>{t(`ruleState.${state}`)}</Badge>
}

/** Percentual sem arredondar para 0 ou 100 o que não é 0 nem 100. */
export function share(n: number, total: number): string {
  if (total <= 0 || n <= 0) return formatNumber(0, { style: "percent" })
  const ratio = n / total
  if (ratio < 0.01) return `< ${formatNumber(0.01, { style: "percent" })}`
  if (ratio > 0.99 && ratio < 1) return `> ${formatNumber(0.99, { style: "percent" })}`
  return formatNumber(ratio, { style: "percent", maximumFractionDigits: 0 })
}

const PARTS = [
  { key: "hit", bar: "bg-success-500" },
  { key: "miss", bar: "bg-warning-500" },
  { key: "degraded", bar: "bg-danger-500" },
  { key: "error", bar: "bg-danger-700" },
  { key: "skipped", bar: "bg-border-strong" },
] as const

/**
 * Proporção de desfechos de uma regra, em barra e em palavras.
 *
 * A barra é só reforço visual: cada número aparece por escrito, para leitor de
 * tela, daltonismo e alto contraste.
 */
export const RuleOutcomes: React.FC<{ metrics: EnrichmentRuleMetrics }> = ({ metrics }) => {
  const { t } = useTranslation("enrichment")
  const total = PARTS.reduce((sum, { key }) => sum + (metrics[key] ?? 0), 0)
  if (total === 0) return null
  return (
    <div className="space-y-1">
      <div
        aria-hidden="true"
        className="flex h-1.5 overflow-hidden rounded bg-surface-tertiary forced-colors:border forced-colors:border-[CanvasText]"
      >
        {PARTS.map(({ key, bar }) => {
          const n = metrics[key] ?? 0
          if (n <= 0) return null
          return (
            <span
              key={key}
              className={`${bar} forced-color-adjust-none border-r border-surface last:border-r-0`}
              style={{ width: `${(n / total) * 100}%` }}
            />
          )
        })}
      </div>
      <ul className="flex flex-wrap gap-x-3 gap-y-0.5 text-xs text-text-secondary">
        {PARTS.map(({ key }) => {
          const n = metrics[key] ?? 0
          if (n <= 0) return null
          return (
            <li key={key} className="tabular-nums">
              {t(`outcomes.${key}`, { count: n, value: formatNumber(n), share: share(n, total) })}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/** Causa verificável de a regra não achar nada, dita pelo servidor. */
export const RuleDiagnosis: React.FC<{ metrics: EnrichmentRuleMetrics }> = ({ metrics }) => {
  const { t } = useTranslation("enrichment")
  if (!metrics.diagnosis) return null
  return (
    <Notice variant="warning" title={t("diagnosis.title")} className="mt-2 text-xs">
      {metrics.diagnosis}
    </Notice>
  )
}

/**
 * Por que a consulta falhou: a frase do servidor e, abaixo, o que o provedor
 * disse. As duas, porque a frase diz o que fazer e o texto cru é o que o suporte
 * do provedor pede.
 */
export const FailureReason: React.FC<{ entry: EnrichmentActivityEntry }> = ({ entry }) => {
  const { t } = useTranslation("enrichment")
  const text = entry.message || (entry.detail ? null : t("execution.failedUnknown"))
  return (
    <>
      {text && <p className="mt-0.5 break-words text-xs text-text">{text}</p>}
      {entry.detail && (
        <p className="mt-0.5 break-words font-mono text-xs text-danger-500">{entry.detail}</p>
      )}
    </>
  )
}
