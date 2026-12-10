"use client"

import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { HistoryIcon, PauseIcon, PencilIcon, PlayIcon, RotateCwIcon, Trash2Icon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { DataTable, type DataTableSelection } from "@/components/ui/DataTable/DataTable"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { StatusBadge } from "@/components/ui/StatusBadge/StatusBadge"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import type { PaginationConfig, Schedule, TableColumn } from "@/types"
import { formatDuration, formatEvery, scheduleHealth, scheduleHealthLabel, scheduleLookback } from "./scheduleFormat"

/** Linha já resolvida pela página (nomes de query e clientes). */
export interface ScheduleRow extends Schedule {
  queryLabel: string
  clientNames: string[]
  /** "Query · clientes · a cada 6 horas" — nome único da linha para ações e leitores de tela. */
  targetLabel: string
}

export interface SchedulesTableProps {
  rows: ScheduleRow[]
  loading?: boolean
  refreshing?: boolean
  canManage: boolean
  /** Ação em andamento por linha (desabilita os botões daquela linha). */
  busyId?: number | null
  expandedId: number | null
  onToggleExpand: (id: number) => void
  selection?: DataTableSelection<ScheduleRow, number>
  pagination?: PaginationConfig
  onPaginationChange?: (pagination: PaginationConfig) => void
  onEdit: (row: ScheduleRow) => void
  onTogglePause: (row: ScheduleRow) => void
  onRunNow: (row: ScheduleRow) => void
  onDelete: (row: ScheduleRow) => void
}

const MAX_CLIENT_NAMES = 2

function ClientsSummary({ names }: { names: string[] }) {
  const { t } = useTranslation("schedules")
  if (names.length <= MAX_CLIENT_NAMES) return <>{names.join(", ")}</>
  const shown = names.slice(0, MAX_CLIENT_NAMES).join(", ")
  return <>{t("schedules:describe.clientsMore", { names: shown, count: names.length - MAX_CLIENT_NAMES })}</>
}

export const SchedulesTable: React.FC<SchedulesTableProps> = ({
  rows,
  loading = false,
  refreshing = false,
  canManage,
  busyId = null,
  expandedId,
  onToggleExpand,
  selection,
  pagination,
  onPaginationChange,
  onEdit,
  onTogglePause,
  onRunNow,
  onDelete,
}) => {
  const { t } = useTranslation("schedules")

  const renderNextRun = (row: ScheduleRow) =>
    row.paused ? (
      <span className="text-text-secondary">{t("schedules:list.pausedNoNextRun")}</span>
    ) : (
      <DateTime value={row.next_run} zone="none" />
    )

  const renderLastRun = (row: ScheduleRow) =>
    row.last_run_at ? <DateTime value={row.last_run_at} zone="none" /> : <span className="text-text-secondary">{t("schedules:list.neverRun")}</span>

  const renderHealth = (row: ScheduleRow) => (
    <div className="max-w-[16rem] space-y-1">
      <StatusBadge status={scheduleHealth(row)} label={scheduleHealthLabel(t, row)} />
      {row.last_error && (row.status === "degraded" || row.status === "failing") ? (
        <TruncatedText text={row.last_error} className="text-xs text-text-secondary" data-testid={`schedule-last-error-${row.id}`} />
      ) : null}
    </div>
  )

  const renderActions = (row: ScheduleRow) => {
    const busy = busyId === row.id
    return (
      <div className="flex flex-wrap justify-end gap-1">
        {canManage && (
          <Button
            size="sm"
            variant="ghost"
            leftIcon={<PencilIcon size={14} aria-hidden="true" />}
            onClick={() => onEdit(row)}
            disabled={busy}
            aria-label={t("schedules:actions.editAriaLabel", { target: row.targetLabel })}
          >
            {t("schedules:actions.edit")}
          </Button>
        )}
        <Button
          asChild
          size="sm"
          variant="ghost"
          leftIcon={<HistoryIcon size={14} aria-hidden="true" />}
        >
          <Link to={`/schedules/${row.id}`} aria-label={t("schedules:actions.historyAriaLabel", { target: row.targetLabel })}>
            {t("schedules:actions.history")}
          </Link>
        </Button>
        {canManage && (
          <>
            <Button
              size="sm"
              variant="ghost"
              leftIcon={row.paused ? <PlayIcon size={14} aria-hidden="true" /> : <PauseIcon size={14} aria-hidden="true" />}
              onClick={() => onTogglePause(row)}
              disabled={busy}
              aria-label={
                row.paused
                  ? t("schedules:actions.resumeAriaLabel", { target: row.targetLabel })
                  : t("schedules:actions.pauseAriaLabel", { target: row.targetLabel })
              }
            >
              {row.paused ? t("schedules:actions.resume") : t("schedules:actions.pause")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              leftIcon={<RotateCwIcon size={14} aria-hidden="true" />}
              onClick={() => onRunNow(row)}
              disabled={busy}
              loading={busy}
              aria-label={t("schedules:actions.runNowAriaLabel", { target: row.targetLabel })}
            >
              {t("schedules:actions.runNow")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              leftIcon={<Trash2Icon size={14} aria-hidden="true" />}
              onClick={() => onDelete(row)}
              disabled={busy}
              aria-label={t("schedules:actions.deleteAriaLabel", { target: row.targetLabel })}
            >
              {t("schedules:actions.delete")}
            </Button>
          </>
        )}
      </div>
    )
  }

  const renderDetail = (row: ScheduleRow) => {
    const lookback = scheduleLookback(row)
    return (
      <div className="space-y-3 px-4 py-4 text-sm">
        {row.last_error ? (
          <div>
            <h3 className="text-xs font-semibold uppercase tracking-wider text-text-tertiary">{t("schedules:detail.lastError")}</h3>
            <p className="mt-1 whitespace-pre-wrap break-words text-text">{row.last_error}</p>
            {row.last_error_at ? (
              <p className="mt-1 text-xs text-text-secondary">
                <DateTime value={row.last_error_at} zone="inline" />
              </p>
            ) : null}
          </div>
        ) : null}
        <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-4">
          <div className="sm:col-span-2 lg:col-span-4">
            <dt className="text-xs text-text-tertiary">{t("schedules:list.columns.clients")}</dt>
            <dd className="text-text">{row.clientNames.join(", ")}</dd>
          </div>
          <div>
            <dt className="text-xs text-text-tertiary">{t("schedules:detail.lookback")}</dt>
            <dd className="text-text">{formatDuration(t, lookback.value, lookback.unit)}</dd>
          </div>
          <div>
            <dt className="text-xs text-text-tertiary">{t("schedules:detail.consecutiveFailures")}</dt>
            <dd className="tabular-nums text-text">{row.consecutive_failures ?? 0}</dd>
          </div>
          {row.paused && row.paused_at ? (
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:detail.pausedAt")}</dt>
              <dd className="text-text">
                <DateTime value={row.paused_at} zone="inline" />
              </dd>
            </div>
          ) : null}
          <div>
            <dt className="text-xs text-text-tertiary">{t("schedules:detail.id")}</dt>
            <dd className="font-mono tabular-nums text-text">{row.id}</dd>
          </div>
        </dl>
      </div>
    )
  }

  const columns: TableColumn<ScheduleRow>[] = [
    {
      key: "query",
      title: t("schedules:list.columns.schedule"),
      dataIndex: "queryLabel",
      render: (_v, row) => (
        <div className="min-w-[12rem] max-w-[22rem] space-y-0.5">
          <TruncatedText text={row.queryLabel} className="font-medium text-text" />
          <p className="text-xs text-text-secondary">
            <ClientsSummary names={row.clientNames} />
          </p>
        </div>
      ),
    },
    {
      key: "recurrence",
      title: t("schedules:list.columns.recurrence"),
      dataIndex: "interval_value",
      className: "whitespace-nowrap",
      render: (_v, row) => {
        const lookback = scheduleLookback(row)
        return (
          <div>
            <div className="text-text">{formatEvery(t, row.interval_value, row.interval_unit)}</div>
            <div className="text-xs text-text-secondary">{t("schedules:list.windowOf", { duration: formatDuration(t, lookback.value, lookback.unit) })}</div>
          </div>
        )
      },
    },
    {
      key: "last_run",
      title: t("schedules:list.columns.lastRun"),
      dataIndex: "last_run_at",
      className: "whitespace-nowrap",
      render: (_v, row) => renderLastRun(row),
    },
    {
      key: "next_run",
      title: t("schedules:list.columns.nextRun"),
      dataIndex: "next_run",
      className: "whitespace-nowrap",
      render: (_v, row) => renderNextRun(row),
    },
    {
      key: "health",
      title: t("schedules:list.columns.health"),
      dataIndex: "status",
      render: (_v, row) => renderHealth(row),
    },
    {
      key: "notify",
      title: t("schedules:list.columns.notification"),
      dataIndex: "notify_on_results",
      className: "whitespace-nowrap",
      render: (_v, row) => <span className="text-text">{row.notify_on_results ? t("schedules:list.notifyOn") : t("schedules:list.notifyOff")}</span>,
    },
    {
      key: "actions",
      title: <span className="sr-only">{t("schedules:list.columns.actions")}</span>,
      dataIndex: "id",
      align: "right",
      render: (_v, row) => renderActions(row),
    },
  ]

  return (
    <DataTable<ScheduleRow, number>
      data={rows}
      columns={columns}
      rowKey="id"
      loading={loading}
      refreshing={refreshing}
      selection={selection}
      serverSide
      pagination={pagination}
      onPaginationChange={onPaginationChange}
      tableAriaLabel={t("schedules:list.tableAriaLabel")}
      tableClassName="min-w-[1080px]"
      getRowTestId={(row) => `schedule-row-${row.id}`}
      expandableRow={{
        isExpanded: (row) => row.id === expandedId,
        onToggle: (row) => onToggleExpand(row.id),
        renderDetail,
        toggleLabel: (row) =>
          row.id === expandedId
            ? t("schedules:list.collapseAriaLabel", { target: row.targetLabel })
            : t("schedules:list.expandAriaLabel", { target: row.targetLabel }),
      }}
      renderMobileCard={(row) => (
        <article className="rounded-lg border border-border bg-surface p-4" aria-label={row.targetLabel}>
          <div className="flex items-start justify-between gap-2">
            <h3 className="min-w-0 font-medium text-text">{row.queryLabel}</h3>
            <StatusBadge status={scheduleHealth(row)} label={scheduleHealthLabel(t, row)} />
          </div>
          <p className="mt-0.5 text-xs text-text-secondary">{row.clientNames.join(", ")}</p>
          <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
            <div>
              <dt className="text-text-tertiary">{t("schedules:list.columns.recurrence")}</dt>
              <dd className="text-text">{formatEvery(t, row.interval_value, row.interval_unit)}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("schedules:detail.lookback")}</dt>
              <dd className="text-text">{formatDuration(t, scheduleLookback(row).value, scheduleLookback(row).unit)}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("schedules:list.columns.lastRun")}</dt>
              <dd className="text-text">{renderLastRun(row)}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("schedules:list.columns.nextRun")}</dt>
              <dd className="text-text">{renderNextRun(row)}</dd>
            </div>
            <div className="col-span-2">
              <dt className="text-text-tertiary">{t("schedules:list.columns.notification")}</dt>
              <dd className="text-text">{row.notify_on_results ? t("schedules:list.notifyOn") : t("schedules:list.notifyOff")}</dd>
            </div>
            {row.last_error && (row.status === "degraded" || row.status === "failing") ? (
              <div className="col-span-2">
                <dt className="text-text-tertiary">{t("schedules:detail.lastError")}</dt>
                <dd className="whitespace-pre-wrap break-words text-text">{row.last_error}</dd>
              </div>
            ) : null}
          </dl>
          <div className="mt-3">{renderActions(row)}</div>
        </article>
      )}
    />
  )
}

export default SchedulesTable
