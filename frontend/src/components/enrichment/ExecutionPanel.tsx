import type React from "react"
import { useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router-dom"
import { AlertTriangleIcon, CheckCircleIcon, RefreshCcwIcon, XCircleIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { DOCS } from "@/lib/docs"
import { formatNumber } from "@/lib/intl"
import * as api from "@/services/api"
import { Ago } from "./Ago"
import { LoadFailure } from "./LoadFailure"
import { OrgScopePicker } from "./OrgScopePicker"
import { useRefetchOn, useScopedOrg, type OrgOption } from "./orgScope"
import {
  FailureReason,
  RuleDiagnosis,
  RuleOutcomes,
  RuleStateBadge,
  ruleStateOf,
  unansweredOf,
} from "./ruleMetrics"

interface ExecutionPanelProps {
  /**
   * Orgs visíveis ao chamador. Um token escopado vê uma; um global vê várias, e
   * aí a escolha é obrigatória: não existe enriquecimento global, então a API
   * responde 422 sem `organization_id` (`_resolve_target_org`).
   */
  organizations?: OrgOption[]
  /** Org do filtro global do topo. Num MSP é ela que o operador está olhando. */
  selectedOrgId?: number | null
  pickedOrgId?: number | null
  onPickOrg?: (id: number) => void
  /** Muda a cada "Atualizar" do cabeçalho da página. */
  refreshToken?: number
}

const RANGE_OPTIONS = [15, 60, 180]

/**
 * Responde "esse enriquecimento está funcionando?" com duas leituras distintas.
 *
 * **Consultas** mostram cada tentativa de ir buscar dado: carga de tabela (uma
 * por ciclo) e consulta remota (uma por lote). É aqui que aparecem 401 de token
 * errado, DNS quebrado e coleção TAXII vazia, com a mensagem do provedor.
 *
 * **Resultado por regra** mostra quanto casou. Uma regra que vinha achando
 * quase tudo e foi a zero mudou de schema na origem: a consulta continua
 * respondendo 200, e só este número denuncia.
 *
 * As duas carregam e falham em separado. Consulta OK com acerto em queda é
 * problema de DADO; consulta falhando é credencial ou rede; não ter conseguido
 * ler é um terceiro caso, e mostrá-lo como zero faria o operador mexer na regra.
 */
export const ExecutionPanel: React.FC<ExecutionPanelProps> = ({
  organizations = [],
  selectedOrgId = null,
  pickedOrgId,
  onPickOrg,
  refreshToken = 0,
}) => {
  const { t } = useTranslation("enrichment")
  const { orgId, pick, canPick } = useScopedOrg({
    organizations,
    selectedOrgId,
    pickedOrgId,
    onPickOrg,
  })
  const [rangeMinutes, setRangeMinutes] = useState(60)
  const [onlyFailures, setOnlyFailures] = useState(false)
  const scope = orgId != null ? { organization_id: orgId } : {}

  const metrics = useAsyncResource(
    () => api.getEnrichmentMetrics({ ...scope, range_minutes: rangeMinutes }),
    [orgId, rangeMinutes],
    { resetOnDepsChange: true },
  )
  const activity = useAsyncResource(
    () => api.getEnrichmentActivity({ ...scope, limit: 100, only_failures: onlyFailures }),
    [orgId, onlyFailures],
    { resetOnDepsChange: true },
  )
  function refresh() {
    void metrics.refetch()
    void activity.refetch()
  }
  useRefetchOn(refreshToken, refresh)

  const m = metrics.currentData
  const a = activity.currentData
  const metricsUnread = metrics.error != null || m?.available === false
  const activityUnread = activity.error != null || a?.available === false
  const rules = m?.rules ?? []
  const entries = useMemo(() => a?.entries ?? [], [a])
  const failures = useMemo(() => entries.filter((e) => !e.ok).length, [entries])
  const loading =
    metrics.isInitialLoading || activity.isInitialLoading || metrics.isRefreshing || activity.isRefreshing

  const nothingYet =
    m != null &&
    a != null &&
    !metricsUnread &&
    !activityUnread &&
    !onlyFailures &&
    rules.length === 0 &&
    entries.length === 0

  return (
    <div className="space-y-4" data-testid="execution-panel" aria-busy={loading || undefined}>
      {/* Os controles ficam montados durante a recarga: trocar a janela ou a
          organização não pode tirar o foco de quem está usando o seletor. */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <OrgScopePicker
          organizations={organizations}
          orgId={orgId}
          canPick={canPick}
          onPick={pick}
        />
        <div className="w-40">
          <Select
            label={t("execution.range")}
            value={String(rangeMinutes)}
            onValueChange={(v) => setRangeMinutes(Number(v))}
            options={RANGE_OPTIONS.map((minutes) => ({
              value: String(minutes),
              label: t("execution.rangeOption", { count: minutes }),
            }))}
            size="sm"
          />
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant={onlyFailures ? "primary" : "outline"}
            size="sm"
            aria-pressed={onlyFailures}
            onClick={() => setOnlyFailures((v) => !v)}
            data-testid="toggle-only-failures"
            leftIcon={<AlertTriangleIcon size={14} />}
          >
            {activityUnread || !a
              ? t("execution.onlyFailuresLabel")
              : t("execution.onlyFailures", { count: failures })}
          </Button>
          <Button
            variant="secondary"
            size="sm"
            onClick={refresh}
            leftIcon={<RefreshCcwIcon size={14} />}
          >
            {t("actions.refresh")}
          </Button>
        </div>
      </div>

      {nothingYet ? (
        <EmptyState title={t("execution.emptyTitle")} description={t("execution.emptyBody")} />
      ) : (
        <>
          <Card>
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">{t("execution.hitRate")}</h2>
                {/* Qual política está valendo não é detalhe: o worker aplica
                    UMA por organização, a mais antiga habilitada. Sem dizer
                    qual, editar a política errada parece não ter efeito. */}
                {m?.policy_name && !metricsUnread && (
                  <Badge variant="default" data-testid="active-policy">
                    {t("execution.activePolicy", { name: m.policy_name })}
                  </Badge>
                )}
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
                  <ul className="divide-y divide-border">
                    {rules.map((rule) => (
                      <li
                        key={rule.rule_id}
                        className="space-y-1 py-3"
                        data-testid={`metric-${rule.rule_id}`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="min-w-0">
                            {m.policy_id ? (
                              <Link
                                to={`/enrichment/policies/${m.policy_id}?rule=${encodeURIComponent(rule.rule_id)}`}
                                className="break-all rounded font-mono text-sm underline decoration-border-strong underline-offset-4 hover:decoration-current focus-ring"
                                aria-label={t("readiness.value.openRule", { rule: rule.rule_id })}
                              >
                                {rule.rule_id}
                              </Link>
                            ) : (
                              <span className="break-all font-mono text-sm">{rule.rule_id}</span>
                            )}
                            <span className="ml-2 text-xs text-text-tertiary">
                              {rule.enricher}
                              {rule.source || rule.table ? ` · ${rule.source || rule.table}` : ""}
                            </span>
                          </div>
                          <RuleStateBadge state={ruleStateOf(rule)} />
                        </div>
                        <RuleOutcomes metrics={rule} />
                        <RuleDiagnosis metrics={rule} />
                      </li>
                    ))}
                  </ul>
                  <p className="text-xs text-text-tertiary">
                    {rules.some((rule) => unansweredOf(rule) > 0)
                      ? t("execution.hitRateHintUnanswered")
                      : t("execution.hitRateHint")}
                  </p>
                </>
              )}
            </div>
          </Card>

          <Card>
            <div className="space-y-3">
              <h2 className="text-sm font-semibold">{t("execution.queries")}</h2>
              {activityUnread ? (
                <LoadFailure
                  title={t("readiness.failuresUnread")}
                  onRetry={() => void activity.refetch()}
                  busy={activity.isInitialLoading || activity.isRefreshing}
                />
              ) : !a ? (
                <p className="text-sm text-text-tertiary">{t("loading")}</p>
              ) : entries.length === 0 ? (
                <p className="text-sm text-text-tertiary">
                  {onlyFailures ? t("execution.noFailures") : t("execution.noQueries")}
                </p>
              ) : (
                <ul className="divide-y divide-border">
                  {entries.map((e, i) => (
                    <li
                      key={`${e.ts}-${i}`}
                      className="flex items-start gap-3 py-2"
                      data-testid={`activity-${i}`}
                    >
                      {e.ok ? (
                        <CheckCircleIcon size={16} className="mt-0.5 shrink-0 text-success-500" aria-hidden />
                      ) : (
                        <XCircleIcon size={16} className="mt-0.5 shrink-0 text-danger-500" aria-hidden />
                      )}
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="sr-only">
                            {t(e.ok ? "execution.answered" : "execution.failed")}
                          </span>
                          <span className="break-all font-mono text-sm">{e.rule_id ?? "-"}</span>
                          <Badge variant="default">
                            {t(`execution.kind.${e.kind}`, { defaultValue: e.kind })}
                          </Badge>
                          {e.enricher && <span className="text-xs text-text-tertiary">{e.enricher}</span>}
                          {e.source && <span className="text-xs text-text-tertiary">· {e.source}</span>}
                        </div>
                        {!e.ok && <FailureReason entry={e} />}
                        <p className="mt-0.5 text-xs text-text-tertiary">
                          <Ago value={e.ts * 1000} />
                          {e.entries != null && ` · ${t("execution.entries", { count: e.entries })}`}
                          {e.keys != null && ` · ${t("execution.keys", { count: e.keys })}`}
                          {e.latency_ms != null && ` · ${formatNumber(Math.round(e.latency_ms))} ms`}
                        </p>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
              <p className="text-xs text-text-tertiary">{t("execution.queriesHint")}</p>
            </div>
          </Card>
        </>
      )}

      {/* Não é ruído: o log vive em Redis com janela curta, e alguém vai abrir
          esta aba na segunda-feira procurando o erro de sexta. */}
      <Notice variant="info" title={t("execution.retentionTitle")}>
        {t("execution.retentionBody")}{" "}
        <a
          href={DOCS.enrichment}
          className="rounded underline hover:no-underline focus-ring"
          target="_blank"
          rel="noopener noreferrer"
        >
          {t("execution.guide")}
        </a>
      </Notice>
    </div>
  )
}

export default ExecutionPanel
