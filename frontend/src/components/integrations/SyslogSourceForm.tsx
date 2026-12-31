/**
 * SyslogSourceForm — cadastro e edição de UMA fonte syslog.
 *
 * Usado no painel da integração e no detalhe do agente. O estado nasce das
 * props: para trocar de fonte ou limpar o formulário, troque a `key`.
 */
import type React from "react"
import { useEffect, useState } from "react"
import { PlusIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import type { Agent, SyslogClassifierRule, SyslogSource } from "@/services/api"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { useFirstInvalidFocus } from "@/hooks/useFirstInvalidFocus"
import { cn } from "@/lib/utils"

const CIDR_RE = /^[0-9a-fA-F:.]+\/\d{1,3}$|^[0-9.]+$|^[0-9a-fA-F:]+$/

// A `lib` do projeto ainda não declara `supportedValuesOf` (ES2022).
const TIME_ZONES: string[] =
  (Intl as { supportedValuesOf?: (key: "timeZone") => string[] }).supportedValuesOf?.("timeZone") ?? []

/** Só barra o que o navegador garante não existir; quem decide é o servidor. */
function isKnownTimeZone(name: string): boolean {
  try {
    new Intl.DateTimeFormat("en", { timeZone: name })
    return true
  } catch {
    return false
  }
}

const DIRECT = "direct"

type Field = "name" | "cidr" | "defaultStream" | "timezone"

const FIELD_BY_ERROR_CODE: Record<string, Field> = {
  "syslog.invalid_cidr": "cidr",
  "syslog.open_cidr": "cidr",
  "syslog.origin_in_use": "cidr",
  "syslog.invalid_timezone": "timezone",
  "syslog.unknown_stream": "defaultStream",
}

export interface SourceClassifierDraft {
  rules: SyslogClassifierRule[]
  defaultStream: string
}

export interface AgentChoices {
  /** null = a lista ainda não chegou (ou falhou, se houver `error`). */
  agents: Pick<Agent, "id" | "name" | "state">[] | null
  error?: string | null
  onRetry?: () => void
}

export interface SyslogSourceFormProps {
  integrationId: number
  streams: string[]
  /** Fonte em edição. Ausente = cadastro novo. */
  editing?: SyslogSource | null
  /** Valores já preenchidos num cadastro novo. */
  initial?: { source_cidr?: string; transport?: SyslogSource["transport"]; agent_id?: number | null }
  /** Agentes do mesmo cliente. Ausente = sem o campo "Por onde chega". */
  agentChoices?: AgentChoices
  title?: string
  /** Dentro de Modal: no máximo duas colunas, qualquer que seja a janela. */
  narrow?: boolean
  className?: string
  onSaved: (source: SyslogSource) => void
  onCancel?: () => void
  /** Regras e stream ainda não salvos, para o testador de linha. */
  onClassifierChange?: (draft: SourceClassifierDraft) => void
}

export const SyslogSourceForm: React.FC<SyslogSourceFormProps> = ({
  integrationId,
  streams,
  editing = null,
  initial,
  agentChoices,
  title,
  narrow = false,
  className,
  onSaved,
  onCancel,
  onClassifierChange,
}) => {
  const { t } = useTranslation("integrations")
  // R2-8.3: além do botão desabilitado, cobre o submit NATIVO (Enter) que
  // alguns navegadores disparam mesmo com o botão desabilitado.
  const { error, errorField, registerField, failField, failGeneral, clearError } = useFirstInvalidFocus<Field>()

  const [name, setName] = useState(editing?.name ?? "")
  const [agentId, setAgentId] = useState<number | null>(editing?.agent_id ?? initial?.agent_id ?? null)
  const [cidr, setCidr] = useState(editing?.source_cidr ?? initial?.source_cidr ?? "")
  const [port, setPort] = useState(editing?.listen_port ? String(editing.listen_port) : "")
  const [transport, setTransport] = useState<SyslogSource["transport"]>(editing?.transport ?? initial?.transport ?? "any")
  const [chosenStream, setChosenStream] = useState(editing?.default_stream ?? "")
  const [clientCert, setClientCert] = useState("")
  const [timeZone, setTimeZone] = useState(editing?.timezone ?? "")
  const [rules, setRules] = useState<SyslogClassifierRule[]>(editing?.classifier.rules ?? [])
  const [saving, setSaving] = useState(false)

  // Os streams chegam depois do primeiro render: derivar evita um efeito só para o padrão.
  const defaultStream = chosenStream || streams[0] || ""
  const viaAgent = agentId !== null

  useEffect(() => {
    onClassifierChange?.({ rules, defaultStream })
  }, [rules, defaultStream, onClassifierChange])

  const cidrValid = CIDR_RE.test(cidr.trim())
  const canSubmit = name.trim().length > 0 && cidrValid && defaultStream.length > 0 && rules.every((r) => r.when.trim() && r.stream)

  const handleSubmit = async () => {
    if (!name.trim()) {
      failField("name", t("syslog.form.nameRequiredError"))
      return
    }
    if (!cidrValid) {
      failField("cidr", t("syslog.form.cidrInvalidError"))
      return
    }
    if (!defaultStream) {
      failField("defaultStream", t("syslog.form.defaultStreamRequiredError"))
      return
    }
    const tz = timeZone.trim()
    if (tz && !isKnownTimeZone(tz)) {
      failField("timezone", t("syslog.form.timezoneInvalidError"))
      return
    }
    if (!canSubmit) return
    setSaving(true)
    clearError()
    const cleanRules = rules.map((r) => ({ when: r.when.trim(), stream: r.stream }))
    const base = {
      name: name.trim(),
      source_cidr: cidr.trim(),
      listen_port: !viaAgent && port.trim() ? Number(port) : null,
      transport,
      default_stream: defaultStream,
    }
    // Quem autentica a fonte de agente é o agente: o certificado só existe no TLS direto.
    const takesCert = transport === "tls" && !viaAgent
    const cert = takesCert ? clientCert.trim() : ""
    try {
      if (editing) {
        // PATCH: vazio APAGA. O certificado não volta da API, então só vai quando
        // foi trocado, ou para sair junto com o TLS direto, que é o que o exige.
        const dropCert = !!editing.client_cert && !takesCert
        const agentChanged = (editing.agent_id ?? null) !== agentId
        onSaved(
          await api.updateSyslogSource(editing.id, {
            ...base,
            classifier: { rules: cleanRules },
            timezone: tz,
            ...(agentChanged ? { agent_id: agentId } : {}),
            ...(cert || dropCert ? { client_cert_pem: cert } : {}),
          }),
        )
      } else {
        onSaved(
          await api.createSyslogSource({
            integration_id: integrationId,
            ...base,
            classifier: rules.length ? { rules: cleanRules } : undefined,
            ...(viaAgent ? { agent_id: agentId } : {}),
            ...(cert ? { client_cert_pem: cert } : {}),
            ...(tz ? { timezone: tz } : {}),
          }),
        )
      }
    } catch (e) {
      const message = e instanceof Error ? e.message : t("syslog.form.saveError")
      const field = FIELD_BY_ERROR_CODE[(e as { code?: string } | null)?.code ?? ""]
      if (field) failField(field, message)
      else failGeneral(message)
    } finally {
      setSaving(false)
    }
  }

  const streamOptions = streams.map((s) => ({ value: s, label: s }))
  const transportOptions = [
    { value: "any", label: t("syslog.form.transportAny") },
    { value: "udp", label: "UDP" },
    { value: "tcp", label: "TCP" },
    { value: "tls", label: "TLS" },
  ]
  const fieldError = (field: Field) => (errorField === field ? error ?? undefined : undefined)

  return (
    <form
      className={cn("space-y-3", className)}
      noValidate
      onSubmit={(e) => {
        e.preventDefault()
        void handleSubmit()
      }}
    >
      {title && <h4 className="text-xs font-medium text-text-secondary">{title}</h4>}
      <div className={cn("grid grid-cols-1 gap-3 sm:grid-cols-2", !narrow && "xl:grid-cols-3")}>
        <Input
          id="syslog-source-name"
          ref={registerField("name")}
          label={t("syslog.form.name")}
          value={name}
          onChange={(e) => setName(e.target.value)}
          data-testid="syslog-name"
          error={fieldError("name")}
        />
        {agentChoices && (
          <ArrivalField choices={agentChoices} editing={editing} agentId={agentId} onChange={setAgentId} />
        )}
        <Input
          ref={registerField("cidr")}
          label={t("syslog.form.cidr")}
          placeholder={t("syslog.form.cidrPlaceholder")}
          helperText={viaAgent ? t("syslog.form.cidrAgentHelper") : t("syslog.form.cidrHelper")}
          value={cidr}
          onChange={(e) => setCidr(e.target.value)}
          data-testid="syslog-cidr"
          error={fieldError("cidr")}
        />
        {!viaAgent && (
          <Input label={t("syslog.form.port")} helperText={t("syslog.form.portHelper")} value={port} onChange={(e) => setPort(e.target.value)} inputMode="numeric" />
        )}
        <Select label={t("syslog.form.transport")} options={transportOptions} value={transport} onChange={(v) => setTransport(String(v) as SyslogSource["transport"])} />
        <Select
          ref={registerField("defaultStream")}
          label={t("syslog.form.defaultStream")}
          options={streamOptions}
          value={defaultStream}
          onChange={(v) => setChosenStream(String(v))}
          data-testid="syslog-default-stream"
          error={fieldError("defaultStream")}
        />
      </div>

      <Input
        label={t("syslog.form.timezone")}
        helperText={t("syslog.form.timezoneHelp")}
        placeholder="America/Sao_Paulo"
        ref={registerField("timezone")}
        list="syslog-timezones"
        value={timeZone}
        onChange={(e) => setTimeZone(e.target.value)}
        data-testid="syslog-timezone"
        error={fieldError("timezone")}
      />
      <datalist id="syslog-timezones">
        {TIME_ZONES.map((tz) => <option key={tz} value={tz} />)}
      </datalist>

      {transport === "tls" && !viaAgent && (
        <Textarea
          rows={4}
          className="font-mono"
          label={t("syslog.form.clientCert")}
          helperText={
            editing?.client_cert
              ? t("syslog.form.clientCertKeep", { subject: editing.client_cert.subject })
              : t("syslog.form.clientCertHelp")
          }
          placeholder="-----BEGIN CERTIFICATE-----"
          value={clientCert}
          onChange={(e) => setClientCert(e.target.value)}
        />
      )}

      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs font-medium text-text-secondary">{t("syslog.form.rulesTitle")}</span>
          <Button type="button" size="sm" variant="outline" leftIcon={<PlusIcon size={14} />} onClick={() => setRules((r) => [...r, { when: "", stream: defaultStream }])} data-testid="syslog-add-rule">
            {t("syslog.form.addRule")}
          </Button>
        </div>
        <p className="break-words text-xs text-text-tertiary">{t("syslog.form.rulesHelp")}</p>
        {rules.map((r, i) => (
          <div key={i} className="grid grid-cols-1 gap-2 sm:grid-cols-[2fr_1fr_auto] sm:items-end">
            <Input
              placeholder={t("syslog.form.whenPlaceholder")}
              value={r.when}
              onChange={(e) => setRules((rs) => rs.map((x, j) => (j === i ? { ...x, when: e.target.value } : x)))}
              aria-label={t("syslog.form.ruleWhenAria", { n: i + 1 })}
            />
            <Select options={streamOptions} value={r.stream} onChange={(v) => setRules((rs) => rs.map((x, j) => (j === i ? { ...x, stream: String(v) } : x)))} aria-label={t("syslog.form.ruleStreamAria", { n: i + 1 })} />
            <Button type="button" size="sm" variant="ghost" aria-label={t("syslog.form.removeRuleAria", { n: i + 1 })} onClick={() => setRules((rs) => rs.filter((_, j) => j !== i))}>
              {t("syslog.form.removeRule")}
            </Button>
          </div>
        ))}
      </div>

      {error && !errorField && (
        <p className="text-xs text-danger-600" role="alert" aria-live="assertive">
          {error}
        </p>
      )}

      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" size="sm" leftIcon={editing ? undefined : <PlusIcon size={14} />} loading={saving} disabled={!canSubmit} data-testid="syslog-create">
          {editing ? t("syslog.form.save") : t("syslog.form.create")}
        </Button>
        {onCancel && (
          <Button type="button" size="sm" variant="ghost" disabled={saving} onClick={onCancel} data-testid="syslog-edit-cancel">
            {t("common:actions.cancel")}
          </Button>
        )}
      </div>
    </form>
  )
}

interface ArrivalFieldProps {
  choices: AgentChoices
  editing: SyslogSource | null
  agentId: number | null
  onChange: (agentId: number | null) => void
}

const ArrivalField: React.FC<ArrivalFieldProps> = ({ choices, editing, agentId, onChange }) => {
  const { t } = useTranslation("integrations")
  const { agents, error, onRetry } = choices

  const options = [
    { value: DIRECT, label: t("syslog.form.viaDirect") },
    ...(agents ?? [])
      // Agente revogado não entrega nada: só aparece se a fonte já estiver nele.
      .filter((a) => a.state !== "revoked" || a.id === agentId)
      .map((a) => ({
        value: String(a.id),
        label: a.state === "revoked" ? t("syslog.form.viaAgentRevoked", { name: a.name }) : t("syslog.form.viaAgent", { name: a.name }),
      })),
  ]
  // Sem a lista em mãos, a fonte em edição continua mostrando o agente dela.
  if (agentId !== null && !options.some((o) => o.value === String(agentId))) {
    options.push({ value: String(agentId), label: t("syslog.form.viaAgent", { name: editing?.agent_name ?? `#${agentId}` }) })
  }

  const helper = error
    ? undefined
    : agents === null
      ? t("syslog.form.viaLoading")
      : options.length === 1
        ? t("syslog.form.viaNoAgents")
        : agentId === null
          ? t("syslog.form.viaHelp")
          : undefined

  return (
    <div>
      <Select
        label={t("syslog.form.via")}
        options={options}
        value={agentId === null ? DIRECT : String(agentId)}
        onChange={(v) => onChange(v === DIRECT ? null : Number(v))}
        helperText={helper}
        data-testid="syslog-via"
      />
      {error && (
        <p className="mt-1.5 flex flex-wrap items-center gap-x-2 text-xs text-text-secondary" role="status">
          {t("syslog.form.viaLoadError")}
          {onRetry && (
            <Button type="button" size="xs" variant="outline" onClick={onRetry}>
              {t("common:actions.retry")}
            </Button>
          )}
        </p>
      )}
    </div>
  )
}
