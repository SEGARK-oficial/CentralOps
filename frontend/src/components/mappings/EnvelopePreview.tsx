/**
 * EnvelopePreview
 * Painel direito do editor — resultado da simulação (dry-run) de UMA amostra.
 *
 * - Diz de qual amostra é o envelope (a escolhida ou a mais recente) e não
 *   fala em porcentagem: com n=1 "% das amostras" não significa nada. A
 *   estatística sobre N amostras aparece no salvar, separada deste envelope.
 * - Resultado antigo fica marcado como DESATUALIZADO quando a simulação nova
 *   falha (antes o envelope velho continuava na tela como se fosse o atual).
 * - Destaca o campo da regra aberta no editor ("Campo em foco").
 * - Lista as regras que falharam com atalho para abrir cada uma.
 * - "Marcar como intencional" só existe em edição (`onMarkIntentional`).
 */

import type React from "react"
import { useId, useState, useCallback } from "react"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"
import type { DryRunResult, DryRunDefaultHitWarning } from "@/types"
import { JsonViewer } from "@/components/shared/JsonViewer"
import { Notice } from "@/components/ui/Notice/Notice"
import { Button } from "@/components/ui/Button/Button"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { DryRunStatusBar } from "@/components/mappings/DryRunStatusBar"
import { DefaultHitWarningsPopover } from "@/components/mappings/DefaultHitWarningsPopover"
import { previewValue, readOutputPath } from "@/lib/mappingPaths"

const MAX_FAILURES_LISTED = 5

interface EnvelopePreviewProps {
  result: DryRunResult | null
  isPending: boolean
  error: Error | null
  /** O resultado é de uma simulação anterior (a última falhou). */
  isStale?: boolean
  /** De onde veio a amostra simulada. */
  sampleSource?: "selected" | "reservoir"
  /** Callback de "Marcar como intencional" — só em edição. */
  onMarkIntentional?: (target: string) => void
  /** Target da regra aberta/focada no editor. */
  focusedTarget?: string | null
  /** Abre a regra culpada no editor. */
  onRevealTarget?: (target: string) => void
  className?: string
}

export const EnvelopePreview: React.FC<EnvelopePreviewProps> = ({
  result,
  isPending,
  error,
  isStale = false,
  sampleSource,
  onMarkIntentional,
  focusedTarget,
  onRevealTarget,
  className,
}) => {
  const { t } = useTranslation("mappings")
  const headingId = useId()
  const [warningsOpen, setWarningsOpen] = useState(false)

  const handleWarningsClick = useCallback(() => setWarningsOpen(true), [])
  const handleWarningsClose = useCallback(() => setWarningsOpen(false), [])

  const firstExample = result?.output_examples?.[0] ?? null
  const failures = (result?.rule_failures ?? []).filter((f) => f.fail_count > 0)
  const defaultHitWarnings: DryRunDefaultHitWarning[] = result?.default_hit_warnings ?? []
  const focused = focusedTarget && firstExample ? readOutputPath(firstExample, focusedTarget) : null

  return (
    <section
      aria-labelledby={headingId}
      data-testid="envelope-preview"
      className={cn("flex min-h-0 flex-col gap-3 rounded-lg border border-border bg-surface p-4", className)}
    >
      <div className="flex items-center gap-2">
        <h2 id={headingId} className="flex-1 text-sm font-semibold text-text">
          {t("envelopePreview.heading")}
          <span className="ml-1 font-normal text-text-tertiary">{t("envelopePreview.previewSuffix")}</span>
        </h2>
        {isPending && !result && <LoadingSpinner size="sm" />}
      </div>

      {result && (
        <>
          {sampleSource && (
            <p className="text-xs text-text-secondary" data-testid="envelope-sample-source">
              {sampleSource === "selected" ? t("envelopePreview.sourceSelected") : t("envelopePreview.sourceReservoir")}
            </p>
          )}
          <DryRunStatusBar
            sampleSize={result.sample_size}
            okCount={result.ok_count}
            failCount={result.fail_count}
            isPending={isPending}
            default_hit_warnings={defaultHitWarnings}
            onWarningsClick={handleWarningsClick}
          />
        </>
      )}

      {warningsOpen && defaultHitWarnings.length > 0 && (
        <DefaultHitWarningsPopover
          warnings={defaultHitWarnings}
          onMarkIntentional={onMarkIntentional}
          onClose={handleWarningsClose}
        />
      )}

      {error && !isPending && (
        <Notice variant="danger" title={t("envelopePreview.simulationErrorTitle")} announce="action">
          {error.message}
          {isStale && result && (
            <span className="mt-1 block font-medium" data-testid="envelope-stale">
              {t("envelopePreview.staleResult")}
            </span>
          )}
        </Notice>
      )}

      {failures.length > 0 && !isStale && (
        <Notice variant="warning" title={t("envelopePreview.ruleFailuresTitle")} data-testid="envelope-failures">
          <ul className="mt-1 flex flex-col gap-1">
            {failures.slice(0, MAX_FAILURES_LISTED).map((f) => (
              <li key={f.target} className="flex flex-wrap items-baseline gap-x-2">
                <code className="font-mono text-xs">{f.target}</code>
                <span className="text-xs">{t("envelopePreview.ruleFailedMiddle", { count: f.fail_count })}</span>
                {f.fail_examples[0] && <span className="text-xs">— {f.fail_examples[0]}</span>}
                {onRevealTarget && f.target !== "(generic)" && (
                  <Button
                    type="button"
                    variant="ghost"
                    size="xs"
                    onClick={() => onRevealTarget(f.target)}
                    aria-label={t("envelopePreview.openRuleAriaLabel", { target: f.target })}
                  >
                    {t("envelopePreview.openRule")}
                  </Button>
                )}
              </li>
            ))}
          </ul>
          {failures.length > MAX_FAILURES_LISTED && (
            <p className="mt-1 text-xs">{t("envelopePreview.moreFailures", { count: failures.length - MAX_FAILURES_LISTED })}</p>
          )}
        </Notice>
      )}

      {focused && focusedTarget && (
        <div
          className="rounded-md border border-primary-300 bg-primary-50 px-3 py-2 text-xs"
          data-testid="envelope-focused-field"
          aria-live="polite"
        >
          <span className="font-medium text-primary-800">{t("envelopePreview.focusedField")}</span>{" "}
          <code className="font-mono text-text">{focusedTarget}</code>{" "}
          {focused.found ? (
            <>
              = <code className="break-all font-mono text-text">{previewValue(focused.value, 200)}</code>
            </>
          ) : (
            <span className="text-text-secondary">{t("envelopePreview.focusedAbsent")}</span>
          )}
        </div>
      )}

      {firstExample !== null && (
        <div
          className={cn(
            "flex-1 overflow-auto rounded-md border border-border bg-surface-secondary p-3",
            isStale && "opacity-60",
          )}
        >
          {isStale && (
            <p className="mb-2 text-xs font-medium text-warning-800">{t("envelopePreview.staleLabel")}</p>
          )}
          <JsonViewer data={firstExample} collapseLevel={3} />
        </div>
      )}

      {isPending && !result && !error && (
        <div className="flex flex-1 items-center justify-center py-12">
          <LoadingSpinner size="md" text={t("envelopePreview.calculating")} />
        </div>
      )}

      {!isPending && !result && !error && (
        <EmptyState title={t("envelopePreview.empty.title")} description={t("envelopePreview.empty.description")} />
      )}
    </section>
  )
}

export default EnvelopePreview
