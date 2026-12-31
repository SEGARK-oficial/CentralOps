/**
 * Um lugar só decide como cada medida do agente aparece, para a lista e o
 * detalhe não divergirem: nulo é "sem dado", zero é zero, e número de agente
 * parado diz que é do último sinal.
 */
import type React from "react"
import { useTranslation } from "react-i18next"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import type { Agent } from "@/services/api"
import { formatNumber } from "@/lib/intl"
import { formatAge, formatBytes, hasStaleNumbers } from "./agentModel"

const Missing: React.FC = () => {
  const { t } = useTranslation("agents")
  return <span className="text-text-tertiary">{t("noData")}</span>
}

const Secondary: React.FC<{ children: React.ReactNode }> = ({ children }) => (
  <span className="block text-xs text-text-tertiary">{children}</span>
)

export const LastSignal: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  if (agent.last_seen_at) return <DateTime value={agent.last_seen_at} relative />
  return <span className="text-text-tertiary">{t("never")}</span>
}

export const EventRate: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  if (agent.events_per_min == null) return <Missing />
  return (
    <span className="tabular-nums">
      {formatNumber(agent.events_per_min)}
      {hasStaleNumbers(agent) && <Secondary>{t("atLastSignal")}</Secondary>}
    </span>
  )
}

export const QueueSize: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  const { queue_bytes: used, queue_capacity_bytes: capacity, oldest_batch_age_s: age } = agent
  if (used == null) return <Missing />
  return (
    <span className="tabular-nums">
      {used === 0
        ? t("queue.empty")
        : capacity
          ? t("queue.usedOf", { used: formatBytes(used), capacity: formatBytes(capacity) })
          : formatBytes(used)}
      {used > 0 && age != null && <Secondary>{t("queue.oldest", { age: formatAge(age) })}</Secondary>}
      {hasStaleNumbers(agent) && <Secondary>{t("atLastSignal")}</Secondary>}
    </span>
  )
}

export const LostEvents: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  if (agent.dropped_events == null) return <Missing />
  if (agent.dropped_events === 0) return <>{t("loss.none")}</>
  return (
    <span className="tabular-nums">
      {t("loss.events", { count: agent.dropped_events, value: formatNumber(agent.dropped_events) })}
      {agent.last_drop_at && (
        <Secondary>
          {t("loss.lastPrefix")} <DateTime value={agent.last_drop_at} relative />
        </Secondary>
      )}
    </span>
  )
}

export const Version: React.FC<{ agent: Agent }> = ({ agent }) => (agent.version ? <>{agent.version}</> : <Missing />)

/** O que falta para um agente ainda não instalado. */
export const EnrollDeadline: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  if (agent.state !== "pending") return null
  return (
    <Secondary>
      {agent.enroll_expires_at ? (
        <>
          {t("enroll.validUntilPrefix")} <DateTime value={agent.enroll_expires_at} zone="none" options={{ timeStyle: "short" }} />
        </>
      ) : (
        t("enroll.expiredShort")
      )}
    </Secondary>
  )
}
