import type React from "react"
import { useMemo } from "react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import { diffRules, ruleChanges } from "./ruleDiff"
import type { EnrichmentRule } from "@/services/api"

export { diffRules, type PolicyDiffSummary } from "./ruleDiff"

/**
 * O que esta publicação muda em relação à versão vigente.
 *
 * Publicar SUBSTITUI a lista inteira de regras — não faz mesclagem. O editor já
 * abre hidratado da versão vigente por causa disso, mas nada dizia o que a
 * publicação ia alterar, e o operador descobria pelo comportamento em produção:
 * uma regra removida sem querer não gera erro nenhum, só para de casar.
 *
 * A comparação é por `id` de regra, não por posição: reordenar não é alteração
 * de conteúdo, e tratar como se fosse encheria o diff de ruído — a ordem
 * importa para a cascata de alternativas, e por isso ela é reportada à parte.
 */

interface Props {
  published: EnrichmentRule[]
  draft: EnrichmentRule[]
  /** Texto antes dos números; o padrão fala da publicação em curso. */
  label?: string
}

const WRAP = "max-w-full whitespace-normal break-words"

export const PolicyDiff: React.FC<Props> = ({ published, draft, label }) => {
  const { t } = useTranslation("enrichment")
  const summary = useMemo(() => diffRules(published, draft), [published, draft])
  const details = useMemo(
    () =>
      summary.changed.map((id) => ({
        id,
        changes: ruleChanges(
          published.find((r) => r.id === id) as EnrichmentRule,
          draft.find((r) => r.id === id) as EnrichmentRule,
        ),
      })),
    [summary, published, draft],
  )

  const nothing =
    summary.added.length === 0 &&
    summary.removed.length === 0 &&
    summary.changed.length === 0 &&
    !summary.reordered

  if (nothing) {
    return (
      <span className="text-xs text-text-tertiary" data-testid="policy-diff-empty">
        {t("policies.page.diffNone")}
      </span>
    )
  }

  return (
    <div className="min-w-0 max-w-full" data-testid="policy-diff">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs text-text-tertiary">{label ?? t("policies.page.diffLabel")}</span>
        {summary.added.length > 0 && (
          <Badge variant="success" className={WRAP}>
            {t("policies.page.diffAdded", {
              count: summary.added.length,
              names: summary.added.join(", "),
            })}
          </Badge>
        )}
        {summary.changed.length > 0 && (
          <Badge variant="warning" className={WRAP}>
            {t("policies.page.diffChanged", {
              count: summary.changed.length,
              names: summary.changed.join(", "),
            })}
          </Badge>
        )}
        {/* Remoção em destaque: é a única que apaga comportamento sem erro. */}
        {summary.removed.length > 0 && (
          <Badge variant="danger" className={WRAP}>
            {t("policies.page.diffRemoved", {
              count: summary.removed.length,
              names: summary.removed.join(", "),
            })}
          </Badge>
        )}
        {summary.reordered && (
          // A ordem decide a cascata de alternativas (uma regra marca tag, a
          // seguinte reage a ela), então reordenar É mudança de comportamento.
          <Badge variant="default">{t("policies.page.diffReordered")}</Badge>
        )}
      </div>
      {details.length > 0 && (
        <details className="mt-1 text-xs">
          <summary className="cursor-pointer rounded text-text-secondary focus-ring">
            {t("policies.page.diffDetails")}
          </summary>
          <ul className="mt-1 max-h-40 space-y-1 overflow-y-auto" data-testid="policy-diff-details">
            {details.map(({ id, changes }) => (
              <li key={id} className="break-words">
                <b className="font-medium">{id}</b>
                <ul className="pl-3">
                  {changes.map((c) => (
                    <li key={c.part}>
                      {t("policies.page.diffField", {
                        field: t(`policies.page.parts.${c.part}`),
                        before: c.before || t("policies.page.diffEmpty"),
                        after: c.after || t("policies.page.diffEmpty"),
                      })}
                    </li>
                  ))}
                </ul>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}

export default PolicyDiff
