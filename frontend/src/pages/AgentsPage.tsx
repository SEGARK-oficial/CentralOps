/**
 * /agents — agentes de coleta instalados na rede de cada cliente.
 *
 * Tarefa: ver em segundos qual agente parou ou está perdendo eventos, e pôr um
 * novo no ar. O que pede ação vem primeiro na lista.
 */
import type React from "react"
import { useEffect, useMemo, useState } from "react"
import { useLocation, useNavigate } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { PlusIcon, RefreshCcwIcon, ServerIcon } from "lucide-react"
import * as api from "@/services/api"
import { AgentFormModal } from "@/components/agents/AgentFormModal"
import { AgentInstallModal, type InstallSession } from "@/components/agents/AgentInstallModal"
import { AgentsTable } from "@/components/agents/AgentsTable"
import { AGENT_FILTERS, matchesFilter, sortAgents, type AgentFilter } from "@/components/agents/agentModel"
import { Button } from "@/components/ui/Button/Button"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Select } from "@/components/ui/Select/Select"
import { SkeletonTable } from "@/components/ui/Skeleton"
import { usePlatform } from "@/contexts/PlatformContext"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { enumParam, useSearchParamState } from "@/hooks/useUrlState"
import { formatDateTime } from "@/lib/intl"

const POLL_MS = 30_000
const stateParam = enumParam(AGENT_FILTERS, "all")

const AgentsPage: React.FC = () => {
  const { t } = useTranslation("agents")
  const location = useLocation()
  const navigate = useNavigate()
  const { selectedOrgId, selectedOrganization, setSelectedOrgId } = usePlatform()
  const [filter, setFilter] = useSearchParamState("state", stateParam)

  const { currentData, error, isInitialLoading, isRefreshing, refetch, lastUpdatedAt } = useAsyncResource(
    (signal) => api.listAgents(selectedOrgId, { signal }),
    [selectedOrgId],
    { pollIntervalMs: POLL_MS },
  )

  const [creating, setCreating] = useState(false)
  const [install, setInstall] = useState<InstallSession | null>(null)

  // Aviso trazido de outra tela (agente excluído no detalhe): vale uma vez.
  const [notice, setNotice] = useState<string | null>(() => (location.state as { notice?: string } | null)?.notice ?? null)
  useEffect(() => {
    if ((location.state as { notice?: string } | null)?.notice) navigate({ search: location.search }, { replace: true, state: null })
  }, [location, navigate])

  const agents = useMemo(() => (currentData ? sortAgents(currentData) : null), [currentData])
  const visible = agents?.filter((a) => matchesFilter(a, filter)) ?? []

  const newAgentButton = (
    <Button leftIcon={<PlusIcon size={16} />} onClick={() => setCreating(true)} data-testid="agent-new">
      {t("new")}
    </Button>
  )

  return (
    <div className="space-y-5">
      <PageHeader
        icon={<ServerIcon size={22} />}
        title={t("title")}
        description={t("description")}
        actions={
          <>
            <Button variant="outline" leftIcon={<RefreshCcwIcon size={16} />} onClick={() => void refetch()} loading={isRefreshing}>
              {t("common:actions.refresh")}
            </Button>
            {newAgentButton}
          </>
        }
      />

      {notice && (
        <Notice variant="success" announce="action" onDismiss={() => setNotice(null)}>
          {notice}
        </Notice>
      )}

      {agents === null ? (
        isInitialLoading || isRefreshing || !error ? (
          <SkeletonTable rows={4} />
        ) : (
          <ErrorState title={t("loadError")} message={error.message} onRetry={() => void refetch()} headingLevel={2} />
        )
      ) : (
        <>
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

          {agents.length === 0 ? (
            selectedOrgId !== null ? (
              <EmptyState
                headingLevel={2}
                title={t("empty.client", { client: selectedOrganization?.name ?? t("empty.thisClient") })}
                action={
                  <Button variant="outline" size="sm" onClick={() => setSelectedOrgId(null)}>
                    {t("empty.allClients")}
                  </Button>
                }
              />
            ) : (
              <EmptyState headingLevel={2} title={t("empty.title")} description={t("empty.description")} />
            )
          ) : (
            <section aria-labelledby="agents-list-heading" className="space-y-3">
              <h2 id="agents-list-heading" className="sr-only">
                {t("listHeading")}
              </h2>
              <Select
                label={t("filter.label")}
                className="max-w-xs"
                size="sm"
                options={AGENT_FILTERS.map((f) => ({
                  value: f,
                  label: t("filter.option", { label: t(`filter.${f}`), count: agents.filter((a) => matchesFilter(a, f)).length }),
                }))}
                value={filter}
                onChange={(v) => setFilter(v as AgentFilter)}
                data-testid="agents-filter"
              />
              {visible.length === 0 ? (
                <EmptyState
                  title={t("empty.filtered", { label: t(`filter.${filter}`) })}
                  action={
                    <Button variant="outline" size="sm" onClick={() => setFilter("all")}>
                      {t("empty.allStates")}
                    </Button>
                  }
                />
              ) : (
                <AgentsTable agents={visible} refreshing={isRefreshing} />
              )}
            </section>
          )}
        </>
      )}

      <AgentFormModal
        open={creating}
        onClose={() => setCreating(false)}
        initialOrganizationId={selectedOrgId}
        onCreated={({ agent, enroll_code, enroll_expires_at }) => {
          setCreating(false)
          setInstall({ agent, enroll_code, enroll_expires_at })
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
    </div>
  )
}

export default AgentsPage
