import type { Agent, AgentDetail } from "@/services/api"

export const minutesAgo = (n: number) => new Date(Date.now() - n * 60_000).toISOString()
export const minutesAhead = (n: number) => new Date(Date.now() + n * 60_000).toISOString()

export function makeAgent(overrides: Partial<Agent> = {}): Agent {
  return {
    id: 7,
    organization_id: 3,
    organization_name: "Cliente A",
    name: "Matriz",
    default_integration_id: null,
    default_integration_name: null,
    default_stream: null,
    state: "online",
    enroll_expires_at: null,
    enrolled_at: "2026-12-01T10:00:00Z",
    revoked_at: null,
    last_seen_at: minutesAgo(1),
    last_event_at: minutesAgo(1),
    version: "0.1.0",
    hostname: "coletor-01",
    os_name: "Debian GNU/Linux 12 (bookworm)",
    arch: "amd64",
    remote_ip: "10.0.0.5",
    started_at: "2026-12-01T10:00:00Z",
    events_per_min: 1234,
    queue_bytes: 0,
    queue_capacity_bytes: 1024 ** 3,
    oldest_batch_age_s: null,
    dropped_events: 0,
    last_drop_at: null,
    source_count: 0,
    created_at: "2026-12-01T09:00:00Z",
    ...overrides,
  }
}

/** Agente criado e ainda não instalado: nada foi medido. */
export function makePendingAgent(overrides: Partial<Agent> = {}): Agent {
  return makeAgent({
    state: "pending",
    enroll_expires_at: minutesAhead(47),
    enrolled_at: null,
    last_seen_at: null,
    last_event_at: null,
    version: null,
    hostname: null,
    os_name: null,
    arch: null,
    remote_ip: null,
    started_at: null,
    events_per_min: null,
    queue_bytes: null,
    queue_capacity_bytes: null,
    dropped_events: null,
    ...overrides,
  })
}

export function makeDetail(overrides: Partial<AgentDetail> = {}): AgentDetail {
  const { unknown_sources = [], ...agent } = overrides
  return { ...makeAgent(agent), unknown_sources }
}
