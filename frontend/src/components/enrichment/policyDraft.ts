import type { EnrichmentRule } from "@/services/api"

/** Chave do rascunho. Por POLÍTICA: dois rascunhos não podem se misturar. */
function draftKey(policyId: string): string {
  return `centralops:enrich:policy-draft:${policyId}`
}

export interface StoredDraft {
  rules: EnrichmentRule[]
  /** Versão a partir da qual o rascunho foi feito. */
  baseVersionId: string | null
  commitMessage?: string
  savedAt: number
}

export function readDraft(policyId: string): StoredDraft | null {
  try {
    const raw = window.localStorage.getItem(draftKey(policyId))
    if (!raw) return null
    const parsed = JSON.parse(raw) as StoredDraft
    if (!Array.isArray(parsed.rules)) return null
    return parsed
  } catch {
    // Armazenamento indisponível (janela privada, cota) não pode impedir a
    // edição: sem rascunho o editor volta a se comportar como o modal antigo.
    return null
  }
}

export function writeDraft(policyId: string, draft: StoredDraft): void {
  try {
    window.localStorage.setItem(draftKey(policyId), JSON.stringify(draft))
  } catch {
    /* idem */
  }
}

export function clearDraft(policyId: string): void {
  try {
    window.localStorage.removeItem(draftKey(policyId))
  } catch {
    /* idem */
  }
}
