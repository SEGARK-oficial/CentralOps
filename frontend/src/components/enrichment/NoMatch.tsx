import type React from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"

/** Filtro sem resultado: diz isso e oferece voltar à lista inteira. */
export const NoMatch: React.FC<{ message: string; onReset: () => void }> = ({ message, onReset }) => {
  const { t } = useTranslation("enrichment")
  return (
    <Notice variant="info" title={message} data-testid="no-match">
      <Button variant="outline" size="xs" className="mt-2" onClick={onReset}>
        {t("list.clear")}
      </Button>
    </Notice>
  )
}

export default NoMatch
