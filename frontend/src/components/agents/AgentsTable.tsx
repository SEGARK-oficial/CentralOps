import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import type { Agent } from "@/services/api"
import type { TableColumn } from "@/types"
import { AgentStatus } from "./AgentStateBadge"
import { EnrollDeadline, EventRate, LastSignal, LostEvents, QueueSize, Version } from "./AgentValues"

// Sete colunas só cabem sem apertar depois do menu lateral mais ~900 px.
const TABLE_BREAKPOINT = "(min-width: 1200px)"

const AgentLink: React.FC<{ agent: Agent }> = ({ agent }) => (
  <>
    <Link
      to={`/agents/${agent.id}`}
      className="inline-flex min-h-6 items-center break-words font-medium text-text underline-offset-2 hover:underline focus-ring rounded"
    >
      {agent.name}
    </Link>
    <span className="block break-words text-xs text-text-secondary">{agent.organization_name}</span>
  </>
)

const CardField: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <div className="min-w-0">
    <dt className="text-text-tertiary">{label}</dt>
    <dd className="break-words text-text">{children}</dd>
  </div>
)

export const AgentsTable: React.FC<{ agents: Agent[]; refreshing?: boolean }> = ({ agents, refreshing = false }) => {
  const { t } = useTranslation("agents")

  const columns: TableColumn<Agent>[] = [
    { key: "name", title: t("columns.agent"), dataIndex: "name", render: (_v, a) => <div className="min-w-[10rem] max-w-[16rem]"><AgentLink agent={a} /></div> },
    {
      key: "state",
      title: t("columns.state"),
      dataIndex: "state",
      render: (_v, a) => (
        <>
          <AgentStatus agent={a} />
          <EnrollDeadline agent={a} />
        </>
      ),
    },
    { key: "last_seen", title: t("columns.lastSignal"), dataIndex: "last_seen_at", className: "whitespace-nowrap", render: (_v, a) => <LastSignal agent={a} /> },
    { key: "events", title: t("columns.eventsPerMin"), dataIndex: "events_per_min", className: "whitespace-nowrap", render: (_v, a) => <EventRate agent={a} /> },
    { key: "queue", title: t("columns.queue"), dataIndex: "queue_bytes", className: "whitespace-nowrap", render: (_v, a) => <QueueSize agent={a} /> },
    { key: "loss", title: t("columns.loss"), dataIndex: "dropped_events", className: "whitespace-nowrap", render: (_v, a) => <LostEvents agent={a} /> },
    { key: "version", title: t("columns.version"), dataIndex: "version", className: "whitespace-nowrap", render: (_v, a) => <Version agent={a} /> },
  ]

  return (
    <DataTable<Agent>
      data={agents}
      columns={columns}
      refreshing={refreshing}
      rowKey="id"
      tableAriaLabel={t("title")}
      getRowTestId={(a) => `agent-${a.id}`}
      mobileBreakpoint={TABLE_BREAKPOINT}
      renderMobileCard={(a) => (
        <article className="rounded-lg border border-border bg-surface p-4" aria-label={a.name}>
          <div className="flex flex-wrap items-start justify-between gap-2">
            <h3 className="min-w-0 text-sm"><AgentLink agent={a} /></h3>
            <div>
              <AgentStatus agent={a} />
              <EnrollDeadline agent={a} />
            </div>
          </div>
          {/* Quem nunca foi instalado não tem o que medir: sem uma pilha de "sem dado". */}
          {a.state !== "pending" && (
            <dl className="mt-3 grid grid-cols-2 gap-3 text-sm sm:grid-cols-3 [&_dt]:text-xs">
              <CardField label={t("columns.lastSignal")}><LastSignal agent={a} /></CardField>
              <CardField label={t("columns.eventsPerMin")}><EventRate agent={a} /></CardField>
              <CardField label={t("columns.queue")}><QueueSize agent={a} /></CardField>
              <CardField label={t("columns.loss")}><LostEvents agent={a} /></CardField>
              <CardField label={t("columns.version")}><Version agent={a} /></CardField>
            </dl>
          )}
        </article>
      )}
    />
  )
}
