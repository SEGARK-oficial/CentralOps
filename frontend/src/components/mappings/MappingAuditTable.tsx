/**
 * MappingAuditTable
 * Auditoria de um mapping: filtros, paginação no servidor ("50 de N") e erro de
 * carga DISTINTO de "nenhum registro", com "Tentar de novo". O filtro de
 * usuário tem debounce (antes cada tecla disparava uma consulta).
 */

import { useEffect, useMemo, useState } from "react"
import type React from "react"
import { useTranslation } from "react-i18next"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { DateRangePicker } from "@/components/ui/DateRangePicker/DateRangePicker"
import { Notice } from "@/components/ui/Notice/Notice"
import { Button } from "@/components/ui/Button/Button"
import { ErrorState } from "@/components/ui/ErrorState"
import { useMappingAudit } from "@/hooks/useMappingAudit"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import { formatDateTime } from "@/lib/intl"
import type { TableColumn } from "@/types"

interface MappingAuditTableProps {
  mappingId: string
}

interface DateRange {
  from: Date | null
  to: Date | null
}

export const MappingAuditTable: React.FC<MappingAuditTableProps> = ({ mappingId }) => {
  const { t } = useTranslation("mappings")
  const [actionFilter, setActionFilter] = useState("")
  const [usernameFilter, setUsernameFilter] = useState("")
  const [dateRange, setDateRange] = useState<DateRange>({ from: null, to: null })
  const [debouncedUsername, setDebouncedUsername] = useState("")
  const [page, setPage] = useState(1)
  const [pageSize, setPageSize] = useState(50)

  useEffect(() => {
    const h = window.setTimeout(() => setDebouncedUsername(usernameFilter.trim()), 350)
    return () => window.clearTimeout(h)
  }, [usernameFilter])

  // Filtro novo volta para a primeira página.
  useEffect(() => {
    setPage(1)
  }, [actionFilter, debouncedUsername, dateRange.from, dateRange.to])

  const { entries, total, isLoading, isRefreshing, error, availableActions, refetch } = useMappingAudit(mappingId, {
    action: actionFilter || undefined,
    username: debouncedUsername || undefined,
    from_ts: dateRange.from?.toISOString() || undefined,
    to_ts: dateRange.to?.toISOString() || undefined,
    limit: pageSize,
    offset: (page - 1) * pageSize,
  })
  const hasData = entries.length > 0 || total > 0

  // O seletor é montado a partir do que o BACKEND declara devolver
  // (`available_actions`), não de uma lista mantida aqui. A lista local anterior
  // oferecia `version_created`, `drift_detected` e `quarantine` — nenhuma delas
  // é gravada pelo backend, e como o filtro é igualdade exata server-side, cada
  // uma devolvia tabela vazia com HTTP 200. O operador lia isso como "não houve
  // atividade" em vez de "essa opção não existe".
  const actionOptions = useMemo(
    () => [
      { value: "", label: t("auditTable.filters.allActions") },
      // `?? []` porque o seletor não pode derrubar a tela inteira se o hook
      // devolver um shape inesperado — a tabela de auditoria é justamente
      // aonde o operador vai quando algo já está errado.
      ...(availableActions ?? []).map((a) => ({
        value: a,
        // Rótulo traduzido quando existir; o identificador cru é o fallback,
        // então uma ação nova no backend aparece na hora, sem release de i18n.
        label: t(`auditTable.actions.${a}`, { defaultValue: a }),
      })),
    ],
    [availableActions, t],
  )

  const columns: TableColumn<Record<string, unknown>>[] = [
    {
      key: "action",
      title: t("auditTable.columns.action"),
      dataIndex: "action",
      width: 140,
      render: (value: unknown) => (
        <span className="font-mono text-xs bg-surface-tertiary px-1.5 py-0.5 rounded">
          {t(`auditTable.actions.${value as string}`, { defaultValue: value as string })}
        </span>
      ),
    },
    {
      key: "username",
      title: t("auditTable.columns.username"),
      dataIndex: "username",
      width: 120,
      render: (value: unknown) => (
        <span className="text-sm">{(value as string) ?? "—"}</span>
      ),
    },
    {
      key: "user_role",
      title: t("auditTable.columns.role"),
      dataIndex: "user_role",
      width: 100,
      render: (value: unknown) => (
        <span className="text-sm text-text-secondary">{(value as string) ?? "—"}</span>
      ),
    },
    {
      key: "detail",
      title: t("auditTable.columns.detail"),
      dataIndex: "detail",
      render: (value: unknown) => {
        // Corte só visual (2 linhas): o texto inteiro fica no DOM e abre por
        // teclado/toque — antes o resto (após 80 caracteres) só existia no `title`.
        const text = ((value as string) ?? "").trim()
        return (
          <TruncatedText
            text={text || "—"}
            lines={2}
            className="max-w-md text-sm text-text-secondary"
            data-testid="audit-detail"
          />
        )
      },
    },
    {
      key: "created_at",
      title: t("common:fields.date"),
      dataIndex: "created_at",
      width: 160,
      sortable: true,
      render: (value: unknown) => (
        <span className="text-sm text-text-secondary">
          {formatDateTime(value as string, { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" })}
        </span>
      ),
    },
  ]

  const tableData: Record<string, unknown>[] = entries.map((e) => ({
    id: e.id,
    action: e.action,
    username: e.username,
    user_role: e.user_role,
    detail: e.detail,
    created_at: e.created_at,
  }))

  return (
    <div className="flex flex-col gap-4">
      {/* Filtros */}
      <div className="flex flex-wrap items-end gap-3">
        <div className="w-48">
          <Select
            label={t("auditTable.filters.actionLabel")}
            options={actionOptions}
            value={actionFilter}
            onValueChange={(v) => setActionFilter(String(v))}
            aria-label={t("auditTable.filters.actionAriaLabel")}
          />
        </div>

        <div className="w-48">
          <Input
            label={t("auditTable.filters.usernameLabel")}
            placeholder={t("auditTable.filters.usernamePlaceholder")}
            value={usernameFilter}
            onChange={(e) => setUsernameFilter(e.target.value)}
          />
        </div>

        <div className="w-72">
          <DateRangePicker
            label={t("auditTable.filters.periodLabel")}
            value={dateRange}
            onChange={(range) => setDateRange(range)}
            aria-label={t("auditTable.filters.periodAriaLabel")}
          />
        </div>
      </div>

      {error && !hasData ? (
        <ErrorState title={t("auditTable.loadErrorTitle")} message={error.message} onRetry={refetch} headingLevel={3} />
      ) : (
        <>
          {error && (
            <Notice
              variant="danger"
              title={t("auditTable.reloadErrorTitle")}
              action={
                <Button variant="outline" size="xs" type="button" onClick={refetch}>
                  {t("common:actions.retry")}
                </Button>
              }
            >
              {error.message}
            </Notice>
          )}
          {total > 0 && (
            <p className="text-xs text-text-secondary" aria-live="polite" data-testid="audit-count">
              {t("auditTable.showingOf", { shown: entries.length, count: total })}
            </p>
          )}
          <DataTable
            data={tableData}
            columns={columns}
            loading={isLoading}
            refreshing={isRefreshing}
            emptyMessage={t("auditTable.emptyMessage")}
            serverSide
            pagination={{ current: page, pageSize, total, showSizeChanger: true, showTotal: true }}
            onPaginationChange={(p) => {
              setPage(p.current)
              setPageSize(p.pageSize)
            }}
          />
        </>
      )}
    </div>
  )
}

export default MappingAuditTable
