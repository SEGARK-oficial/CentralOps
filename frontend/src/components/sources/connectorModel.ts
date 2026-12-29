/** Regras puras do editor de conector REST (rascunho ↔ definição do backend). */
import type { RestAuth, RestAuthType, RestPaginationType, RestSpec, RestStream } from "@/services/api"
import type { AuthUser } from "@/types"

export const AUTH_TYPES: readonly RestAuthType[] = ["bearer", "header", "query", "basic", "oauth2_client_credentials", "none"]
export const PAGINATION_TYPES: readonly RestPaginationType[] = ["none", "page", "offset", "cursor", "link_header", "next_url"]
export const SLUG_RE = /^[a-z][a-z0-9_]{1,40}$/

/** Escrever vale para todos os clientes: além das permissões, o backend exige escopo global. */
export function canManageConnectors(user: Pick<AuthUser, "permissions" | "organization_id" | "is_global" | "role"> | null): boolean {
  if (!user) return false
  const global = user.is_global === true || (user.role === "admin" && user.organization_id == null)
  return global && user.permissions.includes("mapping.write") && user.permissions.includes("integration.write")
}

export function newStream(name: string): RestStream {
  return {
    name,
    description: "",
    path: "/",
    query: {},
    records_path: "@",
    id_path: null,
    pagination: { type: "none", page_size: 100, first_page: 1 },
    cursor: null,
    schedule_seconds: 300,
    ocsf_class_uid: 0,
  }
}

export function emptySpec(): RestSpec {
  return { auth: { type: "bearer" }, headers: {}, base_url_example: "", streams: [newStream("events")] }
}

/** Trocar o tipo zera o que era do outro: sobra de campo viraria definição enganosa. */
export function authOf(type: RestAuthType): RestAuth {
  if (type === "header") return { type, name: "Authorization", prefix: "Bearer " }
  if (type === "query") return { type, name: "api_key" }
  if (type === "oauth2_client_credentials") return { type, token_path: "/oauth/token", scope: null, separate_host: false }
  return { type }
}

export interface CredentialField {
  key: string
  secret: boolean
}

/** Campos que a prévia pede — os mesmos do cadastro da integração. */
export function credentialFields(auth: RestAuth): CredentialField[] {
  const url = { key: "base_url", secret: false }
  switch (auth.type) {
    case "none":
      return [url]
    case "basic":
      return [url, { key: "username", secret: false }, { key: "password", secret: true }]
    case "oauth2_client_credentials":
      return [
        url,
        ...(auth.separate_host ? [{ key: "auth_url", secret: false }] : []),
        { key: "client_id", secret: false },
        { key: "client_secret", secret: true },
      ]
    default:
      return [url, { key: "api_token", secret: true }]
  }
}

/** `chave=valor` por linha ↔ objeto. Linha sem `=` fica com valor vazio. */
export function parsePairs(text: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const line of text.split("\n")) {
    if (!line.trim()) continue
    const at = line.indexOf("=")
    const key = (at < 0 ? line : line.slice(0, at)).trim()
    if (key) out[key] = at < 0 ? "" : line.slice(at + 1).trim()
  }
  return out
}

export function formatPairs(pairs: Record<string, string>): string {
  return Object.entries(pairs).map(([k, v]) => `${k}=${v}`).join("\n")
}

/** Campo vazio vai como `null`: o backend valida formato só do que existe. */
export function cleanSpec(spec: RestSpec): RestSpec {
  const orNull = (v?: string | null) => (v && v.trim() ? v.trim() : null)
  return {
    ...spec,
    auth: {
      ...spec.auth,
      name: orNull(spec.auth.name),
      token_path: orNull(spec.auth.token_path),
      scope: orNull(spec.auth.scope),
    },
    streams: spec.streams.map((s) => {
      const type = s.pagination.type
      const withParam = type === "page" || type === "offset" || type === "cursor"
      return {
        ...s,
        name: s.name.trim(),
        path: s.path.trim(),
        records_path: orNull(s.records_path) ?? "@",
        id_path: orNull(s.id_path),
        pagination: {
          ...s.pagination,
          param: withParam ? orNull(s.pagination.param) : null,
          size_param: orNull(s.pagination.size_param),
          next_path: type === "cursor" || type === "next_url" ? orNull(s.pagination.next_path) : null,
        },
      }
    }),
  }
}
