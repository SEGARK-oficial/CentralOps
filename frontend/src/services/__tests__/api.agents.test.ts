import { afterEach, describe, expect, it, vi } from "vitest"
import * as api from "@/services/api"

function mockFetch(body: unknown, status = 200) {
  const fetchMock = vi.fn().mockResolvedValue({ ok: status < 400, status, json: async () => body, headers: new Headers() } as unknown as Response)
  vi.stubGlobal("fetch", fetchMock)
  return () => {
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    return `${init.method ?? "GET"} ${url.replace(/^.*\/api/, "/api")}`
  }
}

afterEach(() => vi.unstubAllGlobals())

describe("api de agentes", () => {
  it.each([
    [() => api.listAgents(), "GET /api/agents"],
    [() => api.listAgents(3), "GET /api/agents?organization_id=3"],
    [() => api.getAgent(7), "GET /api/agents/7"],
    [() => api.createAgent({ name: "Matriz", organization_id: 3 }), "POST /api/agents"],
    [() => api.updateAgent(7, { name: "Filial" }), "PATCH /api/agents/7"],
    [() => api.createAgentEnrollCode(7), "POST /api/agents/7/enroll-code"],
    [() => api.revokeAgent(7), "POST /api/agents/7/revoke"],
    [() => api.deleteAgent(7), "DELETE /api/agents/7"],
    [() => api.listSyslogSourcesByAgent(7), "GET /api/syslog/sources?agent_id=7"],
  ])("chama a rota do contrato (%#)", async (call, expected) => {
    const called = mockFetch([])
    await call()
    expect(called()).toBe(expected)
  })

  it("entrega o código do erro para a tela decidir a frase", async () => {
    mockFetch({ error: { code: "agents.has_sources", message: "há fontes" }, detail: "há fontes" }, 409)
    await expect(api.deleteAgent(7)).rejects.toMatchObject({ statusCode: 409, code: "agents.has_sources" })
  })
})
