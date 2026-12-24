/**
 * Mudança de modo de UMA organização: revisão obrigatória (de → para, efeito
 * de cada modo, inválidos e integrações), nome digitado para `fail_closed`,
 * "Voltar ao padrão global" (DELETE) e feedback que nomeia organização e modo,
 * com "Desfazer". Erro mostra a mensagem do servidor e preserva o rascunho.
 */
import type React from "react"
import { useCallback, useState } from "react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { Notice } from "@/components/ui/Notice/Notice"
import { defaultBulkErrorMessage } from "@/lib/bulk"
import { formatNumber } from "@/lib/intl"
import type { OcsfEnforcementMode } from "@/types"
import { OcsfModeText } from "./OcsfOrgTable"
import type { OcsfOrgRow } from "./ocsfModel"

type Pending =
  | { kind: "change"; row: OcsfOrgRow; to: OcsfEnforcementMode }
  | { kind: "reset"; row: OcsfOrgRow }

interface Feedback {
  variant: "success" | "danger"
  message: string
  /** Restaura o estado anterior (só em sucesso). */
  undo?: {
    orgName: string
    previousMode: OcsfEnforcementMode
    wasDefault: boolean
    orgId: number
    /** Linha como ficou DEPOIS da mudança — base do diálogo quando o desfazer exige confirmação. */
    after: OcsfOrgRow
  }
}

export interface UseOcsfPolicyActionsParams {
  globalDefault: OcsfEnforcementMode
  windowHours: number
  /** Janela da taxa de inválidos, em dias. */
  rateDays: number
  /** Depois de gravar (ou desfazer): recarrega a tela. */
  onSaved: () => void
  /** Limpa o rascunho da organização depois de gravar com sucesso. */
  clearDraft: (orgId: number) => void
}

export function useOcsfPolicyActions({ globalDefault, windowHours, rateDays, onSaved, clearDraft }: UseOcsfPolicyActionsParams): {
  requestChange: (row: OcsfOrgRow, to: OcsfEnforcementMode) => void
  requestReset: (row: OcsfOrgRow) => void
  savingOrgId: number | null
  dialog: React.ReactNode
  feedback: React.ReactNode
} {
  const { t } = useTranslation("ocsf")
  const [pending, setPending] = useState<Pending | null>(null)
  const [savingOrgId, setSavingOrgId] = useState<number | null>(null)
  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const [undoing, setUndoing] = useState(false)

  const modeLabel = useCallback((m: OcsfEnforcementMode) => t(`modes.${m}`), [t])
  const fromLabel = useCallback(
    (row: OcsfOrgRow) => (row.isDefault ? t("review.inheritedSuffix", { mode: modeLabel(row.mode) }) : modeLabel(row.mode)),
    [modeLabel, t],
  )

  const requestChange = useCallback((row: OcsfOrgRow, to: OcsfEnforcementMode) => {
    // Mesmo modo efetivo não é mudança (nem "tornar explícito" por acidente).
    if (to === row.mode) return
    setPending({ kind: "change", row, to })
  }, [])
  const requestReset = useCallback((row: OcsfOrgRow) => {
    if (row.isDefault) return
    setPending({ kind: "reset", row })
  }, [])

  const execute = useCallback(
    async (p: Pending) => {
      const { row } = p
      setSavingOrgId(row.id)
      setFeedback(null)
      const undoBase = { orgName: row.name, previousMode: row.mode, wasDefault: row.isDefault, orgId: row.id }
      try {
        if (p.kind === "change") {
          await api.setOcsfPolicy(row.id, p.to)
          clearDraft(row.id)
          setFeedback({
            variant: "success",
            message: t("feedback.changed", { org: row.name, mode: modeLabel(p.to) }),
            undo: { ...undoBase, after: { ...row, mode: p.to, isDefault: false } },
          })
        } else {
          const res = await api.resetOcsfPolicy(row.id)
          const effective = res?.enforcement_mode ?? globalDefault
          setFeedback({
            variant: "success",
            message: t("feedback.reset", { org: row.name, mode: modeLabel(effective) }),
            undo: { ...undoBase, after: { ...row, mode: effective, isDefault: true } },
          })
        }
        onSaved()
      } catch (err) {
        setFeedback({ variant: "danger", message: t("feedback.saveError", { org: row.name, message: defaultBulkErrorMessage(err) }) })
      } finally {
        setSavingOrgId(null)
      }
    },
    [clearDraft, globalDefault, modeLabel, onSaved, t],
  )

  const runUndo = useCallback(
    async (u: NonNullable<Feedback["undo"]>) => {
      // Desfazer que VOLTA a `fail_closed` (descarta eventos) passa pelo mesmo
      // diálogo de revisão, com o nome digitado — não é um clique só.
      if (u.previousMode === "fail_closed") {
        setFeedback(null)
        setPending(u.wasDefault ? { kind: "reset", row: u.after } : { kind: "change", row: u.after, to: u.previousMode })
        return
      }
      setUndoing(true)
      try {
        if (u.wasDefault) await api.resetOcsfPolicy(u.orgId)
        else await api.setOcsfPolicy(u.orgId, u.previousMode)
        setFeedback({ variant: "success", message: t("feedback.undone", { org: u.orgName }) })
        onSaved()
      } catch (err) {
        setFeedback({ variant: "danger", message: t("feedback.undoError", { org: u.orgName, message: defaultBulkErrorMessage(err) }) })
      } finally {
        setUndoing(false)
      }
    },
    [onSaved, t],
  )

  let dialog: React.ReactNode = null
  if (pending?.kind === "change") {
    const { row, to } = pending
    const failClosed = to === "fail_closed"
    dialog = (
      <ConfirmDialog
        open
        title={t("review.title", { org: row.name })}
        confirmLabel={t("review.confirm")}
        confirmVariant={failClosed ? "danger" : "primary"}
        typedConfirmation={failClosed ? row.name : undefined}
        loading={savingOrgId === row.id}
        data-testid="ocsf-review-dialog"
        onClose={() => setPending(null)}
        onConfirm={async () => {
          const p = pending
          setPending(null)
          await execute(p)
        }}
        description={
          <div className="space-y-3">
            <p className="font-medium text-text" data-testid="ocsf-review-change">
              {t("review.change", { org: row.name, from: fromLabel(row), to: modeLabel(to) })}
            </p>
            <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
              <dt className="text-text-tertiary">{t("review.now")}</dt>
              <dd>
                <OcsfModeText mode={row.mode} /> — {t(`modes.${row.mode}_hint`)}
              </dd>
              <dt className="text-text-tertiary">{t("review.next")}</dt>
              <dd data-testid="ocsf-review-next-hint">
                <OcsfModeText mode={to} /> — {t(`modes.${to}_hint`)}
              </dd>
            </dl>
            <p data-testid="ocsf-review-evidence">
              {row.rate.checked > 0
                ? t("review.rate", {
                    count: rateDays,
                    invalid: formatNumber(row.rate.invalid),
                    checked: formatNumber(row.rate.checked),
                  })
                : t("review.notMeasured", { count: rateDays })}
              {row.measured && <> · {t("review.invalidCount", { count: row.invalid, hours: windowHours })}</>}
              {" · "}
              {t("review.integrations", { count: row.integrations })}
            </p>
            {failClosed && <p className="font-medium text-danger-700">{t("review.failClosedWarning")}</p>}
          </div>
        }
      />
    )
  } else if (pending?.kind === "reset") {
    const { row } = pending
    const failClosed = globalDefault === "fail_closed"
    dialog = (
      <ConfirmDialog
        open
        title={t("reset.title", { org: row.name })}
        confirmLabel={t("reset.confirm")}
        confirmVariant={failClosed ? "danger" : "primary"}
        typedConfirmation={failClosed ? row.name : undefined}
        loading={savingOrgId === row.id}
        data-testid="ocsf-reset-dialog"
        onClose={() => setPending(null)}
        onConfirm={async () => {
          const p = pending
          setPending(null)
          await execute(p)
        }}
        description={
          <div className="space-y-2">
            <p>{t("reset.description", { org: row.name, mode: modeLabel(globalDefault) })}</p>
            <p className="text-text-tertiary">{t(`modes.${globalDefault}_hint`)}</p>
            <p>{t("reset.current", { mode: modeLabel(row.mode) })}</p>
          </div>
        }
      />
    )
  }

  const feedbackNode = feedback ? (
    <Notice
      variant={feedback.variant}
      live={feedback.variant === "danger" ? "assertive" : "polite"}
      onDismiss={() => setFeedback(null)}
      data-testid="ocsf-feedback"
      action={
        feedback.undo ? (
          <Button
            size="sm"
            variant="outline"
            loading={undoing}
            onClick={() => void runUndo(feedback.undo!)}
            data-testid="ocsf-undo"
          >
            {t("feedback.undo")}
          </Button>
        ) : undefined
      }
    >
      {feedback.message}
    </Notice>
  ) : null

  return { requestChange, requestReset, savingOrgId, dialog, feedback: feedbackNode }
}
