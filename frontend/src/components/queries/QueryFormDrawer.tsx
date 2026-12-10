"use client"

import type React from "react"
import { useEffect, useId, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import type { TFunction } from "i18next"
import { SaveIcon, XIcon } from "lucide-react"
import * as api from "@/services/api"
import { Button } from "@/components/ui/Button/Button"
import { Drawer } from "@/components/ui/Drawer/Drawer"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import Select from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { useForm } from "@/hooks/useForm"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import type {
  Client,
  CreateQueryRequest,
  Query,
  QueryCapabilityRead,
  QueryDialect,
  QueryFindingShape,
  QuerySpecKind,
  UpdateQueryRequest,
} from "@/types"
import {
  DEFAULT_QUERY_FINDING_SHAPE,
  DEFAULT_QUERY_SEVERITY,
  getQueryFindingShapeHelp,
  getQueryFindingShapeOptions,
  getQuerySeverityOptions,
} from "./queryOptions"

export type QueryFormMode = "create" | "edit"

export interface QueryFormValues {
  title: string
  description: string
  statement: string
  client_ids: number[]
  /** "" = sem dialeto específico (envia `null` na edição). */
  dialect: QueryDialect | ""
  /** "" = passthrough, o padrão (envia `null` na edição). */
  spec_kind: QuerySpecKind | ""
  severity_id: number
  finding_shape: QueryFindingShape
}

export interface QueryFormDrawerProps {
  open: boolean
  mode: QueryFormMode
  /**
   * Edição: a query alvo. Criação: opcional, pré-preenche (ação "Duplicar").
   */
  query?: Query | null
  clients: Client[]
  onClose: () => void
  /**
   * Criação recebe `CreateQueryRequest`; edição recebe SÓ os campos alterados
   * (`UpdateQueryRequest`), com `null` para limpar descrição, dialeto e spec
   * kind. Rejeitar mostra o erro DENTRO do formulário (uma vez) e mantém os
   * valores.
   */
  onSubmit: (payload: CreateQueryRequest | UpdateQueryRequest) => Promise<void>
}

const EMPTY_VALUES: QueryFormValues = {
  title: "",
  description: "",
  statement: "",
  client_ids: [],
  dialect: "",
  spec_kind: "",
  severity_id: DEFAULT_QUERY_SEVERITY,
  finding_shape: DEFAULT_QUERY_FINDING_SHAPE,
}

export function queryToFormValues(query: Query | null | undefined, opts: { copyTitle?: string } = {}): QueryFormValues {
  if (!query) return EMPTY_VALUES
  return {
    title: opts.copyTitle ?? query.title,
    description: query.description ?? "",
    statement: query.statement,
    client_ids: query.client_ids ?? [],
    dialect: query.dialect ?? "",
    // passthrough explícito e ausente são o mesmo comportamento: uma opção só.
    spec_kind: query.spec_kind === "sigma" ? "sigma" : "",
    severity_id: query.severity_id ?? DEFAULT_QUERY_SEVERITY,
    finding_shape: query.finding_shape ?? DEFAULT_QUERY_FINDING_SHAPE,
  }
}

const sameIds = (a: number[], b: number[]) => a.length === b.length && [...a].sort().join(",") === [...b].sort().join(",")

/**
 * Diferença entre o estado inicial e o atual, no formato do PUT. Ausente = não
 * muda; `null` = limpa. É o que corrige "Sigma volta a passthrough não grava":
 * antes a opção vazia virava `undefined`, o JSON omitia a chave e o servidor
 * mantinha Sigma enquanto a tela confirmava sucesso.
 */
export function buildQueryUpdatePayload(initial: QueryFormValues, current: QueryFormValues): UpdateQueryRequest {
  const payload: UpdateQueryRequest = {}
  if (current.title.trim() !== initial.title.trim()) payload.title = current.title.trim()
  if (current.statement !== initial.statement) payload.statement = current.statement
  if (current.description.trim() !== initial.description.trim()) payload.description = current.description.trim() || null
  if (current.dialect !== initial.dialect) payload.dialect = current.dialect || null
  if (current.spec_kind !== initial.spec_kind) payload.spec_kind = current.spec_kind || null
  if (current.severity_id !== initial.severity_id) payload.severity_id = current.severity_id
  if (current.finding_shape !== initial.finding_shape) payload.finding_shape = current.finding_shape
  if (!sameIds(current.client_ids, initial.client_ids)) payload.client_ids = current.client_ids
  return payload
}

function buildCreatePayload(values: QueryFormValues): CreateQueryRequest {
  return {
    title: values.title.trim(),
    description: values.description.trim() || undefined,
    statement: values.statement,
    table: "xdr_index",
    client_ids: values.client_ids,
    dialect: values.dialect || undefined,
    spec_kind: values.spec_kind || undefined,
    severity_id: values.severity_id,
    finding_shape: values.finding_shape,
  }
}

function isDirty(initial: QueryFormValues, current: QueryFormValues): boolean {
  return Object.keys(buildQueryUpdatePayload(initial, current)).length > 0
}

const validate = (t: TFunction, values: QueryFormValues) => {
  const errors: Partial<Record<keyof QueryFormValues, string>> = {}
  if (!values.title.trim()) errors.title = t("queries:validation.titleRequired")
  else if (values.title.trim().length < 3) errors.title = t("queries:validation.titleMinLength")
  if (!values.statement.trim()) errors.statement = t("queries:validation.statementRequired")
  return errors
}

export const QueryFormDrawer: React.FC<QueryFormDrawerProps> = ({ open, mode, query, clients, onClose, onSubmit }) => {
  const { t } = useTranslation("queries")
  const titleId = useId()
  const isEdit = mode === "edit"

  const initialValues = useMemo(
    () =>
      queryToFormValues(query, {
        copyTitle: !isEdit && query ? t("queries:form.copyTitle", { title: query.title }) : undefined,
      }),
    [query, isEdit, t],
  )

  const form = useForm<QueryFormValues>({
    initialValues,
    validate: (v) => validate(t, v),
    onSubmit: async (values) => {
      if (isEdit) {
        const payload = buildQueryUpdatePayload(initialValues, values)
        if (Object.keys(payload).length > 0) await onSubmit(payload)
        else onClose()
        return
      }
      await onSubmit(buildCreatePayload(values))
    },
  })
  const { values, errors, touched, handleChange, handleBlur, handleSubmit, setFieldValue, resetForm, isSubmitting, submitError, registerField } = form

  // Reabre/troca de alvo → volta ao estado inicial daquele alvo. `resetForm`
  // lê `initialValuesRef`, atualizado num efeito do próprio useForm; o
  // `setFieldValue` explícito garante o alvo certo já neste ciclo.
  useEffect(() => {
    if (!open) return
    resetForm()
    for (const [key, value] of Object.entries(initialValues) as [keyof QueryFormValues, QueryFormValues[keyof QueryFormValues]][]) {
      setFieldValue(key, value)
    }
  }, [open, initialValues, resetForm, setFieldValue])

  const dirty = open && isDirty(initialValues, values)
  const guard = useUnsavedChangesGuard({ when: dirty })
  const requestClose = () => {
    if (isSubmitting) return
    guard.requestDiscard(onClose)
  }

  const [capabilities, setCapabilities] = useState<QueryCapabilityRead[] | null>(null)
  const [capabilitiesFailed, setCapabilitiesFailed] = useState(false)
  useEffect(() => {
    if (!open || capabilities) return
    let cancelled = false
    api
      .listQueryCapabilities()
      .then((data) => {
        if (!cancelled) setCapabilities(data)
      })
      .catch(() => {
        if (!cancelled) setCapabilitiesFailed(true)
      })
    return () => {
      cancelled = true
    }
  }, [open, capabilities])

  const dialectOptions = useMemo(() => {
    const known = new Set<string>((capabilities ?? []).map((cap) => cap.dialect))
    // O dialeto atual aparece mesmo se a lista de capacidades não o trouxer —
    // senão a tela mostraria "sem dialeto" para uma query que tem um.
    if (initialValues.dialect) known.add(initialValues.dialect)
    return [
      { value: "", label: t("queries:shared.dialectNone") },
      ...[...known].sort().map((dialect) => ({ value: dialect, label: dialect })),
    ]
  }, [capabilities, initialValues.dialect, t])

  const titleRef = useRef<HTMLInputElement | null>(null)
  useEffect(() => {
    if (!open) return
    const frame = window.requestAnimationFrame(() => titleRef.current?.focus())
    return () => window.cancelAnimationFrame(frame)
  }, [open])

  const scheduleCount = isEdit ? query?.schedule_count ?? 0 : 0
  const specKindOptions = [
    { value: "", label: t("queries:shared.specKindPassthroughDefault") },
    { value: "sigma", label: t("queries:shared.specKindSigma") },
  ]
  const clientOptions = clients.map((client) => ({
    value: client.id,
    label: client.region ? `${client.name} (${client.region})` : client.name,
  }))

  const heading = isEdit ? t("queries:form.editTitle", { title: query?.title ?? "" }) : t("queries:form.createTitle")

  return (
    <>
      <Drawer
        open={open}
        onClose={requestClose}
        size="xl"
        ariaLabelledBy={titleId}
        data-testid="query-form-drawer"
        header={
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-6 py-4">
            <h2 id={titleId} className="min-w-0 flex-1 text-base font-semibold text-text">
              {heading}
            </h2>
            <Button variant="ghost" size="sm" onClick={requestClose} aria-label={t("queries:form.close")}>
              <XIcon size={18} aria-hidden="true" />
            </Button>
          </div>
        }
      >
        <form onSubmit={handleSubmit} className="flex min-h-0 flex-1 flex-col" noValidate aria-labelledby={titleId}>
          <div className="flex-1 space-y-5 overflow-y-auto px-6 py-5">
            {scheduleCount > 0 && (
              <Notice variant="warning" title={t("queries:form.impactTitle")}>
                {t("queries:form.impactBody", { count: scheduleCount })}
              </Notice>
            )}

            {submitError && (
              <Notice variant="danger" title={isEdit ? t("queries:form.updateError") : t("queries:form.createError")} announce="action">
                {submitError}
              </Notice>
            )}

            <div className="grid gap-4 md:grid-cols-2">
              <div className="md:col-span-2">
                <Input
                  ref={(el) => {
                    titleRef.current = el
                    registerField("title")(el)
                  }}
                  name="title"
                  label={t("queries:form.titleLabel")}
                  placeholder={t("queries:form.titlePlaceholder")}
                  value={values.title}
                  onChange={handleChange}
                  onBlur={handleBlur}
                  error={touched.title ? errors.title : undefined}
                  required
                  disabled={isSubmitting}
                />
              </div>

              <div className="md:col-span-2">
                <Input
                  name="description"
                  label={t("queries:form.descriptionLabel")}
                  placeholder={t("queries:form.descriptionPlaceholder")}
                  value={values.description}
                  onChange={handleChange}
                  onBlur={handleBlur}
                  disabled={isSubmitting}
                />
              </div>

              <div className="md:col-span-2">
                <Textarea
                  ref={registerField("statement")}
                  id={`${titleId}-statement`}
                  name="statement"
                  label={t("queries:form.statementLabel")}
                  placeholder={t("queries:form.statementPlaceholder")}
                  value={values.statement}
                  onChange={handleChange}
                  onBlur={handleBlur}
                  error={touched.statement ? errors.statement : undefined}
                  helperText={t("queries:form.statementHelper")}
                  required
                  rows={8}
                  className="font-mono"
                  disabled={isSubmitting}
                />
              </div>

              <div className="md:col-span-2">
                <Select
                  label={t("queries:shared.clientsLabel")}
                  multiple
                  options={clientOptions}
                  value={values.client_ids}
                  onChange={(value) => setFieldValue("client_ids", Array.isArray(value) ? value.map(Number) : [])}
                  placeholder={t("queries:form.clientsPlaceholder")}
                  helperText={t("queries:form.clientsHelper")}
                  disabled={isSubmitting}
                />
              </div>

              <div>
                <Select
                  label={t("queries:shared.dialectLabel")}
                  options={dialectOptions}
                  value={values.dialect}
                  onChange={(value) => setFieldValue("dialect", (String(value) as QueryDialect) || "")}
                  helperText={capabilitiesFailed ? t("queries:form.dialectUnavailable") : t("queries:form.dialectHelper")}
                  disabled={isSubmitting}
                />
              </div>

              <div>
                <Select
                  label={t("queries:shared.specKindLabel")}
                  options={specKindOptions}
                  value={values.spec_kind}
                  onChange={(value) => setFieldValue("spec_kind", value === "sigma" ? "sigma" : "")}
                  helperText={t("queries:shared.specKindHelper")}
                  disabled={isSubmitting}
                />
              </div>

              <div>
                <Select
                  label={t("queries:shared.severityLabel")}
                  options={getQuerySeverityOptions(t)}
                  value={values.severity_id}
                  onChange={(value) => setFieldValue("severity_id", Number(value))}
                  helperText={t("queries:shared.severityHelper")}
                  disabled={isSubmitting}
                />
              </div>

              <div>
                <Select
                  label={t("queries:shared.findingShapeLabel")}
                  options={getQueryFindingShapeOptions(t)}
                  value={values.finding_shape}
                  onChange={(value) => setFieldValue("finding_shape", value as QueryFindingShape)}
                  helperText={getQueryFindingShapeHelp(t)}
                  disabled={isSubmitting}
                />
              </div>
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap justify-end gap-3 border-t border-border px-6 py-4">
            <Button type="button" variant="outline" onClick={requestClose} disabled={isSubmitting}>
              {t("queries:shared.cancel")}
            </Button>
            <Button type="submit" loading={isSubmitting} leftIcon={<SaveIcon size={16} aria-hidden="true" />}>
              {isEdit ? t("queries:form.submitEdit") : t("queries:form.submitCreate")}
            </Button>
          </div>
        </form>
      </Drawer>
      {guard.dialog}
    </>
  )
}

export default QueryFormDrawer
