import type React from "react"
import { useTranslation } from "react-i18next"
import { useNavigate } from "react-router-dom"
import { PlusIcon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import type { EnrichmentPolicy } from "@/services/api"
import { newRulePath, type NewRule } from "./newRule"

interface Props {
  rule: NewRule
  organizationId: number
  policies: EnrichmentPolicy[]
  /** Sem política na organização: cria uma e segue para o editor. */
  onCreatePolicy: () => void
}

/**
 * O passo que faltava depois de publicar a tabela ou aprovar a fonte.
 *
 * Nenhuma das duas faz nada sem uma regra, e a tela parava no "publicado". A
 * regra nasce com a tabela ou a fonte já escolhida, na política em vigor.
 */
export const NextStep: React.FC<Props> = ({ rule, organizationId, policies, onCreatePolicy }) => {
  const { t } = useTranslation("enrichment")
  const navigate = useNavigate()
  const own = policies.filter((p) => p.organization_id === organizationId)
  const target = own.find((p) => p.is_active) ?? own[0]
  return (
    <div className="mt-2 space-y-2" data-testid="next-step">
      <p>{t("nextStep.why")}</p>
      <Button
        type="button"
        size="sm"
        variant="primary"
        leftIcon={<PlusIcon size={14} />}
        onClick={() => (target ? navigate(newRulePath(target.id, rule)) : onCreatePolicy())}
      >
        {target ? t("nextStep.ruleIn", { policy: target.name }) : t("nextStep.policy")}
      </Button>
    </div>
  )
}

export default NextStep
