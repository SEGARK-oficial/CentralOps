/**
 * SaveModal — publicar uma nova versão do mapping.
 *
 * - Monta também para mapping SEM versão (antes o modal não abria e "Salvar"
 *   não fazia nada).
 * - Diz o alcance: a versão passa a normalizar eventos de TODAS as
 *   organizações imediatamente.
 * - Envia `base_version_id` (concorrência otimista). No 409 `mapping.stale_base`
 *   explica o que houve e oferece "Recarregar a versão atual e ver as
 *   diferenças": o rascunho fica, o resumo passa a comparar com a versão nova.
 * - Estatística sobre N amostras recentes, separada do envelope de uma amostra
 *   (não promete "% das amostras" com n=1).
 * - Campos inválidos no rascunho (JSON de value_map, literal mal formado)
 *   bloqueiam o salvar, com a lista do que corrigir.
 * - Resumo do diff inclui pré-processamento e tem a mesma ordem antiga → nova.
 */

import { useEffect, useMemo, useState } from "react"
import type React from "react"
import { useTranslation } from "react-i18next"
import { Modal } from "@/components/ui/Modal/Modal"
import { Button } from "@/components/ui/Button/Button"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { Notice } from "@/components/ui/Notice/Notice"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { MappingDiffModal } from "@/components/mappings/MappingDiffModal"
import { computePayloadDiff } from "@/lib/mappingDiff"
import { ApiRequestError, createMappingVersion, postMappingDryRun } from "@/services/api"
import type { DryRunResult, MappingPayload, MappingRule, MappingVersion } from "@/types"

export interface SaveBlockingError {
  label: string
  message: string
}

/** Resultado de "recarregar a versão atual" depois do 409. */
export type ReloadCurrentResult = { ok: true } | { ok: false; message?: string }

interface SaveModalProps {
  open: boolean
  onClose: () => void
  mappingId: string
  /** Payload da versão atual (null = mapping ainda sem versão). */
  currentPayload?: MappingPayload | null
  /** Legado: regras atuais (usadas se `currentPayload` não vier). */
  currentRules?: MappingRule[]
  /** @deprecated o diff usa `draftPayload`. */
  draftRules?: MappingRule[]
  /** Payload v2 (dict com preprocess+rules) a ser persistido. */
  draftPayload: MappingPayload
  /** Número da versão atual (null = sem versão). */
  currentVersionNumber: number | null
  /** id da versão sobre a qual o rascunho foi feito (concorrência otimista). */
  baseVersionId?: string | null
  onSuccess: (version?: MappingVersion) => void
  /**
   * 409: recarrega o mapping (o rascunho fica). Devolve se a recarga trouxe
   * de fato a versão nova; `{ ok: false }` (ou exceção) mantém o conflito e
   * mostra erro com nova tentativa. `void` = sucesso (contrato antigo).
   */
  onReloadCurrent?: () => Promise<ReloadCurrentResult | void> | ReloadCurrentResult | void
  /** Erro de DSL apontando uma regra (`rules[i]`) — abre a regra culpada. */
  onInvalidRule?: (index: number) => void
  /** Campos inválidos do rascunho — bloqueiam o salvar. */
  blockingErrors?: SaveBlockingError[]
  /** Coordenadas para a estatística sobre N amostras. */
  vendor?: string
  eventType?: string
  organizationId?: number | null
  /** `false` quando não há tenant para ler amostras (admin global sem org). */
  canSimulate?: boolean
  /** @deprecated a estatística é calculada aqui, sobre N amostras. */
  dryRunFailRatio?: number
}

const MIN_COMMIT_MESSAGE_LEN = 10
const STAT_SAMPLE_LIMIT = 100
const DSL_RULE_INDEX = /rules\[(\d+)\]/

export const SaveModal: React.FC<SaveModalProps> = ({
  open,
  onClose,
  mappingId,
  currentPayload,
  currentRules,
  draftPayload,
  currentVersionNumber,
  baseVersionId = null,
  onSuccess,
  onReloadCurrent,
  onInvalidRule,
  blockingErrors = [],
  vendor,
  eventType,
  organizationId,
  canSimulate = true,
}) => {
  const { t } = useTranslation("mappings")
  const [commitMessage, setCommitMessage] = useState("")
  const [isSaving, setIsSaving] = useState(false)
  const [saveError, setSaveError] = useState<{ message: string; ruleIndex?: number } | null>(null)
  const [conflict, setConflict] = useState(false)
  const [reloading, setReloading] = useState(false)
  const [reloadedNotice, setReloadedNotice] = useState(false)
  const [reloadError, setReloadError] = useState<string | null>(null)
  const [commitError, setCommitError] = useState<string | null>(null)
  const [showDiffModal, setShowDiffModal] = useState(false)

  const before = useMemo(
    () => currentPayload ?? (currentRules ? { rules: currentRules, preprocess: [] } : null),
    [currentPayload, currentRules],
  )
  const after = draftPayload
  const diff = useMemo(() => computePayloadDiff(before, after), [before, after])

  // ── Estatística sobre N amostras recentes ─────────────────────────────────
  const [stat, setStat] = useState<{ loading: boolean; result: DryRunResult | null; error: string | null }>({
    loading: false,
    result: null,
    error: null,
  })
  useEffect(() => {
    if (!open || !canSimulate || !vendor || !eventType || after.rules.length === 0) return
    const controller = new AbortController()
    setStat({ loading: true, result: null, error: null })
    postMappingDryRun(
      {
        rules: after.rules,
        preprocess: after.preprocess,
        vendor,
        event_type: eventType,
        limit: STAT_SAMPLE_LIMIT,
        organization_id: organizationId ?? undefined,
      },
      { signal: controller.signal },
    )
      .then((result) => setStat({ loading: false, result, error: null }))
      .catch((e: unknown) => {
        if (e instanceof Error && e.name === "AbortError") return
        setStat({ loading: false, result: null, error: e instanceof Error ? e.message : String(e) })
      })
    return () => controller.abort()
  }, [open, canSimulate, vendor, eventType, organizationId, after])

  const statResult = stat.result
  const failRatio = statResult && statResult.sample_size > 0 ? statResult.fail_count / statResult.sample_size : 0
  const hasHighFailRate = !!statResult && statResult.sample_size > 0 && failRatio > 0.5

  function handleClose() {
    if (isSaving) return
    setCommitMessage("")
    setSaveError(null)
    setCommitError(null)
    setConflict(false)
    setReloadedNotice(false)
    setReloadError(null)
    onClose()
  }

  function validateCommit(msg: string): string | null {
    if (!msg.trim()) return t("saveModal.commitRequired")
    if (msg.trim().length < MIN_COMMIT_MESSAGE_LEN) return t("saveModal.commitTooShort", { min: MIN_COMMIT_MESSAGE_LEN })
    return null
  }

  async function handleSave() {
    if (blockingErrors.length > 0) return
    const err = validateCommit(commitMessage)
    if (err) {
      setCommitError(err)
      return
    }
    setCommitError(null)
    setSaveError(null)
    setConflict(false)
    setReloadError(null)
    setIsSaving(true)
    try {
      const version = await createMappingVersion(mappingId, {
        rules: draftPayload,
        commit_message: commitMessage.trim(),
        base_version_id: baseVersionId,
      })
      setCommitMessage("")
      onSuccess(version)
    } catch (e: unknown) {
      if (e instanceof ApiRequestError && e.statusCode === 409 && e.code === "mapping.stale_base") {
        setConflict(true)
      } else {
        const message = e instanceof Error ? e.message : t("saveModal.unknownError")
        const match = e instanceof ApiRequestError && e.code === "mapping.invalid_dsl" ? DSL_RULE_INDEX.exec(message) : null
        setSaveError({ message, ruleIndex: match ? Number(match[1]) : undefined })
      }
    } finally {
      setIsSaving(false)
    }
  }

  async function handleReloadAfterConflict() {
    setReloading(true)
    setReloadError(null)
    try {
      const result = await onReloadCurrent?.()
      if (result && !result.ok) {
        // Recarga falhou (ou não trouxe versão nova): o conflito continua e
        // salvar de novo daria 409 — nada de anunciar sucesso.
        setReloadError(result.message || t("saveModal.conflict.reloadFailed"))
        return
      }
      setConflict(false)
      setReloadedNotice(true)
      setShowDiffModal(true)
    } catch (e: unknown) {
      setReloadError(e instanceof Error && e.message ? e.message : t("saveModal.conflict.reloadFailed"))
    } finally {
      setReloading(false)
    }
  }

  const fromLabel = currentVersionNumber != null ? `v${currentVersionNumber}` : t("saveModal.noVersion")
  const blocked = blockingErrors.length > 0

  return (
    <>
      <Modal
        open={open}
        onClose={handleClose}
        title={t("saveModal.title")}
        size="lg"
        closeOnOverlayClick={!isSaving}
        closeOnEscape={!isSaving}
      >
        <div data-testid="save-modal" className="flex flex-col gap-5">
          <Notice variant="warning" title={t("saveModal.scope.title")} data-testid="save-scope">
            {t("saveModal.scope.description")}
          </Notice>

          {conflict && (
            <Notice
              variant="danger"
              title={t("saveModal.conflict.title")}
              announce="action"
              data-testid="save-conflict"
              action={
                onReloadCurrent && (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={handleReloadAfterConflict}
                    loading={reloading}
                    data-testid="save-conflict-reload"
                  >
                    {reloadError ? t("saveModal.conflict.retryReload") : t("saveModal.conflict.reload")}
                  </Button>
                )
              }
            >
              {t("saveModal.conflict.description")}
              {reloadError && (
                <p className="mt-2 font-medium" role="alert" data-testid="save-conflict-reload-error">
                  {reloadError}
                </p>
              )}
            </Notice>
          )}

          {reloadedNotice && !conflict && (
            <Notice variant="info" announce="action" data-testid="save-conflict-reloaded">
              {t("saveModal.conflict.reloaded", { version: fromLabel })}
            </Notice>
          )}

          {saveError && (
            <Notice
              variant="danger"
              title={t("saveModal.saveErrorTitle")}
              announce="action"
              action={
                saveError.ruleIndex !== undefined && onInvalidRule ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={() => {
                      onInvalidRule(saveError.ruleIndex!)
                      handleClose()
                    }}
                  >
                    {t("saveModal.openInvalidRule", { position: saveError.ruleIndex + 1 })}
                  </Button>
                ) : undefined
              }
            >
              {saveError.message}
            </Notice>
          )}

          {blocked && (
            <Notice variant="danger" title={t("saveModal.blocked.title", { count: blockingErrors.length })} data-testid="save-blocked">
              <ul className="mt-1 list-disc pl-4">
                {blockingErrors.slice(0, 8).map((e, i) => (
                  <li key={i}>
                    <strong>{e.label}</strong>: {e.message}
                  </li>
                ))}
              </ul>
            </Notice>
          )}

          {/* Estatística sobre N amostras — separada do envelope de uma amostra. */}
          <section className="flex flex-col gap-1" aria-live="polite" data-testid="save-sample-stat">
            <h3 className="text-sm font-semibold text-text">{t("saveModal.stat.heading")}</h3>
            {!canSimulate ? (
              <p className="text-xs text-text-secondary">{t("saveModal.stat.pickOrg")}</p>
            ) : stat.loading ? (
              <LoadingSpinner size="sm" text={t("saveModal.stat.loading")} />
            ) : stat.error ? (
              <p className="text-xs text-danger-700">{t("saveModal.stat.error", { message: stat.error })}</p>
            ) : statResult ? (
              statResult.sample_size === 0 ? (
                <p className="text-xs text-text-secondary">{t("saveModal.stat.noSamples")}</p>
              ) : (
                <p className="text-sm text-text">
                  {t("saveModal.stat.summary", {
                    count: statResult.sample_size,
                    ok: statResult.ok_count,
                    failed: statResult.fail_count,
                  })}
                </p>
              )
            ) : null}
            {hasHighFailRate && (
              <Notice variant="warning" title={t("saveModal.highFailRate.title")} data-testid="save-high-fail">
                {t("saveModal.highFailRate.description", {
                  failed: statResult!.fail_count,
                  count: statResult!.sample_size,
                })}
              </Notice>
            )}
          </section>

          <section className="flex flex-col gap-3">
            <div className="flex items-center justify-between">
              <h3 className="text-sm font-semibold text-text">{t("saveModal.diffSummary", { from: fromLabel })}</h3>
              {diff.hasChanges && (
                <Button variant="ghost" size="xs" onClick={() => setShowDiffModal(true)} type="button" data-testid="save-view-diff">
                  {t("saveModal.viewFullDiff")}
                </Button>
              )}
            </div>
            {!diff.hasChanges ? (
              <Notice variant="info">{t("saveModal.noChanges")}</Notice>
            ) : (
              <div className="flex flex-wrap gap-3 text-sm" data-testid="save-diff-summary">
                {diff.added.length > 0 && (
                  <span className="font-medium text-success-700">+{t("saveModal.diffAdded", { count: diff.added.length })}</span>
                )}
                {diff.removed.length > 0 && (
                  <span className="font-medium text-danger-700">-{t("saveModal.diffRemoved", { count: diff.removed.length })}</span>
                )}
                {diff.modified.length > 0 && (
                  <span className="font-medium text-warning-700">~{t("saveModal.diffModified", { count: diff.modified.length })}</span>
                )}
                {diff.reordered && <span className="font-medium text-text-secondary">{t("saveModal.diffReordered")}</span>}
                {diff.preprocess.changed && (
                  <span className="font-medium text-text-secondary">{t("saveModal.diffPreprocess")}</span>
                )}
              </div>
            )}
          </section>

          <Textarea
            label={t("saveModal.commitMessageLabel")}
            required
            rows={3}
            placeholder={t("saveModal.commitMessagePlaceholder")}
            value={commitMessage}
            onChange={(e) => {
              setCommitMessage(e.target.value)
              if (commitError) setCommitError(null)
            }}
            error={commitError ?? undefined}
            disabled={isSaving}
            data-testid="commit-message-input"
          />

          <div className="flex justify-end gap-3 border-t border-border pt-4">
            <Button variant="outline" onClick={handleClose} disabled={isSaving} type="button">
              {t("common:actions.cancel")}
            </Button>
            <Button
              variant="primary"
              onClick={handleSave}
              loading={isSaving}
              disabled={blocked || conflict}
              data-testid="confirm-save"
              type="button"
            >
              {t("saveModal.confirmSave")}
            </Button>
          </div>
        </div>
      </Modal>

      {showDiffModal && (
        <MappingDiffModal
          open={showDiffModal}
          onClose={() => setShowDiffModal(false)}
          diff={diff}
          versionLabel={t("saveModal.diffVersionLabel", { from: fromLabel })}
        />
      )}
    </>
  )
}

export default SaveModal
