/**
 * /pipeline-health — o operador do SOC precisa saber em segundos se a coleta
 * está em dia, quais integrações e destinos exigem ação, por quê, e chegar ao
 * erro ou aos registros.
 *
 * Composição (revisão de UI/UX, seção 8, "Composição-alvo"):
 *   1. Cabeçalho: organização, "Dados de HH:MM:SS" (do `cached_at` do
 *      servidor), "atualiza a cada 60 s", Atualizar (integrações E destinos).
 *   2. Faixa-resumo: frase-veredito + contadores que são os filtros.
 *   3. "Exigem atenção": severidade, depois atraso; inclui destinos.
 *   4. Drawer por etapas (Coleta → Normalização → Quarentena → Entrega).
 *   5. "Todas as integrações": tabela densa e ordenável.
 *   6. "Destinos": tabela pelo endpoint em lote, sempre visível.
 * Filtros, organização, busca e item aberto vivem na URL.
 */
import type React from "react"
import { useCallback, useId, useMemo } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ActivityIcon, RefreshCwIcon } from "lucide-react"
import * as api from "@/services/api"
import { useAuth } from "@/contexts/AuthContext"
import { Button } from "@/components/ui/Button/Button"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import EmptyState from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { HelpTooltip } from "@/components/ui/HelpTooltip"
import { Input } from "@/components/ui/Input/Input"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Select } from "@/components/ui/Select/Select"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useBulkSelection } from "@/hooks/useBulkSelection"
import { enumListParam, optionalStringParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import { formatDateTime, formatNumber } from "@/lib/intl"
import {
  ATTENTION_STATES,
  buildDestinationRow,
  buildIntegrationRow,
  compareBySeverity,
  isCollectingIntegration,
  parseIntegrationKey,
  integrationKey,
  type AttentionRow,
  type DestinationRow,
  type IntegrationRow,
} from "@/components/health/pipelineHealthModel"
import { PipelineSummaryStrip, SUMMARY_FILTERS, type SummaryFilter } from "@/components/health/PipelineSummaryStrip"
import { AttentionTable, DestinationsTable, IntegrationsTable } from "@/components/health/PipelineTables"
import { IntegrationHealthDrawer } from "@/components/health/IntegrationHealthDrawer"
import { usePipelineBulkActions } from "@/components/health/usePipelineBulkActions"

/** Cadência do auto-refresh — igual ao cache do servidor (60 s). */
export const PIPELINE_POLL_MS = 60_000

const timeOpts = { hour: "2-digit", minute: "2-digit", second: "2-digit" } as const

const PipelineHealthPage: React.FC = () => {
  const { t } = useTranslation("dashboard")
  const { user, hasPermission } = useAuth()
  const isAdmin = user?.role === "admin"
  const canReadDestinations = hasPermission("destination.read")
  const canTest = hasPermission("integration.write")
  const canPause = hasPermission("integration.pause")

  const allTableId = useId()
  const destinationsId = useId()

  const [url, setUrl] = useUrlState({
    org: optionalStringParam(),
    status: enumListParam(SUMMARY_FILTERS),
    q: stringParam(),
    open: optionalStringParam({ history: "push" }),
  })
  const orgId = url.org != null && /^\d+$/.test(url.org) ? Number(url.org) : null

  // ── Dados (três leituras independentes; erro numa não apaga as outras) ────
  const integrations = useAsyncResource(() => api.listIntegrations(), [], { pollIntervalMs: PIPELINE_POLL_MS })
  const health = useAsyncResource((signal) => api.listPipelineHealthBatch({ signal }), [], {
    pollIntervalMs: PIPELINE_POLL_MS,
  })
  const destinations = useAsyncResource(
    async (signal) => {
      const [healthRes, listRes] = await Promise.allSettled([
        api.listDestinationsHealth({ signal }),
        api.listDestinations({ include_disabled: true }, { signal }),
      ])
      if (healthRes.status === "rejected") throw healthRes.reason
      const orgById = new Map<string, number | null>(
        listRes.status === "fulfilled" ? listRes.value.map((d) => [d.id, d.organization_id]) : [],
      )
      return { items: healthRes.value.items ?? [], orgById, orgKnown: listRes.status === "fulfilled" }
    },
    [],
    { enabled: canReadDestinations, pollIntervalMs: PIPELINE_POLL_MS },
  )

  // ── Linhas ────────────────────────────────────────────────────────────────
  const allRows = useMemo<IntegrationRow[]>(() => {
    const healthById = new Map((health.data?.items ?? []).map((h) => [h.integration_id, h]))
    const readError = health.data ? null : (health.error?.message ?? null)
    return (integrations.data ?? [])
      .filter(isCollectingIntegration)
      .map((i) => buildIntegrationRow(i, health.data ? (healthById.get(i.id) ?? null) : null, readError))
  }, [health.data, health.error, integrations.data])

  const orgOptions = useMemo(() => {
    const byId = new Map<number, string>()
    for (const r of allRows) byId.set(r.organizationId, r.organizationName || `#${r.organizationId}`)
    return [...byId.entries()].sort((a, b) => a[1].localeCompare(b[1])).map(([value, label]) => ({ value: String(value), label }))
  }, [allRows])
  const orgNameById = useMemo(() => new Map(orgOptions.map((o) => [Number(o.value), o.label])), [orgOptions])

  const scopedRows = useMemo(
    () => (orgId == null ? allRows : allRows.filter((r) => r.organizationId === orgId)),
    [allRows, orgId],
  )

  const destinationRows = useMemo<DestinationRow[]>(() => {
    const data = destinations.data
    if (!data) return []
    return data.items
      .map((d) => buildDestinationRow(d, data.orgById.get(d.destination_id) ?? null))
      .filter((d) => orgId == null || !data.orgKnown || d.organizationId == null || d.organizationId === orgId)
      .sort((a, b) => a.stateRank - b.stateRank || a.name.localeCompare(b.name))
  }, [destinations.data, orgId])

  const destinationOrgLabel = useCallback(
    (row: DestinationRow) =>
      row.organizationId == null
        ? t("pipelineHealthPage.values.global")
        : (orgNameById.get(row.organizationId) ?? `#${row.organizationId}`),
    [orgNameById, t],
  )

  const counts = useMemo(() => {
    const c: Record<SummaryFilter, number> = { unhealthy: 0, degraded: 0, no_reading: 0, paused: 0, awaiting: 0, destinations: 0 }
    for (const r of scopedRows) if (r.state !== "healthy") c[r.state] += 1
    c.destinations = destinationRows.filter((d) => d.problem).length
    return c
  }, [destinationRows, scopedRows])
  const attentionCount = scopedRows.filter((r) => ATTENTION_STATES.has(r.state)).length
  const healthyCount = scopedRows.filter((r) => r.state === "healthy").length

  const attentionRows = useMemo<AttentionRow[]>(
    () =>
      [...scopedRows.filter((r) => ATTENTION_STATES.has(r.state)), ...destinationRows.filter((d) => d.problem)].sort(
        compareBySeverity,
      ),
    [destinationRows, scopedRows],
  )

  const stateFilters = url.status.filter((s): s is Exclude<SummaryFilter, "destinations"> => s !== "destinations")
  const destinationsOnlyProblems = url.status.includes("destinations")
  const query = url.q.trim().toLowerCase()
  const tableRows = useMemo(
    () =>
      scopedRows
        .filter((r) => stateFilters.length === 0 || (stateFilters as string[]).includes(r.state))
        .filter((r) => !query || r.name.toLowerCase().includes(query) || r.organizationName.toLowerCase().includes(query))
        .sort(compareBySeverity),
    // `stateFilters` deriva de `url.status` (identidade estável por URL).
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [scopedRows, url.status, query],
  )
  const visibleDestinationRows = destinationsOnlyProblems ? destinationRows.filter((d) => d.problem) : destinationRows

  // ── Seleção e lote (só integrações) ───────────────────────────────────────
  const rowsById = useMemo(() => new Map(allRows.map((r) => [r.id, r])), [allRows])
  const getRowKey = useCallback((r: IntegrationRow) => r.key, [])
  const bulk = useBulkSelection<IntegrationRow, string>({
    visibleItems: tableRows,
    getId: getRowKey,
    scopeItems: scopedRows,
  })
  const selectedIds = useMemo(
    () => [...bulk.selected].map(parseIntegrationKey).filter((id): id is number => id != null && rowsById.has(id)),
    [bulk.selected, rowsById],
  )
  const { setSelection } = bulk
  const keepSelected = useCallback((ids: number[]) => setSelection(ids.map(integrationKey)), [setSelection])

  const refreshAll = useCallback(() => {
    void integrations.refetch()
    void health.refetch()
    if (canReadDestinations) void destinations.refetch()
  }, [canReadDestinations, destinations, health, integrations])

  const bulkActions = usePipelineBulkActions({
    selectedIds,
    rowsById,
    canTest,
    canPause,
    keepSelected,
    onDone: refreshAll,
  })

  const attentionSelection = {
    selectedIds: bulk.selected as ReadonlySet<string>,
    onChange: (next: Set<string>) => bulk.setSelection(next),
    getRowId: (r: AttentionRow) => r.key,
    getRowLabel: (r: AttentionRow) => r.name,
    isSelectable: (r: AttentionRow) =>
      r.kind === "integration" ? true : { selectable: false as const, reason: t("pipelineHealthPage.bulk.destinationNotSelectable") },
  }
  const integrationSelection = {
    ...bulk.tableSelection,
    getRowLabel: (r: IntegrationRow) => r.name,
  }

  // ── Drawer ────────────────────────────────────────────────────────────────
  const openRow = url.open != null ? (rowsById.get(Number(url.open)) ?? null) : null
  const openDrawer = useCallback((row: IntegrationRow) => setUrl({ open: String(row.id) }), [setUrl])
  const closeDrawer = useCallback(() => setUrl({ open: null }, { history: "replace" }), [setUrl])

  const toggleFilter = (filter: SummaryFilter) => {
    const next = url.status.includes(filter) ? url.status.filter((s) => s !== filter) : [...url.status, filter]
    setUrl({ status: next })
  }
  const clearFilters = () => setUrl({ status: [], q: "" })

  // ── Estados de carga ──────────────────────────────────────────────────────
  const isInitialLoading = integrations.isInitialLoading || (health.isInitialLoading && !health.error)
  const isRefreshing = integrations.isRefreshing || health.isRefreshing || destinations.isRefreshing
  const dataTime = health.data?.cached_at ? formatDateTime(health.data.cached_at, timeOpts) : null
  const destinationProblems = canReadDestinations && destinations.data ? counts.destinations : null

  const activeFilterLabels = [
    ...stateFilters.map((s) => t(`pipelineHealthPage.counters.${s}`)),
    ...(url.q ? [t("pipelineHealthPage.allTable.searchFilter", { q: url.q })] : []),
  ]

  const header = (
    <PageHeader
      icon={<ActivityIcon size={24} />}
      title={t("pipelineHealthPage.title")}
      actions={
        <div className="flex flex-wrap items-center gap-3">
          {orgOptions.length > 1 && (
            <Select
              label={t("pipelineHealthPage.organization.label")}
              size="sm"
              className="min-w-[14rem]"
              options={[{ value: "", label: t("pipelineHealthPage.organization.all") }, ...orgOptions]}
              value={url.org ?? ""}
              onChange={(value) => setUrl({ org: value === "" ? null : String(value) })}
              data-testid="pipeline-org-select"
            />
          )}
          <p className="text-xs text-text-tertiary" data-testid="pipeline-data-time">
            {dataTime ? t("pipelineHealthPage.dataAsOf", { time: dataTime }) : null}
            {dataTime ? " · " : null}
            {t("pipelineHealthPage.autoRefresh")}
          </p>
          <Button
            variant="outline"
            leftIcon={<RefreshCwIcon size={14} />}
            onClick={refreshAll}
            loading={isRefreshing}
            aria-busy={isRefreshing}
            data-testid="pipeline-refresh"
          >
            {t("common:actions.refresh")}
          </Button>
        </div>
      }
    />
  )

  if (integrations.error && !integrations.data) {
    return (
      <div className="space-y-6">
        {header}
        <ErrorState
          title={t("pipelineHealthPage.errors.integrationsLoad")}
          message={integrations.error.message}
          onRetry={() => void integrations.refetch()}
          headingLevel={2}
        />
      </div>
    )
  }

  if (isInitialLoading) {
    return (
      <div className="space-y-6">
        {header}
        <LoadingSpinner size="lg" text={t("pipelineHealthPage.loading")} className="py-20" />
      </div>
    )
  }

  if (allRows.length === 0) {
    return (
      <div className="space-y-6">
        {header}
        <EmptyState
          icon={<ActivityIcon size={32} />}
          headingLevel={2}
          title={t("pipelineHealthPage.firstUse.title")}
          description={t("pipelineHealthPage.firstUse.description")}
          action={
            <Link
              to="/integrations"
              className="inline-flex min-h-[32px] items-center rounded-md bg-primary-600 px-3 text-sm font-medium text-text-inverse hover:bg-primary-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-500"
            >
              {t("pipelineHealthPage.firstUse.action")}
            </Link>
          }
        />
      </div>
    )
  }

  return (
    <div className="space-y-6">
      {header}

      {/* Falha de leitura da saúde: SEM dado anterior, tudo vira "Sem leitura"
          (nunca zeros); COM dado anterior, ele fica e o aviso diz de quando é. */}
      {health.error && (
        <Notice
          variant={health.data ? "warning" : "danger"}
          title={
            health.data
              ? t("pipelineHealthPage.errors.healthStale", { time: dataTime ?? "" })
              : t("pipelineHealthPage.errors.healthLoad")
          }
          action={
            <Button variant="ghost" size="xs" onClick={() => void health.refetch()}>
              {t("common:actions.retry")}
            </Button>
          }
          data-testid="pipeline-health-error"
        >
          {health.error.message}
        </Notice>
      )}
      {integrations.error && integrations.data && (
        <Notice
          variant="warning"
          title={t("pipelineHealthPage.errors.integrationsStale")}
          action={
            <Button variant="ghost" size="xs" onClick={() => void integrations.refetch()}>
              {t("common:actions.retry")}
            </Button>
          }
        >
          {integrations.error.message}
        </Notice>
      )}

      <PipelineSummaryStrip
        total={scopedRows.length}
        attention={attentionCount}
        healthy={healthyCount}
        counts={counts}
        destinationsKnown={destinationProblems != null}
        active={url.status}
        onToggle={toggleFilter}
        controlsId={allTableId}
        destinationsControlsId={destinationsId}
      />

      {bulkActions.notice}

      {bulk.selected.size > 0 && (
        <div className="sticky top-2 z-20">
          <BulkActionBar
            count={selectedIds.length}
            selectionLabel={t("pipelineHealthPage.bulk.selected", { count: selectedIds.length })}
            outOfScopeCount={bulk.outOfScopeCount}
            actions={bulkActions.actions}
            onClear={bulk.clearSelection}
          />
        </div>
      )}

      <section aria-labelledby="pipeline-attention-heading" className="space-y-3">
        <h2 id="pipeline-attention-heading" className="text-lg font-semibold text-text">
          {t("pipelineHealthPage.sections.attention")}{" "}
          <span className="font-normal tabular-nums text-text-tertiary">({formatNumber(attentionRows.length)})</span>
        </h2>
        {attentionRows.length === 0 ? (
          <p className="text-sm text-text-secondary" data-testid="pipeline-attention-empty">
            {t("pipelineHealthPage.sections.attentionEmpty")}
          </p>
        ) : (
          <AttentionTable
            rows={attentionRows}
            selection={attentionSelection}
            onOpen={openDrawer}
            refreshing={isRefreshing}
            canOpenDestination={isAdmin}
            organizationLabel={destinationOrgLabel}
          />
        )}
      </section>

      <section id={allTableId} aria-labelledby="pipeline-all-heading" className="space-y-3">
        <div className="flex flex-wrap items-end justify-between gap-3">
          <h2 id="pipeline-all-heading" className="inline-flex items-center gap-1.5 text-lg font-semibold text-text">
            {t("pipelineHealthPage.sections.all")}{" "}
            <span className="font-normal tabular-nums text-text-tertiary">({formatNumber(tableRows.length)})</span>
            <HelpTooltip
              label={t("pipelineHealthPage.allTable.helpLabel")}
              description={t("pipelineHealthPage.allTable.help")}
            />
          </h2>
          <div className="w-full sm:w-72">
            <Input
              type="search"
              label={t("pipelineHealthPage.search.label")}
              placeholder={t("pipelineHealthPage.search.placeholder")}
              value={url.q}
              onChange={(e) => setUrl({ q: e.target.value })}
              data-testid="pipeline-search"
            />
          </div>
        </div>
        {activeFilterLabels.length > 0 && (
          <p className="flex flex-wrap items-center gap-2 text-sm text-text-secondary" data-testid="pipeline-active-filters">
            {t("pipelineHealthPage.allTable.filteredBy", { filters: activeFilterLabels.join(", ") })}
            <Button variant="ghost" size="xs" onClick={clearFilters}>
              {t("pipelineHealthPage.allTable.clearFilters")}
            </Button>
          </p>
        )}
        <IntegrationsTable
          rows={tableRows}
          selection={integrationSelection}
          onOpen={openDrawer}
          refreshing={isRefreshing}
          emptyMessage={t("pipelineHealthPage.allTable.emptyFiltered")}
        />
      </section>

      <section id={destinationsId} aria-labelledby="pipeline-destinations-heading" className="space-y-3">
        <h2 id="pipeline-destinations-heading" className="text-lg font-semibold text-text">
          {t("pipelineHealthPage.sections.destinations")}
        </h2>
        {!canReadDestinations ? (
          <p className="text-sm text-text-secondary" data-testid="pipeline-destinations-no-access">
            {t("pipelineHealthPage.destinations.noPermission")}
          </p>
        ) : destinations.isInitialLoading ? (
          <LoadingSpinner size="sm" text={t("pipelineHealthPage.destinations.loading")} className="py-6" />
        ) : (
          <>
            {destinations.error && (
              <Notice
                variant={destinations.data ? "warning" : "danger"}
                title={t("pipelineHealthPage.destinations.loadError")}
                action={
                  <Button variant="ghost" size="xs" onClick={() => void destinations.refetch()}>
                    {t("common:actions.retry")}
                  </Button>
                }
                data-testid="pipeline-destinations-error"
              >
                {destinations.error.message}
              </Notice>
            )}
            {destinations.data &&
              (destinationRows.length === 0 ? (
                <p className="text-sm text-text-secondary" data-testid="pipeline-destinations-empty">
                  {t("pipelineHealthPage.destinations.empty")}
                </p>
              ) : (
                <DestinationsTable
                  rows={visibleDestinationRows}
                  refreshing={isRefreshing}
                  canOpenDestination={isAdmin}
                  organizationLabel={destinationOrgLabel}
                  emptyMessage={t("pipelineHealthPage.destinations.noProblems")}
                />
              ))}
          </>
        )}
      </section>

      <IntegrationHealthDrawer row={openRow} onClose={closeDrawer} destinationProblems={destinationProblems} />
      {bulkActions.dialogs}
    </div>
  )
}

export default PipelineHealthPage
