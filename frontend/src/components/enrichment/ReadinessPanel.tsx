import type React from "react"
import { useTranslation } from "react-i18next"
import { Link, useNavigate } from "react-router-dom"
import { AlertTriangleIcon, CheckIcon, CircleDashedIcon, HelpCircleIcon, MinusIcon, XIcon } from "lucide-react"
import { enrichmentTabFromRoute } from "@/components/enrichment/enrichmentTabs"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import * as api from "@/services/api"
import type {
  EnrichmentReadiness,
  EnrichmentReadinessState,
  EnrichmentReadinessStatus,
  EnrichmentReadinessStep,
} from "@/services/api"
import { Ago } from "./Ago"
import { describeError } from "./enrichmentErrors"
import { LoadFailure } from "./LoadFailure"
import { OrgScopePicker } from "./OrgScopePicker"
import { useRefetchOn, useScopedOrg, type OrgOption } from "./orgScope"
import {
  FailureReason,
  RuleDiagnosis,
  RuleOutcomes,
  RuleStateBadge,
  ruleStateOf,
} from "./ruleMetrics"

/**
 * "Está funcionando aqui, e o que falta?": a primeira aba do enriquecimento.
 *
 * O servidor avalia os pré-requisitos e as consultas recentes; a tela mostra o
 * veredito, o motivo e para onde ir. Três regras que vêm do domínio:
 *
 * - **Verde só com prova.** "Configurado" e "respondendo" são coisas
 *   diferentes, e uma credencial revogada passa em tudo que é configuração.
 *   Sem consulta recente, ou sem conseguir ler os sinais, não é verde.
 * - **"Não consegui ler" nunca vira zero.** Métrica ou atividade que não
 *   carregou aparece como falha de carga, com nova tentativa.
 * - **A ação diz de quem é.** Passo que só administrador global resolve vem
 *   marcado: mandar alguém para uma tela que ele não abre é pior que silêncio.
 */

interface Props {
  organizations?: OrgOption[]
  selectedOrgId?: number | null
  pickedOrgId?: number | null
  onPickOrg?: (id: number) => void
  /** Leva o operador à aba certa desta mesma página. */
  onNavigateTab?: (tab: string) => void
  /** Muda a cada "Atualizar" do cabeçalho, que recarrega também este painel. */
  refreshToken?: number
}

const RANGE_MINUTES = 60

/** Forma além da cor, e o estado também por escrito para leitor de tela. */
const STEP_LOOK: Record<EnrichmentReadinessStatus, { icon: typeof CheckIcon; className: string }> = {
  ok: { icon: CheckIcon, className: "bg-success-500/15 text-success-500" },
  blocked: { icon: XIcon, className: "bg-danger-500/15 text-danger-500" },
  warning: { icon: AlertTriangleIcon, className: "bg-warning-500/15 text-warning-500" },
  no_data: { icon: CircleDashedIcon, className: "bg-surface-tertiary text-text-secondary" },
  unknown: { icon: HelpCircleIcon, className: "bg-warning-500/15 text-warning-500" },
  not_applicable: { icon: MinusIcon, className: "bg-surface-tertiary text-text-tertiary" },
}

function stateOf(r: EnrichmentReadiness): EnrichmentReadinessState {
  return r.state ?? (r.ready ? "ready" : "blocked")
}

const Verdict: React.FC<{ readiness: EnrichmentReadiness }> = ({ readiness }) => {
  const { t } = useTranslation("enrichment")
  const state = stateOf(readiness)
  const named = readiness.active_policy_name
    ? t("readiness.readyBody", { name: readiness.active_policy_name })
    : null

  if (state === "ready") {
    return (
      <Notice variant="success" title={t("readiness.readyTitle")} data-testid="readiness-verdict">
        {named}
      </Notice>
    )
  }
  if (state === "blocked") {
    const blocking = readiness.steps.filter((s) => s.blocking).length
    return (
      <Notice
        variant="danger"
        title={t("readiness.blockedTitle", { count: blocking })}
        data-testid="readiness-verdict"
      >
        {t("readiness.blockedBody")}
      </Notice>
    )
  }

  const pending = readiness.steps.filter((s) => s.status !== "ok" && s.status !== "not_applicable")
  // Configurado e sem nada errado: falta só chegar evento. Não é alerta.
  const waiting = pending.length > 0 && pending.every((s) => s.status === "no_data")
  const unread = pending.length > 0 && pending.every((s) => s.status === "unknown")
  return (
    <Notice
      variant={waiting ? "info" : "warning"}
      title={
        waiting
          ? t("readiness.waitingTitle")
          : unread
            ? t("readiness.unreadTitle")
            : t("readiness.attentionTitle", { count: pending.length })
      }
      data-testid="readiness-verdict"
    >
      {waiting
        ? t("readiness.waitingBody")
        : unread
          ? t("readiness.unreadBody")
          : t("readiness.attentionBody")}
    </Notice>
  )
}

export const ReadinessPanel: React.FC<Props> = ({
  organizations = [],
  selectedOrgId = null,
  pickedOrgId,
  onPickOrg,
  onNavigateTab,
  refreshToken = 0,
}) => {
  const { t } = useTranslation("enrichment")
  const navigate = useNavigate()
  const { orgId, pick, canPick } = useScopedOrg({
    organizations,
    selectedOrgId,
    pickedOrgId,
    onPickOrg,
  })
  const scope = orgId != null ? { organization_id: orgId } : {}

  const readiness = useAsyncResource(() => api.getEnrichmentReadiness(scope), [orgId], {
    resetOnDepsChange: true,
  })
  const metrics = useAsyncResource(
    () => api.getEnrichmentMetrics({ ...scope, range_minutes: RANGE_MINUTES }),
    [orgId],
    { resetOnDepsChange: true },
  )
  const activity = useAsyncResource(
    () => api.getEnrichmentActivity({ ...scope, limit: 20, only_failures: true }),
    [orgId],
    { resetOnDepsChange: true },
  )
  useRefetchOn(refreshToken, () => {
    void readiness.refetch()
    void metrics.refetch()
    void activity.refetch()
  })

  function handleAction(step: EnrichmentReadinessStep) {
    const action = step.action
    if (!action) return
    // Aba desta página troca sem recarregar o que já está em memória; outra
    // página vai pelo router.
    const tab = enrichmentTabFromRoute(action.route)
    if (tab !== null && onNavigateTab) {
      onNavigateTab(tab)
      return
    }
    navigate(action.route)
  }

  const r = readiness.currentData
  const m = metrics.currentData
  const metricsUnread = metrics.error != null || m?.available === false
  const rules = m?.rules ?? []
  const withContext = rules.filter((x) => ruleStateOf(x) === "hit").length
  const a = activity.currentData
  const activityUnread = activity.error != null || a?.available === false
  const failures = a?.entries ?? []

  return (
    <div className="space-y-4" data-testid="readiness-panel">
      <OrgScopePicker
        organizations={organizations}
        orgId={orgId}
        canPick={canPick}
        onPick={pick}
      />

      {readiness.error && !r ? (
        <ErrorState
          title={t("errorTitle")}
          message={describeError(readiness.error, t)}
          onRetry={() => void readiness.refetch()}
        />
      ) : !r ? (
        <SkeletonCard />
      ) : (
        <div
          className="space-y-4"
          aria-busy={readiness.isRefreshing || undefined}
        >
          <Verdict readiness={r} />

          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Card>
              <h2 className="mb-2 text-sm font-semibold">{t("readiness.stepsTitle")}</h2>
              <ul className="divide-y divide-border">
                {r.steps.map((step) => {
                  const look = STEP_LOOK[step.status] ?? STEP_LOOK.unknown
                  const Icon = look.icon
                  return (
                    <li
                      key={step.key}
                      className="flex flex-wrap items-start gap-3 py-3"
                      data-testid={`readiness-step-${step.key}`}
                      data-status={step.status}
                    >
                      <span
                        className={`flex h-6 w-6 shrink-0 items-center justify-center rounded-full ${look.className}`}
                      >
                        <Icon size={13} aria-hidden="true" />
                      </span>
                      <div className="min-w-0 flex-1 basis-40">
                        <p className="text-sm font-medium">
                          {step.title}
                          <span className="sr-only">{` (${t(`readiness.status.${step.status}`)})`}</span>
                        </p>
                        <p className="break-words text-xs text-text-secondary">{step.detail}</p>
                      </div>
                      {step.action && (
                        <div className="flex shrink-0 flex-col items-end gap-1">
                          <Button
                            variant={step.blocking ? "primary" : "outline"}
                            size="xs"
                            onClick={() => handleAction(step)}
                          >
                            {step.action.label}
                          </Button>
                          {step.action.scope === "global" && (
                            <span className="text-xs text-text-tertiary">
                              {t("readiness.globalScope")}
                            </span>
                          )}
                        </div>
                      )}
                    </li>
                  )
                })}
              </ul>
            </Card>

            <div className="space-y-4">
              <Card data-testid="readiness-value">
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <h2 className="text-sm font-semibold">{t("readiness.value.title")}</h2>
                  <Badge variant="default">
                    {t("execution.rangeOption", { count: RANGE_MINUTES })}
                  </Badge>
                </div>
                {metricsUnread ? (
                  <LoadFailure
                    title={t("readiness.value.unread")}
                    onRetry={() => void metrics.refetch()}
                    busy={metrics.isInitialLoading || metrics.isRefreshing}
                  />
                ) : !m ? (
                  <p className="text-sm text-text-tertiary">{t("loading")}</p>
                ) : rules.length === 0 ? (
                  <p className="text-sm text-text-tertiary">{t("execution.noRules")}</p>
                ) : (
                  <>
                    <p className="text-sm" data-testid="readiness-value-summary">
                      {t("readiness.value.summary", { count: rules.length, hit: withContext })}
                    </p>
                    <ul className="mt-2 divide-y divide-border">
                      {rules.map((rule) => (
                        <li
                          key={rule.rule_id}
                          className="space-y-1 py-3"
                          data-testid={`readiness-metric-${rule.rule_id}`}
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            {m.policy_id ? (
                              <Link
                                to={`/enrichment/policies/${m.policy_id}?rule=${encodeURIComponent(rule.rule_id)}`}
                                className="min-w-0 break-all rounded font-mono text-sm underline decoration-border-strong underline-offset-4 hover:decoration-current focus-ring"
                                aria-label={t("readiness.value.openRule", { rule: rule.rule_id })}
                              >
                                {rule.rule_id}
                              </Link>
                            ) : (
                              <span className="min-w-0 break-all font-mono text-sm">{rule.rule_id}</span>
                            )}
                            <RuleStateBadge state={ruleStateOf(rule)} />
                          </div>
                          <RuleOutcomes metrics={rule} />
                          <RuleDiagnosis metrics={rule} />
                        </li>
                      ))}
                    </ul>
                    <p className="mt-2 text-xs text-text-tertiary">{t("readiness.value.note")}</p>
                  </>
                )}
              </Card>

              <Card data-testid="readiness-failures">
                <h2 className="text-sm font-semibold">{t("readiness.failuresTitle")}</h2>
                {activityUnread ? (
                  <LoadFailure
                    title={t("readiness.failuresUnread")}
                    onRetry={() => void activity.refetch()}
                    busy={activity.isInitialLoading || activity.isRefreshing}
                  />
                ) : !a ? (
                  <p className="mt-2 text-sm text-text-tertiary">{t("loading")}</p>
                ) : failures.length === 0 ? (
                  <p className="mt-2 text-sm text-text-tertiary">{t("execution.noFailures")}</p>
                ) : (
                  <ul className="mt-1 divide-y divide-border">
                    {failures.slice(0, 5).map((e, i) => (
                      <li key={`${e.ts}-${i}`} className="py-2">
                        <div className="flex flex-wrap items-center gap-2 text-xs">
                          <span className="break-all font-mono">{e.rule_id ?? "-"}</span>
                          <Badge variant="default">
                            {t(`execution.kind.${e.kind}`, { defaultValue: e.kind })}
                          </Badge>
                          {e.source && <span className="text-text-secondary">{e.source}</span>}
                          <span className="text-text-tertiary">
                            <Ago value={e.ts * 1000} />
                          </span>
                        </div>
                        <FailureReason entry={e} />
                      </li>
                    ))}
                  </ul>
                )}
                {failures.length > 5 && (
                  <Button variant="ghost" size="xs" onClick={() => onNavigateTab?.("execution")}>
                    {t("readiness.seeAll")}
                  </Button>
                )}
              </Card>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export default ReadinessPanel
