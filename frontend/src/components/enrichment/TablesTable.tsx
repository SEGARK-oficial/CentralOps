import type React from "react"
import { useMemo } from "react"
import { useTranslation } from "react-i18next"
import { NetworkIcon, PlusIcon, TableIcon, Trash2Icon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { DataTable } from "@/components/ui/DataTable/DataTable"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import type { TableColumn } from "@/types"
import type { EnrichmentTable } from "@/services/api"
import { formatBytes } from "./bytes"
import { ListFilters } from "./ListFilters"
import { LIST_PAGE_SIZE, matchesQuery, useListState, type ListStateProps } from "./listState"
import { NoMatch } from "./NoMatch"
import { useOrgName, type OrgOption } from "./orgScope"
import { UsageSummary } from "./UsageSummary"

/**
 * Tabelas do cliente como lista, pelo mesmo motivo das fontes.
 *
 * O card mostrava nome, contagem e tamanho — e escondia as duas coisas que
 * decidem uma ação: se a tabela tem versão publicada (sem ela a busca falha a
 * cada ciclo, sem erro em tela) e se alguma regra a cita (sem isso ela é peso
 * morto, e com isso ela não pode ser apagada).
 *
 * O tamanho ganha proporção contra o teto por tabela, que vem da configuração
 * da instalação e não de um número fixo aqui: exibir "88 KiB" sozinho não diz
 * se sobra espaço, e o teto é editável em Configuração › Enriquecimento.
 */

interface Props extends ListStateProps {
  tables: EnrichmentTable[]
  organizations?: OrgOption[]
  onCreate: () => void
  onOpen: (table: EnrichmentTable) => void
  onDelete: (table: EnrichmentTable) => void
  refreshing?: boolean
}

const FILTERS = ["no_version", "unused"]

export const TablesTable: React.FC<Props> = ({
  tables,
  organizations = [],
  onCreate,
  onOpen,
  onDelete,
  refreshing = false,
  listState,
  onListStateChange,
}) => {
  const { t } = useTranslation("enrichment")
  const orgName = useOrgName(organizations)
  const list = useListState({ listState, onListStateChange }, FILTERS)

  const emptyCount = useMemo(() => tables.filter((tb) => !tb.current_version_id).length, [tables])
  const isUnused = (tb: EnrichmentTable) => tb.used_by !== undefined && tb.used_by.length === 0
  const rows = tables.filter((tb) => {
    if (!matchesQuery(list.q, tb.name, tb.description, orgName(tb.organization_id))) return false
    if (list.filter === "no_version") return !tb.current_version_id
    if (list.filter === "unused") return isUnused(tb)
    return true
  })

  const name = (tb: EnrichmentTable) => (
    <div className="min-w-0">
      <button
        type="button"
        className="break-words rounded text-left font-medium hover:underline focus-ring"
        onClick={() => onOpen(tb)}
        data-testid={`table-row-${tb.name}`}
      >
        {tb.name}
      </button>
      <span className="block text-xs text-text-secondary">{orgName(tb.organization_id)}</span>
      {tb.description ? (
        <span className="block truncate text-xs text-text-tertiary" title={tb.description}>
          {tb.description}
        </span>
      ) : null}
    </div>
  )

  const mode = (tb: EnrichmentTable) => (
    <Badge variant="outline" className="gap-1">
      {tb.match_mode === "cidr" ? (
        <NetworkIcon size={12} aria-hidden />
      ) : (
        <TableIcon size={12} aria-hidden />
      )}
      {t(`tables.mode.${tb.match_mode}`)}
    </Badge>
  )

  const version = (tb: EnrichmentTable) =>
    tb.current_version_id ? (
      <span className="text-xs text-text-secondary">
        {t("tables.entriesCount", { count: tb.entry_count })}
      </span>
    ) : (
      // Caso de suporte nº 2: a regra cita a tabela, a carga falha a cada
      // ciclo, e o evento sai sem contexto sem erro nenhum na tela.
      <Badge variant="warning">{t("tables.noVersion")}</Badge>
    )

  const size = (tb: EnrichmentTable) => {
    const max = tb.max_bytes ?? 0
    const ratio = max > 0 ? tb.approx_bytes / max : 0
    return (
      <div className="min-w-[110px]">
        <span className="font-mono text-xs tabular-nums">{formatBytes(tb.approx_bytes)}</span>
        {/* Proporção contra o teto da instalação: "88 KiB" sozinho não diz se
            sobra espaço, e estourar é recusa no servidor. */}
        {max > 0 ? (
          <>
            <span className="text-xs text-text-tertiary"> {t("tables.ofMax", { max: formatBytes(max) })}</span>
            <span
              aria-hidden="true"
              className="mt-1 block h-1 overflow-hidden rounded bg-surface-tertiary forced-colors:border forced-colors:border-[CanvasText]"
            >
              <span
                // `>=`, não `>`: exatamente 80% do teto já é o ponto em que
                // vale avisar, e a comparação estrita deixava a fronteira sem
                // aviso justamente no valor redondo que alguém escolhe.
                className={`block h-full forced-color-adjust-none ${ratio >= 0.8 ? "bg-warning-500" : "bg-stage-enrich"}`}
                style={{ width: `${Math.min(100, Math.max(2, ratio * 100))}%` }}
              />
            </span>
          </>
        ) : null}
      </div>
    )
  }

  const usedBy = (tb: EnrichmentTable) => <UsageSummary usage={tb.used_by} orgName={orgName} />

  const actions = (tb: EnrichmentTable) => (
    <Button
      variant="outline"
      size="xs"
      aria-label={t("tables.deleteFor", { name: tb.name })}
      onClick={() => onDelete(tb)}
    >
      <Trash2Icon size={12} aria-hidden />
    </Button>
  )

  const columns: TableColumn<EnrichmentTable>[] = [
    {
      key: "name",
      title: t("tables.table.name"),
      dataIndex: "name",
      sortable: true,
      render: (_v, tb) => name(tb),
    },
    {
      key: "match_mode",
      title: t("tables.table.match"),
      dataIndex: "match_mode",
      render: (_v, tb) => mode(tb),
    },
    {
      key: "version",
      title: t("tables.table.version"),
      dataIndex: "current_version_id",
      render: (_v, tb) => version(tb),
    },
    {
      key: "size",
      title: t("tables.table.size"),
      dataIndex: "approx_bytes",
      sortable: true,
      className: "hidden lg:table-cell",
      render: (_v, tb) => size(tb),
    },
    {
      key: "used",
      title: t("tables.table.usedBy"),
      dataIndex: "name",
      render: (_v, tb) => usedBy(tb),
    },
    {
      key: "actions",
      title: t("tables.table.actions"),
      dataIndex: "id",
      align: "right",
      render: (_v, tb) => actions(tb),
    },
  ]

  if (tables.length === 0) {
    return (
      <EmptyState
        icon={<TableIcon size={28} aria-hidden />}
        title={t("tables.emptyTitle")}
        description={t("tables.emptyDescription")}
        action={
          <Button variant="primary" onClick={onCreate} leftIcon={<PlusIcon size={14} />}>
            {t("tables.form.create")}
          </Button>
        }
      />
    )
  }

  return (
    <div className="space-y-3" data-testid="tables-table">
      <ListFilters
        query={list.q}
        onQuery={list.setQuery}
        placeholder={t("tables.table.searchPlaceholder")}
        filter={list.filter}
        onFilter={list.setFilter}
        filterOptions={[
          { value: "all", label: t("tables.table.filterAll", { count: tables.length }) },
          { value: "no_version", label: t("tables.table.filterNoVersion", { count: emptyCount }) },
          {
            value: "unused",
            label: t("tables.table.filterUnused", { count: tables.filter(isUnused).length }),
          },
        ]}
        createLabel={t("tables.form.create")}
        onCreate={onCreate}
      />
      {rows.length === 0 ? (
        <NoMatch message={t("tables.table.noMatch")} onReset={list.reset} />
      ) : (
        <DataTable<EnrichmentTable>
          data={rows}
          columns={columns}
          refreshing={refreshing}
          rowKey="id"
          tableAriaLabel={t("tables.table.label")}
          pagination={
            rows.length > LIST_PAGE_SIZE
              ? { current: list.page, pageSize: LIST_PAGE_SIZE, total: rows.length }
              : undefined
          }
          onPaginationChange={(p) => list.setPage(p.current)}
          renderMobileCard={(tb) => (
            <Card className="space-y-2" data-testid={`table-card-${tb.name}`}>
              <div className="flex items-start justify-between gap-2">
                {name(tb)}
                {actions(tb)}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {mode(tb)}
                {version(tb)}
              </div>
              {size(tb)}
              {usedBy(tb)}
            </Card>
          )}
        />
      )}
    </div>
  )
}

export default TablesTable
