"use client"

import type React from "react"
import { useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import Select from "@/components/ui/Select/Select"
import type { RecipientsState } from "@/hooks/useSchedules"
import type { Client, ScheduleBulkAction, ScheduleBulkParams, ScheduleTimeUnit } from "@/types"
import { DurationField } from "./DurationField"

export type ScheduleBulkDialogMode = "notify" | "interval" | "lookback" | "clients"

export interface ScheduleBulkDialogProps {
  open: boolean
  mode: ScheduleBulkDialogMode
  count: number
  eligibleClients: Client[]
  recipients: RecipientsState
  onClose: () => void
  /** Rejeitar (erro do pedido inteiro) mostra a mensagem no diálogo. */
  onConfirm: (action: ScheduleBulkAction, params: ScheduleBulkParams) => Promise<void>
}

/** Alterações em lote que precisam de um valor: notificação, recorrência, janela e clientes. */
export const ScheduleBulkDialog: React.FC<ScheduleBulkDialogProps> = ({ open, mode, count, eligibleClients, recipients, onClose, onConfirm }) => {
  const { t } = useTranslation("schedules")
  const [notify, setNotify] = useState<"on" | "off">("on")
  const [value, setValue] = useState<number | "">(1)
  const [unit, setUnit] = useState<ScheduleTimeUnit>("hours")
  const [clientOp, setClientOp] = useState<"add_clients" | "remove_clients">("add_clients")
  const [clientIds, setClientIds] = useState<number[]>([])
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    setNotify("on")
    setValue(1)
    setUnit(mode === "lookback" ? "days" : "hours")
    setClientOp("add_clients")
    setClientIds([])
    setError(null)
  }, [open, mode])

  const numberInvalid = (mode === "interval" || mode === "lookback") && (!value || value <= 0 || !Number.isInteger(value))
  const clientsInvalid = mode === "clients" && clientIds.length === 0

  const title = t(`schedules:bulk.dialog.${mode}Title`, { count })

  const confirm = async () => {
    if (numberInvalid || clientsInvalid || submitting) return
    setSubmitting(true)
    setError(null)
    try {
      if (mode === "notify") await onConfirm("set_notify", { notify_on_results: notify === "on" })
      else if (mode === "interval") await onConfirm("set_interval", { interval_value: Number(value), interval_unit: unit })
      else if (mode === "lookback") await onConfirm("set_lookback", { lookback_value: Number(value), lookback_unit: unit })
      else await onConfirm(clientOp, { client_ids: clientIds })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setSubmitting(false)
    }
  }

  const noRecipients = mode === "notify" && notify === "on" && recipients.kind === "ready" && recipients.count === 0
  const recipientsUnknown = mode === "notify" && notify === "on" && (recipients.kind === "restricted" || recipients.kind === "error")

  return (
    <Modal open={open} onClose={() => !submitting && onClose()} title={title} size="md">
      <div className="space-y-4">
        {error && (
          <Notice variant="danger" title={t("schedules:bulk.requestFailed")} announce="action">
            {error}
          </Notice>
        )}

        {mode === "notify" && (
          <fieldset className="space-y-2">
            <legend className="mb-1 text-sm font-medium text-text">{t("schedules:bulk.dialog.notifyLegend")}</legend>
            {(["on", "off"] as const).map((option) => (
              <label key={option} className="flex min-h-6 items-center gap-2 text-sm text-text">
                <input
                  type="radio"
                  name="schedule-bulk-notify"
                  value={option}
                  checked={notify === option}
                  onChange={() => setNotify(option)}
                  disabled={submitting}
                  className="h-4 w-4"
                />
                {option === "on" ? t("schedules:bulk.dialog.notifyOn") : t("schedules:bulk.dialog.notifyOff")}
              </label>
            ))}
          </fieldset>
        )}
        {noRecipients && (
          <Notice variant="warning" title={t("schedules:form.noRecipientsTitle")}>
            {t("schedules:form.noRecipientsDescription")}
          </Notice>
        )}
        {recipientsUnknown && <p className="text-sm text-text-secondary">{t("schedules:form.recipientsRestricted")}</p>}

        {(mode === "interval" || mode === "lookback") && (
          <DurationField
            name={mode === "interval" ? "interval_value" : "lookback_value"}
            label={mode === "interval" ? t("schedules:form.fields.runEvery") : t("schedules:form.fields.lookbackWindow")}
            unitLabel={mode === "interval" ? t("schedules:form.fields.intervalUnit") : t("schedules:form.fields.lookbackUnit")}
            value={value}
            unit={unit}
            onValueChange={setValue}
            onUnitChange={setUnit}
            error={numberInvalid ? t("schedules:form.validation.positiveInteger") : undefined}
            disabled={submitting}
          />
        )}
        {mode === "interval" && <p className="text-sm text-text-secondary">{t("schedules:bulk.dialog.intervalEffect", { count })}</p>}
        {mode === "lookback" && <p className="text-sm text-text-secondary">{t("schedules:bulk.dialog.lookbackEffect", { count })}</p>}

        {mode === "clients" && (
          <>
            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm font-medium text-text">{t("schedules:bulk.dialog.clientsLegend")}</legend>
              {(["add_clients", "remove_clients"] as const).map((option) => (
                <label key={option} className="flex min-h-6 items-center gap-2 text-sm text-text">
                  <input
                    type="radio"
                    name="schedule-bulk-clients"
                    value={option}
                    checked={clientOp === option}
                    onChange={() => setClientOp(option)}
                    disabled={submitting}
                    className="h-4 w-4"
                  />
                  {option === "add_clients" ? t("schedules:bulk.dialog.addClients") : t("schedules:bulk.dialog.removeClients")}
                </label>
              ))}
            </fieldset>
            <Select
              label={t("schedules:form.fields.clients")}
              multiple
              options={eligibleClients.map((c) => ({ value: c.id, label: c.name }))}
              value={clientIds}
              onValueChange={(v) => setClientIds((Array.isArray(v) ? v : [v]).map(Number).filter((n) => n > 0))}
              placeholder={t("schedules:form.fields.clientsPlaceholder")}
              disabled={submitting}
            />
            <p className="text-sm text-text-secondary">
              {clientOp === "add_clients" ? t("schedules:bulk.dialog.addClientsEffect") : t("schedules:bulk.dialog.removeClientsEffect")}
            </p>
          </>
        )}

        <div className="flex flex-wrap justify-end gap-3 pt-2">
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            {t("schedules:form.cancel")}
          </Button>
          <Button onClick={() => void confirm()} loading={submitting} disabled={numberInvalid || clientsInvalid}>
            {t("schedules:bulk.dialog.apply", { count })}
          </Button>
        </div>
      </div>
    </Modal>
  )
}

export default ScheduleBulkDialog
