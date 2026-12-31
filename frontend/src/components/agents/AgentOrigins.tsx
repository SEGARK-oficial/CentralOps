import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { PlusIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { SkeletonTable } from "@/components/ui/Skeleton"
import type { Agent, AgentUnknownSource, SyslogSource } from "@/services/api"
import type { AsyncResourceState } from "@/hooks/useAsyncResource"
import { formatNumber } from "@/lib/intl"
import type { TableColumn } from "@/types"
import { networkHasAddress } from "./agentModel"

/** Teto do servidor para as origens sem cadastro. */
const MAX_ORIGINS = 50

const SectionHeading: React.FC<{ title: string; help?: React.ReactNode; headingRef?: React.Ref<HTMLHeadingElement> }> = ({ title, help, headingRef }) => (
  <div className="space-y-1">
    <h2 ref={headingRef} tabIndex={headingRef ? -1 : undefined} className="text-base font-semibold text-text">
      {title}
    </h2>
    {help && <p className="text-sm text-text-secondary">{help}</p>}
  </div>
)

interface UnknownOriginsProps {
  agent: Agent
  /** null = a API não informou. */
  origins: AgentUnknownSource[] | null
  sources: SyslogSource[] | null
  onRegister: (origin: AgentUnknownSource) => void
}

export const UnknownOrigins: React.FC<UnknownOriginsProps> = ({ agent, origins, sources, onRegister }) => {
  const { t } = useTranslation("agents")

  // A API lista 24 h de histórico: quem já ganhou fonte continua aqui por um tempo.
  const isCovered = (o: AgentUnknownSource) =>
    (sources ?? []).some((s) => s.enabled && (s.transport === "any" || s.transport === o.transport) && networkHasAddress(s.source_cidr, o.peer))

  const action = (o: AgentUnknownSource) =>
    isCovered(o) ? (
      <span className="text-xs text-text-secondary">{t("origins.covered")}</span>
    ) : (
      <Button size="sm" variant="outline" leftIcon={<PlusIcon size={14} />} onClick={() => onRegister(o)} aria-label={t("origins.registerAria", { peer: o.peer })}>
        {t("origins.register")}
      </Button>
    )

  const columns: TableColumn<AgentUnknownSource>[] = [
    { key: "peer", title: t("origins.columns.peer"), dataIndex: "peer", render: (_v, o) => <code className="text-xs">{o.peer}</code> },
    { key: "transport", title: t("origins.columns.transport"), dataIndex: "transport", render: (_v, o) => o.transport.toUpperCase() },
    { key: "events", title: t("origins.columns.events"), dataIndex: "events", numeric: true, render: (_v, o) => formatNumber(o.events) },
    { key: "last", title: t("origins.columns.last"), dataIndex: "last_seen_at", render: (_v, o) => <DateTime value={o.last_seen_at} relative /> },
    { key: "action", title: <span className="sr-only">{t("origins.columns.action")}</span>, dataIndex: "peer", className: "whitespace-nowrap", render: (_v, o) => action(o) },
  ]

  return (
    <section className="space-y-3" data-testid="agent-unknown">
      <SectionHeading title={t("origins.title")} help={origins && origins.length > 0 ? t("origins.help") : undefined} />
      {origins === null ? (
        <p className="text-sm text-text-secondary">{t("noData")}</p>
      ) : origins.length === 0 ? (
        <p className="text-sm text-text-secondary">
          {agent.default_integration_id !== null
            ? t("origins.emptyWithDefault", { integration: agent.default_integration_name ?? `#${agent.default_integration_id}` })
            : t("origins.empty")}
        </p>
      ) : (
        <>
          <DataTable<AgentUnknownSource>
            data={origins}
            columns={columns}
            rowKey={(o) => `${o.peer}-${o.transport}`}
            tableAriaLabel={t("origins.title")}
            getRowTestId={(o) => `origin-${o.peer}`}
            renderMobileCard={(o) => (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-surface p-3 text-sm">
                <div className="min-w-0">
                  <p className="break-all">
                    <code className="text-text">{o.peer}</code> <span className="text-text-secondary">{o.transport.toUpperCase()}</span>
                  </p>
                  <p className="text-xs text-text-secondary">
                    {t("origins.eventsCount", { count: o.events, value: formatNumber(o.events) })}, {t("loss.lastPrefix")} <DateTime value={o.last_seen_at} relative />
                  </p>
                </div>
                {action(o)}
              </div>
            )}
          />
          {origins.length >= MAX_ORIGINS && <p className="text-xs text-text-secondary">{t("origins.truncated", { count: MAX_ORIGINS })}</p>}
        </>
      )}
    </section>
  )
}

interface AgentSourcesProps {
  agent: Agent
  resource: AsyncResourceState<SyslogSource[]>
  integrationName: (integrationId: number) => string | null
  headingRef: React.Ref<HTMLHeadingElement>
}

export const AgentSources: React.FC<AgentSourcesProps> = ({ agent, resource, integrationName, headingRef }) => {
  const { t } = useTranslation("agents")
  const { data: sources, error, refetch } = resource

  const integrationLink = (s: SyslogSource) => (
    <Link to={`/integrations/${s.integration_id}`} className="break-words underline underline-offset-2 focus-ring rounded">
      {integrationName(s.integration_id) ?? s.platform}
    </Link>
  )
  const stateBadge = (s: SyslogSource) => <Badge size="sm">{s.enabled ? t("sources.enabled") : t("sources.disabled")}</Badge>
  const transportLabel = (s: SyslogSource) => (s.transport === "any" ? t("sources.anyTransport") : s.transport.toUpperCase())

  const columns: TableColumn<SyslogSource>[] = [
    { key: "name", title: t("sources.columns.name"), dataIndex: "name", render: (_v, s) => <span className="font-medium text-text">{s.name}</span> },
    { key: "cidr", title: t("sources.columns.origin"), dataIndex: "source_cidr", render: (_v, s) => <code className="text-xs">{s.source_cidr}</code> },
    { key: "transport", title: t("origins.columns.transport"), dataIndex: "transport", render: (_v, s) => transportLabel(s) },
    { key: "integration", title: t("sources.columns.integration"), dataIndex: "integration_id", render: (_v, s) => integrationLink(s) },
    { key: "state", title: t("columns.state"), dataIndex: "enabled", render: (_v, s) => stateBadge(s) },
  ]

  return (
    <section className="space-y-3" data-testid="agent-sources">
      <SectionHeading title={t("sources.title")} headingRef={headingRef} />
      {!sources ? (
        error ? (
          <ErrorState title={t("sources.loadError")} message={error.message} onRetry={() => void refetch()} />
        ) : (
          <SkeletonTable rows={2} />
        )
      ) : (
        <>
          {error && (
            <Notice variant="warning" title={t("refreshFailed")}>
              {error.message}
            </Notice>
          )}
          {sources.length === 0 ? (
            <p className="text-sm text-text-secondary">{agent.default_integration_id !== null ? t("sources.emptyWithDefault") : t("sources.empty")}</p>
          ) : (
            <DataTable<SyslogSource>
              data={sources}
              columns={columns}
              rowKey="id"
              tableAriaLabel={t("sources.title")}
              getRowTestId={(s) => `agent-source-${s.id}`}
              renderMobileCard={(s) => (
                <div className="space-y-1 rounded-md border border-border bg-surface p-3 text-sm">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="min-w-0 break-words font-medium text-text">{s.name}</span>
                    {stateBadge(s)}
                  </div>
                  <p className="break-all text-text-secondary">
                    <code className="text-xs">{s.source_cidr}</code> {transportLabel(s)}
                  </p>
                  <p className="text-text-secondary">{integrationLink(s)}</p>
                </div>
              )}
            />
          )}
        </>
      )}
    </section>
  )
}
