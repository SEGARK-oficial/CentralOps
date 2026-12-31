/** /agents/:id — um agente: como está, o que passa por ele e o que chega sem cadastro. */
import type React from "react"
import { useRef, useState } from "react"
import { Link, useNavigate, useParams } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { KeyRoundIcon, PencilIcon, ServerIcon } from "lucide-react"
import * as api from "@/services/api"
import type { AgentUnknownSource } from "@/services/api"
import { AgentFormModal } from "@/components/agents/AgentFormModal"
import { AgentInstallModal, type InstallSession } from "@/components/agents/AgentInstallModal"
import { AgentAlerts, AgentHealthCard, AgentServerCard } from "@/components/agents/AgentOverview"
import { AgentSources, UnknownOrigins } from "@/components/agents/AgentOrigins"
import { AgentStatus } from "@/components/agents/AgentStateBadge"
import { RegisterSourceModal } from "@/components/agents/RegisterSourceModal"
import { useClientIntegrations } from "@/components/agents/useClientIntegrations"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { formatDateTime } from "@/lib/intl"

const POLL_MS = 30_000

type Feedback = { variant: "success" | "danger"; message: string }

const AgentDetailPage: React.FC = () => {
  // O cadastro de fonte vem de `integrations`: carregar com a rota evita suspender o Modal.
  const { t } = useTranslation(["agents", "integrations"])
  const { id } = useParams()
  const agentId = Number(id)
  const navigate = useNavigate()

  const {
    data: agent,
    error,
    refetch,
    lastUpdatedAt,
  } = useAsyncResource((signal) => api.getAgent(agentId, { signal }), [agentId], { pollIntervalMs: POLL_MS, resetOnDepsChange: true })
  const sources = useAsyncResource((signal) => api.listSyslogSourcesByAgent(agentId, { signal }), [agentId], { resetOnDepsChange: true })
  const client = useClientIntegrations(agent?.organization_id ?? null)

  const [feedback, setFeedback] = useState<Feedback | null>(null)
  const [editing, setEditing] = useState(false)
  const [install, setInstall] = useState<InstallSession | null>(null)
  const [generating, setGenerating] = useState(false)
  const [confirming, setConfirming] = useState<"revoke" | "delete" | null>(null)
  const [acting, setActing] = useState(false)
  const [dialogError, setDialogError] = useState<string | null>(null)
  const [registering, setRegistering] = useState<AgentUnknownSource | null>(null)
  const sourcesHeadingRef = useRef<HTMLHeadingElement>(null)

  if (!agent) {
    if (!error) {
      return (
        <div className="space-y-4">
          <SkeletonCard lines={2} />
          <SkeletonCard lines={4} />
        </div>
      )
    }
    const notFound = (error as { statusCode?: number }).statusCode === 404
    return (
      <div className="space-y-4">
        <ErrorState
          title={notFound ? t("detail.notFound") : t("detail.loadError")}
          message={notFound ? t("detail.notFoundHelp") : error.message}
          onRetry={notFound ? undefined : () => void refetch()}
          headingLevel={2}
        />
        <div className="text-center">
          <Button asChild variant="outline" size="sm">
            <Link to="/agents">{t("detail.backToList")}</Link>
          </Button>
        </div>
      </div>
    )
  }

  const generateCode = async () => {
    setGenerating(true)
    setFeedback(null)
    try {
      const code = await api.createAgentEnrollCode(agent.id)
      setInstall({ agent, ...code })
    } catch (e) {
      setFeedback({ variant: "danger", message: e instanceof Error ? e.message : t("enroll.renewError") })
    } finally {
      setGenerating(false)
    }
  }

  const openConfirm = (action: "revoke" | "delete") => {
    setDialogError(null)
    setFeedback(null)
    setConfirming(action)
  }

  const revoke = async () => {
    setActing(true)
    setDialogError(null)
    try {
      await api.revokeAgent(agent.id)
      setConfirming(null)
      setFeedback({ variant: "success", message: t("revoke.done", { name: agent.name }) })
      void refetch()
    } catch (e) {
      setDialogError(e instanceof Error ? e.message : t("revoke.error"))
    } finally {
      setActing(false)
    }
  }

  const remove = async () => {
    setActing(true)
    setDialogError(null)
    try {
      await api.deleteAgent(agent.id)
      navigate("/agents", { state: { notice: t("delete.done", { name: agent.name }) } })
    } catch (e) {
      const hasSources = (e as { code?: string } | null)?.code === "agents.has_sources"
      setDialogError(hasSources ? t("delete.hasSources") : e instanceof Error ? e.message : t("delete.error"))
      if (hasSources) void sources.refetch()
      setActing(false)
    }
  }

  const installed = agent.enrolled_at !== null

  return (
    <div className="space-y-5">
      <PageHeader
        icon={<ServerIcon size={22} />}
        eyebrow={agent.organization_name}
        title={
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="min-w-0 break-words">{agent.name}</span>
            <span className="font-sans text-sm font-normal tracking-normal"><AgentStatus agent={agent} /></span>
          </span>
        }
        actions={
          <>
            <Button variant="outline" size="sm" leftIcon={<PencilIcon size={14} />} onClick={() => setEditing(true)}>
              {t("common:actions.edit")}
            </Button>
            <Button
              variant={agent.state === "pending" ? "primary" : "outline"}
              size="sm"
              leftIcon={<KeyRoundIcon size={14} />}
              onClick={() => void generateCode()}
              loading={generating}
            >
              {t("detail.newCode")}
            </Button>
            {agent.state !== "revoked" && (
              <Button variant="ghost" size="sm" onClick={() => openConfirm("revoke")}>
                {t("revoke.action")}
              </Button>
            )}
            <Button variant="ghost" size="sm" onClick={() => openConfirm("delete")}>
              {t("common:actions.delete")}
            </Button>
          </>
        }
      />

      {feedback && (
        <Notice variant={feedback.variant} announce="action" onDismiss={() => setFeedback(null)}>
          {feedback.message}
        </Notice>
      )}
      {error && (
        <Notice
          variant="warning"
          title={t("refreshFailed")}
          action={
            <Button size="sm" variant="outline" onClick={() => void refetch()}>
              {t("common:actions.retry")}
            </Button>
          }
        >
          {t("staleSince", { time: lastUpdatedAt ? formatDateTime(lastUpdatedAt, { timeStyle: "medium" }) : "" })}
        </Notice>
      )}

      <AgentAlerts agent={agent} />

      {installed && (
        <div className="grid gap-4 lg:grid-cols-2">
          <AgentHealthCard agent={agent} />
          <AgentServerCard agent={agent} />
        </div>
      )}

      {installed && (
        <UnknownOrigins agent={agent} origins={agent.unknown_sources ?? null} sources={sources.data} onRegister={setRegistering} />
      )}
      <AgentSources agent={agent} resource={sources} integrationName={client.nameOf} headingRef={sourcesHeadingRef} />

      <AgentFormModal
        open={editing}
        agent={agent}
        onClose={() => setEditing(false)}
        onUpdated={(updated) => {
          setEditing(false)
          setFeedback({ variant: "success", message: t("form.saved", { name: updated.name }) })
          void refetch()
        }}
      />
      <AgentInstallModal
        session={install}
        onClose={() => {
          setInstall(null)
          void refetch()
        }}
      />
      <RegisterSourceModal
        agent={agent}
        origin={registering}
        client={client}
        onClose={() => setRegistering(null)}
        onSaved={(source) => {
          setRegistering(null)
          setFeedback({ variant: "success", message: t("register.done", { name: source.name }) })
          void sources.refetch()
          void refetch()
          // O botão que abriu o cadastro some da linha: o foco vai para onde a fonte apareceu.
          window.requestAnimationFrame(() => sourcesHeadingRef.current?.focus())
        }}
      />
      <ConfirmDialog
        open={confirming === "revoke"}
        title={t("revoke.title", { name: agent.name })}
        description={<ConfirmText error={dialogError}>{t("revoke.description")}</ConfirmText>}
        confirmLabel={t("revoke.confirm")}
        loading={acting}
        onConfirm={revoke}
        onClose={() => setConfirming(null)}
        data-testid="agent-revoke-dialog"
      />
      <ConfirmDialog
        open={confirming === "delete"}
        title={t("delete.title", { name: agent.name })}
        description={<ConfirmText error={dialogError}>{t("delete.description")}</ConfirmText>}
        confirmLabel={t("delete.confirm")}
        loading={acting}
        onConfirm={remove}
        onClose={() => setConfirming(null)}
        data-testid="agent-delete-dialog"
      />
    </div>
  )
}

const ConfirmText: React.FC<{ error: string | null; children: React.ReactNode }> = ({ error, children }) => (
  <div className="space-y-2">
    <p>{children}</p>
    {error && (
      <p role="alert" className="text-danger-600">
        {error}
      </p>
    )}
  </div>
)

export default AgentDetailPage
