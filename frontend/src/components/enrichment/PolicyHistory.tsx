import type React from "react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { formatDateTime } from "@/lib/intl"
import type { EnrichmentPolicyVersion } from "@/services/api"

interface Props {
  versions: EnrichmentPolicyVersion[]
  busyId: string | null
  onLoad: (version: EnrichmentPolicyVersion) => void
  onRollback: (version: EnrichmentPolicyVersion) => void
}

/** Versões publicadas: quem, quando, e como voltar. */
export const PolicyHistory: React.FC<Props> = ({ versions, busyId, onLoad, onRollback }) => {
  const { t } = useTranslation("enrichment")
  return (
    <Card>
      <div className="space-y-2 p-4">
        <h3 className="text-sm font-semibold">{t("tables.versions.history")}</h3>
        {versions.length === 0 ? (
          <p className="text-sm text-text-tertiary">{t("tables.versions.empty")}</p>
        ) : (
          <ul className="divide-y divide-border">
            {versions.map((v) => (
              <li key={v.id} className="flex flex-wrap items-center justify-between gap-3 py-2">
                <div className="min-w-0 flex-1 basis-48">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-mono text-sm">v{v.version_number}</span>
                    {v.is_current && <Badge variant="success">{t("tables.versions.current")}</Badge>}
                  </div>
                  <p className="break-words text-sm text-text-secondary">{v.commit_message}</p>
                  <p className="text-xs text-text-tertiary">
                    {[
                      v.created_at
                        ? formatDateTime(v.created_at, { dateStyle: "short", timeStyle: "short", withZone: true })
                        : null,
                      v.author,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => onLoad(v)}
                    aria-label={t("policies.versions.loadVersion", { version: v.version_number })}
                    data-testid={`load-version-${v.version_number}`}
                  >
                    {t("policies.versions.loadIntoEditor")}
                  </Button>
                  {!v.is_current && (
                    <Button
                      variant="outline"
                      size="sm"
                      loading={busyId === v.id}
                      onClick={() => onRollback(v)}
                      aria-label={t("policies.versions.rollbackTo", { version: v.version_number })}
                    >
                      {t("tables.versions.rollback")}
                    </Button>
                  )}
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>
    </Card>
  )
}

export default PolicyHistory
