import { describe, expect, it } from "vitest"
import { AGENT_FILTERS, formatAge, formatBytes, hasRecentLoss, hostNetwork, matchesFilter, needsAttention, networkHasAddress, sortAgents } from "../agentModel"
import { makeAgent, makePendingAgent, minutesAgo } from "./agentFixtures"

describe("agentModel", () => {
  it("pede atenção quem está sem sinal ou perdeu eventos há pouco", () => {
    expect(needsAttention(makeAgent({ state: "silent" }))).toBe(true)
    expect(needsAttention(makeAgent({ dropped_events: 5, last_drop_at: minutesAgo(10) }))).toBe(true)
    // Perda sem data: tratar como antiga esconderia um problema.
    expect(needsAttention(makeAgent({ dropped_events: 5, last_drop_at: null }))).toBe(true)
  })

  it("não pede atenção por perda antiga, zero, sem dado ou agente revogado", () => {
    expect(needsAttention(makeAgent({ dropped_events: 5, last_drop_at: minutesAgo(25 * 60) }))).toBe(false)
    expect(needsAttention(makeAgent({ dropped_events: 0 }))).toBe(false)
    expect(needsAttention(makeAgent({ dropped_events: null }))).toBe(false)
    expect(hasRecentLoss(makeAgent({ state: "revoked", dropped_events: 5, last_drop_at: minutesAgo(1) }))).toBe(false)
  })

  it("ordena: sem sinal, perdendo eventos, no ar, aguardando, revogado; depois por nome", () => {
    const agents = [
      makeAgent({ id: 1, name: "Z revogado", state: "revoked" }),
      makePendingAgent({ id: 2, name: "Aguardando" }),
      makeAgent({ id: 3, name: "B no ar" }),
      makeAgent({ id: 4, name: "A no ar" }),
      makeAgent({ id: 5, name: "Perdendo", dropped_events: 9, last_drop_at: minutesAgo(1) }),
      makeAgent({ id: 6, name: "Mudo", state: "silent" }),
    ]
    expect(sortAgents(agents).map((a) => a.id)).toEqual([6, 5, 4, 3, 2, 1])
    expect(agents.map((a) => a.id)).toEqual([1, 2, 3, 4, 5, 6])
  })

  it("todo agente cai em 'Todos' e no filtro do próprio estado", () => {
    for (const state of ["online", "silent", "pending", "revoked"] as const) {
      const hits = AGENT_FILTERS.filter((f) => matchesFilter(makeAgent({ state }), f))
      expect(hits).toEqual(state === "silent" ? ["all", "attention", "silent"] : ["all", state])
    }
  })

  it("formata tamanho e idade na língua do usuário", () => {
    expect(formatBytes(0)).toBe("0 B")
    expect(formatBytes(512 * 1024 ** 2)).toBe("512 MiB")
    expect(formatBytes(1.5 * 1024 ** 3)).toBe("1,5 GiB")
    expect(formatAge(3)).toMatch(/^3\s?s/)
    expect(formatAge(340)).toMatch(/^5\s?min/)
    expect(formatAge(4200)).toMatch(/^1\s?h/)
    expect(formatAge(3 * 86400)).toMatch(/^3\s?d/)
  })

  it("diz se um IP cai na rede de uma fonte", () => {
    expect(networkHasAddress("10.0.5.0/24", "10.0.5.7")).toBe(true)
    expect(networkHasAddress("10.0.5.0/24", "10.0.6.7")).toBe(false)
    expect(networkHasAddress("0.0.0.0/0", "10.0.6.7")).toBe(true)
    expect(networkHasAddress("203.0.113.0/24", "203.0.113.9")).toBe(true)
    expect(networkHasAddress("10.0.5.7", "10.0.5.7")).toBe(true)
    expect(networkHasAddress("2001:db8::1/128", "2001:db8::1")).toBe(true)
    expect(networkHasAddress("2001:db8::/32", "10.0.0.1")).toBe(false)
    expect(hostNetwork("10.0.0.9")).toBe("10.0.0.9/32")
    expect(hostNetwork("2001:db8::1")).toBe("2001:db8::1/128")
  })
})
