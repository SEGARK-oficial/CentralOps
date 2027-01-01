import type React from "react"
import { useEffect, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Modal } from "@/components/ui/Modal/Modal"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { Notice } from "@/components/ui/Notice/Notice"
import { JsonSchemaForm } from "@/components/destinations/JsonSchemaForm"
import { usePlatform } from "@/contexts/PlatformContext"
import { useFirstInvalidFocus } from "@/hooks/useFirstInvalidFocus"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import * as api from "@/services/api"
import type { EnricherCatalogItem, EnrichmentSource } from "@/services/api"
import { Ago } from "./Ago"
import { useCatalogText } from "./catalogText"
import { describeError, errorDetails, errorField as apiErrorField } from "./enrichmentErrors"
import { useOrgName } from "./orgScope"

const CONFIG_ID = "enrich-source-config"

type Field = "name" | "organizationId" | "secret" | "egressAck"

interface SourceFormModalProps {
  open: boolean
  /** `null` = criar; preenchido = editar. */
  source: EnrichmentSource | null
  /** Enricher já escolhido na galeria do catálogo. */
  preselectEnricher?: string | null
  enrichers: EnricherCatalogItem[]
  /** Para escolher as filhas que também usam esta fonte (MSP). */
  organizations?: Array<{ id: number; name: string }>
  onClose: () => void
  /** `tested` = aprovada no teste com exatamente os valores que foram salvos. */
  onSaved: (source: EnrichmentSource, info: { tested: boolean }) => void
}

/** Igualdade de conteúdo. Vazio e ausente são a mesma coisa no formulário. */
function fingerprint(config: Record<string, unknown>): string {
  const entries = Object.entries(config)
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .sort(([a], [b]) => a.localeCompare(b))
  return JSON.stringify(entries)
}

/** Problemas por campo de configuração (`config.url` vira `url`). */
function configErrorsOf(err: unknown, message: string): Record<string, string> {
  const out: Record<string, string> = {}
  const problems = errorDetails(err).problems
  const add = (field: unknown, text: unknown) => {
    if (typeof field !== "string") return
    const key = field.replace(/^config\./, "").split(".")[0]
    if (key && key !== "config" && !out[key]) out[key] = typeof text === "string" && text ? text : message
  }
  if (Array.isArray(problems)) {
    for (const p of problems) if (p && typeof p === "object") add((p as { field?: unknown }).field, (p as { message?: unknown }).message)
  }
  const field = apiErrorField(err)
  if (field?.startsWith("config.")) add(field, message)
  return out
}

/**
 * Cria/edita uma FONTE CONFIGURADA — a instância de um enricher nesta org.
 *
 * É o análogo de `DestinationForm`: o registry diz o que o *kind* sabe fazer
 * (`config_schema`, `required_secrets`) e esta tela diz com que credencial e
 * contra que endpoint ele roda AQUI. Por isso o formulário de config é dirigido
 * pelo schema — adicionar um enricher novo não toca este arquivo.
 *
 * **A credencial é write-only.** Ela sobe em claro uma única vez, o servidor
 * cifra, e a API nunca a devolve — só `secret_configured`. Na edição, deixar o
 * campo vazio MANTÉM o segredo atual, menos quando o endereço muda: a
 * credencial guardada vale só para o endereço em que foi cadastrada, e o
 * servidor pede que ela seja digitada de novo.
 */
export const SourceFormModal: React.FC<SourceFormModalProps> = ({
  open,
  source,
  preselectEnricher,
  enrichers,
  organizations: orgsProp,
  onClose,
  onSaved,
}) => {
  const { t } = useTranslation("enrichment")
  const catalog = useCatalogText()
  const { organizations, selectedOrgId } = usePlatform()
  const orgName = useOrgName(organizations)
  const isEdit = source != null

  const [name, setName] = useState("")
  const [enricher, setEnricher] = useState("")
  const [description, setDescription] = useState("")
  const [config, setConfig] = useState<Record<string, unknown>>({})
  const [secret, setSecret] = useState("")
  const [enabled, setEnabled] = useState(true)
  const [organizationId, setOrganizationId] = useState<number | null>(selectedOrgId)
  const [sharedIds, setSharedIds] = useState<number[]>([])
  const [shareDescendants, setShareDescendants] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const errorId = "source-form-modal-error"
  const { error, errorField, registerField, failField, failGeneral, clearError } = useFirstInvalidFocus<Field>()
  const [configErrors, setConfigErrors] = useState<Record<string, string>>({})
  const focusConfig = useRef<string | null>(null)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<api.EnrichmentSourceTestResult | null>(null)
  //: Valores com que o último teste passou. Mexeu em qualquer um, não vale mais.
  const [passedWith, setPassedWith] = useState<string | null>(null)
  const [egressAck, setEgressAck] = useState(false)
  const [touched, setTouched] = useState(false)
  const guard = useUnsavedChangesGuard({ when: open && touched && !submitting })

  // Depende de `source?.id`, não de `source`: o pai recria o objeto a cada
  // recarga da lista, e depender da identidade resetaria o que está sendo
  // digitado a cada refresh.
  useEffect(() => {
    if (!open) return
    clearError()
    setConfigErrors({})
    setSecret("")
    setTouched(false)
    if (source) {
      setName(source.name)
      setEnricher(source.enricher)
      setDescription(source.description ?? "")
      setConfig(source.config ?? {})
      setEnabled(source.enabled)
      setOrganizationId(source.organization_id)
      setSharedIds(source.shared_organization_ids ?? [])
      setShareDescendants(source.share_with_descendants ?? false)
    } else {
      setName("")
      setEnricher(preselectEnricher ?? enrichers[0]?.name ?? "")
      setDescription("")
      setConfig({})
      setEnabled(true)
      setOrganizationId(selectedOrgId ?? (organizations.length === 1 ? organizations[0].id : null))
      setSharedIds([])
      setShareDescendants(false)
    }
    setTestResult(null)
    setPassedWith(null)
    setEgressAck(source != null)
    // Só reseta o form ao ABRIR o modal ou trocar de fonte editada (por id) —
    // `enrichers`/`selectedOrgId`/`preselectEnricher` mudando com o modal já
    // aberto não deve apagar o que o operador está digitando.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, source?.id])

  const selected = useMemo(
    () => enrichers.find((e) => e.name === enricher),
    [enrichers, enricher],
  )
  const schema = useMemo(
    () => (selected?.config_schema ? catalog.schema(selected.config_schema) : null),
    [selected, catalog],
  )
  const needsSecret = (selected?.required_secrets?.length ?? 0) > 0
  /**
   * Egresso a terceiro exige consentimento EXPLÍCITO nesta tela.
   *
   * O selo no catálogo diz que a fonte envia indicadores para fora, mas dizer
   * não é o mesmo que obter consentimento. Cadastrar uma credencial de
   * VirusTotal é a decisão que de fato manda IP e hash do cliente para um
   * terceiro, e em ambiente regulado ou sob NDA essa decisão precisa ser
   * deliberada — não um efeito colateral de preencher um formulário.
   *
   * Na EDIÇÃO a caixa já vem marcada: o consentimento foi dado quando a fonte
   * foi criada, e reapresentá-lo em branco faria toda edição de porta parecer
   * uma autorização nova.
   */
  const sendsToThirdParty = selected?.egress === "third_party"
  const label = selected ? catalog.label(selected) : enricher

  /** O que um teste prova: o tipo, a organização, a configuração e a credencial. */
  const testedValues = JSON.stringify([enricher, organizationId, fingerprint(config), secret.trim()])
  const configChanged = isEdit && fingerprint(config) !== fingerprint(source.config ?? {})
  const testsSaved = isEdit && !configChanged && !secret.trim()

  /** Registra que há algo a perder. */
  function change<T>(setter: (value: T) => void) {
    return (value: T) => {
      setter(value)
      setTouched(true)
    }
  }

  function handleClose() {
    if (submitting) return
    guard.requestDiscard(onClose)
  }

  // Os campos ficam desabilitados durante o envio, e campo desabilitado recusa
  // o foco: ele espera o formulário voltar.
  useEffect(() => {
    if (submitting || focusConfig.current === null) return
    document.getElementById(`${CONFIG_ID}-${focusConfig.current}`)?.focus()
    focusConfig.current = null
  }, [submitting, configErrors])

  /** Leva a recusa do servidor ao campo culpado. Devolve se encontrou um. */
  function showFieldError(err: unknown): boolean {
    const message = describeError(err, t)
    const byConfig = configErrorsOf(err, message)
    const first = Object.keys(byConfig)[0]
    if (first) {
      setConfigErrors(byConfig)
      failGeneral(message)
      focusConfig.current = first
      return true
    }
    const field = apiErrorField(err)
    if (field === "name" || field === "secret") {
      failField(field, message)
      return true
    }
    return false
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setConfigErrors({})
    if (!name.trim()) {
      failField("name", t("sources.form.nameRequired"))
      return
    }
    if (organizationId == null) {
      failField("organizationId", t("sources.form.organizationRequired"))
      return
    }
    if (!isEdit && needsSecret && !secret.trim()) {
      failField("secret", t("sources.form.secretRequired"))
      return
    }
    if (sendsToThirdParty && !egressAck) {
      failField("egressAck", t("sources.form.egressRequired"))
      return
    }
    setSubmitting(true)
    clearError()
    try {
      const shared = {
        description: description.trim() || null,
        config,
        // Vazio na edição = MANTER. Enviar "" apagaria a credencial.
        ...(secret.trim() ? { secret: secret.trim() } : {}),
        enabled,
        shared_organization_ids: sharedIds,
        share_with_descendants: shareDescendants,
      }
      const saved = isEdit
        ? await api.updateEnrichmentSource(source.id, shared)
        : await api.createEnrichmentSource({
            name: name.trim(),
            enricher,
            organization_id: organizationId,
            ...shared,
          })
      setSecret("")
      setTouched(false)
      onSaved(saved, { tested: passedWith === testedValues })
    } catch (err) {
      if (!showFieldError(err)) failGeneral(describeError(err, t))
    } finally {
      setSubmitting(false)
    }
  }

  async function handleTest() {
    setTesting(true)
    setTestResult(null)
    setPassedWith(null)
    setConfigErrors({})
    clearError()
    try {
      // Editando sem mexer em nada que a consulta usa, a sondagem com o
      // registro salvo é a mais fiel: é o que o worker usaria. Mexeu no
      // endereço ou na credencial, vai pelo rascunho, que não grava nada.
      const result = testsSaved
        ? await api.testEnrichmentSource(source.id)
        : await api.testEnrichmentSourceDraft({
            enricher,
            organization_id: organizationId,
            config,
            ...(secret.trim() ? { secret: secret.trim() } : {}),
            ...(isEdit ? { source_id: source.id } : {}),
          })
      setTestResult(result)
      if (result.ok) setPassedWith(testedValues)
    } catch (err) {
      showFieldError(err)
      setTestResult({ ok: false, message: describeError(err, t) })
    } finally {
      setTesting(false)
    }
  }

  const orgOptions = organizations.map((o) => ({ value: o.id, label: o.name }))
  const enricherOptions = enrichers.map((e) => ({
    value: e.name,
    label: `${catalog.label(e)} (${e.name})`,
  }))

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title={isEdit ? t("sources.form.editTitle", { name: source.name }) : t("sources.form.createTitle")}
      size="lg"
    >
      <form onSubmit={handleSubmit} className="space-y-4" noValidate>
        {error && errorField !== "organizationId" && (
          <Notice id={errorId} variant="danger" title={error} live="assertive" />
        )}

        {isEdit ? (
          <p className="text-sm text-text-secondary" data-testid="source-form-organization">
            {t("scope.owner", { org: orgName(source.organization_id) })}
          </p>
        ) : (
          <Select
            ref={registerField("organizationId")}
            id="source-form-org"
            label={t("tables.form.organization")}
            value={organizationId ?? ""}
            onValueChange={(v) => change(setOrganizationId)(v === "" ? null : Number(v))}
            options={orgOptions}
            placeholder={t("tables.form.organizationPlaceholder")}
            error={errorField === "organizationId" ? error ?? undefined : undefined}
          />
        )}

        {/* O motivo da última falha é o que traz o operador a este formulário. */}
        {isEdit && source.last_test_ok === false && !testResult ? (
          <Notice variant="danger" title={t("sources.test.lastFailed")} data-testid="source-last-failure">
            <p className="break-words">{source.last_test_message}</p>
            <p className="mt-1 text-xs">
              <Ago value={source.last_test_at} />
            </p>
          </Notice>
        ) : null}

        <Input
          ref={registerField("name")}
          label={t("sources.form.name")}
          value={name}
          onChange={(e) => change(setName)(e.target.value)}
          disabled={isEdit}
          required
          placeholder="opencti-interno"
          helperText={isEdit ? t("sources.form.nameImmutable") : undefined}
          aria-invalid={errorField === "name" ? "true" : undefined}
          aria-describedby={errorField === "name" ? errorId : undefined}
        />

        <Select
          label={t("sources.form.enricher")}
          value={enricher}
          onValueChange={(v) => {
            change(setEnricher)(String(v))
            // Endereço e credencial são do provedor anterior.
            setConfig({})
            setSecret("")
            setTestResult(null)
          }}
          options={enricherOptions}
          disabled={isEdit}
          helperText={selected && !isEdit ? catalog.description(selected) : undefined}
        />

        <Textarea
          label={t("sources.form.description")}
          value={description}
          onChange={(e) => change(setDescription)(e.target.value)}
          rows={2}
        />

        {schema ? (
          <fieldset className="min-w-0 space-y-3 rounded-lg border border-border p-4">
            <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-tertiary">
              {t("sources.form.configLegend")}
            </legend>
            <JsonSchemaForm
              schema={schema}
              values={config}
              onChange={change(setConfig)}
              disabled={submitting}
              idPrefix={CONFIG_ID}
              optionLabel={catalog.choice}
              fieldErrors={configErrors}
            />
          </fieldset>
        ) : null}

        {needsSecret && (
          <Input
            ref={registerField("secret")}
            label={t("sources.form.secret")}
            type="password"
            value={secret}
            onChange={(e) => change(setSecret)(e.target.value)}
            // SEC-02/SEC-10: ver comentário equivalente em EnrichmentConfigForm —
            // `off` não impede autofill em campo de senha nos navegadores.
            autoComplete="new-password"
            placeholder={
              isEdit && source.secret_configured ? t("sources.form.secretKeepPlaceholder") : undefined
            }
            helperText={
              isEdit
                ? t("sources.form.secretHintEdit")
                : t("sources.form.secretHint", {
                    names: (selected?.required_secrets ?? [])
                      .map((s) => t(`sources.form.secretName.${s}`, { defaultValue: s }))
                      .join(", "),
                  })
            }
            aria-invalid={errorField === "secret" ? "true" : undefined}
            aria-describedby={errorField === "secret" ? errorId : undefined}
          />
        )}

        {/* Consentimento de egresso. Vem DEPOIS da credencial de propósito: é
            ao cadastrar a chave que a decisão de mandar indicador para fora
            passa a valer, e é aí que a pergunta faz sentido. */}
        {sendsToThirdParty && (
          <label
            className="flex items-start gap-3 rounded-lg border border-warning-500/40 bg-warning-500/10 p-4"
            data-testid="egress-ack"
          >
            <input
              ref={registerField("egressAck")}
              type="checkbox"
              className="mt-0.5"
              checked={egressAck}
              onChange={(e) => change(setEgressAck)(e.target.checked)}
              aria-invalid={errorField === "egressAck" ? "true" : undefined}
              aria-describedby={errorField === "egressAck" ? errorId : undefined}
            />
            <span>
              <span className="block text-sm font-medium">
                {t("sources.form.egressAck", { name: label })}
              </span>
              <span className="mt-0.5 block text-xs text-text-tertiary">
                {t("sources.form.egressAckHint", {
                  kinds: (selected?.key_kinds ?? []).map(catalog.keyKind).join(", "),
                })}
              </span>
            </span>
          </label>
        )}

        {/* Filhas que usam esta fonte. Só aparece quando há mais de uma org
            visível, e o backend recusa a lista sem a edição Enterprise. */}
        {(orgsProp?.length ?? 0) > 1 && organizationId != null && (
          <fieldset className="min-w-0 space-y-2 rounded-lg border border-border p-4">
            <legend className="px-1 text-xs font-semibold uppercase tracking-wide text-text-tertiary">
              {t("sources.form.sharedOrgs")}
            </legend>
            <p className="text-xs text-text-tertiary">{t("sources.form.sharedOrgsHint")}</p>
            {/* "Toda a subárvore" é o que o MSP quer na maioria das vezes: a
                lista abaixo só alcança as filhas que existem HOJE, e cada
                cliente novo ficava sem a credencial até alguém editar a fonte. */}
            <label className="flex items-start gap-2 text-sm">
              <input
                type="checkbox"
                className="mt-0.5"
                checked={shareDescendants}
                onChange={(e) => change(setShareDescendants)(e.target.checked)}
                aria-describedby="source-share-descendants-hint"
              />
              <span>
                <span className="font-medium">{t("sources.form.shareDescendants")}</span>
                <span id="source-share-descendants-hint" className="mt-0.5 block text-xs text-text-tertiary">
                  {t("sources.form.shareDescendantsHint")}
                </span>
              </span>
            </label>
            <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
              {(orgsProp ?? [])
                .filter((o) => o.id !== organizationId)
                .map((o) => (
                  <label key={o.id} className="flex items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={sharedIds.includes(o.id)}
                      onChange={(e) =>
                        change(setSharedIds)(
                          e.target.checked
                            ? [...sharedIds, o.id]
                            : sharedIds.filter((x) => x !== o.id),
                        )
                      }
                    />
                    {o.name}
                  </label>
                ))}
            </div>
          </fieldset>
        )}

        {/* Testar vale ANTES de salvar. Sem isto, o único jeito de descobrir
            que a chave está errada era gravar, esperar o ciclo e ler a aba de
            Execução — ou seja, o operador só sabia que errou depois de a
            credencial já estar no banco e a política já publicada. */}
        <div className="space-y-2 rounded-lg border border-border p-4">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-semibold uppercase tracking-wide text-text-tertiary">
              {t("sources.test.title")}
            </span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={testing}
              onClick={() => void handleTest()}
            >
              {t("sources.test.run")}
            </Button>
          </div>
          <p className="text-xs text-text-tertiary">
            {testsSaved ? t("sources.test.hint") : t("sources.test.hintDraft")}
          </p>
          {testResult && (
            <Notice
              variant={testResult.ok ? "success" : "danger"}
              title={testResult.message}
              announce="action"
            >
              {/* Zero é o normal: o indicador de teste não está na lista. */}
              {testResult.ok && testResult.sample_count
                ? t("sources.test.sampleCount", { count: testResult.sample_count })
                : null}
            </Notice>
          )}
        </div>

        <div className="flex flex-wrap justify-end gap-2 pt-2">
          <Button type="button" variant="outline" onClick={handleClose} disabled={submitting}>
            {t("common:actions.cancel")}
          </Button>
          <Button type="submit" variant="primary" loading={submitting}>
            {isEdit ? t("common:actions.save") : t("sources.form.create")}
          </Button>
        </div>
      </form>
      {guard.dialog}
    </Modal>
  )
}

export default SourceFormModal
