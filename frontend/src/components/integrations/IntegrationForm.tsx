import type React from "react"
import { useEffect, useMemo, useState } from "react"
import { Trans, useTranslation } from "react-i18next"
import type {
  AuthFieldRead,
  CollectionFilterFieldRead,
  CreateIntegrationRequest,
  Integration,
  Organization,
  ProviderPlatformRead,
  PlatformType,
  UpdateIntegrationRequest,
} from "@/types"
import * as api from "@/services/api"
import { useEdition } from "@/contexts/EditionContext"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { TileGallery, type Tile } from "@/components/shared/TileGallery"
import { Notice } from "@/components/ui/Notice/Notice"
import {
  CollectionFiltersSection,
  serializeFilters,
  type CollectionFilterValues,
} from "@/components/integrations/CollectionFiltersSection"
import { brandIconFor } from "@/lib/brand-icons"
import { safeExternalHref } from "@/lib/safeUrl"
import { useFirstInvalidFocus } from "@/hooks/useFirstInvalidFocus"
import { AWS_ROLE_SETUP_KEY, AwsRoleSetupPanel } from "./AwsRoleSetupPanel"

// R2-8.3: campos de runtime (`auth_fields` varia por plataforma) entram com a
// chave `dynamic:${field.key}` — é exatamente o caso que motivou o
// `registerField` por Map em vez de `useRef` nomeado (ver useFirstInvalidFocus.ts).
type IntegrationFormField =
  | "organizationId"
  | "name"
  | "clientId"
  | "clientSecret"
  | "indexerUrl"
  | "indexerUsername"
  | "indexerPassword"
  | "managerUrl"
  | "managerApiUsername"
  | "managerApiPassword"
  | `dynamic:${string}`

// Fonte única da verdade do ícone: o catálogo do backend (PlatformRegistration de
// cada vendor) já declara `icon_id` como SLUG DE MARCA (ex.: "wazuh",
// "crowdstrike", "microsoft"). Não há mais mapa platform→marca duplicado aqui —
// adicionar/ajustar um vendor é só no backend. Sem icon_id (fallback estático
// sophos/wazuh) usamos o próprio platform como slug; brandIconFor faz o fallback
// final para um glifo genérico.
function platformIcon(platform: string, iconId?: string | null, size = 28): React.ReactNode {
  return brandIconFor(iconId ?? platform, { size })
}

// Catálogo de plataformas é 100% plugin-driven: display_name/description/category/
// icon vêm do backend (PlatformRegistration de cada vendor, via GET /providers/
// platforms). Adicionar um vendor NÃO toca esta tela — ele aparece e é agrupado
// pela `category` automaticamente na TileGallery.

type IntegrationFormMode = "create" | "edit"

interface IntegrationFormProps {
  mode: IntegrationFormMode
  organizations?: Organization[]
  integration?: Integration | null
  loading?: boolean
  onCancel?: () => void
  onSubmit: (payload: CreateIntegrationRequest | UpdateIntegrationRequest) => Promise<void>
}

// A11Y-15/LAY-23: mesmo tratamento visual do primitivo `Input`/`Select`
// (`border-border-field` — não `border-border`, que dá 1.31:1 de contraste —
// e `focus-ring`, a ÚNICA estratégia de foco do design system; o
// `focus:border-primary-500` anterior não é acessível o bastante sozinho).
const selectCls =
  "h-9 w-full rounded-md border border-border-field bg-surface-tertiary px-3 text-sm text-text transition-colors hover:border-border-field-hover focus-ring disabled:cursor-not-allowed disabled:opacity-50"

// Platforms with custom form blocks — these bypass the generic DynamicAuthField renderer
const CUSTOM_BLOCK_PLATFORMS = new Set<string>(["sophos", "wazuh"])

// Campos dinâmicos que o backend DEVOLVE na leitura (colunas do Integration) e
// por isso podem vir preenchidos na edição. Segredos nunca voltam, e chaves sem
// coluna (ex.: `layout` do lake, guardado em config_json) também não.
const PREFILLABLE_DYNAMIC_KEYS = ["client_id", "tenant_id", "base_url", "region"] as const
type PrefillableKey = (typeof PREFILLABLE_DYNAMIC_KEYS)[number]
const PREFILLABLE_KEY_SET = new Set<string>(PREFILLABLE_DYNAMIC_KEYS)

function dynamicPrefill(
  integration: Integration | null | undefined,
  platform: string,
): Record<string, string | boolean> {
  if (!integration || integration.platform !== platform) return {}
  const values: Record<string, string | boolean> = {}
  for (const key of PREFILLABLE_DYNAMIC_KEYS) {
    const value = integration[key as PrefillableKey]
    if (typeof value === "string" && value) values[key] = value
  }
  // O backend só devolve verify_ssl para a plataforma que o declara; sem isto a
  // caixa aparecia desmarcada na edição mesmo com a verificação ligada.
  if (typeof integration.verify_ssl === "boolean") values.verify_ssl = integration.verify_ssl
  return values
}

// Variantes partner/organization do Sophos (sophos_partner/sophos_organization):
// a IMPORTAÇÃO de tenants (materialização multi-tenant) é feature Enterprise —
// o card ganha badge "Enterprise" quando a edição corrente não a licencia.
// (Mesma heurística do aviso de import mais abaixo: `startsWith("sophos_")`.)
// Card que cria um PAI (partner/organization) cujas filhas saem da descoberta —
// feature Enterprise. O catálogo declara ``variant``; o prefixo ``sophos_`` fica
// como fallback para um backend anterior ao campo.
const isParentVariant = (d: Pick<ProviderPlatformRead, "platform" | "variant"> | null | undefined) =>
  !!d && (d.variant ? d.variant !== "" : d.platform.startsWith("sophos_"))

function formatScheduleSeconds(seconds: number): string {
  if (seconds < 60) return `${seconds}s`
  const mins = Math.floor(seconds / 60)
  if (mins < 60) return `${mins} min`
  const hours = Math.floor(mins / 60)
  return `${hours}h`
}

interface DynamicAuthFieldProps {
  field: AuthFieldRead
  value: string | boolean
  onChange: (val: string | boolean) => void
  disabled?: boolean
  /** R2-8.3: registra o elemento p/ foco automático no 1º campo inválido. */
  fieldRef?: (el: HTMLElement | null) => void
  invalid?: boolean
  errorId?: string
}

const DynamicAuthField: React.FC<DynamicAuthFieldProps> = ({ field, value, onChange, disabled, fieldRef, invalid, errorId }) => {
  const { t } = useTranslation("integrations")
  const inputId = `auth-field-${field.key}`
  const helperId = field.help_text ? `${inputId}-helper` : undefined
  const describedBy = invalid && errorId ? [helperId, errorId].filter(Boolean).join(" ") : helperId

  if (field.type === "bool") {
    return (
      <div className="flex flex-col gap-1.5">
        <label className="flex items-center gap-2 text-sm font-medium text-text" htmlFor={inputId}>
          <input
            ref={fieldRef}
            id={inputId}
            type="checkbox"
            checked={Boolean(value)}
            onChange={(e) => onChange(e.target.checked)}
            disabled={disabled}
            aria-describedby={describedBy}
            aria-invalid={invalid ? "true" : undefined}
          />
          {field.label}
          {field.required && <span className="text-danger-500" aria-label={t("form.dynamicField.required")}>*</span>}
        </label>
        {field.help_text && (
          <p id={helperId} className="text-xs text-text-tertiary">{field.help_text}</p>
        )}
      </div>
    )
  }

  if (field.type === "select" && field.options) {
    return (
      <div className="flex flex-col gap-1.5">
        <label className="text-sm font-medium text-text" htmlFor={inputId}>
          {field.label}
          {field.required && <span className="ml-1 text-danger-500" aria-label={t("form.dynamicField.required")}>*</span>}
        </label>
        <select
          ref={fieldRef}
          id={inputId}
          className={selectCls}
          value={String(value)}
          onChange={(e) => onChange(e.target.value)}
          disabled={disabled}
          required={field.required}
          aria-describedby={describedBy}
          aria-invalid={invalid ? "true" : undefined}
        >
          <option value="">{t("form.dynamicField.selectPlaceholder")}</option>
          {field.options.map((opt) => (
            <option key={opt} value={opt}>{opt}</option>
          ))}
        </select>
        {field.help_text && (
          <p id={helperId} className="text-xs text-text-tertiary">{field.help_text}</p>
        )}
      </div>
    )
  }

  const inputType =
    field.type === "secret" ? "password" :
    field.type === "url" ? "url" :
    "text"

  return (
    <Input
      ref={fieldRef}
      id={inputId}
      label={field.label}
      type={inputType}
      value={String(value)}
      onChange={(e) => onChange(e.target.value)}
      required={field.required}
      disabled={disabled}
      helperText={field.help_text ?? undefined}
      // SEC-02/SEC-10: ver comentário em EnrichmentConfigForm — `off` não
      // basta em campo de senha; `new-password` já seria o default do
      // `Input`, mas explícito documenta a intenção do campo dinâmico.
      autoComplete={field.type === "secret" ? "new-password" : undefined}
      aria-invalid={invalid ? "true" : undefined}
      aria-describedby={invalid && errorId ? errorId : undefined}
    />
  )
}

const normalizeOptional = (value: string) => {
  const normalized = value.trim()
  return normalized.length > 0 ? normalized : null
}

export const IntegrationForm: React.FC<IntegrationFormProps> = ({
  mode,
  organizations = [],
  integration,
  loading = false,
  onCancel,
  onSubmit,
}) => {
  const { t } = useTranslation("integrations")
  const { isEnterprise } = useEdition()
  const [organizationId, setOrganizationId] = useState<number | "">("")
  const [name, setName] = useState("")
  const [platform, setPlatform] = useState<PlatformType>("sophos")
  const [isActive, setIsActive] = useState(true)

  const [clientId, setClientId] = useState("")
  const [clientSecret, setClientSecret] = useState("")
  const [region, setRegion] = useState("")
  // Sophos: o card base "sophos" é sempre TENANT único. Partner/Organization são
  // tiles próprios (sophos_partner/sophos_organization) — o backend deriva
  // base_platform + kind no create. Por isso não há mais toggle de
  // "tipo de conta" aqui.

  // Wazuh: o INDEXER é a fonte (alertas/detecções/states em wazuh-alerts-*) e é
  // sempre obrigatório. O MANAGER é opcional (saúde do servidor + inventário de
  // agentes; não coleta nada) e fica atrás de `managerEnabled`.
  const [managerEnabled, setManagerEnabled] = useState(false)
  const [managerUrl, setManagerUrl] = useState("")
  const [managerApiUsername, setManagerApiUsername] = useState("")
  const [managerApiPassword, setManagerApiPassword] = useState("")
  const [indexerUrl, setIndexerUrl] = useState("")
  const [indexerUsername, setIndexerUsername] = useState("")
  const [indexerPassword, setIndexerPassword] = useState("")
  const [verifySsl, setVerifySsl] = useState(true)
  const errorId = "integration-form-error"
  const {
    error: validationError,
    errorField,
    registerField,
    failField,
    failGeneral,
    clearError,
  } = useFirstInvalidFocus<IntegrationFormField>()

  // ── Provider platform catalog ────────────────────────────────────
  const [providerPlatforms, setProviderPlatforms] = useState<ProviderPlatformRead[]>([])
  // Dynamic field values for platforms NOT handled by custom blocks (e.g. ninjaone, microsoft_defender)
  const [dynamicFieldValues, setDynamicFieldValues] = useState<Record<string, string | boolean>>({})
  // Teste de conexão pré-save (stateless): valida as credenciais digitadas.
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; detail: string } | null>(null)

  // ── Filtros de coleta (só na edição: dependem de uma integração existente) ──
  // O schema vem do plugin do vendor via GET /integrations/{id}/collection-filters
  // — a tela não sabe nada sobre vendor nenhum.
  const [availableCollectionFilters, setAvailableCollectionFilters] = useState<
    Record<string, CollectionFilterFieldRead[]>
  >({})
  const [collectionFilters, setCollectionFilters] = useState<CollectionFilterValues>({})
  const [savedCollectionFilters, setSavedCollectionFilters] = useState<CollectionFilterValues>({})
  const [collectionFiltersError, setCollectionFiltersError] = useState<string | null>(null)

  useEffect(() => {
    api.getProviderPlatforms()
      .then(setProviderPlatforms)
      .catch(() => {
        // Non-critical: fall back to static platform options (sophos/wazuh)
      })
  }, [])

  const integrationId = integration?.id ?? null
  // Filha de parceiro Sophos: a credencial é a do PARCEIRO (o coletor a ignora se
  // houver chave própria na linha). Pedir client_id/secret aqui induzia o operador
  // a gravar uma chave que nunca era usada — chave própria só desvinculando a org.
  const isPartnerChild = mode === "edit" && integration?.parent_integration_id != null

  useEffect(() => {
    if (mode !== "edit" || integrationId === null) {
      setAvailableCollectionFilters({})
      setCollectionFilters({})
      setSavedCollectionFilters({})
      setCollectionFiltersError(null)
      return
    }
    let cancelled = false
    void (async () => {
      try {
        const res = await api.getIntegrationCollectionFilters(integrationId)
        if (cancelled) return
        setAvailableCollectionFilters(res?.available_filters ?? {})
        setCollectionFilters(res?.filters ?? {})
        setSavedCollectionFilters(res?.filters ?? {})
        setCollectionFiltersError(null)
      } catch (e) {
        if (cancelled) return
        // Falha na leitura NÃO pode renderizar a seção vazia: uma seção mostrando
        // "sem filtro" afirmaria que nada está sendo descartado na origem, e a
        // verdade é que não sabemos. Some a seção e diz por quê.
        setAvailableCollectionFilters({})
        setCollectionFilters({})
        setSavedCollectionFilters({})
        setCollectionFiltersError(e instanceof Error ? e.message : String(e))
      }
    })()
    return () => {
      cancelled = true
    }
  }, [mode, integrationId])

  const collectionFiltersDirty = useMemo(
    () => serializeFilters(collectionFilters) !== serializeFilters(savedCollectionFilters),
    [collectionFilters, savedCollectionFilters],
  )

  // Active platform descriptor from catalog
  const activePlatformDescriptor = useMemo(
    () => providerPlatforms.find((p) => p.platform === platform) ?? null,
    [platform, providerPlatforms],
  )

  // Tiles do grid de seleção de plataforma (substitui o <select>). Usa o
  // catálogo do backend; fallback estático sophos/wazuh enquanto carrega/falha.
  const platformTiles = useMemo<Tile[]>(() => {
    // Catálogo 100% plugin-driven: label/description/category vêm do backend
    // (PlatformRegistration de cada vendor). A TileGallery agrupa/filtra por
    // `category` automaticamente — vendor novo aparece sem tocar nesta tela.
    if (providerPlatforms.length === 0) {
      // Fallback estático mínimo só enquanto o catálogo carrega/falha.
      return ([
        { id: "sophos", label: "Sophos", category: "EDR / XDR" },
        { id: "wazuh", label: "Wazuh", category: "SIEM" },
      ] as const).map((p) => ({
        id: p.id,
        label: p.label,
        category: p.category,
        icon: platformIcon(p.id),
      }))
    }
    return providerPlatforms.map((p) => ({
      id: p.platform,
      label: p.display_name,
      description: p.description || undefined,
      category: p.category || undefined,
      icon: platformIcon(p.platform, p.icon_id),
      // Sinalização Enterprise: import de tenants (partner/organization) é
      // feature paga — badge só quando a edição corrente NÃO licencia.
      ...(isParentVariant(p) && !isEnterprise
        ? { badge: t("form.enterpriseBadge"), badgeTone: "primary" as const }
        : {}),
    }))
  }, [providerPlatforms, isEnterprise, t])

  // Reset dynamic fields + resultado do teste ao trocar de plataforma. Na edição,
  // repõe o que o backend devolve (client_id, tenant_id, base_url, region): antes
  // os campos dinâmicos abriam VAZIOS, e o operador de uma integração Azure via a
  // Fonte em branco mesmo com ela gravada.
  useEffect(() => {
    setDynamicFieldValues(dynamicPrefill(integration, platform))
    setTestResult(null)
  }, [platform, integration])

  useEffect(() => {
    if (!integration) {
      setOrganizationId("")
      setName("")
      setPlatform("sophos")
      setIsActive(true)
      setClientId("")
      setClientSecret("")
      setRegion("")
      setManagerEnabled(false)
      setManagerUrl("")
      setManagerApiUsername("")
      setManagerApiPassword("")
      setIndexerUrl("")
      setIndexerUsername("")
      setIndexerPassword("")
      setVerifySsl(true)
      clearError()
      return
    }

    setOrganizationId(integration.organization_id)
    setName(integration.name)
    setPlatform(integration.platform)
    setIsActive(integration.is_active)
    setClientId(integration.client_id ?? "")
    setClientSecret("")
    setRegion(integration.region ?? "")
    setManagerEnabled(Boolean(integration.manager_url || integration.manager_api_username || integration.manager_api_password_configured))
    setManagerUrl(integration.manager_url ?? "")
    setManagerApiUsername(integration.manager_api_username ?? "")
    setManagerApiPassword("")
    setIndexerUrl(integration.indexer_url ?? "")
    setIndexerUsername(integration.indexer_username ?? "")
    setIndexerPassword("")
    setVerifySsl(integration.verify_ssl ?? true)
    clearError()
  }, [integration, clearError])

  // Manager é opcional: só exige senha quando habilitado e com URL preenchida.
  const requiresManagerPassword = useMemo(() => {
    if (!managerEnabled || !managerUrl.trim()) return false
    if (mode === "create") return true
    return !integration?.manager_api_password_configured
  }, [managerEnabled, managerUrl, integration, mode])

  // Indexer é sempre obrigatório no Wazuh — no edit dispensa a senha quando já há
  // uma cifrada no store.
  const requiresIndexerPassword = useMemo(() => {
    if (mode === "create") return true
    return !integration?.indexer_password_configured
  }, [integration, mode])

  // Config de AUTH (cruas) para o teste pré-save — espelha o assembly do submit.
  const buildTestConfig = (): Record<string, unknown> => {
    if (platform === "sophos") {
      return {
        client_id: clientId.trim(),
        client_secret: clientSecret.trim(),
        region: region.trim() || undefined,
      }
    }
    // Plataformas dinâmicas (ninjaone, defender, …): valores em dynamicFieldValues.
    // A org vai junto: probes que agem EM NOME dela (o AssumeRole da AWS usa o
    // External ID da org) precisam dela, e o backend confere o escopo antes.
    return organizationId
      ? { ...dynamicFieldValues, organization_id: Number(organizationId) }
      : { ...dynamicFieldValues }
  }

  const handleTestConnection = async () => {
    setTestResult(null)
    setTesting(true)
    try {
      const res = await api.testProviderConnection(platform, buildTestConfig())
      setTestResult({
        ok: res.ok,
        detail: res.detail || (res.ok ? t("form.testResult.ok") : t("form.testResult.fail")),
      })
    } catch (e) {
      setTestResult({
        ok: false,
        detail: e instanceof Error ? e.message : t("form.validation.testConnectionFailed"),
      })
    } finally {
      setTesting(false)
    }
  }

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault()
    clearError()

    const trimmedName = name.trim()
    if (!trimmedName) {
      failField("name", t("form.validation.nameRequired"))
      return
    }

    if (mode === "create" && !organizationId) {
      failField("organizationId", t("form.validation.organizationRequired"))
      return
    }

    // Validate dynamic fields for platforms without custom blocks
    if (!CUSTOM_BLOCK_PLATFORMS.has(platform) && activePlatformDescriptor) {
      for (const field of activePlatformDescriptor.auth_fields) {
        const val = dynamicFieldValues[field.key]
        const isEmpty = val === undefined || val === "" || val === null
        // Na edição, campo vazio = "manter o valor atual" (segredos e chaves sem
        // coluna nunca voltam do backend). Só as colunas pré-preenchidas seguem
        // obrigatórias, para o operador não apagá-las por engano.
        const enforceRequired = mode === "create" || PREFILLABLE_KEY_SET.has(field.key)
        if (field.required && isEmpty && enforceRequired) {
          failField(`dynamic:${field.key}`, t("form.validation.fieldRequired", { label: field.label }))
          return
        }
        // Campo select: o valor enviado deve ser uma das opções declaradas
        // (defesa contra valor forjado / opção removida do catálogo).
        if (field.type === "select" && field.options && !isEmpty && !field.options.includes(String(val))) {
          failField(`dynamic:${field.key}`, t("form.validation.fieldInvalidOption", { label: field.label }))
          return
        }
      }
    }

    if (platform === "sophos" && !isPartnerChild) {
      if (!clientId.trim()) {
        failField("clientId", t("form.validation.sophosClientIdRequired"))
        return
      }
      if (mode === "create" && !clientSecret.trim()) {
        failField("clientSecret", t("form.validation.sophosClientSecretRequired"))
        return
      }
    }

    if (platform === "wazuh") {
      // Indexer é a fonte de alertas/detecções — sempre obrigatório.
      if (!indexerUrl.trim()) {
        failField("indexerUrl", t("form.validation.wazuhIndexerUrlRequired"))
        return
      }
      if (!indexerUsername.trim()) {
        failField("indexerUsername", t("form.validation.wazuhIndexerUserRequired"))
        return
      }
      if (requiresIndexerPassword && !indexerPassword.trim()) {
        failField("indexerPassword", t("form.validation.wazuhIndexerPasswordRequired"))
        return
      }
      // Manager é opcional; se habilitado, o par precisa estar completo.
      if (managerEnabled) {
        if (!managerUrl.trim()) {
          failField("managerUrl", t("form.validation.wazuhManagerUrlRequired"))
          return
        }
        if (!managerApiUsername.trim()) {
          failField("managerApiUsername", t("form.validation.wazuhManagerUserRequired"))
          return
        }
        if (requiresManagerPassword && !managerApiPassword.trim()) {
          failField("managerApiPassword", t("form.validation.wazuhManagerPasswordRequired"))
          return
        }
      }
    }

    if (mode === "create") {
      const payload: CreateIntegrationRequest & Record<string, unknown> = {
        organization_id: Number(organizationId),
        name: trimmedName,
        platform,
      }

      if (platform === "sophos") {
        // Card base "sophos" = tenant único. Os tiles Partner/Organization são
        // platforms próprias (sophos_partner/sophos_organization) e caem no ramo
        // genérico abaixo — o backend resolve base_platform + kind.
        payload.client_id = clientId.trim()
        payload.client_secret = clientSecret.trim()
        payload.region = normalizeOptional(region) ?? undefined
      } else if (platform === "wazuh") {
        // Indexer = fonte obrigatória; Manager = opcional (saúde/agentes).
        payload.indexer_url = indexerUrl.trim()
        payload.indexer_username = indexerUsername.trim()
        payload.indexer_password = indexerPassword.trim()
        if (managerEnabled && managerUrl.trim()) {
          payload.manager_url = managerUrl.trim()
          payload.manager_api_username = managerApiUsername.trim()
          payload.manager_api_password = managerApiPassword.trim()
        }
        payload.verify_ssl = verifySsl
      } else {
        // Dynamic fields for other platforms (ninjaone, microsoft_defender, etc.)
        for (const [key, val] of Object.entries(dynamicFieldValues)) {
          payload[key] = val
        }
      }

      await onSubmit(payload as CreateIntegrationRequest)
      return
    }

    const payload: UpdateIntegrationRequest = {
      name: trimmedName,
      is_active: isActive,
    }

    if (platform === "sophos") {
      // Filha de parceiro: o backend recusa client_id/client_secret (409
      // integration.partner_child_credentials) — só a região segue editável.
      if (!isPartnerChild) {
        payload.client_id = clientId.trim()
        if (clientSecret.trim()) {
          payload.client_secret = clientSecret.trim()
        }
      }
      payload.region = normalizeOptional(region)
    } else if (platform !== "wazuh") {
      // Plataformas dinâmicas (azure, okta, ninjaone, …). Antes este ramo não
      // existia: o `else` abaixo era do Wazuh e pegava TODAS as outras, então o
      // update mandava indexer_* vazios e descartava Fonte/Tenant/Client/Secret —
      // 200 sem gravar nada. Era o "configurei pela UI e o coletor diz que não há
      // fonte".
      const dynamicPayload = payload as Record<string, unknown>
      for (const field of activePlatformDescriptor?.auth_fields ?? []) {
        const raw = dynamicFieldValues[field.key]
        if (typeof raw === "boolean") {
          dynamicPayload[field.key] = raw
          continue
        }
        const value = typeof raw === "string" ? raw.trim() : ""
        if (value) {
          dynamicPayload[field.key] = value
        } else if (PREFILLABLE_KEY_SET.has(field.key) && integration?.[field.key as PrefillableKey]) {
          // Coluna que tinha valor e foi apagada: limpar é intenção explícita.
          dynamicPayload[field.key] = null
        }
        // Demais vazios (segredo, chave sem coluna): não envia = mantém o atual.
      }
    } else {
      // Indexer é a fonte — sempre enviado no Wazuh.
      payload.indexer_url = indexerUrl.trim()
      payload.indexer_username = normalizeOptional(indexerUsername)
      if (indexerPassword.trim()) {
        payload.indexer_password = indexerPassword.trim()
      }

      // Manager é opcional; desabilitar (ou limpar a URL) revoga a config — o
      // backend apaga as credenciais do Manager no store.
      if (!managerEnabled || !managerUrl.trim()) {
        payload.manager_url = null
        payload.manager_api_username = null
        payload.manager_api_password = null
      } else {
        payload.manager_url = managerUrl.trim()
        payload.manager_api_username = normalizeOptional(managerApiUsername)
        if (managerApiPassword.trim()) {
          payload.manager_api_password = managerApiPassword.trim()
        }
      }

      payload.verify_ssl = verifySsl
    }

    // Filtros ANTES do update: é a metade validada fail-closed (422 com a chave e
    // a faixa violadas) e a metade que muda o que a plataforma para de coletar.
    // Se ela recusar, nada foi alterado e o operador continua no formulário —
    // depois de `onSubmit` a página fecha o modal e não haveria onde mostrar o
    // erro.
    if (integrationId !== null && collectionFiltersDirty) {
      try {
        const saved = await api.updateIntegrationCollectionFilters(integrationId, collectionFilters)
        setCollectionFilters(saved?.filters ?? {})
        setSavedCollectionFilters(saved?.filters ?? {})
      } catch (e) {
        // Erro de operação (não é um campo específico deste form — é o PUT de
        // filtros que falhou) — sem campo pra apontar/focar.
        failGeneral(
          t("form.collectionFilters.saveError", {
            reason: e instanceof Error ? e.message : String(e),
          }),
        )
        return
      }
    }

    await onSubmit(payload)
  }

  return (
    <form className="space-y-5" onSubmit={handleSubmit} noValidate>
      <div className="grid gap-4 md:grid-cols-2">
        {mode === "create" ? (
          <div className="space-y-1.5">
            <label className="text-sm font-medium text-text" htmlFor="integration-org">
              {t("form.organization")}
            </label>
            <select
              ref={registerField("organizationId")}
              id="integration-org"
              className={selectCls}
              value={organizationId}
              onChange={(event) => setOrganizationId(event.target.value ? Number(event.target.value) : "")}
              disabled={loading}
              aria-invalid={errorField === "organizationId" ? "true" : undefined}
              aria-describedby={errorField === "organizationId" ? errorId : undefined}
            >
              <option value="">{t("form.selectPlaceholder")}</option>
              {organizations.map((organization) => (
                <option key={organization.id} value={organization.id}>
                  {organization.name}
                </option>
              ))}
            </select>
          </div>
        ) : (
          <div className="space-y-1.5">
            <span className="text-sm font-medium text-text">{t("form.organization")}</span>
            <div className="flex h-9 items-center rounded-md border border-border bg-surface px-3 text-sm text-text-secondary">
              {integration?.organization_name || t("form.notInformed")}
            </div>
          </div>
        )}

        <Input
          ref={registerField("name")}
          label={t("form.name")}
          value={name}
          onChange={(event) => setName(event.target.value)}
          required
          disabled={loading}
          aria-invalid={errorField === "name" ? "true" : undefined}
          aria-describedby={errorField === "name" ? errorId : undefined}
        />

        <div className="space-y-2 md:col-span-2">
          <label className="text-sm font-medium text-text">{t("form.platform")}</label>
          {mode === "edit" ? (
            // Edição: a plataforma é imutável — exibe a selecionada, read-only.
            <div className="inline-flex items-center gap-2 rounded-lg border border-border bg-surface-secondary px-3 py-2 text-sm">
              {/* R3-8.6: nome da plataforma é identidade, não estado — o
                  mesmo princípio já documentado em IntegrationsPage ("a matiz
                  fica reservada ao que está fora do normal; o nome já
                  identifica o vendor"). */}
              <Badge variant="outline" size="sm">
                {activePlatformDescriptor?.display_name ?? platform}
              </Badge>
              <span className="text-text-tertiary">{t("form.notEditable")}</span>
            </div>
          ) : (
            <TileGallery
              tiles={platformTiles}
              value={platform}
              onChange={(id) => setPlatform(id as PlatformType)}
              disabled={loading}
              searchPlaceholder={t("form.searchPlatformPlaceholder")}
              ariaLabel={t("form.selectPlatformAriaLabel")}
              emptyLabel={t("form.noPlatformFound")}
            />
          )}
          {/* SEC-04: docs_url é servido pelo catálogo de plataformas — não é
              digitado pelo usuário aqui, mas o catálogo em si já foi alvo de
              plugin externo (ADR-0006/0007); `safeExternalHref` é a defesa em
              profundidade contra um `javascript:`/`data:` colado ali. */}
          {activePlatformDescriptor?.docs_url && safeExternalHref(activePlatformDescriptor.docs_url) && (
            <p className="text-xs text-text-secondary">
              <a
                href={safeExternalHref(activePlatformDescriptor.docs_url)}
                target="_blank"
                rel="noopener noreferrer"
                className="text-primary-600 underline hover:text-primary-700"
              >
                {t("form.viewConfigDocs")}
              </a>
            </p>
          )}
        </div>

        {mode === "edit" && (
          <div className="space-y-1.5">
            <label className="text-sm font-medium text-text" htmlFor="integration-status">
              {t("form.integrationStatus")}
            </label>
            <select
              id="integration-status"
              className={selectCls}
              value={isActive ? "true" : "false"}
              onChange={(event) => setIsActive(event.target.value === "true")}
              disabled={loading}
            >
              <option value="true">{t("form.statusActive")}</option>
              <option value="false">{t("form.statusInactive")}</option>
            </select>
          </div>
        )}
      </div>

      {activePlatformDescriptor?.transport === "push" && (
        <Notice variant="info" title={t("form.pushSource.title")}>
          <Trans i18nKey="form.pushSource.intro" t={t} components={{ strong: <strong /> }} />
          {mode === "create" ? (
            <Trans
              i18nKey="form.pushSource.createHint"
              t={t}
              shouldUnescape
              components={{
                strong: <strong />,
                code: <code className="rounded bg-surface-tertiary px-1" />,
              }}
            />
          ) : (
            <>{t("form.pushSource.editHint")}</>
          )}
        </Notice>
      )}

      {platform === "sophos" && (
        // Card base "sophos" = tenant único. Partner/Organization são tiles
        // próprios (sophos_partner/sophos_organization) — sem toggle aqui.
        <div className="flex flex-col gap-4">
          {isPartnerChild && (
            <Notice
              variant="info"
              title={t("form.sophos.partnerChildTitle")}
              data-testid="partner-child-credentials-notice"
            >
              {t("form.sophos.partnerChildBody")}
            </Notice>
          )}
          <div className={isPartnerChild ? "grid gap-4 md:grid-cols-1" : "grid gap-4 md:grid-cols-3"}>
            {!isPartnerChild && (
              <>
                <Input
                  ref={registerField("clientId")}
                  label={t("form.sophos.clientId")}
                  value={clientId}
                  onChange={(event) => setClientId(event.target.value)}
                  required
                  disabled={loading}
                  aria-invalid={errorField === "clientId" ? "true" : undefined}
                  aria-describedby={errorField === "clientId" ? errorId : undefined}
                />
                <Input
                  ref={registerField("clientSecret")}
                  label={mode === "edit" ? t("form.sophos.newClientSecret") : t("form.sophos.clientSecret")}
                  type="password"
                  value={clientSecret}
                  onChange={(event) => setClientSecret(event.target.value)}
                  required={mode === "create"}
                  helperText={mode === "edit" ? t("form.sophos.clientSecretHelper") : undefined}
                  disabled={loading}
                  aria-invalid={errorField === "clientSecret" ? "true" : undefined}
                  aria-describedby={errorField === "clientSecret" ? errorId : undefined}
                />
              </>
            )}
            <Input
              label={t("form.sophos.region")}
              value={region}
              onChange={(event) => setRegion(event.target.value)}
              helperText={t("form.sophos.regionHelper")}
              disabled={loading}
            />
          </div>
        </div>
      )}

      {platform === "wazuh" && (
        <div className="space-y-5">
          {/* Indexer = fonte de alertas/detecções/states (wazuh-alerts-*). É o que
              alimenta o pipeline — sempre obrigatório. */}
          <div className="rounded-xl border border-border bg-surface-tertiary/40 p-4">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-semibold text-text">{t("form.wazuh.indexerTitle")}</h3>
              <Badge variant="primary" size="sm">
                {t("form.wazuh.required")}
              </Badge>
            </div>
            <p className="mt-1 text-xs text-text-secondary">
              {t("form.wazuh.indexerDescription")}
            </p>
            <div className="mt-4 grid gap-4 md:grid-cols-3">
              <Input
                ref={registerField("indexerUrl")}
                label={t("form.wazuh.indexerUrl")}
                type="url"
                value={indexerUrl}
                onChange={(event) => setIndexerUrl(event.target.value)}
                required
                disabled={loading}
                aria-invalid={errorField === "indexerUrl" ? "true" : undefined}
                aria-describedby={errorField === "indexerUrl" ? errorId : undefined}
              />
              <Input
                ref={registerField("indexerUsername")}
                label={t("form.wazuh.indexerUser")}
                value={indexerUsername}
                onChange={(event) => setIndexerUsername(event.target.value)}
                required
                disabled={loading}
                aria-invalid={errorField === "indexerUsername" ? "true" : undefined}
                aria-describedby={errorField === "indexerUsername" ? errorId : undefined}
              />
              <Input
                ref={registerField("indexerPassword")}
                label={mode === "edit" ? t("form.wazuh.newIndexerPassword") : t("form.wazuh.indexerPassword")}
                type="password"
                value={indexerPassword}
                onChange={(event) => setIndexerPassword(event.target.value)}
                required={requiresIndexerPassword}
                helperText={mode === "edit" ? t("form.wazuh.passwordHelper") : undefined}
                disabled={loading}
                aria-invalid={errorField === "indexerPassword" ? "true" : undefined}
                aria-describedby={errorField === "indexerPassword" ? errorId : undefined}
              />
            </div>
          </div>

          {/* Manager = opcional: saúde do servidor + inventário de agentes. NÃO
              coleta alertas/detecções. */}
          <div className="rounded-xl border border-border bg-surface-tertiary/40 p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="text-sm font-semibold text-text">{t("form.wazuh.managerTitle")}</h3>
                  <Badge variant="outline" size="sm">
                    {t("form.wazuh.optional")}
                  </Badge>
                </div>
                <p className="mt-1 text-xs text-text-secondary">
                  {t("form.wazuh.managerDescription")}
                </p>
              </div>
              <label className="flex items-center gap-2 text-sm text-text">
                <input
                  type="checkbox"
                  checked={managerEnabled}
                  onChange={(event) => setManagerEnabled(event.target.checked)}
                  disabled={loading}
                />
                {t("form.wazuh.enableManager")}
              </label>
            </div>

            {managerEnabled && (
              <div className="mt-4 grid gap-4 md:grid-cols-3">
                <Input
                  ref={registerField("managerUrl")}
                  label={t("form.wazuh.managerUrl")}
                  type="url"
                  value={managerUrl}
                  onChange={(event) => setManagerUrl(event.target.value)}
                  disabled={loading}
                  aria-invalid={errorField === "managerUrl" ? "true" : undefined}
                  aria-describedby={errorField === "managerUrl" ? errorId : undefined}
                />
                <Input
                  ref={registerField("managerApiUsername")}
                  label={t("form.wazuh.managerUser")}
                  value={managerApiUsername}
                  onChange={(event) => setManagerApiUsername(event.target.value)}
                  disabled={loading}
                  aria-invalid={errorField === "managerApiUsername" ? "true" : undefined}
                  aria-describedby={errorField === "managerApiUsername" ? errorId : undefined}
                />
                <Input
                  ref={registerField("managerApiPassword")}
                  label={mode === "edit" ? t("form.wazuh.newManagerPassword") : t("form.wazuh.managerPassword")}
                  type="password"
                  value={managerApiPassword}
                  onChange={(event) => setManagerApiPassword(event.target.value)}
                  required={requiresManagerPassword}
                  aria-invalid={errorField === "managerApiPassword" ? "true" : undefined}
                  aria-describedby={errorField === "managerApiPassword" ? errorId : undefined}
                  helperText={mode === "edit" ? t("form.wazuh.passwordHelper") : undefined}
                  disabled={loading}
                />
              </div>
            )}
          </div>

          <label className="flex items-center gap-2 text-sm text-text">
            <input
              type="checkbox"
              checked={verifySsl}
              onChange={(event) => setVerifySsl(event.target.checked)}
              disabled={loading}
            />
            {t("form.wazuh.verifySslCerts")}
          </label>
        </div>
      )}

      {/* Dynamic auth fields for platforms without a custom block (e.g. ninjaone, microsoft_defender) */}
      {activePlatformDescriptor &&
        !CUSTOM_BLOCK_PLATFORMS.has(platform) &&
        activePlatformDescriptor.auth_fields.length > 0 && (
          <div className="space-y-4">
            <div className="rounded-xl border border-border bg-surface-tertiary/40 p-4">
              <h3 className="mb-3 text-sm font-semibold text-text">{t("form.credentialsTitle")}</h3>
              {isParentVariant(activePlatformDescriptor) && (
                <div className="mb-3 rounded-md border border-primary-200 bg-primary-50/40 px-3 py-2 text-xs text-text">
                  <strong>{t("form.sophos.importNoticeTitle")}</strong>
                  {activePlatformDescriptor.auth_setup === AWS_ROLE_SETUP_KEY ? (
                    <>{t("form.awsRole.orgNoticeBody")}</>
                  ) : (
                    <Trans i18nKey="form.sophos.importNoticeBody" t={t} components={{ em: <em /> }} />
                  )}
                </div>
              )}
              {isParentVariant(activePlatformDescriptor) && !isEnterprise && (
                <Notice variant="warning" title={t("form.enterpriseBadge")} className="mb-3">
                  {activePlatformDescriptor.auth_setup === AWS_ROLE_SETUP_KEY
                    ? t("form.awsRole.orgEnterpriseNote")
                    : t("form.sophos.enterpriseRequiredNote")}
                </Notice>
              )}
              {activePlatformDescriptor.auth_setup === AWS_ROLE_SETUP_KEY && (
                <AwsRoleSetupPanel organizationId={organizationId} />
              )}
              <div className="grid gap-4 md:grid-cols-2">
                {activePlatformDescriptor.auth_fields.map((field) => (
                  <DynamicAuthField
                    key={field.key}
                    field={field}
                    value={dynamicFieldValues[field.key] ?? ""}
                    onChange={(val) =>
                      setDynamicFieldValues((prev) => ({ ...prev, [field.key]: val }))
                    }
                    disabled={loading}
                    fieldRef={registerField(`dynamic:${field.key}`)}
                    invalid={errorField === `dynamic:${field.key}`}
                    errorId={errorId}
                  />
                ))}
              </div>
            </div>
          </div>
        )}

      {/* Streams info — collapsible, informational only */}
      {activePlatformDescriptor && activePlatformDescriptor.streams.length > 0 && (
        <details className="rounded-xl border border-border">
          <summary className="cursor-pointer list-none px-4 py-3 text-sm font-medium text-text">
            {t("form.streamsInfo.summary", { count: activePlatformDescriptor.streams.length })}
          </summary>
          <div className="border-t border-border px-4 py-3">
            <div className="space-y-1.5">
              {activePlatformDescriptor.streams.map((stream) => (
                <div key={stream.stream} className="flex flex-wrap items-center justify-between gap-2 text-sm">
                  <span className="font-medium text-text">{stream.stream}</span>
                  <span className="flex items-center gap-2">
                    {/* O catálogo já diz quais streams sabem filtrar na origem —
                        vale mostrar antes de criar, porque muda o custo de
                        transporte da integração. A configuração em si só existe
                        na edição (precisa de uma integração para pendurar). */}
                    {(stream.filters?.length ?? 0) > 0 && (
                      <Badge variant="outline" size="sm">
                        {t("form.streamsInfo.filtersAvailable", { count: stream.filters?.length ?? 0 })}
                      </Badge>
                    )}
                    <span className="text-xs text-text-secondary">
                      {t("form.streamsInfo.every", { schedule: formatScheduleSeconds(stream.schedule_seconds) })}
                    </span>
                  </span>
                </div>
              ))}
            </div>
            {mode === "create" &&
              activePlatformDescriptor.streams.some((s) => (s.filters?.length ?? 0) > 0) && (
                <p className="mt-3 text-xs text-text-tertiary">
                  {t("form.streamsInfo.filtersAfterCreate")}
                </p>
              )}
          </div>
        </details>
      )}

      {/* Filtros de coleta — renderizados a partir do schema que o plugin do
          vendor declara. Plataforma que não declara nenhum não tem esta seção. */}
      {mode === "edit" && (
        <>
          <CollectionFiltersSection
            availableFilters={availableCollectionFilters}
            values={collectionFilters}
            onChange={setCollectionFilters}
            disabled={loading}
          />
          {collectionFiltersError && (
            <Notice variant="warning" title={t("form.collectionFilters.loadErrorTitle")}>
              {t("form.collectionFilters.loadError", { reason: collectionFiltersError })}
            </Notice>
          )}
        </>
      )}

      {validationError && (
        // R2-8.3/R2-8.2: `role="alert"` já implica urgência — `aria-live`
        // tem que casar (`assertive`), senão fica um contrato quebrado entre
        // os dois atributos (mesma regra do Notice: role e live andam juntos).
        <div
          id={errorId}
          className="rounded-md border border-danger-200 bg-danger-50 px-3 py-2 text-sm text-danger-700"
          role="alert"
          aria-live="assertive"
        >
          {validationError}
        </div>
      )}

      {testResult && (
        <div
          className={`rounded-md border px-3 py-2 text-sm ${
            testResult.ok
              ? "border-success-200 bg-success-50 text-success-700"
              : "border-danger-200 bg-danger-50 text-danger-700"
          }`}
          role="status"
          aria-live="polite"
        >
          {testResult.ok ? "✓ " : "✗ "}
          {testResult.detail}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          {mode === "create" && activePlatformDescriptor?.supports_test && (
            <Button
              type="button"
              variant="outline"
              onClick={handleTestConnection}
              loading={testing}
              disabled={loading}
            >
              {t("form.testConnection")}
            </Button>
          )}
        </div>
        <div className="flex gap-3">
          {onCancel && (
            <Button type="button" variant="outline" onClick={onCancel} disabled={loading}>
              {t("common:actions.cancel")}
            </Button>
          )}
          <Button type="submit" loading={loading}>
            {mode === "create" ? t("form.createSubmit") : t("form.editSubmit")}
          </Button>
        </div>
      </div>
    </form>
  )
}
