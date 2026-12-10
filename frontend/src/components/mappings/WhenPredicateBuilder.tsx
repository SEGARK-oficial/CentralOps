/**
 * WhenPredicateBuilder
 * Editor visual recursivo para o campo `when` de uma ScalarMappingRule.
 *
 * Suporta os 4 operadores que o backend aceita hoje:
 *   exists | equals | in | not
 *
 * Tipos preservados: o valor de `equals` é um literal com tipo visível
 * (texto, número, booleano, nulo, JSON) — antes só existiam texto e número
 * (detectado), e não havia como comparar com `true`. Em `in`, cada linha é lida
 * como literal JSON escalar quando possível (`4`, `true`, `null`, `"2005"`).
 *
 * Profundidade máxima: 4 níveis.
 */

import type React from "react"
import { useId } from "react"
import { useTranslation } from "react-i18next"
import type { MappingPredicate } from "@/types"
import { Button } from "@/components/ui/Button/Button"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { HelpTooltip } from "@/components/ui/HelpTooltip/HelpTooltip"
import { JMESPathInput } from "@/components/mappings/JMESPathInput"
import { JsonLiteralInput } from "@/components/mappings/JsonLiteralInput"
import { useClearDraftFieldErrors } from "@/components/mappings/draftFieldErrors"
import { linesToValues, valuesToLines } from "@/lib/jsonLiteral"

// ── Types ──────────────────────────────────────────────────────────────────────

type Operator = "exists" | "equals" | "in" | "not"

export interface WhenPredicateBuilderProps {
  value: MappingPredicate | null | undefined
  onChange: (next: MappingPredicate | null) => void
  /** Nível de profundidade atual — controlado internamente na recursão. */
  depth?: number
  /** Sugestões JMESPath para os campos de source. */
  jmespathSuggestions?: string[]
  /** Prefixo das chaves no store de erros do rascunho (`${ruleId}:when`). */
  errorKeyPrefix?: string
  /** Rótulo da regra para o resumo de erros. */
  errorLabel?: string
}

const MAX_DEPTH = 4
const NO_SUGGESTIONS: string[] = []

function useOperatorOptions(): { value: Operator; label: string }[] {
  const { t } = useTranslation("mappings")
  return [
    { value: "exists", label: t("whenBuilder.operators.exists.label") },
    { value: "equals", label: t("whenBuilder.operators.equals.label") },
    { value: "in", label: t("whenBuilder.operators.in.label") },
    { value: "not", label: t("whenBuilder.operators.not.label") },
  ]
}

function useOperatorHelp(): Record<Operator, { description: string; example: string }> {
  const { t } = useTranslation("mappings")
  return {
    exists: { description: t("whenBuilder.operators.exists.description"), example: "data.alert.severity" },
    equals: { description: t("whenBuilder.operators.equals.description"), example: 'source: "severity" / value: "high"' },
    in: { description: t("whenBuilder.operators.in.description"), example: 'high\ncritical\n4\ntrue\n"2005"' },
    not: { description: t("whenBuilder.operators.not.description"), example: 'not { exists: "optional_field" }' },
  }
}

function getOperator(pred: MappingPredicate | null | undefined): Operator | null {
  if (pred == null) return null
  if ("exists" in pred) return "exists"
  if ("equals" in pred) return "equals"
  if ("in" in pred) return "in"
  if ("not" in pred) return "not"
  return null
}

function sourceOf(pred: MappingPredicate): string {
  if ("exists" in pred) return pred.exists
  if ("equals" in pred) return pred.equals.source
  if ("in" in pred) return pred.in.source
  return ""
}

// ── Component ─────────────────────────────────────────────────────────────────

export const WhenPredicateBuilder: React.FC<WhenPredicateBuilderProps> = ({
  value,
  onChange,
  depth = 0,
  jmespathSuggestions = NO_SUGGESTIONS,
  errorKeyPrefix,
  errorLabel = "when",
}) => {
  const { t } = useTranslation("mappings")
  const uid = useId()
  const OPERATOR_OPTIONS = useOperatorOptions()
  const OPERATOR_HELP = useOperatorHelp()
  const keyPrefix = errorKeyPrefix ?? `when-${uid}`
  const clearErrors = useClearDraftFieldErrors()

  /**
   * Este nível (e os aninhados) vai sumir ou mudar de forma: o literal
   * inválido digitado nele não pode ficar no store bloqueando o salvar.
   */
  function clearFromThisDepth() {
    for (let d = depth; d <= MAX_DEPTH; d++) clearErrors(`${keyPrefix}:${d}:`)
  }

  if (value == null) {
    return (
      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={() => onChange({ exists: "" })}
        data-testid="when-add-condition"
      >
        {t("whenBuilder.addCondition")}
      </Button>
    )
  }

  if (depth >= MAX_DEPTH) {
    return (
      <p className="text-xs text-danger-600 italic" data-testid="when-max-depth" role="alert">
        {t("whenBuilder.maxDepthReached")}
      </p>
    )
  }

  const operator = getOperator(value)

  function handleOperatorChange(next: Operator) {
    clearFromThisDepth()
    if (next === "exists") onChange({ exists: "" })
    else if (next === "equals") onChange({ equals: { source: "", value: "" } })
    else if (next === "in") onChange({ in: { source: "", values: [] } })
    else if (next === "not") onChange({ not: { exists: "" } })
  }

  const operatorHelp = operator ? OPERATOR_HELP[operator] : null
  const emptySourceId = `${uid}-empty-source`
  const sourceIsEmpty =
    (operator === "exists" || operator === "equals" || operator === "in") && sourceOf(value).trim() === ""

  return (
    <div
      className="flex flex-col gap-2 rounded-md border border-border bg-surface-secondary p-2"
      data-testid="when-predicate-builder"
      data-depth={depth}
    >
      <div className="flex items-center gap-2">
        <div className="flex-1">
          <Select
            id={`${uid}-operator`}
            aria-label={t("whenBuilder.operatorSelectAriaLabel")}
            options={OPERATOR_OPTIONS}
            value={operator ?? ""}
            onValueChange={(v) => handleOperatorChange(v as Operator)}
            data-testid="when-operator-select"
          />
        </div>
        {operatorHelp && (
          <HelpTooltip
            label={t("whenBuilder.operatorTooltipLabel", { operator })}
            description={operatorHelp.description}
            example={operatorHelp.example}
          />
        )}
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={() => {
            clearFromThisDepth()
            onChange(null)
          }}
          aria-label={depth === 0 ? t("whenBuilder.removeCondition") : t("whenBuilder.removeSubCondition")}
          data-testid="when-remove-condition"
        >
          {t("whenBuilder.remove")}
        </Button>
      </div>

      {operator === "exists" && "exists" in value && (
        <JMESPathInput
          id={`${uid}-exists-source`}
          aria-label={t("whenBuilder.existsSourceAriaLabel")}
          value={value.exists}
          onChange={(src) => onChange({ exists: src })}
          suggestions={jmespathSuggestions}
          placeholder="ex: data.alert.severity"
          inputClassName="font-mono"
          describedBy={sourceIsEmpty ? emptySourceId : undefined}
          invalid={sourceIsEmpty}
          data-testid="when-exists-source"
        />
      )}

      {operator === "equals" && "equals" in value && (
        <div className="flex flex-col gap-1.5">
          <JMESPathInput
            id={`${uid}-equals-source`}
            aria-label={t("whenBuilder.equalsSourceAriaLabel")}
            value={value.equals.source}
            onChange={(src) => onChange({ equals: { source: src, value: value.equals.value } })}
            suggestions={jmespathSuggestions}
            placeholder="ex: data.severity"
            inputClassName="font-mono"
            describedBy={sourceIsEmpty ? emptySourceId : undefined}
            invalid={sourceIsEmpty}
            data-testid="when-equals-source"
          />
          <JsonLiteralInput
            id={`${uid}-equals-value`}
            fieldLabel={t("whenBuilder.equalsValueField")}
            value={value.equals.value}
            onChange={(val) => onChange({ equals: { source: value.equals.source, value: val } })}
            errorKey={`${keyPrefix}:${depth}:equals`}
            errorLabel={t("whenBuilder.errorLabel", { rule: errorLabel })}
            placeholder={t("whenBuilder.equalsValuePlaceholder")}
            inputTestId="when-equals-value"
            data-testid="when-equals-literal"
          />
        </div>
      )}

      {operator === "in" && "in" in value && (
        <div className="flex flex-col gap-1.5">
          <JMESPathInput
            id={`${uid}-in-source`}
            aria-label={t("whenBuilder.inSourceAriaLabel")}
            value={value.in.source}
            onChange={(src) => onChange({ in: { source: src, values: value.in.values } })}
            suggestions={jmespathSuggestions}
            placeholder="ex: data.severity"
            inputClassName="font-mono"
            describedBy={sourceIsEmpty ? emptySourceId : undefined}
            invalid={sourceIsEmpty}
            data-testid="when-in-source"
          />
          <Textarea
            id={`${uid}-in-values`}
            aria-label={t("whenBuilder.inValuesAriaLabel")}
            aria-describedby={`${uid}-in-hint`}
            rows={3}
            defaultValue={valuesToLines(value.in.values ?? [])}
            onChange={(e) => onChange({ in: { source: value.in.source, values: linesToValues(e.target.value) } })}
            placeholder={'high\ncritical\n4\ntrue'}
            className="font-mono text-xs"
            data-testid="when-in-values"
          />
          <p id={`${uid}-in-hint`} className="text-xs text-text-secondary">
            {t("whenBuilder.inValuesHint")}
          </p>
        </div>
      )}

      {operator === "not" && "not" in value && (
        <div className="border-l-2 border-border pl-2">
          <p className="mb-1 text-xs text-text-secondary">{t("whenBuilder.negatedSubCondition")}</p>
          <WhenPredicateBuilder
            value={value.not}
            onChange={(child) => onChange({ not: child ?? { exists: "" } })}
            depth={depth + 1}
            jmespathSuggestions={jmespathSuggestions}
            errorKeyPrefix={keyPrefix}
            errorLabel={errorLabel}
          />
        </div>
      )}

      {sourceIsEmpty && (
        <p id={emptySourceId} className="text-xs text-warning-700" data-testid="when-source-empty-warning">
          {t("whenBuilder.sourceEmptyWarning")}
        </p>
      )}
    </div>
  )
}

export default WhenPredicateBuilder
