import { runBulk } from "@/lib/bulk"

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
