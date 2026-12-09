/**
 * runBulk — executa uma ação por id com concorrência limitada e coleta o
 * resultado por item (padrão 2 da revisão: fan-out no cliente enquanto não
 * há endpoint de lote).
 *
 * - Nunca rejeita por falha de item: cada erro vira `{ id, error }`.
 * - `concurrency` (padrão 4) limita chamadas simultâneas — não derruba a API
 *   com 200 PATCH de uma vez.
 * - `signal` aborta: nada novo começa; os ids que não chegaram a rodar voltam
 *   em `skipped`. As chamadas em voo recebem o MESMO signal (via `fn`).
 * - A ordem de `succeeded`/`failed`/`skipped` segue a ordem de `ids`.
 *
 * Padrão de UI depois do lote: mostrar `BulkResultNotice` e manter
 * selecionadas só as falhas (`bulk.setSelection(result.failed.map(f => f.id))`).
 *
 * @example
 *   const result = await runBulk(ids, (id, signal) => api.ackDetection(id, { signal }))
 *   bulk.setSelection(result.failed.map((f) => f.id))
 */

export interface BulkFailure<Id> {
  id: Id
  /** Mensagem legível do erro (já extraída de `Error.message`). */
  error: string
}

export interface BulkResult<Id> {
  succeeded: Id[]
  failed: BulkFailure<Id>[]
  /** Não executados porque o `signal` abortou antes. */
  skipped: Id[]
}

export interface RunBulkOptions {
  /** Máximo de chamadas simultâneas. Padrão 4 (mínimo 1). */
  concurrency?: number
  /** Cancela o restante do lote. */
  signal?: AbortSignal
  /** Progresso: `done` = concluídos (sucesso + falha) de `total`. */
  onProgress?: (done: number, total: number) => void
  /** Extrai a mensagem do erro. Padrão: `error.message` ou `String(error)`. */
  getErrorMessage?: (error: unknown) => string
}

export function defaultBulkErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message
  if (typeof error === "string" && error) return error
  return String(error)
}

export async function runBulk<Id>(
  ids: readonly Id[],
  fn: (id: Id, signal: AbortSignal | undefined) => Promise<unknown>,
  opts: RunBulkOptions = {},
): Promise<BulkResult<Id>> {
  const { signal, onProgress, getErrorMessage = defaultBulkErrorMessage } = opts
  const concurrency = Math.max(1, Math.floor(opts.concurrency ?? 4))
  const outcome: Array<{ ok: true } | { ok: false; error: string } | undefined> = new Array(ids.length)
  let cursor = 0
  let done = 0

  const worker = async () => {
    while (cursor < ids.length) {
      if (signal?.aborted) return
      const index = cursor
      cursor += 1
      try {
        await fn(ids[index], signal)
        outcome[index] = { ok: true }
      } catch (error) {
        outcome[index] = { ok: false, error: getErrorMessage(error) }
      }
      done += 1
      onProgress?.(done, ids.length)
    }
  }

  await Promise.all(Array.from({ length: Math.min(concurrency, ids.length) }, worker))

  const result: BulkResult<Id> = { succeeded: [], failed: [], skipped: [] }
  ids.forEach((id, i) => {
    const o = outcome[i]
    if (!o) result.skipped.push(id)
    else if (o.ok) result.succeeded.push(id)
    else result.failed.push({ id, error: o.error })
  })
  return result
}
