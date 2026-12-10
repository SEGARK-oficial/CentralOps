"use client"

/**
 * Detecções — fila de triagem multi-tenant.
 *
 * Tarefa: percorrer as detecções de vários tenants e reconhecer, encerrar ou
 * reabrir as abertas mais severas sem nenhuma ficar fora de vista.
 *
 * - Abas de status com o total do SERVIDOR (`/detections/counts`, mesmo
 *   predicado da lista); "—" enquanto carrega ou se falhar, nunca 0.
 * - Paginação real (`offset`) sobre o total do status ativo.
 * - Filtros, ordenação, página e detecção aberta na URL (link direto abre o
 *   drawer, mesmo que o item não esteja na página).
 * - A organização da barra global de filtros AGE aqui (`organization_id`) e é
 *   espelhada na URL (`?org=`), para o link compartilhado levar o escopo.
 * - Triagem em lote com seleção, confirmação para encerrar e "Desfazer".
 *
 * Atualização automática é OPCIONAL (desligada por padrão, preferência local):
 * numa fila de triagem, detecções novas chegam o tempo todo e a lista ordena
 * por "última vez vista", então um refresh periódico muda a ordem sob o
 * ponteiro. Ligada, ela é silenciosa (sem anúncio a cada ciclo), pausa com a
 * aba oculta e durante uma ação/confirmação, e a seleção e o item aberto são
 * por id — sobrevivem à reordenação.
 */
import type React from "react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router-dom"
import { CheckIcon, DownloadIcon, EyeIcon, RefreshCwIcon, RotateCcwIcon, ShieldAlertIcon, Undo2Icon } from "lucide-react"
import { DetectionsTable, detectionDisplayName, organizationDisplayName } from "@/components/detections/DetectionsTable"
import { DetectionDetailsDrawer, type DetectionTriageFeedback } from "@/components/detections/DetectionDetailsDrawer"
import {
  DETECTION_SEVERITY_IDS,
  DETECTION_SOURCES,
  isCriticalSeverity,
  severityLabel,
  sourceLabel,
  statusLabel,
} from "@/components/detections/detectionPresentation"
import { detectionsCsvFilename, detectionsToCsv, downloadCsv } from "@/components/detections/detectionsCsv"
import { BulkActionBar, type BulkAction } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { Button } from "@/components/ui/Button/Button"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { FiltersToolbar } from "@/components/ui/FiltersToolbar/FiltersToolbar"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import Select, { type SelectValue } from "@/components/ui/Select/Select"
import { Tabs, TabsList, TabsPanel, TabsTrigger } from "@/components/ui/Tabs/Tabs"
import { usePlatform } from "@/contexts/PlatformContext"
import * as api from "@/services/api"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { DETECTION_BULK_MAX, useDetections, type DetectionQuery, type DetectionStatusTab } from "@/hooks/useDetections"
import { usePermission } from "@/hooks/usePermission"
import { enumListParam, enumParam, numberParam, optionalStringParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import type { BulkResult } from "@/lib/bulk"
import { formatDateTime, formatNumber, timeZoneLabel } from "@/lib/intl"
import { safeStorage } from "@/lib/safeStorage"
import type { DetectionRead, DetectionSort, DetectionSource, DetectionStatus, PaginationConfig } from "@/types"

const STATUS_TABS = ["open", "ack", "closed", "all"] as const
const SORTS = ["-last_seen", "last_seen", "-severity", "severity", "-created_at", "created_at"] as const
const SEVERITY_VALUES = ["1", "2", "3", "4", "5", "6"] as const
const PAGE_SIZE_DEFAULT = 50
const AUTO_REFRESH_MS = 60_000
const AUTO_REFRESH_KEY = "centralops_detections_auto_refresh"

type BulkKind = "ack" | "close" | "reopen"
const BULK_TARGET: Record<BulkKind, DetectionStatus> = { ack: "ack", close: "closed", reopen: "open" }
/** Transições que cada ação de lote aplica (as demais ficam como estão). */
const BULK_ELIGIBLE: Record<BulkKind, (d: DetectionRead) => boolean> = {
  ack: (d) => d.status === "open",
  close: (d) => d.status !== "closed",
  reopen: (d) => d.status !== "open",
}

interface BulkOutcome {
  kind: BulkKind | "undo"
  result: BulkResult<number>
  unchanged: number
  /** Selecionadas que não se aplicavam à ação (ex.: reconhecer uma encerrada). */
  ignored: number
  /** Status anterior de cada uma que mudou — base do "Desfazer". */
  previous: Map<number, DetectionStatus>
}

const getDetectionId = (d: DetectionRead) => d.id

function parsePositiveInt(raw: string | null): number | null {
  if (raw == null || !/^\d+$/.test(raw)) return null
  const n = Number(raw)
  return n > 0 ? n : null
}

const DetectionsPage: React.FC = () => {
  const { t } = useTranslation("detections")
  const canTriage = usePermission("query.run")
  const {
    organizations,
    integrations,
    selectedOrgId,
    setSelectedOrgId,
    selectedPlatform,
    selectedIntegrationId,
  } = usePlatform()

  const [url, setUrl] = useUrlState({
    status: enumParam(STATUS_TABS, "open"),
    sev: enumListParam(SEVERITY_VALUES),
    source: enumListParam(DETECTION_SOURCES),
    q: stringParam(),
    sort: enumParam(SORTS, "-last_seen"),
    page: numberParam(1, { min: 1, integer: true }),
    size: numberParam(PAGE_SIZE_DEFAULT, { min: 10, max: 100, integer: true }),
    org: optionalStringParam(),
    open: optionalStringParam({ history: "push" }),
  })

  // ── Escopo de organização: barra global ⇄ URL ──────────────────────────────
  // Link direto com `?org=` vence a seleção salva; sem `?org=`, a seleção da
  // barra global vai para a URL. Depois, quem mudar (barra ou Voltar) puxa o
  // outro lado.
  const urlOrg = parsePositiveInt(url.org)
  const orgSyncRef = useRef<{ url: number | null; ctx: number | null } | null>(null)
  useEffect(() => {
    const prev = orgSyncRef.current
    orgSyncRef.current = { url: urlOrg, ctx: selectedOrgId }
    if (urlOrg === selectedOrgId) return
    if (prev === null) {
      if (urlOrg != null) setSelectedOrgId(urlOrg)
      else setUrl({ org: selectedOrgId != null ? String(selectedOrgId) : null })
      return
    }
    if (selectedOrgId !== prev.ctx) setUrl({ org: selectedOrgId != null ? String(selectedOrgId) : null, page: 1 })
    else if (urlOrg !== prev.url) setSelectedOrgId(urlOrg)
  }, [urlOrg, selectedOrgId, setSelectedOrgId, setUrl])
  const organizationId = urlOrg ?? selectedOrgId
  const organizationName = useMemo(
    () => (organizationId != null ? organizations.find((o) => o.id === organizationId)?.name ?? null : null),
    [organizations, organizationId],
  )

  // ── Preferência: atualização automática ────────────────────────────────────
  const [autoRefresh, setAutoRefresh] = useState(() => safeStorage.getItem(AUTO_REFRESH_KEY) === "1")
  const toggleAutoRefresh = (next: boolean) => {
    setAutoRefresh(next)
    if (next) safeStorage.setItem(AUTO_REFRESH_KEY, "1")
    else safeStorage.removeItem(AUTO_REFRESH_KEY)
  }

  const [bulkBusy, setBulkBusy] = useState<BulkKind | "undo" | null>(null)
  const [confirmBulkClose, setConfirmBulkClose] = useState(false)

  const severityIds = useMemo(() => url.sev.map(Number), [url.sev])
  const query: DetectionQuery = {
    status: url.status,
    organizationId,
    severityIds,
    sources: url.source,
    q: url.q,
    sort: url.sort as DetectionSort,
    page: url.page,
    pageSize: url.size,
  }

  const {
    detections,
    counts,
    activeTotal,
    isInitialLoading,
    isRefreshing,
    countsLoading,
    listError,
    countsError,
    lastUpdatedAt,
    refetch,
    triage,
    bulkSetStatus,
    fetchAllInScope,
  } = useDetections(query, {
    pollIntervalMs: autoRefresh && !bulkBusy && !confirmBulkClose ? AUTO_REFRESH_MS : undefined,
  })

  // Cache de linhas já vistas (por id): a seleção sobrevive à paginação e aos
  // filtros, e a confirmação/CSV/"Desfazer" precisam dos dados de cada uma.
  const rowCacheRef = useRef(new Map<number, DetectionRead>())
  const rememberRows = useCallback((rows: DetectionRead[]) => {
    for (const d of rows) rowCacheRef.current.set(d.id, d)
  }, [])
  rememberRows(detections)

  // Página além do fim (ex.: encerrou tudo da última página) → volta para a última.
  useEffect(() => {
    if (activeTotal == null) return
    const lastPage = Math.max(1, Math.ceil(activeTotal / url.size))
    if (url.page > lastPage) setUrl({ page: lastPage })
  }, [activeTotal, url.page, url.size, setUrl])

  // ── Seleção ────────────────────────────────────────────────────────────────
  const bulk = useBulkSelection<DetectionRead, number>({ visibleItems: detections, getId: getDetectionId })
  // Sem memo de propósito: o cache muda (status após o lote, lista nova) sem
  // a seleção mudar, e a seleção tem no máximo 500 itens.
  const selectedRows = Array.from(bulk.selected, (id) => rowCacheRef.current.get(id)).filter(
    (d): d is DetectionRead => d != null,
  )
  const qLower = url.q.trim().toLowerCase()
  const matchesCurrentFilter = useCallback(
    (d: DetectionRead) =>
      (url.status === "all" || d.status === url.status) &&
      (organizationId == null || d.organization_id === organizationId) &&
      (severityIds.length === 0 || severityIds.includes(d.severity_id)) &&
      (url.source.length === 0 || url.source.includes(d.source)) &&
      (!qLower || `${d.rule_name ?? ""} ${d.rule_id ?? ""}`.toLowerCase().includes(qLower)),
    [url.status, url.source, organizationId, severityIds, qLower],
  )
  const outOfFilterCount = selectedRows.filter((d) => !matchesCurrentFilter(d)).length

  // ── Drawer (`?open=<id>`) ──────────────────────────────────────────────────
  const openId = parsePositiveInt(url.open)
  const [drawerDetection, setDrawerDetection] = useState<DetectionRead | null>(null)
  const [drawerLoading, setDrawerLoading] = useState(false)
  const [drawerLoadError, setDrawerLoadError] = useState<string | null>(null)
  const [drawerReloadKey, setDrawerReloadKey] = useState(0)
  const [triageError, setTriageError] = useState<string | null>(null)
  const [drawerFeedback, setDrawerFeedback] = useState<Omit<DetectionTriageFeedback, "onDismiss" | "undoing"> | null>(null)
  const [undoingSingle, setUndoingSingle] = useState(false)
  const drawerDetectionRef = useRef(drawerDetection)
  drawerDetectionRef.current = drawerDetection
  const detectionsRef = useRef(detections)
  detectionsRef.current = detections

  useEffect(() => {
    setTriageError(null)
    setDrawerFeedback(null)
    if (openId == null) {
      setDrawerDetection(null)
      setDrawerLoadError(null)
      setDrawerLoading(false)
      return
    }
    if (drawerDetectionRef.current?.id === openId) return
    const inList = detectionsRef.current.find((d) => d.id === openId)
    if (inList) {
      setDrawerDetection(inList)
      setDrawerLoadError(null)
      return
    }
    // Link direto para um item fora da página atual.
    const controller = new AbortController()
    setDrawerDetection(null)
    setDrawerLoading(true)
    setDrawerLoadError(null)
    api
      .getDetection(openId, { signal: controller.signal })
      .then((d) => {
        if (controller.signal.aborted) return
        rememberRows([d])
        setDrawerDetection(d)
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return
        setDrawerLoadError(err instanceof Error && err.message ? err.message : t("detailsDrawer.loadErrorTitle"))
      })
      .finally(() => {
        if (!controller.signal.aborted) setDrawerLoading(false)
      })
    return () => controller.abort()
  }, [openId, drawerReloadKey, rememberRows, t])

  // Lista nova traz a versão mais recente do item aberto (contagem, última vez).
  useEffect(() => {
    const current = drawerDetectionRef.current
    if (!current) return
    const fresh = detections.find((d) => d.id === current.id)
    if (fresh && fresh !== current) setDrawerDetection(fresh)
  }, [detections])

  // Foco útil quando o acionador some (ex.: a linha reconhecida saiu da aba
  // "Abertas"): sem isto o foco cairia no <body> ao fechar o drawer.
  const resultsHeadingRef = useRef<HTMLHeadingElement>(null)
  const focusResultsIfLost = useCallback(() => {
    window.requestAnimationFrame(() => {
      const active = document.activeElement
      if (!active || active === document.body || !active.isConnected) resultsHeadingRef.current?.focus()
    })
  }, [])

  const openDetection = useCallback(
    (d: DetectionRead) => {
      setDrawerDetection(d)
      setUrl({ open: String(d.id) })
    },
    [setUrl],
  )
  const closeDrawer = () => {
    setUrl({ open: null }, { history: "replace" })
    focusResultsIfLost()
  }

  const handleTriage = async (id: number, status: DetectionStatus) => {
    setTriageError(null)
    setDrawerFeedback(null)
    const previous = drawerDetectionRef.current?.id === id ? drawerDetectionRef.current.status : undefined
    try {
      const updated = await triage(id, status)
      rememberRows([updated])
      setDrawerDetection((prev) => (prev && prev.id === id ? updated : prev))
      const revertTo = previous && previous !== status && status !== "open" ? previous : null
      setDrawerFeedback({
        message: t(`feedback.single.${status}`),
        onUndo: revertTo
          ? async () => {
              setUndoingSingle(true)
              try {
                const reverted = await triage(id, revertTo)
                rememberRows([reverted])
                setDrawerDetection((prev) => (prev && prev.id === id ? reverted : prev))
                setDrawerFeedback({ message: t("feedback.undone") })
              } catch (err) {
                setTriageError(err instanceof Error ? err.message : t("list.feedback.triageError"))
              } finally {
                setUndoingSingle(false)
              }
            }
          : undefined,
      })
    } catch (err) {
      setTriageError(err instanceof Error ? err.message : t("list.feedback.triageError"))
    }
  }

  // ── Lote ───────────────────────────────────────────────────────────────────
  const [bulkOutcome, setBulkOutcome] = useState<BulkOutcome | null>(null)
  const [selectingAll, setSelectingAll] = useState(false)
  const outcomeRef = useRef<HTMLDivElement>(null)

  // Depois de um lote o acionador costuma sumir (seleção limpa → barra
  // desmonta): o foco vai para o resultado. Espera a confirmação fechar, que
  // devolve o foco ao acionador antes.
  useEffect(() => {
    if (!bulkOutcome || confirmBulkClose) return
    const raf = window.requestAnimationFrame(() => outcomeRef.current?.focus())
    return () => window.cancelAnimationFrame(raf)
  }, [bulkOutcome, confirmBulkClose])

  const runBulkStatus = async (kind: BulkKind, ids: number[]) => {
    const rows = ids.map((id) => rowCacheRef.current.get(id))
    const eligible = rows.filter((d): d is DetectionRead => d != null && BULK_ELIGIBLE[kind](d))
    const unknownIds = ids.filter((id) => !rowCacheRef.current.has(id))
    const targetIds = [...eligible.map((d) => d.id), ...unknownIds]
    const ignored = ids.length - targetIds.length
    const previous = new Map<number, DetectionStatus>(eligible.map((d) => [d.id, d.status]))
    const target = BULK_TARGET[kind]
    setBulkBusy(kind)
    setBulkOutcome(null)
    try {
      const res = targetIds.length
        ? await bulkSetStatus(targetIds, target)
        : { processed: 0, updated: 0, unchanged: 0, errors: [] }
      const failedIds = new Set(res.errors.map((e) => e.id))
      const succeeded = targetIds.filter((id) => !failedIds.has(id))
      for (const id of succeeded) {
        const row = rowCacheRef.current.get(id)
        if (row) rowCacheRef.current.set(id, { ...row, status: target })
      }
      for (const id of failedIds) previous.delete(id)
      setBulkOutcome({
        kind,
        result: { succeeded, failed: res.errors.map((e) => ({ id: e.id, error: e.message })), skipped: [] },
        unchanged: res.unchanged,
        ignored,
        previous,
      })
      // Falhas ficam selecionadas (para "Tentar as que falharam"); o resto sai.
      bulk.setSelection(failedIds)
    } finally {
      setBulkBusy(null)
    }
  }

  const undoBulk = async (outcome: BulkOutcome) => {
    const groups = new Map<DetectionStatus, number[]>()
    for (const [id, status] of outcome.previous) groups.set(status, [...(groups.get(status) ?? []), id])
    setBulkBusy("undo")
    try {
      const succeeded: number[] = []
      const failed: BulkResult<number>["failed"] = []
      for (const [status, ids] of groups) {
        const res = await bulkSetStatus(ids, status)
        const failedIds = new Set(res.errors.map((e) => e.id))
        for (const id of ids) {
          if (failedIds.has(id)) continue
          succeeded.push(id)
          const row = rowCacheRef.current.get(id)
          if (row) rowCacheRef.current.set(id, { ...row, status })
        }
        failed.push(...res.errors.map((e) => ({ id: e.id, error: e.message })))
      }
      setBulkOutcome({ kind: "undo", result: { succeeded, failed, skipped: [] }, unchanged: 0, ignored: 0, previous: new Map() })
    } finally {
      setBulkBusy(null)
    }
  }

  const exportSelected = () => {
    const csv = detectionsToCsv(selectedRows, {
      headers: {
        id: t("csv.id"),
        organization: t("csv.organization"),
        rule: t("csv.rule"),
        ruleId: t("csv.ruleId"),
        severity: t("csv.severity"),
        status: t("csv.status"),
        source: t("csv.source"),
        occurrences: t("csv.occurrences"),
        firstSeen: t("csv.firstSeen"),
        lastSeen: t("csv.lastSeen"),
        createdAt: t("csv.createdAt"),
        dedupKey: t("csv.dedupKey"),
      },
      severity: (s) => severityLabel(t, s),
      status: (s) => statusLabel(t, s),
      source: (s) => sourceLabel(t, s),
    })
    downloadCsv(detectionsCsvFilename(), csv)
  }

  // "Selecionar todas" é do filtro EM QUE FOI PEDIDO: mudar o filtro durante
  // a carga aborta o pedido e descarta a resposta (não seleciona ids de outro
  // recorte).
  const scopeKey = JSON.stringify([url.status, organizationId, url.sev, url.source, url.q.trim()])
  const scopeKeyRef = useRef(scopeKey)
  scopeKeyRef.current = scopeKey
  const selectAllCtrlRef = useRef<AbortController | null>(null)
  useEffect(() => {
    selectAllCtrlRef.current?.abort()
    selectAllCtrlRef.current = null
    setSelectingAll(false)
  }, [scopeKey])
  useEffect(() => () => selectAllCtrlRef.current?.abort(), [])

  const selectAllInScope = async () => {
    selectAllCtrlRef.current?.abort()
    const controller = new AbortController()
    selectAllCtrlRef.current = controller
    const requestedFor = scopeKeyRef.current
    setSelectingAll(true)
    try {
      const rows = await fetchAllInScope(controller.signal)
      if (controller.signal.aborted || scopeKeyRef.current !== requestedFor) return
      rememberRows(rows)
      bulk.selectIds(rows.map((d) => d.id))
    } catch {
      // A seleção atual fica intacta; o botão continua disponível.
    } finally {
      if (selectAllCtrlRef.current === controller) {
        selectAllCtrlRef.current = null
        setSelectingAll(false)
      }
    }
  }

  const eligibleCount = (kind: BulkKind) => selectedRows.filter(BULK_ELIGIBLE[kind]).length
  const noPermission = t("bulk.noPermission")
  const bulkActions: BulkAction[] = [
    {
      key: "ack",
      label: t("bulk.actions.ack"),
      icon: <EyeIcon size={14} />,
      onClick: () => void runBulkStatus("ack", Array.from(bulk.selected)),
      disabled: !canTriage || eligibleCount("ack") === 0 || bulkBusy !== null,
      disabledReason: !canTriage ? noPermission : eligibleCount("ack") === 0 ? t("bulk.reasons.noneOpen") : undefined,
      loading: bulkBusy === "ack",
      "data-testid": "bulk-ack",
    },
    {
      key: "close",
      label: t("bulk.actions.close"),
      icon: <CheckIcon size={14} />,
      onClick: () => setConfirmBulkClose(true),
      disabled: !canTriage || eligibleCount("close") === 0 || bulkBusy !== null,
      disabledReason: !canTriage ? noPermission : eligibleCount("close") === 0 ? t("bulk.reasons.allClosed") : undefined,
      loading: bulkBusy === "close",
      "data-testid": "bulk-close",
    },
    {
      key: "reopen",
      label: t("bulk.actions.reopen"),
      icon: <RotateCcwIcon size={14} />,
      onClick: () => void runBulkStatus("reopen", Array.from(bulk.selected)),
      disabled: !canTriage || eligibleCount("reopen") === 0 || bulkBusy !== null,
      disabledReason: !canTriage ? noPermission : eligibleCount("reopen") === 0 ? t("bulk.reasons.allOpen") : undefined,
      loading: bulkBusy === "reopen",
      "data-testid": "bulk-reopen",
    },
    {
      key: "export",
      label: t("bulk.actions.export"),
      icon: <DownloadIcon size={14} />,
      onClick: exportSelected,
      disabled: selectedRows.length === 0,
      "data-testid": "bulk-export",
    },
  ]

  // Resumo da confirmação de "Encerrar": quantas, quantas críticas, quais orgs.
  const closeRows = selectedRows.filter(BULK_ELIGIBLE.close)
  const closeSummary = {
    count: closeRows.length,
    critical: closeRows.filter((d) => isCriticalSeverity(d.severity_id)).length,
    orgs: Array.from(new Set(closeRows.map((d) => organizationDisplayName(t, d)))).sort((a, b) => a.localeCompare(b)),
    alreadyClosed: selectedRows.length - closeRows.length,
  }

  // ── Filtros ────────────────────────────────────────────────────────────────
  const [searchInput, setSearchInput] = useState(url.q)
  const lastPushedQRef = useRef(url.q)
  useEffect(() => {
    if (url.q !== lastPushedQRef.current) {
      lastPushedQRef.current = url.q
      setSearchInput(url.q)
    }
  }, [url.q])

  const hasFilters = url.sev.length > 0 || url.source.length > 0 || url.q.trim() !== "" || organizationId != null
  const clearFilters = () => {
    lastPushedQRef.current = ""
    setSearchInput("")
    setUrl({ sev: [], source: [], q: "", org: null, page: 1 })
    setSelectedOrgId(null)
  }
  const activeFilterLabels: string[] = []
  if (organizationId != null) {
    activeFilterLabels.push(
      t("list.filters.summary.organization", {
        value: organizationName ?? t("list.table.organizationFallback", { id: organizationId }),
      }),
    )
  }
  if (severityIds.length) {
    activeFilterLabels.push(t("list.filters.summary.severity", { value: severityIds.map((s) => severityLabel(t, s)).join(", ") }))
  }
  if (url.source.length) {
    activeFilterLabels.push(t("list.filters.summary.source", { value: url.source.map((s) => sourceLabel(t, s)).join(", ") }))
  }
  if (url.q.trim()) activeFilterLabels.push(t("list.filters.summary.rule", { value: url.q.trim() }))

  const toList = (v: SelectValue): string[] => (Array.isArray(v) ? v.map(String) : v === "" || v == null ? [] : [String(v)])

  // ── Contagens ──────────────────────────────────────────────────────────────
  const tabCount = (tab: DetectionStatusTab): number | null =>
    counts ? (tab === "all" ? counts.total : counts.by_status[tab] ?? 0) : null

  // Sem contagem (erro no /counts), a paginação ainda anda: total estimado.
  const paginationTotal =
    activeTotal ?? (url.page - 1) * url.size + detections.length + (detections.length === url.size ? 1 : 0)
  const pagination: PaginationConfig = {
    current: url.page,
    pageSize: url.size,
    total: paginationTotal,
    showSizeChanger: true,
    showTotal: activeTotal != null,
  }

  const zone = useMemo(() => timeZoneLabel(new Date()), [])
  const orgNotFound = (listError as { code?: string } | null)?.code === "detection.organization_not_found"
  const integrationName = useMemo(() => {
    const id = drawerDetection?.integration_id
    return id != null ? integrations.find((i) => i.id === id)?.name ?? null : null
  }, [integrations, drawerDetection?.integration_id])

  // ── Render ─────────────────────────────────────────────────────────────────
  const renderOutcome = () => {
    if (!bulkOutcome) return null
    const { kind, result, unchanged, ignored } = bulkOutcome
    const ok = result.succeeded.length
    const failed = result.failed.length
    const summary =
      kind === "undo" ? t("bulk.result.undone", { count: ok }) : t(`bulk.result.${kind}`, { count: ok })
    const notes: string[] = []
    if (unchanged > 0) notes.push(t("bulk.result.unchanged", { count: unchanged }))
    if (ignored > 0) notes.push(t(`bulk.result.ignored.${kind === "undo" ? "ack" : kind}`, { count: ignored }))
    // O contrato não devolve QUAIS ids mudaram. Só dá para desfazer com
    // segurança quando todos os enviados mudaram (nenhum `unchanged`, nenhuma
    // falha) e conhecemos o status anterior de cada um; senão o "Desfazer"
    // poderia reverter a ação de outro operador sobre um item que o servidor
    // contou como já no status pedido.
    const undoable = kind !== "undo" && kind !== "reopen" && bulkOutcome.previous.size > 0
    const canUndo = undoable && unchanged === 0 && failed === 0 && bulkOutcome.previous.size === ok
    if (undoable && !canUndo) notes.push(t("bulk.result.undoUnavailable"))
    const undoButton = canUndo ? (
      <Button
        variant="ghost"
        size="sm"
        leftIcon={<Undo2Icon size={14} />}
        loading={bulkBusy === "undo"}
        disabled={bulkBusy !== null && bulkBusy !== "undo"}
        onClick={() => void undoBulk(bulkOutcome)}
        data-testid="bulk-undo"
      >
        {t("feedback.undo")}
      </Button>
    ) : undefined
    if (failed === 0) {
      return (
        <Notice variant="success" announce="action" title={summary} action={undoButton} onDismiss={() => setBulkOutcome(null)} data-testid="bulk-outcome">
          {notes.length > 0 ? notes.join(" ") : undefined}
        </Notice>
      )
    }
    return (
      <div className="space-y-2">
        <BulkResultNotice
          result={result}
          title={[ok > 0 ? summary : null, t("bulk.result.failed", { count: failed })].filter(Boolean).join(" · ")}
          getItemLabel={(id) => {
            const row = rowCacheRef.current.get(id)
            return row ? `${detectionDisplayName(t, row)} (${organizationDisplayName(t, row)})` : t("list.table.fallbackName", { id })
          }}
          onRetryFailed={kind === "undo" ? undefined : () => void runBulkStatus(kind, result.failed.map((f) => f.id))}
          retrying={bulkBusy === kind}
          onDismiss={() => setBulkOutcome(null)}
          data-testid="bulk-outcome"
        />
        {(notes.length > 0 || undoButton) && (
          <div className="flex flex-wrap items-center gap-2 text-sm text-text-secondary">
            {notes.length > 0 && <span>{notes.join(" ")}</span>}
            {undoButton}
          </div>
        )}
      </div>
    )
  }

  const renderEmpty = () => {
    if (hasFilters) {
      return (
        <EmptyState
          headingLevel={3}
          icon={<ShieldAlertIcon />}
          title={t("list.empty.filteredTitle")}
          description={t("list.empty.filteredDescription", { filters: activeFilterLabels.join(" · ") })}
          action={
            <Button variant="outline" size="sm" onClick={clearFilters} data-testid="detections-clear-filters">
              {t("list.empty.clearFilters")}
            </Button>
          }
        />
      )
    }
    if (counts && counts.total === 0) {
      return (
        <EmptyState
          headingLevel={3}
          icon={<ShieldAlertIcon />}
          title={t("list.empty.firstUseTitle")}
          description={t("list.empty.firstUseDescription")}
          action={
            <Link to="/schedules" className="text-sm font-medium text-primary-700 underline-offset-2 hover:underline focus-ring rounded">
              {t("list.empty.firstUseAction")}
            </Link>
          }
        />
      )
    }
    return (
      <EmptyState
        headingLevel={3}
        icon={<ShieldAlertIcon />}
        title={t(`list.empty.status.${url.status}`)}
        description={url.status === "open" ? t("list.empty.openDescription") : undefined}
        action={
          url.status !== "all" ? (
            <Button variant="outline" size="sm" onClick={() => setUrl({ status: "all", page: 1 })}>
              {t("list.empty.showAll")}
            </Button>
          ) : undefined
        }
      />
    )
  }

  const showPageError = !!listError && detections.length === 0 && !isInitialLoading
  const staleNotice =
    (listError && detections.length > 0) || (countsError && !listError) ? (
      <Notice
        variant="warning"
        title={listError ? t("list.feedback.refreshError") : t("list.feedback.countsError")}
        action={
          <Button variant="ghost" size="sm" onClick={() => void refetch()} leftIcon={<RefreshCwIcon size={14} />}>
            {t("list.feedback.retry")}
          </Button>
        }
      >
        {lastUpdatedAt ? t("list.feedback.showingFrom", { time: formatDateTime(lastUpdatedAt, { timeStyle: "medium" }) }) : undefined}
      </Notice>
    ) : null

  const panelContent = (
    <div className="space-y-3">
      {staleNotice}
      <div ref={outcomeRef} tabIndex={-1} className="space-y-3 focus:outline-none">
        {renderOutcome()}
      </div>
      <BulkActionBar
        count={bulk.selected.size}
        onClear={bulk.clearSelection}
        selectionLabel={t("bulk.selected", { count: bulk.selected.size })}
        outOfScopeCount={outOfFilterCount}
        selectAll={
          activeTotal != null && activeTotal <= DETECTION_BULK_MAX
            ? { total: activeTotal, onSelectAll: () => void selectAllInScope(), loading: selectingAll }
            : undefined
        }
        actions={bulkActions}
      />
      {orgNotFound ? (
        <EmptyState
          headingLevel={3}
          icon={<ShieldAlertIcon />}
          title={t("list.feedback.organizationNotFoundTitle")}
          description={t("list.feedback.organizationNotFound")}
          action={
            <Button variant="outline" size="sm" onClick={() => setSelectedOrgId(null)}>
              {t("list.feedback.showAllOrganizations")}
            </Button>
          }
        />
      ) : showPageError ? (
        <ErrorState headingLevel={3} title={t("list.feedback.loadError")} message={listError?.message} onRetry={() => void refetch()} />
      ) : !isInitialLoading && detections.length === 0 ? (
        renderEmpty()
      ) : (
        <DetectionsTable
          detections={detections}
          loading={isInitialLoading}
          refreshing={isRefreshing}
          onRowClick={openDetection}
          selection={{
            ...bulk.tableSelection,
            getRowLabel: (d) => `${detectionDisplayName(t, d)} — ${organizationDisplayName(t, d)}`,
            headerLabel: t("bulk.selectPage"),
          }}
          pagination={pagination}
          onPaginationChange={(p) => setUrl({ page: p.current, size: p.pageSize })}
        />
      )}
    </div>
  )

  return (
    <div className="space-y-5">
      <PageHeader
        eyebrow={t("list.pageEyebrow")}
        icon={<ShieldAlertIcon size={24} />}
        title={t("list.pageTitle")}
        description={t("list.pageDescription")}
        actions={
          <div className="flex flex-wrap items-center gap-3">
            <Checkbox
              label={t("list.autoRefresh", { seconds: AUTO_REFRESH_MS / 1000 })}
              checked={autoRefresh}
              onChange={(e) => toggleAutoRefresh(e.target.checked)}
              data-testid="detections-auto-refresh"
            />
            <Button
              variant="outline"
              size="sm"
              onClick={() => void refetch()}
              loading={isRefreshing}
              leftIcon={<RefreshCwIcon size={14} />}
            >
              {t("list.refresh")}
            </Button>
          </div>
        }
      />

      <FiltersToolbar
        search={{
          value: searchInput,
          onChange: setSearchInput,
          label: t("list.filters.search"),
          placeholder: t("list.filters.searchPlaceholder"),
          debounceMs: 300,
          onDebouncedChange: (v) => {
            if (v === lastPushedQRef.current) return
            lastPushedQRef.current = v
            setUrl({ q: v, page: 1 })
          },
        }}
        hasActiveFilters={hasFilters}
        onReset={clearFilters}
        data-testid="detections-filters"
      >
        <div className="md:w-44">
          <Select
            label={t("list.filters.severity")}
            multiple
            size="md"
            placeholder={t("list.filters.allSeverities")}
            options={DETECTION_SEVERITY_IDS.map((s) => ({ value: String(s), label: severityLabel(t, s) }))}
            value={url.sev}
            onValueChange={(v) =>
              setUrl({ sev: toList(v).filter((x): x is (typeof SEVERITY_VALUES)[number] => (SEVERITY_VALUES as readonly string[]).includes(x)), page: 1 })
            }
            data-testid="detections-filter-severity"
          />
        </div>
        <div className="md:w-48">
          <Select
            label={t("list.filters.source")}
            multiple
            size="md"
            placeholder={t("list.filters.allSources")}
            options={DETECTION_SOURCES.map((s) => ({ value: s, label: sourceLabel(t, s) }))}
            value={url.source}
            onValueChange={(v) =>
              setUrl({ source: toList(v).filter((x): x is DetectionSource => (DETECTION_SOURCES as readonly string[]).includes(x)), page: 1 })
            }
            data-testid="detections-filter-source"
          />
        </div>
        <div className="md:w-56">
          <Select
            label={t("list.filters.sort")}
            size="md"
            options={SORTS.map((s) => ({ value: s, label: t(`list.sort.${s}`) }))}
            value={url.sort}
            onValueChange={(v) => {
              const next = toList(v)[0]
              if (next && (SORTS as readonly string[]).includes(next)) setUrl({ sort: next as (typeof SORTS)[number], page: 1 })
            }}
            data-testid="detections-sort"
          />
        </div>
      </FiltersToolbar>

      {(organizationId != null || selectedPlatform != null || selectedIntegrationId != null) && (
        <p className="text-xs text-text-secondary" data-testid="detections-scope">
          {organizationId != null
            ? t("list.scope.organization", {
                name: organizationName ?? t("list.table.organizationFallback", { id: organizationId }),
              })
            : t("list.scope.allOrganizations")}
          {(selectedPlatform != null || selectedIntegrationId != null) && <> {t("list.scope.platformIgnored")}</>}
        </p>
      )}

      <Tabs value={url.status} onValueChange={(v) => setUrl({ status: v as DetectionStatusTab, page: 1 })}>
        <div className="flex flex-wrap items-end justify-between gap-2">
          <TabsList ariaLabel={t("list.tabs.ariaLabel")}>
            {STATUS_TABS.map((tab) => {
              const n = tabCount(tab)
              return (
                <TabsTrigger
                  key={tab}
                  value={tab}
                  data-testid={`detections-tab-${tab}`}
                  badge={
                    <span className="font-mono text-xs tabular-nums text-text-tertiary" data-testid={`detections-count-${tab}`}>
                      {n == null ? (
                        <>
                          <span aria-hidden="true">—</span>
                          <span className="sr-only">{countsLoading ? t("list.tabs.countLoading") : t("list.tabs.countUnavailable")}</span>
                        </>
                      ) : (
                        formatNumber(n)
                      )}
                    </span>
                  }
                >
                  {t(`list.tabs.${tab}`)}
                </TabsTrigger>
              )
            })}
          </TabsList>
          <p className="pb-2 text-xs text-text-tertiary" aria-live="off">
            {lastUpdatedAt
              ? t("list.updatedAt", { time: formatDateTime(lastUpdatedAt, { timeStyle: "medium" }), zone })
              : t("list.timesIn", { zone })}
          </p>
        </div>
        <h2 ref={resultsHeadingRef} tabIndex={-1} className="sr-only">
          {t("list.resultsHeading", { status: t(`list.tabs.${url.status}`) })}
        </h2>
        {STATUS_TABS.map((tab) => (
          <TabsPanel key={tab} value={tab}>
            {panelContent}
          </TabsPanel>
        ))}
      </Tabs>

      <ConfirmDialog
        open={confirmBulkClose}
        title={t("confirmClose.bulkTitle", { count: closeSummary.count })}
        description={
          <div className="space-y-2">
            <p>
              {t("confirmClose.bulkSummary", { count: closeSummary.count })}
              {closeSummary.critical > 0 && (
                <strong className="font-semibold text-text"> {t("confirmClose.bulkCritical", { count: closeSummary.critical })}</strong>
              )}
            </p>
            {closeSummary.orgs.length > 0 && (
              <p>
                {closeSummary.orgs.length > 5
                  ? t("confirmClose.bulkOrganizationsMore", {
                      list: closeSummary.orgs.slice(0, 5).join(", "),
                      count: closeSummary.orgs.length - 5,
                    })
                  : t("confirmClose.bulkOrganizations", { count: closeSummary.orgs.length, list: closeSummary.orgs.join(", ") })}
              </p>
            )}
            {closeSummary.alreadyClosed > 0 && <p>{t("confirmClose.bulkIgnored", { count: closeSummary.alreadyClosed })}</p>}
            <p>{t("confirmClose.effect")}</p>
          </div>
        }
        confirmLabel={t("confirmClose.confirmBulk", { count: closeSummary.count })}
        loading={bulkBusy === "close"}
        onClose={() => setConfirmBulkClose(false)}
        onConfirm={async () => {
          await runBulkStatus("close", Array.from(bulk.selected))
          setConfirmBulkClose(false)
        }}
        data-testid="detections-confirm-bulk-close"
      />

      <DetectionDetailsDrawer
        open={openId != null}
        detection={drawerDetection}
        loading={drawerLoading}
        loadError={drawerLoadError}
        onRetryLoad={() => setDrawerReloadKey((k) => k + 1)}
        integrationName={integrationName}
        triageError={triageError}
        feedback={
          drawerFeedback
            ? { ...drawerFeedback, undoing: undoingSingle, onDismiss: () => setDrawerFeedback(null) }
            : null
        }
        onClose={closeDrawer}
        onTriage={handleTriage}
      />
    </div>
  )
}

export default DetectionsPage
