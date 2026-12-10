"use client"

import type React from "react"
import { useId, useState } from "react"
import { useTranslation } from "react-i18next"
import { CheckIcon, EyeIcon, RotateCcwIcon, Undo2Icon, XIcon } from "lucide-react"
import type { DetectionRead, DetectionStatus } from "@/types"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { Drawer } from "@/components/ui/Drawer/Drawer"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { Skeleton } from "@/components/ui/Skeleton"
import { usePermission } from "@/hooks/usePermission"
import { cn } from "@/lib/utils"
import {
  DetectionSeverityBadge,
  DetectionStatusBadge,
  formatDurationSeconds,
  isCriticalSeverity,
  sourceLabel,
} from "./detectionPresentation"
import { organizationDisplayName } from "./DetectionsTable"

/** Aviso de resultado de uma ação de triagem, com "Desfazer" quando cabe. */
export interface DetectionTriageFeedback {
  message: string
  onUndo?: () => void
  undoing?: boolean
  onDismiss: () => void
}

interface DetectionDetailsDrawerProps {
  open: boolean
  detection: DetectionRead | null
  /** Abrindo por link direto (`?open=<id>`): carregando o item. */
  loading?: boolean
  /** Falha ao carregar o item aberto por link direto. */
  loadError?: string | null
  onRetryLoad?: () => void
  /** Nome da integração de origem (resolvido pela página); cai no id. */
  integrationName?: string | null
  /** @deprecated o drawer controla o próprio estado de carregamento por ação. */
  triageLoading?: boolean
  triageError?: string | null
  feedback?: DetectionTriageFeedback | null
  onClose: () => void
  onTriage: (id: number, status: DetectionStatus) => Promise<void>
}

const sectionTitleCls = "text-xs font-semibold uppercase tracking-wider text-text-tertiary"
const labelCls = "text-xs font-medium text-text-secondary"
const valueCls = "break-words text-sm text-text"

function Field({ label, children, wide = false }: { label: string; children: React.ReactNode; wide?: boolean }) {
  return (
    <div className={cn(wide && "sm:col-span-2")}>
      <dt className={labelCls}>{label}</dt>
      <dd className={cn(valueCls, "mt-0.5")}>{children}</dd>
    </div>
  )
}

/**
 * Botão de triagem de posição FIXA: indisponível vira `aria-disabled` (não
 * some e não troca de lugar com o vizinho sob o ponteiro) e continua focável —
 * o foco não cai no `<body>` quando o próprio botão clicado deixa de valer.
 */
function TriageButton({
  label,
  icon,
  unavailable,
  loading,
  busy,
  onClick,
  describedBy,
  testId,
}: {
  label: string
  icon: React.ReactNode
  unavailable: boolean
  loading: boolean
  busy: boolean
  onClick: () => void
  describedBy?: string
  testId: string
}) {
  const inert = unavailable || busy
  return (
    <Button
      size="sm"
      variant="outline"
      leftIcon={icon}
      loading={loading}
      aria-disabled={inert || undefined}
      aria-describedby={unavailable ? describedBy : undefined}
      className={cn(unavailable && "cursor-not-allowed opacity-50")}
      onClick={() => {
        if (!inert) onClick()
      }}
      data-testid={testId}
    >
      {label}
    </Button>
  )
}

export const DetectionDetailsDrawer: React.FC<DetectionDetailsDrawerProps> = ({
  open,
  detection,
  loading = false,
  loadError = null,
  onRetryLoad,
  integrationName,
  triageLoading = false,
  triageError,
  feedback,
  onClose,
  onTriage,
}) => {
  const { t } = useTranslation("detections")
  const [actionLoading, setActionLoading] = useState<DetectionStatus | null>(null)
  const [confirmClose, setConfirmClose] = useState(false)
  const titleId = useId()
  const statusNoteId = useId()

  const canTriage = usePermission("query.run")

  const runTriage = async (status: DetectionStatus) => {
    if (!detection) return
    setActionLoading(status)
    try {
      await onTriage(detection.id, status)
    } finally {
      setActionLoading(null)
    }
  }

  const busy = triageLoading || actionLoading !== null
  const status = detection?.status

  const contextFields: Array<{ key: string; label: string; value: React.ReactNode; mono?: boolean; wide?: boolean }> = []
  if (detection) {
    if (detection.dialect) contextFields.push({ key: "dialect", label: t("detailsDrawer.fields.dialect"), value: detection.dialect, mono: true })
    if (detection.integration_id != null) {
      contextFields.push({
        key: "integration",
        label: t("detailsDrawer.fields.integration"),
        value: integrationName || t("detailsDrawer.fields.integrationFallback", { id: detection.integration_id }),
      })
    }
    if (detection.source !== "correlation" && detection.source !== "inflight" && detection.source_query_id != null) {
      contextFields.push({
        key: "query",
        label: t("detailsDrawer.fields.savedQuery"),
        value: t("detailsDrawer.fields.idValue", { id: detection.source_query_id }),
      })
    }
    if (detection.search_result_id != null) {
      contextFields.push({
        key: "searchResult",
        label: t("detailsDrawer.fields.searchResult"),
        value: t("detailsDrawer.fields.idValue", { id: detection.search_result_id }),
      })
    }
    if (detection.ocsf_ref) {
      contextFields.push({ key: "ocsf", label: t("detailsDrawer.fields.ocsfRef"), value: detection.ocsf_ref, mono: true, wide: true })
    }
  }

  const header = (
    <div className="shrink-0 border-b border-border px-6 py-5">
      <div className="flex items-start justify-between gap-4">
        <div className="min-w-0 space-y-2">
          {detection && (
            <div className="flex flex-wrap items-center gap-2">
              <DetectionSeverityBadge severityId={detection.severity_id} />
              <DetectionStatusBadge status={detection.status} />
              <span className="text-xs text-text-secondary">{sourceLabel(t, detection.source)}</span>
            </div>
          )}
          <div className="min-w-0">
            <h2 id={titleId} className="break-words text-xl font-semibold text-text">
              {detection?.rule_name || detection?.rule_id || t("detailsDrawer.fallbackTitle")}
            </h2>
            {detection && (
              <p className="mt-1 text-sm text-text-secondary">
                {organizationDisplayName(t, detection)}
                {detection.rule_name && detection.rule_id && (
                  <>
                    <span aria-hidden="true">{" · "}</span>
                    <span className="sr-only">{", "}</span>
                    <span className="font-mono">{detection.rule_id}</span>
                  </>
                )}
              </p>
            )}
          </div>
        </div>
        <Button variant="ghost" size="sm" onClick={onClose} aria-label={t("detailsDrawer.closeAriaLabel")}>
          <XIcon size={18} aria-hidden="true" />
        </Button>
      </div>
    </div>
  )

  return (
    <Drawer
      open={open}
      onClose={onClose}
      size="xl"
      ariaLabelledBy={titleId}
      data-testid="detection-details-drawer"
    >
      {/* Cabeçalho DENTRO do corpo de propósito: o foco inicial do Drawer vai
          ao 1º focável do corpo, e ele deve ser "Fechar detalhes" — não
          "Reconhecer", que um Enter distraído acionaria. */}
      {header}
      <div className="min-h-0 flex-1 space-y-6 overflow-y-auto px-6 py-5">
        {!detection && loading && (
          <div className="space-y-3" role="status" aria-label={t("detailsDrawer.loading")}>
            <Skeleton className="h-5 w-1/2" />
            <Skeleton className="h-4 w-3/4" />
            <Skeleton className="h-4 w-2/3" />
          </div>
        )}

        {!detection && !loading && loadError && (
          <ErrorState title={t("detailsDrawer.loadErrorTitle")} message={loadError} onRetry={onRetryLoad} headingLevel={3} />
        )}

        {detection && (
          <>
            {canTriage && (
              <section aria-labelledby={`${titleId}-triage`} className="space-y-3">
                <h3 id={`${titleId}-triage`} className={sectionTitleCls}>
                  {t("detailsDrawer.sections.triage")}
                </h3>
                <div className="flex flex-wrap gap-2">
                  <TriageButton
                    label={t("detailsDrawer.actions.ack")}
                    icon={<EyeIcon size={14} />}
                    unavailable={status !== "open"}
                    loading={actionLoading === "ack"}
                    busy={busy}
                    onClick={() => void runTriage("ack")}
                    describedBy={statusNoteId}
                    testId="detection-action-ack"
                  />
                  <TriageButton
                    label={t("detailsDrawer.actions.close")}
                    icon={<CheckIcon size={14} />}
                    unavailable={status === "closed"}
                    loading={actionLoading === "closed"}
                    busy={busy}
                    onClick={() => setConfirmClose(true)}
                    describedBy={statusNoteId}
                    testId="detection-action-close"
                  />
                  <TriageButton
                    label={t("detailsDrawer.actions.reopen")}
                    icon={<RotateCcwIcon size={14} />}
                    unavailable={status === "open"}
                    loading={actionLoading === "open"}
                    busy={busy}
                    onClick={() => void runTriage("open")}
                    describedBy={statusNoteId}
                    testId="detection-action-reopen"
                  />
                </div>
                <p id={statusNoteId} className="text-xs text-text-secondary">
                  {t(`detailsDrawer.statusNote.${detection.status}`)}
                </p>

                {feedback && (
                  <Notice
                    variant="success"
                    announce="action"
                    onDismiss={feedback.onDismiss}
                    action={
                      feedback.onUndo ? (
                        <Button
                          variant="ghost"
                          size="sm"
                          leftIcon={<Undo2Icon size={14} />}
                          loading={feedback.undoing}
                          onClick={feedback.onUndo}
                          data-testid="detection-undo"
                        >
                          {t("feedback.undo")}
                        </Button>
                      ) : undefined
                    }
                  >
                    {feedback.message}
                  </Notice>
                )}

                {triageError && (
                  <Notice variant="danger" announce="action" title={t("detailsDrawer.triageErrorTitle")}>
                    {triageError}
                  </Notice>
                )}
              </section>
            )}

            <section aria-labelledby={`${titleId}-identification`} className="space-y-3 border-t border-border pt-5">
              <h3 id={`${titleId}-identification`} className={sectionTitleCls}>
                {t("detailsDrawer.sections.identification")}
              </h3>
              <dl className="grid gap-4 sm:grid-cols-2">
                <Field label={t("detailsDrawer.fields.organization")}>{organizationDisplayName(t, detection)}</Field>
                <Field label={t("detailsDrawer.fields.id")}>
                  <span className="font-mono text-xs">{detection.id}</span>
                </Field>
                <Field label={t("detailsDrawer.fields.count")}>
                  <span className="tabular-nums">{detection.count ?? 1}</span>
                </Field>
                {detection.suppression_window_seconds != null && detection.suppression_window_seconds > 0 && (
                  <Field label={t("detailsDrawer.fields.suppressionWindow")}>
                    {formatDurationSeconds(t, detection.suppression_window_seconds)}
                  </Field>
                )}
                <Field label={t("detailsDrawer.fields.dedupKey")} wide>
                  <span className="break-all font-mono text-xs">{detection.dedup_key}</span>
                </Field>
              </dl>
            </section>

            <section aria-labelledby={`${titleId}-timeline`} className="space-y-3 border-t border-border pt-5">
              <h3 id={`${titleId}-timeline`} className={sectionTitleCls}>
                {t("detailsDrawer.sections.timeline")}
              </h3>
              <dl className="grid gap-4 sm:grid-cols-2">
                <Field label={t("detailsDrawer.fields.firstSeen")}>
                  <DateTime value={detection.first_seen} zone="inline" fallback={t("detailsDrawer.noDate")} />
                </Field>
                <Field label={t("detailsDrawer.fields.lastSeen")}>
                  <DateTime value={detection.last_seen} zone="inline" fallback={t("detailsDrawer.noDate")} />
                </Field>
                {detection.created_at && (
                  <Field label={t("detailsDrawer.fields.createdAt")}>
                    <DateTime value={detection.created_at} zone="inline" />
                  </Field>
                )}
              </dl>
            </section>

            {/* Card "Contexto" só existe quando há algo nele (antes renderizava vazio). */}
            {contextFields.length > 0 && (
              <section aria-labelledby={`${titleId}-context`} className="space-y-3 border-t border-border pt-5">
                <h3 id={`${titleId}-context`} className={sectionTitleCls}>
                  {t("detailsDrawer.sections.context")}
                </h3>
                <dl className="grid gap-4 sm:grid-cols-2">
                  {contextFields.map((f) => (
                    <Field key={f.key} label={f.label} wide={f.wide}>
                      <span className={cn(f.mono && "break-all font-mono text-xs")}>{f.value}</span>
                    </Field>
                  ))}
                </dl>
              </section>
            )}
          </>
        )}
      </div>

      {detection && (
        <ConfirmDialog
          open={confirmClose}
          title={t("confirmClose.singleTitle")}
          description={
            <div className="space-y-2">
              <p>
                {t("confirmClose.singleTarget", {
                  name: detection.rule_name || detection.rule_id || t("detailsDrawer.fallbackTitle"),
                  organization: organizationDisplayName(t, detection),
                })}
                {isCriticalSeverity(detection.severity_id) && (
                  <strong className="font-semibold text-text"> {t("confirmClose.singleCritical")}</strong>
                )}
              </p>
              <p>{t("confirmClose.effect")}</p>
            </div>
          }
          confirmLabel={t("confirmClose.confirmSingle")}
          loading={actionLoading === "closed"}
          onClose={() => setConfirmClose(false)}
          onConfirm={async () => {
            await runTriage("closed")
            setConfirmClose(false)
          }}
          data-testid="detection-confirm-close"
        />
      )}
    </Drawer>
  )
}

export default DetectionDetailsDrawer
