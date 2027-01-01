import type React from "react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom"
import { ArrowLeftIcon, HistoryIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { PolicyRuleEditor } from "@/components/enrichment/PolicyRuleEditor"
import { PolicyDiff } from "@/components/enrichment/PolicyDiff"
import { PolicyHistory } from "@/components/enrichment/PolicyHistory"
import { DryRunPanel } from "@/components/enrichment/DryRunPanel"
import { LoadFailure } from "@/components/enrichment/LoadFailure"
import { StaleBaseNotice } from "@/components/enrichment/StaleBaseNotice"
import { RuleSummary } from "@/components/enrichment/ruleSummary"
import { useCatalogText } from "@/components/enrichment/catalogText"
import {
  describeError,
  ruleProblemsOf,
  staleBaseOf,
  type RuleProblem,
} from "@/components/enrichment/enrichmentErrors"
import { newRuleFromSearch } from "@/components/enrichment/newRule"
import { useOrgName } from "@/components/enrichment/orgScope"
import { clearDraft, readDraft, writeDraft } from "@/components/enrichment/policyDraft"
import { sameRules } from "@/components/enrichment/ruleDiff"
import { blankRule, nextRuleId } from "@/components/enrichment/ruleShape"
import { DuplicatePolicyModal } from "@/components/enrichment/DuplicatePolicyModal"
import { EnrichmentPolicyTemplatePanel } from "@/ee/enrichmentPolicySlots"
import { usePlatform } from "@/contexts/PlatformContext"
import { useBreadcrumbLabel } from "@/hooks/useBreadcrumbLabel"
import * as api from "@/services/api"
import type {
  EnricherCatalogItem,
  EnrichmentPolicy,
  EnrichmentPolicyVersion,
  EnrichmentReadinessStep,
  EnrichmentRule,
  EnrichmentSourceOption,
  EnrichmentTable,
} from "@/services/api"

/**
 * Editor de política em PÁGINA, não em modal.
 *
 * O modal anterior acumulava quatro responsabilidades — ligar/desligar, editar
 * regras, testar e histórico com rollback — e rolava por três telas. Três
 * consequências, todas caras:
 *
 * 1. **Sem URL.** Não dava para mandar "olha esta política" para um colega, e
 *    recarregar a página voltava para a lista.
 * 2. **Sem rascunho.** Fechar sem querer perdia tudo o que estava escrito, e o
 *    modal fechava com clique fora e com Esc.
 * 3. **Sem diff.** Publicar SUBSTITUI a lista inteira de regras. O editor abre
 *    hidratado da versão vigente justamente por isso, mas nada dizia o que a
 *    publicação ia mudar — o operador descobria pelo comportamento em produção.
 *
 * O editor de regras em si (`PolicyRuleEditor`) foi mantido: ele já resolve os
 * erros silenciosos da DSL (caminho de chave sugerido a partir dos mappings
 * ativos, prefixo de destino fixo, gate que compila e nunca casa). Trocá-lo
 * seria refazer trabalho bom para ganhar aparência.
 */

/** Uma versão publicada, com as regras dela. `id: null` = nada publicado. */
interface Snapshot {
  id: string | null
  number: number | null
  /** `null` = não deu para ler: a tela não pode inventar a comparação. */
  rules: EnrichmentRule[] | null
}

const NOTHING: Snapshot = { id: null, number: null, rules: [] }

/** O que o editor oferece para escolher. Falha à parte das regras. */
interface Options {
  enrichers: EnricherCatalogItem[]
  tables: EnrichmentTable[]
  sources: EnrichmentSourceOption[]
}

type Pending =
  | { kind: "rollback"; version: EnrichmentPolicyVersion }
  | { kind: "load"; version: EnrichmentPolicyVersion }
  | { kind: "disable" }
  | { kind: "discard" }

export function EnrichmentPolicyPage(): React.ReactElement {
  // R3-8.1: `PolicyRuleEditor` → `JMESPathInput` (ns `mappings`) — declarar
  // aqui carrega o namespace junto da rota.
  const { t } = useTranslation(["enrichment", "mappings"])
  const { id: policyId = "" } = useParams()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const { organizations } = usePlatform()
  const orgName = useOrgName(organizations)
  const catalog = useCatalogText()

  const [policy, setPolicy] = useState<EnrichmentPolicy | null>(null)
  /** Política que já vale nesta organização, quando não é esta. */
  const [otherActive, setOtherActive] = useState<string | null>(null)
  const [versions, setVersions] = useState<EnrichmentPolicyVersion[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [options, setOptions] = useState<Options | null>(null)
  const [optionsError, setOptionsError] = useState<string | null>(null)
  const [optionsAttempt, setOptionsAttempt] = useState(0)
  const [tableFields, setTableFields] = useState<Record<string, string[]>>({})

  /** Regras no editor. */
  const [rules, setRules] = useState<EnrichmentRule[]>([])
  /** O que vale agora, e a versão de onde o rascunho partiu. */
  const [current, setCurrent] = useState<Snapshot>(NOTHING)
  const [base, setBase] = useState<Snapshot>(NOTHING)
  const [restoredDraft, setRestoredDraft] = useState(false)

  const [keySources, setKeySources] = useState<string[]>([])
  const [keySourcesFromMappings, setKeySourcesFromMappings] = useState(false)

  const [commitMessage, setCommitMessage] = useState("")
  const [publishing, setPublishing] = useState<"publish" | "enable" | null>(null)
  const [publishError, setPublishError] = useState<{ field: "commit" | null; message: string } | null>(null)
  const [problems, setProblems] = useState<RuleProblem[]>([])
  const [done, setDone] = useState<{ title: string; body?: string } | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [pending, setPending] = useState<Pending | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  /** O que impede a política em vigor de rodar, segundo a prontidão. */
  const [blockers, setBlockers] = useState<EnrichmentReadinessStep[]>([])
  const [showHistory, setShowHistory] = useState(false)
  const [duplicateOpen, setDuplicateOpen] = useState(false)

  const commitRef = useRef<HTMLInputElement>(null)
  const resultRef = useRef<HTMLDivElement>(null)
  const publishErrorRef = useRef<HTMLDivElement>(null)

  useBreadcrumbLabel(policy?.name)

  const published = useMemo(() => current.rules ?? [], [current])
  const dirty = useMemo(() => !sameRules(rules, published), [rules, published])
  // Derivado, não lembrado: recarregar a página com um rascunho antigo cai no
  // mesmo aviso de quem levou o 409 ao publicar.
  const stale = dirty && base.id !== current.id

  const snapshot = useCallback(
    async (id: string | null, number: number | null): Promise<Snapshot> => {
      if (!id) return NOTHING
      const v = await api.getEnrichmentPolicyVersion(policyId, id)
      return { id, number: v.version_number ?? number, rules: v.rules ?? [] }
    },
    [policyId],
  )

  /** Situação da política e histórico, sem as regras. */
  const fetchStatus = useCallback(async () => {
    const policies = await api.listEnrichmentPolicies()
    const found = policies.find((p) => p.id === policyId) ?? null
    if (!found) return null
    const list = (await api.listEnrichmentPolicyVersions(found.id)) ?? []
    setPolicy(found)
    setOtherActive(
      policies.find(
        (p) => p.organization_id === found.organization_id && p.id !== found.id && p.enabled,
      )?.name ?? null,
    )
    setVersions(list)
    return { found, list }
  }, [policyId])

  /** O mesmo, mais a versão vigente. Não toca no que está sendo escrito. */
  const fetchServer = useCallback(async () => {
    const status = await fetchStatus()
    if (!status) return null
    const live = await snapshot(status.found.current_version_id ?? null, null)
    setCurrent(live)
    return { ...status, live }
  }, [fetchStatus, snapshot])

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const server = await fetchServer()
      if (!server) {
        setPolicy(null)
        setError(t("policies.page.notFound"))
        return
      }
      const { live, list } = server
      const draft = readDraft(policyId)
      if (!draft || sameRules(draft.rules, live.rules ?? [])) {
        if (draft) clearDraft(policyId)
        setRules(live.rules ?? [])
        setBase(live)
        setCommitMessage("")
        setRestoredDraft(false)
        return
      }
      // O rascunho volta mesmo quando a versão vigente já é outra: o aviso de
      // conflito mostra o que mudou e a pessoa decide. Apagar aqui jogava fora
      // trabalho sem dizer nada.
      setRules(draft.rules)
      setCommitMessage(draft.commitMessage ?? "")
      setRestoredDraft(true)
      if (draft.baseVersionId === live.id) {
        setBase(live)
      } else {
        const number = list.find((v) => v.id === draft.baseVersionId)?.version_number ?? null
        setBase(
          await snapshot(draft.baseVersionId, number).catch(() => ({
            id: draft.baseVersionId,
            number,
            rules: null,
          })),
        )
      }
    } catch (err) {
      setError(describeError(err, t))
    } finally {
      setLoading(false)
    }
  }, [policyId, fetchServer, snapshot, t])

  useEffect(() => {
    void load()
  }, [load])

  const organizationId = policy?.organization_id ?? null

  // As opções vêm da organização DA POLÍTICA: um admin global editando a
  // política do cliente X não pode escolher a tabela do cliente Y.
  useEffect(() => {
    if (organizationId == null) return
    let cancelled = false
    setOptionsError(null)
    Promise.all([
      api.listEnrichers(),
      api.listEnrichmentTables(),
      api.listEnrichmentSourceOptions({ organization_id: organizationId }),
    ])
      .then(([enrichers, tables, sources]) => {
        if (cancelled) return
        setOptions({
          enrichers: enrichers ?? [],
          tables: (tables ?? []).filter((tb) => tb.organization_id === organizationId),
          sources: sources ?? [],
        })
      })
      .catch((err) => {
        if (!cancelled) setOptionsError(describeError(err, t))
      })
    return () => {
      cancelled = true
    }
  }, [organizationId, optionsAttempt, t])

  useEffect(() => {
    if (organizationId == null) return
    let cancelled = false
    api
      .listEnrichmentKeySources({ organization_id: organizationId })
      .then((res) => {
        if (cancelled) return
        setKeySources(res.suggestions.map((s) => s.path))
        setKeySourcesFromMappings(res.from_active_mappings)
      })
      .catch(() => {
        if (!cancelled) {
          setKeySources([])
          setKeySourcesFromMappings(false)
        }
      })
    return () => {
      cancelled = true
    }
  }, [organizationId])

  // Colunas reais das tabelas citadas, para sugerir e conferir o "campo do
  // resultado". Uma leitura por tabela, só das que aparecem nas regras.
  const askedFields = useRef(new Set<string>())
  useEffect(() => {
    for (const name of new Set(rules.map((r) => r.table))) {
      const table = options?.tables.find((tb) => tb.name === name)
      if (!table?.current_version_id || askedFields.current.has(table.id)) continue
      askedFields.current.add(table.id)
      void (async () => {
        try {
          const res = await api.getEnrichmentTableFields(table.id)
          if (res?.fields) setTableFields((prev) => ({ ...prev, [table.name]: res.fields }))
        } catch {
          // Sem a lista só some a sugestão; a próxima abertura tenta de novo.
          askedFields.current.delete(table.id)
        }
      })()
    }
  }, [rules, options])

  const editRules = useCallback(
    (next: EnrichmentRule[]) => {
      // O erro do servidor fala da regra como ela estava: editou, não vale mais.
      setProblems((prev) =>
        prev.filter((p) => p.ruleIndex != null && next[p.ruleIndex] === rules[p.ruleIndex]),
      )
      setDone(null)
      setRules(next)
    },
    [rules],
  )

  const focusRule = useCallback((index: number, invalid = false) => {
    requestAnimationFrame(() => {
      const card = document.getElementById(`rule-${index}`)
      const field = invalid ? card?.querySelector<HTMLElement>('[aria-invalid="true"]') : null
      const target = field ?? card
      target?.focus({ preventScroll: true })
      target?.scrollIntoView?.({ block: "center" })
    })
  }, [])

  // `?add=` (próximo passo depois da tabela ou da fonte) e `?rule=` (atalho da
  // visão geral). Consumidos uma vez e tirados do endereço: recarregar a página
  // não pode criar a mesma regra de novo.
  const wanted = searchParams.get("rule")
  const addition = searchParams.get("add")
  // O roteador troca o endereço com prioridade menor que o estado da página:
  // sem a marca, este efeito rodaria de novo com o pedido já atendido.
  const servedRequest = useRef<string | null>(null)
  useEffect(() => {
    if (loading || !policy || !options || (!wanted && !addition)) return
    const request = `${policy.id}?${searchParams.toString()}`
    if (servedRequest.current === request) return
    servedRequest.current = request
    const add = newRuleFromSearch(searchParams)
    if (add) {
      const enricher = options.enrichers.find((e) => e.name === add.enricher)
      if (enricher) {
        const rule = blankRule(nextRuleId(rules, t("policies.versions.newRuleId")), enricher, options)
        setRules([
          ...rules,
          { ...rule, table: add.table ?? rule.table, source: add.source ?? rule.source },
        ])
        focusRule(rules.length)
      }
    } else {
      const index = rules.findIndex((r) => r.id === wanted)
      if (index >= 0) focusRule(index)
      else setActionError(t("policies.page.ruleNotFound", { rule: wanted }))
    }
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        for (const key of ["rule", "add", "table", "source"]) next.delete(key)
        return next
      },
      { replace: true },
    )
  }, [loading, policy, options, wanted, addition, searchParams, rules, t, focusRule, setSearchParams])

  // Grava o rascunho a cada mudança. Em efeito e com guarda de "sujo": gravar
  // um rascunho idêntico ao publicado faria a página anunciar alterações que
  // não existem toda vez que ela abrisse.
  useEffect(() => {
    if (!policy || loading) return
    if (dirty) {
      writeDraft(policy.id, {
        rules,
        baseVersionId: base.id,
        commitMessage,
        savedAt: Date.now(),
      })
    } else {
      clearDraft(policy.id)
      setRestoredDraft(false)
    }
  }, [rules, commitMessage, dirty, policy, loading, base])

  /** Aplica uma versão no editor e passa a trabalhar sobre ela. */
  function startFrom(version: Snapshot) {
    setRules(version.rules ?? [])
    setBase(version)
    setProblems([])
    setPublishError(null)
    setCommitMessage("")
    setRestoredDraft(false)
    clearDraft(policyId)
  }

  function announce(title: string, body?: string) {
    setDone({ title, body })
    // O botão usado some ou desabilita depois da ação; sem isto o foco vai para
    // o <body> e o teclado recomeça do topo.
    requestAnimationFrame(() => resultRef.current?.focus())
  }

  const nextVersion = Math.max(0, current.number ?? 0, ...versions.map((v) => v.version_number)) + 1

  // "Em vigor" sozinho mentia: sem o cache dedicado, por exemplo, a política
  // publicada não consulta nada, e só a visão geral dizia isso.
  const activeOrgId = policy?.is_active ? policy.organization_id : null
  useEffect(() => {
    let alive = true
    setBlockers([])
    if (activeOrgId == null) return
    void (async () => {
      try {
        const readiness = await api.getEnrichmentReadiness({ organization_id: activeOrgId })
        if (alive) setBlockers(readiness?.steps.filter((step) => step.blocking) ?? [])
      } catch {
        // Complemento: sem a prontidão, o editor continua valendo.
      }
    })()
    return () => {
      alive = false
    }
  }, [activeOrgId, current.id])

  async function publish(mode: "publish" | "enable", baseId: string | null = base.id) {
    if (!policy || !dirty) return
    setPublishError(null)
    setProblems([])
    setDone(null)
    setActionError(null)
    if (rules.length === 0) {
      setPublishError({ field: null, message: t("policies.versions.rulesEmpty") })
      return
    }
    if (!commitMessage.trim()) {
      setPublishError({ field: "commit", message: t("tables.versions.commitMessageRequired") })
      commitRef.current?.focus()
      return
    }
    setPublishing(mode)
    try {
      const result = await api.commitEnrichmentPolicyVersion(policy.id, {
        rules,
        commit_message: commitMessage.trim(),
        base_version_id: baseId,
      })
      // O que acabou de ser publicado vira a base, e o rascunho deixa de
      // existir: mantê-lo faria a página anunciar alterações pendentes segundos
      // depois de publicá-las.
      const live: Snapshot = { id: result.id, number: result.version_number ?? null, rules }
      setCurrent(live)
      setBase(live)
      clearDraft(policy.id)
      setRestoredDraft(false)
      setCommitMessage("")
      const count = result.summary?.rule_count ?? rules.length
      let title = t("policies.versions.publishedVersion", { version: live.number ?? nextVersion })
      if (mode === "enable") {
        try {
          await api.setEnrichmentPolicyEnabled(policy.id, true)
          title = t("policies.versions.publishedAndEnabled", { version: live.number ?? nextVersion })
        } catch (err) {
          // Publicou e não ligou: dizer só "erro" faria a pessoa publicar de novo.
          setActionError(t("policies.versions.publishedNotEnabled", { reason: describeError(err, t) }))
        }
      }
      announce(
        title,
        mode === "publish" && !policy.enabled
          ? t("policies.versions.publishedStillOff", { count })
          : t("policies.versions.publishedDetail", { count }),
      )
      // Falhar aqui não desfaz a publicação, e não pode parecer que desfez.
      await fetchStatus().catch(() => undefined)
    } catch (err) {
      if (staleBaseOf(err)) {
        // O aviso sai do próprio estado: a base daqui não é mais a vigente.
        await fetchServer().catch(() => setActionError(describeError(err, t)))
        requestAnimationFrame(() => resultRef.current?.focus())
        return
      }
      const found = ruleProblemsOf(err)
      setProblems(found)
      const first = found.find((p) => p.ruleIndex != null)
      // O campo culpado já diz a causa; aqui fica só o resumo, ou o leitor de
      // tela ouve a mesma frase duas vezes.
      setPublishError({
        field: null,
        message: first
          ? t("policies.page.notPublished", { count: found.length })
          : describeError(err, t),
      })
      if (first?.ruleIndex != null) focusRule(first.ruleIndex, true)
      // O botão ficou desabilitado durante o envio e perdeu o foco.
      else requestAnimationFrame(() => publishErrorRef.current?.focus())
    } finally {
      setPublishing(null)
    }
  }

  async function act(id: string, run: () => Promise<void>) {
    setBusy(id)
    setActionError(null)
    setDone(null)
    try {
      await run()
    } catch (err) {
      const changed = staleBaseOf(err)
      if (changed) await fetchServer().catch(() => undefined)
      setActionError(
        changed ? t("conflict.rollback", { version: changed.versionNumber }) : describeError(err, t),
      )
      requestAnimationFrame(() => resultRef.current?.focus())
    } finally {
      setBusy(null)
      setPending(null)
    }
  }

  const setEnabled = (enabled: boolean) =>
    act("enabled", async () => {
      await api.setEnrichmentPolicyEnabled(policyId, enabled)
      await fetchServer()
      announce(t(enabled ? "policies.versions.enabledDone" : "policies.versions.disabledDone"))
    })

  const rollback = (version: EnrichmentPolicyVersion) =>
    act(version.id, async () => {
      const wasDirty = dirty
      await api.rollbackEnrichmentPolicy(policyId, version.id, current.id)
      const server = await fetchServer()
      // Reverter foi decisão de quem está aqui: o rascunho continua, agora
      // comparado com a versão que voltou a valer.
      if (server && wasDirty) setBase(server.live)
      else if (server) startFrom(server.live)
      announce(t("policies.versions.rolledBack", { version: version.version_number }))
    })

  const loadVersion = (version: EnrichmentPolicyVersion) =>
    act(version.id, async () => {
      const v = await api.getEnrichmentPolicyVersion(policyId, version.id)
      setRules(v.rules ?? [])
      setBase(current)
      setProblems([])
      setShowHistory(false)
      announce(
        t("policies.versions.loaded", { version: version.version_number }),
        t("policies.versions.loadedBody"),
      )
    })

  function confirmPending() {
    if (!pending) return
    if (pending.kind === "rollback") void rollback(pending.version)
    else if (pending.kind === "load") void loadVersion(pending.version)
    else if (pending.kind === "disable") void setEnabled(false)
    else {
      startFrom(current)
      setPending(null)
    }
  }

  if (loading) return <SkeletonCard />
  if (error || !policy) {
    return (
      <ErrorState
        title={t("errorTitle")}
        message={error ?? t("policies.page.notFound")}
        onRetry={() => void load()}
      />
    )
  }

  const org = orgName(policy.organization_id)
  const enrichers = (options?.enrichers ?? []).map((e) => ({ ...e, label: catalog.label(e) }))
  const versionOf = (id: string | null) => versions.find((v) => v.id === id)
  const live = versionOf(current.id)
  const canEnable = !policy.enabled && !otherActive

  function pendingTexts(): { title: string; body: string; confirm: string } | null {
    if (!pending) return null
    if (pending.kind === "rollback") {
      const version = pending.version.version_number
      return {
        title: t("policies.versions.rollbackTitle", { version }),
        body: t(
          policy?.enabled ? "policies.versions.rollbackBody" : "policies.versions.rollbackBodyOff",
          { version, current: current.number, org },
        ),
        confirm: t("policies.versions.rollbackConfirm", { version }),
      }
    }
    if (pending.kind === "load") {
      const version = pending.version.version_number
      return {
        title: t("policies.versions.loadTitle", { version }),
        body: t("policies.versions.loadBody"),
        confirm: t("policies.versions.loadConfirm", { version }),
      }
    }
    if (pending.kind === "disable") {
      return {
        title: t("policies.versions.disableTitle", { name: policy?.name }),
        body: t("policies.versions.disableBody", { org }),
        confirm: t("policies.versions.disable"),
      }
    }
    return {
      title: t("policies.page.discardDraft"),
      body: t("policies.page.discardBody"),
      confirm: t("policies.page.discardDraft"),
    }
  }

  const texts = pendingTexts()

  return (
    <div className="min-w-0 space-y-4 pb-6">
      <PageHeader
        title={policy.name}
        description={policy.description ?? t("policies.page.subtitle", { org })}
        actions={
          <>
            {/* A organização aparece sempre, e não só quando falta descrição:
                políticas de clientes diferentes costumam ter o mesmo nome. */}
            <Badge variant="default" data-testid="policy-organization">{org}</Badge>
            <Badge variant={policy.is_active ? "success" : policy.enabled ? "warning" : "default"}>
              {policy.is_active
                ? t("policies.active")
                : policy.enabled
                  ? t("policies.shadowed")
                  : t("policies.disabled")}
            </Badge>
            {base.number != null && (
              <Badge variant="default" data-testid="editing-from-version">
                {t("policies.versions.editingFrom", { version: base.number })}
              </Badge>
            )}
            {dirty && (
              <Badge variant="warning" data-testid="unpublished-badge">
                {t("policies.page.unpublished")}
              </Badge>
            )}
            <Button
              variant={policy.enabled ? "outline" : "primary"}
              loading={busy === "enabled"}
              disabled={!policy.enabled && !policy.current_version_id}
              onClick={() => (policy.enabled ? setPending({ kind: "disable" }) : void setEnabled(true))}
            >
              {policy.enabled ? t("policies.versions.disable") : t("policies.versions.enable")}
            </Button>
            <Button
              variant="secondary"
              aria-expanded={showHistory}
              onClick={() => setShowHistory((v) => !v)}
              leftIcon={<HistoryIcon size={16} />}
            >
              {t("policies.page.history", { count: versions.length })}
            </Button>
            {organizations.length > 1 && (
              <Button variant="secondary" onClick={() => setDuplicateOpen(true)}>
                {t("policies.duplicate.action")}
              </Button>
            )}
            <Button
              variant="ghost"
              onClick={() => navigate("/enrichment/policies")}
              leftIcon={<ArrowLeftIcon size={16} />}
            >
              {t("policies.page.back")}
            </Button>
          </>
        }
      />

      <div ref={resultRef} tabIndex={-1} className="space-y-2 rounded focus-ring empty:hidden">
        {actionError && <Notice variant="danger" title={actionError} announce="action" />}
        {done && (
          <Notice variant="success" title={done.title} onDismiss={() => setDone(null)}>
            {done.body}
          </Notice>
        )}
        {stale && (
          <StaleBaseNotice
            title={
              current.number != null
                ? t("conflict.policyTitle", { version: current.number })
                : t("conflict.policyGone")
            }
            author={live?.author}
            createdAt={live?.created_at}
            message={live?.commit_message}
            changes={
              base.rules && current.rules ? (
                <PolicyDiff
                  published={base.rules}
                  draft={current.rules}
                  label={t("conflict.policyChanges", { version: current.number })}
                />
              ) : null
            }
            reloadLabel={t("conflict.policyReload", { version: current.number })}
            reloadConfirm={t("conflict.policyReloadConfirm")}
            onReload={() => startFrom(current)}
            overwriteLabel={t("conflict.overwrite")}
            overwriteConfirm={t("conflict.policyOverwriteConfirm", {
              version: current.number,
              author: live?.author ?? t("conflict.someone"),
            })}
            onOverwrite={() => publish("publish", current.id)}
            busy={publishing !== null}
          />
        )}
      </div>
      {restoredDraft && !stale && (
        // Sem dizer isto, o operador acha que está vendo o que está em
        // produção — e publica um rascunho que ele já tinha esquecido.
        <Notice variant="info" title={t("policies.page.draftRestoredTitle")}>
          {t("policies.page.draftRestoredBody")}
        </Notice>
      )}
      {blockers.length > 0 && (
        <Notice variant="danger" title={t("policies.page.activeBlocked")} data-testid="active-blocked">
          <ul className="list-disc space-y-0.5 pl-4">
            {blockers.map((step) => (
              <li key={step.key}>
                {step.title}: {step.detail}
              </li>
            ))}
          </ul>
          <Link to="/enrichment" className="mt-1 inline-block rounded underline focus-ring">
            {t("policies.page.activeBlockedLink")}
          </Link>
        </Notice>
      )}
      {!policy.current_version_id && (
        <Notice variant="warning" title={t("policies.versions.needsVersionToEnable")} />
      )}
      {policy.enabled && !policy.is_active && (
        <Notice variant="warning" title={t("policies.versions.shadowedNow")} />
      )}
      {optionsError && (
        <LoadFailure
          title={t("policies.page.optionsFailed", { reason: optionsError })}
          onRetry={() => setOptionsAttempt((n) => n + 1)}
        />
      )}

      {showHistory && (
        <PolicyHistory
          versions={versions}
          busyId={busy}
          onLoad={(version) => (dirty ? setPending({ kind: "load", version }) : void loadVersion(version))}
          onRollback={(version) => setPending({ kind: "rollback", version })}
        />
      )}

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1fr)_400px]">
        <Card className="min-w-0">
          <div className="space-y-3 p-3 sm:p-4">
            {/* Índice das regras. Com quatro ou mais, rolar o formulário para
                achar "aquela do hash" é o que consome o tempo; aqui a lista
                inteira cabe em quatro linhas legíveis e leva ao cartão certo. */}
            {rules.length > 2 && (
              <div className="rounded-lg border border-border p-3">
                <p className="mb-2 text-xs font-semibold uppercase tracking-wide text-text-tertiary">
                  {t("policies.page.ruleIndex", { count: rules.length })}
                </p>
                <ul className="space-y-1.5">
                  {rules.map((r, i) => (
                    <li key={`idx-${r.id}-${i}`} className="flex min-w-0 flex-wrap items-baseline gap-2 break-words">
                      <a
                        href={`#rule-${i}`}
                        className="rounded font-mono text-xs text-stage-enrich hover:underline focus-ring"
                        onClick={(e) => {
                          e.preventDefault()
                          focusRule(i)
                        }}
                      >
                        {r.id}
                      </a>
                      <RuleSummary rule={r} enrichers={enrichers} />
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {/* Sem as opções o editor afirmaria que as tabelas citadas não
                existem; a falha já está avisada acima. */}
            {options ? (
              <PolicyRuleEditor
                rules={rules}
                enrichers={enrichers}
                tables={options.tables}
                sources={options.sources}
                tableFields={tableFields}
                problems={problems}
                keySources={keySources}
                keySourcesFromMappings={keySourcesFromMappings}
                onChange={editRules}
              />
            ) : optionsError ? null : (
              <SkeletonCard />
            )}
          </div>
        </Card>

        <div className="min-w-0 space-y-4">
          <DryRunPanel policy={policy} rules={rules} />
        </div>
      </div>

      {/* Seam Enterprise: na Community isto aponta o "copiar para outra
          organização"; no build EE vira o painel do modelo da matriz. */}
      <EnrichmentPolicyTemplatePanel
        policy={policy}
        organizations={organizations}
        onChanged={() => void load()}
      />

      <DuplicatePolicyModal
        open={duplicateOpen}
        policy={policy}
        organizations={organizations}
        onClose={() => setDuplicateOpen(false)}
        onDuplicated={(created) => {
          setDuplicateOpen(false)
          // Leva direto à cópia: ela nasce desabilitada e sem contexto local,
          // então parar na política de origem esconderia o passo que falta.
          navigate(`/enrichment/policies/${created.id}`)
        }}
      />

      {/* Rodapé: o diff e a publicação ficam à vista, porque a decisão de
          publicar depende de enxergar o que muda.
          LAY-16: `sticky bottom-0` em vez de `fixed`, que cobria o menu lateral.
          Só gruda quando sobra altura: em zoom de 200% ou no celular ele tomava
          um quarto da tela e tapava o campo em foco. */}
      <form
        onSubmit={(e) => {
          e.preventDefault()
          void publish("publish")
        }}
        noValidate
        data-sticky-footer
        data-testid="publish-bar"
        className="bottom-0 z-20 -mx-4 border-t border-border bg-surface-secondary/95 px-4 py-3 backdrop-blur sm:-mx-6 sm:px-6 [@media(min-width:768px)_and_(min-height:640px)]:sticky"
      >
        <div className="mx-auto max-w-[1600px] space-y-2">
          {publishError && publishError.field === null && (
            <div ref={publishErrorRef} tabIndex={-1} className="rounded-md focus-ring">
              <Notice variant="danger" title={publishError.message} announce="action">
                {problems.length > 1 ? (
                  <ul className="list-disc space-y-0.5 pl-4">
                    {problems.map((p, i) => (
                      <li key={`${p.ruleIndex}-${p.field}-${i}`}>{p.message}</li>
                    ))}
                  </ul>
                ) : null}
              </Notice>
            </div>
          )}
          <div className="flex flex-wrap items-center gap-3">
            {current.rules ? <PolicyDiff published={published} draft={rules} /> : null}
            <div className="min-w-0 flex-1 basis-60">
              <Input
                ref={commitRef}
                aria-label={t("tables.versions.commitMessage")}
                value={commitMessage}
                onChange={(e) => {
                  setCommitMessage(e.target.value)
                  if (publishError?.field === "commit") setPublishError(null)
                }}
                placeholder={t("tables.versions.commitMessagePlaceholder")}
                error={publishError?.field === "commit" ? publishError.message : undefined}
              />
            </div>
            <Button
              type="button"
              variant="outline"
              disabled={!dirty || publishing !== null}
              onClick={() => setPending({ kind: "discard" })}
            >
              {t("policies.page.discardDraft")}
            </Button>
            <Button
              type="submit"
              variant={canEnable ? "outline" : "primary"}
              loading={publishing === "publish"}
              disabled={!dirty || stale || publishing !== null}
            >
              {canEnable
                ? t("policies.page.publishOnly", { version: nextVersion })
                : t("policies.page.publishVersion", { version: nextVersion })}
            </Button>
            {canEnable && (
              // Fora do submit de propósito: Enter na mensagem não pode ligar a
              // política de um cliente.
              <Button
                type="button"
                variant="primary"
                loading={publishing === "enable"}
                disabled={!dirty || stale || publishing !== null}
                onClick={() => void publish("enable")}
              >
                {t("policies.page.publishAndEnable", { version: nextVersion })}
              </Button>
            )}
          </div>
          {!policy.enabled && otherActive ? (
            <p className="text-xs text-text-tertiary">
              {t("policies.page.otherActive", { name: otherActive })}
            </p>
          ) : null}
        </div>
      </form>

      <ConfirmDialog
        open={pending !== null}
        title={texts?.title ?? ""}
        description={texts?.body}
        confirmLabel={texts?.confirm}
        confirmVariant={pending?.kind === "rollback" || pending?.kind === "load" ? "primary" : "danger"}
        loading={busy !== null}
        onConfirm={confirmPending}
        onClose={() => setPending(null)}
      />
    </div>
  )
}

export default EnrichmentPolicyPage
