/**
 * MappingVersionsTable
 * Versões de um mapping: comparar (diff) e restaurar.
 *
 * - Diff calculado no cliente a partir das regras de cada versão (o detalhe do
 *   mapping já traz o payload de todas), sempre ANTIGA → NOVA, com
 *   pré-processamento e campo alterado destacado — o endpoint de diff casava
 *   regras por target e não via preprocess.
 * - Vocabulário único: "Restaurar" (antes "Tornar atual", "Rollback",
 *   "Reverter" e "Confirmar rollback" conviviam).
 * - Selecionar duas versões → barra de lote com "Comparar". Nomes únicos por
 *   versão.
 * - Restaurar com rascunho aberto: a própria confirmação avisa que o rascunho
 *   será descartado, e o descarte só acontece depois que a restauração dá
 *   certo (`onRollbackSuccess`). Cancelar ou falhar mantém o rascunho.
 * - O aviso de sucesso continua visível depois da recarga (a página não
 *   desmonta a tabela ao recarregar).
 */

import { useMemo, useState } from "react"
import type React from "react"
import { useTranslation } from "react-i18next"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { MappingDiffModal } from "@/components/mappings/MappingDiffModal"
import { usePermission } from "@/hooks/usePermission"
import { rollbackMapping } from "@/services/api"
import { formatDateTime } from "@/lib/intl"
import { computePayloadDiff } from "@/lib/mappingDiff"
import type { MappingVersion, TableColumn } from "@/types"

interface MappingVersionsTableProps {
  mappingId: string
  versions: MappingVersion[]
  currentVersionId: string | null
  onRefetch: () => void | Promise<void>
  /**
   * Há rascunho não salvo no editor. A confirmação de restaurar avisa que ele
   * será descartado — o descarte só acontece DEPOIS que a restauração dá certo
   * (`onRollbackSuccess`); cancelar ou falhar mantém o rascunho.
   */
  hasUnsavedDraft?: boolean
  /** Restauração concluída no servidor (a página sai do modo edição aqui). */
  onRollbackSuccess?: () => void
}

const MIN_MESSAGE = 10

export const MappingVersionsTable: React.FC<MappingVersionsTableProps> = ({
  mappingId,
  versions,
  currentVersionId,
  onRefetch,
  hasUnsavedDraft = false,
  onRollbackSuccess,
}) => {
  const { t } = useTranslation("mappings")
  const canRollback = usePermission("mapping.rollback")

  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [rollbackTarget, setRollbackTarget] = useState<MappingVersion | null>(null)
  const [rollbackMessage, setRollbackMessage] = useState("")
  const [rollbackMessageError, setRollbackMessageError] = useState<string | null>(null)
  const [isRollingBack, setIsRollingBack] = useState(false)
  const [rollbackError, setRollbackError] = useState<string | null>(null)
  const [rollbackSuccess, setRollbackSuccess] = useState<string | null>(null)
  const [diffPair, setDiffPair] = useState<[string, string] | null>(null)

  const byId = useMemo(() => new Map(versions.map((v) => [v.id, v])), [versions])

  /** Ordena o par como antiga → nova. */
  function openDiff(a: string, b: string) {
    const va = byId.get(a)
    const vb = byId.get(b)
    if (!va || !vb) return
    setDiffPair(va.version_number <= vb.version_number ? [a, b] : [b, a])
  }

  const diff = useMemo(() => {
    if (!diffPair) return null
    const older = byId.get(diffPair[0])
    const newer = byId.get(diffPair[1])
    if (!older || !newer) return null
    return computePayloadDiff(older.rules, newer.rules)
  }, [diffPair, byId])

  const diffVersionLabel = diffPair
    ? `v${byId.get(diffPair[0])?.version_number} → v${byId.get(diffPair[1])?.version_number}`
    : undefined

  function toggleSelect(id: string) {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : prev.length < 2 ? [...prev, id] : [prev[1], id],
    )
  }

  function askRollback(version: MappingVersion) {
    setRollbackTarget(version)
    setRollbackMessage("")
    setRollbackMessageError(null)
    setRollbackError(null)
  }

  async function handleRollbackConfirm() {
    if (!rollbackTarget) return
    if (rollbackMessage.trim().length < MIN_MESSAGE) {
      setRollbackMessageError(t("versionsTable.rollback.messageTooShort", { min: MIN_MESSAGE }))
      return
    }
    setRollbackMessageError(null)
    setIsRollingBack(true)
    setRollbackError(null)
    try {
      await rollbackMapping(mappingId, { version_id: rollbackTarget.id, commit_message: rollbackMessage.trim() })
      setRollbackSuccess(t("versionsTable.rollback.success", { version: rollbackTarget.version_number }))
      setRollbackTarget(null)
      setRollbackMessage("")
      // Só agora o rascunho pode ir embora: a versão restaurada é a atual.
      onRollbackSuccess?.()
      await onRefetch()
    } catch (e: unknown) {
      setRollbackError(e instanceof Error ? e.message : t("versionsTable.rollback.error"))
    } finally {
      setIsRollingBack(false)
    }
  }

  const columns: TableColumn<Record<string, unknown>>[] = [
    {
      key: "select",
      title: "",
      dataIndex: "id",
      width: 40,
      render: (_: unknown, row: Record<string, unknown>) => {
        const id = row.id as string
        return (
          <input
            type="checkbox"
            aria-label={t("versionsTable.selectVersionAriaLabel", { version: row.version_number })}
            checked={selectedIds.includes(id)}
            onChange={() => toggleSelect(id)}
            className="h-4 w-4 rounded border-border text-primary-600"
          />
        )
      },
    },
    {
      key: "version_number",
      title: t("versionsTable.columns.version"),
      dataIndex: "version_number",
      width: 90,
      render: (value: unknown, row: Record<string, unknown>) => (
        <div className="flex items-center gap-2">
          <span className="font-mono text-sm">v{value as number}</span>
          {row.id === currentVersionId && (
            <Badge variant="default" size="sm">
              {t("versionsTable.current")}
            </Badge>
          )}
        </div>
      ),
    },
    {
      key: "author",
      title: t("versionsTable.columns.author"),
      dataIndex: "author_label",
      render: (value: unknown) => (
        <span className="text-sm text-text-secondary">
          {((value as string) || "").trim() || t("versionsTable.authorUnknown")}
        </span>
      ),
    },
    {
      key: "commit_message",
      title: t("versionsTable.columns.message"),
      dataIndex: "commit_message",
      render: (value: unknown) => <span className="block max-w-md text-sm break-words">{(value as string) || "—"}</span>,
    },
    {
      key: "created_at",
      title: t("versionsTable.columns.createdAt"),
      dataIndex: "created_at",
      width: 160,
      render: (value: unknown) => (
        <span className="text-sm text-text-secondary">
          {formatDateTime(value as string, { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" })}
        </span>
      ),
    },
    {
      key: "actions",
      title: t("common:fields.actions"),
      dataIndex: "id",
      width: 200,
      render: (_: unknown, row: Record<string, unknown>) => {
        const id = row.id as string
        const version = byId.get(id)
        const isCurrent = id === currentVersionId
        if (!version) return null
        return (
          <div className="flex items-center gap-1">
            {!isCurrent && currentVersionId && (
              <Button
                variant="ghost"
                size="xs"
                onClick={() => openDiff(currentVersionId, id)}
                type="button"
                aria-label={t("versionsTable.compareWithCurrentAriaLabel", { version: version.version_number })}
                data-testid={`compare-${id}`}
              >
                {t("versionsTable.compareWithCurrent")}
              </Button>
            )}
            {!isCurrent && canRollback && (
              <Button
                variant="ghost"
                size="xs"
                onClick={() => askRollback(version)}
                data-testid={`rollback-${id}`}
                aria-label={t("versionsTable.restoreAriaLabel", { version: version.version_number })}
                type="button"
              >
                {t("versionsTable.restore")}
              </Button>
            )}
            {isCurrent && <span className="text-xs text-text-tertiary">—</span>}
          </div>
        )
      },
    },
  ]

  const tableData: Record<string, unknown>[] = versions.map((v) => ({
    id: v.id,
    version_number: v.version_number,
    author_label: v.author_label ?? null,
    commit_message: v.commit_message,
    created_at: v.created_at,
  }))

  return (
    <div className="flex flex-col gap-4">
      {rollbackSuccess && (
        <Notice variant="success" announce="action" onDismiss={() => setRollbackSuccess(null)} data-testid="rollback-success">
          {rollbackSuccess}
        </Notice>
      )}
      {rollbackError && !rollbackTarget && (
        <Notice variant="danger" title={t("versionsTable.rollback.errorTitle")} announce="action">
          {rollbackError}
        </Notice>
      )}

      <BulkActionBar
        count={selectedIds.length}
        onClear={() => setSelectedIds([])}
        selectionLabel={t("versionsTable.selectedCount", { count: selectedIds.length })}
        actions={[
          {
            key: "compare",
            label: t("versionsTable.compareSelected"),
            onClick: () => selectedIds.length === 2 && openDiff(selectedIds[0], selectedIds[1]),
            disabled: selectedIds.length !== 2,
            disabledReason: t("versionsTable.compareNeedsTwo"),
            "data-testid": "compare-selected",
          },
        ]}
      />

      <DataTable data={tableData} columns={columns} emptyMessage={t("versionsTable.emptyMessage")} />

      <ConfirmDialog
        open={rollbackTarget !== null}
        title={t("versionsTable.rollback.confirmTitle", { version: rollbackTarget?.version_number })}
        description={
          <div className="flex flex-col gap-3">
            <p>{t("versionsTable.rollback.confirmDescription", { version: rollbackTarget?.version_number })}</p>
            {hasUnsavedDraft && (
              <Notice variant="warning" data-testid="rollback-discards-draft">
                {t("versionsTable.rollback.discardsDraft")}
              </Notice>
            )}
            {rollbackError && (
              <Notice variant="danger" announce="action">
                {rollbackError}
              </Notice>
            )}
            <Textarea
              label={t("versionsTable.rollback.commitMessageLabel")}
              required
              rows={2}
              placeholder={t("versionsTable.rollback.commitMessagePlaceholder", { min: MIN_MESSAGE })}
              value={rollbackMessage}
              onChange={(e) => {
                setRollbackMessage(e.target.value)
                if (rollbackMessageError) setRollbackMessageError(null)
              }}
              error={rollbackMessageError ?? undefined}
              disabled={isRollingBack}
            />
          </div>
        }
        confirmLabel={t("versionsTable.rollback.confirmLabel", { version: rollbackTarget?.version_number })}
        cancelLabel={t("common:actions.cancel")}
        confirmVariant="primary"
        loading={isRollingBack}
        onConfirm={handleRollbackConfirm}
        onClose={() => {
          if (!isRollingBack) {
            setRollbackTarget(null)
            setRollbackMessage("")
            setRollbackMessageError(null)
            setRollbackError(null)
          }
        }}
      />

      <MappingDiffModal open={diffPair !== null} onClose={() => setDiffPair(null)} diff={diff} versionLabel={diffVersionLabel} />
    </div>
  )
}

export default MappingVersionsTable
