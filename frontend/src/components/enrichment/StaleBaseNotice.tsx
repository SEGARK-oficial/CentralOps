import type React from "react"
import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { Notice } from "@/components/ui/Notice/Notice"
import { formatDateTime } from "@/lib/intl"

interface Props {
  /** Ex.: "Tabela rede-corp, v5". Diz O QUE mudou enquanto a tela estava aberta. */
  title: string
  author?: string | null
  createdAt?: string | null
  message?: string | null
  /** O que mudou entre a versão aberta aqui e a vigente. */
  changes?: React.ReactNode
  reloadLabel: string
  onReload: () => void
  /** Preenchido quando recarregar perde trabalho: vira pergunta antes. */
  reloadConfirm?: string | null
  overwriteLabel: string
  overwriteConfirm: string
  onOverwrite: () => void | Promise<void>
  busy?: boolean
}

/**
 * Alguém publicou enquanto esta tela estava aberta.
 *
 * O rascunho continua na tela. As duas saídas são explícitas: partir da versão
 * nova, ou publicar por cima sabendo de quem é o trabalho que deixa de valer.
 */
export const StaleBaseNotice: React.FC<Props> = ({
  title,
  author,
  createdAt,
  message,
  changes,
  reloadLabel,
  onReload,
  reloadConfirm = null,
  overwriteLabel,
  overwriteConfirm,
  onOverwrite,
  busy = false,
}) => {
  const { t } = useTranslation("enrichment")
  const [asking, setAsking] = useState<"reload" | "overwrite" | null>(null)
  const when = createdAt ? formatDateTime(createdAt, { dateStyle: "short", timeStyle: "short", withZone: true }) : null

  return (
    <>
      <Notice variant="warning" title={title} announce="action" data-testid="stale-base">
        <p>
          {author && when
            ? t("conflict.byAt", { author, when })
            : when
              ? t("conflict.at", { when })
              : author
                ? t("conflict.by", { author })
                : null}
          {message ? ` ${t("conflict.message", { message })}` : null}
        </p>
        <p className="mt-1">{t("conflict.kept")}</p>
        {changes ? <div className="mt-2">{changes}</div> : null}
        <div className="mt-3 flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            variant="primary"
            disabled={busy}
            onClick={() => (reloadConfirm ? setAsking("reload") : onReload())}
          >
            {reloadLabel}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="outline"
            loading={busy}
            onClick={() => setAsking("overwrite")}
          >
            {overwriteLabel}
          </Button>
        </div>
      </Notice>
      <ConfirmDialog
        open={asking === "reload"}
        title={reloadLabel}
        description={reloadConfirm}
        confirmLabel={reloadLabel}
        onConfirm={() => {
          setAsking(null)
          onReload()
        }}
        onClose={() => setAsking(null)}
      />
      <ConfirmDialog
        open={asking === "overwrite"}
        title={overwriteLabel}
        description={overwriteConfirm}
        confirmLabel={overwriteLabel}
        onConfirm={async () => {
          setAsking(null)
          await onOverwrite()
        }}
        onClose={() => setAsking(null)}
      />
    </>
  )
}

export default StaleBaseNotice
