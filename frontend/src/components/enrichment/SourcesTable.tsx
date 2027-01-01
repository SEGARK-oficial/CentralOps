import type React from "react"
import { useMemo } from "react"
import { useTranslation } from "react-i18next"
import { PlusIcon, Trash2Icon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import type { TableColumn } from "@/types"
import type { EnricherCatalogItem, EnrichmentSource } from "@/services/api"
import { Ago } from "./Ago"
import { useCatalogText } from "./catalogText"
import { ListFilters } from "./ListFilters"
import { LIST_PAGE_SIZE, matchesQuery, useListState, type ListStateProps } from "./listState"
import { NoMatch } from "./NoMatch"
import { useOrgName, type OrgOption } from "./orgScope"
import { UsageSummary } from "./UsageSummary"

/**
 * Fontes configuradas como lista OPERACIONAL, não como galeria.
 *
 * Cards são bons para escolher entre coisas novas; péssimos para comparar o
 * estado de coisas que já existem. Com oito fontes cadastradas, descobrir qual
 * está com a credencial rejeitada exigia abrir uma a uma, porque o card só
 * mostrava se havia credencial — não se ela FUNCIONA.
 *
 * As colunas são exatamente as que decidem uma ação:
 *
 * - **Egresso**, porque é consentimento de privacidade e precisa estar visível
 *   sem abrir nada.
 * - **Último teste**, que distingue três situações que o card fundia numa só:
 *   nunca testada, testada e ok, testada e falhando — com a mensagem do
 *   provedor, que é o que permite agir sem abrir log de worker.
 * - **Quem usa**, porque uma fonte compartilhada com filhas não pode ser
 *   apagada nem ter a credencial trocada sem saber quem depende dela.
 */

interface Props extends ListStateProps {
  sources: EnrichmentSource[]
  enrichers: EnricherCatalogItem[]
  organizations?: OrgOption[]
  onCreate: () => void
  onEdit: (source: EnrichmentSource) => void
  onDelete: (source: EnrichmentSource) => void
  onTest: (source: EnrichmentSource) => void
  /** Id da fonte sendo sondada agora, para o estado de carregamento do botão. */
  testingId?: string | null
  /** O teste nem chegou a dar veredito (rede fora, 500): diz isso na linha. */
  testErrors?: Record<string, string>
  refreshing?: boolean
}

const FILTERS = ["problem", "third_party"]

export const SourcesTable: React.FC<Props> = ({
  sources,
  enrichers,
  organizations = [],
  onCreate,
  onEdit,
  onDelete,
  onTest,
  testingId = null,
  testErrors = {},
  refreshing = false,
  listState,
  onListStateChange,
}) => {
  const { t } = useTranslation("enrichment")
  const catalog = useCatalogText()
  const orgName = useOrgName(organizations)
  const list = useListState({ listState, onListStateChange }, FILTERS)

  const byName = useMemo(() => new Map(enrichers.map((e) => [e.name, e])), [enrichers])

  const problems = useMemo(() => {
    /** Uma fonte "com problema" é a que pede ação agora. */
    const hasProblem = (s: EnrichmentSource) =>
      ((byName.get(s.enricher)?.required_secrets?.length ?? 0) > 0 && !s.secret_configured) ||
      s.last_test_ok === false ||
      !s.enabled
    return new Set(sources.filter(hasProblem).map((s) => s.id))
  }, [sources, byName])

  const rows = sources.filter((s) => {
    const cat = byName.get(s.enricher)
    if (
      !matchesQuery(
        list.q,
        s.name,
        s.enricher,
        cat ? catalog.label(cat) : null,
        s.description,
        orgName(s.organization_id),
      )
    ) {
      return false
    }
    if (list.filter === "problem") return problems.has(s.id)
    if (list.filter === "third_party") return cat?.egress === "third_party"
    return true
  })

  const name = (s: EnrichmentSource) => (
    <div className="min-w-0">
      <button
        type="button"
        className="break-words rounded text-left font-medium hover:underline focus-ring"
        onClick={() => onEdit(s)}
        data-testid={`source-row-${s.name}`}
      >
        {s.name}
      </button>
      <span className="block text-xs text-text-secondary">{orgName(s.organization_id)}</span>
      {s.description ? (
        <span className="block truncate text-xs text-text-tertiary" title={s.description}>
          {s.description}
        </span>
      ) : null}
    </div>
  )

  const kind = (s: EnrichmentSource) => {
    const cat = byName.get(s.enricher)
    return (
      <div>
        <span className="text-sm">{cat ? catalog.label(cat) : s.enricher}</span>
        <span className="block text-xs text-text-tertiary">
          {cat ? t(`catalog.mode.${cat.mode}`) : s.enricher}
        </span>
      </div>
    )
  }

  const egress = (s: EnrichmentSource) => {
    const value = byName.get(s.enricher)?.egress
    if (value === "third_party") return <Badge variant="warning">{t("egress.thirdParty")}</Badge>
    if (value === "internal") return <Badge variant="primary">{t("egress.internal")}</Badge>
    return <Badge variant="success">{t("egress.none")}</Badge>
  }

  const credential = (s: EnrichmentSource) => {
    const needs = (byName.get(s.enricher)?.required_secrets?.length ?? 0) > 0
    return (
      <div className="flex flex-wrap gap-1">
        {needs ? (
          <Badge variant={s.secret_configured ? "success" : "warning"}>
            {s.secret_configured ? t("sources.secretConfigured") : t("sources.secretMissing")}
          </Badge>
        ) : (
          <Badge variant="default">{t("sources.table.noSecretNeeded")}</Badge>
        )}
        {s.enabled ? null : <Badge variant="warning">{t("sources.disabled")}</Badge>}
      </div>
    )
  }

  const lastTest = (s: EnrichmentSource) => {
    const failedToTest = testErrors[s.id]
    return (
      <div className="min-w-0 text-xs" aria-live="polite">
        {failedToTest ? (
          <p className="break-words text-danger-500" role="alert">
            {t("sources.test.notRun", { reason: failedToTest })}
          </p>
        ) : null}
        {/* Três estados distintos, e a diferença entre eles é a ação do
            operador. Fundi-los num só booleano era o defeito do card. */}
        {!s.last_test_at ? (
          <span className="text-warning-500">{t("sources.table.neverTested")}</span>
        ) : (
          <>
            <span className={s.last_test_ok ? "text-text-secondary" : "text-danger-500"}>
              <span aria-hidden="true">{s.last_test_ok ? "✓ " : "✗ "}</span>
              <span className="sr-only">
                {t(s.last_test_ok ? "sources.test.passed" : "sources.test.failed")}{" "}
              </span>
              <Ago value={s.last_test_at} />
            </span>
            {!s.last_test_ok && s.last_test_message ? (
              <span className="block break-words text-danger-500">{s.last_test_message}</span>
            ) : null}
          </>
        )}
      </div>
    )
  }

  const usedBy = (s: EnrichmentSource) => {
    const shared = s.shared_organization_ids ?? []
    return (
      <div className="space-y-0.5">
        <UsageSummary usage={s.used_by} elsewhere={s.used_elsewhere} orgName={orgName} />
        {shared.length > 0 ? (
          <span className="block text-xs text-text-tertiary" title={shared.map(orgName).join(", ")}>
            {t("sources.table.ownerPlusChildren", {
              owner: orgName(s.organization_id),
              count: shared.length,
            })}
          </span>
        ) : null}
      </div>
    )
  }

  const actions = (s: EnrichmentSource) => (
    <div className="flex justify-end gap-1">
      <Button
        variant="outline"
        size="xs"
        loading={testingId === s.id}
        aria-label={t("sources.test.runFor", { name: s.name })}
        onClick={() => onTest(s)}
      >
        {t("sources.test.run")}
      </Button>
      <Button
        variant="outline"
        size="xs"
        aria-label={t("sources.deleteFor", { name: s.name })}
        onClick={() => onDelete(s)}
      >
        <Trash2Icon size={12} aria-hidden />
      </Button>
    </div>
  )

  const columns: TableColumn<EnrichmentSource>[] = [
    {
      key: "name",
      title: t("sources.table.source"),
      dataIndex: "name",
      sortable: true,
      render: (_v, s) => name(s),
    },
    {
      key: "enricher",
      title: t("sources.table.enricher"),
      dataIndex: "enricher",
      sortable: true,
      render: (_v, s) => kind(s),
    },
    {
      key: "egress",
      title: t("sources.table.egress"),
      dataIndex: "enricher",
      className: "hidden lg:table-cell",
      render: (_v, s) => egress(s),
    },
    {
      key: "secret",
      title: t("sources.table.credential"),
      dataIndex: "secret_configured",
      render: (_v, s) => credential(s),
    },
    {
      key: "last_test",
      title: t("sources.table.lastTest"),
      dataIndex: "last_test_at",
      render: (_v, s) => lastTest(s),
    },
    {
      key: "usedBy",
      title: t("sources.table.usedBy"),
      dataIndex: "shared_organization_ids",
      className: "hidden xl:table-cell",
      render: (_v, s) => usedBy(s),
    },
    {
      key: "actions",
      title: t("tables.table.actions"),
      dataIndex: "id",
      align: "right",
      render: (_v, s) => actions(s),
    },
  ]

  if (sources.length === 0) {
    return (
      <EmptyState
        title={t("sources.emptyTitle")}
        description={t("sources.emptyDescription")}
        action={
          <Button variant="primary" onClick={onCreate} leftIcon={<PlusIcon size={14} />}>
            {t("sources.form.create")}
          </Button>
        }
      />
    )
  }

  return (
    <div className="space-y-3" data-testid="sources-table">
      <ListFilters
        query={list.q}
        onQuery={list.setQuery}
        placeholder={t("sources.table.searchPlaceholder")}
        filter={list.filter}
        onFilter={list.setFilter}
        filterOptions={[
          { value: "all", label: t("sources.table.filterAll", { count: sources.length }) },
          { value: "problem", label: t("sources.table.filterProblem", { count: problems.size }) },
          { value: "third_party", label: t("sources.table.filterThirdParty") },
        ]}
        createLabel={t("sources.form.create")}
        onCreate={onCreate}
      />

      {rows.length === 0 ? (
        <NoMatch message={t("sources.table.noMatch")} onReset={list.reset} />
      ) : (
        <DataTable<EnrichmentSource>
          data={rows}
          columns={columns}
          refreshing={refreshing}
          rowKey="id"
          tableAriaLabel={t("sources.table.label")}
          pagination={
            rows.length > LIST_PAGE_SIZE
              ? { current: list.page, pageSize: LIST_PAGE_SIZE, total: rows.length }
              : undefined
          }
          onPaginationChange={(p) => list.setPage(p.current)}
          renderMobileCard={(s) => (
            <Card className="space-y-2" data-testid={`source-card-${s.name}`}>
              <div className="flex items-start justify-between gap-2">
                {name(s)}
                {actions(s)}
              </div>
              {kind(s)}
              <div className="flex flex-wrap gap-1">
                {egress(s)}
                {credential(s)}
              </div>
              {lastTest(s)}
              {usedBy(s)}
            </Card>
          )}
        />
      )}
    </div>
  )
}

export default SourcesTable
