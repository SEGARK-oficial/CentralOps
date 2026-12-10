/**
 * StatusBadge — estado de SAÚDE com ícone + rótulo (nunca só cor).
 *
 * Segue a regra do `Badge`: a matiz só aparece quando pede atenção.
 *   healthy   → neutro (cinza) + ✓ — "continua ok" não grita; o ícone basta.
 *   degraded  → âmbar (warning) + △
 *   unhealthy → vermelhão (danger) + ✕
 *   unknown   → contorno + ?  — não medimos; NÃO é "ok" nem "falha".
 *   no_data   → contorno + ∅  — medimos e não chegou nada; distinto de 0.
 *   paused    → neutro + ‖    — parado de propósito.
 *
 * O texto vem de `common:healthStatus.*`; `label` substitui quando a tela
 * tem um termo mais preciso ("Sem leitura"). O ícone é decorativo
 * (`aria-hidden`): o rótulo carrega o significado.
 *
 * @example
 *   <StatusBadge status="degraded" />
 *   <StatusBadge status="no_data" label={noReadingLabel} />
 */
import type React from "react"
import { AlertTriangleIcon, CheckCircle2Icon, CircleSlashIcon, HelpCircleIcon, PauseCircleIcon, XCircleIcon, type LucideIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import { cn } from "@/lib/utils"

export type HealthStatus = "healthy" | "degraded" | "unhealthy" | "unknown" | "no_data" | "paused"

export const HEALTH_STATUSES: readonly HealthStatus[] = ["healthy", "degraded", "unhealthy", "unknown", "no_data", "paused"]

const STYLE: Record<HealthStatus, { variant: "default" | "outline" | "warning" | "danger"; Icon: LucideIcon; iconClass?: string }> = {
  healthy: { variant: "default", Icon: CheckCircle2Icon, iconClass: "text-success-600" },
  degraded: { variant: "warning", Icon: AlertTriangleIcon },
  unhealthy: { variant: "danger", Icon: XCircleIcon },
  unknown: { variant: "outline", Icon: HelpCircleIcon },
  no_data: { variant: "outline", Icon: CircleSlashIcon },
  paused: { variant: "default", Icon: PauseCircleIcon },
}

export interface StatusBadgeProps {
  status: HealthStatus
  /** Rótulo próprio (já traduzido). Padrão: `common:healthStatus.{status}`. */
  label?: string
  size?: "sm" | "md" | "lg"
  className?: string
  "data-testid"?: string
}

export const StatusBadge: React.FC<StatusBadgeProps> = ({ status, label, size = "sm", className, "data-testid": dataTestId }) => {
  const { t } = useTranslation("common")
  const style = STYLE[status] ?? STYLE.unknown
  const Icon = style.Icon
  return (
    <Badge variant={style.variant} size={size} className={cn("gap-1", className)} data-testid={dataTestId} data-status={status}>
      <Icon size={12} aria-hidden="true" className={cn("shrink-0", style.iconClass)} />
      {label ?? t(`healthStatus.${status}`)}
    </Badge>
  )
}

export default StatusBadge
