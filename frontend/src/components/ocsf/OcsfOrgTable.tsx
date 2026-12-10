/**
 * Tabela por organização da Governança OCSF: evidência (inválidos medidos) e
 * decisão (modo) na mesma linha. O select só altera um RASCUNHO; gravar exige
 * "Revisar mudança" (o pai abre o ConfirmDialog). Linha expansível com as
 * integrações da organização e o link filtrado para a quarentena.
 */
import type React from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router-dom"
import { Button } from "@/components/ui/Button/Button"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import type { DataTableSelection } from "@/components/ui/DataTable/DataTable"
import { HelpTooltip } from "@/components/ui/HelpTooltip"
import { Select } from "@/components/ui/Select/Select"
import { formatDateTime, formatNumber, formatRelativeTime } from "@/lib/intl"
import type { OcsfEnforcementMode, TableColumn } from "@/types"
import { OCSF_MODES, actorLabel, validationQuarantineLink, type OcsfOrgRow } from "./ocsfModel"

/** Modo como TEXTO neutro (é configuração, não estado); matiz só em "Descartar". */
export const OcsfModeText: React.FC<{ mode: OcsfEnforcementMode; className?: string }> = ({ mode, className }) => {
  const { t } = useTranslation("ocsf")
  return (
    <span
      className={`${mode === "fail_closed" ? "font-medium text-danger-700" : "text-text"} ${className ?? ""}`}
      data-mode={mode}
    >
      {t(`modes.${mode}`)}
    </span>
  )
}

export interface OcsfOrgTableProps {
  rows: OcsfOrgRow[]
  validationEnabled: boolean
  windowHours: number
  drafts: ReadonlyMap<number, OcsfEnforcementMode>
  onDraftChange: (row: OcsfOrgRow, mode: OcsfEnforcementMode | null) => void
  onReview: (row: OcsfOrgRow) => void
  onReset: (row: OcsfOrgRow) => void
  selection: DataTableSelection<OcsfOrgRow, number>
  expanded: ReadonlySet<number>
  onToggleExpanded: (row: OcsfOrgRow) => void
  refreshing: boolean
  /** Organização com gravação em andamento (controles da linha travados). */
  savingOrgId: number | null
  canOpenQuarantine: boolean
  /** id do elemento que explica por que os controles estão desabilitados. */
  disabledReasonId?: string
}

export const OcsfOrgTable: React.FC<OcsfOrgTableProps> = ({
  rows,
  validationEnabled,
  windowHours,
  drafts,
  onDraftChange,
  onReview,
  onReset,
  selection,
  expanded,
  onToggleExpanded,
  refreshing,
  savingOrgId,
  canOpenQuarantine,
  disabledReasonId,
}) => {
  const { t } = useTranslation("ocsf")
  const modeOptions = OCSF_MODES.map((m) => ({ value: m, label: t(`modes.${m}`) }))
  const controlsDisabled = !validationEnabled
  // Sem validação no servidor, a causa de "não medido" é ela — não o modo.
  const notMeasuredLabel = validationEnabled ? t("table.notMeasured") : t("table.notMeasuredValidationOff")

  const invalidCell = (row: OcsfOrgRow) => {
    if (!row.measured) {
      return (
        <span className="text-text-secondary" data-testid={`ocsf-not-measured-${row.id}`}>
          {notMeasuredLabel}
        </span>
      )
    }
    const affected = row.integrationItems.filter((i) => i.invalid_quarantined_24h > 0)
    const value = formatNumber(row.invalid)
    // A quarentena filtra uma integração por vez: a soma só vira link quando há
    // uma integração afetada; com várias, os links ficam na linha expandida.
    if (row.invalid > 0 && affected.length === 1 && canOpenQuarantine) {
      const only = affected[0]
      return (
        <Link
          to={validationQuarantineLink(only.integration_id)}
          className="font-medium text-danger-700 underline-offset-2 hover:underline"
          aria-label={t("table.openQuarantineFor", {
            count: row.invalid,
            name: only.integration_name ?? `#${only.integration_id}`,
          })}
          data-testid={`ocsf-invalid-link-${row.id}`}
        >
          {value}
        </Link>
      )
    }
    return (
      <span className={row.invalid > 0 ? "font-medium text-danger-700" : "text-text"} data-testid={`ocsf-invalid-${row.id}`}>
        {value}
      </span>
    )
  }

  const columns: TableColumn<OcsfOrgRow>[] = [
    {
      key: "organization",
      dataIndex: "name",
      title: t("table.columns.organization"),
      render: (_: unknown, row) => <span className="font-medium text-text">{row.name}</span>,
    },
    {
      key: "mode",
      dataIndex: "mode",
      title: t("table.columns.mode"),
      render: (_: unknown, row) => (
        <div className="flex flex-col" data-testid={`ocsf-mode-cell-${row.id}`}>
          <OcsfModeText mode={row.mode} />
          <span className="text-xs text-text-tertiary">{row.isDefault ? t("globalDefault") : t("table.explicit")}</span>
        </div>
      ),
    },
    {
      key: "integrations",
      dataIndex: "integrations",
      title: t("table.columns.integrations"),
      numeric: true,
      render: (value: number) => formatNumber(value),
    },
    {
      key: "invalid",
      dataIndex: "invalid",
      numeric: true,
      // Coluna NÃO ordenável: o HelpTooltip pode ficar no título (sem botão dentro de botão).
      title: (
        <span className="inline-flex items-center gap-1">
          {t("table.columns.invalid", { hours: windowHours })}
          <HelpTooltip label={t("table.columns.invalid", { hours: windowHours })} description={t("table.invalidHelp", { hours: windowHours })} />
        </span>
      ),
      render: (_: unknown, row) => invalidCell(row),
    },
    {
      key: "changed",
      dataIndex: "updatedAt",
      title: t("table.columns.changed"),
      className: "hidden lg:table-cell",
      render: (_: unknown, row) => {
        if (!row.updatedAt) return <span className="text-text-tertiary">{t("table.never")}</span>
        const who = actorLabel(row.updatedBy) ?? t("table.unknownActor")
        return (
          <span className="text-sm text-text-secondary" title={formatDateTime(row.updatedAt)}>
            {t("table.changedBy", { who, when: formatRelativeTime(row.updatedAt) })}
          </span>
        )
      },
    },
    {
      key: "action",
      dataIndex: "id",
      title: t("table.columns.action"),
      render: (_: unknown, row) => {
        const draft = drafts.get(row.id) ?? null
        const saving = savingOrgId === row.id
        const disabled = controlsDisabled || saving
        return (
          <div className="flex flex-wrap items-center gap-2">
            <div className="w-48">
              <Select
                options={modeOptions}
                value={draft ?? row.mode}
                size="sm"
                disabled={disabled}
                aria-label={t("table.modeSelect", { org: row.name })}
                aria-describedby={controlsDisabled ? disabledReasonId : undefined}
                data-testid={`ocsf-mode-${row.id}`}
                onChange={(value) => {
                  const next = value as OcsfEnforcementMode
                  // Escolher o valor atual não é mudança: só limpa o rascunho.
                  onDraftChange(row, next === row.mode ? null : next)
                }}
              />
            </div>
            {draft && (
              <>
                <span className="sr-only" data-testid={`ocsf-draft-${row.id}`}>
                  {t("table.draftLabel", { org: row.name, from: t(`modes.${row.mode}`), to: t(`modes.${draft}`) })}
                </span>
                <Button size="sm" variant="primary" onClick={() => onReview(row)} disabled={disabled} data-testid={`ocsf-review-${row.id}`}>
                  {t("table.review")}
                </Button>
                <Button size="sm" variant="ghost" onClick={() => onDraftChange(row, null)} disabled={saving} data-testid={`ocsf-discard-draft-${row.id}`}>
                  {t("table.discardDraft")}
                </Button>
              </>
            )}
            {!draft && !row.isDefault && (
              <Button
                size="sm"
                variant="ghost"
                onClick={() => onReset(row)}
                disabled={disabled}
                aria-label={t("table.resetToDefaultFor", { org: row.name })}
                aria-describedby={controlsDisabled ? disabledReasonId : undefined}
                data-testid={`ocsf-reset-${row.id}`}
              >
                {t("table.resetToDefault")}
              </Button>
            )}
          </div>
        )
      },
    },
  ]

  return (
    <DataTable<OcsfOrgRow, number>
      data={rows}
      columns={columns}
      rowKey="id"
      refreshing={refreshing}
      selection={selection}
      tableAriaLabel={t("table.ariaLabel")}
      emptyMessage={t("table.empty")}
      expandableRow={{
        isExpanded: (row) => expanded.has(row.id),
        onToggle: (row) => onToggleExpanded(row),
        toggleLabel: (row) => t("table.expand", { org: row.name }),
        renderDetail: (row) => (
          <OrgIntegrations
            row={row}
            windowHours={windowHours}
            canOpenQuarantine={canOpenQuarantine}
            notMeasuredLabel={notMeasuredLabel}
          />
        ),
      }}
    />
  )
}

const OrgIntegrations: React.FC<{
  row: OcsfOrgRow
  windowHours: number
  canOpenQuarantine: boolean
  notMeasuredLabel: string
}> = ({ row, windowHours, canOpenQuarantine, notMeasuredLabel }) => {
  const { t } = useTranslation("ocsf")
  if (row.integrationItems.length === 0) {
    return <p className="px-2 py-2 text-sm text-text-secondary">{t("table.noIntegrations")}</p>
  }
  return (
    <table className="w-full text-sm" data-testid={`ocsf-org-integrations-${row.id}`}>
      <thead>
        <tr className="text-left text-text-secondary">
          <th scope="col" className="py-1 pr-4 font-medium">{t("table.integrationColumn")}</th>
          <th scope="col" className="py-1 pr-4 text-right font-medium">{t("table.columns.invalid", { hours: windowHours })}</th>
        </tr>
      </thead>
      <tbody>
        {row.integrationItems.map((it) => {
          const name = it.integration_name ?? `#${it.integration_id}`
          const count = it.invalid_quarantined_24h
          return (
            <tr key={it.integration_id} className="border-t border-border/60">
              <td className="py-1 pr-4 text-text">{name}</td>
              <td className="py-1 pr-4 text-right tabular-nums">
                {!row.measured ? (
                  <span className="text-text-secondary">{notMeasuredLabel}</span>
                ) : count > 0 && canOpenQuarantine ? (
                  <Link
                    to={validationQuarantineLink(it.integration_id)}
                    className="font-medium text-danger-700 underline-offset-2 hover:underline"
                    aria-label={t("table.openQuarantineFor", { count, name })}
                    data-testid={`ocsf-integration-quarantine-link-${it.integration_id}`}
                  >
                    {formatNumber(count)}
                  </Link>
                ) : (
                  formatNumber(count)
                )}
              </td>
            </tr>
          )
        })}
      </tbody>
    </table>
  )
}
