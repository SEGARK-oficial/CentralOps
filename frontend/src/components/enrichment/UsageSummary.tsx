import type React from "react"
import { useTranslation } from "react-i18next"
import type { EnrichmentUsage } from "@/services/api"

interface Props {
  usage: EnrichmentUsage[] | undefined
  /** Em uso por organização que este usuário não enxerga. */
  elsewhere?: boolean
  orgName: (id: number) => string
}

/** Quais regras, de quais políticas, dependem desta tabela ou fonte. */
export const UsageSummary: React.FC<Props> = ({ usage, elsewhere = false, orgName }) => {
  const { t } = useTranslation("enrichment")
  // Servidor anterior não calcula o uso. "Não sei" não é "ninguém usa".
  if (usage === undefined) return <span className="text-xs text-text-tertiary">-</span>
  if (usage.length === 0 && !elsewhere) {
    return <span className="text-xs text-text-tertiary">{t("tables.table.unused")}</span>
  }
  return (
    <ul className="space-y-0.5 text-xs text-text-secondary">
      {usage.slice(0, 3).map((u) => (
        <li key={u.policy_id} className="break-words">
          {t("tables.table.usedByRules", { count: u.rules.length })}
          {" · "}
          <span title={`${u.rules.join(", ")} (${orgName(u.organization_id)})`}>{u.policy_name}</span>
          {u.enabled ? null : <span className="text-text-tertiary"> ({t("policies.disabled")})</span>}
        </li>
      ))}
      {usage.length > 3 ? (
        <li>{t("usage.more", { count: usage.length - 3 })}</li>
      ) : null}
      {elsewhere ? <li>{t("usage.elsewhere")}</li> : null}
    </ul>
  )
}

export default UsageSummary
