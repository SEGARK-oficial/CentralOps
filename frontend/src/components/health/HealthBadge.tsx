import type React from "react"
import { useTranslation } from "react-i18next"
import { StatusBadge, type HealthStatus } from "@/components/ui/StatusBadge/StatusBadge"
import type { PipelineHealthStatus } from "@/types"

/**
 * Status de saúde do pipeline com ÍCONE + rótulo (um só encoding no produto:
 * o mesmo `StatusBadge` da /pipeline-health). Saudável é NEUTRO: numa lista
 * de 40 integrações, 40 selos verdes viram ruído e o degradado some no meio.
 */
const STATUS_ENCODING: Record<PipelineHealthStatus, HealthStatus> = {
  healthy: "healthy",
  degraded: "degraded",
  unhealthy: "unhealthy",
  unknown: "unknown",
  paused: "paused",
}

/** Variante de `Badge` equivalente (compatibilidade). */
const STATUS_VARIANT: Record<PipelineHealthStatus, "default" | "warning" | "danger" | "outline"> = {
  healthy: "default",
  degraded: "warning",
  unhealthy: "danger",
  unknown: "outline",
  paused: "default",
}

const STATUS_LABEL_KEY: Record<PipelineHealthStatus, string> = {
  healthy: "health.badge.healthy",
  degraded: "health.badge.degraded",
  unhealthy: "health.badge.unhealthy",
  // "unknown" no pipeline = nunca coletou. `health.badge.unknown` é
  // compartilhado com /destinations (onde significa outra coisa).
  unknown: "health.badge.awaitingFirst",
  paused: "health.badge.paused",
}

interface HealthBadgeProps {
  status: PipelineHealthStatus
  size?: "sm" | "md" | "lg"
  className?: string
}

export const HealthBadge: React.FC<HealthBadgeProps> = ({ status, size = "md", className }) => {
  const { t } = useTranslation("dashboard")
  const key = STATUS_LABEL_KEY[status] ?? STATUS_LABEL_KEY.unknown
  return (
    <StatusBadge
      status={STATUS_ENCODING[status] ?? "unknown"}
      label={t(key)}
      size={size}
      className={className}
    />
  )
}

export { STATUS_VARIANT }
export function useStatusLabel(): Record<PipelineHealthStatus, string> {
  const { t } = useTranslation("dashboard")
  return {
    healthy: t(STATUS_LABEL_KEY.healthy),
    degraded: t(STATUS_LABEL_KEY.degraded),
    unhealthy: t(STATUS_LABEL_KEY.unhealthy),
    unknown: t(STATUS_LABEL_KEY.unknown),
    paused: t(STATUS_LABEL_KEY.paused),
  }
}
