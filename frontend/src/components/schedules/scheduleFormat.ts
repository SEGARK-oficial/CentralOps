import type { TFunction } from "i18next"
import type { HealthStatus } from "@/components/ui/StatusBadge/StatusBadge"
import type { Schedule, ScheduleRunSummary, ScheduleTimeUnit } from "@/types"

export const SCHEDULE_UNITS: readonly ScheduleTimeUnit[] = ["minutes", "hours", "days", "weeks"]

export function getScheduleUnitOptions(t: TFunction): { value: ScheduleTimeUnit; label: string }[] {
  return SCHEDULE_UNITS.map((unit) => ({ value: unit, label: t(`schedules:units.${unit}Label`) }))
}

/** "6 horas", "1 dia" — plural real do i18next. */
export function formatDuration(t: TFunction, value: number, unit: ScheduleTimeUnit): string {
  return t(`schedules:duration.${unit}`, { count: value })
}

/** "a cada 6 horas". */
export function formatEvery(t: TFunction, value: number, unit: ScheduleTimeUnit): string {
  return t("schedules:every", { duration: formatDuration(t, value, unit) })
}

export function scheduleLookback(schedule: Schedule): { value: number; unit: ScheduleTimeUnit } {
  return { value: schedule.lookback_value ?? schedule.days_back ?? 1, unit: schedule.lookback_unit ?? "days" }
}

/**
 * Estado de saúde exibido. Pausado vence (é parada de propósito); agendamento
 * que nunca rodou não é "saudável" — ainda não há leitura.
 */
export function scheduleHealth(schedule: Schedule): HealthStatus {
  if (schedule.paused) return "paused"
  if (schedule.status === "failing") return "unhealthy"
  if (schedule.status === "degraded") return "degraded"
  if (!schedule.last_run_at) return "no_data"
  if (schedule.status === "healthy") return "healthy"
  return "unknown"
}

export function scheduleHealthLabel(t: TFunction, schedule: Schedule): string {
  const health = scheduleHealth(schedule)
  switch (health) {
    case "paused":
      return t("schedules:health.paused")
    case "unhealthy":
      return t("schedules:health.failing", { count: schedule.consecutive_failures ?? 0 })
    case "degraded":
      return t("schedules:health.degraded", { count: schedule.consecutive_failures ?? 1 })
    case "no_data":
      return t("schedules:health.neverRun")
    case "healthy":
      return t("schedules:health.healthy")
    default:
      return t("schedules:health.unknown")
  }
}

/** Com falha = degradado ou falhando (independente de pausa). */
export function scheduleHasFailure(schedule: Schedule): boolean {
  return schedule.status === "degraded" || schedule.status === "failing"
}

export type RunStatusKind = "completed" | "failed" | "cancelled" | "running" | "other"

export function runStatusKind(status: string): RunStatusKind {
  const normalized = status.trim().toLowerCase()
  if (normalized === "finished" || normalized === "completed") return "completed"
  if (normalized === "failed" || normalized === "error") return "failed"
  if (normalized === "cancelled" || normalized === "canceled") return "cancelled"
  if (normalized === "running" || normalized === "pending" || normalized === "queued") return "running"
  return "other"
}

export function runStatusLabel(t: TFunction, status: string): string {
  const kind = runStatusKind(status)
  return kind === "other" ? status : t(`schedules:runStatus.${kind}`)
}

/**
 * Contagem de resultados de uma execução — `null` quando não há leitura
 * (falhou, cancelada, em andamento ou o servidor não informou). Uma execução
 * com erro NÃO mostra "0": zero é medição, erro não é.
 */
export function runResultCount(run: Pick<ScheduleRunSummary, "status" | "result_count">): number | null {
  if (runStatusKind(run.status) !== "completed") return null
  return typeof run.result_count === "number" ? run.result_count : null
}

/** "Logins suspeitos · ACME, Globex · a cada 6 horas" — identifica o alvo. */
export function describeSchedule(t: TFunction, args: { queryTitle: string; clientNames: string[]; schedule: Schedule }): string {
  const { queryTitle, clientNames, schedule } = args
  const clients =
    clientNames.length <= 2
      ? clientNames.join(", ")
      : t("schedules:describe.clientsMore", { names: clientNames.slice(0, 2).join(", "), count: clientNames.length - 2 })
  return [queryTitle, clients, formatEvery(t, schedule.interval_value, schedule.interval_unit)].filter(Boolean).join(" · ")
}

/** Respeita `prefers-reduced-motion` ao rolar até um elemento. */
export function scrollIntoViewRespectingMotion(el: Element | null | undefined) {
  if (!el || typeof el.scrollIntoView !== "function") return
  const reduce =
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  el.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" })
}
