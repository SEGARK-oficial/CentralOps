"use client"

import type React from "react"
import { useCallback, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { CalendarPlusIcon, DownloadIcon, FileTextIcon, PlusIcon, SearchIcon, Trash2Icon } from "lucide-react"
import { QueriesTable } from "@/components/queries/QueriesTable"
import { QueryBulkUpdateDialog, ScheduleQueriesDialog, type QueryBulkUpdateMode, type ScheduleQueriesValues } from "@/components/queries/QueryBulkDialogs"
import { QueryFormDrawer, type QueryFormMode } from "@/components/queries/QueryFormDrawer"
import { QUERY_SORTS, compareQueries, matchesQuerySearch, toExportableQuery, type QuerySort } from "@/components/queries/queryOptions"
import { BulkActionBar, type BulkAction } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import Select from "@/components/ui/Select/Select"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { useClients } from "@/hooks/useClients"
import { usePermission } from "@/hooks/usePermission"
import { useQueries } from "@/hooks/useQueries"
import { enumParam, numberParam, optionalStringParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import { chunkedRequestError, chunkedToBulkResult, runBulk, runChunkedBulk, type BulkItemError, type BulkResult } from "@/lib/bulk"
import * as api from "@/services/api"
import type { Client, CreateQueryRequest, PaginationConfig, Query, UpdateQueryRequest } from "@/types"

/** Acima disto a exclusão em lote pede a frase digitada. */
const TYPED_CONFIRM_THRESHOLD = 10
const PAGE_SIZES = [10, 20, 50, 100] as const

type FormState = { mode: QueryFormMode; query: Query | null } | null
type ActionNotice = { variant: "success" | "danger" | "warning"; title: string; message?: React.ReactNode } | null
type FirstRunFailure = { queryId: number; error: string }

/** Ids que o servidor disse não existir mais: saem da seleção. */
const notFoundIds = (errors: BulkItemError<number>[]) => errors.filter((e) => e.code === "not_found").map((e) => e.id)

function sortLabelKey(sort: QuerySort): string {
  return sort.startsWith("-") ? `queries:toolbar.sort.${sort.slice(1)}Desc` : `queries:toolbar.sort.${sort}Asc`
}

function downloadJson(filename: string, data: unknown) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" })
  const url = URL.createObjectURL(blob)
  const link = document.createElement("a")
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  URL.revokeObjectURL(url)
}

export const QueriesPage: React.FC = () => {
  const { t } = useTranslation("queries")
  // Leitura aberta a quem chega à rota; escrita só com `query.save` (o mesmo
  // gate do backend em POST/PUT/DELETE e nos lotes).
  const canSave = usePermission("query.save")
  // `/schedules` exige `query.save` (alinhado ao backend).
  const canOpenSchedules = canSave

  const { queries, hasLoaded, isInitialLoading, isRefreshing, error, lastUpdatedAt, refetch } = useQueries()
  const { clients, error: clientsError } = useClients()

  const [url, setUrl] = useUrlState({
    q: stringParam(""),
    sort: enumParam(QUERY_SORTS, "title"),
    page: numberParam(1, { min: 1, integer: true }),
    size: numberParam(20, { min: 1, max: 100, integer: true }),
    open: optionalStringParam(),
  })
  const sort = url.sort as QuerySort
  const pageSize = (PAGE_SIZES as readonly number[]).includes(url.size) ? url.size : 20
  const expandedId = url.open ? Number(url.open) : null

  const clientsById = useMemo(() => new Map<number, Client>(clients.map((c) => [c.id, c])), [clients])
  const eligibleClients = useMemo(() => clients.filter((c) => c.is_authenticated && Boolean(c.tenant_id)), [clients])
  const queriesById = useMemo(() => new Map(queries.map((q) => [q.id, q])), [queries])

  const filtered = useMemo(
    () => queries.filter((q) => matchesQuerySearch(q, url.q)).sort(compareQueries(sort)),
    [queries, url.q, sort],
  )
  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize))
  const page = Math.min(url.page, totalPages)
  const pageRows = useMemo(() => filtered.slice((page - 1) * pageSize, page * pageSize), [filtered, page, pageSize])

  const getId = useCallback((q: Query) => q.id, [])
  // `existingItems`: o que sumiu do catálogo (excluído aqui ou por outro
  // operador) sai da seleção na próxima carga — não é contado nem enviado.
  const bulk = useBulkSelection<Query, number>({
    visibleItems: pageRows,
    scopeItems: filtered,
    existingItems: hasLoaded ? queries : null,
    getId,
  })
  const labelOf = useCallback((id: number) => queriesById.get(id)?.title ?? t("queries:table.queryFallback", { id }), [queriesById, t])

  const [form, setForm] = useState<FormState>(null)
  const [deleteCandidate, setDeleteCandidate] = useState<Query | null>(null)
  const [deleting, setDeleting] = useState(false)
  const [notice, setNotice] = useState<ActionNotice>(null)
  const [bulkResult, setBulkResult] = useState<{ title?: string; result: BulkResult<number> } | null>(null)
  const [firstRunFailures, setFirstRunFailures] = useState<FirstRunFailure[]>([])
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false)
  const [bulkDeleting, setBulkDeleting] = useState(false)
  const [updateMode, setUpdateMode] = useState<QueryBulkUpdateMode | null>(null)
  const [scheduleOpen, setScheduleOpen] = useState(false)

  const clearFeedback = () => {
    setNotice(null)
    setBulkResult(null)
    setFirstRunFailures([])
  }

  // ── Formulário ────────────────────────────────────────────────────────────
  const handleFormSubmit = async (payload: CreateQueryRequest | UpdateQueryRequest) => {
    if (!form) return
    if (form.mode === "edit" && form.query) {
      await api.updateQuery(form.query.id, payload as UpdateQueryRequest)
      setNotice({ variant: "success", title: t("queries:feedback.updated", { title: (payload as UpdateQueryRequest).title ?? form.query.title }) })
    } else {
      const created = await api.createQuery(payload as CreateQueryRequest)
      setNotice({ variant: "success", title: t("queries:feedback.created", { title: created.title }) })
    }
    setBulkResult(null)
    setForm(null)
    void refetch()
  }

  // ── Exclusão unitária ─────────────────────────────────────────────────────
  const confirmDelete = async () => {
    if (!deleteCandidate || deleting) return
    setDeleting(true)
    try {
      await api.deleteQuery(deleteCandidate.id)
      clearFeedback()
      setNotice({ variant: "success", title: t("queries:feedback.deleted", { title: deleteCandidate.title }) })
      bulk.deselectIds([deleteCandidate.id])
      setDeleteCandidate(null)
      void refetch()
    } catch (err) {
      clearFeedback()
      setNotice({
        variant: "danger",
        title: t("queries:feedback.deleteFailed", { title: deleteCandidate.title }),
        message: err instanceof Error ? err.message : String(err),
      })
      setDeleteCandidate(null)
    } finally {
      setDeleting(false)
    }
  }

  // ── Lote ──────────────────────────────────────────────────────────────────
  // Só o que existe no catálogo carregado conta e é enviado: a contagem da
  // confirmação é EXATAMENTE o tamanho do pedido.
  const selectedQueries = useMemo(
    () => Array.from(bulk.selected, (id) => queriesById.get(id)).filter((q): q is Query => Boolean(q)),
    [bulk.selected, queriesById],
  )
  const selectedIds = useMemo(() => selectedQueries.map((q) => q.id), [selectedQueries])
  // Excluir: as usadas por agendamento são puladas (o backend as recusaria
  // com `linked_to_schedule`) — a confirmação diz quantas e por quê.
  const deletableQueries = selectedQueries.filter((q) => (q.schedule_count ?? 0) === 0)
  const deletableIds = deletableQueries.map((q) => q.id)
  const blockedIds = selectedQueries.filter((q) => (q.schedule_count ?? 0) > 0).map((q) => q.id)
  const deletableCount = deletableIds.length
  const blockedCount = blockedIds.length

  const runBulkDelete = async () => {
    setBulkDeleting(true)
    try {
      const ids = deletableIds
      const skippedLinked = blockedIds
      const out = await runChunkedBulk(ids, (chunk) => api.bulkDeleteQueries(chunk))
      const requestError = chunkedRequestError(out)
      clearFeedback()
      if (requestError) {
        setNotice({ variant: "danger", title: t("queries:bulk.deleteFailed"), message: requestError })
      } else {
        setBulkResult({ result: chunkedToBulkResult(ids, out) })
      }
      // Ficam selecionadas as que não saíram (falhas e as puladas por
      // agendamento); as que o servidor não achou saem.
      const gone = new Set(notFoundIds(out.errors))
      bulk.setSelection([...out.errors.map((e) => e.id).filter((id) => !gone.has(id)), ...skippedLinked])
      setBulkDeleteOpen(false)
      void refetch()
    } finally {
      setBulkDeleting(false)
    }
  }

  const runBulkUpdate = async (change: Omit<Parameters<typeof api.bulkUpdateQueries>[0], "ids">) => {
    const ids = selectedIds
    const out = await runChunkedBulk(ids, (chunk) => api.bulkUpdateQueries({ ids: chunk, ...change }))
    // Erro do pedido inteiro (400/403/422 vale para todos os blocos) sobe
    // para o diálogo, que o mostra.
    const requestError = chunkedRequestError(out)
    if (requestError) throw new Error(requestError)
    clearFeedback()
    setBulkResult({ result: chunkedToBulkResult(ids, out) })
    const gone = new Set(notFoundIds(out.errors))
    bulk.setSelection(out.errors.map((e) => e.id).filter((id) => !gone.has(id)))
    setUpdateMode(null)
    void refetch()
  }

  const exportSelected = () => {
    const stamp = new Date().toISOString().slice(0, 10)
    downloadJson(`queries-${stamp}.json`, selectedQueries.map(toExportableQuery))
    setNotice({ variant: "success", title: t("queries:bulk.exported", { count: selectedQueries.length }) })
  }

  const runScheduleSelected = async (values: ScheduleQueriesValues) => {
    const eligibleIds = new Set(eligibleClients.map((c) => c.id))
    const failures: FirstRunFailure[] = []
    const ids = selectedIds
    const result = await runBulk(
      ids,
      async (id) => {
        const query = queriesById.get(id)
        const clientIds = values.client_ids.length
          ? values.client_ids
          : (query?.client_ids ?? []).filter((cid) => eligibleIds.has(cid))
        if (!clientIds.length) throw new Error(t("queries:bulk.scheduleNoClients"))
        const created = await api.createSchedule({ ...values, query_id: id, client_ids: clientIds })
        if (!created.first_run?.success) {
          failures.push({ queryId: id, error: created.first_run?.error || t("queries:bulk.firstRunUnknownError") })
        }
      },
      // Cada criação EXECUTA a query no fornecedor: concorrência baixa.
      { concurrency: 2 },
    )
    clearFeedback()
    setBulkResult({ result })
    setFirstRunFailures(failures)
    bulk.setSelection(result.failed.map((f) => f.id))
    setScheduleOpen(false)
    void refetch()
  }

  const writeActions: BulkAction[] = [
    {
      key: "delete",
      label: t("queries:bulk.actions.delete"),
      icon: <Trash2Icon size={14} aria-hidden="true" />,
      variant: "danger",
      onClick: () => setBulkDeleteOpen(true),
      disabled: deletableCount === 0,
      disabledReason: t("queries:bulk.allLinked"),
    },
    {
      key: "severity",
      label: t("queries:bulk.actions.severity"),
      onClick: () => setUpdateMode("severity"),
    },
    {
      key: "shape",
      label: t("queries:bulk.actions.shape"),
      onClick: () => setUpdateMode("finding_shape"),
    },
    {
      key: "clients",
      label: t("queries:bulk.actions.clients"),
      onClick: () => setUpdateMode("clients"),
    },
    {
      key: "schedule",
      label: t("queries:bulk.actions.schedule"),
      icon: <CalendarPlusIcon size={14} aria-hidden="true" />,
      onClick: () => setScheduleOpen(true),
    },
  ]
  // Exportar é leitura: fica para todos. As demais exigem `query.save` e nem
  // aparecem para quem não pode (em vez de um botão que falharia com 403).
  const bulkActions: BulkAction[] = [
    ...(canSave ? writeActions : []),
    {
      key: "export",
      label: t("queries:bulk.actions.export"),
      icon: <DownloadIcon size={14} aria-hidden="true" />,
      onClick: exportSelected,
    },
  ]

  const pagination: PaginationConfig = { current: page, pageSize, total: filtered.length, showSizeChanger: true, showTotal: true }
  const refreshFailed = hasLoaded && Boolean(error)

  const openCreate = () => {
    clearFeedback()
    setForm({ mode: "create", query: null })
  }

  const renderBody = () => {
    if (!hasLoaded && error && !isInitialLoading) {
      return <ErrorState title={t("queries:feedback.loadError")} message={error} onRetry={() => void refetch()} headingLevel={2} />
    }
    if (hasLoaded && queries.length === 0) {
      return (
        <EmptyState
          icon={<FileTextIcon size={40} aria-hidden="true" />}
          title={t("queries:empty.firstUseTitle")}
          description={canSave ? t("queries:empty.firstUseDescription") : t("queries:empty.firstUseReadOnly")}
          headingLevel={2}
          action={
            canSave ? (
              <Button leftIcon={<PlusIcon size={16} aria-hidden="true" />} onClick={openCreate}>
                {t("queries:page.newQuery")}
              </Button>
            ) : undefined
          }
        />
      )
    }
    if (hasLoaded && filtered.length === 0) {
      return (
        <EmptyState
          icon={<SearchIcon size={40} aria-hidden="true" />}
          title={t("queries:empty.noMatchTitle")}
          description={t("queries:empty.noMatchDescription", { q: url.q.trim() })}
          headingLevel={2}
          action={
            <Button variant="outline" onClick={() => setUrl({ q: "", page: 1 })}>
              {t("queries:empty.clearSearch")}
            </Button>
          }
        />
      )
    }
    return (
      <QueriesTable
        queries={pageRows}
        loading={isInitialLoading}
        refreshing={isRefreshing}
        canSave={canSave}
        canOpenSchedules={canOpenSchedules}
        clientsById={clientsById}
        expandedId={expandedId}
        onToggleExpand={(id) => setUrl({ open: expandedId === id ? null : String(id) })}
        selection={{
          ...bulk.tableSelection,
          getRowLabel: (q) => q.title,
          headerLabel: t("queries:bulk.selectPage"),
        }}
        pagination={pagination}
        onPaginationChange={(next) => setUrl({ page: next.current, size: next.pageSize })}
        onEdit={(query) => {
          clearFeedback()
          setForm({ mode: "edit", query })
        }}
        onDuplicate={(query) => {
          clearFeedback()
          setForm({ mode: "create", query })
        }}
        onDelete={setDeleteCandidate}
      />
    )
  }

  return (
    <div className="space-y-5">
      <PageHeader
        icon={<FileTextIcon size={24} aria-hidden="true" />}
        title={t("queries:page.title")}
        description={t("queries:page.description")}
        actions={
          canSave ? (
            <Button leftIcon={<PlusIcon size={16} aria-hidden="true" />} onClick={openCreate}>
              {t("queries:page.newQuery")}
            </Button>
          ) : undefined
        }
      />

      {clientsError && (
        <Notice variant="warning" title={t("queries:feedback.clientsUnavailable")}>
          {clientsError}
        </Notice>
      )}

      {refreshFailed && (
        <Notice
          variant="warning"
          title={t("queries:feedback.refreshFailed")}
          action={
            <Button variant="outline" size="sm" onClick={() => void refetch()}>
              {t("queries:feedback.retry")}
            </Button>
          }
        >
          {lastUpdatedAt ? (
            <>
              {t("queries:feedback.showingFrom")} <DateTime value={lastUpdatedAt} zone="none" options={{ timeStyle: "short" }} />
            </>
          ) : null}
        </Notice>
      )}

      {hasLoaded && queries.length > 0 && (
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div className="w-full sm:max-w-sm">
            <Input
              type="search"
              label={t("queries:toolbar.searchLabel")}
              placeholder={t("queries:toolbar.searchPlaceholder")}
              value={url.q}
              onChange={(event: React.ChangeEvent<HTMLInputElement>) => setUrl({ q: event.target.value, page: 1 })}
              leftIcon={<SearchIcon size={16} aria-hidden="true" />}
            />
          </div>
          <div className="w-full sm:w-60">
            <Select
              label={t("queries:toolbar.sortLabel")}
              options={QUERY_SORTS.map((value) => ({ value, label: t(sortLabelKey(value)) }))}
              value={sort}
              onValueChange={(value) => setUrl({ sort: String(value) as QuerySort, page: 1 })}
            />
          </div>
        </div>
      )}

      {notice && (
        <Notice variant={notice.variant} title={notice.title} announce="action" onDismiss={() => setNotice(null)}>
          {notice.message}
        </Notice>
      )}

      {bulkResult && (
        <BulkResultNotice
          result={bulkResult.result}
          title={bulkResult.title}
          getItemLabel={labelOf}
          onDismiss={() => setBulkResult(null)}
        />
      )}

      {firstRunFailures.length > 0 && (
        <Notice variant="warning" title={t("queries:bulk.firstRunFailedTitle", { count: firstRunFailures.length })} announce="action" onDismiss={() => setFirstRunFailures([])}>
          <ul className="list-disc space-y-1 pl-5">
            {firstRunFailures.map((f) => (
              <li key={f.queryId}>
                <strong>{labelOf(f.queryId)}</strong>: {f.error}
              </li>
            ))}
          </ul>
        </Notice>
      )}

      <BulkActionBar
        count={selectedIds.length}
        onClear={bulk.clearSelection}
        selectionLabel={t("queries:bulk.selected", { count: selectedIds.length })}
        outOfScopeCount={bulk.outOfScopeCount}
        selectAll={{
          total: filtered.length,
          onSelectAll: () => bulk.selectIds(filtered.map((q) => q.id)),
          label: t("queries:bulk.selectAll", { count: filtered.length }),
        }}
        actions={bulkActions}
      />

      <section aria-label={t("queries:table.listAriaLabel")}>{renderBody()}</section>

      <QueryFormDrawer
        open={form !== null}
        mode={form?.mode ?? "create"}
        query={form?.query ?? null}
        clients={clients}
        onClose={() => setForm(null)}
        onSubmit={handleFormSubmit}
      />

      <ConfirmDialog
        open={deleteCandidate !== null}
        title={t("queries:deleteDialog.title")}
        description={<p>{t("queries:deleteDialog.description", { title: deleteCandidate?.title ?? "" })}</p>}
        confirmLabel={t("queries:deleteDialog.confirm")}
        loading={deleting}
        onConfirm={confirmDelete}
        onClose={() => {
          if (!deleting) setDeleteCandidate(null)
        }}
      />

      <ConfirmDialog
        open={bulkDeleteOpen}
        title={t("queries:bulk.deleteDialog.title", { count: deletableCount })}
        description={
          <div className="space-y-2">
            <p>{t("queries:bulk.deleteDialog.description", { count: deletableCount })}</p>
            <ul className="max-h-40 list-disc overflow-auto pl-5 text-sm">
              {deletableQueries.slice(0, 20).map((q) => (
                <li key={q.id}>{q.title}</li>
              ))}
            </ul>
            {deletableCount > 20 && <p className="text-sm">{t("queries:bulk.deleteDialog.andMore", { count: deletableCount - 20 })}</p>}
            {blockedCount > 0 && <p className="text-sm font-medium">{t("queries:bulk.deleteDialog.blocked", { count: blockedCount })}</p>}
          </div>
        }
        confirmLabel={t("queries:bulk.deleteDialog.confirm", { count: deletableCount })}
        typedConfirmation={deletableCount > TYPED_CONFIRM_THRESHOLD ? t("queries:bulk.deleteDialog.typedPhrase", { count: deletableCount }) : undefined}
        loading={bulkDeleting}
        onConfirm={runBulkDelete}
        onClose={() => {
          if (!bulkDeleting) setBulkDeleteOpen(false)
        }}
      />

      <QueryBulkUpdateDialog
        open={updateMode !== null}
        mode={updateMode ?? "severity"}
        count={selectedIds.length}
        clients={clients}
        onClose={() => setUpdateMode(null)}
        onConfirm={runBulkUpdate}
      />

      <ScheduleQueriesDialog
        open={scheduleOpen}
        count={selectedIds.length}
        eligibleClients={eligibleClients}
        onClose={() => setScheduleOpen(false)}
        onConfirm={runScheduleSelected}
      />
    </div>
  )
}

export default QueriesPage
