/**
 * SourceCatalogPage — /catalog
 *
 * Responde "de onde vem este campo?": busca por fonte, stream, classe OCSF ou campo
 * (do produto ou OCSF), com o que o mapping já consome e o que ainda chega sem mapping.
 * Busca, categoria e página ficam na URL.
 */
import type React from "react"
import { useCallback, useEffect, useState } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ArrowRightIcon, LibraryIcon, SearchIcon, SearchXIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Button } from "@/components/ui/Button/Button"
import { Badge } from "@/components/ui/Badge/Badge"
import { Card } from "@/components/ui/Card/Card"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useDebounce } from "@/hooks/useDebounce"
import { enumParam, numberParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import { brandIconFor } from "@/lib/brand-icons"
import { searchSourceCatalog } from "@/services/api"
import type { CatalogEntry, CatalogOnly } from "@/services/api"

const PAGE_SIZE = 25

const Entry: React.FC<{ entry: CatalogEntry }> = ({ entry }) => {
  const { t } = useTranslation("sources")
  const facts = [
    entry.ocsf_class_name ?? t("catalog.noClass"),
    t("catalog.mappedFields", { count: entry.mapped_fields }),
    entry.unmapped_fields > 0 ? t("catalog.unmappedFields", { count: entry.unmapped_fields }) : null,
    entry.samples === null
      ? t("catalog.samplesUnknown")
      : entry.samples > 0
        ? t("catalog.samples", { count: entry.samples })
        : null,
  ].filter(Boolean)
  return (
    <li>
      <Card padding="md" className="flex flex-col gap-3">
        <div className="flex flex-wrap items-start gap-3">
          <span aria-hidden="true">{brandIconFor(entry.icon_id ?? entry.platform, { size: 28 })}</span>
          <div className="min-w-48 flex-1">
            <h2 className="text-sm font-semibold text-text">
              {entry.display_name} <span className="font-mono font-normal text-text-secondary">{entry.stream}</span>
            </h2>
            <p className="text-sm text-text-secondary">{facts.join(" · ")}</p>
          </div>
          {entry.integrations > 0 && (
            <Badge variant="success">{t("catalog.inUse", { count: entry.integrations })}</Badge>
          )}
          {entry.definition_id && (
            <Button asChild variant="outline" size="sm">
              <Link to={`/mappings/${entry.definition_id}`} aria-label={t("catalog.openMappingOf", { name: entry.event_type })}>
                {t("catalog.openMapping")}
              </Link>
            </Button>
          )}
        </div>
        {entry.matches.length > 0 && (
          <ul className="flex flex-col gap-1 border-t border-border pt-3 text-sm">
            {entry.matches.map((m) => (
              <li key={`${m.source}|${m.target}`} className="flex flex-wrap items-center gap-2">
                <code className="break-all font-mono text-text">{m.source ?? t("catalog.fixedValue")}</code>
                {m.mapped ? (
                  <>
                    <ArrowRightIcon size={12} aria-hidden="true" className="text-text-secondary" />
                    <span className="sr-only">{t("catalog.mapsTo")}</span>
                    <code className="break-all font-mono text-text-secondary">{m.target}</code>
                  </>
                ) : (
                  <Badge variant="warning" size="sm">{t("catalog.notMapped")}</Badge>
                )}
              </li>
            ))}
            {entry.match_count > entry.matches.length && (
              <li className="text-text-secondary">{t("catalog.moreMatches", { count: entry.match_count - entry.matches.length })}</li>
            )}
          </ul>
        )}
      </Card>
    </li>
  )
}

export const SourceCatalogPage: React.FC = () => {
  const { t } = useTranslation("sources")
  const [filters, setFilters] = useUrlState({
    q: stringParam(),
    category: stringParam(),
    only: enumParam(["all", "in_use", "unmapped"], "all"),
    page: numberParam(1, { min: 1, integer: true }),
  })
  const [text, setText] = useState(filters.q)
  const debounced = useDebounce(text, 300)
  // Voltar/avançar muda a URL sem passar pelo campo.
  useEffect(() => setText(filters.q), [filters.q])
  useEffect(() => {
    if (debounced !== filters.q) setFilters({ q: debounced, page: 1 })
    // Só o texto digitado dispara; incluir `filters` desfaria um "voltar".
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [debounced])

  const { q, category, only, page } = filters
  const fetcher = useCallback(
    (signal: AbortSignal) =>
      searchSourceCatalog({ q, category, only, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE }, { signal }),
    [q, category, only, page],
  )
  const { data, error, isInitialLoading, refetch } = useAsyncResource(fetcher, [q, category, only, page])
  const pages = Math.max(1, Math.ceil((data?.total ?? 0) / PAGE_SIZE))
  const clear = () => {
    setText("")
    setFilters({ q: "", category: "", only: "all", page: 1 })
  }

  return (
    <div className="flex flex-col gap-5">
      <PageHeader
        title={t("catalog.title")}
        description={t("catalog.description")}
        icon={<LibraryIcon size={20} />}
        actions={
          <Button asChild variant="outline">
            <Link to="/rest-connectors">{t("connectors.title")}</Link>
          </Button>
        }
      />
      <div className="grid gap-3 md:grid-cols-[1fr_14rem_14rem]">
        <Input
          type="search"
          label={t("catalog.search")}
          placeholder={t("catalog.searchPlaceholder")}
          value={text}
          maxLength={200}
          leftIcon={<SearchIcon size={16} />}
          onChange={(e) => setText(e.target.value)}
        />
        <Select
          label={t("catalog.category")}
          placeholder={t("catalog.allCategories")}
          value={category}
          options={[
            { value: "", label: t("catalog.allCategories") },
            ...(data?.categories ?? (category ? [category] : [])).map((c) => ({ value: c, label: c })),
          ]}
          onChange={(v) => setFilters({ category: String(v ?? ""), page: 1 })}
        />
        <Select
          label={t("catalog.show")}
          value={only}
          options={[
            { value: "all", label: t("catalog.only.all") },
            { value: "in_use", label: t("catalog.only.in_use") },
            { value: "unmapped", label: t("catalog.only.unmapped") },
          ]}
          onChange={(v) => setFilters({ only: v as CatalogOnly, page: 1 })}
        />
      </div>

      {error ? (
        <ErrorState title={t("catalog.loadError")} message={error.message} onRetry={() => void refetch()} />
      ) : isInitialLoading || !data ? (
        <LoadingSpinner />
      ) : data.entries.length === 0 ? (
        <EmptyState
          icon={<SearchXIcon size={24} />}
          title={t("catalog.empty")}
          description={t("catalog.emptyHint")}
          action={<Button variant="outline" onClick={clear}>{t("catalog.clear")}</Button>}
        />
      ) : (
        <>
          <p className="text-sm text-text-secondary" role="status">{t("catalog.total", { count: data.total })}</p>
          <ul className="flex flex-col gap-3">
            {data.entries.map((e) => <Entry key={`${e.platform}/${e.stream}`} entry={e} />)}
          </ul>
          {pages > 1 && (
            <nav aria-label={t("catalog.pagination")} className="flex items-center justify-end gap-3">
              <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setFilters({ page: page - 1 })}>
                {t("catalog.previous")}
              </Button>
              <span className="text-sm text-text-secondary">{t("catalog.pageOf", { page, pages })}</span>
              <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => setFilters({ page: page + 1 })}>
                {t("catalog.next")}
              </Button>
            </nav>
          )}
        </>
      )}
    </div>
  )
}

export default SourceCatalogPage
