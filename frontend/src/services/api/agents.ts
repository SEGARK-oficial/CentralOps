import { apiRequest, type ApiRequestOptions } from "./_core"

// ── Agentes de coleta instalados na rede do cliente ──────────

export type AgentState = "pending" | "online" | "silent" | "revoked"

/** Campo de medida nulo = o agente não informou. Nunca tratar como zero. */
export interface Agent {
  id: number
  organization_id: number
  organization_name: string
  name: string
  default_integration_id: number | null
  default_integration_name: string | null
  default_stream: string | null
  state: AgentState
  /** Só vem em `pending` com código vivo. */
  enroll_expires_at: string | null
  enrolled_at: string | null
  revoked_at: string | null
  last_seen_at: string | null
  last_event_at: string | null
  version: string | null
  hostname: string | null
  os_name: string | null
  arch: string | null
  remote_ip: string | null
  started_at: string | null
  events_per_min: number | null
  queue_bytes: number | null
  queue_capacity_bytes: number | null
  oldest_batch_age_s: number | null
  /** Acumulado desde `started_at`; zera quando o agente reinicia. */
  dropped_events: number | null
  last_drop_at: string | null
  source_count: number
  created_at: string
}

/** Equipamento que mandou eventos ao agente sem fonte nem integração padrão. */
export interface AgentUnknownSource {
  peer: string
  transport: "udp" | "tcp" | "tls"
  events: number
  last_seen_at: string
}

export interface AgentDetail extends Agent {
  unknown_sources: AgentUnknownSource[]
}

export interface AgentCreate {
  name: string
  organization_id: number
  default_integration_id?: number
  default_stream?: string
}

export interface AgentUpdate {
  name?: string
  default_integration_id?: number | null
  default_stream?: string | null
}

export interface AgentEnrollCode {
  enroll_code: string
  enroll_expires_at: string
}

export interface AgentCreated extends AgentEnrollCode {
  agent: Agent
}

type Signal = Pick<ApiRequestOptions, "signal">

export async function listAgents(organizationId?: number | null, options?: Signal): Promise<Agent[]> {
  const qs = organizationId ? `?organization_id=${encodeURIComponent(organizationId)}` : ""
  return apiRequest<Agent[]>(`/agents${qs}`, options)
}

export async function getAgent(id: number, options?: Signal): Promise<AgentDetail> {
  return apiRequest<AgentDetail>(`/agents/${encodeURIComponent(id)}`, options)
}

export async function createAgent(payload: AgentCreate): Promise<AgentCreated> {
  return apiRequest<AgentCreated>("/agents", { method: "POST", body: JSON.stringify(payload) })
}

export async function updateAgent(id: number, payload: AgentUpdate): Promise<Agent> {
  return apiRequest<Agent>(`/agents/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(payload) })
}

/** Serve para reinstalar e para reativar um agente revogado. */
export async function createAgentEnrollCode(id: number): Promise<AgentEnrollCode> {
  return apiRequest<AgentEnrollCode>(`/agents/${encodeURIComponent(id)}/enroll-code`, { method: "POST" })
}

export async function revokeAgent(id: number): Promise<Agent> {
  return apiRequest<Agent>(`/agents/${encodeURIComponent(id)}/revoke`, { method: "POST" })
}

export async function deleteAgent(id: number): Promise<void> {
  await apiRequest<void>(`/agents/${encodeURIComponent(id)}`, { method: "DELETE" })
}
