/**
 * BulkActionBar
 * -------------
 * Barra contextual presentational que aparece quando há `count >= 1`.
 *
 * Visual:
 *   [3 detecções selecionadas · 2 fora do filtro] [Selecionar todas as 40]
 *                                   [Limpar seleção] [ações…] [...children]
 *
 * - Contagem com plural REAL por entidade: passe `selectionLabel` já
 *   pluralizado pelo i18next no namespace da tela
 *   (chave da tela com `_one`/`_other`, ex. `detections:bulk.selected`), para
 *   concordar em gênero ("3 detecções selecionadas", "2 regras selecionadas").
 *   Sem ele: "N selecionado(s)" genérico com plural correto.
 * - `outOfScopeCount`: selecionados que não estão no filtro/página atual
 *   ("2 fora do filtro") — use `useBulkSelection().outOfScopeCount`.
 * - `selectAll`: "Selecionar todas as N" quando há mais itens que os visíveis.
 * - `actions`: botões com `disabled` + motivo (o motivo é alcançável por
 *   teclado e toque — o botão fica focável com `aria-disabled`).
 * - `children`: slot livre (retrocompatível).
 *
 * Acessibilidade:
 *   - role="region", aria-label="Ações em massa"
 *   - aria-live="polite" no contador para anunciar mudanças de N
 *
 * O componente NÃO controla seleção. Use `useBulkSelection` no caller.
 */

import type React from "react"
import { XIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"
import { cn } from "@/lib/utils"
import { formatNumber } from "@/lib/intl"

export interface BulkAction {
  /** Chave estável (React key). */
  key: string
  /** Rótulo já traduzido. */
  label: string
  onClick: () => void
  icon?: React.ReactNode
  variant?: "primary" | "secondary" | "outline" | "ghost" | "danger"
  /** Indisponível. Prefira sempre passar `disabledReason` junto. */
  disabled?: boolean
  /** Motivo (já traduzido) — vira descrição acessível + tooltip. */
  disabledReason?: string
  loading?: boolean
  "data-testid"?: string
}

export interface BulkActionBarProps {
  /** Quantidade de itens selecionados. Quando 0, o componente não renderiza. */
  count: number
  /** Handler do botão "Limpar seleção". */
  onClear: () => void
  /**
   * Texto da contagem JÁ pluralizado pela tela, ex.:
   * chave `detections:bulk.selected` com `{ count }` → "3 detecções selecionadas".
   */
  selectionLabel?: string
  /**
   * @deprecated use `selectionLabel` (plural e gênero corretos). Mantido
   * para as telas antigas: "{N} {contextLabel} selecionado(s)".
   */
  contextLabel?: string
  /** Selecionados fora do filtro/página atual → "N fora do filtro". */
  outOfScopeCount?: number
  /**
   * Texto próprio (já traduzido e pluralizado) para `outOfScopeCount`, quando
   * "fora do filtro" não descreve o caso — ex.: lista paginada no servidor em
   * que a seleção é sempre do filtro atual, mas parte está em outras páginas.
   */
  outOfScopeLabel?: string
  /** Oferece "Selecionar todas as {total}" quando `total > count`. */
  selectAll?: {
    total: number
    onSelectAll: () => void
    /** Rótulo próprio (já traduzido); padrão "Selecionar todas as {total}". */
    label?: string
    loading?: boolean
  }
  /** Ações declarativas (com motivo de indisponibilidade). */
  actions?: BulkAction[]
  /** Botões de ação adicionais (slot à direita). */
  children?: React.ReactNode
  /** Classes extras para o container externo. */
  className?: string
  /** Override do test-id (default: "bulk-action-bar"). */
  "data-testid"?: string
}

function ActionButton({ action }: { action: BulkAction }) {
  const common = {
    variant: action.variant ?? "ghost",
    size: "sm" as const,
    leftIcon: action.icon,
    "data-testid": action["data-testid"],
  }
  if (action.disabled && action.disabledReason) {
    return (
      <Tooltip content={action.disabledReason}>
        {(trigger) => (
          <Button
            {...common}
            {...trigger}
            aria-disabled="true"
            className="cursor-not-allowed opacity-50"
            onClick={trigger.onClick}
          >
            {action.label}
          </Button>
        )}
      </Tooltip>
    )
  }
  return (
    <Button {...common} disabled={action.disabled} loading={action.loading} onClick={action.onClick}>
      {action.label}
    </Button>
  )
}

/**
 * Render: nada se count === 0; caso contrário, barra com contador + ações.
 */
export const BulkActionBar: React.FC<BulkActionBarProps> = ({
  count,
  onClear,
  selectionLabel,
  contextLabel,
  outOfScopeCount = 0,
  outOfScopeLabel,
  selectAll,
  actions,
  children,
  className,
  "data-testid": dataTestId = "bulk-action-bar",
}) => {
  const { t } = useTranslation("ui")
  if (count <= 0) return null

  const counterText =
    selectionLabel ??
    (contextLabel
      ? t("bulkActionBar.counterWithLabel", { count, contextLabel })
      : t("bulkActionBar.counter", { count }))

  const showSelectAll = selectAll != null && selectAll.total > count

  return (
    <div
      data-testid={dataTestId}
      role="region"
      aria-label={t("bulkActionBar.regionAriaLabel")}
      className={cn(
        "flex flex-wrap items-center justify-between gap-2 rounded-md border border-primary-200 bg-primary-50 px-3 py-1.5",
        className,
      )}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <span
          className="text-sm font-medium tabular-nums text-primary-800"
          aria-live="polite"
          aria-atomic="true"
          data-testid={`${dataTestId}-count`}
        >
          {counterText}
          {outOfScopeCount > 0 && (
            <span className="font-normal text-primary-700" data-testid={`${dataTestId}-out-of-scope`}>
              {" · "}
              {outOfScopeLabel ?? t("bulkActionBar.outOfScope", { count: outOfScopeCount })}
            </span>
          )}
        </span>
        {showSelectAll && (
          <Button
            variant="ghost"
            size="sm"
            onClick={selectAll.onSelectAll}
            loading={selectAll.loading}
            data-testid={`${dataTestId}-select-all`}
          >
            {selectAll.label ?? t("bulkActionBar.selectAll", { total: formatNumber(selectAll.total) })}
          </Button>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant="ghost"
          size="sm"
          onClick={onClear}
          leftIcon={<XIcon size={14} />}
          aria-label={t("bulkActionBar.clearSelection")}
          data-testid={`${dataTestId}-clear`}
        >
          {t("bulkActionBar.clearSelection")}
        </Button>
        {actions?.map((action) => <ActionButton key={action.key} action={action} />)}
        {children}
      </div>
    </div>
  )
}

export default BulkActionBar
