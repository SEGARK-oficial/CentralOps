import type React from "react"
import { useTranslation } from "react-i18next"
import { Select } from "@/components/ui/Select/Select"
import { useOrgName, type OrgOption } from "./orgScope"

interface Props {
  organizations: OrgOption[]
  orgId: number | null
  canPick: boolean
  onPick: (id: number) => void
}

/** De quem são os números: seletor quando há escolha, nome quando já foi feita. */
export const OrgScopePicker: React.FC<Props> = ({ organizations, orgId, canPick, onPick }) => {
  const { t } = useTranslation("enrichment")
  const orgName = useOrgName(organizations)
  if (orgId == null) return null
  if (!canPick) {
    if (organizations.length <= 1) return null
    return (
      <p className="text-sm text-text-secondary" data-testid="scope-organization">
        {t("execution.organizationOf")} <b className="font-medium text-text">{orgName(orgId)}</b>
      </p>
    )
  }
  return (
    <div className="w-full max-w-64">
      <Select
        label={t("execution.organization")}
        value={String(orgId)}
        onValueChange={(v) => onPick(Number(v))}
        options={organizations.map((o) => ({ value: String(o.id), label: o.name }))}
        size="sm"
      />
    </div>
  )
}

export default OrgScopePicker
