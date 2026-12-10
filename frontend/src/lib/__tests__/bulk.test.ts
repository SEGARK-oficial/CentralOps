import { BULK_MAX_IDS, chunkIds, chunkedToBulkResult, runBulk, runChunkedBulk } from "@/lib/bulk"

function deferred<T = void>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe("runBulk", () => {
  it("falha parcial: separa sucesso e falha por id, na ordem de entrada, sem rejeitar", async () => {
    const result = await runBulk(["a", "b", "c", "d"], async (id) => {
      if (id === "b") throw new Error("Sem permissão")
      if (id === "d") throw "texto cru"
    })
    expect(result.succeeded).toEqual(["a", "c"])
    expect(result.failed).toEqual([
      { id: "b", error: "Sem permissão" },
      { id: "d", error: "texto cru" },
    ])
    expect(result.skipped).toEqual([])
  })

  it("respeita a concorrência (nunca mais que N em voo)", async () => {
    let inFlight = 0
    let peak = 0
    const ids = Array.from({ length: 10 }, (_, i) => i)
    const result = await runBulk(
      ids,
      async () => {
        inFlight += 1
        peak = Math.max(peak, inFlight)
        await new Promise((r) => setTimeout(r, 5))
        inFlight -= 1
      },
      { concurrency: 3 },
    )
    expect(peak).toBe(3)
    expect(result.succeeded).toEqual(ids)
  })

  it("padrão de concorrência é 4", async () => {
    const gates = Array.from({ length: 6 }, () => deferred())
    let started = 0
    const p = runBulk([0, 1, 2, 3, 4, 5], async (i) => {
      started += 1
      await gates[i].promise
    })
    await Promise.resolve()
    expect(started).toBe(4)
    gates.forEach((g) => g.resolve())
    await p
    expect(started).toBe(6)
  })

  it("abort: não inicia novos; os não executados voltam em skipped", async () => {
    const controller = new AbortController()
    const gates = [deferred(), deferred(), deferred(), deferred()]
    const p = runBulk(
      [0, 1, 2, 3],
      async (i, signal) => {
        expect(signal).toBe(controller.signal)
        await gates[i].promise
      },
      { concurrency: 2, signal: controller.signal },
    )
    controller.abort()
    gates[0].resolve()
    gates[1].resolve()
    const result = await p
    expect(result.succeeded).toEqual([0, 1])
    expect(result.skipped).toEqual([2, 3])
  })

  it("onProgress conta concluídos", async () => {
    const progress: number[] = []
    await runBulk([1, 2, 3], async () => {}, { onProgress: (done) => progress.push(done) })
    expect(progress).toEqual([1, 2, 3])
  })

  it("lista vazia resolve sem chamar fn", async () => {
    const fn = vi.fn()
    expect(await runBulk([], fn)).toEqual({ succeeded: [], failed: [], skipped: [] })
    expect(fn).not.toHaveBeenCalled()
  })
})

describe("runChunkedBulk", () => {
  const range = (n: number, from = 1) => Array.from({ length: n }, (_, i) => i + from)

  it("chunkIds divide em blocos de no máximo N", () => {
    expect(chunkIds(range(5), 2)).toEqual([[1, 2], [3, 4], [5]])
    expect(chunkIds([], 2)).toEqual([])
    expect(chunkIds(range(1001)).map((c) => c.length)).toEqual([500, 500, 1])
  })

  it("1.201 ids → 3 pedidos de no máximo 500, um por vez, e agrega os contadores", async () => {
    const ids = range(1201)
    let inFlight = 0
    let peak = 0
    const call = vi.fn(async (chunk: number[]) => {
      inFlight += 1
      peak = Math.max(peak, inFlight)
      await Promise.resolve()
      inFlight -= 1
      // O servidor recusa o pedido inteiro acima do teto.
      if (chunk.length > BULK_MAX_IDS) throw Object.assign(new Error("422"), { code: "validation_error" })
      return {
        processed: chunk.length,
        updated: chunk.length - 1,
        unchanged: 0,
        errors: [{ id: String(chunk[0]), code: "not_found", message: "Não encontrada" }],
        items: chunk.slice(1).map((id) => ({ id })),
      }
    })
    const out = await runChunkedBulk(ids, call)
    expect(call.mock.calls.map(([chunk]) => chunk.length)).toEqual([500, 500, 201])
    expect(peak).toBe(1)
    expect(out.processed).toBe(1201)
    expect(out.updated).toBe(1198)
    // id do servidor vem como texto e é normalizado para o tipo enviado.
    expect(out.errors.map((e) => e.id)).toEqual([1, 501, 1001])
    expect(out.items).toHaveLength(1198)
    expect(out.responses).toHaveLength(3)
  })

  it("soma `deleted` como alterados (exclusão de queries)", async () => {
    const out = await runChunkedBulk(range(3), async (chunk) => ({ processed: chunk.length, deleted: 2, errors: [] }))
    expect(out.updated).toBe(2)
  })

  it("falha do bloco inteiro vira falha por item com o motivo e não interrompe os demais", async () => {
    const ids = range(5)
    const out = await runChunkedBulk(
      ids,
      async (chunk) => {
        if (chunk[0] === 3) throw Object.assign(new Error("Sem permissão"), { code: "forbidden" })
        return { processed: chunk.length, updated: chunk.length, unchanged: 0, errors: [] }
      },
      { chunkSize: 2 },
    )
    expect(out.errors).toEqual([
      { id: 3, code: "forbidden", message: "Sem permissão" },
      { id: 4, code: "forbidden", message: "Sem permissão" },
    ])
    expect(out.processed).toBe(5)
    expect(chunkedToBulkResult(ids, out)).toEqual({
      succeeded: [1, 2, 5],
      failed: [
        { id: 3, error: "Sem permissão" },
        { id: 4, error: "Sem permissão" },
      ],
      skipped: [],
    })
  })

  it("erro sem código usa `request_failed`; signal abortado devolve o resto em skipped", async () => {
    const controller = new AbortController()
    const out = await runChunkedBulk(
      range(6),
      async (chunk) => {
        if (chunk[0] === 1) throw new Error("rede")
        controller.abort()
        return { processed: chunk.length, updated: chunk.length, errors: [] }
      },
      { chunkSize: 2, signal: controller.signal },
    )
    expect(out.errors[0]).toEqual({ id: 1, code: "request_failed", message: "rede" })
    expect(out.skipped).toEqual([5, 6])
    expect(chunkedToBulkResult(range(6), out).succeeded).toEqual([3, 4])
  })
})
