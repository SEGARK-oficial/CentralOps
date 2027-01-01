import type React from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router-dom"
import { PlusIcon, SparklesIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import type { EnrichmentPolicy } from "@/services/api"
import { ListFilters } from "./ListFilters"
import { LIST_PAGE_SIZE, matchesQuery, useListState, type ListStateProps } from "./listState"
import { NoMatch } from "./NoMatch"
import { useOrgName, type OrgOption } from "./orgScope"

interface Props extends ListStateProps {
  policies: EnrichmentPolicy[]
  organizations?: OrgOption[]
  onCreate: () => void
}

const FILTERS: Record<string, (p: EnrichmentPolicy) => boolean> = {
  active: (p) => Boolean(p.is_active),
  inactive: (p) => !p.enabled,
  no_version: (p) => !p.current_version_id,
}

/**
 * Políticas de todos os clientes visíveis, com o nome do cliente em cada uma.
 *
 * Num SOC as políticas se chamam igual em vários clientes. Sem o nome da
 * organização no cartão, editar a do cliente errado só aparecia depois.
 */
export const PoliciesList: React.FC<Props> = ({
  policies,
  organizations = [],
  onCreate,
  listState,
  onListStateChange,
}) => {
  const { t } = useTranslation("enrichment")
  const orgName = useOrgName(organizations)
  const list = useListState({ listState, onListStateChange }, Object.keys(FILTERS))

  if (policies.length === 0) {
    return (
      <EmptyState
        icon={<SparklesIcon size={28} aria-hidden />}
        title={t("policies.emptyTitle")}
        description={t("policies.emptyDescription")}
        action={
          <Button variant="primary" onClick={onCreate} leftIcon={<PlusIcon size={14} />}>
            {t("policies.form.create")}
          </Button>
        }
      />
    )
  }

  const rows = policies.filter(
    (p) =>
      matchesQuery(list.q, p.name, p.description, orgName(p.organization_id)) &&
      (FILTERS[list.filter]?.(p) ?? true),
  )
  const pages = Math.max(1, Math.ceil(rows.length / LIST_PAGE_SIZE))
  const page = Math.min(Math.max(1, list.page), pages)
  const visible = rows.slice((page - 1) * LIST_PAGE_SIZE, page * LIST_PAGE_SIZE)
  const count = (filter: string) => policies.filter(FILTERS[filter]).length

  return (
    <div className="space-y-4" data-testid="policies-list">
      <ListFilters
        query={list.q}
        onQuery={list.setQuery}
        placeholder={t("policies.searchPlaceholder")}
        filter={list.filter}
        onFilter={list.setFilter}
        filterOptions={[
          { value: "all", label: t("policies.filterAll", { count: policies.length }) },
          { value: "active", label: t("policies.filterActive", { count: count("active") }) },
          { value: "inactive", label: t("policies.filterInactive", { count: count("inactive") }) },
          { value: "no_version", label: t("policies.filterNoVersion", { count: count("no_version") }) },
        ]}
      />
      {rows.length === 0 ? (
        <NoMatch message={t("policies.noMatch")} onReset={list.reset} />
      ) : (
        <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {visible.map((p) => (
            <li key={p.id} className="min-w-0">
              {/* Padrão "stretched link": o `<Link>` cobre o cartão inteiro e
                  carrega o nome acessível; o resto fica por cima. */}
              <Card
                className="relative flex h-full flex-col gap-3 p-4 transition-colors hover:border-primary-300 focus-within:border-primary-300"
                data-testid={`policy-card-${p.name}`}
              >
                <Link
                  to={`/enrichment/policies/${p.id}`}
                  className="absolute inset-0 rounded-lg focus-ring"
                  aria-label={p.name}
                  aria-describedby={`policy-${p.id}-org`}
                />
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h3 className="truncate font-medium" title={p.name}>
                      {p.name}
                    </h3>
                    <p id={`policy-${p.id}-org`} className="break-words text-sm text-text-secondary">
                      {orgName(p.organization_id)}
                    </p>
                    <p className="text-xs text-text-tertiary">
                      {t("policies.rules", { count: p.rule_count })}
                    </p>
                  </div>
                  <Badge variant={p.is_active ? "success" : p.enabled ? "warning" : "default"}>
                    {p.is_active
                      ? t("policies.active")
                      : p.enabled
                        ? t("policies.shadowed")
                        : t("policies.disabled")}
                  </Badge>
                </div>
                {p.description ? (
                  <p className="text-sm text-text-tertiary">{p.description}</p>
                ) : null}
                {!p.current_version_id ? (
                  <div>
                    <Badge variant="warning">{t("policies.noVersion")}</Badge>
                  </div>
                ) : null}
              </Card>
            </li>
          ))}
        </ul>
      )}
      {pages > 1 ? (
        <nav
          aria-label={t("policies.pagination")}
          className="flex flex-wrap items-center justify-between gap-2 text-sm"
        >
          <span className="text-text-secondary" aria-live="polite">
            {t("list.pageOf", { page, pages, count: rows.length })}
          </span>
          <div className="flex gap-2">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 1}
              onClick={() => list.setPage(page - 1)}
            >
              {t("list.previous")}
            </Button>
            <Button
              variant="outline"
              size="sm"
              disabled={page >= pages}
              onClick={() => list.setPage(page + 1)}
            >
              {t("list.next")}
            </Button>
          </div>
        </nav>
      ) : null}
    </div>
  )
}

export default PoliciesList
