/**
 * Modelo da Governança OCSF: uma linha por ORGANIZAÇÃO juntando a política
 * (`GET /ocsf/policies`: modo efetivo, herdado ou explícito, autoria) com a
 * evidência agregada (`GET /ocsf/compliance?group_by=organization`).
 *
 * Duas medidas, que não se misturam:
 * - `rate`: verificados, inválidos e motivos em N dias, em QUALQUER modo. Sem
 *   evento verificado não há taxa (a tela diz isso, não "0%").
 * - `invalid`: o que está NA quarentena em 24 h. Só vale no modo `quarantine`
 *   com a validação ligada (`measured`); fora dele a tela diz que o modo não usa
 *   quarentena, em vez de um "0" que pareceria conformidade.
 */
import type {
  OcsfCompliance,
  OcsfComplianceItem,
  OcsfEnforcementMode,
  OcsfPolicy,
  OcsfPolicyActor,
} from "@/types"

export const OCSF_MODES: readonly OcsfEnforcementMode[] = ["tag_and_pass", "quarantine", "fail_closed"]

/** Janela padrão das contagens quando o backend não informa `window_hours`. */
export const DEFAULT_WINDOW_HOURS = 24

/** Janela padrão da taxa de inválidos quando o backend não informa `days`. */
export const DEFAULT_RATE_DAYS = 7

export interface OcsfRate {
  checked: number
  invalid: number
  /** Motivos mais frequentes primeiro. */
  reasons: Array<[reason: string, events: number]>
}

export function rateOf(source: Pick<OcsfComplianceItem, "checked" | "invalid" | "reasons"> | undefined): OcsfRate {
  return {
    checked: source?.checked ?? 0,
    invalid: source?.invalid ?? 0,
    reasons: Object.entries(source?.reasons ?? {}).sort(([ra, a], [rb, b]) => b - a || ra.localeCompare(rb)),
  }
}

export interface OcsfOrgRow {
  id: number
  name: string
  /** Modo efetivo (explícito ou herdado do padrão global). */
  mode: OcsfEnforcementMode
  /** `true` = herda o padrão global (não há linha explícita). */
  isDefault: boolean
  /** A contagem de inválidos é medição (validação ligada e modo quarentena). */
  measured: boolean
  integrations: number
  /** Soma de inválidos em quarentena na janela; só tem sentido com `measured`. */
  invalid: number
  /** Taxa de inválidos na janela em dias, medida em qualquer modo. */
  rate: OcsfRate
  /** Integrações da organização, mais inválidas primeiro. */
  integrationItems: OcsfComplianceItem[]
  updatedAt: string | null
  updatedBy: OcsfPolicyActor | null
}

export function isMeasured(validationEnabled: boolean, mode: OcsfEnforcementMode): boolean {
  return validationEnabled && mode === "quarantine"
}

/**
 * Junta políticas + agregados. Organizações sem integração (só na lista de
 * políticas) entram com 0 integrações; organizações só no agregado (raro:
 * corrida entre as duas leituras) entram com o modo do agregado.
 */
export function buildOrgRows(policies: OcsfPolicy[], compliance: OcsfCompliance | null): OcsfOrgRow[] {
  const validation = compliance?.validation_enabled ?? false
  const orgAgg = new Map((compliance?.organizations ?? []).map((o) => [o.organization_id, o]))
  const itemsByOrg = new Map<number, OcsfComplianceItem[]>()
  for (const item of compliance?.items ?? []) {
    if (item.organization_id == null) continue
    const list = itemsByOrg.get(item.organization_id) ?? []
    list.push(item)
    itemsByOrg.set(item.organization_id, list)
  }
  for (const list of itemsByOrg.values()) {
    list.sort(
      (a, b) =>
        (b.invalid ?? 0) - (a.invalid ?? 0) ||
        b.invalid_quarantined_24h - a.invalid_quarantined_24h ||
        (a.integration_name ?? "").localeCompare(b.integration_name ?? ""),
    )
  }

  const rows: OcsfOrgRow[] = []
  const seen = new Set<number>()
  for (const p of policies) {
    seen.add(p.organization_id)
    const agg = orgAgg.get(p.organization_id)
    const items = itemsByOrg.get(p.organization_id) ?? []
    rows.push({
      id: p.organization_id,
      name: p.organization_name ?? agg?.organization_name ?? `#${p.organization_id}`,
      // A política é a fonte do modo (é o que a ação altera).
      mode: p.enforcement_mode,
      isDefault: p.is_default,
      measured: isMeasured(validation, p.enforcement_mode),
      integrations: agg?.integrations ?? items.length,
      invalid: agg?.invalid_quarantined_24h ?? items.reduce((s, i) => s + i.invalid_quarantined_24h, 0),
      rate: rateOf(agg),
      integrationItems: items,
      updatedAt: p.updated_at ?? null,
      updatedBy: p.updated_by ?? null,
    })
  }
  for (const agg of compliance?.organizations ?? []) {
    if (seen.has(agg.organization_id)) continue
    rows.push({
      id: agg.organization_id,
      name: agg.organization_name ?? `#${agg.organization_id}`,
      mode: agg.enforcement_mode,
      isDefault: agg.is_default,
      measured: agg.measured,
      integrations: agg.integrations,
      invalid: agg.invalid_quarantined_24h,
      rate: rateOf(agg),
      integrationItems: itemsByOrg.get(agg.organization_id) ?? [],
      updatedAt: null,
      updatedBy: null,
    })
  }
  return rows.sort(compareOrgRows)
}

/** Mais inválidos na janela primeiro; depois o que está na quarentena e o nome. */
export function compareOrgRows(a: OcsfOrgRow, b: OcsfOrgRow): number {
  if (a.rate.invalid !== b.rate.invalid) return b.rate.invalid - a.rate.invalid
  if (a.measured !== b.measured) return a.measured ? -1 : 1
  if (a.measured && a.invalid !== b.invalid) return b.invalid - a.invalid
  return a.name.localeCompare(b.name)
}

export function actorLabel(actor: OcsfPolicyActor | null): string | null {
  if (!actor) return null
  return actor.display_name || actor.username || actor.email || null
}

/** Quarentena da integração filtrada pelos erros de validação (o que a contagem mede). */
export function validationQuarantineLink(integrationId: number): string {
  const qs = new URLSearchParams({ integration_id: String(integrationId), error_kind: "validate", status: "all" })
  return `/quarantine?${qs.toString()}`
}

/** Integrações com inválidos medidos nas organizações dadas. */
export function affectedIntegrations(rows: OcsfOrgRow[]): OcsfComplianceItem[] {
  return rows.flatMap((r) => (r.measured ? r.integrationItems.filter((i) => i.invalid_quarantined_24h > 0) : []))
}
