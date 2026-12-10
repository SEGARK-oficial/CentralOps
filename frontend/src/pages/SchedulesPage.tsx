"use client"

import type React from "react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { Link, useParams } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { BellIcon, CalendarIcon, ClockIcon, PauseIcon, PlayIcon, PlusIcon, RefreshCcwIcon, RotateCwIcon, SearchIcon, Trash2Icon, UsersIcon, XIcon } from "lucide-react"
import { ScheduleBulkDialog, type ScheduleBulkDialogMode } from "@/components/schedules/ScheduleBulkDialog"
import { ScheduleFormDrawer } from "@/components/schedules/ScheduleFormDrawer"
import { ScheduleHistory } from "@/components/schedules/ScheduleHistory"
import { SchedulesTable, type ScheduleRow } from "@/components/schedules/SchedulesTable"
import { describeSchedule, scheduleHasFailure, scheduleHealth } from "@/components/schedules/scheduleFormat"
import { BulkActionBar, type BulkAction } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import Select from "@/components/ui/Select/Select"
import { useAuth } from "@/contexts/AuthContext"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { useClients } from "@/hooks/useClients"
import { usePermission } from "@/hooks/usePermission"
import { useQueries } from "@/hooks/useQueries"
import { useNotificationRecipients, useSchedules } from "@/hooks/useSchedules"
import { enumParam, numberParam, optionalStringParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import { chunkedRequestError, chunkedToBulkResult, runChunkedBulk, type BulkResult } from "@/lib/bulk"
import * as api from "@/services/api"
import type {
  Client,
  CreateScheduleRequest,
  PaginationConfig,
  Schedule,
  ScheduleBulkAction,
  ScheduleBulkParams,
  ScheduleRunOutcome,
  UpdateScheduleRequest,
} from "@/types"

const FILTERS = ["all", "failing", "paused"] as const
type Filter = (typeof FILTERS)[number]
const SORTS = ["next_run", "-last_run", "health", "query"] as const
type Sort = (typeof SORTS)[number]
const PAGE_SIZES = [10, 20, 50, 100] as const
const TYPED_CONFIRM_THRESHOLD = 10

type ActionNotice = { variant: "success" | "warning" | "danger"; title: string; message?: React.ReactNode } | null

const HEALTH_RANK: Record<string, number> = { unhealthy: 0, degraded: 1, no_data: 2, unknown: 3, paused: 4, healthy: 5 }

function compareRows(sort: Sort): (a: ScheduleRow, b: ScheduleRow) => number {
  return (a, b) => {
    let cmp = 0
    if (sort === "query") cmp = a.queryLabel.localeCompare(b.queryLabel, undefined, { sensitivity: "base", numeric: true })
    else if (sort === "health") cmp = HEALTH_RANK[scheduleHealth(a)] - HEALTH_RANK[scheduleHealth(b)]
    else if (sort === "-last_run") cmp = (b.last_run_at ?? "").localeCompare(a.last_run_at ?? "")
    else cmp = (a.paused ? 1 : 0) - (b.paused ? 1 : 0) || a.next_run.localeCompare(b.next_run)
    return cmp !== 0 ? cmp : a.id - b.id
  }
}

function normalize(value: string): string {
  return value.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase()
}

export const SchedulesPage: React.FC = () => {
  const params = useParams()
  const historyId = params.id ? Number(params.id) : null
  return <SchedulesScreen historyId={historyId !== null && Number.isFinite(historyId) ? historyId : null} />
}

function SchedulesScreen({ historyId }: { historyId: number | null }) {
  const { t } = useTranslation("schedules")
  const { user } = useAuth()
  const isAdmin = user?.role === "admin"
  // A rota já exige `query.save`; o gate aqui protege as ações caso a guarda mude.
  const canManage = usePermission("query.save")

  const { schedules, hasLoaded, isInitialLoading, isRefreshing, error, refetch } = useSchedules()
  const { queries, error: queriesError, refetch: refetchQueries } = useQueries()
  const { clients, error: clientsError, refetch: refetchClients } = useClients()
  const recipients = useNotificationRecipients(isAdmin)

  const clientsById = useMemo(() => new Map<number, Client>(clients.map((c) => [c.id, c])), [clients])
  const eligibleClients = useMemo(() => clients.filter((c) => c.is_authenticated && Boolean(c.tenant_id)), [clients])
  const queryTitles = useMemo(() => new Map(queries.map((q) => [q.id, q.title])), [queries])
  const getClientName = useCallback(
    (id: number | null | undefined) => (id == null ? null : clientsById.get(id)?.name ?? t("schedules:clientFallback", { id })),
    [clientsById, t],
  )

  const rows = useMemo<ScheduleRow[]>(
    () =>
      schedules.map((s) => {
        const queryLabel = s.query_title || queryTitles.get(s.query_id) || t("schedules:queryFallback", { id: s.query_id })
        const clientNames = s.client_ids.map((id) => getClientName(id) as string)
        return { ...s, queryLabel, clientNames, targetLabel: describeSchedule(t, { queryTitle: queryLabel, clientNames, schedule: s }) }
      }),
    [schedules, queryTitles, getClientName, t],
  )
  const rowsById = useMemo(() => new Map(rows.map((r) => [r.id, r])), [rows])
  const labelOf = useCallback((id: number) => rowsById.get(id)?.targetLabel ?? t("schedules:scheduleFallback", { id }), [rowsById, t])

  // ── Estado compartilhado (notices, drawer, diálogos) ─────────────────────
  const [notice, setNotice] = useState<ActionNotice>(null)
  const [bulkResult, setBulkResult] = useState<BulkResult<number> | null>(null)
  const [formTarget, setFormTarget] = useState<Schedule | "new" | null>(null)
  const [deleteCandidate, setDeleteCandidate] = useState<ScheduleRow | null>(null)
  const [runCandidate, setRunCandidate] = useState<ScheduleRow | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [historyRefresh, setHistoryRefresh] = useState(0)
  const listHeadingRef = useRef<HTMLHeadingElement | null>(null)

  const clearFeedback = () => {
    setNotice(null)
    setBulkResult(null)
  }

  const refreshAll = () => {
    clearFeedback()
    void refetch()
    void refetchQueries()
    void refetchClients()
  }

  const describeRun = (run: ScheduleRunOutcome): string =>
    run.success
      ? t("schedules:feedback.runCompleted", { count: run.results_count })
      : t("schedules:feedback.runFailed", { error: run.error || t("schedules:feedback.noReason") })

  // ── Ações por linha ───────────────────────────────────────────────────────
  const togglePause = async (row: ScheduleRow) => {
    setBusyId(row.id)
    clearFeedback()
    try {
      await api.updateSchedule(row.id, { paused: !row.paused })
      setNotice({
        variant: "success",
        title: row.paused ? t("schedules:feedback.resumed", { target: row.targetLabel }) : t("schedules:feedback.paused", { target: row.targetLabel }),
        message: row.paused ? t("schedules:feedback.resumedHint") : undefined,
      })
      void refetch()
    } catch (err) {
      setNotice({ variant: "danger", title: t("schedules:feedback.actionFailed", { target: row.targetLabel }), message: err instanceof Error ? err.message : String(err) })
    } finally {
      setBusyId(null)
    }
  }

  const confirmRunNow = async () => {
    const row = runCandidate
    if (!row) return
    setRunCandidate(null)
    setBusyId(row.id)
    clearFeedback()
    try {
      const { run } = await api.runScheduleNow(row.id)
      setNotice({ variant: run.success ? "success" : "warning", title: describeRun(run), message: row.targetLabel })
      void refetch()
      setHistoryRefresh((n) => n + 1)
    } catch (err) {
      setNotice({ variant: "danger", title: t("schedules:feedback.actionFailed", { target: row.targetLabel }), message: err instanceof Error ? err.message : String(err) })
    } finally {
      setBusyId(null)
    }
  }

  const [deleting, setDeleting] = useState(false)
  const confirmDelete = async () => {
    const row = deleteCandidate
    if (!row) return
    setDeleting(true)
    clearFeedback()
    try {
      await api.deleteSchedule(row.id)
      setNotice({ variant: "success", title: t("schedules:feedback.deleted", { target: row.targetLabel }) })
      setDeleteCandidate(null)
      void refetch()
      // O botão que abriu o diálogo some com a linha: o foco vai para a lista.
      window.requestAnimationFrame(() => listHeadingRef.current?.focus())
    } catch (err) {
      setNotice({ variant: "danger", title: t("schedules:feedback.actionFailed", { target: row.targetLabel }), message: err instanceof Error ? err.message : String(err) })
      setDeleteCandidate(null)
    } finally {
      setDeleting(false)
    }
  }

  const submitForm = async (payload: CreateScheduleRequest | UpdateScheduleRequest) => {
    if (formTarget === "new") {
      const created = await api.createSchedule(payload as CreateScheduleRequest)
      const queryLabel = created.query_title || queryTitles.get(created.query_id) || t("schedules:queryFallback", { id: created.query_id })
      const ok = created.first_run?.success
      clearFeedback()
      setNotice({
        variant: ok ? "success" : "warning",
        title: t("schedules:feedback.created", { query: queryLabel }),
        message: created.first_run ? t("schedules:feedback.firstRun", { result: describeRun(created.first_run) }) : undefined,
      })
    } else if (formTarget) {
      await api.updateSchedule(formTarget.id, payload as UpdateScheduleRequest)
      clearFeedback()
      setNotice({ variant: "success", title: t("schedules:feedback.updated", { target: labelOf(formTarget.id) }) })
    }
    setFormTarget(null)
    void refetch()
    setHistoryRefresh((n) => n + 1)
  }

  const formDrawer = (
    <ScheduleFormDrawer
      open={formTarget !== null}
      schedule={formTarget === "new" || formTarget === null ? null : formTarget}
      queries={queries}
      clients={clients}
      eligibleClients={eligibleClients}
      recipients={recipients}
      onClose={() => setFormTarget(null)}
      onSubmit={submitForm}
    />
  )

  const rowDialogs = (
    <>
      <ConfirmDialog
        open={deleteCandidate !== null}
        title={t("schedules:deleteDialog.title")}
        description={
          <div className="space-y-2">
            <p>{t("schedules:deleteDialog.description")}</p>
            <p className="font-medium">{deleteCandidate?.targetLabel}</p>
            <p className="text-sm">{t("schedules:deleteDialog.historyKept")}</p>
          </div>
        }
        confirmLabel={t("schedules:deleteDialog.confirm")}
        loading={deleting}
        onConfirm={confirmDelete}
        onClose={() => !deleting && setDeleteCandidate(null)}
      />
      <ConfirmDialog
        open={runCandidate !== null}
        title={t("schedules:runNowDialog.title")}
        description={
          <div className="space-y-2">
            <p className="font-medium">{runCandidate?.targetLabel}</p>
            <p>{t("schedules:runNowDialog.description")}</p>
            {runCandidate?.paused ? <p>{t("schedules:runNowDialog.stillPaused")}</p> : null}
          </div>
        }
        confirmLabel={t("schedules:runNowDialog.confirm")}
        confirmVariant="primary"
        onConfirm={confirmRunNow}
        onClose={() => setRunCandidate(null)}
      />
    </>
  )

  const notices = (
    <>
      {notice && (
        <Notice variant={notice.variant} title={notice.title} announce="action" onDismiss={() => setNotice(null)}>
          {notice.message}
        </Notice>
      )}
      {bulkResult && <BulkResultNotice result={bulkResult} getItemLabel={labelOf} onDismiss={() => setBulkResult(null)} />}
    </>
  )

  // ── Histórico em rota própria ─────────────────────────────────────────────
  if (historyId !== null) {
    const row = rowsById.get(historyId) ?? null
    return (
      <>
        <ScheduleHistory
          scheduleId={historyId}
          schedule={row}
          scheduleLoading={isInitialLoading}
          scheduleError={!hasLoaded ? error : null}
          isAdmin={isAdmin}
          getClientName={getClientName}
          refreshKey={historyRefresh}
          headerActions={
            row && canManage ? (
              <div className="flex flex-wrap gap-2">
                <Button variant="outline" leftIcon={<RotateCwIcon size={16} aria-hidden="true" />} onClick={() => setRunCandidate(row)} loading={busyId === row.id}>
                  {t("schedules:actions.runNow")}
                </Button>
                <Button variant="outline" onClick={() => setFormTarget(row)}>
                  {t("schedules:actions.edit")}
                </Button>
              </div>
            ) : undefined
          }
        />
        {notice || bulkResult ? <div className="mt-4 space-y-3">{notices}</div> : null}
        {formDrawer}
        {rowDialogs}
      </>
    )
  }

  return (
    <ScheduleList
      rows={rows}
      hasLoaded={hasLoaded}
      isInitialLoading={isInitialLoading}
      isRefreshing={isRefreshing}
      error={error}
      canManage={canManage}
      queriesCount={queries.length}
      eligibleCount={eligibleClients.length}
      dependencyError={queriesError || clientsError}
      onRetryDependencies={() => {
        if (queriesError) void refetchQueries()
        if (clientsError) void refetchClients()
      }}
      queryTitles={queryTitles}
      busyId={busyId}
      notices={notices}
      onRefresh={refreshAll}
      onRetry={() => void refetch()}
      onCreate={() => {
        clearFeedback()
        setFormTarget("new")
      }}
      onEdit={(row) => {
        clearFeedback()
        setFormTarget(row)
      }}
      onEditById={(id) => {
        const row = rowsById.get(id)
        if (row) setFormTarget(row)
      }}
      onTogglePause={(row) => void togglePause(row)}
      onRunNow={setRunCandidate}
      onDelete={setDeleteCandidate}
      eligibleClients={eligibleClients}
      recipients={recipients}
      onBulkDone={(result, title) => {
        clearFeedback()
        setBulkResult(result)
        if (title) setNotice({ variant: "success", title })
        void refetch()
      }}
      listHeadingRef={listHeadingRef}
    >
      {formDrawer}
      {rowDialogs}
    </ScheduleList>
  )
}

interface ScheduleListProps {
  rows: ScheduleRow[]
  hasLoaded: boolean
  isInitialLoading: boolean
  isRefreshing: boolean
  error: string | null
  canManage: boolean
  queriesCount: number
  eligibleCount: number
  dependencyError: string | null
  onRetryDependencies: () => void
  queryTitles: ReadonlyMap<number, string>
  busyId: number | null
  notices: React.ReactNode
  onRefresh: () => void
  onRetry: () => void
  onCreate: () => void
  onEdit: (row: ScheduleRow) => void
  onEditById: (id: number) => void
  onTogglePause: (row: ScheduleRow) => void
  onRunNow: (row: ScheduleRow) => void
  onDelete: (row: ScheduleRow) => void
  eligibleClients: Client[]
  recipients: ReturnType<typeof useNotificationRecipients>
  onBulkDone: (result: BulkResult<number>, title?: string) => void
  listHeadingRef: React.RefObject<HTMLHeadingElement>
  children: React.ReactNode
}

function ScheduleList({
  rows,
  hasLoaded,
  isInitialLoading,
  isRefreshing,
  error,
  canManage,
  queriesCount,
  eligibleCount,
  dependencyError,
  onRetryDependencies,
  queryTitles,
  busyId,
  notices,
  onRefresh,
  onRetry,
  onCreate,
  onEdit,
  onEditById,
  onTogglePause,
  onRunNow,
  onDelete,
  eligibleClients,
  recipients,
  onBulkDone,
  listHeadingRef,
  children,
}: ScheduleListProps) {
  const { t } = useTranslation("schedules")
  const [url, setUrl] = useUrlState({
    q: stringParam(""),
    filter: enumParam(FILTERS, "all"),
    query: optionalStringParam(),
    sort: enumParam(SORTS, "next_run"),
    page: numberParam(1, { min: 1, integer: true }),
    size: numberParam(20, { min: 1, max: 100, integer: true }),
    open: optionalStringParam(),
    edit: optionalStringParam(),
  })
  const filter = url.filter as Filter
  const sort = url.sort as Sort
  const pageSize = (PAGE_SIZES as readonly number[]).includes(url.size) ? url.size : 20
  const queryFilter = url.query ? Number(url.query) : null

  // `?edit=ID` (vindo do histórico ou de um link) abre a edição uma vez.
  useEffect(() => {
    if (!url.edit || !hasLoaded) return
    const id = Number(url.edit)
    if (Number.isFinite(id)) onEditById(id)
    setUrl({ edit: null })
  }, [url.edit, hasLoaded, onEditById, setUrl])

  const inQueryScope = useMemo(() => (queryFilter ? rows.filter((r) => r.query_id === queryFilter) : rows), [rows, queryFilter])
  const failingCount = inQueryScope.filter(scheduleHasFailure).length
  const pausedCount = inQueryScope.filter((r) => r.paused).length

  const filtered = useMemo(() => {
    const term = normalize(url.q.trim())
    return inQueryScope
      .filter((r) => (filter === "failing" ? scheduleHasFailure(r) : filter === "paused" ? Boolean(r.paused) : true))
      .filter((r) => !term || normalize(r.queryLabel).includes(term) || r.clientNames.some((n) => normalize(n).includes(term)))
      .sort(compareRows(sort))
  }, [inQueryScope, filter, url.q, sort])

  const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize))
  const page = Math.min(url.page, totalPages)
  const pageRows = useMemo(() => filtered.slice((page - 1) * pageSize, page * pageSize), [filtered, page, pageSize])

  const getId = useCallback((r: ScheduleRow) => r.id, [])
  // `existingItems`: agendamento excluído (aqui ou por outro operador) sai da
  // seleção na próxima carga.
  const bulk = useBulkSelection<ScheduleRow, number>({
    visibleItems: pageRows,
    scopeItems: filtered,
    existingItems: hasLoaded ? rows : null,
    getId,
  })
  const rowsById = useMemo(() => new Map(rows.map((r) => [r.id, r])), [rows])
  // Só o que existe é contado e enviado: confirmação == pedido.
  const selectedRows = useMemo(
    () => Array.from(bulk.selected, (id) => rowsById.get(id)).filter((r): r is ScheduleRow => Boolean(r)),
    [bulk.selected, rowsById],
  )
  const selectedIds = useMemo(() => selectedRows.map((r) => r.id), [selectedRows])

  const [bulkDialog, setBulkDialog] = useState<ScheduleBulkDialogMode | null>(null)
  const [bulkDeleteOpen, setBulkDeleteOpen] = useState(false)
  const [bulkRunning, setBulkRunning] = useState<ScheduleBulkAction | null>(null)
  const [bulkError, setBulkError] = useState<string | null>(null)

  const runBulkAction = async (action: ScheduleBulkAction, params: ScheduleBulkParams = {}) => {
    const ids = selectedIds
    const out = await runChunkedBulk(ids, (chunk) => api.bulkSchedules({ ids: chunk, action, params }))
    // Recusa do pedido inteiro (ex.: `add_clients` com cliente inválido) vale
    // para todos os blocos: sobe como erro único (diálogo / aviso).
    const requestError = chunkedRequestError(out)
    if (requestError) throw new Error(requestError)
    const result = chunkedToBulkResult(ids, out)
    const gone = new Set(out.errors.filter((e) => e.code === "not_found").map((e) => e.id))
    bulk.setSelection(result.failed.map((f) => f.id).filter((id) => !gone.has(id)))
    const title =
      action === "set_interval" && out.updated > 0 ? t("schedules:bulk.intervalSpread", { count: out.updated }) : undefined
    onBulkDone(result, title)
  }

  const runSimpleBulk = async (action: ScheduleBulkAction) => {
    setBulkRunning(action)
    setBulkError(null)
    try {
      await runBulkAction(action)
      setBulkDeleteOpen(false)
    } catch (err) {
      setBulkError(err instanceof Error ? err.message : String(err))
      setBulkDeleteOpen(false)
    } finally {
      setBulkRunning(null)
    }
  }

  const bulkActions: BulkAction[] = canManage
    ? [
        { key: "pause", label: t("schedules:bulk.actions.pause"), icon: <PauseIcon size={14} aria-hidden="true" />, onClick: () => void runSimpleBulk("pause"), loading: bulkRunning === "pause" },
        { key: "resume", label: t("schedules:bulk.actions.resume"), icon: <PlayIcon size={14} aria-hidden="true" />, onClick: () => void runSimpleBulk("resume"), loading: bulkRunning === "resume" },
        { key: "notify", label: t("schedules:bulk.actions.notify"), icon: <BellIcon size={14} aria-hidden="true" />, onClick: () => setBulkDialog("notify") },
        { key: "interval", label: t("schedules:bulk.actions.interval"), icon: <ClockIcon size={14} aria-hidden="true" />, onClick: () => setBulkDialog("interval") },
        { key: "lookback", label: t("schedules:bulk.actions.lookback"), onClick: () => setBulkDialog("lookback") },
        { key: "clients", label: t("schedules:bulk.actions.clients"), icon: <UsersIcon size={14} aria-hidden="true" />, onClick: () => setBulkDialog("clients") },
        { key: "delete", label: t("schedules:bulk.actions.delete"), icon: <Trash2Icon size={14} aria-hidden="true" />, variant: "danger", onClick: () => setBulkDeleteOpen(true) },
      ]
    : []

  const clearFilters = () => setUrl({ q: "", filter: "all", query: null, page: 1 })
  const pagination: PaginationConfig = { current: page, pageSize, total: filtered.length, showSizeChanger: true, showTotal: true }

  const filterLabels: Record<Filter, string> = {
    all: t("schedules:filters.all", { count: inQueryScope.length }),
    failing: t("schedules:filters.failing", { count: failingCount }),
    paused: t("schedules:filters.paused", { count: pausedCount }),
  }

  const renderEmpty = () => {
    if (rows.length === 0) {
      const missingQuery = queriesCount === 0
      const missingClients = eligibleCount === 0
      return (
        <EmptyState
          icon={<CalendarIcon size={40} aria-hidden="true" />}
          title={t("schedules:empty.firstUseTitle")}
          description={
            missingQuery ? t("schedules:empty.needQuery") : missingClients ? t("schedules:empty.needClient") : t("schedules:empty.firstUseDescription")
          }
          headingLevel={3}
          action={
            missingQuery ? (
              <Button asChild variant="outline">
                <Link to="/queries">{t("schedules:empty.goToQueries")}</Link>
              </Button>
            ) : missingClients ? (
              <Button asChild variant="outline">
                <Link to="/integrations">{t("schedules:empty.goToIntegrations")}</Link>
              </Button>
            ) : canManage ? (
              <Button leftIcon={<PlusIcon size={16} aria-hidden="true" />} onClick={onCreate}>
                {t("schedules:page.newSchedule")}
              </Button>
            ) : undefined
          }
        />
      )
    }
    const active: string[] = []
    if (queryFilter !== null) active.push(t("schedules:empty.activeQuery", { query: queryTitles.get(queryFilter) ?? t("schedules:queryFallback", { id: queryFilter }) }))
    if (filter === "failing") active.push(t("schedules:filters.failingName"))
    if (filter === "paused") active.push(t("schedules:filters.pausedName"))
    if (url.q.trim()) active.push(t("schedules:empty.activeSearch", { q: url.q.trim() }))
    return (
      <EmptyState
        icon={<SearchIcon size={40} aria-hidden="true" />}
        title={t("schedules:empty.noMatchTitle")}
        description={t("schedules:empty.noMatchDescription", { filters: active.join(" · ") })}
        headingLevel={3}
        action={
          <Button variant="outline" onClick={clearFilters}>
            {t("schedules:empty.clearFilters")}
          </Button>
        }
      />
    )
  }

  return (
    <div className="space-y-5">
      <PageHeader
        icon={<CalendarIcon size={24} aria-hidden="true" />}
        title={t("schedules:page.title")}
        description={t("schedules:page.description")}
        actions={
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" onClick={onRefresh} leftIcon={<RefreshCcwIcon size={16} aria-hidden="true" />} loading={isRefreshing}>
              {t("schedules:page.refresh")}
            </Button>
            {canManage && (
              <Button leftIcon={<PlusIcon size={16} aria-hidden="true" />} onClick={onCreate}>
                {t("schedules:page.newSchedule")}
              </Button>
            )}
          </div>
        }
      />

      {dependencyError && (
        <Notice
          variant="warning"
          title={t("schedules:feedback.dependenciesUnavailable")}
          action={
            <Button variant="outline" size="sm" onClick={onRetryDependencies}>
              {t("schedules:feedback.retry")}
            </Button>
          }
        >
          {dependencyError}
        </Notice>
      )}

      {hasLoaded && error && (
        <Notice
          variant="warning"
          title={t("schedules:feedback.refreshFailed")}
          action={
            <Button variant="outline" size="sm" onClick={onRetry}>
              {t("schedules:feedback.retry")}
            </Button>
          }
        >
          {error}
        </Notice>
      )}

      {hasLoaded && rows.length > 0 && (
        <div className="space-y-3">
          <div className="flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
            <div className="flex flex-col gap-3 sm:flex-row sm:items-end">
              <div className="w-full sm:w-72">
                <Input
                  type="search"
                  label={t("schedules:filters.searchLabel")}
                  placeholder={t("schedules:filters.searchPlaceholder")}
                  value={url.q}
                  onChange={(event: React.ChangeEvent<HTMLInputElement>) => setUrl({ q: event.target.value, page: 1 })}
                  leftIcon={<SearchIcon size={16} aria-hidden="true" />}
                />
              </div>
              <div className="inline-flex flex-wrap rounded-lg border border-border bg-surface p-0.5" role="group" aria-label={t("schedules:filters.groupLabel")}>
                {FILTERS.map((value) => (
                  <button
                    key={value}
                    type="button"
                    aria-pressed={filter === value}
                    onClick={() => setUrl({ filter: value, page: 1 })}
                    className={`min-h-8 rounded-md px-3 text-sm font-medium transition-colors focus-ring ${
                      filter === value ? "bg-primary-600 text-text-inverse" : "text-text-secondary hover:bg-surface-tertiary hover:text-text"
                    }`}
                  >
                    {filterLabels[value]}
                  </button>
                ))}
              </div>
            </div>
            <div className="w-full sm:w-64">
              <Select
                label={t("schedules:filters.sortLabel")}
                options={SORTS.map((value) => ({ value, label: t(`schedules:filters.sort.${value === "-last_run" ? "lastRun" : value === "next_run" ? "nextRun" : value}`) }))}
                value={sort}
                onValueChange={(value) => setUrl({ sort: String(value) as Sort, page: 1 })}
              />
            </div>
          </div>
          {queryFilter !== null && (
            <div className="flex flex-wrap items-center gap-2 text-sm text-text-secondary">
              <span>
                {t("schedules:filters.byQuery", { query: queryTitles.get(queryFilter) ?? t("schedules:queryFallback", { id: queryFilter }) })}
              </span>
              <Button variant="ghost" size="sm" leftIcon={<XIcon size={14} aria-hidden="true" />} onClick={() => setUrl({ query: null, page: 1 })}>
                {t("schedules:filters.removeQueryFilter")}
              </Button>
            </div>
          )}
        </div>
      )}

      {notices}
      {bulkError && (
        <Notice variant="danger" title={t("schedules:bulk.requestFailed")} announce="action" onDismiss={() => setBulkError(null)}>
          {bulkError}
        </Notice>
      )}

      <BulkActionBar
        count={selectedIds.length}
        onClear={bulk.clearSelection}
        selectionLabel={t("schedules:bulk.selected", { count: selectedIds.length })}
        outOfScopeCount={bulk.outOfScopeCount}
        selectAll={{
          total: filtered.length,
          onSelectAll: () => bulk.selectIds(filtered.map((r) => r.id)),
          label: t("schedules:bulk.selectAll", { count: filtered.length }),
        }}
        actions={bulkActions}
      />

      <section aria-labelledby="schedules-list-heading">
        <h2 id="schedules-list-heading" ref={listHeadingRef} tabIndex={-1} className="sr-only">
          {t("schedules:list.heading")}
        </h2>
        {!hasLoaded && error && !isInitialLoading ? (
          <ErrorState title={t("schedules:feedback.loadError")} message={error} onRetry={onRetry} headingLevel={3} />
        ) : hasLoaded && filtered.length === 0 ? (
          renderEmpty()
        ) : (
          <SchedulesTable
            rows={pageRows}
            loading={isInitialLoading}
            refreshing={isRefreshing}
            canManage={canManage}
            busyId={busyId}
            expandedId={url.open ? Number(url.open) : null}
            onToggleExpand={(id) => setUrl({ open: url.open === String(id) ? null : String(id) })}
            selection={canManage ? { ...bulk.tableSelection, getRowLabel: (r) => r.targetLabel, headerLabel: t("schedules:bulk.selectPage") } : undefined}
            pagination={pagination}
            onPaginationChange={(next) => setUrl({ page: next.current, size: next.pageSize })}
            onEdit={onEdit}
            onTogglePause={onTogglePause}
            onRunNow={onRunNow}
            onDelete={onDelete}
          />
        )}
      </section>

      <ConfirmDialog
        open={bulkDeleteOpen}
        title={t("schedules:bulk.deleteDialog.title", { count: selectedRows.length })}
        description={
          <div className="space-y-2">
            <p>{t("schedules:bulk.deleteDialog.description", { count: selectedRows.length })}</p>
            <ul className="max-h-48 list-disc space-y-1 overflow-auto pl-5 text-sm">
              {selectedRows.slice(0, 20).map((r) => (
                <li key={r.id}>{r.targetLabel}</li>
              ))}
            </ul>
            {selectedRows.length > 20 && <p className="text-sm">{t("schedules:bulk.deleteDialog.andMore", { count: selectedRows.length - 20 })}</p>}
            <p className="text-sm">{t("schedules:deleteDialog.historyKept")}</p>
          </div>
        }
        confirmLabel={t("schedules:bulk.deleteDialog.confirm", { count: selectedRows.length })}
        typedConfirmation={selectedRows.length > TYPED_CONFIRM_THRESHOLD ? t("schedules:bulk.deleteDialog.typedPhrase", { count: selectedRows.length }) : undefined}
        loading={bulkRunning === "delete"}
        onConfirm={() => runSimpleBulk("delete")}
        onClose={() => bulkRunning !== "delete" && setBulkDeleteOpen(false)}
      />

      <ScheduleBulkDialog
        open={bulkDialog !== null}
        mode={bulkDialog ?? "notify"}
        count={selectedIds.length}
        eligibleClients={eligibleClients}
        recipients={recipients}
        onClose={() => setBulkDialog(null)}
        onConfirm={async (action, params) => {
          await runBulkAction(action, params)
          setBulkDialog(null)
        }}
      />

      {children}
    </div>
  )
}

export default SchedulesPage
