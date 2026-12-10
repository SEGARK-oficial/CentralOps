/**
 * RulesEditor
 * Painel central do editor de mappings (leitura e edição).
 *
 * Pensado para mappings de ~150 regras:
 * - id ESTÁVEL por regra (`@/lib/mappingRuleIds`), independente de posição e
 *   de conteúdo — targets se repetem (3 regras `finding_info.title` com `when`
 *   diferentes), então nada aqui é chaveado por `target`.
 * - Busca, filtros (obrigatórias, value_map, type_cast, com problema na
 *   simulação) e agrupamento pelo OBJETO OCSF real (`finding_info`, `device`…),
 *   não pelo primeiro segmento (que era sempre `normalized`).
 * - Mover ±1 respeita o filtro: a regra passa pelo vizinho VISÍVEL, nunca
 *   troca de lugar com uma regra escondida.
 * - Seleção + ações em lote no rascunho: Excluir (com Desfazer), mover para o
 *   topo/fim em bloco, duplicar, editar condição/obrigatória/type_cast.
 * - Foco: regra nova abre e recebe foco no target; regra duplicada recebe foco;
 *   depois de excluir, o foco vai para a próxima regra visível.
 * - `revealRequest`: abre, rola e foca uma regra (prefill vindo do Drift).
 * - `pathRequest`: "usar este caminho" da amostra → source da regra ativa ou
 *   uma regra nova.
 */

import type React from "react"
import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react"
import {
  ChevronDownIcon,
  DownloadIcon,
  SearchIcon,
  ChevronsUpDownIcon,
  UploadIcon,
  LayoutTemplateIcon,
} from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"
import type { MappingRule, ArrayBuilderRule, PreprocessOp, ScalarMappingRule } from "@/types"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { RuleRow, type RuleIssue, type RuleFocusRequest } from "@/components/mappings/RuleRow"
import type { RuleAction } from "@/components/mappings/RuleActionsMenu"
import { TemplatePicker } from "@/components/mappings/TemplatePicker"
import { BulkRuleEditModal, applyBulkChanges, type BulkRuleChanges } from "@/components/mappings/BulkRuleEditModal"
import { OCSF_TARGET_CATALOG } from "@/data/ocsfTargetCatalog"
import type { OcsfTemplate } from "@/data/ocsfTemplates"
import { useClearDraftFieldErrors } from "@/components/mappings/draftFieldErrors"
import { ocsfGroupOf } from "@/lib/mappingPaths"
import { cloneRule, linkRuleId, ruleIdOf } from "@/lib/mappingRuleIds"
import {
  parseMappingExport,
  buildMappingExport,
  buildExportFilename,
  MappingImportError,
} from "@/lib/mapping-import"

/** Catálogo de targets OCSF usados pelos mappings de fábrica (autocomplete). */
const DEFAULT_TARGET_SUGGESTIONS: string[] = OCSF_TARGET_CATALOG.map((e) => e.path)
const NO_SUGGESTIONS: string[] = []
const NO_ISSUES: Record<string, RuleIssue> = {}

export interface RevealRuleRequest {
  /** Regra por id estável (preferido) ou pelo primeiro target igual. */
  ruleId?: string
  target?: string
  /** Muda a cada pedido (o mesmo alvo pode ser pedido duas vezes). */
  nonce: number
  focus?: RuleFocusRequest
}

export interface SourcePathRequest {
  path: string
  nonce: number
}

interface RulesEditorBaseProps {
  rules: MappingRule[]
  className?: string
  /** Metadados do mapping — usados no nome do arquivo de exportação. */
  vendor?: string
  eventType?: string
  /** Ops de pré-processamento atuais — incluídas no JSON exportado. */
  preprocess?: PreprocessOp[]
  /** Diagnóstico da simulação por target (falha, default sempre). */
  issuesByTarget?: Record<string, RuleIssue>
  /**
   * Envelope da simulação atual — mostra o efeito da regra aberta.
   * `null` = sem simulação; `undefined` = não exibir a faixa.
   */
  simulationOutput?: Record<string, unknown> | null
  /** Target da regra em foco/aberta mais recente (destaque no envelope). */
  onFocusedTargetChange?: (target: string | null) => void
  /** Abre e foca uma regra (ex.: prefill vindo do Drift). */
  revealRequest?: RevealRuleRequest | null
}

interface RulesEditorViewProps extends RulesEditorBaseProps {
  mode?: "view"
  onChange?: never
}

interface RulesEditorEditProps extends RulesEditorBaseProps {
  mode: "edit"
  onChange: (rules: MappingRule[]) => void
  /** Sugestões JMESPath (campos descobertos na amostra) para `source`. */
  jmespathSuggestions?: string[]
  /** Sugestões de target; padrão = catálogo OCSF dos mappings de fábrica. */
  targetSuggestions?: string[]
  /** Import confirmado: payload completo (preprocess + rules). */
  onImportPayload?: (payload: { preprocess?: PreprocessOp[]; rules: MappingRule[] }) => void
  /** "Usar este caminho" vindo do painel da amostra. */
  pathRequest?: SourcePathRequest | null
}

type RulesEditorProps = RulesEditorViewProps | RulesEditorEditProps

interface UndoState {
  /** Rascunho de antes da ação (o que o Desfazer restaura). */
  rules: MappingRule[]
  /**
   * Rascunho que a ação produziu. O Desfazer só vale enquanto o rascunho
   * ainda É este: qualquer edição posterior (outra regra, outra ação, sair do
   * modo edição, salvar, descartar) invalida — senão desfazer apagaria a
   * edição posterior ou injetaria regras de uma sessão antiga.
   */
  after: MappingRule[]
  message: string
}

/** Regra nova nasce com target vazio: o foco vai direto para ele. */
function newRule(source = ""): MappingRule {
  return { target: "", source }
}

function newArrayBuilderRule(): ArrayBuilderRule {
  return { target: "normalized.observables", kind: "array_builder", items: [], skip_null: true }
}

function ruleHasIssue(rule: MappingRule, issues: Record<string, RuleIssue>): boolean {
  const issue = issues[rule.target]
  return !!issue && (!!issue.failure || !!issue.defaultHit)
}

// ── ChipButton — filtro liga/desliga ─────────────────────────────────────────

interface ChipButtonProps {
  active: boolean
  onClick: () => void
  children: React.ReactNode
  "data-testid"?: string
}

const ChipButton: React.FC<ChipButtonProps> = ({ active, onClick, children, "data-testid": testId }) => (
  <button
    type="button"
    onClick={onClick}
    data-testid={testId}
    aria-pressed={active}
    className={cn(
      "inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-xs font-medium transition-colors focus-ring",
      active
        ? "border-primary-300 bg-primary-100 text-primary-700"
        : "border-border bg-surface text-text-secondary hover:bg-surface-tertiary hover:text-text",
    )}
  >
    {children}
  </button>
)

// ── Componente ───────────────────────────────────────────────────────────────

export const RulesEditor: React.FC<RulesEditorProps> = (props) => {
  const {
    rules,
    mode = "view",
    onChange,
    className,
    vendor,
    eventType,
    preprocess,
    issuesByTarget = NO_ISSUES,
    simulationOutput,
    onFocusedTargetChange,
    revealRequest,
  } = props
  const editProps = mode === "edit" ? (props as RulesEditorEditProps) : null
  const jmespathSuggestions = editProps?.jmespathSuggestions ?? NO_SUGGESTIONS
  const targetSuggestions = editProps?.targetSuggestions ?? DEFAULT_TARGET_SUGGESTIONS
  const onImportPayload = editProps?.onImportPayload
  const pathRequest = editProps?.pathRequest ?? null
  const isEdit = mode === "edit" && !!onChange

  const { t } = useTranslation("mappings")
  const headingId = useId()

  // ── Import / Export ───────────────────────────────────────────────────────
  const fileInputRef = useRef<HTMLInputElement>(null)
  const [importError, setImportError] = useState<string | null>(null)
  const [importConfirm, setImportConfirm] = useState<{ preprocess?: PreprocessOp[]; rules: MappingRule[] } | null>(null)
  const [templatePickerOpen, setTemplatePickerOpen] = useState(false)

  // ── Busca e filtros ───────────────────────────────────────────────────────
  const [search, setSearch] = useState("")
  const [filterRequired, setFilterRequired] = useState(false)
  const [filterValueMap, setFilterValueMap] = useState(false)
  const [filterTypeCast, setFilterTypeCast] = useState(false)
  const [filterIssues, setFilterIssues] = useState(false)
  const [groupByObject, setGroupByObject] = useState(false)

  const clearFilters = useCallback(() => {
    setSearch("")
    setFilterRequired(false)
    setFilterValueMap(false)
    setFilterTypeCast(false)
    setFilterIssues(false)
  }, [])

  // ── Expansão, foco, seleção ───────────────────────────────────────────────
  const [expansionMap, setExpansionMap] = useState<Map<string, boolean>>(new Map())
  const [focusRequests, setFocusRequests] = useState<Map<string, RuleFocusRequest>>(new Map())
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [activeRuleId, setActiveRuleId] = useState<string | null>(null)
  const [undo, setUndo] = useState<UndoState | null>(null)
  const [statusMessage, setStatusMessage] = useState("")
  const [bulkEditOpen, setBulkEditOpen] = useState(false)
  const [bulkDeleteConfirm, setBulkDeleteConfirm] = useState(false)
  const addMenuTriggerRef = useRef<HTMLButtonElement>(null)
  const clearFieldErrors = useClearDraftFieldErrors()

  const rulesRef = useRef(rules)
  rulesRef.current = rules

  const setExpanded = useCallback((id: string, value: boolean) => {
    setExpansionMap((prev) => {
      if ((prev.get(id) ?? false) === value) return prev
      const next = new Map(prev)
      next.set(id, value)
      return next
    })
  }, [])

  const toggleExpansion = useCallback((id: string) => {
    setExpansionMap((prev) => {
      const next = new Map(prev)
      next.set(id, !prev.get(id))
      return next
    })
    setActiveRuleId(id)
  }, [])

  const toggleCallbacksRef = useRef(new Map<string, () => void>())
  const getToggleCallback = useCallback(
    (id: string): (() => void) => {
      let cb = toggleCallbacksRef.current.get(id)
      if (!cb) {
        cb = () => toggleExpansion(id)
        toggleCallbacksRef.current.set(id, cb)
      }
      return cb
    },
    [toggleExpansion],
  )

  const requestFocus = useCallback((id: string, focus: RuleFocusRequest) => {
    setFocusRequests((prev) => {
      const next = new Map(prev)
      next.set(id, focus)
      return next
    })
  }, [])

  const handleFocusRequestHandled = useCallback((id: string) => {
    setFocusRequests((prev) => {
      if (!prev.has(id)) return prev
      const next = new Map(prev)
      next.delete(id)
      return next
    })
  }, [])

  const handleActivate = useCallback((id: string) => {
    setActiveRuleId((prev) => (prev === id ? prev : id))
  }, [])

  const handleSelectChange = useCallback((id: string, value: boolean) => {
    setSelected((prev) => {
      if (prev.has(id) === value) return prev
      const next = new Set(prev)
      if (value) next.add(id)
      else next.delete(id)
      return next
    })
  }, [])

  function collapseAll() {
    setExpansionMap(new Map())
  }

  function expandAll() {
    setExpansionMap(() => {
      const next = new Map<string, boolean>()
      filteredWithIndex.forEach(({ rule }) => next.set(ruleIdOf(rule), true))
      return next
    })
  }

  // ── Regras visíveis (com índice original) ─────────────────────────────────
  const filteredWithIndex = useMemo<Array<{ rule: MappingRule; index: number }>>(() => {
    const q = search.trim().toLowerCase()
    return rules
      .map((rule, index) => ({ rule, index }))
      .filter(({ rule }) => {
        const isArrayBuilder = rule.kind === "array_builder"
        if (q) {
          const inTarget = rule.target.toLowerCase().includes(q)
          const inSource = !isArrayBuilder && rule.source != null ? rule.source.toLowerCase().includes(q) : false
          const inConst =
            !isArrayBuilder && rule.const !== undefined ? JSON.stringify(rule.const).toLowerCase().includes(q) : false
          const inItems = isArrayBuilder
            ? rule.items.some((it) => it.source.toLowerCase().includes(q) || it.name.toLowerCase().includes(q))
            : false
          if (!inTarget && !inSource && !inConst && !inItems) return false
        }
        if (filterRequired && (isArrayBuilder || !rule.required)) return false
        if (filterValueMap && (isArrayBuilder || rule.value_map == null)) return false
        if (filterTypeCast && (isArrayBuilder || rule.type_cast == null)) return false
        if (filterIssues && !ruleHasIssue(rule, issuesByTarget)) return false
        return true
      })
  }, [rules, search, filterRequired, filterValueMap, filterTypeCast, filterIssues, issuesByTarget])

  const visibleIndexes = useMemo(() => filteredWithIndex.map((x) => x.index), [filteredWithIndex])

  const groups = useMemo<Array<{ group: string; items: Array<{ rule: MappingRule; index: number }> }>>(() => {
    if (!groupByObject) return [{ group: "", items: filteredWithIndex }]
    const map = new Map<string, Array<{ rule: MappingRule; index: number }>>()
    for (const item of filteredWithIndex) {
      const g = ocsfGroupOf(item.rule.target)
      if (!map.has(g)) map.set(g, [])
      map.get(g)!.push(item)
    }
    return Array.from(map.entries()).map(([group, items]) => ({ group, items }))
  }, [filteredWithIndex, groupByObject])

  const targetCounts = useMemo(() => {
    const m = new Map<string, number>()
    for (const r of rules) m.set(r.target, (m.get(r.target) ?? 0) + 1)
    return m
  }, [rules])

  // Regras que sumiram (excluídas, import) saem da seleção.
  useEffect(() => {
    setSelected((prev) => {
      if (prev.size === 0) return prev
      const ids = new Set(rules.map(ruleIdOf))
      let changed = false
      const next = new Set<string>()
      prev.forEach((id) => {
        if (ids.has(id)) next.add(id)
        else changed = true
      })
      return changed ? next : prev
    })
  }, [rules])

  // Destaque no envelope: target da regra ativa (aberta/focada).
  const activeTarget = useMemo(() => {
    if (!activeRuleId) return null
    const rule = rules.find((r) => ruleIdOf(r) === activeRuleId)
    return rule && expansionMap.get(activeRuleId) ? rule.target : null
  }, [activeRuleId, rules, expansionMap])
  useEffect(() => {
    onFocusedTargetChange?.(activeTarget)
  }, [activeTarget, onFocusedTargetChange])

  // ── Mutação com Desfazer ──────────────────────────────────────────────────
  const commit = useCallback(
    (next: MappingRule[], undoMessage?: string) => {
      if (!onChange) return
      setUndo(undoMessage ? { rules: rulesRef.current, after: next, message: undoMessage } : null)
      onChange(next)
    },
    [onChange],
  )

  // O rascunho mudou depois da ação (ou o editor saiu de edição): o snapshot
  // não corresponde mais ao que está na tela — o Desfazer some.
  useEffect(() => {
    if (undo && (!isEdit || rules !== undo.after)) setUndo(null)
  }, [rules, undo, isEdit])

  const handleUndo = () => {
    if (!undo || !onChange) return
    setUndo(null)
    if (rulesRef.current !== undo.after) return
    onChange(undo.rules)
    setStatusMessage(t("rulesEditor.undone"))
  }

  const handleChange = useCallback(
    (index: number, updated: MappingRule) => {
      if (!onChange) return
      const current = rulesRef.current
      linkRuleId(current[index], updated)
      const next = [...current]
      next[index] = updated
      onChange(next)
    },
    [onChange],
  )

  /** Remove `indexes` e devolve o id da regra que deve receber o foco. */
  const removeIndexes = useCallback(
    (indexes: number[], message: string) => {
      const current = rulesRef.current
      const drop = new Set(indexes)
      const visible = visibleIndexes
      const lastRemoved = Math.max(...indexes)
      const firstRemoved = Math.min(...indexes)
      const nextVisible = visible.find((i) => i > lastRemoved && !drop.has(i))
      const prevVisible = [...visible].reverse().find((i) => i < firstRemoved && !drop.has(i))
      const focusIdx = nextVisible ?? prevVisible
      // Texto inválido das regras excluídas não pode seguir bloqueando o salvar.
      indexes.forEach((i) => {
        if (current[i]) clearFieldErrors(`${ruleIdOf(current[i])}:`)
      })
      commit(
        current.filter((_, i) => !drop.has(i)),
        message,
      )
      if (focusIdx !== undefined) requestFocus(ruleIdOf(current[focusIdx]), "header")
      else requestAnimationFrame(() => addMenuTriggerRef.current?.focus())
    },
    [commit, requestFocus, visibleIndexes, clearFieldErrors],
  )

  const moveTo = useCallback(
    (fromIndexes: number[], position: "top" | "bottom" | { before: number } | { after: number }) => {
      const current = rulesRef.current
      const moving = new Set(fromIndexes)
      const block = fromIndexes.slice().sort((a, b) => a - b).map((i) => current[i])
      const rest = current.filter((_, i) => !moving.has(i))
      let insertAt: number
      if (position === "top") insertAt = 0
      else if (position === "bottom") insertAt = rest.length
      else {
        const anchorRule = current["before" in position ? position.before : position.after]
        const anchorIdx = rest.indexOf(anchorRule)
        insertAt = "before" in position ? anchorIdx : anchorIdx + 1
      }
      const next = [...rest.slice(0, insertAt), ...block, ...rest.slice(insertAt)]
      commit(next)
      // O foco fica na regra movida (a linha remonta na nova posição).
      requestFocus(ruleIdOf(block[0]), "header")
    },
    [commit, requestFocus],
  )

  const duplicateIndexes = useCallback(
    (indexes: number[]) => {
      const current = rulesRef.current
      const sorted = indexes.slice().sort((a, b) => a - b)
      const copies = new Map<number, MappingRule>()
      sorted.forEach((i) => copies.set(i, cloneRule(current[i])))
      const next: MappingRule[] = []
      current.forEach((r, i) => {
        next.push(r)
        const copy = copies.get(i)
        if (copy) next.push(copy)
      })
      commit(next, t("rulesEditor.duplicated", { count: sorted.length }))
      const first = copies.get(sorted[0])
      if (first && sorted.length === 1) {
        setExpanded(ruleIdOf(first), true)
        requestFocus(ruleIdOf(first), "target")
      }
    },
    [commit, requestFocus, setExpanded, t],
  )

  const handleRowAction = useCallback(
    (index: number, action: RuleAction) => {
      const current = rulesRef.current
      const rule = current[index]
      if (!rule) return
      const pos = visibleIndexes.indexOf(index)
      switch (action) {
        case "moveUp": {
          const prev = pos > 0 ? visibleIndexes[pos - 1] : undefined
          if (prev !== undefined) moveTo([index], { before: prev })
          break
        }
        case "moveDown": {
          const nxt = pos >= 0 && pos < visibleIndexes.length - 1 ? visibleIndexes[pos + 1] : undefined
          if (nxt !== undefined) moveTo([index], { after: nxt })
          break
        }
        case "moveTop":
          if (index > 0) moveTo([index], "top")
          break
        case "moveBottom":
          if (index < current.length - 1) moveTo([index], "bottom")
          break
        case "duplicate":
          duplicateIndexes([index])
          break
        case "delete":
          removeIndexes([index], t("rulesEditor.deleted", { count: 1, target: rule.target || t("ruleRow.newFieldPlaceholder") }))
          break
      }
    },
    [visibleIndexes, moveTo, duplicateIndexes, removeIndexes, t],
  )

  // Motivos de indisponibilidade por combinação (objetos estáveis p/ o memo).
  const disabledCombos = useMemo(() => {
    const combos = new Map<number, Partial<Record<RuleAction, string>>>()
    for (let mask = 0; mask < 16; mask++) {
      const d: Partial<Record<RuleAction, string>> = {}
      if (mask & 1) d.moveUp = t("ruleActions.noVisibleAbove")
      if (mask & 2) d.moveDown = t("ruleActions.noVisibleBelow")
      if (mask & 4) d.moveTop = t("ruleActions.alreadyFirst")
      if (mask & 8) d.moveBottom = t("ruleActions.alreadyLast")
      combos.set(mask, d)
    }
    return combos
  }, [t])

  // ── Seleção em lote ───────────────────────────────────────────────────────
  const selectedIndexes = useMemo(
    () => rules.map((r, i) => (selected.has(ruleIdOf(r)) ? i : -1)).filter((i) => i >= 0),
    [rules, selected],
  )
  const selectedRules = useMemo(() => selectedIndexes.map((i) => rules[i]), [selectedIndexes, rules])
  const visibleSelectedCount = filteredWithIndex.filter(({ rule }) => selected.has(ruleIdOf(rule))).length
  const allVisibleSelected = filteredWithIndex.length > 0 && visibleSelectedCount === filteredWithIndex.length

  function toggleSelectAllVisible() {
    setSelected((prev) => {
      const next = new Set(prev)
      if (allVisibleSelected) filteredWithIndex.forEach(({ rule }) => next.delete(ruleIdOf(rule)))
      else filteredWithIndex.forEach(({ rule }) => next.add(ruleIdOf(rule)))
      return next
    })
  }

  function handleBulkDelete() {
    const n = selectedIndexes.length
    removeIndexes(selectedIndexes, t("rulesEditor.deleted", { count: n, target: "" }))
    setSelected(new Set())
    setBulkDeleteConfirm(false)
  }

  function handleBulkMove(where: "top" | "bottom") {
    moveTo(selectedIndexes, where)
    setStatusMessage(t(where === "top" ? "rulesEditor.bulk.movedTop" : "rulesEditor.bulk.movedBottom", { count: selectedIndexes.length }))
  }

  function handleBulkDuplicate() {
    duplicateIndexes(selectedIndexes)
  }

  function handleBulkEdit(changes: BulkRuleChanges) {
    const sel = new Set(selectedIndexes)
    let changed = 0
    const next = rulesRef.current.map((r, i) => {
      if (!sel.has(i) || r.kind === "array_builder") return r
      changed += 1
      // O `when` da regra foi substituído/removido: o literal inválido do
      // `when` antigo deixa de existir.
      if (changes.when.mode !== "keep") clearFieldErrors(`${ruleIdOf(r)}:when`)
      const updated = applyBulkChanges(r, changes)
      return linkRuleId(r, updated)
    })
    commit(next, t("rulesEditor.bulk.edited", { count: changed }))
    setBulkEditOpen(false)
  }

  // ── Adicionar ─────────────────────────────────────────────────────────────
  const handleAdd = useCallback(
    (rule: MappingRule, focus: RuleFocusRequest = "target") => {
      if (!onChange) return
      const id = ruleIdOf(rule)
      setExpanded(id, true)
      setActiveRuleId(id)
      requestFocus(id, focus)
      onChange([...rulesRef.current, rule])
      // A regra nova não pode nascer escondida pelo filtro.
      clearFilters()
    },
    [onChange, setExpanded, requestFocus, clearFilters],
  )

  // ── "Usar este caminho" (amostra → source) ────────────────────────────────
  const lastPathNonce = useRef<number | null>(null)
  useEffect(() => {
    if (!pathRequest || !onChange || pathRequest.nonce === lastPathNonce.current) return
    lastPathNonce.current = pathRequest.nonce
    const current = rulesRef.current
    const idx = activeRuleId ? current.findIndex((r) => ruleIdOf(r) === activeRuleId) : -1
    const target = idx >= 0 ? current[idx] : null
    if (target && target.kind !== "array_builder" && expansionMap.get(activeRuleId!)) {
      const scalar = target as ScalarMappingRule
      const updated: ScalarMappingRule = { ...scalar, source: pathRequest.path }
      delete updated.const
      handleChange(idx, updated)
      requestFocus(ruleIdOf(target), "source")
      setStatusMessage(t("rulesEditor.pathApplied", { path: pathRequest.path, target: scalar.target || t("ruleRow.newFieldPlaceholder") }))
    } else {
      handleAdd(newRule(pathRequest.path), "target")
      setStatusMessage(t("rulesEditor.pathNewRule", { path: pathRequest.path }))
    }
  }, [pathRequest, onChange, activeRuleId, expansionMap, handleChange, handleAdd, requestFocus, t])

  // ── Revelar regra (prefill do Drift) ──────────────────────────────────────
  const lastRevealNonce = useRef<number | null>(null)
  useEffect(() => {
    if (!revealRequest || revealRequest.nonce === lastRevealNonce.current) return
    const current = rulesRef.current
    const rule = revealRequest.ruleId
      ? current.find((r) => ruleIdOf(r) === revealRequest.ruleId)
      : current.find((r) => r.target === revealRequest.target)
    if (!rule) return
    lastRevealNonce.current = revealRequest.nonce
    const id = ruleIdOf(rule)
    clearFilters()
    setExpanded(id, true)
    setActiveRuleId(id)
    requestFocus(id, revealRequest.focus ?? "source")
  }, [revealRequest, rules, clearFilters, setExpanded, requestFocus])

  // ── Menu "Adicionar regra" ────────────────────────────────────────────────
  const [addMenuOpen, setAddMenuOpen] = useState(false)
  const addMenuRef = useRef<HTMLDivElement>(null)
  const addMenuListRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!addMenuOpen) return
    function handleClickOutside(e: MouseEvent) {
      if (addMenuRef.current && !addMenuRef.current.contains(e.target as Node)) setAddMenuOpen(false)
    }
    document.addEventListener("mousedown", handleClickOutside)
    return () => document.removeEventListener("mousedown", handleClickOutside)
  }, [addMenuOpen])

  const getMenuItems = useCallback(
    (): HTMLElement[] =>
      Array.from(addMenuListRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([disabled])') ?? []),
    [],
  )
  const focusMenuItemAt = useCallback(
    (index: number) => {
      const items = getMenuItems()
      if (items.length === 0) return
      items[(index + items.length) % items.length]?.focus()
    },
    [getMenuItems],
  )
  useEffect(() => {
    if (!addMenuOpen) return
    const raf = requestAnimationFrame(() => focusMenuItemAt(0))
    return () => cancelAnimationFrame(raf)
  }, [addMenuOpen, focusMenuItemAt])

  function handleMenuKeyDown(e: React.KeyboardEvent<HTMLDivElement>) {
    const items = getMenuItems()
    if (items.length === 0) return
    const currentIndex = items.findIndex((el) => el === document.activeElement)
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault()
        focusMenuItemAt((currentIndex < 0 ? -1 : currentIndex) + 1)
        break
      case "ArrowUp":
        e.preventDefault()
        focusMenuItemAt((currentIndex < 0 ? items.length : currentIndex) - 1)
        break
      case "Home":
        e.preventDefault()
        focusMenuItemAt(0)
        break
      case "End":
        e.preventDefault()
        focusMenuItemAt(items.length - 1)
        break
      case "Escape":
        e.preventDefault()
        setAddMenuOpen(false)
        addMenuTriggerRef.current?.focus()
        break
      case "Tab":
        setAddMenuOpen(false)
        break
    }
  }

  function handleTemplatePick(template: OcsfTemplate) {
    if (!onChange) return
    commit(template.rules.map(cloneRule), t("rulesEditor.templateLoaded"))
    setTemplatePickerOpen(false)
    setExpansionMap(new Map())
  }

  // ── Export / Import ───────────────────────────────────────────────────────
  function handleExport() {
    const exported = buildMappingExport(rules, { vendor, event_type: eventType }, preprocess)
    const blob = new Blob([JSON.stringify(exported, null, 2)], { type: "application/json" })
    const url = URL.createObjectURL(blob)
    const a = document.createElement("a")
    a.href = url
    a.download = buildExportFilename(vendor, eventType)
    a.click()
    URL.revokeObjectURL(url)
  }

  function handleImportClick() {
    setImportError(null)
    fileInputRef.current?.click()
  }

  function handleFileChange(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0]
    if (!file) return
    e.target.value = ""
    const reader = new FileReader()
    reader.onload = (ev) => {
      const text = ev.target?.result
      if (typeof text !== "string") return
      try {
        const parsed = parseMappingExport(text)
        setImportError(null)
        setImportConfirm({ preprocess: parsed.preprocess, rules: parsed.rules })
      } catch (err) {
        setImportError(err instanceof MappingImportError ? err.message : t("rulesEditor.importFileError"))
      }
    }
    reader.readAsText(file)
  }

  function handleImportConfirm() {
    if (!importConfirm) return
    if (onImportPayload) onImportPayload({ preprocess: importConfirm.preprocess, rules: importConfirm.rules })
    else if (onChange) onChange(importConfirm.rules)
    setImportConfirm(null)
    collapseAll()
  }

  const filteredCount = filteredWithIndex.length
  const hasFilter = search.trim() !== "" || filterRequired || filterValueMap || filterTypeCast || filterIssues
  const issueCount = useMemo(() => rules.filter((r) => ruleHasIssue(r, issuesByTarget)).length, [rules, issuesByTarget])

  return (
    <section
      aria-labelledby={headingId}
      data-testid="rules-editor"
      className={cn("flex min-h-0 flex-col gap-3 rounded-lg border border-border bg-surface p-4", className)}
    >
      {/* ── Cabeçalho ──────────────────────────────────────────────────── */}
      <div className="flex flex-wrap items-center gap-2">
        <h2 id={headingId} className="flex-1 text-sm font-semibold text-text">
          {t("rulesEditor.heading")}
        </h2>
        {!hasFilter && (
          <Badge variant="default" size="sm">
            {t("rulesEditor.total", { count: rules.length })}
          </Badge>
        )}
        {rules.length > 0 && (
          <Button
            variant="outline"
            size="xs"
            onClick={handleExport}
            type="button"
            leftIcon={<DownloadIcon size={12} aria-hidden="true" />}
            data-testid="export-rules-button"
            aria-label={t("rulesEditor.exportAriaLabel")}
          >
            {t("common:actions.export")}
          </Button>
        )}
        {isEdit && (
          <>
            <Button
              variant="outline"
              size="xs"
              onClick={handleImportClick}
              type="button"
              leftIcon={<UploadIcon size={12} aria-hidden="true" />}
              data-testid="import-rules-button"
              aria-label={t("rulesEditor.importAriaLabel")}
            >
              {t("rulesEditor.import")}
            </Button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,application/json"
              onChange={handleFileChange}
              className="sr-only"
              aria-hidden="true"
              tabIndex={-1}
            />
          </>
        )}
      </div>

      {importError && (
        <Notice variant="danger" announce="action" data-testid="import-error" onDismiss={() => setImportError(null)}>
          <strong>{t("rulesEditor.importErrorPrefix")}</strong> {importError}
        </Notice>
      )}

      <ConfirmDialog
        open={!!importConfirm}
        title={t("rulesEditor.importConfirm.title")}
        description={
          importConfirm && (
            <>
              {t("rulesEditor.importConfirm.replaceCurrent", { count: rules.length })}{" "}
              {t("rulesEditor.importConfirm.withImported", { count: importConfirm.rules.length })}
            </>
          )
        }
        confirmLabel={t("rulesEditor.importConfirm.confirm")}
        confirmVariant="danger"
        onConfirm={handleImportConfirm}
        onClose={() => {
          setImportConfirm(null)
          setImportError(null)
        }}
        data-testid="import-confirm"
      />

      {/* ── Busca e filtros ────────────────────────────────────────────── */}
      <div className="flex flex-wrap items-center gap-2" role="group" aria-label={t("rulesEditor.filterControlsAriaLabel")}>
        <div className="min-w-[180px] flex-1">
          <Input
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t("rulesEditor.searchPlaceholder")}
            leftIcon={<SearchIcon size={14} />}
            aria-label={t("rulesEditor.searchAriaLabel")}
            data-testid="rules-search"
          />
        </div>
        <ChipButton active={filterRequired} onClick={() => setFilterRequired((p) => !p)} data-testid="filter-required">
          {t("rulesEditor.filters.required")}
        </ChipButton>
        <ChipButton active={filterValueMap} onClick={() => setFilterValueMap((p) => !p)} data-testid="filter-value-map">
          value_map
        </ChipButton>
        <ChipButton active={filterTypeCast} onClick={() => setFilterTypeCast((p) => !p)} data-testid="filter-type-cast">
          type_cast
        </ChipButton>
        {(issueCount > 0 || filterIssues) && (
          <ChipButton active={filterIssues} onClick={() => setFilterIssues((p) => !p)} data-testid="filter-issues">
            {t("rulesEditor.filters.withIssues", { count: issueCount })}
          </ChipButton>
        )}
        <ChipButton active={groupByObject} onClick={() => setGroupByObject((p) => !p)} data-testid="toggle-group">
          <ChevronsUpDownIcon size={12} aria-hidden="true" />
          {t("rulesEditor.filters.groupByObject")}
        </ChipButton>
        {isEdit && (
          <Button
            variant="outline"
            size="xs"
            onClick={expandAll}
            type="button"
            data-testid="expand-all"
            aria-label={t("rulesEditor.expandAllAriaLabel")}
          >
            {t("rulesEditor.expandAll")}
          </Button>
        )}
        <Button
          variant="outline"
          size="xs"
          onClick={collapseAll}
          type="button"
          data-testid="collapse-all"
          aria-label={t("rulesEditor.collapseAllAriaLabel")}
        >
          {t("rulesEditor.collapseAll")}
        </Button>
      </div>

      {hasFilter && (
        <p className="text-xs text-text-secondary" data-testid="rules-counter" aria-live="polite">
          {filteredCount < rules.length
            ? t("rulesEditor.showingCount", { filtered: filteredCount, total: rules.length, count: rules.length })
            : t("rulesEditor.total", { count: rules.length })}
        </p>
      )}

      {/* Status das ações (anúncio para leitor de tela). */}
      <p className="sr-only" aria-live="polite" data-testid="rules-status">
        {statusMessage}
      </p>

      {undo && isEdit && (
        <Notice
          variant="info"
          announce="action"
          data-testid="rules-undo"
          onDismiss={() => setUndo(null)}
          action={
            <Button variant="outline" size="xs" type="button" onClick={handleUndo} data-testid="rules-undo-button">
              {t("rulesEditor.undo")}
            </Button>
          }
        >
          {undo.message}
        </Notice>
      )}

      {/* ── Seleção e ações em lote ────────────────────────────────────── */}
      {isEdit && rules.length > 0 && filteredCount > 0 && (
        <div className="flex items-center gap-2 text-xs text-text-secondary">
          <label className="flex min-h-[1.5rem] cursor-pointer items-center gap-2">
            <input
              type="checkbox"
              checked={allVisibleSelected}
              ref={(el) => {
                if (el) el.indeterminate = visibleSelectedCount > 0 && !allVisibleSelected
              }}
              onChange={toggleSelectAllVisible}
              className="h-4 w-4 rounded border-border text-primary-600"
              data-testid="rules-select-all"
            />
            {hasFilter
              ? t("rulesEditor.bulk.selectFiltered", { count: filteredCount })
              : t("rulesEditor.bulk.selectAll", { count: filteredCount })}
          </label>
        </div>
      )}

      {isEdit && (
        <BulkActionBar
          count={selectedIndexes.length}
          onClear={() => setSelected(new Set())}
          selectionLabel={t("rulesEditor.bulk.selected", { count: selectedIndexes.length })}
          outOfScopeCount={selectedIndexes.length - visibleSelectedCount}
          actions={[
            {
              key: "edit",
              label: t("rulesEditor.bulk.edit"),
              onClick: () => setBulkEditOpen(true),
              disabled: selectedRules.every((r) => r.kind === "array_builder"),
              disabledReason: t("rulesEditor.bulk.onlyArrayBuilders"),
              "data-testid": "bulk-rules-edit",
            },
            { key: "top", label: t("rulesEditor.bulk.moveTop"), onClick: () => handleBulkMove("top"), "data-testid": "bulk-rules-top" },
            { key: "bottom", label: t("rulesEditor.bulk.moveBottom"), onClick: () => handleBulkMove("bottom"), "data-testid": "bulk-rules-bottom" },
            { key: "duplicate", label: t("rulesEditor.bulk.duplicate"), onClick: handleBulkDuplicate, "data-testid": "bulk-rules-duplicate" },
            {
              key: "delete",
              label: t("rulesEditor.bulk.delete"),
              variant: "danger",
              onClick: () => setBulkDeleteConfirm(true),
              "data-testid": "bulk-rules-delete",
            },
          ]}
        />
      )}

      <ConfirmDialog
        open={bulkDeleteConfirm}
        title={t("rulesEditor.bulk.deleteConfirmTitle", { count: selectedIndexes.length })}
        description={t("rulesEditor.bulk.deleteConfirmDescription", { count: selectedIndexes.length })}
        confirmLabel={t("rulesEditor.bulk.delete")}
        confirmVariant="danger"
        onConfirm={handleBulkDelete}
        onClose={() => setBulkDeleteConfirm(false)}
        data-testid="bulk-delete-confirm"
      />

      {isEdit && (
        <BulkRuleEditModal
          open={bulkEditOpen}
          rules={selectedRules}
          onApply={handleBulkEdit}
          onClose={() => setBulkEditOpen(false)}
          jmespathSuggestions={jmespathSuggestions}
        />
      )}

      {/* ── Lista de regras ────────────────────────────────────────────── */}
      {rules.length === 0 ? (
        isEdit ? (
          <div className="py-4 text-center text-sm text-text-secondary">{t("rulesEditor.emptyEditHint")}</div>
        ) : (
          <EmptyState title={t("rulesEditor.emptyView.title")} description={t("rulesEditor.emptyView.description")} />
        )
      ) : filteredCount === 0 ? (
        <div className="flex flex-col items-center gap-2 py-6" data-testid="no-results">
          <p className="text-sm text-text-secondary">{t("rulesEditor.noFilterResults")}</p>
          <Button variant="outline" size="xs" type="button" onClick={clearFilters} data-testid="clear-filters">
            {t("rulesEditor.clearFilters")}
          </Button>
        </div>
      ) : (
        <div className="flex flex-col gap-2 overflow-auto" data-testid="rules-list">
          {groups.map(({ group, items }) =>
            groupByObject ? (
              <details key={group || "__root"} open className="group">
                <summary className="flex cursor-pointer list-none select-none items-center gap-2 py-1 text-xs font-semibold tracking-wide text-text-secondary focus-ring">
                  <ChevronDownIcon size={12} className="-rotate-90 transition-transform group-open:rotate-0" aria-hidden="true" />
                  <span className="font-mono">{group || t("rulesEditor.rootGroup")}</span>
                  <Badge variant="default" size="sm">
                    {items.length}
                  </Badge>
                </summary>
                <div className="mt-1 flex flex-col gap-2">{items.map(({ rule, index }) => renderRow(rule, index))}</div>
              </details>
            ) : (
              items.map(({ rule, index }) => renderRow(rule, index))
            ),
          )}
        </div>
      )}

      {isEdit && (
        <div ref={addMenuRef} className="relative mt-2 self-start">
          <Button
            ref={addMenuTriggerRef}
            variant="outline"
            size="sm"
            onClick={() => setAddMenuOpen((prev) => !prev)}
            onKeyDown={(e) => {
              if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !addMenuOpen) {
                e.preventDefault()
                setAddMenuOpen(true)
              } else if (e.key === "Escape" && addMenuOpen) {
                e.preventDefault()
                setAddMenuOpen(false)
              }
            }}
            type="button"
            aria-haspopup="menu"
            aria-expanded={addMenuOpen}
            data-testid="add-rule-button"
            rightIcon={<ChevronDownIcon size={12} className={cn("transition-transform", addMenuOpen && "rotate-180")} aria-hidden="true" />}
          >
            {t("rulesEditor.addRule")}
          </Button>

          {addMenuOpen && (
            // eslint-disable-next-line jsx-a11y/interactive-supports-focus
            <div
              ref={addMenuListRef}
              role="menu"
              aria-label={t("rulesEditor.addMenuAriaLabel")}
              onKeyDown={handleMenuKeyDown}
              className="absolute left-0 top-full z-dropdown mt-1 min-w-[220px] rounded-md border border-border bg-surface py-1 shadow-md"
              data-testid="add-rule-menu"
            >
              <button
                type="button"
                role="menuitem"
                tabIndex={-1}
                onClick={() => {
                  setAddMenuOpen(false)
                  handleAdd(newRule())
                }}
                data-testid="add-scalar-rule"
                className="w-full px-3 py-2 text-left text-sm text-text hover:bg-surface-tertiary focus:bg-surface-tertiary focus-ring"
              >
                <span className="font-medium">{t("rulesEditor.addMenu.scalarRule")}</span>
                <span className="mt-0.5 block text-xs text-text-tertiary">{t("rulesEditor.addMenu.scalarRuleHint")}</span>
              </button>
              <button
                type="button"
                role="menuitem"
                tabIndex={-1}
                onClick={() => {
                  setAddMenuOpen(false)
                  handleAdd(newArrayBuilderRule(), "header")
                }}
                data-testid="add-array-builder-rule"
                className="w-full px-3 py-2 text-left text-sm text-text hover:bg-surface-tertiary focus:bg-surface-tertiary focus-ring"
              >
                <span className="font-medium">
                  {t("rulesEditor.addMenu.arrayBuilder")} <span className="text-success-700">({t("rulesEditor.addMenu.observables")})</span>
                </span>
                <span className="mt-0.5 block text-xs text-text-tertiary">{t("rulesEditor.addMenu.arrayBuilderHint")}</span>
              </button>
              <div className="my-1 border-t border-border" role="separator" />
              <button
                type="button"
                role="menuitem"
                tabIndex={-1}
                onClick={() => {
                  setAddMenuOpen(false)
                  setTemplatePickerOpen(true)
                }}
                data-testid="load-ocsf-template"
                className="flex w-full items-start gap-2 px-3 py-2 text-left text-sm text-text hover:bg-surface-tertiary focus:bg-surface-tertiary focus-ring"
              >
                <LayoutTemplateIcon size={14} className="mt-0.5 shrink-0 text-primary-600" aria-hidden="true" />
                <span>
                  <span className="font-medium">{t("rulesEditor.addMenu.loadTemplate")}</span>
                  <span className="mt-0.5 block text-xs text-text-tertiary">{t("rulesEditor.addMenu.loadTemplateHint")}</span>
                </span>
              </button>
            </div>
          )}
        </div>
      )}

      {isEdit && (
        <TemplatePicker
          open={templatePickerOpen}
          onClose={() => setTemplatePickerOpen(false)}
          onPick={handleTemplatePick}
          existingRulesCount={rules.length}
        />
      )}
    </section>
  )

  // ── renderRow ──────────────────────────────────────────────────────────────

  function renderRow(rule: MappingRule, index: number) {
    const id = ruleIdOf(rule)
    const expanded = expansionMap.get(id) ?? false
    const sameTargetCount = (targetCounts.get(rule.target) ?? 1) - 1
    const issue = issuesByTarget[rule.target]

    if (isEdit) {
      const pos = visibleIndexes.indexOf(index)
      const mask =
        (pos <= 0 ? 1 : 0) |
        (pos === visibleIndexes.length - 1 ? 2 : 0) |
        (index === 0 ? 4 : 0) |
        (index === rules.length - 1 ? 8 : 0)
      return (
        <RuleRow
          key={id}
          rule={rule}
          index={index}
          position={index + 1}
          mode="edit"
          onChange={handleChange}
          onAction={handleRowAction}
          disabledActions={disabledCombos.get(mask)}
          expanded={expanded}
          onToggleExpand={getToggleCallback(id)}
          jmespathSuggestions={jmespathSuggestions}
          targetSuggestions={targetSuggestions}
          issue={issue}
          simulationOutput={expanded ? simulationOutput : undefined}
          sameTargetCount={sameTargetCount}
          selected={selected.has(id)}
          onSelectChange={handleSelectChange}
          focusRequest={focusRequests.get(id) ?? null}
          onFocusRequestHandled={handleFocusRequestHandled}
          onActivate={handleActivate}
        />
      )
    }

    return (
      <RuleRow
        key={id}
        rule={rule}
        position={index + 1}
        mode="view"
        expanded={expanded}
        onToggleExpand={getToggleCallback(id)}
        issue={issue}
        simulationOutput={expanded ? simulationOutput : undefined}
        sameTargetCount={sameTargetCount}
      />
    )
  }
}

export default RulesEditor
