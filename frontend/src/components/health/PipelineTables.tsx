/**
 * Tabelas da Saúde do pipeline: "Exigem atenção" (integrações + destinos com
 * problema, por severidade), "Todas as integrações" (densa, ordenável) e
 * "Destinos". Saudável é neutro; matiz só no que pede ação.
 */
import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { DataTable, type DataTableSelection } from "@/components/ui/DataTable/DataTable"
import { StatusBadge } from "@/components/ui/StatusBadge/StatusBadge"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import { HelpTooltip } from "@/components/ui/HelpTooltip"
import { formatNumber } from "@/lib/intl"
import type { TableColumn } from "@/types"
import {
  DESTINATION_BADGE,
  STATE_BADGE,
  driftLink,
  quarantineLink,
  type AttentionRow,
  type DestinationRow,
  type IntegrationRow,
} from "./pipelineHealthModel"
import { usePipelineText, type PipelineText } from "./pipelineHealthText"

const linkClass =
  "rounded-sm text-primary-700 underline-offset-2 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-500"

const NotApplicable: React.FC = () => {
  const { t } = useTranslation("dashboard")
  return (
    <>
      <span aria-hidden="true" className="text-text-tertiary">
        —
      </span>
      <span className="sr-only">{t("pipelineHealthPage.values.notApplicable")}</span>
    </>
  )
}

// ── Células ───────────────────────────────────────────────────────────────────

const IntegrationNameCell: React.FC<{ row: IntegrationRow; onOpen: (row: IntegrationRow) => void }> = ({ row, onOpen }) => {
  const { t } = useTranslation("dashboard")
  return (
    <div className="min-w-0">
      <button
        type="button"
        onClick={() => onOpen(row)}
        aria-label={t("pipelineHealthPage.links.openStages", { name: row.name })}
        aria-haspopup="dialog"
        data-testid={`pipeline-open-${row.id}`}
        className={`${linkClass} block max-w-full text-left font-medium`}
      >
        <TruncatedText text={row.name} interactive={false} className="max-w-[28ch]" />
      </button>
      {row.organizationName && (
        <span className="block text-xs text-text-tertiary">
          <TruncatedText text={row.organizationName} className="max-w-[28ch]" />
        </span>
      )}
    </div>
  )
}

const DestinationNameCell: React.FC<{ row: DestinationRow; canOpen: boolean; organizationLabel: string }> = ({
  row,
  canOpen,
  organizationLabel,
}) => (
  <div className="min-w-0">
    {canOpen ? (
      <Link to={`/destinations/${encodeURIComponent(row.id)}`} className={`${linkClass} block font-medium`}>
        <TruncatedText text={row.name} interactive={false} className="max-w-[28ch]" />
      </Link>
    ) : (
      <TruncatedText text={row.name} className="max-w-[28ch] font-medium text-text" />
    )}
    <span className="block text-xs text-text-tertiary">
      {row.destinationKind} · {organizationLabel}
    </span>
  </div>
)

const CountLink: React.FC<{ value: number | null; to: string; ariaLabel: string; testId: string }> = ({
  value,
  to,
  ariaLabel,
  testId,
}) => {
  const { t } = useTranslation("dashboard")
  if (value == null) {
    return <span className="text-xs text-text-tertiary">{t("pipelineHealthPage.values.noReading")}</span>
  }
  if (value === 0) return <span className="text-text-tertiary">0</span>
  return (
    <Link to={to} aria-label={ariaLabel} className={linkClass} data-testid={testId}>
      {formatNumber(value)}
    </Link>
  )
}

function lagCell(seconds: number | null, text: PipelineText, notMeasurable: string): React.ReactNode {
  if (seconds == null) return <span className="text-xs text-text-tertiary">{notMeasurable}</span>
  return text.duration(seconds)
}

const ColumnTitle: React.FC<{ label: string; help: string }> = ({ label, help }) => (
  <span className="inline-flex items-center gap-1">
    {label}
    <HelpTooltip label={label} description={help} />
  </span>
)

// ── Exigem atenção ────────────────────────────────────────────────────────────

export interface AttentionTableProps {
  rows: AttentionRow[]
  selection: DataTableSelection<AttentionRow, string>
  onOpen: (row: IntegrationRow) => void
  refreshing?: boolean
  canOpenDestination: boolean
  organizationLabel: (row: DestinationRow) => string
}

export const AttentionTable: React.FC<AttentionTableProps> = ({
  rows,
  selection,
  onOpen,
  refreshing,
  canOpenDestination,
  organizationLabel,
}) => {
  const { t } = useTranslation("dashboard")
  const text = usePipelineText()
  const notMeasurable = t("pipelineHealthPage.values.notMeasurable")

  const columns: TableColumn<AttentionRow>[] = [
    {
      key: "status",
      title: t("pipelineHealthPage.columns.status"),
      dataIndex: "stateRank",
      render: (_v, row) =>
        row.kind === "integration" ? (
          <StatusBadge status={STATE_BADGE[row.state]} label={text.stateLabel(row.state)} />
        ) : (
          <StatusBadge status={DESTINATION_BADGE[row.state]} label={text.destinationStateLabel(row.state)} />
        ),
    },
    {
      key: "item",
      title: t("pipelineHealthPage.columns.item"),
      dataIndex: "name",
      render: (_v, row) =>
        row.kind === "integration" ? (
          <IntegrationNameCell row={row} onOpen={onOpen} />
        ) : (
          <DestinationNameCell row={row} canOpen={canOpenDestination} organizationLabel={organizationLabel(row)} />
        ),
    },
    {
      key: "reason",
      title: t("pipelineHealthPage.columns.reason"),
      dataIndex: "reason",
      render: (_v, row) => (
        <TruncatedText
          lines={2}
          className="max-w-[48ch] text-sm text-text"
          text={row.kind === "integration" ? text.reasonText(row.reason) : text.destinationReasonText(row)}
          data-testid={`pipeline-reason-${row.key}`}
        />
      ),
    },
    {
      key: "lastCollection",
      title: (
        <ColumnTitle
          label={t("pipelineHealthPage.columns.lastCollection")}
          help={t("pipelineHealthPage.columnHelp.lastCollection")}
        />
      ),
      dataIndex: "lastCollectionSeconds",
      numeric: true,
      render: (_v, row) =>
        row.kind === "integration" ? (row.health ? text.ago(row.lastCollectionSeconds) : <NotApplicable />) : <NotApplicable />,
    },
    {
      key: "dataLag",
      title: (
        <ColumnTitle label={t("pipelineHealthPage.columns.dataLag")} help={t("pipelineHealthPage.columnHelp.dataLag")} />
      ),
      dataIndex: "dataLagSeconds",
      numeric: true,
      render: (_v, row) =>
        row.kind === "integration" && row.health ? lagCell(row.dataLagSeconds, text, notMeasurable) : <NotApplicable />,
    },
    {
      key: "quarantine",
      title: t("pipelineHealthPage.columns.quarantine24h"),
      dataIndex: "quarantine24h",
      numeric: true,
      render: (_v, row) =>
        row.kind === "integration" ? (
          <CountLink
            value={row.quarantine24h}
            to={quarantineLink(row.id)}
            ariaLabel={t("pipelineHealthPage.links.quarantine", { count: row.quarantine24h ?? 0, name: row.name })}
            testId={`pipeline-quarantine-link-${row.id}`}
          />
        ) : (
          <NotApplicable />
        ),
    },
    {
      key: "drift",
      title: t("pipelineHealthPage.columns.drift24h"),
      dataIndex: "drift24h",
      numeric: true,
      render: (_v, row) =>
        row.kind === "integration" ? (
          <CountLink
            value={row.drift24h}
            to={driftLink(row.platform)}
            ariaLabel={t("pipelineHealthPage.links.drift", { count: row.drift24h ?? 0, name: row.name })}
            testId={`pipeline-drift-link-${row.id}`}
          />
        ) : (
          <NotApplicable />
        ),
    },
  ]

  return (
    <DataTable<AttentionRow, string>
      data={rows}
      columns={columns}
      rowKey="key"
      selection={selection}
      refreshing={refreshing}
      data-testid="pipeline-attention-table"
      getRowTestId={(row) => `pipeline-attention-row-${row.key}`}
    />
  )
}

// ── Todas as integrações ──────────────────────────────────────────────────────

export interface IntegrationsTableProps {
  rows: IntegrationRow[]
  selection: DataTableSelection<IntegrationRow, string>
  onOpen: (row: IntegrationRow) => void
  refreshing?: boolean
  emptyMessage: string
}

export const IntegrationsTable: React.FC<IntegrationsTableProps> = ({ rows, selection, onOpen, refreshing, emptyMessage }) => {
  const { t } = useTranslation("dashboard")
  const text = usePipelineText()
  const notMeasurable = t("pipelineHealthPage.values.notMeasurable")

  const columns: TableColumn<IntegrationRow>[] = [
    {
      key: "status",
      title: t("pipelineHealthPage.columns.status"),
      dataIndex: "stateRank",
      sortable: true,
      render: (_v, row) => <StatusBadge status={STATE_BADGE[row.state]} label={text.stateLabel(row.state)} />,
    },
    {
      key: "name",
      title: t("pipelineHealthPage.columns.integration"),
      dataIndex: "name",
      sortable: true,
      render: (_v, row) => <IntegrationNameCell row={row} onOpen={onOpen} />,
    },
    {
      key: "throughput",
      title: t("pipelineHealthPage.columns.throughput"),
      dataIndex: "eventsPerMinute",
      numeric: true,
      sortable: true,
      render: (_v, row) =>
        row.health ? (
          row.eventsPerMinute == null ? (
            <span className="text-xs text-text-tertiary">{text.eventsPerMinute(null)}</span>
          ) : (
            text.eventsPerMinute(row.eventsPerMinute)
          )
        ) : (
          <NotApplicable />
        ),
    },
    {
      // Coluna ordenável: o título vira botão, então a ajuda não pode morar
      // nele (botão dentro de botão) — fica ao lado do h2 da seção.
      key: "lastCollection",
      title: t("pipelineHealthPage.columns.lastCollection"),
      dataIndex: "lastCollectionSeconds",
      numeric: true,
      sortable: true,
      render: (_v, row) => (row.health ? text.ago(row.lastCollectionSeconds) : <NotApplicable />),
    },
    {
      key: "dataLag",
      title: t("pipelineHealthPage.columns.dataLag"),
      dataIndex: "dataLagSeconds",
      numeric: true,
      sortable: true,
      render: (_v, row) => (row.health ? lagCell(row.dataLagSeconds, text, notMeasurable) : <NotApplicable />),
    },
    {
      key: "quarantine",
      title: t("pipelineHealthPage.columns.quarantine24h"),
      dataIndex: "quarantine24h",
      numeric: true,
      sortable: true,
      render: (_v, row) => (
        <CountLink
          value={row.quarantine24h}
          to={quarantineLink(row.id)}
          ariaLabel={t("pipelineHealthPage.links.quarantine", { count: row.quarantine24h ?? 0, name: row.name })}
          testId={`pipeline-all-quarantine-link-${row.id}`}
        />
      ),
    },
    {
      key: "drift",
      title: t("pipelineHealthPage.columns.drift24h"),
      dataIndex: "drift24h",
      numeric: true,
      sortable: true,
      render: (_v, row) => (
        <CountLink
          value={row.drift24h}
          to={driftLink(row.platform)}
          ariaLabel={t("pipelineHealthPage.links.drift", { count: row.drift24h ?? 0, name: row.name })}
          testId={`pipeline-all-drift-link-${row.id}`}
        />
      ),
    },
  ]

  return (
    <DataTable<IntegrationRow, string>
      data={rows}
      columns={columns}
      rowKey="key"
      selection={selection}
      refreshing={refreshing}
      emptyMessage={emptyMessage}
      data-testid="pipeline-integrations-table"
      getRowTestId={(row) => `pipeline-row-${row.id}`}
    />
  )
}

// ── Destinos ──────────────────────────────────────────────────────────────────

export interface DestinationsTableProps {
  rows: DestinationRow[]
  refreshing?: boolean
  canOpenDestination: boolean
  organizationLabel: (row: DestinationRow) => string
  emptyMessage: string
}

export const DestinationsTable: React.FC<DestinationsTableProps> = ({
  rows,
  refreshing,
  canOpenDestination,
  organizationLabel,
  emptyMessage,
}) => {
  const { t } = useTranslation("dashboard")
  const text = usePipelineText()

  const columns: TableColumn<DestinationRow>[] = [
    {
      key: "status",
      title: t("pipelineHealthPage.columns.status"),
      dataIndex: "stateRank",
      sortable: true,
      render: (_v, row) => (
        <StatusBadge status={DESTINATION_BADGE[row.state]} label={text.destinationStateLabel(row.state)} />
      ),
    },
    {
      key: "name",
      title: t("pipelineHealthPage.columns.destination"),
      dataIndex: "name",
      sortable: true,
      render: (_v, row) => (
        <DestinationNameCell row={row} canOpen={canOpenDestination} organizationLabel={organizationLabel(row)} />
      ),
    },
    {
      key: "reason",
      title: t("pipelineHealthPage.columns.reason"),
      dataIndex: "problem",
      render: (_v, row) => {
        const reason = text.destinationReasonText(row)
        return reason ? <TruncatedText lines={2} text={reason} className="max-w-[40ch] text-sm" /> : <NotApplicable />
      },
    },
    {
      key: "throughput",
      title: t("pipelineHealthPage.columns.throughput"),
      dataIndex: "eventsPerMinute",
      numeric: true,
      sortable: true,
      render: (_v, row) =>
        row.eventsPerMinute == null ? (
          <span className="text-xs text-text-tertiary">{text.eventsPerMinute(null)}</span>
        ) : (
          text.eventsPerMinute(row.eventsPerMinute)
        ),
    },
    {
      key: "dlq",
      title: t("pipelineHealthPage.columns.dlq24h"),
      dataIndex: "dlq24h",
      numeric: true,
      sortable: true,
      render: (_v, row) => (row.dlq24h > 0 ? formatNumber(row.dlq24h) : <span className="text-text-tertiary">0</span>),
    },
    {
      key: "breaker",
      title: t("pipelineHealthPage.columns.breaker"),
      dataIndex: "breaker",
      render: (_v, row) =>
        row.breaker ? (
          <span className={row.breaker === "open" ? "font-medium text-danger-700" : "text-text-secondary"}>
            {t(`pipelineHealthPage.breaker.${row.breaker === "half_open" ? "halfOpen" : row.breaker}`, {
              defaultValue: row.breaker,
            })}
          </span>
        ) : (
          <NotApplicable />
        ),
    },
  ]

  return (
    <DataTable<DestinationRow, string>
      data={rows}
      columns={columns}
      rowKey="key"
      refreshing={refreshing}
      emptyMessage={emptyMessage}
      data-testid="pipeline-destinations-table"
      getRowTestId={(row) => `pipeline-destination-row-${row.id}`}
    />
  )
}
