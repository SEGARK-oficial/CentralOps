/**
 * Detalhe de uma integração por ETAPAS do pipeline — Coleta (por stream) →
 * Normalização → Quarentena → Entrega — com o primeiro atraso marcado e,
 * em cada etapa, o acesso aos registros correspondentes (pergunta de aceite:
 * "consegue apontar o primeiro atraso e abrir os registros?").
 */
import type React from "react"
import { useId, useMemo } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ArrowUpRightIcon, XIcon } from "lucide-react"
import * as api from "@/services/api"
import { Drawer } from "@/components/ui/Drawer/Drawer"
import { Button } from "@/components/ui/Button/Button"
import { Badge } from "@/components/ui/Badge/Badge"
import { Notice } from "@/components/ui/Notice/Notice"
import { StatusBadge } from "@/components/ui/StatusBadge/StatusBadge"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { formatNumber, formatPercent, parseApiDate } from "@/lib/intl"
import { cn } from "@/lib/utils"
import type { CollectionState } from "@/types"
import {
  STATE_BADGE,
  driftLink,
  integrationTabLink,
  quarantineLink,
  type IntegrationRow,
} from "./pipelineHealthModel"
import { usePipelineText } from "./pipelineHealthText"

export type PipelineStage = "collection" | "normalization" | "quarantine" | "delivery"

export const PIPELINE_STAGES: readonly PipelineStage[] = ["collection", "normalization", "quarantine", "delivery"] as const

/** Primeira etapa com problema, na ordem do fluxo do dado. `null` = nenhuma. */
export function firstDelayedStage(row: IntegrationRow, destinationProblems: number | null): PipelineStage | null {
  if (row.state === "unhealthy" || row.state === "degraded") return "collection"
  if (!row.health) return null
  if ((row.drift24h ?? 0) > 0) return "normalization"
  if ((row.quarantine24h ?? 0) > 0) return "quarantine"
  if ((destinationProblems ?? 0) > 0) return "delivery"
  return null
}

function secondsSince(value: string | null | undefined): number | null {
  const date = parseApiDate(value ?? null)
  if (!date) return null
  return Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000))
}

const linkClass =
  "inline-flex items-center gap-1 rounded-sm text-sm font-medium text-primary-700 underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-500"

const StageLink: React.FC<{ to: string; label: string; testId: string }> = ({ to, label, testId }) => (
  <Link to={to} className={linkClass} data-testid={testId}>
    {label}
    <ArrowUpRightIcon size={14} aria-hidden="true" />
  </Link>
)

const Stage: React.FC<{
  stage: PipelineStage
  index: number
  title: string
  firstDelay: boolean
  hasProblem: boolean
  children: React.ReactNode
}> = ({ stage, index, title, firstDelay, hasProblem, children }) => {
  const { t } = useTranslation("dashboard")
  const headingId = useId()
  return (
    <section
      aria-labelledby={headingId}
      data-testid={`pipeline-stage-${stage}`}
      data-first-delay={firstDelay || undefined}
      className={cn(
        "relative border-l-2 pb-5 pl-4",
        firstDelay ? "border-danger-500" : hasProblem ? "border-warning-500" : "border-border",
      )}
    >
      <div className="flex flex-wrap items-center gap-2">
        <h3 id={headingId} className="text-sm font-semibold text-text">
          <span className="tabular-nums text-text-tertiary">{index}.</span> {title}
        </h3>
        {firstDelay && (
          <Badge variant="danger" size="sm" data-testid="pipeline-first-delay">
            {t("pipelineHealthPage.drawer.firstDelay")}
          </Badge>
        )}
      </div>
      <div className="mt-2 space-y-2 text-sm text-text-secondary">{children}</div>
    </section>
  )
}

// ── Coleta por stream ─────────────────────────────────────────────────────────

const CollectionStreams: React.FC<{ row: IntegrationRow }> = ({ row }) => {
  const { t } = useTranslation("dashboard")
  const text = usePipelineText()
  const { data, error, isInitialLoading, refetch } = useAsyncResource(
    () => api.listCollectionState(row.id),
    [row.id],
    { resetOnDepsChange: true },
  )

  const streams = useMemo(() => {
    const stale = row.health?.stale_stream ?? null
    const list = (data ?? []).filter((s) => s.integration_id === row.id)
    const lagOf = (s: CollectionState) => secondsSince(s.watermark_at) ?? -1
    return [...list].sort((a, b) => {
      if (a.stream === stale) return -1
      if (b.stream === stale) return 1
      if (b.consecutive_failures !== a.consecutive_failures) return b.consecutive_failures - a.consecutive_failures
      return lagOf(b) - lagOf(a)
    })
  }, [data, row.health?.stale_stream, row.id])

  if (isInitialLoading) return <p>{t("pipelineHealthPage.drawer.collection.loading")}</p>
  if (error && !data) {
    return (
      <Notice
        variant="warning"
        title={t("pipelineHealthPage.drawer.collection.loadError")}
        action={
          <Button variant="ghost" size="xs" onClick={() => void refetch()}>
            {t("common:actions.retry")}
          </Button>
        }
      >
        {error.message}
      </Notice>
    )
  }
  if (streams.length === 0) return <p>{t("pipelineHealthPage.drawer.collection.empty")}</p>

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-xs" data-testid="pipeline-streams">
        <caption className="sr-only">{t("pipelineHealthPage.drawer.collection.caption", { name: row.name })}</caption>
        <thead>
          <tr className="border-b border-border text-text-tertiary">
            <th scope="col" className="py-1 pr-3 font-medium">{t("pipelineHealthPage.drawer.collection.columns.stream")}</th>
            <th scope="col" className="py-1 pr-3 text-right font-medium">{t("pipelineHealthPage.drawer.collection.columns.lastSuccess")}</th>
            <th scope="col" className="py-1 pr-3 text-right font-medium">{t("pipelineHealthPage.drawer.collection.columns.dataLag")}</th>
            <th scope="col" className="py-1 text-right font-medium">{t("pipelineHealthPage.drawer.collection.columns.failures")}</th>
          </tr>
        </thead>
        <tbody>
          {streams.map((s) => {
            const isStale = s.stream === row.health?.stale_stream
            const dataLag = secondsSince(s.watermark_at)
            return (
              <tr key={s.stream} className="border-b border-border/60 align-top" data-testid={`pipeline-stream-${s.stream}`}>
                <td className="py-1.5 pr-3 text-text">
                  <span className="font-mono">{s.stream}</span>
                  {isStale && (
                    <Badge variant="danger" size="sm" className="ml-1.5">
                      {t("pipelineHealthPage.drawer.collection.stale")}
                    </Badge>
                  )}
                  {s.last_run_capped && (
                    <span className="ml-1.5 text-text-tertiary">{t("pipelineHealthPage.drawer.collection.capped")}</span>
                  )}
                  {s.last_error && (
                    <TruncatedText lines={2} text={s.last_error} className="mt-0.5 max-w-[40ch] text-danger-700" />
                  )}
                </td>
                <td className="py-1.5 pr-3 text-right tabular-nums">{text.ago(secondsSince(s.last_success_at))}</td>
                <td className="py-1.5 pr-3 text-right tabular-nums">
                  {dataLag == null ? (
                    <span className="text-text-tertiary">{t("pipelineHealthPage.values.notMeasurable")}</span>
                  ) : (
                    text.duration(dataLag)
                  )}
                </td>
                <td className={cn("py-1.5 text-right tabular-nums", s.consecutive_failures > 0 && "font-semibold text-danger-700")}>
                  {formatNumber(s.consecutive_failures)}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

// ── Drawer ────────────────────────────────────────────────────────────────────

export interface IntegrationHealthDrawerProps {
  row: IntegrationRow | null
  onClose: () => void
  /** Destinos com problema no ambiente; `null` = sem acesso/sem leitura. */
  destinationProblems: number | null
}

export const IntegrationHealthDrawer: React.FC<IntegrationHealthDrawerProps> = ({ row, onClose, destinationProblems }) => {
  const { t } = useTranslation("dashboard")
  const text = usePipelineText()
  const titleId = useId()

  if (!row) return null
  const first = firstDelayedStage(row, destinationProblems)
  const health = row.health

  const header = (
    <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
      <div className="min-w-0 space-y-1">
        <h2 id={titleId} className="text-lg font-semibold text-text">
          {row.name}
        </h2>
        <p className="text-xs text-text-tertiary">
          {[row.organizationName, row.platform].filter(Boolean).join(" · ")}
        </p>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <StatusBadge status={STATE_BADGE[row.state]} label={text.stateLabel(row.state)} />
          {row.reason && <span className="text-sm text-text">{text.reasonText(row.reason)}</span>}
        </div>
      </div>
      <Button
        variant="ghost"
        size="sm"
        onClick={onClose}
        aria-label={t("pipelineHealthPage.drawer.close")}
        leftIcon={<XIcon size={16} />}
      >
        {t("common:actions.close")}
      </Button>
    </div>
  )

  return (
    <Drawer open onClose={onClose} ariaLabelledBy={titleId} size="xl" header={header} data-testid="pipeline-health-drawer">
      <div className="flex-1 space-y-4 overflow-y-auto px-5 py-4">
        {!health && (
          <Notice variant="warning" title={t("pipelineHealthPage.drawer.noReadingTitle")}>
            {t("pipelineHealthPage.drawer.noReading")}
          </Notice>
        )}

        <div>
          <Stage
            stage="collection"
            index={1}
            title={t("pipelineHealthPage.drawer.stages.collection")}
            firstDelay={first === "collection"}
            hasProblem={row.state === "unhealthy" || row.state === "degraded"}
          >
            <CollectionStreams row={row} />
            <StageLink
              to={integrationTabLink(row.id, "pipeline-health")}
              label={t("pipelineHealthPage.drawer.openRecords.collection")}
              testId="pipeline-stage-link-collection"
            />
          </Stage>

          <Stage
            stage="normalization"
            index={2}
            title={t("pipelineHealthPage.drawer.stages.normalization")}
            firstDelay={first === "normalization"}
            hasProblem={(row.drift24h ?? 0) > 0}
          >
            {health ? (
              <>
                <p>{t("pipelineHealthPage.drawer.normalization.drift", { count: health.drift_count_24h })}</p>
                <p>
                  {health.mapped_field_ratio == null
                    ? t("pipelineHealthPage.drawer.normalization.coverageUnknown")
                    : t("pipelineHealthPage.drawer.normalization.coverage", {
                        value: formatPercent(health.mapped_field_ratio, 0),
                      })}
                </p>
              </>
            ) : (
              <p>{t("pipelineHealthPage.values.noReading")}</p>
            )}
            <StageLink
              to={driftLink(row.platform)}
              label={t("pipelineHealthPage.drawer.openRecords.normalization")}
              testId="pipeline-stage-link-normalization"
            />
          </Stage>

          <Stage
            stage="quarantine"
            index={3}
            title={t("pipelineHealthPage.drawer.stages.quarantine")}
            firstDelay={first === "quarantine"}
            hasProblem={(row.quarantine24h ?? 0) > 0}
          >
            <p>
              {health
                ? t("pipelineHealthPage.drawer.quarantine.count", { count: health.quarantine_count_24h })
                : t("pipelineHealthPage.values.noReading")}
            </p>
            <StageLink
              to={quarantineLink(row.id)}
              label={t("pipelineHealthPage.drawer.openRecords.quarantine")}
              testId="pipeline-stage-link-quarantine"
            />
          </Stage>

          <Stage
            stage="delivery"
            index={4}
            title={t("pipelineHealthPage.drawer.stages.delivery")}
            firstDelay={first === "delivery"}
            hasProblem={(destinationProblems ?? 0) > 0}
          >
            <p>
              {destinationProblems == null
                ? t("pipelineHealthPage.drawer.delivery.unknown")
                : destinationProblems > 0
                  ? t("pipelineHealthPage.drawer.delivery.problems", { count: destinationProblems })
                  : t("pipelineHealthPage.drawer.delivery.none")}
            </p>
            <p className="text-xs text-text-tertiary">{t("pipelineHealthPage.drawer.delivery.scopeNote")}</p>
            <StageLink
              to={integrationTabLink(row.id, "destinations")}
              label={t("pipelineHealthPage.drawer.openRecords.delivery")}
              testId="pipeline-stage-link-delivery"
            />
          </Stage>
        </div>

        <section aria-labelledby={`${titleId}-error`} className="rounded-md border border-border p-3">
          <h3 id={`${titleId}-error`} className="text-sm font-semibold text-text">
            {t("pipelineHealthPage.drawer.lastError.title")}
          </h3>
          {health?.last_error ? (
            <pre className="mt-2 max-h-48 overflow-auto whitespace-pre-wrap break-words font-mono text-xs text-text">
              {health.last_error}
            </pre>
          ) : (
            <p className="mt-1 text-sm text-text-secondary">
              {health ? t("pipelineHealthPage.drawer.lastError.none") : t("pipelineHealthPage.values.noReading")}
            </p>
          )}
        </section>

        <Link to={integrationTabLink(row.id, "pipeline-health")} className={linkClass}>
          {t("pipelineHealthPage.drawer.openFullHealth", { name: row.name })}
          <ArrowUpRightIcon size={14} aria-hidden="true" />
        </Link>
      </div>
    </Drawer>
  )
}

export default IntegrationHealthDrawer
