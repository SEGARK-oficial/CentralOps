import type React from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { Card } from "@/components/ui/Card/Card"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { Notice } from "@/components/ui/Notice/Notice"
import type { Agent } from "@/services/api"
import { formatDateTime, formatRelativeTime } from "@/lib/intl"
import { hasRecentLoss } from "./agentModel"
import { EventRate, LastSignal, LostEvents, QueueSize, Version } from "./AgentValues"

/** O que está errado e o que fazer. Sem problema, não ocupa a tela. */
export const AgentAlerts: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  return (
    <>
      {agent.state === "pending" && (
        <Notice variant="info" title={t("alerts.pendingTitle")}>
          {agent.enroll_expires_at
            ? t("alerts.pendingBody", { time: formatDateTime(agent.enroll_expires_at, { timeStyle: "short" }) })
            : t("alerts.pendingExpiredBody")}
        </Notice>
      )}
      {agent.state === "revoked" && (
        <Notice variant="info" title={agent.revoked_at ? t("alerts.revokedTitleAt", { when: formatDateTime(agent.revoked_at) }) : t("alerts.revokedTitle")}>
          {t("alerts.revokedBody")}
        </Notice>
      )}
      {agent.state === "silent" && (
        <Notice variant="danger" title={agent.last_seen_at ? t("alerts.silentTitle", { when: formatRelativeTime(agent.last_seen_at) }) : t("alerts.neverSeenTitle")}>
          {t("alerts.silentBody")} <code className="break-all text-xs">sudo systemctl status centralops-agent</code>
        </Notice>
      )}
      {hasRecentLoss(agent) && (
        <Notice variant="warning" title={t("alerts.lossTitle")}>
          {t("alerts.lossBody")}
        </Notice>
      )}
    </>
  )
}

const Field: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <div className="min-w-0">
    <dt className="text-xs text-text-tertiary">{label}</dt>
    <dd className="mt-0.5 break-words text-sm text-text">{children}</dd>
  </div>
)

const CardHeading: React.FC<{ children: React.ReactNode }> = ({ children }) => <h2 className="text-base font-semibold text-text">{children}</h2>

export const AgentHealthCard: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  return (
    <Card className="space-y-3">
      <CardHeading>{t("detail.health")}</CardHeading>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3">
        <Field label={t("columns.lastSignal")}><LastSignal agent={agent} /></Field>
        <Field label={t("detail.lastEvent")}>
          {agent.last_event_at ? <DateTime value={agent.last_event_at} relative /> : t("detail.noEventYet")}
        </Field>
        <Field label={t("columns.eventsPerMin")}><EventRate agent={agent} /></Field>
        <Field label={t("columns.queue")}><QueueSize agent={agent} /></Field>
        <Field label={agent.started_at ? t("detail.lossSince", { when: formatDateTime(agent.started_at) }) : t("columns.loss")}>
          <LostEvents agent={agent} />
        </Field>
        <Field label={t("form.defaultIntegration")}>
          {agent.default_integration_id !== null ? (
            <>
              <Link to={`/integrations/${agent.default_integration_id}`} className="underline underline-offset-2 focus-ring rounded">
                {agent.default_integration_name ?? `#${agent.default_integration_id}`}
              </Link>
              {agent.default_stream && <span className="block text-xs text-text-tertiary">{t("detail.streamName", { stream: agent.default_stream })}</span>}
            </>
          ) : (
            t("detail.noDefault")
          )}
        </Field>
      </dl>
    </Card>
  )
}

export const AgentServerCard: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  const rows: [string, React.ReactNode][] = [
    [t("detail.hostname"), agent.hostname],
    [t("detail.os"), agent.os_name],
    [t("detail.arch"), agent.arch],
    [t("detail.ip"), agent.remote_ip],
    [t("detail.runningSince"), agent.started_at && <DateTime value={agent.started_at} />],
  ]
  return (
    <Card className="space-y-3">
      <CardHeading>{t("detail.server")}</CardHeading>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3">
        <Field label={t("detail.version")}><Version agent={agent} /></Field>
        {rows.map(([label, value]) => (
          <Field key={label} label={label}>
            {value || <span className="text-text-tertiary">{t("noData")}</span>}
          </Field>
        ))}
      </dl>
    </Card>
  )
}
