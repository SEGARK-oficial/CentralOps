import type React from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"

interface Props {
  title: string
  onRetry: () => void
  busy?: boolean
}

/** Falha de LEITURA, com nova tentativa. Zero é outra coisa. */
export const LoadFailure: React.FC<Props> = ({ title, onRetry, busy = false }) => {
  const { t } = useTranslation("enrichment")
  return (
    <Notice variant="warning" title={title} className="mt-2" data-testid="load-failure">
      <p>{t("loadFailure.body")}</p>
      <Button type="button" variant="outline" size="xs" className="mt-2" loading={busy} onClick={onRetry}>
        {t("loadFailure.retry")}
      </Button>
    </Notice>
  )
}

export default LoadFailure
