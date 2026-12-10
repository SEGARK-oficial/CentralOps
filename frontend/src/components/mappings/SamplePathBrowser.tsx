/**
 * SamplePathBrowser — "usar este caminho" a partir da amostra.
 *
 * Lista as folhas do evento bruto escolhido como JMESPath prontos, com o tipo
 * e o valor. Para quem mapeia um campo novo do vendor, é o atalho entre ver o
 * campo na amostra e escrevê-lo no `source` — sem digitar o caminho à mão.
 * Em modo leitura a lista serve só de consulta (sem o botão).
 */

import type React from "react"
import { useId, useMemo, useState } from "react"
import { SearchIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Input } from "@/components/ui/Input/Input"
import { Button } from "@/components/ui/Button/Button"
import { flattenSamplePaths, previewValue } from "@/lib/mappingPaths"

export interface SamplePathBrowserProps {
  sample: Record<string, unknown>
  /** Ausente em modo leitura: a lista vira só consulta. */
  onUsePath?: (path: string) => void
}

const MAX_VISIBLE = 200

export const SamplePathBrowser: React.FC<SamplePathBrowserProps> = ({ sample, onUsePath }) => {
  const { t } = useTranslation("mappings")
  const [query, setQuery] = useState("")
  const headingId = useId()
  const paths = useMemo(() => flattenSamplePaths(sample), [sample])
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase()
    const list = q
      ? paths.filter((p) => p.path.toLowerCase().includes(q) || previewValue(p.value).toLowerCase().includes(q))
      : paths
    return list.slice(0, MAX_VISIBLE)
  }, [paths, query])

  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-2" data-testid="sample-path-browser">
      <h3 id={headingId} className="text-xs font-semibold uppercase tracking-wide text-text-secondary">
        {t("samplePaths.heading", { count: paths.length })}
      </h3>
      <p className="text-xs text-text-secondary">
        {onUsePath ? t("samplePaths.hintEdit") : t("samplePaths.hintView")}
      </p>
      <Input
        type="search"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        placeholder={t("samplePaths.searchPlaceholder")}
        aria-label={t("samplePaths.searchAriaLabel")}
        leftIcon={<SearchIcon size={14} />}
        data-testid="sample-path-search"
      />
      {filtered.length === 0 ? (
        <p className="py-2 text-xs text-text-secondary">{t("samplePaths.empty")}</p>
      ) : (
        <ul className="flex max-h-80 flex-col divide-y divide-border overflow-auto rounded-md border border-border">
          {filtered.map((p) => (
            <li key={p.path} className="flex items-center gap-2 px-2 py-1.5" data-testid="sample-path-row">
              <div className="min-w-0 flex-1">
                <code className="block truncate font-mono text-xs text-text" title={p.path}>
                  {p.path}
                </code>
                <span className="block truncate font-mono text-xs text-text-secondary">
                  <span className="mr-1 text-text-tertiary">{t(`samplePaths.types.${p.type}`)}</span>
                  {previewValue(p.value, 60)}
                </span>
              </div>
              {onUsePath && (
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  onClick={() => onUsePath(p.path)}
                  aria-label={t("samplePaths.useAriaLabel", { path: p.path })}
                  data-testid="sample-path-use"
                >
                  {t("samplePaths.use")}
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
      {paths.length > filtered.length && !query && (
        <p className="text-xs text-text-secondary">{t("samplePaths.truncated", { shown: filtered.length, count: paths.length })}</p>
      )}
    </section>
  )
}

export default SamplePathBrowser
