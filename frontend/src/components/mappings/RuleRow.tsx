/**
 * RuleRow
 * Linha de uma regra de mapping — modo leitura e edição.
 *
 * - A linha inteira (target ← source) é o botão de abrir/fechar; antes era um
 *   chevron de 14 px.
 * - Ao abrir, mostra o EFEITO da regra na amostra simulada ("Na amostra:
 *   normalized.x = 4") e, se a simulação apontou falha nesta regra, o erro no
 *   próprio campo `source`.
 * - `const`/`default` são literais com tipo visível (2005 continua número).
 * - ids e `name` dos rádios vêm de `useId` (targets se repetem).
 * - Ações de linha (mover, duplicar, excluir) num menu único por linha, com
 *   atalhos de teclado no botão da linha.
 */

import type React from "react"
import { memo, useCallback, useEffect, useId, useMemo, useRef, useState } from "react"
import { AlertCircleIcon, AlertTriangleIcon, ChevronDownIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"
import type { ArrayBuilderRule, MappingRule, ScalarMappingRule } from "@/types"
import { Badge } from "@/components/ui/Badge/Badge"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { HelpTooltip } from "@/components/ui/HelpTooltip/HelpTooltip"
import { JMESPathInput } from "@/components/mappings/JMESPathInput"
import { JsonLiteralInput } from "@/components/mappings/JsonLiteralInput"
import { ArrayBuilderEditor } from "@/components/mappings/ArrayBuilderEditor"
import { WhenPredicateBuilder } from "@/components/mappings/WhenPredicateBuilder"
import { RuleActionsMenu, type RuleAction } from "@/components/mappings/RuleActionsMenu"
import { useClearDraftFieldErrors, useDraftFieldError, useRuleHasFieldErrors } from "@/components/mappings/draftFieldErrors"
import { DOCS } from "@/lib/docs"
import { describePredicate } from "@/lib/mappingPredicate"
import { previewValue, readOutputPath } from "@/lib/mappingPaths"
import { ruleIdOf } from "@/lib/mappingRuleIds"
import { useTypeCasts } from "@/hooks/useTypeCasts"

const LEARN_MORE = DOCS.ruleAnatomy
const NO_SUGGESTIONS: string[] = []

// ── Tipos públicos ───────────────────────────────────────────────────────────

/** Diagnóstico da simulação atribuído a uma regra (por target). */
export interface RuleIssue {
  /** Falha (ex.: campo obrigatório nulo) — mensagem do backend. */
  failure?: string
  /** O source caiu no default em todas as amostras. */
  defaultHit?: { hitCount: number; sampleSize: number }
}

export type RuleFocusRequest = "header" | "target" | "source"

interface RuleRowCommonProps {
  rule: MappingRule
  /** Posição 1-based na lista completa (nomes únicos com targets repetidos). */
  position?: number
  expanded?: boolean
  onToggleExpand?: () => void
  issue?: RuleIssue
  /** Envelope simulado — passe só para linhas abertas (preserva o memo). */
  simulationOutput?: Record<string, unknown> | null
  /** Quantas OUTRAS regras escrevem no mesmo target. */
  sameTargetCount?: number
}

interface RuleRowViewProps extends RuleRowCommonProps {
  mode: "view"
}

interface RuleRowEditProps extends RuleRowCommonProps {
  mode: "edit"
  /** Índice no array pai — devolvido nos callbacks (handlers estáveis no pai). */
  index: number
  onChange: (index: number, updated: MappingRule) => void
  onAction?: (index: number, action: RuleAction) => void
  /** Motivos de indisponibilidade por ação (mover/duplicar/excluir). */
  disabledActions?: Partial<Record<RuleAction, string>>
  /** Sugestões JMESPath para `source` (campos descobertos). */
  jmespathSuggestions?: string[]
  /** Catálogo de targets OCSF para o autocomplete do `target`. */
  targetSuggestions?: string[]
  /** Seleção para ações em lote. */
  selected?: boolean
  onSelectChange?: (ruleId: string, selected: boolean) => void
  /** Pedido de foco (nova regra, regra vinda do Drift, depois de excluir). */
  focusRequest?: RuleFocusRequest | null
  onFocusRequestHandled?: (ruleId: string) => void
  /** Foco entrou na linha (regra "ativa" para "usar este caminho"). */
  onActivate?: (ruleId: string) => void
  /** Legado: callbacks diretos (testes antigos). Preferir `onAction`. */
  onRemove?: (index: number) => void
  onMoveUp?: (index: number) => void
  onMoveDown?: (index: number) => void
  canMoveUp?: boolean
  canMoveDown?: boolean
}

type RuleRowProps = RuleRowViewProps | RuleRowEditProps

// ── Peças compartilhadas ─────────────────────────────────────────────────────

const RequiredMark: React.FC = () => {
  const { t } = useTranslation("mappings")
  return (
    <>
      <span className="text-danger-600" aria-hidden="true">
        *
      </span>
      <span className="sr-only">({t("common:states.required")})</span>
    </>
  )
}

interface FieldLabelProps {
  htmlFor: string
  text: string
  required?: boolean
  tooltipLabel: string
  tooltipDescription: string
  tooltipExample?: string
}

const FieldLabel: React.FC<FieldLabelProps> = ({ htmlFor, text, required, tooltipLabel, tooltipDescription, tooltipExample }) => (
  <span className="flex items-center gap-1 text-sm font-medium text-text">
    <label htmlFor={htmlFor}>
      {text}
      {required && <RequiredMark />}
    </label>
    <HelpTooltip label={tooltipLabel} description={tooltipDescription} example={tooltipExample} learnMoreHref={LEARN_MORE} />
  </span>
)

function sourcePreviewOf(rule: MappingRule): string {
  if (rule.kind === "array_builder") return ""
  if (rule.source != null && rule.source !== "") return rule.source
  if (rule.const !== undefined) return JSON.stringify(rule.const)
  return ""
}

/** Faixa "Na amostra: target = valor" — o efeito da regra junto dela. */
const EffectStrip: React.FC<{
  target: string
  output: Record<string, unknown> | null | undefined
  sameTargetCount?: number
}> = ({ target, output, sameTargetCount = 0 }) => {
  const { t } = useTranslation("mappings")
  if (output === undefined) return null
  if (output === null) {
    return (
      <p className="px-3 py-2 text-xs text-text-secondary" data-testid="rule-effect">
        {t("ruleRow.effect.noSimulation")}
      </p>
    )
  }
  const read = readOutputPath(output, target)
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 bg-surface-secondary px-3 py-2 text-xs" data-testid="rule-effect">
      <span className="font-medium text-text-secondary">{t("ruleRow.effect.label")}</span>
      {read.found ? (
        <code className="break-all font-mono text-text">{previewValue(read.value, 160)}</code>
      ) : (
        <span className="text-text-secondary">{t("ruleRow.effect.absent")}</span>
      )}
      {sameTargetCount > 0 && (
        <span className="text-text-secondary">{t("ruleRow.effect.sharedTarget", { count: sameTargetCount })}</span>
      )}
    </div>
  )
}

/** Indicador de diagnóstico no cabeçalho (rótulo + ícone, nunca só cor). */
const IssueMarker: React.FC<{ issue?: RuleIssue; hasFieldErrors?: boolean }> = ({ issue, hasFieldErrors }) => {
  const { t } = useTranslation("mappings")
  if (hasFieldErrors) {
    return (
      <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-danger-700" data-testid="rule-invalid-marker">
        <AlertCircleIcon size={12} aria-hidden="true" />
        {t("ruleRow.invalidField")}
      </span>
    )
  }
  if (issue?.failure) {
    return (
      <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-danger-700" data-testid="rule-failure-marker">
        <AlertCircleIcon size={12} aria-hidden="true" />
        {t("ruleRow.failedInSimulation")}
      </span>
    )
  }
  if (issue?.defaultHit) {
    return (
      <span className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-warning-700" data-testid="rule-default-hit-marker">
        <AlertTriangleIcon size={12} aria-hidden="true" />
        {t("ruleRow.alwaysDefault")}
      </span>
    )
  }
  return null
}

/** Badges neutros: configuração em repouso, não estado. */
const RuleBadges: React.FC<{ rule: MappingRule }> = ({ rule }) => {
  const { t } = useTranslation("mappings")
  if (rule.kind === "array_builder") {
    return (
      <Badge variant="outline" size="sm" data-testid="array-builder-chip">
        {t("ruleRow.arrayBuilderChip", { count: rule.items.length })}
      </Badge>
    )
  }
  return (
    <>
      {rule.when != null && (
        <Badge variant="outline" size="sm" data-testid="when-chip">
          {t("ruleRow.whenChip")}
        </Badge>
      )}
      {rule.required && <Badge variant="outline" size="sm">{t("common:states.required")}</Badge>}
      {rule.type_cast && <Badge variant="outline" size="sm" mono>{rule.type_cast}</Badge>}
      {rule.value_map != null && <Badge variant="outline" size="sm" mono>value_map</Badge>}
    </>
  )
}

// ── Modo leitura ─────────────────────────────────────────────────────────────

const RuleRowViewInner: React.FC<RuleRowViewProps> = ({
  rule,
  position,
  expanded: controlledExpanded,
  onToggleExpand,
  issue,
  simulationOutput,
  sameTargetCount,
}) => {
  const { t } = useTranslation("mappings")
  const uid = useId()
  const [internalExpanded, setInternalExpanded] = useState(false)
  const isControlled = controlledExpanded !== undefined
  const expanded = isControlled ? controlledExpanded : internalExpanded
  const handleToggle = () => {
    if (isControlled) onToggleExpand?.()
    else setInternalExpanded((p) => !p)
  }

  const isArrayBuilder = rule.kind === "array_builder"
  const sourceDisplay = sourcePreviewOf(rule)
  const bodyId = `${uid}-body`
  const scalar = isArrayBuilder ? null : (rule as ScalarMappingRule)

  return (
    <div
      data-testid={`rule-row-${rule.target}`}
      data-rule-id={ruleIdOf(rule)}
      className={cn("rounded-md border bg-surface", issue?.failure ? "border-danger-300" : "border-border")}
    >
      <div className="flex items-center gap-2 pr-2">
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={bodyId}
          aria-label={t(expanded ? "ruleRow.collapseRuleNamed" : "ruleRow.expandRuleNamed", {
            target: rule.target || t("ruleRow.newFieldPlaceholder"),
            position: position ?? "",
          })}
          onClick={handleToggle}
          className="flex min-h-[2.25rem] min-w-0 flex-1 items-center gap-2 rounded-md px-3 py-2 text-left hover:bg-surface-secondary focus-ring"
        >
          <ChevronDownIcon
            size={14}
            aria-hidden="true"
            className={cn("shrink-0 text-text-tertiary transition-transform", !expanded && "-rotate-90")}
          />
          <span className="min-w-0 flex-1 truncate font-mono text-xs text-text">{rule.target}</span>
          <span className="shrink-0 text-xs text-text-tertiary" aria-hidden="true">←</span>
          <span
            className={cn(
              "min-w-0 flex-1 truncate font-mono text-xs",
              isArrayBuilder ? "italic text-text-tertiary" : scalar?.source ? "text-primary-700" : "text-text-secondary",
            )}
          >
            {isArrayBuilder ? t("ruleRow.arrayPlaceholder") : sourceDisplay || t("ruleRow.noSource")}
          </span>
        </button>
        <IssueMarker issue={issue} />
        <div className="flex shrink-0 items-center gap-1">
          <RuleBadges rule={rule} />
        </div>
      </div>

      {expanded && (
        <div id={bodyId} className="rounded-b-md border-t border-border">
          <EffectStrip target={rule.target} output={simulationOutput} sameTargetCount={sameTargetCount} />
          {issue?.failure && (
            <p className="px-3 py-2 text-xs text-danger-700" data-testid="rule-failure-detail">
              {issue.failure}
            </p>
          )}
          <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 px-3 py-2 text-xs">
            {isArrayBuilder ? (
              <>
                <dt className="font-medium text-text-secondary">{t("ruleRow.itemsLabel")}</dt>
                <dd className="font-mono text-text">
                  {(rule as ArrayBuilderRule).items.map((it) => `${it.name || "?"} ← ${it.source || "?"}`).join(" · ") || "[]"}
                </dd>
              </>
            ) : (
              <>
                {scalar?.when != null && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.whenLabel")}</dt>
                    <dd className="break-all font-mono text-text">{describePredicate(scalar.when)}</dd>
                  </>
                )}
                {scalar?.fallback_source && scalar.fallback_source.length > 0 && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.fallbackLabel")}</dt>
                    <dd className="break-all font-mono text-text">{scalar.fallback_source.join(" → ")}</dd>
                  </>
                )}
                {scalar?.default !== undefined && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.defaultLabel")}</dt>
                    <dd className="font-mono text-text">{JSON.stringify(scalar.default)}</dd>
                  </>
                )}
                {scalar?.pre_cast && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.preCastLabel")}</dt>
                    <dd className="font-mono text-text">{scalar.pre_cast}</dd>
                  </>
                )}
                {scalar?.type_cast && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.castLabel")}</dt>
                    <dd className="font-mono text-text">{scalar.type_cast}</dd>
                  </>
                )}
                {scalar?.value_map != null && (
                  <>
                    <dt className="font-medium text-text-secondary">{t("ruleRow.valueMapLabel")}</dt>
                    <dd>
                      <pre className="overflow-auto font-mono text-xs text-text-secondary">
                        {JSON.stringify(scalar.value_map, null, 2)}
                      </pre>
                    </dd>
                  </>
                )}
              </>
            )}
          </dl>
        </div>
      )}
    </div>
  )
}

const RuleRowView = memo(RuleRowViewInner)
RuleRowView.displayName = "RuleRowView"

// ── Campos de edição ─────────────────────────────────────────────────────────

/** value_map: JSON objeto; texto inválido fica no campo e bloqueia o salvar. */
const ValueMapField: React.FC<{
  id: string
  value: Record<string, unknown> | undefined
  onChange: (next: Record<string, unknown> | undefined) => void
  errorKey: string
  errorLabel: string
}> = ({ id, value, onChange, errorKey, errorLabel }) => {
  const { t } = useTranslation("mappings")
  const [fieldError, setFieldError] = useDraftFieldError(errorKey)
  const format = (v: Record<string, unknown> | undefined) => (v != null ? JSON.stringify(v, null, 2) : "")
  const [text, setText] = useState(() => fieldError?.text ?? format(value))

  useEffect(() => {
    if (fieldError) return
    try {
      const parsed = text.trim() ? (JSON.parse(text) as unknown) : undefined
      if (JSON.stringify(parsed) === JSON.stringify(value)) return
    } catch {
      /* texto local inválido sem erro registrado: ressincroniza */
    }
    setText(format(value))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value])

  const handleChange = (raw: string) => {
    setText(raw)
    if (!raw.trim()) {
      setFieldError(undefined)
      onChange(undefined)
      return
    }
    try {
      const parsed = JSON.parse(raw) as unknown
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        setFieldError({ text: raw, label: errorLabel, message: t("ruleRow.valueMapNotObject") })
        return
      }
      setFieldError(undefined)
      onChange(parsed as Record<string, unknown>)
    } catch {
      setFieldError({ text: raw, label: errorLabel, message: t("ruleRow.invalidValueMap") })
    }
  }

  return (
    <Textarea
      id={id}
      rows={3}
      value={text}
      onChange={(e) => handleChange(e.target.value)}
      error={fieldError?.message}
      placeholder='{"original": "mapeado"}'
      className="font-mono text-xs"
    />
  )
}

/** fallback_source: um JMESPath por linha. */
const FallbackSourcesField: React.FC<{
  id: string
  describedBy: string
  value: string[] | undefined
  onChange: (next: string[] | undefined) => void
}> = ({ id, describedBy, value, onChange }) => {
  const [text, setText] = useState(() => (value ?? []).join("\n"))
  useEffect(() => {
    const current = text.split("\n").map((l) => l.trim()).filter(Boolean)
    if (JSON.stringify(current) !== JSON.stringify(value ?? [])) setText((value ?? []).join("\n"))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value])
  return (
    <Textarea
      id={id}
      rows={2}
      value={text}
      aria-describedby={describedBy}
      onChange={(e) => {
        setText(e.target.value)
        const lines = e.target.value.split("\n").map((l) => l.trim()).filter(Boolean)
        onChange(lines.length > 0 ? lines : undefined)
      }}
      placeholder={"data.detectionRule\ndata.attackType"}
      className="font-mono text-xs"
    />
  )
}

function withoutKey<R extends object>(obj: R, key: string): R {
  const next = { ...obj } as Record<string, unknown>
  delete next[key]
  return next as R
}

// ── Modo edição ──────────────────────────────────────────────────────────────

const RuleRowEditInner: React.FC<RuleRowEditProps> = ({
  rule,
  position,
  index,
  onChange,
  onAction,
  disabledActions,
  expanded: controlledExpanded,
  onToggleExpand,
  jmespathSuggestions = NO_SUGGESTIONS,
  targetSuggestions = NO_SUGGESTIONS,
  issue,
  simulationOutput,
  sameTargetCount,
  selected,
  onSelectChange,
  focusRequest,
  onFocusRequestHandled,
  onActivate,
  onRemove,
  onMoveUp,
  onMoveDown,
  canMoveUp,
  canMoveDown,
}) => {
  const { t } = useTranslation("mappings")
  const uid = useId()
  const ruleId = ruleIdOf(rule)
  const [internalExpanded, setInternalExpanded] = useState(false)
  const rowRef = useRef<HTMLDivElement>(null)
  const headerRef = useRef<HTMLButtonElement>(null)
  const hasFieldErrors = useRuleHasFieldErrors(ruleId)
  const clearFieldErrors = useClearDraftFieldErrors()

  const { data: typeCasts, loading: typeCastsLoading, error: typeCastsError } = useTypeCasts()
  const castOptions = useMemo(() => {
    if (typeCastsError || typeCastsLoading || typeCasts === null) return []
    return [
      { value: "", label: t("ruleRow.typeCastNone") },
      ...typeCasts.map((cast) => ({ value: cast.name, label: cast.name })),
    ]
  }, [typeCasts, typeCastsLoading, typeCastsError, t])
  const castPlaceholder = typeCastsLoading ? t("ruleRow.loading") : typeCastsError ? t("ruleRow.loadError") : t("ruleRow.typeCastNone")

  const isArrayBuilder = rule.kind === "array_builder"
  const scalar = isArrayBuilder ? null : (rule as ScalarMappingRule)
  const selectedCast = useMemo(
    () => (scalar?.type_cast && typeCasts ? typeCasts.find((c) => c.name === scalar.type_cast) ?? null : null),
    [scalar?.type_cast, typeCasts],
  )
  const sourceType: "source" | "const" = scalar?.const !== undefined ? "const" : "source"

  const isControlled = controlledExpanded !== undefined
  const expanded = isControlled ? controlledExpanded : internalExpanded
  const handleToggle = useCallback(() => {
    if (isControlled) onToggleExpand?.()
    else setInternalExpanded((p) => !p)
  }, [isControlled, onToggleExpand])

  const emit = useCallback((next: MappingRule) => onChange(index, next), [index, onChange])
  const update = useCallback(
    (partial: Partial<ScalarMappingRule>) => emit({ ...rule, ...partial } as MappingRule),
    [emit, rule],
  )
  const setOrDelete = useCallback(
    (key: keyof ScalarMappingRule, value: unknown) => {
      if (value === undefined) emit(withoutKey(rule as ScalarMappingRule, key) as MappingRule)
      else emit({ ...rule, [key]: value } as MappingRule)
    },
    [emit, rule],
  )

  const handleSourceTypeChange = (type: "source" | "const") => {
    const r = rule as ScalarMappingRule
    // O campo const sai do rascunho: o literal inválido dele não pode ficar
    // órfão no store bloqueando o salvar.
    if (type === "source") clearFieldErrors(`${ruleId}:const`)
    if (type === "source") emit({ ...withoutKey(r, "const"), source: r.source ?? "" } as MappingRule)
    else emit({ ...withoutKey(r, "source"), const: "" } as MappingRule)
  }

  const runAction = useCallback(
    (action: RuleAction) => {
      if (disabledActions?.[action]) return
      if (onAction) {
        onAction(index, action)
        return
      }
      if (action === "delete") onRemove?.(index)
      else if (action === "moveUp") onMoveUp?.(index)
      else if (action === "moveDown") onMoveDown?.(index)
    },
    [disabledActions, onAction, index, onRemove, onMoveUp, onMoveDown],
  )

  const menuDisabled = useMemo(() => {
    const d: Partial<Record<RuleAction, string>> = { ...(disabledActions ?? {}) }
    if (!onAction) {
      // Modo legado: só existe o que tem callback.
      if (!onMoveUp || canMoveUp === false) d.moveUp = d.moveUp ?? t("ruleActions.unavailable")
      if (!onMoveDown || canMoveDown === false) d.moveDown = d.moveDown ?? t("ruleActions.unavailable")
      d.moveTop = d.moveTop ?? t("ruleActions.unavailable")
      d.moveBottom = d.moveBottom ?? t("ruleActions.unavailable")
      d.duplicate = d.duplicate ?? t("ruleActions.unavailable")
      if (!onRemove) d.delete = t("ruleActions.unavailable")
    }
    return d
  }, [disabledActions, onAction, onMoveUp, onMoveDown, onRemove, canMoveUp, canMoveDown, t])

  const handleHeaderKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>) => {
    let action: RuleAction | null = null
    if (e.altKey && e.key === "ArrowUp") action = e.shiftKey ? "moveTop" : "moveUp"
    else if (e.altKey && e.key === "ArrowDown") action = e.shiftKey ? "moveBottom" : "moveDown"
    else if (e.altKey && (e.key === "d" || e.key === "D" || e.code === "KeyD")) action = "duplicate"
    else if (e.key === "Delete") action = "delete"
    if (!action) return
    e.preventDefault()
    if (menuDisabled[action]) return
    runAction(action)
  }

  // Foco pedido pelo pai (regra nova, prefill do Drift, depois de excluir).
  const targetId = `${uid}-target`
  const sourceId = `${uid}-source`
  useEffect(() => {
    if (!focusRequest) return
    const raf = requestAnimationFrame(() => {
      const el =
        focusRequest === "header"
          ? headerRef.current
          : document.getElementById(focusRequest === "target" ? targetId : sourceId) ?? headerRef.current
      el?.focus()
      rowRef.current?.scrollIntoView?.({ block: "nearest" })
      onFocusRequestHandled?.(ruleId)
    })
    return () => cancelAnimationFrame(raf)
  }, [focusRequest, onFocusRequestHandled, ruleId, targetId, sourceId])

  const targetLabel = rule.target || t("ruleRow.newFieldPlaceholder")
  const nameParams = { target: targetLabel, position: position ?? index + 1 }
  const bodyId = `${uid}-body`
  const constId = `${uid}-const`
  const defaultId = `${uid}-default`
  const valuemapId = `${uid}-valuemap`
  const typeCastId = `${uid}-typecast`
  const preCastId = `${uid}-precast`
  const fallbackId = `${uid}-fallback`
  const eadId = `${uid}-ead`
  const requiredId = `${uid}-required`
  const sourceTypeName = `${uid}-source-type`
  const sourcePreview = sourcePreviewOf(rule)

  return (
    <div
      ref={rowRef}
      data-testid={`rule-row-${rule.target}`}
      data-rule-id={ruleId}
      onFocus={onActivate ? () => onActivate(ruleId) : undefined}
      className={cn(
        "rounded-md border bg-surface",
        issue?.failure || hasFieldErrors ? "border-danger-300" : expanded ? "border-primary-300" : "border-border",
      )}
    >
      <div className="flex items-center gap-1 pr-1">
        {onSelectChange && (
          <label className="flex h-9 w-8 shrink-0 cursor-pointer items-center justify-center">
            <input
              type="checkbox"
              checked={selected ?? false}
              onChange={(e) => onSelectChange(ruleId, e.target.checked)}
              aria-label={t("ruleRow.selectRule", nameParams)}
              className="h-4 w-4 rounded border-border text-primary-600"
              data-testid="rule-select"
            />
          </label>
        )}
        <button
          ref={headerRef}
          type="button"
          aria-expanded={expanded}
          aria-controls={bodyId}
          aria-label={t(expanded ? "ruleRow.collapseRuleNamed" : "ruleRow.expandRuleNamed", nameParams)}
          aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown Alt+Shift+ArrowUp Alt+Shift+ArrowDown Alt+D Delete"
          onClick={handleToggle}
          onKeyDown={handleHeaderKeyDown}
          className={cn(
            "flex min-h-[2.25rem] min-w-0 flex-1 items-center gap-2 rounded-md py-2 text-left hover:bg-surface-secondary focus-ring",
            onSelectChange ? "px-1" : "px-3",
          )}
          data-testid="rule-toggle"
        >
          <ChevronDownIcon
            size={14}
            aria-hidden="true"
            className={cn("shrink-0 text-text-tertiary transition-transform", !expanded && "-rotate-90")}
          />
          <span className="min-w-0 flex-1 truncate font-mono text-xs text-text">
            {rule.target || <span className="italic text-text-tertiary">{t("ruleRow.newFieldPlaceholder")}</span>}
          </span>
          <span className="shrink-0 text-xs text-text-tertiary" aria-hidden="true">←</span>
          <span
            className={cn(
              "min-w-0 flex-1 truncate font-mono text-xs",
              isArrayBuilder ? "italic text-text-tertiary" : sourcePreview ? "text-primary-700" : "text-text-tertiary",
            )}
          >
            {isArrayBuilder ? t("ruleRow.arrayPlaceholder") : sourcePreview || t("ruleRow.noSource")}
          </span>
        </button>
        <IssueMarker issue={issue} hasFieldErrors={hasFieldErrors} />
        <div className="hidden shrink-0 items-center gap-1 sm:flex">
          <RuleBadges rule={rule} />
        </div>
        <RuleActionsMenu
          triggerLabel={t("ruleRow.actionsLabel", nameParams)}
          onAction={runAction}
          disabled={menuDisabled}
          data-testid="rule-actions"
        />
      </div>

      {expanded && (
        <div id={bodyId} className="flex flex-col border-t border-border">
          <EffectStrip target={rule.target} output={simulationOutput} sameTargetCount={sameTargetCount} />

          {isArrayBuilder ? (
            <ArrayBuilderEditor
              rule={rule as ArrayBuilderRule}
              index={index}
              onChange={(i, updated) => onChange(i, updated)}
              jmespathSuggestions={jmespathSuggestions}
            />
          ) : (
            scalar && (
              <>
                <fieldset className="mt-1 px-3 pb-1 pt-3">
                  <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-secondary">
                    {t("ruleRow.sections.identification")}
                  </legend>
                  <div className="mt-2 flex flex-col gap-1.5">
                    <FieldLabel
                      htmlFor={targetId}
                      text={t("ruleRow.fields.target")}
                      required
                      tooltipLabel="target"
                      tooltipDescription={t("ruleRow.tooltips.target.description")}
                      tooltipExample="normalized.finding_info.title"
                    />
                    <JMESPathInput
                      id={targetId}
                      value={rule.target}
                      onChange={(v) => update({ target: v })}
                      suggestions={targetSuggestions}
                      placeholder={t("ruleRow.placeholders.target")}
                      inputClassName="font-mono"
                      describedBy={`${targetId}-hint`}
                    />
                    <p id={`${targetId}-hint`} className="text-xs text-text-secondary">
                      {t("ruleRow.targetHint")}
                    </p>
                  </div>
                </fieldset>

                <fieldset className="mt-1 border-t border-border px-3 pb-1 pt-3">
                  <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-secondary">
                    {t("ruleRow.sections.valueOrigin")}
                  </legend>
                  <div className="mt-2 flex flex-col gap-3">
                    <div className="flex flex-col gap-1.5">
                      <span className="flex items-center gap-1 text-sm font-medium text-text" id={`${uid}-source-type-label`}>
                        {t("ruleRow.sourceType.label")}
                        <HelpTooltip
                          label={t("ruleRow.sourceType.label")}
                          description={t("ruleRow.sourceType.description")}
                          learnMoreHref={LEARN_MORE}
                        />
                      </span>
                      <div className="flex flex-wrap gap-4" role="radiogroup" aria-labelledby={`${uid}-source-type-label`}>
                        <label className="flex min-h-[1.5rem] cursor-pointer items-center gap-1.5 text-sm">
                          <input
                            type="radio"
                            name={sourceTypeName}
                            value="source"
                            checked={sourceType === "source"}
                            onChange={() => handleSourceTypeChange("source")}
                            className="h-4 w-4 text-primary-600"
                          />
                          {t("ruleRow.sourceType.sourceOption")}
                        </label>
                        <label className="flex min-h-[1.5rem] cursor-pointer items-center gap-1.5 text-sm">
                          <input
                            type="radio"
                            name={sourceTypeName}
                            value="const"
                            checked={sourceType === "const"}
                            onChange={() => handleSourceTypeChange("const")}
                            className="h-4 w-4 text-primary-600"
                          />
                          {t("ruleRow.sourceType.constOption")}
                        </label>
                      </div>
                    </div>

                    {sourceType === "source" ? (
                      <>
                        <div className="flex flex-col gap-1.5">
                          <FieldLabel
                            htmlFor={sourceId}
                            text={t("ruleRow.fields.source")}
                            tooltipLabel={t("ruleRow.fields.source")}
                            tooltipDescription={t("ruleRow.tooltips.source.description")}
                            tooltipExample="data.alert.severity"
                          />
                          <JMESPathInput
                            id={sourceId}
                            value={scalar.source ?? ""}
                            onChange={(v) => update({ source: v || null })}
                            suggestions={jmespathSuggestions}
                            placeholder={t("ruleRow.placeholders.source")}
                            inputClassName="font-mono"
                            error={issue?.failure}
                          />
                        </div>
                        <div className="flex flex-col gap-1.5">
                          <FieldLabel
                            htmlFor={fallbackId}
                            text={t("ruleRow.fields.fallbackSource")}
                            tooltipLabel="fallback_source"
                            tooltipDescription={t("ruleRow.tooltips.fallbackSource.description")}
                            tooltipExample={"data.detectionRule\ndata.attackType"}
                          />
                          <FallbackSourcesField
                            id={fallbackId}
                            describedBy={`${fallbackId}-hint`}
                            value={scalar.fallback_source}
                            onChange={(v) => setOrDelete("fallback_source", v)}
                          />
                          <p id={`${fallbackId}-hint`} className="text-xs text-text-secondary">
                            {t("ruleRow.fallbackHint")}
                          </p>
                        </div>
                      </>
                    ) : (
                      <div className="flex flex-col gap-1.5">
                        <FieldLabel
                          htmlFor={constId}
                          text={t("ruleRow.fields.const")}
                          tooltipLabel="const"
                          tooltipDescription={t("ruleRow.tooltips.const.description")}
                          tooltipExample="2004"
                        />
                        <JsonLiteralInput
                          id={constId}
                          fieldLabel="const"
                          value={scalar.const}
                          onChange={(v) => update({ const: v })}
                          errorKey={`${ruleId}:const`}
                          errorLabel={t("ruleRow.errorLabel", { field: "const", target: targetLabel })}
                          placeholder={t("ruleRow.placeholders.const")}
                          data-testid="rule-const"
                          inputTestId="rule-const-input"
                        />
                      </div>
                    )}
                  </div>
                </fieldset>

                <fieldset className="mt-1 border-t border-border px-3 pb-1 pt-3">
                  <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-secondary">
                    {t("ruleRow.sections.transformation")}
                  </legend>
                  <div className="mt-2 flex flex-col gap-3">
                    <div className="flex flex-col gap-1.5">
                      <FieldLabel
                        htmlFor={defaultId}
                        text={t("ruleRow.fields.defaultOptional")}
                        tooltipLabel="default"
                        tooltipDescription={t("ruleRow.tooltips.default.description")}
                        tooltipExample="0"
                      />
                      <JsonLiteralInput
                        id={defaultId}
                        fieldLabel="default"
                        optional
                        value={scalar.default}
                        onChange={(v) => setOrDelete("default", v)}
                        errorKey={`${ruleId}:default`}
                        errorLabel={t("ruleRow.errorLabel", { field: "default", target: targetLabel })}
                        placeholder={t("ruleRow.placeholders.default")}
                        data-testid="rule-default"
                        inputTestId="rule-default-input"
                      />
                    </div>
                    <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                      <div className="flex flex-col gap-1.5">
                        <FieldLabel
                          htmlFor={preCastId}
                          text="pre_cast"
                          tooltipLabel="pre_cast"
                          tooltipDescription={t("ruleRow.tooltips.preCast.description")}
                          tooltipExample="lowercase"
                        />
                        <Select
                          id={preCastId}
                          options={castOptions}
                          value={scalar.pre_cast ?? ""}
                          disabled={typeCastsLoading || !!typeCastsError}
                          placeholder={castPlaceholder}
                          onValueChange={(v) => setOrDelete("pre_cast", (v as string) || undefined)}
                        />
                      </div>
                      <div className="flex flex-col gap-1.5">
                        <FieldLabel
                          htmlFor={typeCastId}
                          text="type_cast"
                          tooltipLabel="type_cast"
                          tooltipDescription={t("ruleRow.tooltips.typeCast.description")}
                          tooltipExample="iso_to_epoch"
                        />
                        <Select
                          id={typeCastId}
                          options={castOptions}
                          value={scalar.type_cast ?? ""}
                          disabled={typeCastsLoading || !!typeCastsError}
                          placeholder={castPlaceholder}
                          onValueChange={(v) => update({ type_cast: (v as string) || null })}
                        />
                        {selectedCast && (
                          <p className="text-xs text-text-secondary">
                            <span className="font-mono text-text">{selectedCast.signature}</span>
                            {" — "}
                            {selectedCast.description}
                          </p>
                        )}
                      </div>
                    </div>
                    <div className="flex flex-col gap-1.5">
                      <FieldLabel
                        htmlFor={valuemapId}
                        text={t("ruleRow.fields.valueMapOptional")}
                        tooltipLabel="value_map"
                        tooltipDescription={t("ruleRow.tooltips.valueMap.description")}
                        tooltipExample='{"high": 4, "medium": 3, "low": 1}'
                      />
                      <ValueMapField
                        id={valuemapId}
                        value={scalar.value_map}
                        onChange={(v) => setOrDelete("value_map", v)}
                        errorKey={`${ruleId}:value_map`}
                        errorLabel={t("ruleRow.errorLabel", { field: "value_map", target: targetLabel })}
                      />
                    </div>
                  </div>
                </fieldset>

                <fieldset className="mt-1 border-t border-border px-3 pb-1 pt-3">
                  <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-secondary">
                    {t("ruleRow.sections.validation")}
                  </legend>
                  <div className="mt-2 grid grid-cols-1 gap-3 md:grid-cols-2">
                    <div className="flex items-center gap-2 text-sm">
                      <input
                        id={requiredId}
                        type="checkbox"
                        checked={scalar.required ?? false}
                        onChange={(e) => update({ required: e.target.checked })}
                        className="h-4 w-4 rounded border-border text-primary-600"
                      />
                      <label htmlFor={requiredId} className="cursor-pointer">
                        {t("common:states.required")}
                      </label>
                      <HelpTooltip
                        label={t("common:states.required")}
                        description={t("ruleRow.tooltips.required.description")}
                        learnMoreHref={LEARN_MORE}
                      />
                    </div>
                    <div className="flex items-center gap-2 text-sm">
                      <input
                        id={eadId}
                        type="checkbox"
                        checked={scalar.expected_always_default ?? false}
                        onChange={(e) => update({ expected_always_default: e.target.checked })}
                        className="h-4 w-4 rounded border-border text-primary-600"
                      />
                      <label htmlFor={eadId} className="cursor-pointer">
                        {t("ruleRow.intentionalDefault.label")}
                      </label>
                      <HelpTooltip
                        label={t("ruleRow.intentionalDefault.label")}
                        description={t("ruleRow.intentionalDefault.description")}
                        learnMoreHref={LEARN_MORE}
                      />
                    </div>
                  </div>
                </fieldset>

                <fieldset className="mt-1 border-t border-border px-3 pb-3 pt-3">
                  <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-secondary">
                    {t("ruleRow.sections.conditional")}
                  </legend>
                  <div className="mt-2 flex flex-col gap-1.5">
                    <span className="flex items-center gap-1 text-sm font-medium text-text">
                      {t("ruleRow.whenCondition.label")}
                      <HelpTooltip
                        label={t("ruleRow.whenCondition.label")}
                        description={t("ruleRow.whenCondition.description")}
                        example='{ exists: "data.severity" }'
                        learnMoreHref={LEARN_MORE}
                      />
                    </span>
                    <WhenPredicateBuilder
                      value={scalar.when ?? null}
                      onChange={(next) => setOrDelete("when", next ?? undefined)}
                      jmespathSuggestions={jmespathSuggestions}
                      errorKeyPrefix={`${ruleId}:when`}
                      errorLabel={targetLabel}
                    />
                  </div>
                </fieldset>
              </>
            )
          )}
        </div>
      )}
    </div>
  )
}

const RuleRowEdit = memo(RuleRowEditInner)
RuleRowEdit.displayName = "RuleRowEdit"

// ── Dispatcher ───────────────────────────────────────────────────────────────

const RuleRowInner: React.FC<RuleRowProps> = (props) => {
  if (props.mode === "view") return <RuleRowView {...props} />
  return <RuleRowEdit {...props} />
}

export const RuleRow = memo(RuleRowInner)
RuleRow.displayName = "RuleRow"

export default RuleRow
