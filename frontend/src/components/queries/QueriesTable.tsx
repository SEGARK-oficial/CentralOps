"use client"

import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { CopyIcon, EditIcon, Trash2Icon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { DataTable, type DataTableSelection } from "@/components/ui/DataTable/DataTable"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import type { Client, PaginationConfig, Query, TableColumn } from "@/types"
import { getQueryFindingShapeLabel, getQuerySeverityLabel, getSpecKindLabel } from "./queryOptions"

export interface QueriesTableProps {
  /** Linhas da página corrente (já filtradas, ordenadas e paginadas). */
  queries: Query[]
  /** Carga inicial sem dado (skeleton). */
  loading?: boolean
  /** Atualização com as linhas na tela. */
  refreshing?: boolean
  /** `query.save`: mostra Editar/Duplicar/Excluir. */
  canSave: boolean
  /** Pode abrir `/schedules` (link na coluna Agendamentos). */
  canOpenSchedules: boolean
  clientsById: ReadonlyMap<number, Client>
  expandedId: number | null
  onToggleExpand: (queryId: number) => void
  selection?: DataTableSelection<Query, number>
  pagination?: PaginationConfig
  onPaginationChange?: (pagination: PaginationConfig) => void
  onEdit: (query: Query) => void
  onDuplicate: (query: Query) => void
  onDelete: (query: Query) => void
}

function Missing({ label }: { label: string }) {
  // Em tabela de comparação o "—" mantém o alinhamento; o leitor de tela ouve o estado.
  return (
    <span className="text-text-tertiary">
      <span aria-hidden="true">—</span>
      <span className="sr-only">{label}</span>
    </span>
  )
}

export const QueriesTable: React.FC<QueriesTableProps> = ({
  queries,
  loading = false,
  refreshing = false,
  canSave,
  canOpenSchedules,
  clientsById,
  expandedId,
  onToggleExpand,
  selection,
  pagination,
  onPaginationChange,
  onEdit,
  onDuplicate,
  onDelete,
}) => {
  const { t } = useTranslation("queries")

  const clientNames = (query: Query) =>
    (query.client_ids ?? []).map((id) => clientsById.get(id)?.name ?? t("queries:table.clientFallback", { id }))

  const renderSchedules = (query: Query) => {
    const count = query.schedule_count ?? 0
    if (count === 0) return <Missing label={t("queries:table.noSchedules")} />
    const label = t("queries:table.schedulesCount", { count })
    if (!canOpenSchedules) return <span>{label}</span>
    return (
      <Link
        to={`/schedules?query=${encodeURIComponent(query.id)}`}
        className="rounded text-primary-700 underline-offset-2 hover:underline focus-ring"
        aria-label={t("queries:table.schedulesLinkAriaLabel", { count, title: query.title })}
      >
        {label}
      </Link>
    )
  }

  const renderActions = (query: Query) => {
    if (!canSave) return null
    const linked = query.schedule_count ?? 0
    return (
      <div className="flex flex-wrap justify-end gap-1">
        <Button
          size="sm"
          variant="ghost"
          onClick={() => onEdit(query)}
          leftIcon={<EditIcon size={14} aria-hidden="true" />}
          aria-label={t("queries:table.editAriaLabel", { title: query.title })}
        >
          {t("queries:table.edit")}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          onClick={() => onDuplicate(query)}
          leftIcon={<CopyIcon size={14} aria-hidden="true" />}
          aria-label={t("queries:table.duplicateAriaLabel", { title: query.title })}
        >
          {t("queries:table.duplicate")}
        </Button>
        {linked > 0 ? (
          <Tooltip content={t("queries:table.deleteBlocked", { count: linked })}>
            {(trigger) => (
              <Button
                size="sm"
                variant="ghost"
                {...trigger}
                aria-disabled="true"
                className="cursor-not-allowed opacity-50"
                leftIcon={<Trash2Icon size={14} aria-hidden="true" />}
                aria-label={t("queries:table.deleteAriaLabel", { title: query.title })}
                data-testid={`delete-query-${query.id}`}
              >
                {t("queries:table.delete")}
              </Button>
            )}
          </Tooltip>
        ) : (
          <Button
            size="sm"
            variant="ghost"
            onClick={() => onDelete(query)}
            leftIcon={<Trash2Icon size={14} aria-hidden="true" />}
            aria-label={t("queries:table.deleteAriaLabel", { title: query.title })}
            data-testid={`delete-query-${query.id}`}
          >
            {t("queries:table.delete")}
          </Button>
        )}
      </div>
    )
  }

  const renderDetail = (query: Query) => {
    const names = clientNames(query)
    return (
      <div className="space-y-4 px-4 py-4 text-sm">
        <div>
          <h3 className="mb-1 text-xs font-semibold uppercase tracking-wider text-text-tertiary">{t("queries:table.detail.statement")}</h3>
          <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-surface p-3 font-mono text-xs text-text">
            {query.statement}
          </pre>
        </div>
        <dl className="grid gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
          {query.description ? (
            <div className="sm:col-span-2 lg:col-span-3">
              <dt className="text-xs text-text-tertiary">{t("queries:table.detail.description")}</dt>
              <dd className="text-text">{query.description}</dd>
            </div>
          ) : null}
          <div>
            <dt className="text-xs text-text-tertiary">{t("queries:table.detail.findingShape")}</dt>
            <dd className="text-text">{getQueryFindingShapeLabel(t, query.finding_shape)}</dd>
          </div>
          <div>
            <dt className="text-xs text-text-tertiary">{t("queries:table.detail.specKind")}</dt>
            <dd className="text-text">{getSpecKindLabel(t, query.spec_kind)}</dd>
          </div>
          <div>
            <dt className="text-xs text-text-tertiary">{t("queries:table.detail.id")}</dt>
            <dd className="font-mono tabular-nums text-text">{query.id}</dd>
          </div>
          <div className="sm:col-span-2 lg:col-span-3">
            <dt className="text-xs text-text-tertiary">{t("queries:shared.clientsLabel")}</dt>
            <dd className="text-text">{names.length ? names.join(", ") : t("queries:table.noDefaultClients")}</dd>
          </div>
        </dl>
      </div>
    )
  }

  const columns: TableColumn<Query>[] = [
    {
      key: "title",
      title: t("queries:table.columns.query"),
      dataIndex: "title",
      render: (_value, query) => (
        <div className="min-w-[14rem] max-w-[28rem] space-y-0.5">
          <TruncatedText text={query.title} className="font-medium text-text" />
          {query.description ? <TruncatedText text={query.description} lines={2} className="text-xs text-text-secondary" /> : null}
        </div>
      ),
    },
    {
      key: "severity",
      title: t("queries:table.columns.severity"),
      dataIndex: "severity_id",
      className: "whitespace-nowrap",
      render: (_value, query) => <span className="text-text">{getQuerySeverityLabel(t, query.severity_id)}</span>,
    },
    {
      key: "dialect",
      title: t("queries:table.columns.dialect"),
      dataIndex: "dialect",
      className: "whitespace-nowrap",
      render: (_value, query) =>
        query.dialect ? <span className="font-mono text-xs text-text">{query.dialect}</span> : <Missing label={t("queries:table.noDialect")} />,
    },
    {
      key: "clients",
      title: t("queries:table.columns.clients"),
      dataIndex: "client_ids",
      numeric: true,
      render: (_value, query) =>
        query.client_ids?.length ? query.client_ids.length : <Missing label={t("queries:table.noDefaultClients")} />,
    },
    {
      key: "schedules",
      title: t("queries:table.columns.schedules"),
      dataIndex: "schedule_count",
      className: "whitespace-nowrap",
      render: (_value, query) => renderSchedules(query),
    },
    ...(canSave
      ? [
          {
            key: "actions",
            title: <span className="sr-only">{t("queries:table.columns.actions")}</span>,
            dataIndex: "id",
            align: "right" as const,
            render: (_value: unknown, query: Query) => renderActions(query),
          },
        ]
      : []),
  ]

  return (
    <DataTable<Query, number>
      data={queries}
      columns={columns}
      rowKey="id"
      loading={loading}
      refreshing={refreshing}
      selection={selection}
      serverSide
      pagination={pagination}
      onPaginationChange={onPaginationChange}
      tableAriaLabel={t("queries:table.listAriaLabel")}
      tableClassName="min-w-[760px]"
      getRowTestId={(query) => `query-row-${query.id}`}
      expandableRow={{
        isExpanded: (query) => query.id === expandedId,
        onToggle: (query) => onToggleExpand(query.id),
        renderDetail,
        toggleLabel: (query) =>
          query.id === expandedId
            ? t("queries:table.collapseAriaLabel", { title: query.title })
            : t("queries:table.expandAriaLabel", { title: query.title }),
      }}
      renderMobileCard={(query) => (
        <article className="rounded-lg border border-border bg-surface p-4" aria-label={query.title}>
          <h3 className="font-medium text-text">{query.title}</h3>
          {query.description ? <p className="mt-1 line-clamp-2 text-sm text-text-secondary">{query.description}</p> : null}
          <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 text-xs">
            <div>
              <dt className="text-text-tertiary">{t("queries:table.columns.severity")}</dt>
              <dd className="text-text">{getQuerySeverityLabel(t, query.severity_id)}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("queries:table.columns.dialect")}</dt>
              <dd className="text-text">{query.dialect ?? t("queries:table.noDialect")}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("queries:table.columns.clients")}</dt>
              <dd className="tabular-nums text-text">{query.client_ids?.length || t("queries:table.noDefaultClients")}</dd>
            </div>
            <div>
              <dt className="text-text-tertiary">{t("queries:table.columns.schedules")}</dt>
              <dd className="text-text">{(query.schedule_count ?? 0) > 0 ? renderSchedules(query) : t("queries:table.noSchedules")}</dd>
            </div>
          </dl>
          <details className="mt-3 text-xs">
            <summary className="cursor-pointer rounded py-1 text-primary-700 focus-ring">{t("queries:table.showSql")}</summary>
            <pre className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-md border border-border bg-surface-tertiary p-2 font-mono text-text">
              {query.statement}
            </pre>
          </details>
          {canSave ? <div className="mt-3">{renderActions(query)}</div> : null}
        </article>
      )}
    />
  )
}

export default QueriesTable
