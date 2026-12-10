"use client"

import type React from "react"
import { useEffect, useId, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import type { TFunction } from "i18next"
import { SaveIcon, XIcon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { Drawer } from "@/components/ui/Drawer/Drawer"
import { Notice } from "@/components/ui/Notice/Notice"
import Select, { type SelectValue } from "@/components/ui/Select/Select"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import type { RecipientsState } from "@/hooks/useSchedules"
import type { Client, CreateScheduleRequest, Query, Schedule, ScheduleTimeUnit, UpdateScheduleRequest } from "@/types"
import { DurationField } from "./DurationField"
import { describeSchedule, scheduleLookback } from "./scheduleFormat"

export interface ScheduleFormValues {
  query_id: number | ""
  client_ids: number[]
  interval_value: number | ""
  interval_unit: ScheduleTimeUnit
  lookback_value: number | ""
  lookback_unit: ScheduleTimeUnit
  notify_on_results: boolean
}

const EMPTY: ScheduleFormValues = {
  query_id: "",
  client_ids: [],
  interval_value: 1,
  interval_unit: "hours",
  lookback_value: 1,
  lookback_unit: "days",
  notify_on_results: false,
}

export interface ScheduleFormDrawerProps {
  open: boolean
  /** `null` = criar. */
  schedule: Schedule | null
  queries: Query[]
  /** Todos os clientes conhecidos (para nomear os que não estão mais aptos). */
  clients: Client[]
  /** Clientes aptos a agendamento (autenticados com tenant). */
  eligibleClients: Client[]
  recipients: RecipientsState
  onClose: () => void
  /** Criar: `CreateScheduleRequest`. Editar: SÓ os campos alterados. Rejeitar mostra o erro no formulário. */
  onSubmit: (payload: CreateScheduleRequest | UpdateScheduleRequest) => Promise<void>
}

type Errors = Partial<Record<keyof ScheduleFormValues, string>>

function validate(t: TFunction, v: ScheduleFormValues): Errors {
  const errors: Errors = {}
  if (!v.query_id) errors.query_id = t("schedules:form.validation.queryRequired")
  if (!v.client_ids.length) errors.client_ids = t("schedules:form.validation.clientsRequired")
  if (!v.lookback_value || Number(v.lookback_value) <= 0 || !Number.isInteger(Number(v.lookback_value)))
    errors.lookback_value = t("schedules:form.validation.positiveInteger")
  if (!v.interval_value || Number(v.interval_value) <= 0 || !Number.isInteger(Number(v.interval_value)))
    errors.interval_value = t("schedules:form.validation.positiveInteger")
  return errors
}

const sameIds = (a: number[], b: number[]) => a.length === b.length && [...a].sort().join(",") === [...b].sort().join(",")

/**
 * Diferença no formato do PUT: só o que mudou. Os clientes só vão quando a
 * lista foi alterada — assim um cliente que perdeu a autenticação não some em
 * silêncio ao trocar só o intervalo (o defeito original).
 */
export function buildScheduleUpdatePayload(initial: ScheduleFormValues, current: ScheduleFormValues): UpdateScheduleRequest {
  const payload: UpdateScheduleRequest = {}
  if (current.query_id !== initial.query_id && current.query_id) payload.query_id = Number(current.query_id)
  if (!sameIds(current.client_ids, initial.client_ids)) payload.client_ids = current.client_ids
  if (current.interval_value !== initial.interval_value || current.interval_unit !== initial.interval_unit) {
    payload.interval_value = Number(current.interval_value)
    payload.interval_unit = current.interval_unit
  }
  if (current.lookback_value !== initial.lookback_value || current.lookback_unit !== initial.lookback_unit) {
    payload.lookback_value = Number(current.lookback_value)
    payload.lookback_unit = current.lookback_unit
  }
  if (current.notify_on_results !== initial.notify_on_results) payload.notify_on_results = current.notify_on_results
  return payload
}

export const ScheduleFormDrawer: React.FC<ScheduleFormDrawerProps> = ({
  open,
  schedule,
  queries,
  clients,
  eligibleClients,
  recipients,
  onClose,
  onSubmit,
}) => {
  const { t } = useTranslation("schedules")
  const titleId = useId()
  const isEdit = schedule !== null
  const eligibleIds = useMemo(() => new Set(eligibleClients.map((c) => c.id)), [eligibleClients])
  const clientName = (id: number) => clients.find((c) => c.id === id)?.name ?? t("schedules:clientFallback", { id })

  const initial = useMemo<ScheduleFormValues>(() => {
    if (!schedule) return EMPTY
    const lookback = scheduleLookback(schedule)
    return {
      query_id: schedule.query_id,
      client_ids: schedule.client_ids.filter((id) => eligibleIds.has(id)),
      interval_value: schedule.interval_value,
      interval_unit: schedule.interval_unit,
      lookback_value: lookback.value,
      lookback_unit: lookback.unit,
      notify_on_results: Boolean(schedule.notify_on_results),
    }
  }, [schedule, eligibleIds])

  /** Clientes do agendamento que não estão mais aptos — nunca somem sem aviso. */
  const unavailableClientIds = useMemo(
    () => (schedule ? schedule.client_ids.filter((id) => !eligibleIds.has(id)) : []),
    [schedule, eligibleIds],
  )

  const [values, setValues] = useState<ScheduleFormValues>(initial)
  const [errors, setErrors] = useState<Errors>({})
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [clientsTouched, setClientsTouched] = useState(false)

  useEffect(() => {
    if (!open) return
    setValues(initial)
    setErrors({})
    setSubmitError(null)
    setClientsTouched(false)
  }, [open, initial])

  const fieldRefs = useRef(new Map<keyof ScheduleFormValues, HTMLElement | null>())
  const register = (key: keyof ScheduleFormValues) => (el: HTMLElement | null) => {
    fieldRefs.current.set(key, el)
  }

  // Foco no primeiro campo ao abrir (o cabeçalho tem o botão Fechar antes).
  useEffect(() => {
    if (!open) return
    const frame = window.requestAnimationFrame(() => fieldRefs.current.get("query_id")?.focus())
    return () => window.cancelAnimationFrame(frame)
  }, [open])

  const payloadDiff = isEdit ? buildScheduleUpdatePayload(initial, values) : null
  const dirty = open && (isEdit ? Object.keys(payloadDiff ?? {}).length > 0 : JSON.stringify(values) !== JSON.stringify(EMPTY))
  const guard = useUnsavedChangesGuard({ when: dirty })
  const requestClose = () => {
    if (submitting) return
    guard.requestDiscard(onClose)
  }

  const set = <K extends keyof ScheduleFormValues>(key: K, value: ScheduleFormValues[K]) => {
    setValues((prev) => ({ ...prev, [key]: value }))
    setErrors((prev) => (prev[key] ? { ...prev, [key]: undefined } : prev))
  }

  const selectedQuery = values.query_id ? queries.find((q) => q.id === values.query_id) : undefined
  const queryDefaultsLeftOut = selectedQuery ? (selectedQuery.client_ids ?? []).filter((id) => !eligibleIds.has(id)) : []

  const handleQueryChange = (value: SelectValue) => {
    const nextId = Number(Array.isArray(value) ? value[0] : value)
    if (!nextId) {
      set("query_id", "")
      return
    }
    set("query_id", nextId)
    // Na criação, sugere os clientes padrão da query enquanto a pessoa não
    // escolheu clientes por conta própria.
    if (!isEdit && !clientsTouched) {
      const query = queries.find((q) => q.id === nextId)
      const defaults = (query?.client_ids ?? []).filter((id) => eligibleIds.has(id))
      setValues((prev) => ({ ...prev, query_id: nextId, client_ids: defaults }))
    }
  }

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (submitting) return
    const found = validate(t, values)
    setErrors(found)
    const firstInvalid = (Object.keys(found) as (keyof ScheduleFormValues)[]).find((k) => found[k])
    if (firstInvalid) {
      fieldRefs.current.get(firstInvalid)?.focus()
      return
    }
    setSubmitting(true)
    setSubmitError(null)
    try {
      if (isEdit) {
        const diff = buildScheduleUpdatePayload(initial, values)
        if (Object.keys(diff).length === 0) onClose()
        else await onSubmit(diff)
      } else {
        await onSubmit({
          query_id: Number(values.query_id),
          client_ids: values.client_ids,
          interval_value: Number(values.interval_value),
          interval_unit: values.interval_unit,
          lookback_value: Number(values.lookback_value),
          lookback_unit: values.lookback_unit,
          notify_on_results: values.notify_on_results,
        })
      }
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : String(err))
    } finally {
      setSubmitting(false)
    }
  }

  const target =
    schedule &&
    describeSchedule(t, {
      queryTitle: schedule.query_title || queries.find((q) => q.id === schedule.query_id)?.title || t("schedules:queryFallback", { id: schedule.query_id }),
      clientNames: schedule.client_ids.map(clientName),
      schedule,
    })

  const recipientsHint = (() => {
    switch (recipients.kind) {
      case "ready":
        return recipients.count > 0 ? t("schedules:form.recipients", { count: recipients.count }) : null
      case "loading":
        return t("schedules:form.recipientsLoading")
      case "error":
        return t("schedules:form.recipientsError")
      default:
        return t("schedules:form.recipientsRestricted")
    }
  })()
  const noRecipients = values.notify_on_results && recipients.kind === "ready" && recipients.count === 0

  const clientsChanged = isEdit && !sameIds(values.client_ids, initial.client_ids)

  return (
    <>
      <Drawer
        open={open}
        onClose={requestClose}
        size="xl"
        ariaLabelledBy={titleId}
        data-testid="schedule-form-drawer"
        header={
          <div className="flex shrink-0 items-start justify-between gap-3 border-b border-border px-6 py-4">
            <div className="min-w-0 flex-1">
              <h2 id={titleId} className="text-base font-semibold text-text">
                {isEdit ? t("schedules:form.editTitle") : t("schedules:form.createTitle")}
              </h2>
              {target && (
                <p className="mt-0.5 text-sm text-text-secondary" data-testid="schedule-form-target">
                  {target}
                </p>
              )}
            </div>
            <Button variant="ghost" size="sm" onClick={requestClose} aria-label={t("schedules:form.close")}>
              <XIcon size={18} aria-hidden="true" />
            </Button>
          </div>
        }
      >
        <form onSubmit={submit} className="flex min-h-0 flex-1 flex-col" noValidate aria-labelledby={titleId}>
          <div className="flex-1 space-y-5 overflow-y-auto px-6 py-5">
            {submitError && (
              <Notice variant="danger" title={isEdit ? t("schedules:form.updateError") : t("schedules:form.createError")} announce="action">
                {submitError}
              </Notice>
            )}

            {!isEdit && (
              <Notice variant="info" title={t("schedules:form.runsNowTitle")}>
                {t("schedules:form.runsNowBody")}
              </Notice>
            )}

            {unavailableClientIds.length > 0 && (
              <Notice
                variant="warning"
                title={
                  clientsChanged
                    ? t("schedules:form.unavailableWillBeRemoved", { count: unavailableClientIds.length })
                    : t("schedules:form.unavailableTitle", { count: unavailableClientIds.length })
                }
                data-testid="schedule-form-unavailable-clients"
              >
                <p>{unavailableClientIds.map(clientName).join(", ")}</p>
                <p className="mt-1">{clientsChanged ? t("schedules:form.unavailableRemovedBody") : t("schedules:form.unavailableKeptBody")}</p>
              </Notice>
            )}

            <Select
              ref={register("query_id")}
              label={t("schedules:form.fields.query")}
              required
              options={queries.map((q) => ({ value: q.id, label: q.title }))}
              value={values.query_id === "" ? undefined : values.query_id}
              onValueChange={handleQueryChange}
              placeholder={t("schedules:form.fields.queryPlaceholder")}
              error={errors.query_id}
              disabled={submitting || queries.length === 0}
              helperText={queries.length === 0 ? t("schedules:form.noQueries") : undefined}
            />

            <div>
              <Select
                ref={register("client_ids")}
                label={t("schedules:form.fields.clients")}
                required
                multiple
                options={eligibleClients.map((c) => ({ value: c.id, label: c.name }))}
                value={values.client_ids}
                onValueChange={(value) => {
                  const ids = (Array.isArray(value) ? value : [value]).map(Number).filter((n) => n > 0)
                  setClientsTouched(true)
                  set("client_ids", ids)
                }}
                placeholder={t("schedules:form.fields.clientsPlaceholder")}
                error={errors.client_ids}
                helperText={
                  eligibleClients.length === 0
                    ? t("schedules:form.noEligibleClients")
                    : queryDefaultsLeftOut.length > 0 && !isEdit
                      ? t("schedules:form.queryDefaultsLeftOut", { count: queryDefaultsLeftOut.length })
                      : t("schedules:form.fields.clientsHelper")
                }
                disabled={submitting || eligibleClients.length === 0}
              />
            </div>

            <DurationField
              ref={register("lookback_value")}
              name="lookback_value"
              label={t("schedules:form.fields.lookbackWindow")}
              unitLabel={t("schedules:form.fields.lookbackUnit")}
              value={values.lookback_value}
              unit={values.lookback_unit}
              onValueChange={(v) => set("lookback_value", v)}
              onUnitChange={(u) => set("lookback_unit", u)}
              error={errors.lookback_value}
              helperText={t("schedules:form.fields.lookbackHelper")}
              disabled={submitting}
            />

            <DurationField
              ref={register("interval_value")}
              name="interval_value"
              label={t("schedules:form.fields.runEvery")}
              unitLabel={t("schedules:form.fields.intervalUnit")}
              value={values.interval_value}
              unit={values.interval_unit}
              onValueChange={(v) => set("interval_value", v)}
              onUnitChange={(u) => set("interval_unit", u)}
              error={errors.interval_value}
              helperText={isEdit ? t("schedules:form.fields.intervalEditHelper") : undefined}
              disabled={submitting}
            />

            <div className="space-y-2">
              <Checkbox
                checked={values.notify_on_results}
                onChange={(event) => set("notify_on_results", event.target.checked)}
                label={t("schedules:form.fields.notifyByEmail")}
                description={recipientsHint ?? undefined}
                disabled={submitting}
              />
              {noRecipients && (
                <Notice variant="warning" title={t("schedules:form.noRecipientsTitle")}>
                  {t("schedules:form.noRecipientsDescription")}
                </Notice>
              )}
            </div>
          </div>

          <div className="flex shrink-0 flex-wrap items-center justify-end gap-3 border-t border-border px-6 py-4">
            {isEdit && <p className="mr-auto text-xs text-text-secondary">{t("schedules:form.editDoesNotRun")}</p>}
            <Button type="button" variant="outline" onClick={requestClose} disabled={submitting}>
              {t("schedules:form.cancel")}
            </Button>
            <Button type="submit" loading={submitting} leftIcon={<SaveIcon size={16} aria-hidden="true" />}>
              {isEdit ? t("schedules:form.submitEdit") : t("schedules:form.submitCreate")}
            </Button>
          </div>
        </form>
      </Drawer>
      {guard.dialog}
    </>
  )
}

export default ScheduleFormDrawer
