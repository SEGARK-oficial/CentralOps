import type { Agent, AgentState } from "@/services/api"
import { formatNumber, parseApiDate } from "@/lib/intl"

/** Perda mais velha que isto fica registrada, mas deixa de pedir ação. */
const RECENT_DROP_MS = 24 * 60 * 60 * 1000

export const AGENT_FILTERS = ["all", "attention", "online", "silent", "pending", "revoked"] as const
export type AgentFilter = (typeof AGENT_FILTERS)[number]

/** Perdeu eventos há pouco. Sem data da perda, vale como recente: calar seria pior. */
export function hasRecentLoss(agent: Agent, now: number = Date.now()): boolean {
  if (agent.state === "revoked" || !agent.dropped_events) return false
  const at = parseApiDate(agent.last_drop_at)
  return at === null || now - at.getTime() <= RECENT_DROP_MS
}

export function needsAttention(agent: Agent, now: number = Date.now()): boolean {
  return agent.state === "silent" || hasRecentLoss(agent, now)
}

/** O mesmo predicado conta a opção do filtro e filtra a lista: os dois não divergem. */
export function matchesFilter(agent: Agent, filter: AgentFilter, now: number = Date.now()): boolean {
  if (filter === "all") return true
  if (filter === "attention") return needsAttention(agent, now)
  return agent.state === filter
}

const STATE_ORDER: Record<AgentState, number> = { silent: 0, online: 1, pending: 2, revoked: 3 }

/** Primeiro o que pede ação; o revogado, que está parado de propósito, no fim. */
export function sortAgents(agents: Agent[], now: number = Date.now()): Agent[] {
  const rank = (a: Agent) => (needsAttention(a, now) ? STATE_ORDER[a.state] : 10 + STATE_ORDER[a.state])
  return [...agents].sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name))
}

/** Os números são de um sinal antigo, não de agora. */
export function hasStaleNumbers(agent: Agent): boolean {
  return agent.state === "silent" || agent.state === "revoked"
}

const BYTE_UNITS = ["B", "KiB", "MiB", "GiB", "TiB"]

export function formatBytes(bytes: number): string {
  let value = bytes
  let unit = 0
  while (value >= 1024 && unit < BYTE_UNITS.length - 1) {
    value /= 1024
    unit += 1
  }
  return `${formatNumber(value, { maximumFractionDigits: value < 10 ? 1 : 0 })} ${BYTE_UNITS[unit]}`
}

/** "3 s", "5 min", "2 h", "4 dias", na língua do usuário. */
export function formatAge(seconds: number): string {
  const [value, unit] =
    seconds < 60
      ? [seconds, "second"]
      : seconds < 3600
        ? [seconds / 60, "minute"]
        : seconds < 86400
          ? [seconds / 3600, "hour"]
          : [seconds / 86400, "day"]
  return formatNumber(Math.floor(value), { style: "unit", unit, unitDisplay: "short" })
}

function ipv4ToInt(ip: string): number | null {
  const parts = ip.split(".")
  if (parts.length !== 4) return null
  let out = 0
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part) || Number(part) > 255) return null
    out = out * 256 + Number(part)
  }
  return out
}

/** Diz se o endereço cai na rede. IPv6 só por igualdade: quem decide é o servidor. */
export function networkHasAddress(cidr: string, ip: string): boolean {
  const [network, bits] = cidr.split("/")
  if (network === ip) return true
  const net = ipv4ToInt(network)
  const addr = ipv4ToInt(ip)
  if (net === null || addr === null) return false
  const size = 2 ** (32 - Number(bits ?? 32))
  return Math.floor(net / size) === Math.floor(addr / size)
}

export function hostNetwork(ip: string): string {
  return `${ip}/${ip.includes(":") ? 128 : 32}`
}
