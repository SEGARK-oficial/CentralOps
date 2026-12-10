import { ADMIN_REDIRECT_PATH, apiRequest } from "./_core"
import type { ApiRequestOptions } from "./_core"
import type {
  OcsfCompliance,
  OcsfEnforcementMode,
  OcsfPolicy,
  OcsfPolicyBulkResponse,
} from "@/types"

// ── OCSF governance — admin ────────────────────────────────────
export async function listOcsfPolicies(options?: Pick<ApiRequestOptions, "signal">) {
  return apiRequest<OcsfPolicy[]>("/ocsf/policies", {
    ...options,
    forbiddenRedirectTo: ADMIN_REDIRECT_PATH,
  })
}

/** Grava o modo explícito da organização (auditado com antes/depois). */
export async function setOcsfPolicy(orgId: number, enforcementMode: OcsfEnforcementMode) {
  return apiRequest<OcsfPolicy>(`/ocsf/policies/${encodeURIComponent(orgId)}`, {
    method: "PUT",
    body: JSON.stringify({ enforcement_mode: enforcementMode }),
  })
}

/** Volta a organização ao padrão global (remove a linha explícita; idempotente). */
export async function resetOcsfPolicy(orgId: number) {
  return apiRequest<OcsfPolicy>(`/ocsf/policies/${encodeURIComponent(orgId)}`, {
    method: "DELETE",
  })
}

/**
 * Mesmo modo para N organizações. `enforcementMode: null` = voltar ao padrão
 * global. Erro por item: `not_found`.
 */
export async function bulkSetOcsfPolicies(
  organizationIds: number[],
  enforcementMode: OcsfEnforcementMode | null,
) {
  return apiRequest<OcsfPolicyBulkResponse>("/ocsf/policies/bulk", {
    method: "POST",
    body: JSON.stringify({ organization_ids: organizationIds, enforcement_mode: enforcementMode }),
  })
}

export interface OcsfComplianceParams {
  /** `organization` acrescenta `organizations[]` (agregado por organização). */
  groupBy?: "organization"
  sort?: "invalid_desc" | "invalid_asc" | "name"
}

export async function getOcsfCompliance(
  params?: OcsfComplianceParams,
  options?: Pick<ApiRequestOptions, "signal">,
) {
  const qs = new URLSearchParams()
  if (params?.groupBy) qs.set("group_by", params.groupBy)
  if (params?.sort) qs.set("sort", params.sort)
  const q = qs.toString()
  return apiRequest<OcsfCompliance>(`/ocsf/compliance${q ? `?${q}` : ""}`, {
    ...options,
    forbiddenRedirectTo: ADMIN_REDIRECT_PATH,
  })
}
