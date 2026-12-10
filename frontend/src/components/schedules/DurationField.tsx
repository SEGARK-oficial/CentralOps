"use client"

import type React from "react"
import { forwardRef } from "react"
import { useTranslation } from "react-i18next"
import { Input } from "@/components/ui/Input/Input"
import Select from "@/components/ui/Select/Select"
import type { ScheduleTimeUnit } from "@/types"
import { getScheduleUnitOptions } from "./scheduleFormat"

export interface DurationFieldProps {
  /** `name` do input numérico (também usado pelo `useForm`). */
  name: string
  /** Rótulo do número ("Janela de busca", "Executar a cada"). */
  label: string
  /** Rótulo PRÓPRIO da unidade ("Unidade da janela") — dois "Unidade" iguais confundem o leitor de tela. */
  unitLabel: string
  value: number | ""
  unit: ScheduleTimeUnit
  onValueChange: (value: number | "") => void
  onUnitChange: (unit: ScheduleTimeUnit) => void
  error?: string
  helperText?: string
  disabled?: boolean
  required?: boolean
}

/** Número + unidade (minutos/horas/dias/semanas), com nomes acessíveis distintos. */
export const DurationField = forwardRef<HTMLInputElement, DurationFieldProps>(function DurationField(
  { name, label, unitLabel, value, unit, onValueChange, onUnitChange, error, helperText, disabled, required = true },
  ref,
) {
  const { t } = useTranslation("schedules")
  return (
    <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_10rem]">
      <Input
        ref={ref}
        name={name}
        type="number"
        inputMode="numeric"
        min={1}
        step={1}
        label={label}
        required={required}
        value={value}
        onChange={(event: React.ChangeEvent<HTMLInputElement>) => {
          const raw = event.target.value
          onValueChange(raw === "" ? "" : Number(raw))
        }}
        error={error}
        helperText={helperText}
        disabled={disabled}
        className="tabular-nums"
      />
      <Select
        label={unitLabel}
        options={getScheduleUnitOptions(t)}
        value={unit}
        onValueChange={(next) => {
          const resolved = Array.isArray(next) ? next[0] : next
          if (resolved) onUnitChange(String(resolved) as ScheduleTimeUnit)
        }}
        disabled={disabled}
      />
    </div>
  )
})

export default DurationField
