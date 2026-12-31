import type React from "react"

// Catálogo de plataformas é 100% plugin-driven (GET /providers/platforms é a
// fonte da verdade). Variantes-card como `sophos_partner`/`sophos_organization`
// e vendors novos entram sem editar este tipo. Por isso `string`
// em vez de uma union fechada — que ficava desatualizada e exigia cast mentiroso.
export type PlatformType = string

/**
 * Dialetos de query suportados pela plataforma. Cada fonte declara
 * o seu via QueryCapability; o catálogo vem de GET /providers/query-capabilities.
 */
export type QueryDialect = "opensearch_dsl" | "xdr_data_lake" | "fql" | "kql" | "lake_filter"

/** Modo de tradução do statement submetido. */
export type QuerySpecKind = "passthrough" | "sigma"
// backend já retorna os 4 papéis
export type UserRole = "viewer" | "operator" | "engineer" | "admin"
export type ScheduleTimeUnit = "minutes" | "hours" | "days" | "weeks"

// Sophos Partner Mode hierarchy. ``tenant`` is the legacy default (1 cred per
// integration). ``partner``/``organization`` unlock auto-discovery of children.
export type IntegrationKind = "partner" | "organization" | "tenant"
// "enterprise_required": backend Community (sem os módulos EE) recusou o sync.
// "license_required": módulos EE presentes, mas a licença não cobre a feature.
export type TenantSyncStatus =
  | "ok"
  | "partial"
  | "error"
  | "enterprise_required"
  | "license_required"
export type DiscoveredTenantStatus = "new" | "linked" | "stale"

/**
 * Estado de seleção de um tenant Partner (opt-in selection).
 * - `pending`   : descoberto mas ainda sem decisão (não materializa coleta).
 * - `approved`  : aprovado, child Integration ativa + ScheduleConfigs criados.
 * - `excluded`  : excluído (soft-delete; child desativada, histórico preservado).
 * - `stale`     : sumiu do último sync da Sophos; aguarda decisão.
 * - `detached`  : a organização foi desvinculada do parceiro (ADR-0017) e usa
 *                 chave própria; o sync não a toca até "vincular de novo".
 */
export type TenantSelectionState = "pending" | "approved" | "excluded" | "stale" | "detached"

export interface Organization {
  id: number
  name: string
  slug: string
  description?: string
  is_active: boolean
  integration_count: number
  // Sophos Partner Mode auto-onboarding fields.
  external_provider?: string | null
  external_id?: string | null
  auto_managed?: boolean
  iris_customer_id?: number | null
  partner_integration_id?: number | null
  created_at?: string | null
  updated_at?: string | null
}

export interface CreateOrganizationRequest {
  name: string
  slug?: string
  description?: string
}

export interface UpdateOrganizationRequest {
  name?: string
  description?: string
  is_active?: boolean
}

export interface Integration {
  id: number
  organization_id: number
  organization_name?: string
  name: string
  platform: PlatformType
  is_active: boolean
  is_authenticated: boolean
  auth_status: "healthy" | "degraded" | "error" | "unknown"
  last_checked_at?: string | null
  last_successful_check_at?: string | null
  last_error?: string
  // Sophos Partner Mode hierarchy + sync metadata.
  kind?: IntegrationKind
  parent_integration_id?: number | null
  external_id?: string | null
  id_type?: string | null
  data_geography?: string | null
  last_tenant_sync_at?: string | null
  tenant_sync_status?: TenantSyncStatus | null
  auto_managed?: boolean
  /** Partner-only: quando true, novos tenants descobertos são auto-aprovados. */
  auto_approve_new_tenants?: boolean
  /** Populated only for kind="partner"/"organization" listings. */
  children_count?: number | null
  client_id?: string
  region?: string
  tenant_id?: string
  /** Coluna genérica de vendor plugin-driven (ex.: Fonte do Azure, URL do NinjaOne). */
  base_url?: string | null
  manager_url?: string
  indexer_url?: string
  manager_api_username?: string
  indexer_username?: string
  manager_api_password_configured?: boolean
  indexer_password_configured?: boolean
  verify_ssl?: boolean
  capabilities: string[]
  created_at?: string | null
  updated_at?: string | null
  /** Coleta pausada pelo operador (`integration.pause`); cursor e credencial intactos. */
  collection_paused?: boolean
  collection_paused_at?: string | null
  /** `public_only`: só conecta em endereço da internet pública. */
  network_scope?: 'any' | 'public_only'
}

/** Erro por item dos endpoints de lote do backend (`{id, code, message}`). */
export interface ApiBulkItemError {
  id: number | string
  code: string
  message: string
}

/** Resposta de `POST /integrations/bulk/pause` e `/bulk/resume`. */
export interface IntegrationBulkPauseResponse {
  processed: number
  updated: number
  unchanged: number
  errors: ApiBulkItemError[]
  items: Integration[]
}

export interface CreateIntegrationRequest {
  organization_id: number
  name: string
  platform: PlatformType
  /** Defaults to "tenant" (legacy single-cred). Set "partner"/"organization" to
   *  bootstrap auto-discovery of child tenants under one Sophos credential. */
  kind?: IntegrationKind
  client_id?: string
  client_secret?: string
  region?: string
  manager_url?: string
  indexer_url?: string
  manager_api_username?: string
  manager_api_password?: string
  indexer_username?: string
  indexer_password?: string
  verify_ssl?: boolean
}

// ── Sophos Partner Mode — sync & discovery payloads ─────────────────

export interface DiscoveredTenant {
  external_id: string
  name: string
  region?: string | null
  data_geography?: string | null
  api_host?: string | null
  /** Legacy status (sync-tenants endpoint). New tenant-selection endpoint
   *  populates `selection_state` instead — UI prefers it when present. */
  status: DiscoveredTenantStatus
  linked_organization_id?: number | null
  linked_integration_id?: number | null
}

// ── Sophos Partner Mode — Tenant selection ───────────────────

/**
 * Snapshot Sophos por tenant + estado de seleção. Devolvido por
 * GET /integrations/{partner_id}/sophos-tenants.
 */
export interface SophosTenantItem {
  external_id: string
  name: string
  region?: string | null
  data_geography?: string | null
  api_host?: string | null
  selection_state: TenantSelectionState
  child_integration_id?: number | null
  /** Organização do tenant — também quando desvinculada (alvo do "vincular"). */
  organization_id?: number | null
  decided_by?: string | null
  decided_at?: string | null
  last_seen_at: string
}

export interface SophosTenantListResponse {
  items: SophosTenantItem[]
  total: number
  page: number
  size: number
  /** True quando `?refresh=true` forçou chamada Sophos `/partner/v1/tenants`. */
  fetched_live: boolean
  auto_approve_new_tenants: boolean
  last_tenant_sync_at?: string | null
  tenant_sync_status?: string | null
}

/**
 * Vincular / desvincular uma organização do parceiro Sophos (ADR-0017, EE).
 * GET/POST /organizations/{id}/partner[/detach|/attach].
 */
export type OrganizationPartnerMode = "partner" | "standalone" | "none"

export interface PartnerAttachCandidate {
  partner_integration_id: number
  partner_name: string
  external_id: string
  tenant_name?: string | null
  selection_state: TenantSelectionState
}

export interface OrganizationPartnerLink {
  organization_id: number
  mode: OrganizationPartnerMode
  integration_id?: number | null
  external_id?: string | null
  partner_integration_id?: number | null
  partner_name?: string | null
  attach_candidates: PartnerAttachCandidate[]
}

export interface PartnerDetachRequest {
  client_id: string
  client_secret: string
  /** Valida (inclusive o /whoami na Sophos) sem gravar nada. */
  dry_run?: boolean
}

export interface PartnerAttachRequest {
  partner_integration_id: number
  dry_run?: boolean
}

export interface PartnerLinkResult {
  action: string
  organization_id: number
  integration_id: number
  partner_integration_id: number
  external_id: string
  selection_state: TenantSelectionState
  dry_run: boolean
  /** Fontes de enriquecimento herdadas do parceiro que foram revogadas. */
  revoked_enrichment_sources: string[]
}

export interface SophosTenantSelectRequest {
  external_ids: string[]
  state: Extract<TenantSelectionState, "approved" | "excluded">
}

export interface SophosTenantSelectResponse {
  processed: number
  materialized: number
  deactivated: number
  pending: number
  errors: Array<{ external_id: string; reason: string }>
  /** True quando o backend Community (sem módulos EE) persistiu as decisões
   *  mas NÃO materializou/desativou nada. */
  enterprise_required?: boolean
  /** True quando os módulos EE existem mas a licença ativa não cobre a
   *  feature (ausente/expirada pós-grace/plano sem multi_tenant). */
  license_required?: boolean
}

export interface AutoApprovePolicyResponse {
  integration_id: number
  auto_approve_new_tenants: boolean
  updated_at: string
}

export interface PartnerSyncResult {
  integration_id: number
  discovered: number
  created: number
  linked: number
  deactivated: number
  errors: string[]
  started_at: string
  finished_at?: string | null
  status: TenantSyncStatus
}

export interface PartnerSyncStatus {
  integration_id: number
  tenant_sync_status?: TenantSyncStatus | null
  last_tenant_sync_at?: string | null
  lock_active: boolean
}

export interface UpdateIntegrationRequest {
  name?: string
  is_active?: boolean
  client_id?: string | null
  client_secret?: string | null
  region?: string | null
  base_url?: string | null
  tenant_id?: string | null
  // Manager é opcional no Wazuh — `null` revoga as credenciais (Indexer-only).
  manager_url?: string | null
  indexer_url?: string | null
  manager_api_username?: string | null
  manager_api_password?: string | null
  indexer_username?: string | null
  indexer_password?: string | null
  verify_ssl?: boolean
}

export interface IntegrationHealth {
  integration_id: number
  status: string
  details: Record<string, unknown>
  checked_at?: string | null
  manager_status?: string | null
  indexer_status?: string | null
}

// ── Health v2 ─────────────────────────────────────────────────────

export type HealthSeverity = "ok" | "warn" | "critical" | "unknown"

export interface HealthMetric {
  id: string
  label: string
  value: string | number | boolean
  unit?: string | null
  severity: HealthSeverity
  icon_id?: string | null
  hint?: string | null
  group?: string | null
}

export interface HealthResponse {
  schema_version: 2
  platform: string
  last_collection_at?: string | null
  last_success_at?: string | null
  metrics: HealthMetric[]
}

// ── Dashboard v2 ──────────────────────────────────────────────────

export type DashSeverity = "ok" | "warn" | "critical" | "info"

export interface KpiCard {
  id: string
  label: string
  value: string | number
  sub?: string | null
  icon_id?: string | null
  trend?: "up" | "down" | "flat" | null
  trend_value?: string | null
  severity?: DashSeverity | null
}

export interface BucketItem {
  id: string
  label: string
  value: number
  sub?: string | null
  severity?: DashSeverity | null
  href?: string | null
}

export interface BucketSection {
  id: string
  label: string
  items: BucketItem[]
  icon_id?: string | null
  empty_hint?: string | null
}

export interface DashboardSummaryV2 {
  schema_version: 2
  window: "24h" | "7d" | "30d"
  generated_at: string
  kpis: KpiCard[]
  top_buckets: BucketSection[]
  /** Contagens de escopo (ScopeSummary) — absorvidas do antigo shape v1. */
  organizations: {
    total: number
    active: number
  }
  /** Saúde/contagens de integrações (seção "Sources & Health"). */
  integrations: {
    total: number
    active: number
    authenticated: number
    by_platform: Record<string, number>
    health: {
      healthy: number
      degraded: number
      error: number
      unknown: number
      inactive: number
    }
    degraded_items: DashboardIntegrationIssueSummary[]
    comparison: DashboardIntegrationComparisonSummary
  }
}

// ── Provider Platforms ────────────────────────────────────────────

export interface AuthFieldRead {
  key: string
  label: string
  type: "string" | "secret" | "url" | "bool" | "select"
  required: boolean
  help_text?: string | null
  options?: string[] | null
}

// ── Filtros de coleta (descarte empurrado para a origem) ──────────────
//
// Metadado auto-descritivo declarado pelo plugin do vendor
// (`CollectorRegistration.filters` no backend). A tela renderiza a partir DESTE
// contrato — não há `switch (platform)` em lugar nenhum do frontend: um vendor
// novo que passe a declarar filtros aparece sozinho.

export type CollectionFilterFieldType = "int_range" | "enum" | "bool"

/** Valor que um filtro de coleta pode assumir, por `type`. */
export type CollectionFilterValue = number | string | boolean

export interface CollectionFilterFieldRead {
  key: string
  label: string
  type: CollectionFilterFieldType
  /**
   * O valor que NÃO filtra nada — garantido pelo backend
   * (`CollectionFilterField.__post_init__`). É o que permite à UI dizer
   * "sem filtro" com certeza e oferecer a volta em um clique.
   */
  default: CollectionFilterValue | null
  /** Obrigatórios quando `type === "int_range"`. */
  min?: number | null
  max?: number | null
  /** Obrigatório quando `type === "enum"`. */
  options?: string[] | null
  help_text?: string | null
  /**
   * Consequência de LIGAR o filtro. Precisa estar na tela ANTES do toggle: o
   * evento filtrado na origem nunca entra na plataforma (não aparece na captura
   * ao vivo, não gera campo novo no Drift Explorer, não fica disponível para uma
   * rota futura).
   */
  warning_text?: string | null
}

/**
 * `GET/PUT /integrations/{id}/collection-filters`.
 *
 * `filters` é `{stream: {key: valor}}` e só carrega o que de fato filtra — o GET
 * revalida contra a declaração atual do plugin e OMITE valor que não passa mais,
 * porque o coletor também o ignora. `available_filters` é o schema efetivo da
 * plataforma desta integração; stream sem filtro declarado não aparece em
 * nenhum dos dois.
 */
export interface IntegrationCollectionFilters {
  integration_id: number
  platform: string
  filters: Record<string, Record<string, CollectionFilterValue>>
  available_filters: Record<string, CollectionFilterFieldRead[]>
}

export interface StreamRead {
  stream: string
  schedule_seconds: number
  /**
   * Filtros que ESTE stream sabe empurrar para o fornecedor. Opcional para
   * tolerar um backend anterior à feature durante um deploy em andamento —
   * ausência é lida como "não filtra na origem", igual a lista vazia.
   */
  filters?: CollectionFilterFieldRead[]
}

export interface ProviderPlatformRead {
  platform: string
  display_name: string
  /** Categoria do catálogo (agrupa na galeria): "EDR / XDR", "Identity", etc. */
  category: string
  /** Descrição curta (self-describing pelo plugin do vendor). */
  description: string
  icon_id?: string | null
  docs_url?: string | null
  auth_fields: AuthFieldRead[]
  streams: StreamRead[]
  /** Suporta "Testar conexão" pré-save (o vendor declarou um probe). */
  supports_test?: boolean
  /** "pull" (poll de API, default) | "push" (fonte empurra p/ /api/ingest). */
  transport?: string
  /** Painel de onboarding de credencial (ex.: "aws_assume_role"). Vazio = só os campos. */
  auth_setup?: string
  /** "" | "partner" | "organization": card que cria um pai com filhas descobertas (Enterprise). */
  variant?: string
}

/** GET /providers/aws/role-setup — o que o cliente precisa para criar o papel. */
export interface AwsRoleSetup {
  organization_id: number
  /** Gerado pelo servidor, único por organização e imutável. */
  external_id: string
  trust_principal_arn: string | null
  principal_error: string | null
  template: Record<string, unknown>
  template_filename: string
}

/** Identidade AWS própria do CentralOps: quem assume os papéis dos clientes. */
export type AwsCollectorIdentitySource = "database" | "environment" | "none"
export type AwsEnvironmentSource = "env" | "profile" | "web_identity" | "container"

export interface AwsCollectorIdentity {
  source: AwsCollectorIdentitySource
  environment_source: AwsEnvironmentSource | null
  is_persisted: boolean
  /** Só a máscara (`AKIA…1234`); a chave inteira e a secret nunca voltam. */
  access_key_id_masked: string | null
  secret_configured: boolean
  principal_arn_override: string | null
  verified_arn: string | null
  verified_account_id: string | null
  verified_at: string | null
  last_check_at: string | null
  last_check_ok: boolean | null
  last_check_detail: string | null
  /** ARN que as trust policies dos clientes devem confiar. */
  trust_principal_arn: string | null
  trust_principal_error: string | null
  /** Integrações AWS em modo papel: param se o principal mudar. */
  role_mode_integrations: number
  assume_role_policy: Record<string, unknown>
  updated_at: string | null
}

export interface UpdateAwsCollectorIdentityRequest {
  access_key_id?: string
  secret_access_key?: string
  /** `""` limpa; ausente mantém. */
  principal_arn_override?: string
  confirm_principal_change?: boolean
}

export interface AwsCollectorIdentityTestRequest {
  access_key_id?: string
  secret_access_key?: string
}

export type AwsIdentityField = "access_key_id" | "secret_access_key" | "principal_arn_override"

export interface AwsCollectorIdentityTestResult {
  ok: boolean
  detail: string
  arn: string | null
  account_id: string | null
  field: AwsIdentityField | null
  latency_ms: number | null
}

export interface TestConnectionResponse {
  status: string
  details: Record<string, unknown>
}

export interface ProviderOperationError {
  code: string
  message: string
  integration_id?: number | null
  details?: Record<string, unknown>
}

/**
 * Produto licenciado retornado por GET /integrations/{id}/overview.
 * Presente SOMENTE quando platform=sophos AND kind=tenant AND parent_integration_id IS NOT NULL.
 *
 * Fonte: GET https://api.central.sophos.com/licenses/v1/licenses (Sophos Licensing API v1).
 */
export interface LicensedProduct {
  /** SKU code retornado pela Sophos (ex.: "CIXAXDR", "CIXAMTR-ADV-MSP", "CIXA-MSP"). */
  code: string
  /** Nome oficial do produto retornado pela Sophos (ex.: "Sophos XDR - User"). */
  label: string
  /**
   * Categoria coarse derivada pelo backend.  Útil para badges destacadas e
   * para responder "essa tenant pode coletar detections/cases?":
   *   "xdr"  → tenant pode usar /detections/v1/queries/detections
   *   "mdr"  → tenant pode usar /cases/v1/cases (Sophos MDR)
   *   null   → outro produto (Endpoint, Email, Encryption, hardware…)
   */
  category?: "xdr" | "mdr" | null
  /** Campos adicionais retornados pela API Sophos (quantity, dates, usage, …). */
  details: {
    type?: string | null
    quantity?: number | null
    unlimited?: boolean
    perpetual?: boolean
    startDate?: string | null
    endDate?: string | null
    usageCount?: number | null
    licenseIdentifier?: string | null
  } & Record<string, unknown>
}

export interface IntegrationOverview {
  integration: Integration
  health?: {
    status: string
    details: Record<string, unknown>
    manager_status?: string | null
    indexer_status?: string | null
  } | null
  /**
   * Lista de produtos licenciados do tenant Sophos child.
   * null  → integração não é um child tenant (seção não deve ser renderizada).
   * []    → é um child tenant mas a API não retornou produtos.
   */
  licensed_products?: LicensedProduct[] | null
}

export interface DashboardIntegrationIssueSummary {
  integration_id: number
  integration_name: string
  organization_id: number
  organization_name?: string | null
  status: string
  last_error?: string | null
  last_checked_at?: string | null
}

export interface DashboardMetricComparison {
  current: number
  previous: number
  delta: number
  trend: "up" | "down" | "stable"
}

export interface DashboardIntegrationComparisonSummary {
  degraded_integrations: DashboardMetricComparison
}

export interface Client {
  id: number
  name: string
  region?: string
  client_id?: string
  tenant_id?: string
  is_authenticated: boolean
}

export interface AuthTokens {
  access_token: string
  refresh_token: string
}

export interface AuthStatus {
  setup_required: boolean
  company_name: string
  company_portal_name: string
  /** SSO Microsoft Entra habilitado (mostra o botão de login federado). */
  sso_enabled?: boolean
  /** Rótulo configurável do botão de SSO. */
  sso_button_label?: string | null
}

export interface AuthUser {
  id: string
  username: string
  email?: string | null
  display_name?: string
  /** Origem da identidade: "local" (senha) ou "entra" (SSO). */
  auth_provider?: string
  /** Escopo global de leitura (vê todas as orgs sem ser admin). */
  is_global?: boolean
  organization_id?: number | null
  organization_name?: string | null
  role: UserRole
  is_active: boolean
  /** Preferência de idioma da UI ("pt"/"en"/"es") ou null (seguir o navegador). */
  locale?: string | null
  permissions: string[]
}

export interface AppUser extends AuthUser {
  created_at: string
  updated_at: string
  last_login_at?: string | null
}

// ── Self-service account (própria conta do usuário logado) ────────────

/** Perfil próprio devolvido por GET /auth/me/profile — superset seguro do
 *  usuário de sessão com carimbos úteis ao dono. Nunca traz segredos. */
export interface AccountProfile extends AuthUser {
  created_at: string
  last_login_at?: string | null
}

/** Corpo de PATCH /auth/me — só os campos que o dono pode alterar em si mesmo.
 *  `current_password` é exigido apenas ao trocar o e-mail (reautenticação). */
export interface SelfProfileUpdate {
  display_name?: string | null
  email?: string | null
  locale?: string | null
  current_password?: string
}

/** Corpo de POST /auth/me/password. */
export interface PasswordChangeRequest {
  current_password: string
  new_password: string
}

export interface PasswordChangeResult {
  detail: string
  revoked_other_sessions: number
}

export interface RevokeOtherSessionsResult {
  revoked: number
}

export interface LoginRequest {
  username: string
  password: string
}

export interface BootstrapAdminRequest extends LoginRequest {
  display_name?: string
}

export interface LoginResponse {
  user: AuthUser
  expires_at: string
}

// ── Identity / SSO config (operada pela UI) ──────────────────

export interface IdentityConfig {
  entra_enabled: boolean
  entra_tenant_id?: string | null
  entra_client_id?: string | null
  /** O valor do secret nunca é devolvido — só esta flag. */
  entra_client_secret_configured: boolean
  entra_redirect_uri?: string | null
  entra_authority: string
  entra_scopes: string
  entra_role_map: Record<string, string>
  entra_default_role: string
  entra_default_is_global: boolean
  entra_jit_provisioning: boolean
  entra_allowed_email_domains: string[]
  entra_button_label: string
  entra_post_login_redirect: string
  // campos de sincronização Graph
  entra_sync_enabled: boolean
  entra_sync_deprovision: boolean
  entra_last_sync_at?: string | null
  entra_last_sync_status?: 'ok' | 'error' | 'running' | 'never' | null
  entra_last_sync_summary?: EntraSyncSummary | null
  is_persisted: boolean
  updated_at?: string | null
}

export interface UpdateIdentityConfigRequest {
  entra_enabled?: boolean
  entra_tenant_id?: string | null
  entra_client_id?: string | null
  /** Envie apenas para trocar o secret; omita para preservar o atual. */
  entra_client_secret?: string
  entra_redirect_uri?: string | null
  entra_authority?: string
  entra_scopes?: string
  entra_role_map?: Record<string, string>
  entra_default_role?: string
  entra_default_is_global?: boolean
  entra_jit_provisioning?: boolean
  entra_allowed_email_domains?: string[]
  entra_button_label?: string
  entra_post_login_redirect?: string
  // toggles de sync
  entra_sync_enabled?: boolean
  entra_sync_deprovision?: boolean
}

export interface IdentityConnectionTestResult {
  ok: boolean
  detail: string
}

// ── Servidor MCP embutido (/api/mcp) ─────────────────────────

export type McpResponseMode = "json" | "sse"

export interface McpConfig {
  enabled: boolean
  response_mode: McpResponseMode
  /** Caminho do endpoint do protocolo, relativo à origem (a UI monta a URL). */
  endpoint_path: string
  tools_count: number
  is_persisted: boolean
  updated_at?: string | null
}

export interface UpdateMcpConfigRequest {
  enabled?: boolean
  response_mode?: McpResponseMode
}

/** O que o próprio analista precisa para configurar um cliente MCP. */
export interface McpStatus {
  enabled: boolean
  response_mode: McpResponseMode
  endpoint_path: string
  has_permission: boolean
  required_permission: string
  tools_count: number
  server_name: string
  server_version: string
}

// ── status de sync Graph ─────────────────────────────────────

export interface EntraSyncSummary {
  created: number
  updated: number
  deactivated: number
  errors: string[]
  started_at?: string | null
  finished_at?: string | null
}

export interface EntraSyncStatus {
  last_sync_at?: string | null
  last_sync_status?: 'ok' | 'error' | 'running' | 'never' | null
  last_sync_summary?: EntraSyncSummary | null
  lock_active: boolean
}

export interface EntraSyncTriggerResult {
  queued: boolean
  message: string
  lock_active: boolean
}

export interface CreateUserRequest {
  username: string
  password: string
  display_name?: string
  organization_id?: number | null
  role: UserRole
}

export interface UpdateUserRequest {
  username?: string
  password?: string
  display_name?: string
  organization_id?: number | null
  role?: UserRole
  is_active?: boolean
}

export interface SearchFormData {
  clients: number[]
  statement: string
  from: string
  to: string
}

export interface SearchQuery {
  statement: string
  from_: string
  to: string
}

export type QueryRequest = SearchQuery

export interface SearchJob {
  clientId: number
  clientName: string
  searchId?: string
  status: string
  resultCount: number
  error?: string
  results: unknown[]
}

export interface SearchExecutionClient {
  client_id: number
  client_name: string
  search_id?: string
  status: string
  result_count: number
  error?: string
}

export interface SearchExecutionSummary {
  total_clients: number
  successful_clients: number
  failed_clients: number
  clients_with_results: number
  total_results: number
}


export interface HistoryItem {
  id: number
  client_id?: number
  operation: string
  endpoint: string
  timestamp: string
  payload?: string
  response_summary?: string
}

export interface AuditHistoryItem {
  id: number
  user_id?: number
  username?: string
  user_role?: UserRole
  action: string
  endpoint: string
  method?: string
  status_code?: number
  ip_address?: string
  user_agent?: string
  request_payload?: string
  detail?: string
  created_at: string
}

export interface AuditFilters {
  username?: string
  ip_address?: string
  date_from?: string
  date_to?: string
}

export interface SearchHistoryItem {
  id: number
  search_id: string
  /** Integração que executou a query. Campo canônico. */
  integration_id?: number
  /**
   * Espelho depreciado de `integration_id`.
   *
   * A coluna virou `integration_id` no backend e este nome ficou órfão,
   * devolvendo `undefined` em toda resposta: era a causa de a coluna
   * "Query / Ambiente" mostrar "Ambiente não informado" para todo mundo.
   * O backend agora preenche os dois com o mesmo valor. Prefira
   * `integration_id` em código novo.
   */
  client_id?: number
  schedule_id?: number
  status: string
  result_json?: string
  statement: string
  table: string
  from_ts: string
  to_ts: string
  engine?: string
  language?: string
  error_message?: string
  result_count?: number | null
  created_at: string
}

export interface Query {
  id: number
  title: string
  description?: string | null
  statement: string
  table: string
  client_ids?: number[] | null
  /** dialeto da query salva (↔ QueryCapability.dialect). Opcional. */
  dialect?: QueryDialect | null
  /** passthrough (default) ou sigma. Opcional. */
  spec_kind?: QuerySpecKind | null
  /**
   * Severidade OCSF (0..6 ou 99) da Detection E dos eventos que esta query
   * emite — o mesmo valor nos três. `null` = default global do servidor.
   */
  severity_id?: number | null
  /** Forma do achado no fio. `null` = default do servidor (`both`). */
  finding_shape?: QueryFindingShape | null
  organization_id?: number | null
  /**
   * Quantos agendamentos usam esta query (global). É o MESMO critério do 409
   * de exclusão: `> 0` ⇒ "Excluir" indisponível, e editar o SQL muda esses
   * agendamentos na próxima execução de cada um.
   */
  schedule_count?: number
  /** Ids desses agendamentos que o leitor pode abrir (pode ter menos itens que `schedule_count`). */
  schedule_ids?: number[]
}

/** Item de um lote que NÃO foi aplicado (`{id, code, message}` do backend). */
export interface QueryBulkItemError {
  id: number
  code: string
  message: string
}

/** `POST /queries/bulk-delete` (query.save). */
export interface QueryBulkDeleteResponse {
  processed: number
  deleted: number
  /** `not_found` | `linked_to_schedule` */
  errors: QueryBulkItemError[]
}

/** `POST /queries/bulk-update` (query.save). Ao menos uma operação. */
export interface QueryBulkUpdateRequest {
  ids: number[]
  severity_id?: number
  finding_shape?: QueryFindingShape
  add_client_ids?: number[]
  remove_client_ids?: number[]
}

export interface QueryBulkUpdateResponse {
  processed: number
  updated: number
  unchanged: number
  errors: QueryBulkItemError[]
  items: Query[]
}

/**
 * Como o resultado de uma scheduled query sai para os destinos:
 * `summary` = um Detection Finding por execução com a tabela em `evidences[]`;
 * `per_row` = um Detection Finding (e uma Detection) por LINHA, com
 * device/actor/process no nível da classe — o que um SIEM que achata JSON
 * consegue indexar; `both` = os dois.
 */
export type QueryFindingShape = "summary" | "per_row" | "both"

export interface CreateQueryRequest {
  title: string
  description?: string
  statement: string
  table: string
  client_ids?: number[]
  dialect?: QueryDialect
  spec_kind?: QuerySpecKind
  severity_id?: number | null
  finding_shape?: QueryFindingShape | null
}

/**
 * Edição de query salva. Ausente ≠ nulo: `description`, `dialect` e
 * `spec_kind` enviados como `null` LIMPAM o valor (spec_kind volta a
 * passthrough); ausentes não mudam.
 */
export interface UpdateQueryRequest {
  title?: string
  description?: string | null
  statement?: string
  table?: string
  client_ids?: number[]
  dialect?: QueryDialect | null
  spec_kind?: QuerySpecKind | null
  severity_id?: number | null
  finding_shape?: QueryFindingShape | null
}

/** `healthy` (última execução respondeu) | `degraded` (falhou, < 5 seguidas) | `failing` (5+ seguidas). */
export type ScheduleHealthStatus = "healthy" | "degraded" | "failing"

export interface Schedule {
  id: number
  query_id: number
  query_title?: string | null
  organization_id?: number | null
  client_ids: number[]
  interval_value: number
  interval_unit: ScheduleTimeUnit
  lookback_value?: number
  lookback_unit?: ScheduleTimeUnit
  notify_on_results?: boolean
  days_back?: number
  next_run: string
  last_run_at?: string | null
  /** Saúde. Ausente em respostas antigas = trate como desconhecida. */
  status?: ScheduleHealthStatus
  consecutive_failures?: number
  last_error?: string | null
  last_error_at?: string | null
  /** Pausado: o tick ignora e `next_run` não avança até retomar. */
  paused?: boolean
  paused_at?: string | null
  created_at?: string | null
  updated_at?: string | null
}

/** Resultado de uma execução numa integração-alvo. */
export interface ScheduleRunIntegrationOutcome {
  integration_id: number
  status: "answered" | "failed" | "skipped"
  search_id?: string | null
  results_count: number
  error?: string | null
}

/** O que aconteceu numa execução disparada pela API (criação ou "Executar agora"). */
export interface ScheduleRunOutcome {
  /** Ao menos uma integração respondeu. */
  success: boolean
  skipped?: boolean
  error?: string | null
  results_count: number
  search_id?: string | null
  runs: ScheduleRunIntegrationOutcome[]
}

/** Resposta do `POST /schedules/`: o agendamento e a 1ª execução REAL. */
export interface ScheduleCreateResult extends Schedule {
  first_run: ScheduleRunOutcome
}

/** Resposta do `POST /schedules/{id}/run`. */
export interface ScheduleRunNowResult {
  schedule: Schedule
  run: ScheduleRunOutcome
}

/** Uma execução no histórico (`GET /schedules/{id}/runs`), sem o payload. */
export interface ScheduleRunSummary {
  id: number
  search_id: string
  schedule_id?: number | null
  integration_id?: number | null
  status: string
  statement: string
  table: string
  from_ts: string
  to_ts: string
  engine?: string
  language?: string
  error_message?: string | null
  result_count?: number | null
  created_at?: string | null
}

/** `GET /schedules/{id}/runs/{run_id}` — com o payload. */
export interface ScheduleRunDetail extends ScheduleRunSummary {
  result_json?: string | null
}

export interface ScheduleRunPage {
  total: number
  limit: number
  offset: number
  items: ScheduleRunSummary[]
}

export type ScheduleBulkAction =
  | "delete"
  | "pause"
  | "resume"
  | "set_notify"
  | "set_interval"
  | "set_lookback"
  | "add_clients"
  | "remove_clients"

export interface ScheduleBulkParams {
  notify_on_results?: boolean
  interval_value?: number
  interval_unit?: ScheduleTimeUnit
  lookback_value?: number
  lookback_unit?: ScheduleTimeUnit
  client_ids?: number[]
}

/** `POST /schedules/bulk` (query.save). */
export interface ScheduleBulkRequest {
  ids: number[]
  action: ScheduleBulkAction
  params?: ScheduleBulkParams
}

export interface ScheduleBulkResponse {
  action: ScheduleBulkAction
  processed: number
  /** Mudaram (ou foram excluídos, em `delete`). */
  updated: number
  unchanged: number
  /** `not_found` | `would_be_empty` */
  errors: QueryBulkItemError[]
  items: Schedule[]
}

export interface CreateScheduleRequest {
  query_id: number
  client_ids: number[]
  interval_value: number
  interval_unit: ScheduleTimeUnit
  lookback_value: number
  lookback_unit: ScheduleTimeUnit
  notify_on_results: boolean
  days_back?: number
}

/**
 * Edição de agendamento. Todo campo é opcional: só o que vier é aplicado, então
 * dá para mudar o intervalo sem reenviar a lista de integrações.
 */
export interface UpdateScheduleRequest {
  query_id?: number
  client_ids?: number[]
  interval_value?: number
  interval_unit?: ScheduleTimeUnit
  lookback_value?: number
  lookback_unit?: ScheduleTimeUnit
  notify_on_results?: boolean
  /** `true` pausa (o tick ignora, `next_run` não anda); `false` retoma. */
  paused?: boolean
}

export interface EmailRecipient {
  id: number
  email: string
}

export interface CreateEmailRequest {
  email: string
}

export interface EmailConfig {
  id?: number
  smtp_host: string
  smtp_port: number
  smtp_user: string
  smtp_password_configured?: boolean
  use_tls: boolean
  sender: string
}

export interface UpdateEmailConfigRequest {
  smtp_host?: string
  smtp_port?: number
  smtp_user: string
  smtp_password?: string
  clear_smtp_password?: boolean
  use_tls?: boolean
  sender?: string
}

export interface TableColumn<T = unknown> {
  key: string
  title: React.ReactNode
  dataIndex: string
  // `value` é o campo da linha apontado por `dataIndex` — varia por COLUNA
  // (string, number, enum, objeto aninhado...) dentro da MESMA tabela; sem
  // generics por coluna (não é isto que `TableColumn<T>` modela — `T` é a
  // LINHA inteira), `unknown` obrigaria um cast/narrowing em toda `render`
  // já escrita (22+ definições de coluna) só pra reler o que a própria
  // função já sabe pelo `dataIndex`. Mesmo padrão de bibliotecas de tabela
  // (antd, react-table).
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  render?: (value: any, record: T, index: number) => React.ReactNode
  width?: number | string
  sortable?: boolean
  align?: "left" | "center" | "right"
  /** Coluna numérica: alinha à direita (célula e cabeçalho) com `tabular-nums`. */
  numeric?: boolean
  /** Tailwind classes aplicadas ao <th> e <td> desta coluna (ex: "hidden sm:table-cell"). */
  className?: string
}

export interface PaginationConfig {
  current: number
  pageSize: number
  total?: number
  showSizeChanger?: boolean
  showQuickJumper?: boolean
  showTotal?: boolean
}

export interface SelectOption {
  value: string | number
  label: string
  disabled?: boolean
  description?: string
}

export interface NavigationItem {
  key: string
  label: string
  path: string
  icon: React.ReactNode
}

export type FormErrors<T> = {
  [K in keyof T]?: string
}

export interface UseFormConfig<T> {
  initialValues: T
  validate?: (values: T) => FormErrors<T>
  onSubmit: (values: T) => Promise<void>
}

export interface ApiError {
  detail: string
  status_code?: number
}

// ── Collector Multi-Tenant ──────────────────────────────────────────
// Espelha os schemas Pydantic em backend/app/api/schemas.py
// (CollectorVendorRead, CollectionStateRead, CollectorSummary, …).

export interface CollectorVendor {
  platform: string
  stream: string
  queue: string
  task_name: string
  schedule_seconds: number
}

export interface CollectionState {
  integration_id: number
  integration_name?: string | null
  organization_id?: number | null
  organization_name?: string | null
  platform?: string | null
  stream: string
  cursor?: Record<string, unknown> | null
  last_success_at?: string | null
  last_attempt_at?: string | null
  /**
   * Instante do FORNECEDOR até onde o cursor consumiu — "de quando é o dado".
   *
   * Não confunda com `last_success_at`, que é "quando o coletor rodou": este é
   * reescrito com `agora` a cada ciclo sem erro, inclusive quando o ciclo estava
   * processando o dia anterior. Foi por só existir o segundo que um coletor 15h
   * atrasado passou semanas reportando `lag 0` / `healthy`.
   *
   * Ausente/`null` quando não medível (cursor não temporal, nada coletado ainda,
   * ou API anterior a esta versão): a coluna some, nunca vira 0.
   */
  watermark_at?: string | null
  /**
   * O último ciclo parou no teto de páginas ⇒ sobrou trabalho para o próximo.
   * Sozinho não prova atraso (um teto que absorve um pico é o teto funcionando);
   * é junto com `watermark_at` antigo que caracteriza backlog.
   */
  last_run_capped?: boolean
  last_error?: string | null
  consecutive_failures: number
  events_collected_total: number
  updated_at?: string | null
}

export interface CollectorPerPlatformSummary {
  platform: string
  integrations: number
  events_collected_total: number
  errors: number
}

export interface CollectorSummary {
  integrations_tracked: number
  vendors_registered: number
  events_collected_total: number
  integrations_with_errors: number
  stale_minutes_max?: number | null
  per_platform: CollectorPerPlatformSummary[]
}

export interface CollectorTriggerResponse {
  task_id: string
  queue: string
  integration_id: number
  stream: string
}

/** `POST /collectors/{id}/run` (202). Enfileirada NÃO é concluída. */
export interface CollectorRunResponse {
  integration_id: number
  enqueued: { stream: string; task_id: string; queue: string }[]
  /** `stream: null` = recusa da integração inteira. */
  refused: { stream: string | null; code: string; message: string }[]
}

/** `POST /collectors/bulk/run` (202). */
export interface CollectorBulkRunResponse {
  processed: number
  enqueued_integrations: number
  enqueued_streams: number
  items: CollectorRunResponse[]
  /** Integração inteira recusada: `not_found`, `paused`, `not_collectable`. */
  errors: ApiBulkItemError[]
}

// ── Collector Config (gerenciado na UI /config) ─────────────────────
// Espelha backend/app/api/schemas.py::CollectorConfig*.

export type DispatchMode = "syslog" | "jsonl" | "both"

export type WazuhSyslogFormat = "rfc3164" | "rfc5424"

export interface CollectorRateLimits {
  per_second?: number
  per_minute?: number
  per_hour?: number
  per_day?: number
}

export interface CollectorConfig {
  id: number
  is_persisted: boolean
  config_version: string
  updated_at?: string | null

  wazuh_syslog_host?: string | null
  wazuh_syslog_port: number
  wazuh_syslog_use_tls: boolean
  wazuh_ca_bundle?: string | null
  wazuh_dispatch_mode: DispatchMode
  wazuh_syslog_format: WazuhSyslogFormat
  collector_jsonl_dir: string

  collector_batch_size: number
  collector_batch_flush_seconds: number

  domain_concurrency_limits: Record<string, number>
  rate_limits_by_vendor: Record<string, CollectorRateLimits>
}

export interface UpdateCollectorConfigRequest {
  wazuh_syslog_host?: string | null
  wazuh_syslog_port?: number
  wazuh_syslog_use_tls?: boolean
  wazuh_ca_bundle?: string | null
  wazuh_dispatch_mode?: DispatchMode
  wazuh_syslog_format?: WazuhSyslogFormat
  collector_jsonl_dir?: string
  collector_batch_size?: number
  collector_batch_flush_seconds?: number
  domain_concurrency_limits?: Record<string, number>
  rate_limits_by_vendor?: Record<string, CollectorRateLimits>
}

// ── Edição / licença (open-core) ─────────────────────────────
// Espelha o backend GET /api/edition. NÃO expõe o customer id (sub) por design.
export interface EditionStatus {
  edition: string // "community" | "enterprise"
  features: string[]
  plan?: string | null
  seats?: number | null
  /** Teto de orgs do tier (null = ilimitado; Starter single-tenant = 1). */
  max_organizations?: number | null
  /** ISO-8601 ou null. */
  expires_at?: string | null
  /** True = licença venceu mas está na JANELA DE CARÊNCIA (renovar!); depois → Community. */
  expired_in_grace?: boolean
}

/** Edição + metadados de ativação da licença (/api/licenses/status). */
export interface LicenseStatus extends EditionStatus {
  sync?: {
    enabled: boolean
    allowed: boolean
    state: "offline" | "connected" | "pending" | "retry" | "refused" | "invalid"
    last_success: string | null
    next_attempt: string | null
  } | null
  /** Origem do token ativo: 'database' (ativado pela UI), 'environment' (env/arquivo) ou 'none'. */
  source: "database" | "environment" | "none"
  activated_by?: string | null
  activated_at?: string | null
}

// ── Captura ao vivo ("listening mode") ────────────────────────────────
// Sessão efêmera (Redis ring) que grava uma amostra do tráfego despachado,
// opcionalmente escopada a um vendor. Para inspecionar o shape real sem
// vasculhar o ring global de auditoria.
export interface CaptureSession {
  id: string
  organization_id?: number | null
  vendor?: string | null
  /** epoch seconds */
  created_at?: number | null
  /** epoch seconds */
  expires_at?: number | null
  status: "active" | "stopped" | "expired" | string
  event_count: number
}

export interface CaptureSessionList {
  count: number
  sessions: CaptureSession[]
}

/** Fidelidade do "como saiu no fio", por destino. Nunca um selo único: a
 *  diferença entre estes níveis é o que separa "posso diffar contra o meu SIEM"
 *  de "isto é uma aproximação". */
export type WireFidelity =
  | "exact"
  | "nondeterministic"
  | "partial"
  | "not_representable"
  | "error"

export interface CaptureWire {
  fidelity: WireFidelity
  encoding: "json" | "ndjson" | "text" | "binary"
  /** O que FALTA para ser o byte exato. Sempre presente quando não é `exact`. */
  note?: string | null
  /** Ausente em `not_representable` e `error` — de propósito: quando a unidade
   *  do fio é o lote, um fragmento por evento induz a comparação errada. */
  text?: string
  /** Tamanho ANTES do teto de exibição. */
  bytes?: number
  truncated?: boolean
}

/** QUAL transformação o payload gravado já sofreu. Ortogonal a `outcome`. */
export type CaptureStage = "collected" | "routed" | "delivered"

export type CapturePayloadKind =
  | "vendor_wire"
  | "vendor_raw"
  | "envelope"
  | "aggregate_metric"

export interface CaptureEvent {
  event: Record<string, unknown>
  vendor?: string | null
  /** epoch seconds */
  captured_at?: number | null
  organization_id?: number | null
  outcome?: string
  destination_id?: string | null
  route_id?: string | null
  detail?: string | null
  /** Chave de junção da trajetória. Copiada do envelope, nunca recomputada. */
  event_id?: string | null
  stage?: CaptureStage
  payload_kind?: CapturePayloadKind
  /** `false` nos registros PRÉ-entrega. Não é detalhe: a redação de PII é por
   *  rota e alcança o bloco `raw`, então um evento dropado exibe em claro o que
   *  o destino teria recebido redigido. */
  pii_redacted?: boolean
  destination_kind?: string | null
  /** Versão da config do destino NA ENTREGA — permite sinalizar drift quando o
   *  preview sob demanda usar a config ATUAL. */
  dest_config_version?: string | null
  wire?: CaptureWire | null
  /** Metadados do TAP (truncamento, blocos descartados). Fora de `event` de
   *  propósito: o export mascara `event`, e isto não é dado do vendor. */
  _capture?: Record<string, unknown> | null
}

export interface CaptureEventList {
  count: number
  session_id: string
  events: CaptureEvent[]
}

/** Todos os registros de UM evento, em ordem de pipeline. */
export interface CaptureTrajectory {
  event_id: string
  session_id: string
  count: number
  /** `false` = não há registro `collected`. O bruto saiu da janela do ring —
   *  a UI diz isso em vez de renderizar um painel vazio. */
  complete: boolean
  stages_present: CaptureStage[]
  events: CaptureEvent[]
}

export interface CaptureSessionStartRequest {
  vendor?: string
  duration_seconds?: number
  ring_size?: number
  /** Amostragem determinística por hash do event_id (1-100). */
  capture_percent?: number
  /** Backstop de CPU por sessão. */
  max_eps?: number
  /** Materializa o payload de wire no dispatch. OFF por default: o custo de
   *  `format()` é opt-in. */
  capture_wire?: boolean
}

export type Optional<T, K extends keyof T> = Omit<T, K> & Partial<Pick<T, K>>
export type RequiredFields<T, K extends keyof T> = T & Required<Pick<T, K>>

// ── DSL v2 Preprocess ────────────────────────────────────────────

/**
 * PreprocessOp — operação executada ANTES das regras para popular campos
 * virtuais (prefixo `_`) com dados pré-processados.
 * A union espelha os ops registrados no backend (`normalize/preprocess.py`).
 */
export interface PreprocessOp {
  op: "json_parse" | "kv_parse" | "fortios_time"
  source: string
  target: string     // deve começar com _
  tolerant: boolean
}

/**
 * MappingPayload — shape único aceito pelo backend (DSL v2).
 * `preprocess` é sempre uma lista (vazia se não houver pré-processamento).
 */
export interface MappingPayload {
  preprocess: PreprocessOp[]
  rules: MappingRule[]
  /**
   * Poda do evento bruto, aplicada DEPOIS que as regras leram o payload completo.
   * O editor visual não a edita, mas ela existe em 10 dos 16 mappings de fábrica.
   */
  raw_reduction?: unknown[]
  /**
   * O dict v2 é aberto: o backend preserva qualquer bloco top-level que ele não
   * conheça. Sem esta assinatura o TypeScript deixava o editor montar um payload
   * só com `preprocess`+`rules`, e salvar APAGAVA silenciosamente o resto.
   */
  [key: string]: unknown
}

// ── Normalização / Mapping ──────────────────────────────────────────

export type Permission = string // backend valida; frontend trata como opaque

/**
 * TypeCastDescriptor — descreve uma função de cast registrada no backend.
 * Retornado por GET /api/mappings/normalize/type-casts (array, ordenado por nome).
 */
export interface TypeCastDescriptor {
  name: string
  description: string
  signature: string
}

export interface Mapping {
  id: string
  vendor: string
  event_type: string
  description?: string | null
  current_version_id: string | null
  created_at: string
  updated_at: string
  /** Classe OCSF de saída (o backend devolve no detalhe e na listagem). */
  ocsf_class_uid?: number | null
}

/**
 * KnownTypeCast — alias documental dos casts conhecidos.
 * O conjunto real é dinâmico (registro no backend); o campo type_cast em
 * MappingRule é `string | null` para acomodar qualquer nome que o backend
 * expuser via GET /api/mappings/normalize/type-casts.
 */
export type KnownTypeCast =
  | "dedup"
  | "epoch_to_iso"
  | "hex_to_int"
  | "iso_to_epoch"
  | "lowercase"
  | "mitre_ids_to_ocsf"
  | "mitre_tactic_to_ocsf"
  | "score_to_percent"
  | "to_array"
  | "to_bool"
  | "to_int"
  | "to_str"
  | "trim"
  | "uppercase"

/**
 * MappingPredicate — AST de predicado booleano para o campo ``when``.
 *
 * Um predicate tem EXATAMENTE UMA chave discriminadora:
 * - ``exists``: JMESPath; verdadeiro se o valor não for null.
 * - ``equals``: compara o valor de ``source`` com ``value`` (type-strict: 3 !== "3").
 * - ``in``: verifica se o valor de ``source`` está em ``values`` (type-strict).
 * - ``not``: negação; permite nesting.
 *
 * DSL v2 apenas.  Quando ``when`` avalia para false, a regra é IGNORADA —
 * o target não é escrito (semântica diferente de ``default`` ou null).
 */
export type MappingPredicate =
  | { exists: string }
  | { equals: { source: string; value: unknown } }
  | { in: { source: string; values: unknown[] } }
  | { not: MappingPredicate }

/**
 * ScalarMappingRule — regra de mapeamento 1-para-1 (comportamento padrão).
 * ``kind`` é omitido ou ``"scalar"`` — NUNCA serializado como ``"scalar"``
 * pelo backend (ausência = scalar por padrão).
 */
export interface ScalarMappingRule {
  target: string
  /** Omitido em scalar rules — ausência implica kind="scalar". */
  kind?: "scalar"
  source?: string | null // JMESPath
  const?: unknown
  default?: unknown
  /** Cast aplicado ANTES de value_map — mesmo conjunto de KnownTypeCast. */
  pre_cast?: string | null
  value_map?: Record<string, unknown>
  /** Dynamic set — widened to string | null. See KnownTypeCast for documentation. */
  type_cast?: string | null
  required?: boolean
  /**
   * fallback_source — lista ordenada de JMESPath tentados quando
   * o ``source`` primário resolve null.  DSL v2 apenas.
   * Exemplo: ["detectionRule", "attackType"]
   */
  fallback_source?: string[]
  /**
   * when — predicado que guarda a regra.  DSL v2 apenas.
   * Se avaliado como false, a regra é IGNORADA (target não é escrito).
   * Diferente de ``default``: o target fica completamente ausente do output.
   */
  when?: MappingPredicate | null
  /**
   * expected_always_default — flag diagnóstico.
   * Se true, suprime o warning de "100% default hit" no dry-run para esta
   * regra. Usar quando o source intencionalmente nunca existe (placeholder).
   * Não altera o comportamento em runtime.
   */
  expected_always_default?: boolean
}

/**
 * ArrayBuilderItem — uma entrada no array de observables.
 *
 * Campos de um item:
 * - ``name``: rótulo do campo observable (ex: "src_ip").
 * - ``type``: string label OCSF (ex: "IP Address").
 * - ``type_id``: código inteiro OCSF (ex: 2 para IP Address).
 * - ``source``: JMESPath; pode referenciar raw ou ``_extracted`` (prefixo ``_``).
 * - ``explode``: se true e source resolver lista, gera 1 observable por elemento.
 * - ``skip_null``: se true, itens com source null são omitidos.
 *   Herda do nível da regra quando ausente.
 */
export interface ArrayBuilderItem {
  name: string
  type: string
  type_id: number
  source: string
  explode?: boolean
  skip_null?: boolean
}

/**
 * ArrayBuilderRule — regra que constrói um array de
 * observables OCSF a partir de múltiplos campos do payload.
 *
 * DSL v2 apenas.  Campos de scalar rule (``source``, ``const``, ``value_map``,
 * ``default``, ``type_cast``, ``pre_cast``, ``fallback_source``, ``when``)
 * são PROIBIDOS neste nível — configure via ``items``.
 *
 * Caso de uso canônico: popular ``normalized.observables`` com IPs, emails
 * e hashes extraídos do Sophos Detection Event.
 */
export interface ArrayBuilderRule {
  target: string
  kind: "array_builder"
  items: ArrayBuilderItem[]
  /**
   * skip_null (default true) — herdado pelos items sem skip_null próprio.
   * Se true, items com source null não geram observable.
   * Se false, observable com ``value: null`` é produzido (raro).
   */
  skip_null?: boolean
  /**
   * dedup_by — nomes de campos dentro de cada observable para deduplicação
   * (first-wins).  Exemplo: ["value"].  Não usa JMESPath — apenas nomes
   * diretos de campos do observable dict.
   */
  dedup_by?: string[]
}

/**
 * MappingRule — union de todos os kinds de regras suportados.
 *
 * Use narrowing para acessar campos específicos:
 *   if (rule.kind === "array_builder") { rule.items ... }
 *   else { rule.source ... }
 *
 * Consumidores existentes que lêem ``rule.source`` devem verificar
 * ``rule.kind !== "array_builder"`` antes de acessar campos de scalar.
 *
 * Alias de compatibilidade: ``MappingRule`` era anteriormente a interface
 * scalar; agora é a union.  Código que precisava de scalar explicitamente
 * pode usar ``ScalarMappingRule``.
 */
export type MappingRule = ScalarMappingRule | ArrayBuilderRule

export interface MappingVersion {
  id: string
  definition_id: string
  version_number: number
  /** Shape v2: { preprocess, rules }. Sempre dict. */
  rules: MappingPayload
  author_user_id: number | null
  /**
   * Rótulo humano do autor, resolvido pelo backend: usuário (display_name ou
   * username), `sa:<nome>` para service account (MCP/API), ou null para
   * versões de seed. `author_user_id` sozinho não identifica o ator — é null
   * sempre que a autoria não veio de uma linha de `app_users`.
   */
  author_label: string | null
  commit_message: string
  diff_from_previous: unknown
  dry_run_stats: unknown
  created_at: string
}

export interface DryRunRuleStats {
  target: string
  fail_count: number
  fail_examples: string[]
}

/**
 * DryRunDefaultHitWarning — regra cujo source resolve None
 * em 100% das amostras e o engine SEMPRE cai no ``default``.
 *
 * Indica JMESPath potencialmente errado, vendor que mudou o shape, ou campo
 * genuinamente ausente nas amostras. Regras com ``expected_always_default: true``
 * NÃO aparecem aqui.
 */
export interface DryRunDefaultHitWarning {
  target: string
  hit_rate: number
  hit_count: number
  sample_size: number
  expected_always_default: boolean
}

export interface DryRunResult {
  sample_size: number
  ok_count: number
  fail_count: number
  rule_failures: DryRunRuleStats[]
  output_examples: Record<string, unknown>[]
  /** regras com 100% default hit rate (sem expected_always_default). */
  default_hit_warnings: DryRunDefaultHitWarning[]
}

export interface DriftEntry {
  id: string
  vendor: string
  event_type: string
  field_path: string
  sample_value: string | null
  sample_type: string | null
  occurrence_count: number
  first_seen: string
  last_seen: string
  status: "new" | "ignored" | "mapped"
}

export interface QuarantineEntry {
  id: string
  integration_id: number | null
  vendor: string
  event_type: string | null
  error_kind: string
  error_detail: string | null
  mapping_version_id: string | null
  created_at: string
  expires_at: string
  reprocessed_at: string | null
}

export interface QuarantineDetail extends QuarantineEntry {
  raw_payload: unknown
}

export interface MappingAuditEntry {
  id: string
  mapping_definition_id: string | null
  mapping_version_id: string | null
  integration_id?: number | null
  action: string
  user_id: number | null
  username: string | null
  user_role: string | null
  diff: unknown
  detail: string | null
  created_at: string
}

// ── Sprint 2: Backfill ───────────────────────────────────────────────

export type BackfillJobStatus = "pending" | "running" | "completed" | "failed" | "cancelled"

export interface BackfillJob {
  id: string
  integration_id: number
  streams: string[]
  from_ts: string
  to_ts: string
  status: BackfillJobStatus
  events_collected: number
  events_dispatched: number
  progress_pct: number
  requested_by_user_id: number | null
  requested_at: string
  started_at: string | null
  finished_at: string | null
  last_error: string | null
  cancelled_at: string | null
}

export interface CreateBackfillJobRequest {
  streams: string[]
  from_ts: string
  to_ts: string
}

// ── Sprint 5: Pipeline Health ────────────────────────────────────────

/** `paused` = coleta pausada pelo operador (precede os demais no backend). */
export type PipelineHealthStatus = "healthy" | "degraded" | "unhealthy" | "unknown" | "paused"

export interface IntegrationPipelineHealth {
  integration_id: number
  status: PipelineHealthStatus
  events_per_minute: number | null
  /**
   * QUANDO O COLETOR RODOU: `agora − last_success_at`. É reescrito a cada ciclo
   * que termina sem erro — inclusive quando o ciclo processou o dia ANTERIOR.
   * Não diz nada sobre o quão atual é o dado (foi por só existir este campo que
   * um coletor 15h atrasado reportou `lag_seconds: 0` e `healthy` em produção).
   */
  lag_seconds: number | null
  /**
   * DE QUANDO É O DADO: `agora − watermark` do pior stream, ou seja, quanto do
   * passado do fornecedor ainda não foi consumido.
   *
   * `null` significa NÃO MEDÍVEL (cursor não temporal, ou nenhum ciclo gravou
   * watermark ainda) — a UI OMITE o indicador nesse caso. Nunca renderizar 0 no
   * lugar: 0 afirmaria "em dia", que é exatamente a mentira que este campo
   * existe para desfazer.
   */
  watermark_lag_seconds: number | null
  /**
   * Algum stream terminou o último ciclo no teto de páginas ⇒ sobrou trabalho.
   * Sozinho não é problema (um teto que absorve um pico é o teto funcionando);
   * é a combinação com um `watermark_lag_seconds` alto que caracteriza backlog —
   * e essa combinação já vem decidida no `status` que o backend calcula.
   */
  backlog_detected: boolean
  last_error: string | null
  last_success_at: string | null
  mapped_field_ratio: number | null
  drift_count_24h: number
  quarantine_count_24h: number
  cached_at: string
  /** Stream PARADO (o que mais perdeu ciclos face à própria cadência); `null` = nenhum. */
  stale_stream?: string | null
  /** `agora − last_success_at` do stream em `stale_stream`. */
  stale_stream_lag_seconds?: number | null
  /** Desde quando a coleta está pausada (só com `status === "paused"`). */
  paused_at?: string | null
}

/** `GET /integrations/pipeline-health` — `cached_at` é o instante do dado. */
export interface PipelineHealthBatch {
  items: IntegrationPipelineHealth[]
  total: number
  cached_at: string
}

// ── Personal Access Tokens (PAT) ──────────────────────────────────

// Subset do enum Permission do backend usado como scope identifier.
// Mantido em sync com backend/app/core/auth.py:Permission.
// Não é exhaustive — a UI faz fetch de /api/v1/tokens/scopes pra listar
// dinamicamente; este tipo serve só pra autocomplete/IDE.
export type ScopeName =
  | "mapping.read"
  | "mapping.write"
  | "mapping.rollback"
  | "integration.read"
  | "integration.write"
  | "integration.onboard"
  | "integration.pause"
  | "quarantine.read"
  | "quarantine.discard"
  | "drift.read"
  | "drift.ignore"
  | "drift.mark_mapped"
  | "drift.delete"
  | "destination.read"
  | "route.read"
  | "user.manage"
  | "secret.read"
  | "audit.read"
  | "org.manage"
  | "internal.tenant.read"
  | "query.run"
  | "query.save"

export interface ApiToken {
  id: number
  name: string
  token_prefix: string
  // owner discriminator. Apenas um dos dois é populado.
  user_id: number | null
  service_account_id: number | null
  expires_at: string | null
  is_eternal: boolean
  scopes: ScopeName[] | null
  last_used_at: string | null
  last_used_ip: string | null
  use_count: number
  revoked_at: string | null
  created_at: string
}

export interface ApiTokenCreateRequest {
  name: string
  /** ISO datetime; null + is_eternal=true pra "nunca expira". */
  expires_at: string | null
  is_eternal?: boolean
  /** ``null``/omitted = full inherit. Lista vazia = mesmo
   *  efeito (backend normaliza). Ver docs/api-tokens.md pra lista. */
  scopes?: ScopeName[] | null
  /** Define o owner. Omitido = PAT pessoal do usuário logado. */
  service_account_id?: number | null
}

export interface ApiTokenCreateResponse {
  token: string
  api_token: ApiToken
}

// ── Service Accounts ────────────────────────────────────────

export interface ServiceAccount {
  id: number
  name: string
  description: string | null
  role: "viewer" | "operator" | "engineer" | "admin"
  organization_id: number | null
  is_active: boolean
  created_by_user_id: number | null
  created_at: string
  updated_at: string
  active_token_count: number
}

export interface ServiceAccountCreateRequest {
  name: string
  description?: string | null
  role?: "viewer" | "operator" | "engineer" | "admin"
  organization_id?: number | null
}

export interface ServiceAccountUpdateRequest {
  description?: string | null
  role?: "viewer" | "operator" | "engineer" | "admin"
  organization_id?: number | null
  is_active?: boolean
}

// ── Destinos (saída multi-destino) ───────────────────────────

/** Linha da tabela `destinations` (espelha backend DestinationRead). */
export interface Destination {
  id: string
  name: string
  kind: string
  enabled: boolean
  config: Record<string, unknown>
  delivery: Record<string, unknown>
  config_version: string
  organization_id: number | null
  created_at: string
  updated_at: string
  has_secret: boolean
}

export interface DestinationCreateRequest {
  name: string
  kind: string
  config?: Record<string, unknown>
  delivery?: Record<string, unknown>
  enabled?: boolean
  /** WRITE-ONLY — token em claro; cifrado no backend, nunca retornado. */
  hec_token?: string | null
  organization_id?: number | null
}

export interface DestinationUpdateRequest {
  name?: string
  config?: Record<string, unknown>
  delivery?: Record<string, unknown>
  enabled?: boolean
  hec_token?: string | null
  organization_id?: number | null
}

/** Um JSON Schema (Pydantic model_json_schema) — forma genérica. */
export interface JsonSchema {
  type?: string
  properties?: Record<string, JsonSchemaProperty>
  required?: string[]
  $defs?: Record<string, JsonSchema>
  [key: string]: unknown
}

export interface JsonSchemaProperty {
  type?: string
  title?: string
  description?: string
  default?: unknown
  enum?: unknown[]
  minimum?: number
  maximum?: number
  anyOf?: JsonSchemaProperty[]
  allOf?: JsonSchemaProperty[]
  $ref?: string
  [key: string]: unknown
}

/** Entrada do catálogo `GET /collectors/destinations/destination-types`. */
export interface DestinationType {
  kind: string
  label: string
  default_queue: string
  capabilities: string[]
  required_secrets: string[]
  /** Segredos aceitos sem serem obrigatórios (ex.: webhook com Bearer). */
  optional_secrets?: string[]
  config_schema: JsonSchema
  delivery_schema: JsonSchema
  delivery_defaults: Record<string, unknown>
  /** Catálogo self-describing (simetria com ProviderPlatformRead) — a galeria lê
   *  ícone/categoria/descrição/tier DAQUI, sem mapas hardcoded. */
  category?: string
  description?: string
  icon_id?: string | null
  docs_url?: string | null
  /** "stable" | "beta" | "generic" */
  tier?: string
  order?: number
}

export interface DestinationTestResult {
  ok: boolean
  detail: string
  latency_ms: number | null
}

export interface DestinationShadowResult {
  ok: boolean
  detail: string
  count: number
  formatted_preview: string | null
  latency_ms: number | null
}

export type DestinationHealthStatus =
  | "healthy"
  | "degraded"
  | "unhealthy"
  | "disabled"
  | "unknown"

export interface DestinationHealth {
  destination_id: string
  status: DestinationHealthStatus
  enabled: boolean
  breaker_state: string | null
  dlq_total: number
  dlq_24h: number
  last_dlq_at: string | null
  eps: number | null
  bytes_per_min: number | null
}

// ── saúde em lote + topologia com throughput ─

/** Estado do circuit breaker por destino. */
export type DestinationBreakerState = "closed" | "open" | "half_open" | "unknown"

/** Item de `GET /collectors/destinations/health` (saúde em lote, 1 chamada). */
export interface DestinationHealthItem {
  destination_id: string
  name: string
  kind: string
  status: DestinationHealthStatus
  enabled: boolean
  breaker_state?: DestinationBreakerState | null
  dlq_total: number
  dlq_24h: number
  last_dlq_at?: string | null
  eps?: number | null
  bytes_per_min?: number | null
}

/** Resposta de `GET /collectors/destinations/health`. */
export interface DestinationHealthBatchResponse {
  total: number
  items: DestinationHealthItem[]
}

/** Nó de destino na topologia de roteamento. */
export interface TopologyDestination {
  id: string
  name: string
  kind: string
  status: DestinationHealthStatus
  eps?: number | null
  bytes_per_min?: number | null
}

/** Aresta lógica (rota) na topologia de roteamento. */
export interface TopologyRoute {
  id: string
  name: string
  action: string
  destination_ids: string[]
  matched_per_min: number
  routed_per_min: number
  drop_per_min: number
  enabled: boolean
  is_system: boolean
}

/** Resposta de `GET /collectors/routes/topology`. */
export interface RoutingTopologyResponse {
  destinations: TopologyDestination[]
  routes: TopologyRoute[]
}

// ── Flow-view (página /flow — grafo sources→rotas→destinos com volume) ────────
export type FlowNodeStatus = "healthy" | "degraded" | "unhealthy" | "unknown"

export interface FlowSource {
  id: string
  name: string
  platform: string
  status: FlowNodeStatus
  events_per_minute: number
  eps: number
}

export interface FlowTotals {
  ingest_eps: number
  routed_per_min: number
  drop_per_min: number
  delivered_eps: number
}

export interface FlowGraph {
  generated_at: string
  window_minutes: number
  sources: FlowSource[]
  routes: TopologyRoute[]
  destinations: TopologyDestination[]
  totals: FlowTotals
}


// ── observabilidade por destino ───────────────────────

/** `destination_id` da DLQ de eventos crus que o processor não conseguiu
 *  processar. Não é um destino: só a DLQ e o reprocesso existem para ele. */
export const RAW_DLQ_ID = "__raw__"

export interface DestinationDlqEntry {
  id: string
  event_id: string
  error_kind: string
  error_detail: string | null
  payload: Record<string, unknown> | null
  organization_id: number | null
  created_at: string
}

export interface DestinationDlqResponse {
  destination_id: string
  total: number
  by_error_kind: Record<string, number>
  entries: DestinationDlqEntry[]
}

export interface DestinationTap {
  destination_id: string
  entries: Record<string, unknown>[]
}

export interface DestinationMetrics {
  destination_id: string
  available: boolean
  reason: string | null
  /** série lógica (sent/rejected/latency_avg) → [[minute_epoch, valor], ...]. */
  series: Record<string, [number, number][]>
  /** Lotes esperando no estacionamento do Kafka (destino fora do ar ou
   *  recusando). Saem sozinhos quando o destino volta. ``since`` em epoch (s). */
  parked: { batches: number; events: number; since: number | null }
  dlq_total: number
  dlq_24h: number
  by_error_kind: Record<string, number>
  breaker_state: string | null
}

// ── Rotas (motor de roteamento) ───────────────────────

export type RouteAction = "route" | "drop"

/** Condição label-driven: {campo: valor} (eq) ou {campo: {op: valor}}. */
export type RouteCondition = Record<string, unknown>

/** ação de redação de PII por campo. */
export type PiiRedactionAction = 'mask' | 'hash' | 'partial' | 'drop_field'

/** Uma regra de redação: mascara/pseudonimiza/remove um campo em raw ou normalized. */
export interface PiiRedactionRule {
  path: string
  action: PiiRedactionAction
  /** mask: largura fixa (não vaza o tamanho). */
  fixed_len?: number
  mask_char?: string
  /** hash: salt opcional (sem salt = reversível por dicionário). */
  salt?: string
  /** partial: mantém prefixo/sufixo (strings) OU N octetos iniciais (IP). */
  keep_prefix?: number
  keep_suffix?: number
  octets?: number
}

/** Spec de redação por rota: objeto versionado ou lista pura (= v1). */
export interface PiiRedactionSpec {
  version?: number
  rules: PiiRedactionRule[]
}

export type PiiRedaction = PiiRedactionSpec | PiiRedactionRule[] | null

export interface Route {
  id: string
  name: string
  priority: number
  condition: RouteCondition
  action: RouteAction
  destination_ids: string[]
  is_final: boolean
  /** Canary rollout 0-100 (100 = full). <100 = só essa fração casa. */
  canary_percent: number
  transform_ref: string | null
  /** redação de PII por rota (null = sem redação). */
  pii_redaction: PiiRedaction
  enabled: boolean
  organization_id: number | null
  created_at: string
  updated_at: string
  /** UX guard — sombreada por uma rota is_final anterior. */
  unreachable: boolean
  // ── Alavancas de redução de volume (ADR-0011) ──────────────────────
  // A nota anterior aqui dizia que a API "silenciosamente IGNORA estes campos
  // em create/update, e GET nunca os retorna". Isso deixou de ser verdade:
  // RouteCreate/RouteUpdate/RouteRead (backend/app/api/schemas_routes.py) e
  // RouteRepository.add/update expõem e persistem todos eles. Seguem opcionais
  // porque o backend aplica os defaults do modelo quando ausentes
  // (protect_detection=true, sample_percent=100, suppress_allow=0,
  // suppress_window_s=30, drop_raw=false).
  /** fail-safe de detecção — default true. Rotas protegidas NUNCA são amostradas/agregadas. */
  protect_detection?: boolean
  /** amostragem de redução 0-100 (100 = sem amostragem). Ignorado se protect_detection=true. */
  sample_percent?: number
  /** CSV de labels para assinatura de supressão (null/"" = sem supressão). */
  suppress_key?: string | null
  /** quantos eventos passam por janela de supressão (0 = desligado). */
  suppress_allow?: number
  /** janela de supressão em segundos. */
  suppress_window_s?: number
  /** descarta o bloco `raw` na entrega desta rota (lago fica com o bruto, SIEM não).
   *  default false = byte-idêntico. Ignorado se protect_detection=true. */
  drop_raw?: boolean
}

export interface RouteCreateRequest {
  name: string
  condition?: RouteCondition
  destination_ids?: string[]
  action?: RouteAction
  is_final?: boolean
  priority?: number
  enabled?: boolean
  canary_percent?: number
  transform_ref?: string | null
  pii_redaction?: PiiRedaction
  organization_id?: number | null
  /** alavancas de redução — ver nota em ``Route``. */
  protect_detection?: boolean
  sample_percent?: number
  suppress_key?: string | null
  suppress_allow?: number
  suppress_window_s?: number
  drop_raw?: boolean
}

export type RouteUpdateRequest = Partial<RouteCreateRequest>

export interface RouteAudit {
  id: string
  route_id: string
  action: string
  actor: string | null
  snapshot: Record<string, unknown>
  created_at: string
}

export interface RouteDryRunRequest {
  routes?: RouteCreateRequest[] | null
  samples?: Record<string, unknown>[] | null
  sample_size?: number
}

export interface RouteDryRunResult {
  labels: Record<string, unknown>
  destinations: string[]
  dropped: boolean
  fallback: boolean
}

export interface RouteMetrics {
  route_id: string
  /** matched/route/drop → [[minute_epoch, valor], ...] (rollups nativos). */
  series: Record<string, [number, number][]>
}

export interface RouteDryRunResponse {
  evaluated: number
  sample_source: string
  routed: number
  dropped: number
  fallback: number
  per_destination: Record<string, number>
  unreachable_route_ids: string[]
  results: RouteDryRunResult[]
}

// ── novos tipos ────────────────────────────

/** Resposta de POST /collectors/routes/reorder. */
export interface RouteReorderResponse {
  /** Lista de rotas na ordem solicitada, com as novas prioridades. */
  reordered: Route[]
}

/** Resposta de POST /collectors/destinations/{id}/dlq/reprocess. */
export interface DlqReprocessResponse {
  destination_id: string
  /** ID da task Celery enfileirada (vazio quando queued=0). */
  task_id: string
  /** Número de entradas DLQ que serão tentadas. */
  queued: number
}

/** Payload de POST /collectors/destinations/{id}/credential/rotate. */
export interface CredentialRotateRequest {
  /** Novo segredo em texto claro — WRITE-ONLY, nunca retornado. */
  new_secret: string
  /** Timestamp RFC 3339 opcional de expiração da credencial. */
  expires_at?: string | null
}

/** Resposta de POST /collectors/destinations/{id}/credential/rotate. */
export interface CredentialRotateResponse {
  destination_id: string
  secret_version: number
  secret_rotated_at: string
  secret_expires_at: string | null
  has_secret: boolean
}

/** Resposta de POST /collectors/destinations/{id}/credential/revoke. */
export interface CredentialRevokeResponse {
  destination_id: string
  /** Sempre false após revogação. */
  enabled: boolean
  secret_revoked_at: string
  /** Sempre false após revogação. */
  has_secret: boolean
}

/** Uma entrada do log de acesso à credencial. */
export interface CredentialAccessEntry {
  id: string
  destination_id: string
  actor: string | null
  /** decrypt | test | rotate | revoke */
  action: string
  organization_id: number | null
  detail: string | null
  created_at: string
}

/** Resposta paginada de GET /collectors/destinations/{id}/credential/audit. */
export interface CredentialAuditResponse {
  destination_id: string
  total: number
  entries: CredentialAccessEntry[]
}

/** Uma entrega registrada no log de lineage (Redis, TTL 7d por padrão). */
export interface LineageEntry {
  destination_id: string
  kind: string
  /** "delivered" */
  status: string
  /** Epoch UNIX em segundos. */
  ts: number
}

/** Resposta de GET /collectors/destinations/{id}/lineage?event_id=... */
export interface DestinationLineageResponse {
  destination_id: string
  event_id: string
  entries: LineageEntry[]
  retention_note: string
}

/** Resposta de GET /collectors/lineage/{event_id} (admin, org-scoped). */
export interface EventLineageResponse {
  event_id: string
  organization_id: number
  entries: LineageEntry[]
  retention_note: string
}

/** Snapshot de destinos + rotas exportado/importado via config-as-code (GitOps). */
export interface ConfigBundle {
  /** Versão do formato do bundle (ex.: "1.0"). */
  version: string
  /** Timestamp UTC da exportação. */
  exported_at: string
  organization_id: number | null
  /** Destinos (sem secret_ref — has_secret indica presença de credencial). */
  destinations: Destination[]
  routes: Route[]
}

/** Dif de um destino após import. */
export interface DestinationDiff {
  name: string
  /** "created" | "updated" | "unchanged" */
  status: string
  id: string | null
}

/** Dif de uma rota após import. */
export interface RouteDiff {
  name: string
  /** "created" | "updated" | "unchanged" */
  status: string
  id: string | null
}

/** Resposta de POST /collectors/config/import. */
export interface ConfigImportResponse {
  dry_run: boolean
  destinations: DestinationDiff[]
  routes: RouteDiff[]
}

/** Payload de POST /collectors/config/import. */
export interface ConfigImportRequest {
  bundle: ConfigBundle
  /** dest_name → segredo em texto claro; cifrado antes de persistir. */
  secrets?: Record<string, string>
  /** true = validar + diff apenas; false = persistir. */
  dry_run?: boolean
}

// ─────────────────────────────────────────────────────────────────────────────
// Plano de Querys (busca federada, jobs async, detecções, correlação)
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Catálogo de capacidade de query de uma plataforma/dialeto.
 * Fonte: GET /providers/query-capabilities (apenas autenticado).
 */
export interface QueryCapabilityRead {
  dialect: QueryDialect
  /** capability string, ex. "query:opensearch_dsl". */
  capability: string
  /** modos suportados, ex. ["live"] | ["live","data_lake"] | ["passthrough"]. */
  modes: string[]
  supports_async: boolean
  /** janela máxima por query (segundos); null = sem limite declarado. */
  max_window_seconds?: number | null
  /** rate-limit declarado (texto livre, ex. "45/min/tenant"); null = não declarado. */
  rate_limit?: string | null
  required_secrets?: string[]
  ocsf_mapping_version?: string
  /** spec kinds aceitos pela fonte, ex. ["passthrough","sigma"]. */
  spec_kinds?: string[]
  /** plataformas que suportam este dialeto. */
  supported_by?: string[]
}

/** Status do job: `partial` = alguma fonte falhou; `cancelled` = espera local interrompida. */
export type QueryJobStatus = "submitted" | "running" | "finished" | "partial" | "failed" | "cancelled"

/**
 * Status por fonte (vocabulário do backend EE): `answered` (respondeu),
 * `partial` (resultado truncado no teto de bytes), `failed`,
 * `submitted_to_vendor` (aguardando o fornecedor), `cancelled`, `unknown` (legado).
 */
export type QueryJobSourceStatus =
  | "answered"
  | "partial"
  | "failed"
  | "submitted_to_vendor"
  | "cancelled"
  | "unknown"

/** Origem do job: submetido por pessoa/cliente de API ou por regra de correlação. */
export type QueryJobOrigin = "manual" | "correlation"

/** Resultado por-fonte dentro de um job federado. */
export interface QueryJobSourceRead {
  integration_id: number
  /** Nome/plataforma da integração AGORA (`null` se ela foi excluída). */
  integration_name?: string | null
  platform?: string | null
  /** Vocabulário conhecido; valor novo do servidor cai no rótulo genérico da UI. */
  status: QueryJobSourceStatus
  count: number
  error?: string | null
  /** Resultado truncado no teto de bytes por fonte. */
  partial: boolean
  /** Linhas em `GET /search/history/result/{search_id}` (dono + org). */
  search_id?: string | null
}

/** Integração-alvo de um job (inclusive as que ainda não começaram). */
export interface QueryJobTargetRead {
  integration_id: number
  integration_name?: string | null
  platform?: string | null
}

/** Job de query federada. Resposta de GET /query-jobs/{job_id}. */
export interface QueryJobRead {
  job_id: string
  status: QueryJobStatus
  dialect: QueryDialect
  organization_id?: number
  organization_name?: string | null
  integration_ids: number[]
  targets?: QueryJobTargetRead[]
  /** Statement EXECUTADO (em Sigma, o já traduzido). */
  statement: string
  spec_kind?: QuerySpecKind
  /** Regra Sigma digitada, antes da tradução. `null` em passthrough. */
  original_statement?: string | null
  from_ts: string
  to_ts: string
  allow_partial_results?: boolean
  total_results: number
  per_source: QueryJobSourceRead[]
  sources_total?: number
  sources_done?: number
  origin?: QueryJobOrigin
  correlation_rule_id?: number | null
  /** Autor (nome/e-mail/login); `null` para agendamento, service account ou usuário excluído. */
  created_by?: string | null
  is_mine?: boolean
  error_message?: string | null
  created_at?: string
  finished_at?: string | null
}

/** Filtros de GET /query-jobs (total no header `X-Total-Count`). */
export interface QueryJobListParams {
  limit?: number
  offset?: number
  organization_id?: number | null
  status?: QueryJobStatus[]
  mine?: boolean
  origin?: QueryJobOrigin | null
  q?: string
}

/** Página da lista de jobs: itens + total da população filtrada. */
export interface QueryJobListPage {
  items: QueryJobRead[]
  total: number
  offset: number
  limit: number
}

/** Teto de um dialeto entre as integrações acessíveis (GET /query-jobs/limits). */
export interface QueryDialectLimitRead {
  dialect: string
  /** Menor teto entre as integrações do dialeto; `null` = sem teto declarado. */
  max_window_seconds?: number | null
  spec_kinds: string[]
  supports_async: boolean
  rate_limit?: string | null
}

/** Integração consultável, com a capacidade resolvida por integração. */
export interface QueryJobTargetLimitRead {
  integration_id: number
  integration_name: string
  platform: string
  organization_id: number
  organization_name?: string | null
  is_active: boolean
  dialect: string
  max_window_seconds?: number | null
  spec_kinds: string[]
  supports_async: boolean
}

/** O que a UI precisa para impedir seleção inválida ANTES do envio. */
export interface QueryJobLimitsRead {
  max_sources_per_job: number
  org_rate_limit_per_minute: number
  same_organization_required: boolean
  same_dialect_required: boolean
  dialects: QueryDialectLimitRead[]
  targets: QueryJobTargetLimitRead[]
}

export interface QueryJobBulkCancelError {
  id: string
  /** `not_found` (inexistente ou fora do escopo) | `already_finished`. */
  code: string
  message: string
  status?: string | null
}

/** Resposta de POST /query-jobs/bulk/cancel. */
export interface QueryJobBulkCancelResponse {
  processed: number
  cancelled: number
  cancelled_ids: string[]
  errors: QueryJobBulkCancelError[]
}

/** Payload de POST /query-jobs (202 → QueryJobRead com status submitted). */
export interface QueryJobSubmitRequest {
  integration_ids: number[]
  statement: string
  from_ts: string
  to_ts: string
  dialect?: QueryDialect
  allow_partial_results?: boolean
  spec_kind?: QuerySpecKind
}

/** `inflight` = detecção emitida pela correlação EM VOO (antes do SIEM). */
export type DetectionSource = "scheduled_query" | "live_query" | "correlation" | "inflight"
export type DetectionStatus = "open" | "ack" | "closed"

/** Ordenação aceita por `GET /detections` (padrão `-last_seen`). */
export type DetectionSort = "-last_seen" | "last_seen" | "-severity" | "severity" | "-created_at" | "created_at"

/** Filtros comuns a `GET /detections` e `GET /detections/counts` (mesmo predicado). */
export interface DetectionFilterParams {
  organization_id?: number | null
  severity_id?: number[]
  min_severity_id?: number
  source?: DetectionSource[]
  /** Busca no nome (ou id) da regra. */
  q?: string
}

/** Parâmetros de `GET /detections`: filtros + status + ordenação + página. */
export interface DetectionListParams extends DetectionFilterParams {
  status_filter?: DetectionStatus
  sort?: DetectionSort
  offset?: number
  /** 1..500 */
  limit?: number
}

/** `GET /detections/counts` — totais por status sob os mesmos filtros da lista. */
export interface DetectionCountsResponse {
  total: number
  by_status: Record<DetectionStatus, number>
  generated_at: string
}

/** `POST /detections/bulk/status` (QUERY_RUN, até 500 ids). */
export interface DetectionBulkStatusRequest {
  ids: number[]
  status: DetectionStatus
}

export interface DetectionBulkStatusResponse {
  processed: number
  /** Mudaram de status (cada um emitiu o evento de transição, se ligado). */
  updated: number
  /** Já estavam no status pedido. */
  unchanged: number
  errors: Array<{ id: number; code: string; message: string }>
}

/** Detecção de 1ª classe. NÃO confundir com Alert (coleta). */
export interface DetectionRead {
  id: number
  organization_id: number
  /** Nome da organização dona (`null` só se a org sumiu entre a leitura e o join). */
  organization_name?: string | null
  source: DetectionSource
  source_query_id?: number | null
  integration_id?: number | null
  dialect?: QueryDialect | null
  rule_id?: string | null
  rule_name?: string | null
  /** severidade OCSF (1=Informational … 6=Fatal); default 4 (High). */
  severity_id: number
  status: DetectionStatus
  dedup_key: string
  count?: number
  suppression_window_seconds?: number
  first_seen?: string | null
  last_seen?: string | null
  search_result_id?: number | null
  ocsf_ref?: string | null
  created_at?: string
}

/** Payload de PATCH /detections/{id}. */
export interface DetectionStatusUpdate {
  status: DetectionStatus
}

/**
 * Operadores de filtro. Os 7 primeiros valem nos dois modos; `in`, `nin` e
 * `exists` só existem no motor EM VOO (`INFLIGHT_ALLOWED_OPS`) — o motor em lote
 * descarta o item inteiro no primeiro operador que não entende, e a API recusa
 * com 422 uma regra batch que os use.
 */
export type WhereOp = "eq" | "ne" | "contains" | "gt" | "lt" | "gte" | "lte" | "in" | "nin" | "exists"

/** Operadores que só o motor em voo entende. */
export const INFLIGHT_ONLY_OPS: readonly WhereOp[] = ["in", "nin", "exists"]

/**
 * Filtro de uma regra de correlação (where_json). O TIPO do valor segue o
 * operador — e isso não é conveniência: `in`/`nin` precisam de lista (uma
 * string "a,b" viraria lista de 3 caracteres) e `exists` precisa de booleano
 * (a string "false" é verdadeira). O backend valida o par op/valor.
 */
export interface WhereFilter {
  field: string
  op: WhereOp
  value: string | string[] | boolean
}

/**
 * Tipo da regra. `threshold` = a clássica (AND de filtros + agrupamento +
 * contagem). `sequence` = entre FONTES, só em voo: várias pernas, cada uma com
 * o próprio filtro e o próprio caminho de junção, fechando quando todas foram
 * vistas para o mesmo valor dentro de `window_seconds`.
 */
/**
 * `absence` (ADR-0016): vigia um evento que tem de continuar chegando. `where`
 * é o evento ESPERADO, `group_by_field` a chave VIGIADA, `window_seconds` o
 * PRAZO de silêncio (teto próprio de 7 d) e `absence_forget_seconds` diz
 * depois de quanto silêncio a chave deixa de ser esperada. Só em voo.
 */
export type CorrelationRuleType = "threshold" | "sequence" | "absence"

/**
 * Uma perna de uma regra `sequence` (X1). `join_path` é o caminho da entidade
 * NESTA fonte — Okta escreve `normalized.user.name`, Sophos escreve
 * `normalized.actor.user.name`; é assim que as duas caem na mesma chave.
 * `stream` opcional restringe a perna a um stream (`_centralops.stream`).
 */
export interface SequenceLeg {
  label?: string
  stream?: string
  where: WhereFilter[]
  join_path: string
}

/** Regra de correlação cross-source. `rule_type` = threshold | sequence. */
export interface CorrelationRuleRead {
  id: number
  organization_id: number
  /** Nome da organização dona da regra (coluna "Organização" para escopo global). */
  organization_name?: string | null
  name: string
  description?: string | null
  enabled: boolean
  severity_id: number
  rule_type: CorrelationRuleType | string
  /** Pernas de uma regra `sequence`; vazio nas regras `threshold`. */
  legs?: SequenceLeg[]
  /** Ausência (ADR-0016): esquecimento em segundos. `null`/ausente = 3 × prazo. */
  absence_forget_seconds?: number | null
  /**
   * ADR-0015 — discriminador de execução da regra.
   * `batch` (default) = avaliada ao final de uma busca federada, sobre os
   * resultados dela. `inflight` = avaliada POR EVENTO no pipeline de ingestão,
   * emitindo Detection ANTES de o dado chegar ao SIEM.
   *
   * Em `inflight` os campos de agregação (`min_count`, `window_seconds`,
   * `timestamp_field`) são IGNORADOS — não há janela sobre um único evento — e
   * `group_by_field` muda de papel: vira o seletor da chave de dedup da
   * Detection (ausente ⇒ uma Detection por regra por janela de supressão).
   */
  /**
   * ADR-0015 — quem sobrevive ao teto de avaliação por ciclo
   * (`INFLIGHT_MAX_RULES_PER_CYCLE`, 50 no default), na ordem
   * `eval_priority DESC, id ASC`. Só tem efeito em `inflight`; em `batch` a
   * regra é avaliada sempre e o campo fica inerte.
   *
   * Toda regra nasce com 0, então sem ninguém digitar um número o corte fica
   * sendo o histórico — as de MENOR id, isto é, as mais antigas — e a regra
   * recém-escrita é a primeira a ficar de fora. NEGATIVO é válido e útil:
   * rebaixa a regra sem desabilitá-la, cedendo a vaga no teto.
   *
   * Faixa: int32 com sinal, porque a coluna é `Column(Integer)` (4 bytes no
   * Postgres). Fora dela a API devolve 422.
   */
  eval_priority: number
  eval_mode: "batch" | "inflight"
  group_by_field?: string | null
  min_count: number
  window_seconds: number
  timestamp_field?: string | null
  where: WhereFilter[]
  suppression_window_seconds?: number
  created_at?: string
  /**
   * ADR-0015 W1.4 — a Detection desta regra sai como evento OCSF 2004 roteado
   * (chega ao SIEM). Decisão POR REGRA; o env `INFLIGHT_EMIT_OCSF_EVENT` é o
   * "emite tudo". Só tem efeito em `inflight`.
   */
  emit_event?: boolean
  /**
   * W1.1 — agendamento em lote: a regra `batch` ganha a própria busca. A cada
   * `schedule_seconds` o beat submete a query salva `schedule_query_id` sobre
   * `[now - lookback, now]` e o finish avalia só esta regra. `null` = manual.
   */
  schedule_seconds?: number | null
  schedule_query_id?: number | null
  /** `null` = automático (`window_seconds` + período). */
  schedule_lookback_seconds?: number | null
  /** Observabilidade do agendamento: rodou? quando? qual job? deu erro? */
  schedule_next_run_at?: string | null
  schedule_last_run_at?: string | null
  schedule_last_job_id?: string | null
  schedule_last_error?: string | null
  /** W1.5 — teto de chaves de dedup por ciclo desta regra. `null` = env (256). */
  max_dedup_keys?: number | null
  /**
   * ADR-0015 — a regra está HABILITADA e mesmo assim não é avaliada no ciclo em
   * voo. Duas causas caem neste mesmo `true`, porque terminam no mesmo lugar (a
   * regra verde que nunca dispara): ela ficou fora do teto de regras por ciclo,
   * ou o `where` dela não compila. Quem precisa distinguir lê os contadores
   * SEPARADOS de `CorrelationLimitsRead` — juntá-los ali esconderia a segunda.
   *
   * Opcional porque só vem calculado com `include_inflight_status=true`. Sem o
   * opt-in o backend devolve `false`, e esse `false` significa NÃO CALCULADO,
   * nunca "está rodando": quem for renderizar o aviso tem de ter pedido o
   * cálculo, senão pinta de verde uma regra que ninguém avaliou.
   */
  not_evaluated_inflight?: boolean
}

export interface CorrelationRuleCreate {
  name: string
  description?: string
  enabled?: boolean
  severity_id?: number
  /** Omitido ⇒ `threshold`. `sequence` exige `eval_mode: "inflight"` e `legs`. */
  rule_type?: CorrelationRuleType
  /** Só em `sequence`: 2 a `INFLIGHT_MAX_LEGS` pernas. */
  legs?: SequenceLeg[]
  /** Ausência (ADR-0016): esquecimento em segundos. `null`/ausente = 3 × prazo. */
  absence_forget_seconds?: number | null
  /** Obrigatório em `threshold`; ignorado em `sequence` (a junção é por perna). */
  group_by_field?: string
  min_count?: number
  window_seconds?: number
  timestamp_field?: string
  where?: WhereFilter[]
  suppression_window_seconds?: number
  /** ADR-0015. Omitido ⇒ "batch" (nenhuma regra entra no hot path por omissão). */
  eval_mode?: "batch" | "inflight"
  /** ADR-0015. Omitido ⇒ 0, o mesmo `server_default` da coluna. Ver `CorrelationRuleRead`. */
  eval_priority?: number
  /** W1.4 — só em `inflight`. Default false. */
  emit_event?: boolean
  /** W1.1 — só em `batch`; vai JUNTO com `schedule_query_id` (422 se um só). */
  schedule_seconds?: number
  schedule_query_id?: number
  schedule_lookback_seconds?: number
  /** W1.5 — só em `inflight`. Vazio = env. */
  max_dedup_keys?: number
  organization_id?: number
}

export interface CorrelationRuleUpdate {
  name?: string
  description?: string
  enabled?: boolean
  severity_id?: number
  /** ADR-0015. Ausente no PATCH ⇒ mantém o modo atual. */
  eval_mode?: "batch" | "inflight"
  /**
   * ADR-0015. Ausente no PATCH ⇒ mantém a prioridade atual; enviar `0` REBAIXA
   * para o default, e é um valor, não um sinônimo de ausente.
   */
  eval_priority?: number
  rule_type?: CorrelationRuleType
  /** Substitui TODAS as pernas (não é diff). */
  legs?: SequenceLeg[]
  /** Ausência (ADR-0016): esquecimento em segundos. `null`/ausente = 3 × prazo. */
  absence_forget_seconds?: number | null
  group_by_field?: string
  min_count?: number
  window_seconds?: number
  timestamp_field?: string
  where?: WhereFilter[]
  suppression_window_seconds?: number
  emit_event?: boolean
  /** `0` = DESLIGAR o agendamento (o backend ignora `null` no PATCH). */
  schedule_seconds?: number
  schedule_query_id?: number
  /** `0` = voltar ao automático. */
  schedule_lookback_seconds?: number
  /** `0` = voltar ao teto do env. */
  max_dedup_keys?: number
}

/** Payload de POST /correlation-rules/preview (ADR-0015, Fase 3). */
export interface CorrelationRulePreviewRequest {
  vendor: string
  event_type: string
  where: WhereFilter[]
  /**
   * Vocabulário cobrado da regra. OMITIR NÃO É NEUTRO: o backend assume
   * `inflight` (10 operadores) — default OPOSTO ao da criação de regra, que
   * nasce `batch` (7). Um formulário em modo batch que não manda o campo recebe
   * um veredito verde para uma regra que o motor batch descarta no 1º filtro.
   * Mande sempre o modo do formulário.
   */
  eval_mode?: "batch" | "inflight"
  limit?: number
  organization_id?: number
}

/**
 * Estado do preview — NUNCA colapsar em "0 de N":
 * - `ok`: avaliou contra amostras reais, `clauses` tem o veredito por cláusula.
 * - `empty`: nenhuma amostra para esse vendor/event_type (não é "não casou").
 * - `unavailable`: telemetria (reservoir) fora do ar — não é "não casou".
 * - `invalid`: a regra não compila; `reason` traz o motivo (vocabulário fechado).
 */
export type CorrelationRulePreviewState = "ok" | "empty" | "unavailable" | "invalid"

/**
 * Veredito de UMA cláusula sobre o conjunto de amostras. `path_resolved` e
 * `matched` são medidas DIFERENTES: `path_resolved=0` = "o campo não existe
 * onde você apontou"; `path_resolved=N, matched=0` = "existe e o valor não bate".
 */
export interface CorrelationRuleClauseVerdict {
  index: number
  field_path: string
  op: WhereOp
  path_resolved: number
  matched: number
  observed: string[]
}

/** Resposta de POST /correlation-rules/preview. Espelha `PreviewResult` (backend). */
export interface CorrelationRulePreviewResult {
  state: CorrelationRulePreviewState
  sample_count: number
  matched: number
  oldest_event_time: string | null
  newest_event_time: string | null
  clauses: CorrelationRuleClauseVerdict[]
  /** Só presente quando `state === "invalid"`: "bad_json"|"empty_where"|"unknown_op"|"over_cap". */
  reason: string | null
  /**
   * Modo em que o veredito foi PRODUZIDO — vem em TODOS os estados, inclusive
   * `empty`/`unavailable`/`invalid`. Renderize junto do número: a mesma regra
   * muda de veredito conforme o modo (`exists` é legítimo em voo e inexistente
   * no batch), então "0 de 25" sem o modo não responde a pergunta seguinte.
   */
  eval_mode: "batch" | "inflight"
}

/**
 * Resposta de GET /correlation-rules/limits (ADR-0015) — por que a regra que o
 * operador acabou de escrever pode não estar rodando.
 *
 * Os tetos são POR ORG e a resposta é sempre de UMA org: não existe agregação
 * cross-tenant aqui, porque a soma de tetos não descreve organização nenhuma.
 */
export interface CorrelationLimitsRead {
  organization_id: number
  /**
   * "Onde chega o alerta?" — regras em voo HABILITADAS cuja Detection fica só
   * no banco: `emit_event` desligado na regra e `INFLIGHT_EMIT_OCSF_EVENT`
   * desligado no ambiente. Opcional: um Core anterior a este campo não o manda.
   */
  inflight_rules_not_emitting?: number
  /** `INFLIGHT_EMIT_OCSF_EVENT` como o processo da API o lê. */
  emit_env_enabled?: boolean
  /**
   * Rotas habilitadas (da org ou globais, ação `route`, com destino) cuja
   * condição admite eventos de detecção da CentralOps (`detection_matched`,
   * `stream`/`event_type`/`vendor` de detecção, ou catch-all).
   */
  detection_routes_count?: number
  /** Existe destino `is_default` habilitado (org ou global): evento sem rota ainda chega a algum lugar. */
  default_destination_exists?: boolean
  /**
   * ADR-0016 — regras de ausência habilitadas cujo último tique NÃO pôde
   * avaliar (sem batimento do observador ou fonte atrasada). Não é "a fonte
   * está calada": é "o motor não pôde afirmar nada". Opcional: API anterior
   * ao motor de ausência não manda o campo.
   */
  absence_unobservable_rules?: number
  /** Teto de CRIAÇÃO. É 4x o de avaliação, e essa distância É o problema. */
  creation_cap: number
  /**
   * Teto de AVALIAÇÃO por ciclo COMO O PROCESSO DA API O LÊ — o nome longo é do
   * backend e existe porque o campo pode mentir: a var não é hot-reloadable e,
   * se um dia for declarada só nos workers, a API segue respondendo o default
   * enquanto o coletor corta em outro número. Ao exibir, diga de onde veio.
   */
  inflight_cap_as_seen_by_api: number
  /**
   * `false` ⇒ teto 0, avaliação em voo DESLIGADA neste processo. Campo próprio
   * e não um `0` para a UI interpretar: 0 é kill-switch legítimo de ambiente, e
   * ler "0 avaliadas" como "nenhuma regra" é a resposta errada para o operador
   * que TEM regras e desligou o motor.
   */
  inflight_evaluation_enabled: boolean
  /** Regras em voo habilitadas, sem teto nenhum — impede "desligada" de virar "você não tem regras". */
  inflight_enabled_total: number
  /** Quantas ficam FORA da janela do teto. Como o corte é por id ASC, são as MAIS RECENTES. */
  truncated_count: number
  /** Quantas, DENTRO do teto, não compilam. Causa distinta: elevar o teto não conserta esta. */
  uncompilable_count: number
}

/**
 * Resposta de GET /correlation-rules/{id}/metrics (ADR-0015).
 *
 * TODA métrica é `number | null`, e `null` é valor de primeira classe:
 *   - `0`    = a série foi lida e soma zero — "esta regra não disparou";
 *   - `null` = a leitura FALHOU (store fora do ar) — "não sei".
 *
 * Renderizar `null` como 0 destrói o único motivo de o backend usar a leitura
 * estrita: pinta a tela de "0 disparos" durante uma indisponibilidade do Redis,
 * que é o pior desfecho num contador usado para decidir desligar uma regra.
 */
export interface CorrelationRuleMetricsRead {
  rule_id: number
  organization_id: number
  range_minutes: number
  /** Eventos casados na janela. Pode ser >> nº de Detections (dedup + teto de chaves no meio). */
  matches: number | null
  /**
   * Matches DESCARTADOS por estouro do teto de chaves distintas no ciclo.
   * Vai SEMPRE ao lado de `matches`: no dataset de produção uma regra com
   * `group_by` de alta cardinalidade estoura o teto em 74% dos ciclos (máx. 192
   * chaves contra teto de 50). `matches` alto COM `overflow` alto é diagnóstico
   * de cardinalidade, não bug — e é indetectável olhando só para `matches`.
   */
  overflow: number | null
  /**
   * razão → contagem, só para as razões atribuíveis a uma regra. Dict aberto de
   * propósito: uma razão nova nasce visível aqui em vez de precisar de um campo.
   */
  errors: Record<string, number | null>
  /**
   * ADR-0016 — só em regras `absence`, lidos do último tique: chaves vigiadas,
   * chaves caladas agora, estado do tique (`ok` | `unobservable` | `lagging` |
   * `unavailable`) e o instante dele (epoch s). `null`/ausente = não lido.
   */
  absence_tracked?: number | null
  absence_silent?: number | null
  absence_state?: string | null
  absence_last_tick?: number | null
}

/** Ações de POST /correlation-rules/bulk. Todas exigem `query.save`. */
export type CorrelationRuleBulkAction =
  | "enable"
  | "disable"
  | "delete"
  | "set_priority"
  | "set_emit_event"
  | "set_severity"

/** Corpo de POST /correlation-rules/bulk (até 200 ids). */
export interface CorrelationRuleBulkRequest {
  ids: number[]
  action: CorrelationRuleBulkAction
  /** `set_priority`: inteiro; `set_emit_event`: booleano; `set_severity`: 0–6 ou 99. */
  value?: number | boolean
  /** Só em `set_priority`: valor fixo ou soma ao atual. */
  priority_mode?: "set" | "delta"
  /** `true` simula sem gravar (confirmação "X ficarão fora do teto"). */
  dry_run?: boolean
}

export interface CorrelationRuleBulkWarning {
  /** `inflight_over_cap` | `inflight_uncompilable` | `inflight_evaluation_disabled` | … */
  code: string
  message: string
}

export interface CorrelationRuleBulkItem {
  id: number
  ok: boolean
  outcome: "updated" | "deleted" | "unchanged" | "failed"
  code?: string | null
  message?: string | null
  warnings: CorrelationRuleBulkWarning[]
}

/** Efeito de um lote sobre o conjunto avaliado em voo de UMA organização. */
export interface CorrelationInflightImpact {
  organization_id: number
  organization_name?: string | null
  inflight_cap: number
  evaluated_before: number
  evaluated_after: number
  /** Regras DO LOTE que ficam habilitadas em voo e NÃO serão avaliadas. */
  left_out_ids: number[]
  /** Regras FORA do lote que deixam de ser avaliadas. */
  displaced_ids: number[]
  /** Regras FORA do lote que passam a ser avaliadas. */
  newly_evaluated_ids: number[]
}

export interface CorrelationRuleBulkResponse {
  action: CorrelationRuleBulkAction | string
  dry_run: boolean
  processed: number
  succeeded: number
  unchanged: number
  failed: number
  items: CorrelationRuleBulkItem[]
  errors: { id: number; code: "not_found" | "priority_out_of_range" | "write_failed" | string; message: string }[]
  inflight_impact: CorrelationInflightImpact[]
}

/** Corpo de POST /correlation-rules/import. `dry_run` é `true` por padrão no backend. */
export interface CorrelationRuleImportRequest {
  organization_id?: number
  /** Formato do GET (campos de identidade/estado são ignorados). Até 200. */
  rules: Record<string, unknown>[]
  dry_run: boolean
}

export interface CorrelationRuleImportItem {
  index: number
  name?: string | null
  ok: boolean
  status: "valid" | "created" | "rejected"
  id?: number | null
  code?: string | null
  reason?: string | null
  http_status?: number | null
  message?: string | null
  warnings: CorrelationRuleBulkWarning[]
}

export interface CorrelationRuleImportResponse {
  organization_id: number
  dry_run: boolean
  total: number
  valid: number
  created: number
  rejected: number
  ignored_fields: string[]
  items: CorrelationRuleImportItem[]
  errors: { index: number; name?: string | null; code: string; reason?: string | null; message: string }[]
}

// ── OCSF governance ────────────────────────────────────────────
export type OcsfEnforcementMode = "tag_and_pass" | "quarantine" | "fail_closed"

export interface OcsfPolicy {
  organization_id: number
  organization_name: string | null
  enforcement_mode: OcsfEnforcementMode
  is_default: boolean
  /** Última alteração (explícita ou "voltar ao padrão"); `null` = nunca mudou. */
  updated_at?: string | null
  /** Autor da última alteração (trilha de auditoria); `null` = sem registro. */
  updated_by?: OcsfPolicyActor | null
}

export interface OcsfPolicyActor {
  user_id: number | null
  username: string | null
  display_name: string | null
  email: string | null
}

export interface OcsfComplianceItem {
  integration_id: number
  integration_name: string | null
  organization_id: number | null
  enforcement_mode: OcsfEnforcementMode
  invalid_quarantined_24h: number
  organization_name?: string | null
  /** `true` só quando a contagem é medição (validação ligada E modo `quarantine`). */
  measured?: boolean
  /** Eventos verificados e inválidos na janela `days`, em qualquer modo. */
  checked?: number
  invalid?: number
  /** Motivo → eventos (sem os válidos). Enum fechado do validador. */
  reasons?: Record<string, number>
}

/** Agregado por organização (`group_by=organization`). */
export interface OcsfComplianceOrgItem {
  organization_id: number
  organization_name: string | null
  enforcement_mode: OcsfEnforcementMode
  is_default: boolean
  measured: boolean
  integrations: number
  invalid_quarantined_24h: number
  checked?: number
  invalid?: number
  reasons?: Record<string, number>
}

export interface OcsfCompliance {
  validation_enabled: boolean
  global_default: OcsfEnforcementMode
  ocsf_version: string
  items: OcsfComplianceItem[]
  generated_at?: string
  /** Janela das contagens, em horas. */
  window_hours?: number
  /** Janela de `checked`/`invalid`/`reasons`, em dias UTC. */
  days?: number
  organizations?: OcsfComplianceOrgItem[] | null
}

/** `POST /ocsf/policies/bulk`. */
export interface OcsfPolicyBulkResponse {
  processed: number
  updated: number
  unchanged: number
  errors: ApiBulkItemError[]
  items: OcsfPolicy[]
}
