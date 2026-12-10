"use client"

import type React from "react"
import { useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import Select from "@/components/ui/Select/Select"
import { DurationField } from "@/components/schedules/DurationField"
import type { Client, QueryBulkUpdateRequest, QueryFindingShape, ScheduleTimeUnit } from "@/types"
import { DEFAULT_QUERY_FINDING_SHAPE, DEFAULT_QUERY_SEVERITY, getQueryFindingShapeHelp, getQueryFindingShapeOptions, getQuerySeverityOptions } from "./queryOptions"

export type QueryBulkUpdateMode = "severity" | "finding_shape" | "clients"

export interface QueryBulkUpdateDialogProps {
  open: boolean
  mode: QueryBulkUpdateMode
  /** Quantas queries selecionadas. */
  count: number
  clients: Client[]
  onClose: () => void
  /** Recebe a operação (sem `ids`). Rejeitar mostra o erro no diálogo. */
  onConfirm: (change: Omit<QueryBulkUpdateRequest, "ids">) => Promise<void>
}

/** Alterar severidade, forma do achado ou clientes padrão de N queries (`bulk-update`). */
export const QueryBulkUpdateDialog: React.FC<QueryBulkUpdateDialogProps> = ({ open, mode, count, clients, onClose, onConfirm }) => {
  const { t } = useTranslation("queries")
  const [severity, setSeverity] = useState<number>(DEFAULT_QUERY_SEVERITY)
  const [shape, setShape] = useState<QueryFindingShape>(DEFAULT_QUERY_FINDING_SHAPE)
  const [clientOp, setClientOp] = useState<"add" | "remove">("add")
  const [clientIds, setClientIds] = useState<number[]>([])
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!open) return
    setSeverity(DEFAULT_QUERY_SEVERITY)
    setShape(DEFAULT_QUERY_FINDING_SHAPE)
    setClientOp("add")
    setClientIds([])
    setError(null)
  }, [open, mode])

  const title =
    mode === "severity"
      ? t("queries:bulk.severityDialog.title", { count })
      : mode === "finding_shape"
        ? t("queries:bulk.shapeDialog.title", { count })
        : t("queries:bulk.clientsDialog.title", { count })

  const canConfirm = mode !== "clients" || clientIds.length > 0

  const confirm = async () => {
    if (!canConfirm || submitting) return
    setSubmitting(true)
    setError(null)
    try {
      if (mode === "severity") await onConfirm({ severity_id: severity })
      else if (mode === "finding_shape") await onConfirm({ finding_shape: shape })
      else await onConfirm(clientOp === "add" ? { add_client_ids: clientIds } : { remove_client_ids: clientIds })
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal open={open} onClose={() => !submitting && onClose()} title={title} size="md">
      <div className="space-y-4">
        {error && (
          <Notice variant="danger" title={t("queries:bulk.updateFailed")} announce="action">
            {error}
          </Notice>
        )}
        {mode === "severity" && (
          <>
            <Select
              label={t("queries:shared.severityLabel")}
              options={getQuerySeverityOptions(t)}
              value={severity}
              onChange={(value) => setSeverity(Number(value))}
              disabled={submitting}
            />
            <p className="text-sm text-text-secondary">{t("queries:bulk.severityDialog.effect", { count })}</p>
          </>
        )}
        {mode === "finding_shape" && (
          <>
            <Select
              label={t("queries:shared.findingShapeLabel")}
              options={getQueryFindingShapeOptions(t)}
              value={shape}
              onChange={(value) => setShape(value as QueryFindingShape)}
              helperText={getQueryFindingShapeHelp(t)}
              disabled={submitting}
            />
            <p className="text-sm text-text-secondary">{t("queries:bulk.shapeDialog.effect", { count })}</p>
          </>
        )}
        {mode === "clients" && (
          <>
            <fieldset className="space-y-2">
              <legend className="mb-1 text-sm font-medium text-text">{t("queries:bulk.clientsDialog.operation")}</legend>
              <label className="flex min-h-6 items-center gap-2 text-sm text-text">
                <input
                  type="radio"
                  name="query-bulk-client-op"
                  value="add"
                  checked={clientOp === "add"}
                  onChange={() => setClientOp("add")}
                  disabled={submitting}
                  className="h-4 w-4"
                />
                {t("queries:bulk.clientsDialog.add")}
              </label>
              <label className="flex min-h-6 items-center gap-2 text-sm text-text">
                <input
                  type="radio"
                  name="query-bulk-client-op"
                  value="remove"
                  checked={clientOp === "remove"}
                  onChange={() => setClientOp("remove")}
                  disabled={submitting}
                  className="h-4 w-4"
                />
                {t("queries:bulk.clientsDialog.remove")}
              </label>
            </fieldset>
            <Select
              label={t("queries:shared.clientsLabel")}
              multiple
              options={clients.map((client) => ({ value: client.id, label: client.name }))}
              value={clientIds}
              onChange={(value) => setClientIds(Array.isArray(value) ? value.map(Number) : [])}
              placeholder={t("queries:bulk.clientsDialog.placeholder")}
              disabled={submitting}
            />
            <p className="text-sm text-text-secondary">
              {clientOp === "add" ? t("queries:bulk.clientsDialog.addEffect", { count }) : t("queries:bulk.clientsDialog.removeEffect", { count })}
            </p>
          </>
        )}
        <div className="flex flex-wrap justify-end gap-3 pt-2">
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            {t("queries:shared.cancel")}
          </Button>
          <Button onClick={() => void confirm()} loading={submitting} disabled={!canConfirm}>
            {t("queries:bulk.apply", { count })}
          </Button>
        </div>
      </div>
    </Modal>
  )
}

export interface ScheduleQueriesValues {
  interval_value: number
  interval_unit: ScheduleTimeUnit
  lookback_value: number
  lookback_unit: ScheduleTimeUnit
  notify_on_results: boolean
  /** Vazio = usar os clientes padrão (aptos) de cada query. */
  client_ids: number[]
}

export interface ScheduleQueriesDialogProps {
  open: boolean
  count: number
  /** Só clientes aptos a agendamento (autenticados). */
  eligibleClients: Client[]
  onClose: () => void
  onConfirm: (values: ScheduleQueriesValues) => Promise<void>
}

/** "Agendar selecionadas": um agendamento por query (cada criação EXECUTA na hora). */
export const ScheduleQueriesDialog: React.FC<ScheduleQueriesDialogProps> = ({ open, count, eligibleClients, onClose, onConfirm }) => {
  const { t } = useTranslation("queries")
  const [intervalValue, setIntervalValue] = useState<number | "">(1)
  const [intervalUnit, setIntervalUnit] = useState<ScheduleTimeUnit>("hours")
  const [lookbackValue, setLookbackValue] = useState<number | "">(1)
  const [lookbackUnit, setLookbackUnit] = useState<ScheduleTimeUnit>("days")
  const [notify, setNotify] = useState(false)
  const [clientIds, setClientIds] = useState<number[]>([])
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    if (!open) return
    setIntervalValue(1)
    setIntervalUnit("hours")
    setLookbackValue(1)
    setLookbackUnit("days")
    setNotify(false)
    setClientIds([])
  }, [open])

  const intervalInvalid = !intervalValue || intervalValue <= 0
  const lookbackInvalid = !lookbackValue || lookbackValue <= 0

  const confirm = async () => {
    if (intervalInvalid || lookbackInvalid || submitting) return
    setSubmitting(true)
    try {
      await onConfirm({
        interval_value: Number(intervalValue),
        interval_unit: intervalUnit,
        lookback_value: Number(lookbackValue),
        lookback_unit: lookbackUnit,
        notify_on_results: notify,
        client_ids: clientIds,
      })
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <Modal open={open} onClose={() => !submitting && onClose()} title={t("queries:bulk.scheduleDialog.title", { count })} size="lg">
      <div className="space-y-4">
        <Notice variant="warning" title={t("queries:bulk.scheduleDialog.runsNowTitle")}>
          {t("queries:bulk.scheduleDialog.runsNowBody", { count })}
        </Notice>
        <DurationField
          name="interval_value"
          label={t("queries:bulk.scheduleDialog.runEvery")}
          unitLabel={t("queries:bulk.scheduleDialog.intervalUnit")}
          value={intervalValue}
          unit={intervalUnit}
          onValueChange={setIntervalValue}
          onUnitChange={setIntervalUnit}
          error={intervalInvalid ? t("queries:bulk.scheduleDialog.invalidNumber") : undefined}
          disabled={submitting}
        />
        <DurationField
          name="lookback_value"
          label={t("queries:bulk.scheduleDialog.lookback")}
          unitLabel={t("queries:bulk.scheduleDialog.lookbackUnit")}
          value={lookbackValue}
          unit={lookbackUnit}
          onValueChange={setLookbackValue}
          onUnitChange={setLookbackUnit}
          error={lookbackInvalid ? t("queries:bulk.scheduleDialog.invalidNumber") : undefined}
          disabled={submitting}
        />
        <Select
          label={t("queries:bulk.scheduleDialog.clients")}
          multiple
          options={eligibleClients.map((client) => ({ value: client.id, label: client.name }))}
          value={clientIds}
          onChange={(value) => setClientIds(Array.isArray(value) ? value.map(Number) : [])}
          placeholder={t("queries:bulk.scheduleDialog.clientsPlaceholder")}
          helperText={t("queries:bulk.scheduleDialog.clientsHelper")}
          disabled={submitting}
        />
        <Checkbox
          checked={notify}
          onChange={(event) => setNotify(event.target.checked)}
          label={t("queries:bulk.scheduleDialog.notify")}
          disabled={submitting}
        />
        <div className="flex flex-wrap justify-end gap-3 pt-2">
          <Button variant="outline" onClick={onClose} disabled={submitting}>
            {t("queries:shared.cancel")}
          </Button>
          <Button onClick={() => void confirm()} loading={submitting} disabled={intervalInvalid || lookbackInvalid}>
            {t("queries:bulk.scheduleDialog.confirm", { count })}
          </Button>
        </div>
      </div>
    </Modal>
  )
}
