import { useEffect, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"

export interface OrgOption {
  id: number
  name: string
}

/** Nome da organização; sem nome visível, o id (nunca um campo vazio). */
export function useOrgName(organizations: OrgOption[]): (id: number) => string {
  const { t } = useTranslation("enrichment")
  return useMemo(() => {
    const names = new Map(organizations.map((o) => [o.id, o.name]))
    return (id: number) => names.get(id) ?? t("tables.org", { id })
  }, [organizations, t])
}

/** Recorte pelo filtro global do topo. `null` = todas as organizações. */
export function inScope(
  row: { organization_id: number; shared_organization_ids?: number[] },
  orgId: number | null,
): boolean {
  if (orgId == null) return true
  return row.organization_id === orgId || (row.shared_organization_ids ?? []).includes(orgId)
}

interface ScopedOrgArgs {
  organizations: OrgOption[]
  /** Filtro global do topo; `null` = todas. */
  selectedOrgId: number | null
  /** Escolha feita nesta página, quando o topo está em "todas". */
  pickedOrgId?: number | null
  onPickOrg?: (id: number) => void
}

/**
 * De qual organização um painel de UMA organização fala.
 *
 * O filtro do topo manda. Só quando ele está em "todas" o painel pergunta, e aí
 * começa pela primeira em vez de tomar 422 por falta de organização.
 */
export function useScopedOrg({
  organizations,
  selectedOrgId,
  pickedOrgId,
  onPickOrg,
}: ScopedOrgArgs): { orgId: number | null; pick: (id: number) => void; canPick: boolean } {
  const [localPick, setLocalPick] = useState<number | null>(null)
  const picked = pickedOrgId !== undefined ? pickedOrgId : localPick
  const valid = picked != null && organizations.some((o) => o.id === picked)
  return {
    orgId: selectedOrgId ?? (valid ? picked : (organizations[0]?.id ?? null)),
    pick: onPickOrg ?? setLocalPick,
    canPick: selectedOrgId == null && organizations.length > 1,
  }
}

/**
 * "Atualizar" do cabeçalho alcança os painéis que carregam sozinhos.
 *
 * Não entra nas dependências do recurso de propósito: trocar de organização
 * descarta o que está na tela (é de outro cliente), atualizar mantém.
 */
export function useRefetchOn(token: number, refetch: () => void): void {
  const seen = useRef(token)
  const latest = useRef(refetch)
  latest.current = refetch
  useEffect(() => {
    if (seen.current === token) return
    seen.current = token
    latest.current()
  }, [token])
}
