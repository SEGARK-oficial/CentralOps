/**
 * /admin/ocsf — Governança OCSF.
 *
 * Tarefa: o admin decide, por organização, o que o pipeline faz com evento
 * OCSF inválido, olhando quantos inválidos cada organização gera, e sai
 * sabendo o que mudou, para quem e por quem.
 *
 * Uma tabela por organização (evidência + decisão na mesma linha), mudança só
 * por rascunho + revisão, "Voltar ao padrão global", lote, e a taxa de inválidos
 * medida em qualquer modo, inclusive antes de reter o primeiro evento.
 */
import type React from "react"
import { useCallback, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { RefreshCcwIcon, ShieldCheckIcon } from "lucide-react"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { OcsfOrgTable } from "@/components/ocsf/OcsfOrgTable"
import { DEFAULT_RATE_DAYS, DEFAULT_WINDOW_HOURS, buildOrgRows, type OcsfOrgRow } from "@/components/ocsf/ocsfModel"
import { useOcsfBulkActions } from "@/components/ocsf/useOcsfBulkActions"
import { useOcsfPolicyActions } from "@/components/ocsf/useOcsfPolicyActions"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { usePermission } from "@/hooks/usePermission"
import { formatDateTime } from "@/lib/intl"
import * as api from "@/services/api"
import type { OcsfEnforcementMode } from "@/types"

const timeOpts = { hour: "2-digit", minute: "2-digit", second: "2-digit" } as const
const VALIDATION_OFF_ID = "ocsf-validation-off"

export const OcsfGovernancePage: React.FC = () => {
  const { t } = useTranslation("ocsf")
  const canOpenQuarantine = usePermission("quarantine.read")

  const policies = useAsyncResource((signal) => api.listOcsfPolicies({ signal }), [])
  const compliance = useAsyncResource(
    (signal) => api.getOcsfCompliance({ groupBy: "organization", sort: "invalid_desc" }, { signal }),
    [],
  )

  const refreshAll = useCallback(() => {
    void policies.refetch()
    void compliance.refetch()
  }, [compliance, policies])

  const comp = compliance.data
  const validationEnabled = comp?.validation_enabled ?? true
  const globalDefault: OcsfEnforcementMode = comp?.global_default ?? "tag_and_pass"
  const windowHours = comp?.window_hours ?? DEFAULT_WINDOW_HOURS
  const rateDays = comp?.days ?? DEFAULT_RATE_DAYS

  const rows = useMemo(() => buildOrgRows(policies.data ?? [], comp), [comp, policies.data])
  const rowsById = useMemo(() => new Map(rows.map((r) => [r.id, r])), [rows])

  // ── Rascunhos (o select nunca grava direto) ───────────────────────────────
  const [drafts, setDrafts] = useState<Map<number, OcsfEnforcementMode>>(() => new Map())
  const setDraft = useCallback((orgId: number, mode: OcsfEnforcementMode | null) => {
    setDrafts((prev) => {
      const next = new Map(prev)
      if (mode == null) next.delete(orgId)
      else next.set(orgId, mode)
      return next
    })
  }, [])
  const clearDraft = useCallback((orgId: number) => setDraft(orgId, null), [setDraft])

  const single = useOcsfPolicyActions({ globalDefault, windowHours, rateDays, onSaved: refreshAll, clearDraft })

  // ── Linhas expandidas ─────────────────────────────────────────────────────
  const [expanded, setExpanded] = useState<Set<number>>(() => new Set())
  const toggleExpanded = useCallback((row: OcsfOrgRow) => {
    setExpanded((prev) => {
      const next = new Set(prev)
      if (next.has(row.id)) next.delete(row.id)
      else next.add(row.id)
      return next
    })
  }, [])

  // ── Seleção e lote ────────────────────────────────────────────────────────
  const getId = useCallback((r: OcsfOrgRow) => r.id, [])
  const bulk = useBulkSelection<OcsfOrgRow, number>({ visibleItems: rows, getId })
  const selectedRows = useMemo(
    () => [...bulk.selected].map((id) => rowsById.get(id)).filter((r): r is OcsfOrgRow => r != null),
    [bulk.selected, rowsById],
  )
  const { setSelection } = bulk
  const keepSelected = useCallback((ids: number[]) => setSelection(ids), [setSelection])
  const bulkActions = useOcsfBulkActions({
    selectedRows,
    rowsById,
    validationEnabled,
    globalDefault,
    windowHours,
    canOpenQuarantine,
    keepSelected,
    onDone: refreshAll,
  })
  const selection = { ...bulk.tableSelection, getRowLabel: (r: OcsfOrgRow) => r.name }

  const isInitialLoading = (policies.isInitialLoading || compliance.isInitialLoading) && !(policies.data && comp)
  const isRefreshing = policies.isRefreshing || compliance.isRefreshing
  const loadError = policies.error ?? compliance.error
  const hasData = policies.data != null && comp != null
  const dataTime = comp?.generated_at ? formatDateTime(comp.generated_at, timeOpts) : null

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("title")}
        actions={
          <div className="flex flex-wrap items-center gap-3">
            {dataTime && (
              <p className="text-xs text-text-tertiary" data-testid="ocsf-data-time">
                {t("summary.dataAt", { time: dataTime })}
              </p>
            )}
            <Button
              variant="secondary"
              leftIcon={<RefreshCcwIcon size={16} />}
              loading={isRefreshing}
              onClick={refreshAll}
              data-testid="ocsf-refresh"
            >
              {t("refresh")}
            </Button>
          </div>
        }
      />

      {isInitialLoading ? (
        <div className="flex justify-center py-12">
          <LoadingSpinner />
        </div>
      ) : !hasData ? (
        <ErrorState title={t("loadError")} message={loadError?.message ?? t("loadError")} onRetry={refreshAll} />
      ) : (
        <>
          {!validationEnabled && (
            <Notice variant="warning" title={t("validationDisabled.title")} id={VALIDATION_OFF_ID} data-testid="ocsf-validation-off">
              {t("validationDisabled.body")}
            </Notice>
          )}

          {loadError && (
            // Atualização falhou com dados na tela: mantém a tabela e avisa.
            <Notice variant="warning" data-testid="ocsf-refresh-error">
              {t("loadError")} {loadError.message}
            </Notice>
          )}

          {single.feedback}
          {bulkActions.notice}

          <p className="flex flex-wrap items-center gap-x-2 text-sm text-text-secondary" data-testid="ocsf-summary">
            <span>{validationEnabled ? t("summary.validationOn") : t("summary.validationOff")}</span>
            <span aria-hidden="true">·</span>
            <span>{t("summary.version", { version: comp.ocsf_version })}</span>
            <span aria-hidden="true">·</span>
            <span data-testid="ocsf-global-default">{t("summary.globalDefault", { mode: t(`modes.${globalDefault}`) })}</span>
            <span aria-hidden="true">·</span>
            <span>{t("summary.organizations", { count: rows.length })}</span>
          </p>

          <Card>
            <section aria-labelledby="ocsf-table-heading" className="space-y-3">
              <div>
                <h2 id="ocsf-table-heading" className="text-lg font-semibold text-text">
                  {t("table.title")}
                </h2>
                <p className="text-sm text-text-secondary">{t("table.description")}</p>
              </div>

              {bulk.selected.size > 0 && (
                <div className="sticky top-2 z-20">
                  <BulkActionBar
                    count={selectedRows.length}
                    selectionLabel={t("bulk.selected", { count: selectedRows.length })}
                    outOfScopeCount={bulk.outOfScopeCount}
                    actions={bulkActions.actions}
                    onClear={bulk.clearSelection}
                  />
                </div>
              )}

              {rows.length === 0 ? (
                <EmptyState icon={<ShieldCheckIcon size={28} />} title={t("table.empty")} />
              ) : (
                <OcsfOrgTable
                  rows={rows}
                  validationEnabled={validationEnabled}
                  windowHours={windowHours}
                  rateDays={rateDays}
                  drafts={drafts}
                  onDraftChange={(row, mode) => setDraft(row.id, mode)}
                  onReview={(row) => {
                    const to = drafts.get(row.id)
                    if (to) single.requestChange(row, to)
                  }}
                  onReset={single.requestReset}
                  selection={selection}
                  expanded={expanded}
                  onToggleExpanded={toggleExpanded}
                  refreshing={isRefreshing}
                  savingOrgId={single.savingOrgId}
                  canOpenQuarantine={canOpenQuarantine}
                  disabledReasonId={validationEnabled ? undefined : VALIDATION_OFF_ID}
                />
              )}
            </section>
          </Card>
        </>
      )}

      {single.dialog}
      {bulkActions.dialog}
    </div>
  )
}

export default OcsfGovernancePage
