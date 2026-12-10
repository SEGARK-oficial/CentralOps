"use client"

import type React from "react"
import { useEffect, useId, useState } from "react"
import { AlertTriangleIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Modal } from "@/components/ui/Modal/Modal"

export interface ConfirmDialogProps {
  open: boolean
  title: string
  description: React.ReactNode
  confirmLabel?: string
  cancelLabel?: string
  confirmVariant?: "primary" | "danger"
  loading?: boolean
  /** PR #3: bloqueia o botão de confirmação independentemente de
   *  ``loading``. Útil para fluxos que exigem confirmação textual antes
   *  de habilitar a ação (ex: digitar "DESCARTAR" para discard >10). */
  confirmDisabled?: boolean
  /**
   * Confirmação por digitação para ação destrutiva de alto alcance (ex.:
   * excluir 40 regras): mostra um campo "Digite {frase} para confirmar" e só
   * habilita o botão quando o texto bate EXATAMENTE (sem espaços nas
   * pontas). O campo é limpo a cada abertura. Passe a frase já traduzida.
   */
  typedConfirmation?: string
  /** PR #3: override de test-id para automação. */
  "data-testid"?: string
  onConfirm: () => void | Promise<void>
  onClose: () => void
}

export const ConfirmDialog: React.FC<ConfirmDialogProps> = ({
  open,
  title,
  description,
  confirmLabel,
  cancelLabel,
  confirmVariant = "danger",
  loading = false,
  confirmDisabled = false,
  typedConfirmation,
  "data-testid": dataTestId,
  onConfirm,
  onClose,
}) => {
  const { t } = useTranslation("ui")
  const resolvedConfirmLabel = confirmLabel ?? t("confirmDialog.confirm")
  const resolvedCancelLabel = cancelLabel ?? t("confirmDialog.cancel")
  const descriptionId = useId()
  const [typed, setTyped] = useState("")
  useEffect(() => {
    if (open) setTyped("")
  }, [open])
  const typedMismatch = typedConfirmation != null && typed.trim() !== typedConfirmation
  const handleClose = () => {
    if (!loading) onClose()
  }

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title={title}
      size="sm"
      closeOnOverlayClick={!loading}
      closeOnEscape={!loading}
      role="alertdialog"
      ariaDescribedBy={descriptionId}
    >
      <div className="flex flex-col gap-4" data-testid={dataTestId}>
        <div className="flex items-start gap-3">
          <div
            className={`shrink-0 rounded-md p-1.5 ${confirmVariant === "danger" ? "bg-danger-50 text-danger-500" : "bg-primary-50 text-primary-500"}`}
            aria-hidden="true"
          >
            <AlertTriangleIcon size={18} />
          </div>
          <div id={descriptionId} className="text-sm leading-relaxed text-text-secondary">{description}</div>
        </div>

        {typedConfirmation != null && (
          <Input
            label={t("confirmDialog.typeToConfirm", { phrase: typedConfirmation })}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            disabled={loading}
            data-testid={dataTestId ? `${dataTestId}-typed` : undefined}
          />
        )}

        <div className="flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={handleClose} disabled={loading}>
            {resolvedCancelLabel}
          </Button>
          <Button
            type="button"
            variant={confirmVariant === "danger" ? "danger" : "primary"}
            onClick={() => void onConfirm()}
            loading={loading}
            disabled={confirmDisabled || typedMismatch}
            data-testid={dataTestId ? `${dataTestId}-confirm` : undefined}
          >
            {resolvedConfirmLabel}
          </Button>
        </div>
      </div>
    </Modal>
  )
}

export default ConfirmDialog
