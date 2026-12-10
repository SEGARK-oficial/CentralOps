"use client"

import type React from "react"
import { useId, useMemo } from "react"
import { useTranslation } from "react-i18next"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import type { DataTableSelection } from "@/components/ui/DataTable/selection"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import type { DetectionRead, PaginationConfig, TableColumn } from "@/types"
import { DetectionSeverityBadge, DetectionStatusBadge, sourceLabel } from "./detectionPresentation"

interface DetectionsTableProps {
  detections: DetectionRead[]
  /** Carga inicial (sem linhas) → skeleton. */
  loading?: boolean
  /** Atualização em segundo plano: linhas ficam, `aria-busy`. */
  refreshing?: boolean
  onRowClick: (detection: DetectionRead) => void
  selection?: DataTableSelection<DetectionRead, number>
  /** Paginação do servidor (o total é o do status ativo). */
  pagination?: PaginationConfig
  onPaginationChange?: (pagination: PaginationConfig) => void
}

// R2-5.3: acima disto a lista virtualiza via DataTable (páginas de até 100).
const VIRTUALIZE_THRESHOLD = 60
const MAX_HEIGHT_PX = 640

type TFn = ReturnType<typeof useTranslation>["t"]

/** Nome humano da detecção: regra → chave de deduplicação → "Detecção #id". */
export function detectionDisplayName(t: TFn, d: DetectionRead): string {
  return d.rule_name || d.rule_id || t("detections:list.table.fallbackName", { id: d.id })
}

/** Nome da organização; só cai no id quando o backend não trouxe o nome. */
export function organizationDisplayName(t: TFn, d: Pick<DetectionRead, "organization_id" | "organization_name">): string {
  return d.organization_name || t("detections:list.table.organizationFallback", { id: d.organization_id })
}

/**
 * Célula da regra: botão com aparência de link (abre o detalhe). Alvo é o
 * texto inteiro — sem o "-" de 1 caractere quando a regra não tinha nome — e
 * o nome acessível inclui a organização E o id da detecção: a mesma regra
 * dispara várias vezes no mesmo tenant (dedup diferente), e "regra —
 * organização" se repetiria entre essas linhas na lista de links.
 */
function DetectionRuleButton({ detection, t, onRowClick }: { detection: DetectionRead; t: TFn; onRowClick: (d: DetectionRead) => void }) {
  const name = detectionDisplayName(t, detection)
  return (
    <button
      type="button"
      className="group flex min-h-6 max-w-[320px] flex-col items-start rounded text-left focus-ring"
      aria-label={t("detections:list.table.rowAriaLabel", {
        name,
        organization: organizationDisplayName(t, detection),
        id: detection.id,
      })}
      onClick={() => onRowClick(detection)}
      data-testid={`detection-open-${detection.id}`}
    >
      <TruncatedText
        text={name}
        lines={2}
        interactive={false}
        className="font-medium text-primary-700 underline-offset-2 group-hover:underline"
      />
      {detection.rule_name && detection.rule_id && (
        <span className="font-mono text-xs text-text-tertiary">{detection.rule_id}</span>
      )}
    </button>
  )
}

/**
 * Cartão mobile. Nome acessível = título; o resto (organização, fonte,
 * severidade, status, ocorrências, última vez) é descrição — a mesma
 * informação visível, sem reconstruir uma frase à parte.
 */
function DetectionMobileCard({ detection, t, onRowClick }: { detection: DetectionRead; t: TFn; onRowClick: (d: DetectionRead) => void }) {
  const titleId = useId()
  const metaId = useId()
  const name = detectionDisplayName(t, detection)
  return (
    <button
      type="button"
      className="w-full rounded-xl border border-border bg-surface p-4 text-left transition-colors hover:bg-surface-tertiary/40 focus-ring"
      aria-labelledby={titleId}
      aria-describedby={metaId}
      onClick={() => onRowClick(detection)}
    >
      <div className="flex items-start justify-between gap-2">
        <div id={titleId} className="min-w-0 break-words font-semibold text-text">
          {name}
        </div>
        <DetectionSeverityBadge severityId={detection.severity_id} />
      </div>
      <div id={metaId} className="mt-2 space-y-2">
        <div className="text-xs text-text-secondary">
          {organizationDisplayName(t, detection)}
          <span aria-hidden="true">{" · "}</span>
          <span className="sr-only">{", "}</span>
          {sourceLabel(t, detection.source)}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <DetectionStatusBadge status={detection.status} />
          <span className="font-mono text-xs tabular-nums text-text-tertiary">
            {t("detections:list.table.occurrenceCount", { count: detection.count ?? 1 })}
          </span>
          {detection.last_seen && (
            <span className="text-xs text-text-tertiary">
              {t("detections:list.table.lastSeenPrefix")} <DateTime value={detection.last_seen} zone="none" />
            </span>
          )}
        </div>
      </div>
    </button>
  )
}

export const DetectionsTable: React.FC<DetectionsTableProps> = ({
  detections,
  loading = false,
  refreshing = false,
  onRowClick,
  selection,
  pagination,
  onPaginationChange,
}) => {
  const { t } = useTranslation("detections")

  const columns: TableColumn<DetectionRead>[] = useMemo(
    () => [
      {
        key: "severity",
        title: t("detections:list.table.columns.severity"),
        dataIndex: "severity_id",
        className: "whitespace-nowrap",
        render: (_v, d) => <DetectionSeverityBadge severityId={d.severity_id} />,
      },
      {
        key: "rule",
        title: t("detections:list.table.columns.rule"),
        dataIndex: "rule_name",
        render: (_v, d) => <DetectionRuleButton detection={d} t={t} onRowClick={onRowClick} />,
      },
      {
        key: "organization",
        title: t("detections:list.table.columns.organization"),
        dataIndex: "organization_name",
        render: (_v, d) => (
          <TruncatedText text={organizationDisplayName(t, d)} className="max-w-[200px] text-text-secondary" />
        ),
      },
      {
        key: "source",
        title: t("detections:list.table.columns.source"),
        dataIndex: "source",
        className: "whitespace-nowrap",
        render: (_v, d) => <span className="text-text-secondary">{sourceLabel(t, d.source)}</span>,
      },
      {
        key: "status",
        title: t("detections:list.table.columns.status"),
        dataIndex: "status",
        className: "whitespace-nowrap",
        render: (_v, d) => <DetectionStatusBadge status={d.status} />,
      },
      {
        key: "occurrences",
        title: t("detections:list.table.columns.occurrences"),
        dataIndex: "count",
        numeric: true,
        render: (_v, d) => d.count ?? 1,
      },
      {
        key: "lastSeen",
        title: t("detections:list.table.columns.lastSeen"),
        dataIndex: "last_seen",
        className: "whitespace-nowrap",
        // `zone="none"`: sem parada de Tab por célula; o fuso está no cabeçalho
        // da página ("Horários em …").
        render: (_v, d) => <DateTime value={d.last_seen} zone="none" className="tabular-nums" />,
      },
    ],
    [t, onRowClick],
  )

  return (
    <DataTable<DetectionRead, number>
      data={detections}
      columns={columns}
      loading={loading}
      refreshing={refreshing}
      rowKey="id"
      selection={selection}
      pagination={pagination}
      onPaginationChange={onPaginationChange}
      serverSide
      virtualizeRows={detections.length > VIRTUALIZE_THRESHOLD}
      maxHeight={MAX_HEIGHT_PX}
      // Sem `min-w-[…]`: no DataTable a classe vai no invólucro com
      // `overflow-x-auto`, e uma largura mínima ali estourava a PÁGINA inteira
      // entre 768 e 1100 px. Sem ela, quem rola é só a tabela, se precisar.
      tableAriaLabel={t("detections:list.table.ariaLabel")}
      emptyMessage={t("detections:list.empty.filteredTitle")}
      getRowTestId={(d) => `detection-row-${d.id}`}
      renderMobileCard={(d) => <DetectionMobileCard detection={d} t={t} onRowClick={onRowClick} />}
    />
  )
}

export default DetectionsTable
