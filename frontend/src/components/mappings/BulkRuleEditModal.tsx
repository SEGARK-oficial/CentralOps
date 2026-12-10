/**
 * BulkRuleEditModal — "Editar N regras" do lote dentro do editor.
 *
 * Aplica ou remove uma condição `when` comum e define `required`,
 * `type_cast` e "valor padrão intencional" em N regras de uma vez. Tudo é
 * estado local do rascunho (só persiste em "Salvar nova versão") e tem
 * "Desfazer" depois. Campos escalares não existem em array_builder: essas
 * regras são ignoradas e a contagem aparece antes de aplicar.
 */

import type React from "react"
import { useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { Modal } from "@/components/ui/Modal/Modal"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { WhenPredicateBuilder } from "@/components/mappings/WhenPredicateBuilder"
import {
  DraftFieldErrorsContext,
  createDraftFieldErrorsStore,
  useDraftFieldErrors,
} from "@/components/mappings/draftFieldErrors"
import { useTypeCasts } from "@/hooks/useTypeCasts"
import type { MappingPredicate, MappingRule, ScalarMappingRule } from "@/types"

export type TriState = "keep" | "true" | "false"

export interface BulkRuleChanges {
  when: { mode: "keep" | "set" | "remove"; value?: MappingPredicate }
  required: TriState
  /** "keep" | "" (nenhum) | nome do cast. */
  typeCast: string
  expectedAlwaysDefault: TriState
}

const KEEP = "keep"

export function hasBulkChanges(c: BulkRuleChanges): boolean {
  return c.when.mode !== "keep" || c.required !== "keep" || c.typeCast !== KEEP || c.expectedAlwaysDefault !== "keep"
}

function predicateIsComplete(pred: MappingPredicate | undefined): boolean {
  if (!pred) return false
  if ("exists" in pred) return pred.exists.trim() !== ""
  if ("equals" in pred) return pred.equals.source.trim() !== ""
  if ("in" in pred) return pred.in.source.trim() !== ""
  if ("not" in pred) return predicateIsComplete(pred.not)
  return false
}

/** Aplica as mudanças a uma regra escalar (array_builder volta intacta). */
export function applyBulkChanges(rule: MappingRule, c: BulkRuleChanges): MappingRule {
  if (rule.kind === "array_builder") return rule
  const next: ScalarMappingRule = { ...rule }
  if (c.when.mode === "set" && c.when.value) next.when = JSON.parse(JSON.stringify(c.when.value)) as MappingPredicate
  if (c.when.mode === "remove") delete next.when
  if (c.required !== "keep") next.required = c.required === "true"
  if (c.typeCast !== KEEP) next.type_cast = c.typeCast === "" ? null : c.typeCast
  if (c.expectedAlwaysDefault !== "keep") next.expected_always_default = c.expectedAlwaysDefault === "true"
  return next
}

export interface BulkRuleEditModalProps {
  open: boolean
  rules: MappingRule[]
  onApply: (changes: BulkRuleChanges) => void
  onClose: () => void
  jmespathSuggestions?: string[]
}

const INITIAL: BulkRuleChanges = { when: { mode: "keep" }, required: "keep", typeCast: KEEP, expectedAlwaysDefault: "keep" }

const BULK_ERROR_PREFIX = "bulk-edit:"

export const BulkRuleEditModal: React.FC<BulkRuleEditModalProps> = ({ open, rules, onApply, onClose, jmespathSuggestions }) => {
  const { t } = useTranslation("mappings")
  const [changes, setChanges] = useState<BulkRuleChanges>(INITIAL)
  const { data: typeCasts } = useTypeCasts()

  // Store PRÓPRIO do modal: o literal inválido do `when` em lote bloqueia o
  // "Aplicar" (antes gravava `value: ""` nas N regras) e nunca vaza para o
  // store do rascunho, onde ficaria órfão depois de fechar.
  const [errorStore] = useState(createDraftFieldErrorsStore)
  const fieldErrors = useDraftFieldErrors(errorStore)
  const hasLiteralErrors = changes.when.mode === "set" && [...fieldErrors.keys()].some((k) => k.startsWith(BULK_ERROR_PREFIX))

  useEffect(() => {
    if (open) setChanges(INITIAL)
    errorStore.clear()
  }, [open, errorStore])

  const handleClose = () => {
    errorStore.clear()
    onClose()
  }

  const handleApply = () => {
    if (hasLiteralErrors) return
    onApply(changes)
    errorStore.clear()
  }

  const scalarCount = rules.filter((r) => r.kind !== "array_builder").length
  const arrayCount = rules.length - scalarCount
  const withWhenCount = rules.filter((r) => r.kind !== "array_builder" && r.when != null).length

  const triOptions = useMemo(
    () => [
      { value: "keep", label: t("bulkEdit.keep") },
      { value: "true", label: t("bulkEdit.yes") },
      { value: "false", label: t("bulkEdit.no") },
    ],
    [t],
  )
  const castOptions = useMemo(
    () => [
      { value: KEEP, label: t("bulkEdit.keep") },
      { value: "", label: t("ruleRow.typeCastNone") },
      ...(typeCasts ?? []).map((c) => ({ value: c.name, label: c.name })),
    ],
    [typeCasts, t],
  )

  const whenInvalid = changes.when.mode === "set" && !predicateIsComplete(changes.when.value)
  const canApply = scalarCount > 0 && hasBulkChanges(changes) && !whenInvalid && !hasLiteralErrors

  return (
    <DraftFieldErrorsContext.Provider value={errorStore}>
    <Modal open={open} onClose={handleClose} title={t("bulkEdit.title", { count: rules.length })} size="lg">
      <div className="flex flex-col gap-5" data-testid="bulk-edit-modal">
        {arrayCount > 0 && (
          <Notice variant="info">{t("bulkEdit.arrayBuilderSkipped", { count: arrayCount })}</Notice>
        )}

        <section className="flex flex-col gap-2">
          <h3 className="text-sm font-semibold text-text">{t("bulkEdit.whenHeading")}</h3>
          <div className="w-64">
            <Select
              options={[
                { value: "keep", label: t("bulkEdit.keep") },
                { value: "set", label: t("bulkEdit.whenSet") },
                { value: "remove", label: t("bulkEdit.whenRemove") },
              ]}
              value={changes.when.mode}
              onValueChange={(v) => {
                // Sair de "definir" tira o construtor da tela: o erro dele vai junto.
                if (v !== "set") errorStore.clearPrefix(BULK_ERROR_PREFIX)
                setChanges((c) => ({
                  ...c,
                  when: { mode: v as BulkRuleChanges["when"]["mode"], value: v === "set" ? c.when.value ?? { exists: "" } : undefined },
                }))
              }}
              aria-label={t("bulkEdit.whenHeading")}
              data-testid="bulk-edit-when-mode"
            />
          </div>
          {changes.when.mode === "set" && (
            <WhenPredicateBuilder
              value={changes.when.value ?? { exists: "" }}
              onChange={(next) => setChanges((c) => ({ ...c, when: next ? { mode: "set", value: next } : { mode: "keep" } }))}
              jmespathSuggestions={jmespathSuggestions}
              errorKeyPrefix="bulk-edit:when"
            />
          )}
          {changes.when.mode === "set" && withWhenCount > 0 && (
            <Notice variant="warning" data-testid="bulk-edit-when-overwrite">
              {t("bulkEdit.whenOverwrite", { count: withWhenCount })}
            </Notice>
          )}
        </section>

        <section className="grid grid-cols-1 gap-4 md:grid-cols-3">
          <Select
            label={t("common:states.required")}
            options={triOptions}
            value={changes.required}
            onValueChange={(v) => setChanges((c) => ({ ...c, required: v as TriState }))}
            data-testid="bulk-edit-required"
          />
          <Select
            label="type_cast"
            options={castOptions}
            value={changes.typeCast}
            onValueChange={(v) => setChanges((c) => ({ ...c, typeCast: String(v) }))}
            data-testid="bulk-edit-type-cast"
          />
          <Select
            label={t("bulkEdit.intentionalDefault")}
            options={triOptions}
            value={changes.expectedAlwaysDefault}
            onValueChange={(v) => setChanges((c) => ({ ...c, expectedAlwaysDefault: v as TriState }))}
            data-testid="bulk-edit-ead"
          />
        </section>

        <p className="text-xs text-text-secondary">{t("bulkEdit.draftOnly")}</p>

        <div className="flex justify-end gap-3 border-t border-border pt-4">
          <Button variant="outline" type="button" onClick={handleClose}>
            {t("common:actions.cancel")}
          </Button>
          <Button
            variant="primary"
            type="button"
            disabled={!canApply}
            onClick={handleApply}
            data-testid="bulk-edit-apply"
          >
            {t("bulkEdit.apply", { count: scalarCount })}
          </Button>
        </div>
      </div>
    </Modal>
    </DraftFieldErrorsContext.Provider>
  )
}

export default BulkRuleEditModal
