import type React from "react"
import { AlertTriangleIcon, BanIcon, CheckCircle2Icon, ClockIcon, XCircleIcon, type LucideIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import type { Agent, AgentState } from "@/services/api"
import { hasRecentLoss } from "./agentModel"

// Mesma regra do StatusBadge: ícone + texto sempre, matiz só quando pede atenção.
const STYLE: Record<AgentState, { variant: "default" | "outline" | "danger"; Icon: LucideIcon; iconClass?: string }> = {
  online: { variant: "default", Icon: CheckCircle2Icon, iconClass: "text-success-600" },
  silent: { variant: "danger", Icon: XCircleIcon },
  pending: { variant: "outline", Icon: ClockIcon },
  revoked: { variant: "default", Icon: BanIcon },
}

export const AgentStateBadge: React.FC<{ state: AgentState }> = ({ state }) => {
  const { t } = useTranslation("agents")
  const { variant, Icon, iconClass } = STYLE[state]
  return (
    <Badge variant={variant} size="sm" data-state={state}>
      <Icon size={12} aria-hidden="true" className={iconClass} />
      {t(`state.${state}`)}
    </Badge>
  )
}

/** Estado mais o aviso de perda, que pode acontecer com o agente no ar. */
export const AgentStatus: React.FC<{ agent: Agent }> = ({ agent }) => {
  const { t } = useTranslation("agents")
  return (
    <span className="flex flex-wrap items-center gap-1">
      <AgentStateBadge state={agent.state} />
      {hasRecentLoss(agent) && (
        <Badge variant="warning" size="sm">
          <AlertTriangleIcon size={12} aria-hidden="true" />
          {t("state.lostEvents")}
        </Badge>
      )}
    </span>
  )
}
