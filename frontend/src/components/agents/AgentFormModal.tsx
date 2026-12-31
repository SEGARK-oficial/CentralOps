import type React from "react"
import { useEffect, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import type { Agent, AgentCreated, AgentUpdate } from "@/services/api"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useFirstInvalidFocus } from "@/hooks/useFirstInvalidFocus"
import { useClientIntegrations } from "./useClientIntegrations"

const NO_DEFAULT = "none"

interface AgentFormModalProps {
  open: boolean
  onClose: () => void
  /** Agente em edição. Ausente = cadastro novo. */
  agent?: Agent | null
  /** Cliente já escolhido no filtro do topo. */
  initialOrganizationId?: number | null
  onCreated?: (created: AgentCreated) => void
  onUpdated?: (agent: Agent) => void
}

export const AgentFormModal: React.FC<AgentFormModalProps> = ({ open, onClose, agent = null, ...rest }) => {
  const { t } = useTranslation("agents")
  return (
    <Modal open={open} onClose={onClose} title={agent ? t("form.editTitle", { name: agent.name }) : t("form.newTitle")} closeOnOverlayClick={false}>
      <AgentForm agent={agent} onCancel={onClose} {...rest} />
    </Modal>
  )
}

type Field = "name" | "organization"

interface AgentFormProps extends Pick<AgentFormModalProps, "agent" | "initialOrganizationId" | "onCreated" | "onUpdated"> {
  onCancel: () => void
}

const AgentForm: React.FC<AgentFormProps> = ({ agent, initialOrganizationId = null, onCancel, onCreated, onUpdated }) => {
  const { t } = useTranslation("agents")
  const { error, errorField, registerField, failField, failGeneral, clearError } = useFirstInvalidFocus<Field>()

  const [name, setName] = useState(agent?.name ?? "")
  const [organizationId, setOrganizationId] = useState<number | null>(agent?.organization_id ?? initialOrganizationId)
  const [integrationId, setIntegrationId] = useState<number | null>(agent?.default_integration_id ?? null)
  const [chosenStream, setChosenStream] = useState<string | null>(agent?.default_stream ?? null)
  const [saving, setSaving] = useState(false)

  // `autoFocus` focaria antes de o Modal guardar quem tinha o foco, e ao fechar ele não voltaria ao botão.
  const formRef = useRef<HTMLFormElement>(null)
  useEffect(() => {
    const id = requestAnimationFrame(() => formRef.current?.querySelector("input")?.focus())
    return () => cancelAnimationFrame(id)
  }, [])

  const organizations = useAsyncResource(() => api.listOrganizations({ size: 200 }), [], { enabled: !agent })
  const client = useClientIntegrations(organizationId)

  const integration = client.integrations?.find((i) => i.id === integrationId) ?? null
  const streams = integration?.streams ?? []
  // Integração sem stream não diz como ler o evento: o primeiro entra já escolhido.
  const stream = integrationId === null ? null : chosenStream ?? streams[0] ?? null

  const integrationOptions = [
    { value: NO_DEFAULT, label: t("form.noDefault") },
    ...(client.integrations ?? []).map((i) => ({ value: String(i.id), label: i.name })),
  ]
  // A integração atual pode ter sido desativada: continua visível em vez de sumir do campo.
  if (integrationId !== null && !integrationOptions.some((o) => o.value === String(integrationId))) {
    integrationOptions.push({ value: String(integrationId), label: agent?.default_integration_name ?? `#${integrationId}` })
  }
  const streamOptions = (stream && !streams.includes(stream) ? [stream, ...streams] : streams).map((s) => ({ value: s, label: s }))

  const submit = async () => {
    if (!name.trim()) return failField("name", t("form.nameRequired"))
    if (organizationId === null) return failField("organization", t("form.organizationRequired"))
    clearError()
    setSaving(true)
    try {
      if (agent) {
        const changes: AgentUpdate = {}
        if (name.trim() !== agent.name) changes.name = name.trim()
        if (integrationId !== agent.default_integration_id) changes.default_integration_id = integrationId
        if (stream !== agent.default_stream) changes.default_stream = stream
        onUpdated?.(Object.keys(changes).length ? await api.updateAgent(agent.id, changes) : agent)
      } else {
        const created = await api.createAgent({
          name: name.trim(),
          organization_id: organizationId,
          ...(integrationId !== null ? { default_integration_id: integrationId } : {}),
          ...(stream !== null ? { default_stream: stream } : {}),
        })
        onCreated?.(created)
      }
    } catch (e) {
      failGeneral(e instanceof Error ? e.message : t("form.saveError"))
      setSaving(false)
    }
  }

  const integrationHelp =
    organizationId === null
      ? t("form.pickClientFirst")
      : client.integrations === null
        ? t("form.loadingIntegrations")
        : client.integrations.length === 0
          ? t("form.noIntegrations")
          : t("form.defaultIntegrationHelp")

  return (
    <form
      ref={formRef}
      className="space-y-4"
      noValidate
      onSubmit={(e) => {
        e.preventDefault()
        void submit()
      }}
    >
      <Input
        ref={registerField("name")}
        label={t("form.name")}
        helperText={t("form.nameHelp")}
        value={name}
        onChange={(e) => setName(e.target.value)}
        required
        error={errorField === "name" ? error ?? undefined : undefined}
        data-testid="agent-name"
      />

      {agent ? (
        <div className="text-sm">
          <p className="font-medium text-text">{t("form.organization")}</p>
          <p className="text-text-secondary">{agent.organization_name}</p>
        </div>
      ) : (
        <div>
          <Select
            ref={registerField("organization")}
            label={t("form.organization")}
            required
            options={(organizations.data ?? []).map((o) => ({ value: o.id, label: o.name }))}
            value={organizationId ?? ""}
            onChange={(v) => {
              setOrganizationId(Number(v))
              setIntegrationId(null)
              setChosenStream(null)
            }}
            helperText={organizations.isInitialLoading ? t("form.loadingClients") : undefined}
            error={errorField === "organization" ? error ?? undefined : undefined}
            data-testid="agent-organization"
          />
          {organizations.error && !organizations.data && (
            <LoadFailure message={t("form.clientsLoadError")} onRetry={() => void organizations.refetch()} />
          )}
        </div>
      )}

      <div>
        <Select
          label={t("form.defaultIntegration")}
          options={integrationOptions}
          value={integrationId === null ? NO_DEFAULT : String(integrationId)}
          onChange={(v) => {
            setIntegrationId(v === NO_DEFAULT ? null : Number(v))
            setChosenStream(null)
          }}
          disabled={organizationId === null}
          helperText={client.error ? undefined : integrationHelp}
          data-testid="agent-integration"
        />
        {client.error && <LoadFailure message={t("form.integrationsLoadError")} onRetry={client.retry} />}
      </div>

      {integrationId !== null && (
        <Select
          label={t("form.stream")}
          options={streamOptions}
          value={stream ?? ""}
          onChange={(v) => setChosenStream(String(v))}
          helperText={t("form.streamHelp")}
          data-testid="agent-stream"
        />
      )}

      {error && !errorField && (
        <Notice variant="danger" title={t("form.saveError")} announce="action">
          {error}
        </Notice>
      )}

      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="outline" onClick={onCancel} disabled={saving}>
          {t("common:actions.cancel")}
        </Button>
        <Button type="submit" loading={saving} data-testid="agent-submit">
          {agent ? t("form.save") : t("form.create")}
        </Button>
      </div>
    </form>
  )
}

const LoadFailure: React.FC<{ message: string; onRetry: () => void }> = ({ message, onRetry }) => {
  const { t } = useTranslation("agents")
  return (
    <p role="status" className="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-secondary">
      {message}
      <Button type="button" size="xs" variant="outline" onClick={onRetry}>
        {t("common:actions.retry")}
      </Button>
    </p>
  )
}
