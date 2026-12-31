import type React from "react"
import { useState } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import type { Agent, AgentUnknownSource, SyslogSource } from "@/services/api"
import { SyslogSourceForm } from "@/components/integrations/SyslogSourceForm"
import { Button } from "@/components/ui/Button/Button"
import { ErrorState } from "@/components/ui/ErrorState"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Modal } from "@/components/ui/Modal/Modal"
import { Select } from "@/components/ui/Select/Select"
import { hostNetwork } from "./agentModel"
import type { ClientIntegrations } from "./useClientIntegrations"

interface RegisterSourceModalProps {
  agent: Agent
  origin: AgentUnknownSource | null
  client: ClientIntegrations
  onClose: () => void
  onSaved: (source: SyslogSource) => void
}

export const RegisterSourceModal: React.FC<RegisterSourceModalProps> = ({ origin, onClose, ...rest }) => {
  const { t } = useTranslation("agents")
  return (
    <Modal open={origin !== null} onClose={onClose} title={origin ? t("register.title", { peer: origin.peer }) : undefined} size="lg" closeOnOverlayClick={false}>
      {origin && <RegisterSource origin={origin} onClose={onClose} {...rest} />}
    </Modal>
  )
}

const RegisterSource: React.FC<RegisterSourceModalProps & { origin: AgentUnknownSource }> = ({ agent, origin, client, onClose, onSaved }) => {
  // O formulário de fonte mora em `integrations`: carregar junto evita piscar o conteúdo do Modal.
  const { t } = useTranslation(["agents", "integrations"])
  const { integrations, error, retry } = client
  const [chosenId, setChosenId] = useState<number | null>(null)

  if (integrations === null) {
    return error ? <ErrorState title={t("form.integrationsLoadError")} message={error} onRetry={retry} /> : <LoadingSpinner className="py-8" />
  }

  if (integrations.length === 0) {
    return (
      <div className="space-y-4 text-sm text-text-secondary">
        <p>{t("register.noIntegration")}</p>
        <Button asChild size="sm" variant="outline">
          <Link to="/integrations">{t("register.openIntegrations")}</Link>
        </Button>
      </div>
    )
  }

  const selected = integrations.find((i) => i.id === chosenId) ?? (integrations.length === 1 ? integrations[0] : null)

  return (
    <div className="space-y-4">
      <Select
        label={t("register.integration")}
        helperText={t("register.integrationHelp")}
        options={integrations.map((i) => ({ value: i.id, label: i.name }))}
        value={selected?.id ?? ""}
        onChange={(v) => setChosenId(Number(v))}
        data-testid="register-integration"
      />
      {selected ? (
        <SyslogSourceForm
          key={selected.id}
          narrow
          integrationId={selected.id}
          streams={selected.streams}
          initial={{ source_cidr: hostNetwork(origin.peer), transport: origin.transport, agent_id: agent.id }}
          agentChoices={{ agents: [agent] }}
          onSaved={onSaved}
          onCancel={onClose}
        />
      ) : (
        <div className="flex justify-end">
          <Button type="button" size="sm" variant="ghost" onClick={onClose}>
            {t("common:actions.cancel")}
          </Button>
        </div>
      )}
    </div>
  )
}
