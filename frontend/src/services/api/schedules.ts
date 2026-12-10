// Schedules API functions
//
// Permissão no backend: leitura `mapping.read`; criar, editar, excluir,
// executar e lote `query.save`. Só a LISTA mantém o redirecionamento de 403:
// numa escrita, um 403 (ex.: cliente de outra organização) precisa aparecer
// junto da ação, não tirar a pessoa da tela.

import { ADMIN_REDIRECT_PATH, apiRequest } from "./_core"
import type {
  CreateScheduleRequest,
  Schedule,
  ScheduleBulkRequest,
  ScheduleBulkResponse,
  ScheduleCreateResult,
  ScheduleRunDetail,
  ScheduleRunNowResult,
  ScheduleRunPage,
  SearchHistoryItem,
  UpdateScheduleRequest,
} from "@/types"

interface RequestOpts {
  signal?: AbortSignal
}

export async function listSchedules(opts: RequestOpts = {}) {
  return apiRequest<Schedule[]>("/schedules/", { forbiddenRedirectTo: ADMIN_REDIRECT_PATH, signal: opts.signal })
}

/**
 * Cria E EXECUTA na hora. `first_run` traz o resultado real da 1ª execução
 * (`success=false` quando nenhuma integração respondeu — o agendamento fica
 * criado, com a falha registrada na saúde).
 */
export async function createSchedule(data: CreateScheduleRequest, opts: RequestOpts = {}) {
  return apiRequest<ScheduleCreateResult>("/schedules/", {
    method: "POST",
    body: JSON.stringify(data),
    signal: opts.signal,
  })
}

/**
 * Edita um agendamento existente, inclusive um que já está rodando.
 *
 * Só os campos enviados são aplicados. Editar NÃO dispara execução: o backend
 * reagenda quando a cadência muda e fica inerte quando não muda. `paused`
 * pausa/retoma sem mexer em `next_run`.
 */
export async function updateSchedule(id: number, data: UpdateScheduleRequest) {
  return apiRequest<Schedule>(`/schedules/${encodeURIComponent(id)}`, {
    method: "PUT",
    body: JSON.stringify(data),
  })
}

export async function deleteSchedule(id: number) {
  return apiRequest<void>(`/schedules/${encodeURIComponent(id)}`, {
    method: "DELETE",
  })
}

/** Executa agora, fora da cadência (consome quota do fornecedor). Roda mesmo pausado e mantém pausado. */
export async function runScheduleNow(id: number) {
  return apiRequest<ScheduleRunNowResult>(`/schedules/${encodeURIComponent(id)}/run`, {
    method: "POST",
  })
}

/** Uma ação para até 500 agendamentos num commit. */
export async function bulkSchedules(data: ScheduleBulkRequest) {
  return apiRequest<ScheduleBulkResponse>("/schedules/bulk", {
    method: "POST",
    body: JSON.stringify({ params: {}, ...data }),
  })
}

/**
 * Histórico PAGINADO no servidor, mais recente primeiro, sem `result_json`.
 * Não-admin só vê as execuções disparadas por ele mesmo (as do agendador,
 * sem usuário, ficam fora).
 */
export async function listScheduleRuns(
  scheduleId: number,
  params: { limit?: number; offset?: number } = {},
  opts: RequestOpts = {},
) {
  const search = new URLSearchParams()
  if (params.limit != null) search.set("limit", String(params.limit))
  if (params.offset != null) search.set("offset", String(params.offset))
  const qs = search.toString()
  return apiRequest<ScheduleRunPage>(`/schedules/${encodeURIComponent(scheduleId)}/runs${qs ? `?${qs}` : ""}`, {
    signal: opts.signal,
  })
}

/** Detalhe de UMA execução, com o payload (`result_json`). 404 `schedule.run_not_found`. */
export async function getScheduleRun(scheduleId: number, runId: number, opts: RequestOpts = {}) {
  return apiRequest<ScheduleRunDetail>(
    `/schedules/${encodeURIComponent(scheduleId)}/runs/${encodeURIComponent(runId)}`,
    { signal: opts.signal },
  )
}

/**
 * @deprecated devolve TODAS as execuções com `result_json`. Use
 * `listScheduleRuns` (paginado) e `getScheduleRun` (detalhe).
 */
export async function getScheduleHistory(scheduleId: number) {
  return apiRequest<SearchHistoryItem[]>(`/schedules/${encodeURIComponent(scheduleId)}/history`, {
    forbiddenRedirectTo: ADMIN_REDIRECT_PATH,
  })
}

// Email API functions
