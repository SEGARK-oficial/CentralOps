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

// ── Endpoints de lote do servidor: blocos de até 500 ids ────────────────────

/**
 * Teto do backend por pedido de lote (0 ou mais de 500 ids → 422 no pedido
 * INTEIRO). Toda chamada de endpoint de lote passa por `runChunkedBulk`.
 */
export const BULK_MAX_IDS = 500

/** Código sintético do erro por item quando o bloco inteiro falhou. */
export const BULK_REQUEST_FAILED = "request_failed"

/** Erro por item no formato do backend (`{id, code, message}`). */
export interface BulkItemError<Id> {
  id: Id
  code: string
  message: string
}

/**
 * O que os endpoints de lote devolvem (campos opcionais: cada endpoint tem
 * os seus — `deleted` na exclusão de queries, `enqueued_*` na coleta).
 */
export interface BulkEndpointResponse<Item = unknown> {
  processed?: number
  updated?: number
  deleted?: number
  unchanged?: number
  errors?: ReadonlyArray<{ id: number | string; code: string; message: string }>
  items?: ReadonlyArray<Item>
}

export interface ChunkedBulkOutcome<Id, Item, R> {
  /** Ids enviados (soma de `processed`; bloco que falhou conta os seus). */
  processed: number
  /** Mudaram — `updated` ou, na exclusão, `deleted`. */
  updated: number
  /** Já estavam no estado pedido. */
  unchanged: number
  /** Erros por item, inclusive os de bloco inteiro (`code` da API ou `request_failed`). */
  errors: BulkItemError<Id>[]
  items: Item[]
  /** Respostas cruas dos blocos que deram certo (para campos próprios do endpoint). */
  responses: R[]
  /** Não enviados porque o `signal` abortou antes. */
  skipped: Id[]
}

export interface RunChunkedBulkOptions {
  /** Tamanho do bloco. Padrão (e máximo) `BULK_MAX_IDS`. */
  chunkSize?: number
  signal?: AbortSignal
  /** Progresso em ids: `done` de `total`. */
  onProgress?: (done: number, total: number) => void
  /** Mensagem do erro de bloco inteiro. Padrão: `defaultBulkErrorMessage`. */
  getErrorMessage?: (error: unknown) => string
}

/** Divide `items` em blocos de no máximo `size`. */
export function chunkIds<T>(items: readonly T[], size: number = BULK_MAX_IDS): T[][] {
  const n = Math.max(1, Math.floor(size))
  const out: T[][] = []
  for (let i = 0; i < items.length; i += n) out.push(items.slice(i, i + n))
  return out
}

type ItemOf<R> = R extends { items?: ReadonlyArray<infer I> } ? I : never

/**
 * Chama um endpoint de lote em blocos de até 500 ids, UM bloco por vez (o
 * backend faz um commit por lote), e agrega `{processed, updated|deleted,
 * unchanged, errors, items}`.
 *
 * - Falha do pedido inteiro de um bloco (rede, 403, 422…) NÃO interrompe os
 *   demais: cada id daquele bloco vira erro por item com o motivo (`code` do
 *   erro da API, ou `request_failed`). O resultado segue por item, as falhas
 *   ficam selecionadas e "Tentar as que falharam" funciona.
 * - `signal` abortado: os blocos ainda não enviados voltam em `skipped`.
 * - O `id` dos erros do servidor é normalizado para o tipo dos ids enviados
 *   (o backend às vezes devolve `number | string`).
 *
 * @example
 *   const out = await runChunkedBulk(ids, (chunk) => api.bulkPauseIntegrations(chunk))
 *   const result = chunkedToBulkResult(ids, out) // → BulkResultNotice
 */
export async function runChunkedBulk<Id extends string | number, R extends BulkEndpointResponse<unknown>>(
  ids: readonly Id[],
  call: (chunk: Id[], signal: AbortSignal | undefined) => Promise<R>,
  opts: RunChunkedBulkOptions = {},
): Promise<ChunkedBulkOutcome<Id, ItemOf<R>, R>> {
  const { signal, onProgress, getErrorMessage = defaultBulkErrorMessage } = opts
  const size = Math.min(BULK_MAX_IDS, Math.max(1, Math.floor(opts.chunkSize ?? BULK_MAX_IDS)))
  const numeric = ids.length > 0 && typeof ids[0] === "number"
  const normalizeId = (raw: number | string) => (numeric ? Number(raw) : String(raw)) as Id
  const outcome: ChunkedBulkOutcome<Id, ItemOf<R>, R> = {
    processed: 0,
    updated: 0,
    unchanged: 0,
    errors: [],
    items: [],
    responses: [],
    skipped: [],
  }
  let done = 0
  for (const chunk of chunkIds(ids, size)) {
    if (signal?.aborted) {
      outcome.skipped.push(...chunk)
      continue
    }
    try {
      const res = await call(chunk, signal)
      outcome.responses.push(res)
      outcome.processed += res.processed ?? chunk.length
      outcome.updated += (res.updated ?? 0) + (res.deleted ?? 0)
      outcome.unchanged += res.unchanged ?? 0
      for (const e of res.errors ?? []) outcome.errors.push({ id: normalizeId(e.id), code: e.code, message: e.message })
      if (res.items) outcome.items.push(...(res.items as ReadonlyArray<ItemOf<R>>))
    } catch (error) {
      const message = getErrorMessage(error)
      const rawCode = (error as { code?: unknown } | null)?.code
      const code = typeof rawCode === "string" && rawCode ? rawCode : BULK_REQUEST_FAILED
      outcome.processed += chunk.length
      outcome.errors.push(...chunk.map((id) => ({ id, code, message })))
    }
    done += chunk.length
    onProgress?.(done, ids.length)
  }
  return outcome
}

/**
 * Nenhum bloco chegou a ser aceito: o pedido foi recusado como um todo (ex.:
 * 400/403/422 que valem para qualquer bloco). Devolve o motivo para a tela
 * mostrar UMA vez (no diálogo/aviso) em vez de N falhas iguais; `null` se
 * algum bloco foi aceito.
 */
export function chunkedRequestError(outcome: Pick<ChunkedBulkOutcome<unknown, unknown, unknown>, "responses" | "errors">): string | null {
  if (outcome.responses.length > 0 || outcome.errors.length === 0) return null
  return outcome.errors[0].message
}

/**
 * Converte o agregado de `runChunkedBulk` no formato do `runBulk` (para o
 * `BulkResultNotice`): sucesso = enviados sem erro, falhas na ordem de `ids`.
 */
export function chunkedToBulkResult<Id>(
  ids: readonly Id[],
  outcome: { errors: ReadonlyArray<BulkItemError<Id>>; skipped?: ReadonlyArray<Id> },
): BulkResult<Id> {
  const failedIds = new Set(outcome.errors.map((e) => e.id))
  const skipped = new Set(outcome.skipped ?? [])
  const order = new Map(ids.map((id, i) => [id, i]))
  return {
    succeeded: ids.filter((id) => !failedIds.has(id) && !skipped.has(id)),
    failed: [...outcome.errors]
      .sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0))
      .map((e) => ({ id: e.id, error: e.message })),
    skipped: [...(outcome.skipped ?? [])],
  }
}
