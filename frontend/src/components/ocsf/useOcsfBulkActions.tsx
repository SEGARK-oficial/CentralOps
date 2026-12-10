/**
 * Lote da Governança OCSF (`POST /ocsf/policies/bulk`):
 *   - Aplicar modo a N organizações — lista atual → novo, soma dos inválidos
 *     medidos, frase digitada para `fail_closed`;
 *   - Voltar ao padrão global — mostra o padrão vigente;
 *   - Abrir quarentena das afetadas — navegação filtrada (a quarentena só
 *     filtra UMA integração; com várias, a ação explica e fica desabilitada).
 * Resultado por organização, com "Tentar as que falharam".
 */
import type React from "react"
import { useCallback, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { useNavigate } from "react-router-dom"
import { ArchiveIcon, RotateCcwIcon, SlidersHorizontalIcon } from "lucide-react"
import * as api from "@/services/api"
import type { BulkAction } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { Select } from "@/components/ui/Select/Select"
import { chunkedToBulkResult, defaultBulkErrorMessage, runChunkedBulk, type BulkResult } from "@/lib/bulk"
import type { OcsfEnforcementMode } from "@/types"
import { OCSF_MODES, affectedIntegrations, validationQuarantineLink, type OcsfOrgRow } from "./ocsfModel"

type BulkKind = "apply" | "reset"
const NAME_PREVIEW = 8

interface Outcome {
  kind: BulkKind
  mode: OcsfEnforcementMode | null
  result: BulkResult<number>
  unchanged: number
}

export interface UseOcsfBulkActionsParams {
  selectedRows: OcsfOrgRow[]
  rowsById: ReadonlyMap<number, OcsfOrgRow>
  validationEnabled: boolean
  globalDefault: OcsfEnforcementMode
  windowHours: number
  canOpenQuarantine: boolean
  keepSelected: (ids: number[]) => void
  onDone: () => void
}

export function useOcsfBulkActions({
  selectedRows,
  rowsById,
  validationEnabled,
  globalDefault,
  windowHours,
  canOpenQuarantine,
  keepSelected,
  onDone,
}: UseOcsfBulkActionsParams): { actions: BulkAction[]; dialog: React.ReactNode; notice: React.ReactNode } {
  const { t } = useTranslation("ocsf")
  const navigate = useNavigate()
  const [confirm, setConfirm] = useState<{ kind: BulkKind; ids: number[] } | null>(null)
  const [mode, setMode] = useState<OcsfEnforcementMode>("quarantine")
  const [running, setRunning] = useState<BulkKind | null>(null)
  const [outcome, setOutcome] = useState<Outcome | null>(null)

  const modeLabel = useCallback((m: OcsfEnforcementMode) => t(`modes.${m}`), [t])
  const nameOf = useCallback((id: number) => rowsById.get(id)?.name ?? `#${id}`, [rowsById])

  const execute = useCallback(
    async (kind: BulkKind, ids: number[], target: OcsfEnforcementMode | null) => {
      setRunning(kind)
      setOutcome(null)
      try {
        // Blocos de até 500; falha de um bloco inteiro vira falha por item.
        const out = await runChunkedBulk(ids, (chunk) => api.bulkSetOcsfPolicies(chunk, target))
        const result = chunkedToBulkResult(ids, out)
        setOutcome({ kind, mode: target, result, unchanged: out.unchanged })
        keepSelected(result.failed.map((f) => f.id))
      } catch (err) {
        const message = defaultBulkErrorMessage(err)
        setOutcome({ kind, mode: target, unchanged: 0, result: { succeeded: [], failed: ids.map((id) => ({ id, error: message })), skipped: [] } })
      } finally {
        setRunning(null)
        onDone()
      }
    },
    [keepSelected, onDone],
  )

  const ids = selectedRows.map((r) => r.id)
  const busy = running != null
  const validationReason = validationEnabled ? undefined : t("validationDisabled.controlReason")
  const affected = useMemo(() => affectedIntegrations(selectedRows), [selectedRows])
  const quarantineReason = !canOpenQuarantine
    ? t("bulk.needsQuarantineRead")
    : affected.length === 0
      ? t("bulk.quarantineNone")
      : affected.length > 1
        ? t("bulk.quarantineMany")
        : undefined

  const actions: BulkAction[] = [
    {
      key: "apply",
      label: t("bulk.applyMode"),
      icon: <SlidersHorizontalIcon size={14} />,
      onClick: () => {
        setMode("quarantine")
        setConfirm({ kind: "apply", ids })
      },
      disabled: !validationEnabled || busy,
      disabledReason: validationReason,
      loading: running === "apply",
      "data-testid": "ocsf-bulk-apply",
    },
    {
      key: "reset",
      label: t("bulk.resetToDefault"),
      icon: <RotateCcwIcon size={14} />,
      onClick: () => setConfirm({ kind: "reset", ids }),
      disabled: !validationEnabled || busy,
      disabledReason: validationReason,
      loading: running === "reset",
      "data-testid": "ocsf-bulk-reset",
    },
    {
      key: "quarantine",
      label: t("bulk.openQuarantine"),
      icon: <ArchiveIcon size={14} />,
      onClick: () => {
        if (affected.length === 1) navigate(validationQuarantineLink(affected[0].integration_id))
      },
      disabled: quarantineReason != null,
      disabledReason: quarantineReason,
      "data-testid": "ocsf-bulk-quarantine",
    },
  ]

  const confirmRows = (confirm?.ids ?? []).map((id) => rowsById.get(id)).filter((r): r is OcsfOrgRow => r != null)
  const preview = confirmRows.slice(0, NAME_PREVIEW)
  const more = confirmRows.length - preview.length

  let dialog: React.ReactNode = null
  if (confirm?.kind === "apply") {
    const measured = confirmRows.filter((r) => r.measured)
    const invalidSum = measured.reduce((s, r) => s + r.invalid, 0)
    const notMeasured = confirmRows.length - measured.length
    const failClosed = mode === "fail_closed"
    dialog = (
      <ConfirmDialog
        open
        title={t("bulk.apply.title", { count: confirmRows.length })}
        confirmLabel={t("bulk.apply.confirm")}
        confirmVariant={failClosed ? "danger" : "primary"}
        typedConfirmation={failClosed ? t("bulk.apply.typedPhrase") : undefined}
        loading={busy}
        data-testid="ocsf-bulk-dialog"
        onClose={() => setConfirm(null)}
        onConfirm={async () => {
          const c = confirm
          setConfirm(null)
          await execute("apply", c.ids, mode)
        }}
        description={
          <div className="space-y-3">
            <Select
              label={t("bulk.apply.modeLabel")}
              options={OCSF_MODES.map((m) => ({ value: m, label: modeLabel(m) }))}
              value={mode}
              onChange={(v) => setMode(v as OcsfEnforcementMode)}
              data-testid="ocsf-bulk-mode"
            />
            <p className="text-text-tertiary">{t(`modes.${mode}_hint`)}</p>
            <div>
              <p className="font-medium text-text">{t("bulk.itemsLabel")}</p>
              <ul className="mt-1 list-disc pl-5" data-testid="ocsf-bulk-items">
                {preview.map((r) => (
                  <li key={r.id}>
                    {r.mode === mode
                      ? t("bulk.apply.unchanged", { org: r.name, mode: modeLabel(mode) })
                      : t("bulk.apply.item", { org: r.name, from: modeLabel(r.mode), to: modeLabel(mode) })}
                  </li>
                ))}
                {more > 0 && <li>{t("bulk.moreItems", { count: more })}</li>}
              </ul>
            </div>
            {measured.length > 0 && (
              <p data-testid="ocsf-bulk-invalid-sum">
                {t("bulk.apply.invalidSum", { count: invalidSum, hours: windowHours })}
              </p>
            )}
            {notMeasured > 0 && <p className="text-text-tertiary">{t("bulk.apply.notMeasured", { count: notMeasured })}</p>}
            {failClosed && <p className="font-medium text-danger-700">{t("review.failClosedWarning")}</p>}
          </div>
        }
      />
    )
  } else if (confirm?.kind === "reset") {
    const failClosed = globalDefault === "fail_closed"
    dialog = (
      <ConfirmDialog
        open
        title={t("bulk.reset.title", { count: confirmRows.length })}
        confirmLabel={t("bulk.reset.confirm")}
        confirmVariant={failClosed ? "danger" : "primary"}
        typedConfirmation={failClosed ? t("bulk.apply.typedPhrase") : undefined}
        loading={busy}
        data-testid="ocsf-bulk-dialog"
        onClose={() => setConfirm(null)}
        onConfirm={async () => {
          const c = confirm
          setConfirm(null)
          await execute("reset", c.ids, null)
        }}
        description={
          <div className="space-y-3">
            <p>{t("bulk.reset.description", { mode: modeLabel(globalDefault) })}</p>
            <p className="text-text-tertiary">{t(`modes.${globalDefault}_hint`)}</p>
            <ul className="list-disc pl-5" data-testid="ocsf-bulk-items">
              {preview.map((r) => (
                <li key={r.id}>
                  {r.isDefault
                    ? t("bulk.apply.unchanged", { org: r.name, mode: t("globalDefault") })
                    : t("bulk.apply.item", { org: r.name, from: modeLabel(r.mode), to: modeLabel(globalDefault) })}
                </li>
              ))}
              {more > 0 && <li>{t("bulk.moreItems", { count: more })}</li>}
            </ul>
          </div>
        }
      />
    )
  }

  let notice: React.ReactNode = null
  if (outcome) {
    const ok = outcome.result.succeeded.length
    const failed = outcome.result.failed.length
    const changed = Math.max(0, ok - outcome.unchanged)
    const title = [
      t("bulk.results.applied", { count: changed }),
      outcome.unchanged > 0 ? t("bulk.results.unchanged", { count: outcome.unchanged }) : null,
      failed > 0 ? t("bulk.results.failed", { count: failed }) : null,
    ]
      .filter(Boolean)
      .join(" ")
    notice = (
      <div data-testid="ocsf-bulk-outcome">
        <BulkResultNotice
          result={outcome.result}
          getItemLabel={nameOf}
          title={title}
          retrying={running === outcome.kind}
          onRetryFailed={
            failed > 0 ? () => void execute(outcome.kind, outcome.result.failed.map((f) => f.id), outcome.mode) : undefined
          }
          onDismiss={() => setOutcome(null)}
        />
      </div>
    )
  }

  return { actions, dialog, notice }
}
