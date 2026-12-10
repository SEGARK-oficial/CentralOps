"use client"

import type React from "react"
import { useCallback, useEffect, useMemo, useState } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ArrowLeftIcon, CalendarIcon, DownloadIcon, EyeIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { Button } from "@/components/ui/Button/Button"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { StatusBadge } from "@/components/ui/StatusBadge/StatusBadge"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { numberParam, optionalStringParam, useUrlState } from "@/hooks/useUrlState"
import { runBulk, type BulkResult } from "@/lib/bulk"
import * as api from "@/services/api"
import type { PaginationConfig, ScheduleRunSummary, TableColumn } from "@/types"
import { RunDetailModal } from "./RunDetailModal"
import type { ScheduleRow } from "./SchedulesTable"
import { formatDuration, formatEvery, runResultCount, runStatusKind, runStatusLabel, scheduleHealth, scheduleHealthLabel, scheduleLookback } from "./scheduleFormat"

const PAGE_SIZES = [10, 20, 50, 100] as const

export interface ScheduleHistoryProps {
  scheduleId: number
  /** Linha já resolvida (nome da query e clientes). `null` enquanto carrega ou se não existir. */
  schedule: ScheduleRow | null
  scheduleLoading: boolean
  /** Falha ao carregar a lista de agendamentos (para o cabeçalho). */
  scheduleError: string | null
  isAdmin: boolean
  getClientName: (integrationId: number | null | undefined) => string | null
  /** Ações do cabeçalho (ex.: Executar agora, Editar) — vêm da página. */
  headerActions?: React.ReactNode
  /** Incrementado pela página para recarregar o histórico (ex.: depois de "Executar agora"). */
  refreshKey?: number
}

function RunStatus({ status }: { status: string }) {
  const { t } = useTranslation("schedules")
  const kind = runStatusKind(status)
  const variant = kind === "failed" ? "danger" : kind === "running" ? "warning" : kind === "cancelled" ? "outline" : "default"
  return (
    <Badge variant={variant} size="sm">
      {runStatusLabel(t, status)}
    </Badge>
  )
}

/** Histórico de UM agendamento em rota própria (`/schedules/:id`), paginado no servidor. */
export const ScheduleHistory: React.FC<ScheduleHistoryProps> = ({
  scheduleId,
  schedule,
  scheduleLoading,
  scheduleError,
  isAdmin,
  getClientName,
  headerActions,
  refreshKey = 0,
}) => {
  const { t } = useTranslation("schedules")
  const [url, setUrl] = useUrlState({
    page: numberParam(1, { min: 1, integer: true }),
    size: numberParam(20, { min: 1, max: 100, integer: true }),
    run: optionalStringParam({ history: "push" }),
  })
  const pageSize = (PAGE_SIZES as readonly number[]).includes(url.size) ? url.size : 20
  const offset = (url.page - 1) * pageSize

  const fetcher = useCallback(
    (signal: AbortSignal) => api.listScheduleRuns(scheduleId, { limit: pageSize, offset }, { signal }),
    [scheduleId, pageSize, offset],
  )
  const runs = useAsyncResource(fetcher, [fetcher])
  const { refetch } = runs
  useEffect(() => {
    if (refreshKey > 0) void refetch()
  }, [refreshKey, refetch])

  // Trocar de página/agendamento e a carga falhar não mostra as execuções
  // da página anterior como se fossem desta (`currentData`).
  const runsData = runs.currentData
  const items = useMemo(() => runsData?.items ?? [], [runsData])
  const total = runsData?.total ?? 0

  const isDownloadable = useCallback(
    (run: ScheduleRunSummary) => {
      const count = runResultCount(run)
      return count && count > 0 ? true : { selectable: false as const, reason: t("schedules:runs.noResultsToDownload") }
    },
    [t],
  )
  const getId = useCallback((run: ScheduleRunSummary) => run.id, [])
  const bulk = useBulkSelection<ScheduleRunSummary, number>({ visibleItems: items, getId, isSelectable: isDownloadable })
  // Guarda o search_id dos selecionados: a seleção sobrevive à troca de página.
  const [knownRuns, setKnownRuns] = useState(new Map<number, ScheduleRunSummary>())
  useEffect(() => {
    if (!items.length) return
    setKnownRuns((prev) => {
      const next = new Map(prev)
      for (const run of items) next.set(run.id, run)
      return next
    })
  }, [items])

  const [downloading, setDownloading] = useState(false)
  const [downloadResult, setDownloadResult] = useState<BulkResult<number> | null>(null)

  const runLabel = (id: number) => {
    const run = knownRuns.get(id)
    if (!run) return t("schedules:runs.runFallback", { id })
    return t("schedules:runs.runLabel", { client: getClientName(run.integration_id) ?? t("schedules:runs.clientUnknown"), id })
  }

  const downloadSelected = async (ids: number[]) => {
    setDownloading(true)
    try {
      const result = await runBulk(
        ids,
        async (id) => {
          const run = knownRuns.get(id)
          if (!run) throw new Error(t("schedules:runs.runNotLoaded"))
          await api.downloadStoredCSV(run.search_id)
        },
        // Um download por vez: o navegador barra vários `a.click()` simultâneos.
        { concurrency: 1 },
      )
      setDownloadResult(result)
      bulk.setSelection(result.failed.map((f) => f.id))
    } finally {
      setDownloading(false)
    }
  }

  const downloadOne = async (run: ScheduleRunSummary) => {
    setDownloadResult(null)
    await downloadSelected([run.id])
  }

  const columns: TableColumn<ScheduleRunSummary>[] = [
    {
      key: "when",
      title: t("schedules:runs.columns.when"),
      dataIndex: "created_at",
      className: "whitespace-nowrap",
      render: (_v, run) => <DateTime value={run.created_at} zone="none" />,
    },
    {
      key: "status",
      title: t("schedules:runs.columns.status"),
      dataIndex: "status",
      render: (_v, run) => (
        <div className="max-w-[18rem] space-y-1">
          <RunStatus status={run.status} />
          {run.error_message ? <p className="line-clamp-2 text-xs text-text-secondary">{run.error_message}</p> : null}
        </div>
      ),
    },
    {
      key: "client",
      title: t("schedules:runs.columns.client"),
      dataIndex: "integration_id",
      render: (_v, run) => getClientName(run.integration_id) ?? <span className="text-text-secondary">{t("schedules:runs.clientUnknown")}</span>,
    },
    {
      key: "period",
      title: t("schedules:runs.columns.period"),
      dataIndex: "from_ts",
      className: "whitespace-nowrap",
      render: (_v, run) => (
        <span className="text-text">
          <DateTime value={run.from_ts} zone="none" /> – <DateTime value={run.to_ts} zone="none" />
        </span>
      ),
    },
    {
      key: "results",
      title: t("schedules:runs.columns.results"),
      dataIndex: "result_count",
      numeric: true,
      render: (_v, run) => {
        const count = runResultCount(run)
        return count === null ? (
          <span className="text-text-tertiary">
            <span aria-hidden="true">—</span>
            <span className="sr-only">{t("schedules:runs.noReading")}</span>
          </span>
        ) : (
          count
        )
      },
    },
    {
      key: "actions",
      title: <span className="sr-only">{t("schedules:list.columns.actions")}</span>,
      dataIndex: "id",
      align: "right",
      render: (_v, run) => {
        const label = runLabel(run.id)
        const downloadable = isDownloadable(run) === true
        return (
          <div className="flex justify-end gap-1">
            <Button
              size="sm"
              variant="ghost"
              leftIcon={<EyeIcon size={14} aria-hidden="true" />}
              onClick={() => setUrl({ run: String(run.id) })}
              aria-label={t("schedules:runs.detailsAriaLabel", { run: label })}
            >
              {t("schedules:runs.details")}
            </Button>
            {downloadable ? (
              <Button
                size="sm"
                variant="ghost"
                leftIcon={<DownloadIcon size={14} aria-hidden="true" />}
                onClick={() => void downloadOne(run)}
                disabled={downloading}
                aria-label={t("schedules:runs.csvAriaLabel", { run: label })}
              >
                {t("schedules:runs.csv")}
              </Button>
            ) : (
              <Tooltip content={t("schedules:runs.noResultsToDownload")}>
                {(trigger) => (
                  <Button
                    size="sm"
                    variant="ghost"
                    {...trigger}
                    aria-disabled="true"
                    className="cursor-not-allowed opacity-50"
                    leftIcon={<DownloadIcon size={14} aria-hidden="true" />}
                    aria-label={t("schedules:runs.csvAriaLabel", { run: label })}
                  >
                    {t("schedules:runs.csv")}
                  </Button>
                )}
              </Tooltip>
            )}
          </div>
        )
      },
    },
  ]

  const pagination: PaginationConfig = { current: url.page, pageSize, total, showSizeChanger: true, showTotal: true }
  const runId = url.run ? Number(url.run) : null

  const title = schedule?.queryLabel ?? (scheduleLoading ? t("schedules:history.loadingTitle") : t("schedules:history.unknownTitle", { id: scheduleId }))

  return (
    <div className="space-y-5">
      <Link to="/schedules" className="inline-flex min-h-6 items-center gap-1 rounded text-sm text-primary-700 hover:underline focus-ring">
        <ArrowLeftIcon size={14} aria-hidden="true" />
        {t("schedules:history.back")}
      </Link>

      <PageHeader
        icon={<CalendarIcon size={24} aria-hidden="true" />}
        title={title}
        description={schedule ? `${schedule.clientNames.join(", ")} · ${formatEvery(t, schedule.interval_value, schedule.interval_unit)}` : undefined}
        actions={headerActions}
      />

      {scheduleError && !schedule && (
        <Notice variant="warning" title={t("schedules:history.scheduleUnavailable")}>
          {scheduleError}
        </Notice>
      )}
      {!scheduleLoading && !scheduleError && !schedule && (
        <Notice variant="warning" title={t("schedules:history.notFoundTitle")}>
          {t("schedules:history.notFoundBody")}
        </Notice>
      )}

      {schedule && (
        <section aria-labelledby="schedule-summary-heading" className="rounded-lg border border-border bg-surface p-4">
          <h2 id="schedule-summary-heading" className="sr-only">
            {t("schedules:history.summaryHeading")}
          </h2>
          <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:list.columns.health")}</dt>
              <dd className="mt-1">
                <StatusBadge status={scheduleHealth(schedule)} label={scheduleHealthLabel(t, schedule)} />
              </dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:list.columns.lastRun")}</dt>
              <dd className="mt-1 text-sm text-text">
                {schedule.last_run_at ? <DateTime value={schedule.last_run_at} zone="inline" /> : t("schedules:list.neverRun")}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:list.columns.nextRun")}</dt>
              <dd className="mt-1 text-sm text-text">
                {schedule.paused ? t("schedules:list.pausedNoNextRun") : <DateTime value={schedule.next_run} zone="inline" />}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:detail.lookback")}</dt>
              <dd className="mt-1 text-sm text-text">
                {formatDuration(t, scheduleLookback(schedule).value, scheduleLookback(schedule).unit)}
              </dd>
            </div>
            {schedule.last_error && (schedule.status === "degraded" || schedule.status === "failing") ? (
              <div className="sm:col-span-2 lg:col-span-4">
                <dt className="text-xs text-text-tertiary">{t("schedules:detail.lastError")}</dt>
                <dd className="mt-1 whitespace-pre-wrap break-words text-sm text-text">{schedule.last_error}</dd>
              </div>
            ) : null}
          </dl>
        </section>
      )}

      <section aria-labelledby="schedule-runs-heading" className="space-y-3">
        <h2 id="schedule-runs-heading" className="text-base font-semibold text-text">
          {t("schedules:runs.heading")}
        </h2>

        {!isAdmin && <p className="text-sm text-text-secondary">{t("schedules:runs.visibilityNote")}</p>}

        {runs.error && runsData && (
          <Notice
            variant="warning"
            title={t("schedules:runs.refreshFailed")}
            action={
              <Button variant="outline" size="sm" onClick={() => void refetch()}>
                {t("schedules:feedback.retry")}
              </Button>
            }
          >
            {runs.error.message}
          </Notice>
        )}

        {downloadResult && (
          <BulkResultNotice
            result={downloadResult}
            getItemLabel={runLabel}
            title={downloadResult.failed.length === 0 ? t("schedules:runs.downloaded", { count: downloadResult.succeeded.length }) : undefined}
            onRetryFailed={() => void downloadSelected(downloadResult.failed.map((f) => f.id))}
            retrying={downloading}
            onDismiss={() => setDownloadResult(null)}
          />
        )}

        <BulkActionBar
          count={bulk.selected.size}
          onClear={bulk.clearSelection}
          selectionLabel={t("schedules:runs.selected", { count: bulk.selected.size })}
          outOfScopeCount={bulk.outOfScopeCount}
          actions={[
            {
              key: "csv",
              label: t("schedules:runs.downloadSelected", { count: bulk.selected.size }),
              icon: <DownloadIcon size={14} aria-hidden="true" />,
              onClick: () => {
                setDownloadResult(null)
                void downloadSelected([...bulk.selected])
              },
              loading: downloading,
            },
          ]}
        />

        {runs.error && !runsData ? (
          <ErrorState title={t("schedules:runs.loadError")} message={runs.error.message} onRetry={() => void refetch()} headingLevel={3} />
        ) : runsData && total === 0 ? (
          <EmptyState
            title={t("schedules:runs.emptyTitle")}
            description={isAdmin ? t("schedules:runs.emptyAdmin") : t("schedules:runs.emptyRestricted")}
            headingLevel={3}
          />
        ) : (
          <DataTable<ScheduleRunSummary, number>
            data={items}
            columns={columns}
            rowKey="id"
            loading={runs.isInitialLoading}
            refreshing={runs.isRefreshing}
            serverSide
            pagination={pagination}
            onPaginationChange={(next) => setUrl({ page: next.current, size: next.pageSize })}
            selection={{
              ...bulk.tableSelection,
              isSelectable: isDownloadable,
              getRowLabel: (run) => runLabel(run.id),
              headerLabel: t("schedules:runs.selectPage"),
            }}
            tableAriaLabel={t("schedules:runs.tableAriaLabel")}
            tableClassName="min-w-[900px]"
            getRowTestId={(run) => `run-row-${run.id}`}
            renderMobileCard={(run) => (
              <article className="rounded-lg border border-border bg-surface p-4" aria-label={runLabel(run.id)}>
                <div className="flex items-start justify-between gap-2">
                  <span className="text-sm text-text">
                    <DateTime value={run.created_at} zone="none" />
                  </span>
                  <RunStatus status={run.status} />
                </div>
                <dl className="mt-2 grid grid-cols-2 gap-x-4 gap-y-1 text-xs">
                  <div>
                    <dt className="text-text-tertiary">{t("schedules:runs.columns.client")}</dt>
                    <dd className="text-text">{getClientName(run.integration_id) ?? t("schedules:runs.clientUnknown")}</dd>
                  </div>
                  <div>
                    <dt className="text-text-tertiary">{t("schedules:runs.columns.results")}</dt>
                    <dd className="tabular-nums text-text">{runResultCount(run) ?? t("schedules:runs.noReading")}</dd>
                  </div>
                </dl>
                {run.error_message ? <p className="mt-2 text-xs text-text-secondary">{run.error_message}</p> : null}
                <div className="mt-3">
                  <Button size="sm" variant="ghost" onClick={() => setUrl({ run: String(run.id) })} aria-label={t("schedules:runs.detailsAriaLabel", { run: runLabel(run.id) })}>
                    {t("schedules:runs.details")}
                  </Button>
                </div>
              </article>
            )}
          />
        )}
      </section>

      <RunDetailModal scheduleId={scheduleId} runId={runId} getClientName={getClientName} onClose={() => setUrl({ run: null })} />
    </div>
  )
}

export default ScheduleHistory
