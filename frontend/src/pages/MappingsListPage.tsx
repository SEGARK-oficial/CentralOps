/**
 * MappingsListPage — /mappings
 *
 * - Busca, vendor, tipo de evento, página e "mostrar todos" na URL (Voltar e
 *   link compartilhado preservam o contexto; o editor volta para esta URL).
 * - Colunas: classe OCSF e versão atual (a de versão só quando o backend
 *   devolver `current_version_number` — hoje não devolve).
 * - "sem versão" explica a consequência: os eventos vão para a quarentena.
 * - Vazio por filtro oferece buscar em TODOS os vendors (não só os ativos).
 * - Entrada vinda do Drift (`?action=create&vendor&event_type&prefill_path`):
 *   pré-filtra e, se o mapping existe, leva ao editor com a regra pronta; se
 *   não existe, explica por quê.
 * - Lote: exportar as selecionadas (um pacote JSON) e simular as selecionadas
 *   (status por linha).
 */

import type React from "react"
import { useCallback, useMemo, useState } from "react"
import { Link, useLocation } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { LayoutTemplateIcon, SearchXIcon, FilterXIcon, ExternalLinkIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Notice } from "@/components/ui/Notice/Notice"
import { Button } from "@/components/ui/Button/Button"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Badge } from "@/components/ui/Badge/Badge"
import { HelpTooltip } from "@/components/ui/HelpTooltip/HelpTooltip"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { booleanParam, numberParam, optionalStringParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import { usePlatform } from "@/contexts/PlatformContext"
import { useAuth } from "@/contexts/AuthContext"
import { getMapping, listMappings, postMappingDryRun } from "@/services/api"
import type { MappingListItem } from "@/services/api"
import type { PaginationConfig, TableColumn } from "@/types"
import { formatDateTime } from "@/lib/intl"
import { runBulk, type BulkResult } from "@/lib/bulk"
import { buildMappingExport } from "@/lib/mapping-import"
import { ocsfClassLabel } from "@/data/ocsfTargetCatalog"

type AnyRow = Record<string, unknown>

const PAGE_SIZE = 15

type SimStatus =
  | { state: "running" }
  | { state: "done"; ok: number; failed: number; samples: number }
  | { state: "noVersion" }
  | { state: "error"; message: string }

export const MappingsListPage: React.FC = () => {
  const { t } = useTranslation("mappings")
  const location = useLocation()
  const { selectedOrgId } = usePlatform()
  const { user } = useAuth()
  const needsOrgChoice = user?.organization_id == null && selectedOrgId == null

  const [filters, setFilters] = useUrlState({
    q: stringParam(),
    vendor: stringParam(),
    event_type: stringParam(),
    page: numberParam(1, { min: 1, integer: true }),
    all: booleanParam(false),
    action: optionalStringParam(),
    prefill_path: optionalStringParam(),
  })
  const { q: search, vendor: vendorFilter, event_type: eventTypeFilter, page: currentPage, all: showAll } = filters
  const onlyActive = !showAll
  const fromDrift = filters.action === "create" && !!filters.prefill_path

  const fetcher = useCallback(
    (signal: AbortSignal) => listMappings({ include_rules_count: true, only_active: onlyActive, signal }),
    [onlyActive],
  )
  const { data, error, isInitialLoading, isRefreshing, refetch } = useAsyncResource(fetcher, [onlyActive])
  const items = useMemo(() => data ?? [], [data])

  const vendorOptions = useMemo(
    () => [
      { value: "", label: t("list.filters.allVendors") },
      ...[...new Set([...items.map((m) => m.vendor), ...(vendorFilter ? [vendorFilter] : [])])]
        .sort()
        .map((v) => ({ value: v, label: v })),
    ],
    [items, vendorFilter, t],
  )
  const eventTypeOptions = useMemo(
    () => [
      { value: "", label: t("list.filters.allEventTypes") },
      ...[...new Set([...items.map((m) => m.event_type), ...(eventTypeFilter ? [eventTypeFilter] : [])])]
        .sort()
        .map((et) => ({ value: et, label: et })),
    ],
    [items, eventTypeFilter, t],
  )

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return items.filter((m) => {
      if (vendorFilter && m.vendor !== vendorFilter) return false
      if (eventTypeFilter && m.event_type !== eventTypeFilter) return false
      if (q) {
        const hay = `${m.vendor} ${m.event_type} ${m.description ?? ""}`.toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [items, search, vendorFilter, eventTypeFilter])

  const hasActiveFilters = search.trim() !== "" || vendorFilter !== "" || eventTypeFilter !== ""
  const showVersionColumn = items.some((m) => m.current_version_number != null)
  const backState = { from: `${location.pathname}${location.search}` }

  const pagination: PaginationConfig = { current: currentPage, pageSize: PAGE_SIZE, total: filtered.length, showTotal: true }
  const pageItems = filtered.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE)

  const resetFilters = () => setFilters({ q: "", vendor: "", event_type: "", page: 1 })

  // ── Drift → mapping ───────────────────────────────────────────────────────
  const driftMatch =
    fromDrift && data
      ? items.find((m) => m.vendor === filters.vendor && m.event_type === filters.event_type) ?? null
      : null
  const dismissDrift = () => setFilters({ action: null, prefill_path: null })

  // ── Seleção e lote ────────────────────────────────────────────────────────
  const bulk = useBulkSelection<MappingListItem>({ visibleItems: pageItems, scopeItems: filtered, getId: (m) => m.id })
  const [simStatus, setSimStatus] = useState<Map<string, SimStatus>>(new Map())
  const [simulating, setSimulating] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [bulkResult, setBulkResult] = useState<{ kind: "export" | "simulate"; result: BulkResult<string> } | null>(null)
  const byId = useMemo(() => new Map(items.map((m) => [m.id, m])), [items])
  const labelOf = (id: string) => {
    const m = byId.get(id)
    return m ? `${m.vendor}/${m.event_type}` : id
  }

  async function handleExportSelected() {
    const ids = [...bulk.selected]
    setExporting(true)
    const exports: unknown[] = []
    const result = await runBulk(ids, async (id, signal) => {
      const mapping = await getMapping(id, { signal })
      const current = mapping.versions.find((v) => v.id === mapping.current_version_id)
      if (!current) throw new Error(t("list.bulk.noVersionToExport"))
      exports.push(
        buildMappingExport(current.rules.rules, { vendor: mapping.vendor, event_type: mapping.event_type }, current.rules.preprocess),
      )
    })
    setExporting(false)
    if (exports.length > 0) {
      const bundle = { kind: "centralops.mapping-bundle", version: 1, exported_at: new Date().toISOString(), mappings: exports }
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" })
      const url = URL.createObjectURL(blob)
      const a = document.createElement("a")
      a.href = url
      a.download = `mappings-${new Date().toISOString().slice(0, 10)}.json`
      a.click()
      URL.revokeObjectURL(url)
    }
    setBulkResult({ kind: "export", result })
    bulk.setSelection(result.failed.map((f) => f.id))
  }

  async function handleSimulateSelected(idsArg?: string[]) {
    const ids = idsArg ?? [...bulk.selected]
    setSimulating(true)
    setSimStatus((prev) => {
      const next = new Map(prev)
      ids.forEach((id) => next.set(id, { state: "running" }))
      return next
    })
    const result = await runBulk(ids, async (id, signal) => {
      try {
        const mapping = await getMapping(id, { signal })
        const current = mapping.versions.find((v) => v.id === mapping.current_version_id)
        if (!current) {
          setSimStatus((prev) => new Map(prev).set(id, { state: "noVersion" }))
          return
        }
        const r = await postMappingDryRun(
          {
            rules: current.rules.rules,
            preprocess: current.rules.preprocess,
            vendor: mapping.vendor,
            event_type: mapping.event_type,
            limit: 100,
            organization_id: selectedOrgId ?? undefined,
          },
          { signal },
        )
        setSimStatus((prev) =>
          new Map(prev).set(id, { state: "done", ok: r.ok_count, failed: r.fail_count, samples: r.sample_size }),
        )
      } catch (e) {
        setSimStatus((prev) => new Map(prev).set(id, { state: "error", message: e instanceof Error ? e.message : String(e) }))
        throw e
      }
    })
    setSimulating(false)
    setBulkResult({ kind: "simulate", result })
  }

  // ── Colunas ───────────────────────────────────────────────────────────────
  const columns: TableColumn<AnyRow>[] = [
    { key: "vendor", title: t("list.columns.vendor"), dataIndex: "vendor", width: 130, sortable: true },
    { key: "event_type", title: t("list.columns.eventType"), dataIndex: "event_type", width: 180 },
    {
      key: "ocsf_class_uid",
      title: t("list.columns.ocsfClass"),
      dataIndex: "ocsf_class_uid",
      width: 190,
      render: (_v, row) => {
        const m = row as unknown as MappingListItem
        return <span className="text-sm text-text-secondary">{m.ocsf_class_uid != null ? ocsfClassLabel(m.ocsf_class_uid) : "—"}</span>
      },
    },
    {
      key: "description",
      title: t("common:fields.description"),
      dataIndex: "description",
      render: (_v, row) => {
        const m = row as unknown as MappingListItem
        return <span className="block max-w-[24rem] text-sm text-text-secondary break-words">{m.description ?? "—"}</span>
      },
    },
    ...(showVersionColumn
      ? [
          {
            key: "current_version_number",
            title: t("list.columns.version"),
            dataIndex: "current_version_number",
            width: 90,
            numeric: true,
            render: (_v: unknown, row: AnyRow) => {
              const m = row as unknown as MappingListItem
              return <span className="font-mono text-sm">{m.current_version_number != null ? `v${m.current_version_number}` : "—"}</span>
            },
          } as TableColumn<AnyRow>,
        ]
      : []),
    {
      key: "rules_count",
      title: t("list.columns.rules"),
      dataIndex: "rules_count",
      width: 130,
      numeric: true,
      sortable: true,
      render: (_v, row) => {
        const m = row as unknown as MappingListItem
        if (m.current_version_id == null) {
          return (
            <span className="inline-flex items-center gap-1">
              <Badge variant="warning" size="sm">
                {t("list.columns.noVersion")}
              </Badge>
              <HelpTooltip label={t("list.columns.noVersion")} description={t("list.columns.noVersionExplanation")} />
            </span>
          )
        }
        return <span className="font-mono text-sm">{m.rules_count ?? 0}</span>
      },
    },
    {
      key: "updated_at",
      title: t("common:fields.updatedAt"),
      dataIndex: "updated_at",
      width: 160,
      sortable: true,
      render: (_v, row) => (
        <span className="text-xs text-text-tertiary">{formatDateTime((row as unknown as MappingListItem).updated_at)}</span>
      ),
    },
    ...(simStatus.size > 0
      ? [
          {
            key: "simulation",
            title: t("list.columns.simulation"),
            dataIndex: "id",
            width: 170,
            render: (_v: unknown, row: AnyRow) => {
              const s = simStatus.get((row as unknown as MappingListItem).id)
              if (!s) return <span className="text-xs text-text-tertiary">—</span>
              if (s.state === "running") return <LoadingSpinner size="sm" text={t("list.sim.running")} />
              if (s.state === "noVersion") return <span className="text-xs text-warning-700">{t("list.sim.noVersion")}</span>
              if (s.state === "error") return <span className="text-xs text-danger-700">{t("list.sim.error")}</span>
              if (s.samples === 0) return <span className="text-xs text-text-secondary">{t("list.sim.noSamples")}</span>
              return (
                <span className={s.failed > 0 ? "text-xs font-medium text-danger-700" : "text-xs text-success-700"} data-testid="sim-status">
                  {t("list.sim.result", { count: s.samples, ok: s.ok, failed: s.failed })}
                </span>
              )
            },
          } as TableColumn<AnyRow>,
        ]
      : []),
    {
      key: "actions",
      title: t("common:fields.actions"),
      dataIndex: "id",
      width: 110,
      render: (_v, row) => {
        const m = row as unknown as MappingListItem
        return (
          <Button variant="ghost" size="xs" asChild>
            <Link
              to={`/mappings/${m.id}`}
              state={backState}
              data-testid={`edit-mapping-${m.id}`}
              aria-label={t("list.openAriaLabel", { vendor: m.vendor, eventType: m.event_type })}
            >
              {t("list.open")}
            </Link>
          </Button>
        )
      },
    },
  ]

  return (
    <div data-testid="mappings-list-page" className="flex flex-col gap-6 px-1">
      <PageHeader eyebrow={t("list.eyebrow")} title={t("list.title")} description={t("list.description")} icon={<LayoutTemplateIcon size={20} />} />

      {fromDrift && data && (
        <Notice variant="info" title={t("list.drift.title", { path: filters.prefill_path })} onDismiss={dismissDrift} data-testid="drift-notice">
          {driftMatch ? (
            <span className="flex flex-wrap items-center gap-2">
              {t("list.drift.found", { vendor: driftMatch.vendor, eventType: driftMatch.event_type })}
              <Button variant="outline" size="xs" asChild>
                <Link
                  to={`/mappings/${driftMatch.id}?prefill_path=${encodeURIComponent(filters.prefill_path ?? "")}`}
                  state={backState}
                  data-testid="drift-open-mapping"
                >
                  {t("list.drift.open")}
                </Link>
              </Button>
            </span>
          ) : (
            <span className="flex flex-wrap items-center gap-2">
              {t("list.drift.notFound", { vendor: filters.vendor, eventType: filters.event_type })}
              {onlyActive && (
                <Button variant="outline" size="xs" type="button" onClick={() => setFilters({ all: true, page: 1 })}>
                  {t("list.emptyNoActive.showAll")}
                </Button>
              )}
            </span>
          )}
        </Notice>
      )}

      <div className="flex flex-wrap items-center gap-2" role="search">
        <div className="min-w-[200px] flex-1">
          <Input
            type="search"
            value={search}
            onChange={(e) => setFilters({ q: e.target.value, page: 1 })}
            placeholder={t("list.searchPlaceholder")}
            data-testid="mappings-search"
            aria-label={t("list.searchAriaLabel")}
          />
        </div>
        <Select
          value={vendorFilter}
          onValueChange={(v) => setFilters({ vendor: String(v), page: 1 })}
          options={vendorOptions}
          data-testid="mappings-filter-vendor"
          aria-label={t("list.filters.vendorAriaLabel")}
        />
        <Select
          value={eventTypeFilter}
          onValueChange={(v) => setFilters({ event_type: String(v), page: 1 })}
          options={eventTypeOptions}
          data-testid="mappings-filter-event-type"
          aria-label={t("list.filters.eventTypeAriaLabel")}
        />
        <Button
          variant="outline"
          size="md"
          onClick={resetFilters}
          disabled={!hasActiveFilters}
          leftIcon={<FilterXIcon size={14} />}
          data-testid="mappings-reset-filters"
        >
          {t("list.resetFilters")}
        </Button>
        <label className="flex items-center gap-2 whitespace-nowrap text-sm text-text-secondary">
          <input
            type="checkbox"
            checked={showAll}
            onChange={(e) => setFilters({ all: e.target.checked, page: 1 })}
            data-testid="mappings-show-all"
            className="h-4 w-4 rounded border-border"
          />
          {t("list.showAllVendors")}
        </label>
      </div>

      {error && data && (
        <Notice
          variant="danger"
          title={t("list.reloadError")}
          action={
            <Button variant="outline" size="sm" onClick={() => void refetch()} data-testid="mappings-retry">
              {t("common:actions.retry")}
            </Button>
          }
        >
          {error.message}
        </Notice>
      )}

      {bulkResult && (
        <BulkResultNotice
          result={bulkResult.result}
          getItemLabel={labelOf}
          title={bulkResult.kind === "export" ? t("list.bulk.exportDone", { count: bulkResult.result.succeeded.length }) : t("list.bulk.simulateDone", { count: bulkResult.result.succeeded.length })}
          onRetryFailed={
            bulkResult.result.failed.length > 0
              ? () => (bulkResult.kind === "export" ? void handleExportSelected() : void handleSimulateSelected(bulkResult.result.failed.map((f) => f.id)))
              : undefined
          }
          onDismiss={() => setBulkResult(null)}
          data-testid="mappings-bulk-result"
        />
      )}

      <BulkActionBar
        count={bulk.selected.size}
        onClear={bulk.clearSelection}
        selectionLabel={t("list.bulk.selected", { count: bulk.selected.size })}
        outOfScopeCount={bulk.outOfScopeCount}
        selectAll={
          filtered.length > bulk.selected.size
            ? { total: filtered.length, onSelectAll: () => bulk.selectIds(filtered.map((m) => m.id)), label: t("list.bulk.selectAll", { count: filtered.length }) }
            : undefined
        }
        actions={[
          {
            key: "export",
            label: t("list.bulk.export"),
            onClick: () => void handleExportSelected(),
            loading: exporting,
            "data-testid": "mappings-bulk-export",
          },
          {
            key: "simulate",
            label: t("list.bulk.simulate"),
            onClick: () => void handleSimulateSelected(),
            loading: simulating,
            disabled: needsOrgChoice,
            disabledReason: t("list.bulk.simulateNeedsOrg"),
            "data-testid": "mappings-bulk-simulate",
          },
        ]}
      />

      {isInitialLoading ? (
        <div className="flex justify-center py-8">
          <LoadingSpinner size="lg" text={t("list.loading")} />
        </div>
      ) : error && !data ? (
        <ErrorState title={t("list.loadError")} message={error.message} onRetry={() => void refetch()} headingLevel={2} />
      ) : filtered.length === 0 && hasActiveFilters ? (
        <EmptyState
          icon={<SearchXIcon size={48} aria-hidden="true" />}
          title={t("list.emptyFiltered.title")}
          description={onlyActive ? t("list.emptyFiltered.descriptionActiveOnly") : t("list.emptyFiltered.description")}
          action={
            <div className="flex flex-wrap justify-center gap-2">
              {onlyActive && (
                <Button
                  variant="primary"
                  size="sm"
                  onClick={() => setFilters({ all: true, page: 1 })}
                  leftIcon={<ExternalLinkIcon size={14} aria-hidden="true" />}
                  data-testid="mappings-empty-search-all"
                >
                  {t("list.emptyFiltered.searchAll")}
                </Button>
              )}
              <Button variant="outline" size="sm" onClick={resetFilters} leftIcon={<FilterXIcon size={14} />} data-testid="mappings-empty-clear-filters">
                {t("list.emptyFiltered.clearFilters")}
              </Button>
            </div>
          }
        />
      ) : items.length === 0 && onlyActive ? (
        <EmptyState
          icon={<LayoutTemplateIcon size={48} aria-hidden="true" />}
          title={t("list.emptyNoActive.title")}
          description={t("list.emptyNoActive.description")}
          action={
            <Button variant="outline" size="sm" onClick={() => setFilters({ all: true })} data-testid="mappings-empty-show-all">
              {t("list.emptyNoActive.showAll")}
            </Button>
          }
        />
      ) : (
        <DataTable
          data={filtered as unknown as AnyRow[]}
          columns={columns}
          tableClassName="min-w-[900px]"
          pagination={pagination}
          onPaginationChange={(p) => setFilters({ page: p.current })}
          refreshing={isRefreshing}
          selection={{
            ...(bulk.tableSelection as unknown as {
              selectedIds: ReadonlySet<string>
              onChange: (next: Set<string>) => void
              getRowId: (row: AnyRow) => string
            }),
            getRowLabel: (row: AnyRow) => `${row.vendor as string}/${row.event_type as string}`,
          }}
          emptyMessage={items.length === 0 ? t("list.emptyNoData") : t("list.emptyFiltered.title")}
        />
      )}
    </div>
  )
}

export default MappingsListPage
