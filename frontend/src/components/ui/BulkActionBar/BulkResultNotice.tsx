/**
 * BulkResultNotice — resultado de um lote (`runBulk`), com falha parcial.
 *
 *   ✓ "5 concluídas"                                   (success, polite)
 *   ! "3 concluídas, 2 falharam"  [Mostrar falhas (2)] [Tentar as que falharam]
 *   ✕ "2 falharam"                                     (danger, assertive)
 *
 * A lista de falhas é expansível (disclosure com `aria-expanded`) e mostra o
 * NOME do item e o motivo — nunca só o id. O padrão de seleção depois do
 * lote é manter as falhas selecionadas; "Tentar as que falharam" reexecuta só
 * elas (o chamador roda `runBulk` de novo com `result.failed`).
 *
 * @example
 *   {result && (
 *     <BulkResultNotice
 *       result={result}
 *       getItemLabel={(id) => byId.get(id)?.name ?? String(id)}
 *       onRetryFailed={() => run(result.failed.map((f) => f.id))}
 *       onDismiss={() => setResult(null)}
 *     />
 *   )}
 */
import type React from "react"
import { useId, useState } from "react"
import { useTranslation } from "react-i18next"
import { RotateCcwIcon } from "lucide-react"
import { Notice } from "@/components/ui/Notice/Notice"
import { Button } from "@/components/ui/Button/Button"
import type { BulkResult } from "@/lib/bulk"

export interface BulkResultNoticeProps<Id> {
  result: BulkResult<Id>
  /** Nome humano do item (ex.: nome da regra) para a lista de falhas. */
  getItemLabel: (id: Id) => string
  /** Mostra "Tentar as que falharam" quando há falhas. */
  onRetryFailed?: () => void
  /** Desabilita o retry e mostra carregando enquanto reexecuta. */
  retrying?: boolean
  /** Torna o aviso dispensável. */
  onDismiss?: () => void
  /** Título próprio (já traduzido) no lugar do resumo padrão "N concluídas, M falharam". */
  title?: string
  className?: string
  "data-testid"?: string
}

export function BulkResultNotice<Id>({
  result,
  getItemLabel,
  onRetryFailed,
  retrying = false,
  onDismiss,
  title,
  className,
  "data-testid": dataTestId = "bulk-result-notice",
}: BulkResultNoticeProps<Id>): React.ReactElement {
  const { t } = useTranslation("ui")
  const [expanded, setExpanded] = useState(false)
  const listId = useId()
  const ok = result.succeeded.length
  const failed = result.failed.length
  const skipped = result.skipped.length

  const parts: string[] = []
  if (ok > 0) parts.push(t("bulkResult.succeeded", { count: ok }))
  if (failed > 0) parts.push(t("bulkResult.failed", { count: failed }))
  if (skipped > 0) parts.push(t("bulkResult.skipped", { count: skipped }))
  const summary = title ?? (parts.length > 0 ? parts.join(", ") : t("bulkResult.nothing"))

  const variant = failed === 0 && skipped === 0 ? "success" : ok === 0 ? "danger" : "warning"

  return (
    <Notice
      variant={variant}
      announce="action"
      title={summary}
      onDismiss={onDismiss}
      className={className}
      data-testid={dataTestId}
    >
      {failed > 0 && (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-expanded={expanded}
              aria-controls={listId}
              onClick={() => setExpanded((v) => !v)}
            >
              {expanded ? t("bulkResult.hideFailures") : t("bulkResult.showFailures", { count: failed })}
            </Button>
            {onRetryFailed && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                leftIcon={<RotateCcwIcon size={14} />}
                onClick={onRetryFailed}
                loading={retrying}
              >
                {t("bulkResult.retryFailed")}
              </Button>
            )}
          </div>
          <ul id={listId} hidden={!expanded} className="flex flex-col gap-1 text-sm">
            {result.failed.map((f) => (
              <li key={String(f.id)}>
                <span className="font-medium">{getItemLabel(f.id)}</span>
                <span aria-hidden="true">{" — "}</span>
                <span className="sr-only">{t("bulkResult.reasonPrefix")}</span>
                <span>{f.error}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </Notice>
  )
}

export default BulkResultNotice
