import type React from "react"
import { useCallback, useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { useNavigate, useParams, useSearchParams } from "react-router-dom"
import { PlusIcon, RefreshCcwIcon, SparklesIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Button } from "@/components/ui/Button/Button"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { Tabs, TabsList, TabsTrigger, TabsPanel } from "@/components/ui/Tabs/Tabs"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { CreatePolicyModal } from "@/components/enrichment/CreatePolicyModal"
import { CreateTableModal } from "@/components/enrichment/CreateTableModal"
import { describeError } from "@/components/enrichment/enrichmentErrors"
import { ExecutionPanel } from "@/components/enrichment/ExecutionPanel"
import { NextStep } from "@/components/enrichment/NextStep"
import { PoliciesList } from "@/components/enrichment/PoliciesList"
import { ReadinessPanel } from "@/components/enrichment/ReadinessPanel"
import { SourceFormModal } from "@/components/enrichment/SourceFormModal"
import { SourcesTable } from "@/components/enrichment/SourcesTable"
import { TablesTable } from "@/components/enrichment/TablesTable"
import { TableVersionsModal } from "@/components/enrichment/TableVersionsModal"
import { useCatalogText } from "@/components/enrichment/catalogText"
import {
  type EnrichmentTab,
  enrichmentTabPath,
  isEnrichmentTab,
} from "@/components/enrichment/enrichmentTabs"
import { newRulePath, type NewRule } from "@/components/enrichment/newRule"
import { inScope, useOrgName } from "@/components/enrichment/orgScope"
import { TileGallery } from "@/components/shared/TileGallery"
import { usePlatform } from "@/contexts/PlatformContext"
import { useAsyncResource, type AsyncResourceState } from "@/hooks/useAsyncResource"
import { numberParam, stringParam, useUrlState } from "@/hooks/useUrlState"
import {
  deleteEnrichmentSource,
  deleteEnrichmentTable,
  testEnrichmentSource,
  listEnrichers,
  listEnrichmentPolicies,
  listEnrichmentSources,
  listEnrichmentTables,
  type EnrichmentSource,
  type EnrichmentTable,
} from "@/services/api"

const LIST_SCHEMA = {
  q: stringParam(),
  filter: stringParam("all"),
  page: numberParam(1, { min: 1, integer: true }),
}

/**
 * Enriquecimento em stream (ADR-LOCAL-0002).
 *
 * O catálogo é 100% PLUGIN-DRIVEN: tudo o que a galeria mostra vem de
 * `GET /collectors/enrichment/enrichers`, que por sua vez lê o registry do
 * backend. Adicionar uma fonte de enriquecimento não toca esta tela.
 *
 * O único device visual próprio é o selo de EGRESSO. Ele não é decoração: diz se
 * um indicador do ambiente do cliente (um IP, um hash) SAI para um terceiro. É
 * consentimento de privacidade, e por isso aparece no card, não escondido num
 * formulário de configuração.
 *
 * Cada lista carrega e falha sozinha: um erro em Fontes não pode esconder a
 * prontidão. O filtro de organização do topo vale para todas as abas.
 */
export function EnrichmentPage(): React.ReactElement {
  const { t } = useTranslation("enrichment")
  const catalog = useCatalogText()
  const { organizations, selectedOrgId } = usePlatform()
  const orgName = useOrgName(organizations)
  const navigate = useNavigate()
  // A aba vive na URL (`/enrichment/<aba>`), não em estado local: recarregar,
  // voltar do editor ou colar o link precisa cair no mesmo lugar. Antes a aba
  // era `useState` e `/enrichment/policies` — que a trilha de navegação do
  // editor oferece como link — caía no 404 da SPA.
  const { tab: tabParam } = useParams<{ tab?: string }>()
  const [searchParams] = useSearchParams()
  const tab: EnrichmentTab = isEnrichmentTab(tabParam) ? tabParam : "overview"
  const setTab = useCallback(
    (next: EnrichmentTab) =>
      navigate(enrichmentTabPath(next), { state: { preserveFocus: true } }),
    [navigate],
  )
  // `?tab=` é o formato antigo (links já salvos, versões anteriores da
  // prontidão). Normaliza para a rota com `replace`, para o Voltar não repetir.
  // Segmento que não é aba volta para a visão geral em vez de mostrar uma aba
  // fantasma.
  const legacyTab = searchParams.get("tab")
  useEffect(() => {
    if (isEnrichmentTab(legacyTab)) {
      navigate(enrichmentTabPath(legacyTab), { replace: true })
    } else if (tabParam !== undefined && !isEnrichmentTab(tabParam)) {
      navigate("/enrichment", { replace: true })
    }
  }, [legacyTab, tabParam, navigate])

  // Busca, filtro e página da lista aberta. Trocar de aba troca o caminho, e
  // com ele a query: cada lista começa sem o filtro da outra.
  const [listState, setListState] = useUrlState(LIST_SCHEMA)
  const listProps = { listState, onListStateChange: setListState }

  const enrichersRes = useAsyncResource(() => listEnrichers(), [])
  const policiesRes = useAsyncResource(() => listEnrichmentPolicies(), [])
  const sourcesRes = useAsyncResource(() => listEnrichmentSources(), [])
  const tablesRes = useAsyncResource(() => listEnrichmentTables(), [])

  const enrichers = useMemo(() => enrichersRes.data ?? [], [enrichersRes.data])
  const allPolicies = useMemo(() => policiesRes.data ?? [], [policiesRes.data])
  const policies = useMemo(
    () => allPolicies.filter((p) => inScope(p, selectedOrgId)),
    [allPolicies, selectedOrgId],
  )
  const sources = useMemo(
    () => (sourcesRes.data ?? []).filter((s) => inScope(s, selectedOrgId)),
    [sourcesRes.data, selectedOrgId],
  )
  const tables = useMemo(
    () => (tablesRes.data ?? []).filter((tb) => inScope(tb, selectedOrgId)),
    [tablesRes.data, selectedOrgId],
  )

  //: Incrementado pelo "Atualizar" do cabeçalho. Faz o comando alcançar os
  //: painéis que têm carregamento próprio, sem duplicar o botão na tela.
  const [refreshToken, setRefreshToken] = useState(0)
  //: Organização escolhida nos painéis de UMA organização quando o topo está em
  //: "todas". Mora aqui para valer na visão geral e na execução.
  const [pickedOrgId, setPickedOrgId] = useState<number | null>(null)

  // ── Modais ──────────────────────────────────────────────────────────────
  const [createTable, setCreateTable] = useState<{ matchMode?: "exact" | "cidr" } | null>(null)
  const [tableOpen, setTableOpen] = useState<EnrichmentTable | null>(null)
  const [tableToDelete, setTableToDelete] = useState<EnrichmentTable | null>(null)
  const [sourceForm, setSourceForm] = useState<{
    source: EnrichmentSource | null
    enricher?: string
  } | null>(null)
  const [sourceToDelete, setSourceToDelete] = useState<EnrichmentSource | null>(null)
  const [createPolicy, setCreatePolicy] = useState<{
    organizationId?: number
    rule?: NewRule
  } | null>(null)

  const [testingSourceId, setTestingSourceId] = useState<string | null>(null)
  const [testErrors, setTestErrors] = useState<Record<string, string>>({})
  //: Fonte que acabou de ser salva ou aprovada: a tela oferece o próximo passo.
  const [sourceNotice, setSourceNotice] = useState<{
    source: EnrichmentSource
    kind: "saved" | "tested"
  } | null>(null)

  const refreshSources = sourcesRes.refetch

  /**
   * Sonda a fonte e atualiza a linha.
   *
   * O veredito é gravado pelo servidor, então a recarga silenciosa da lista o
   * traz sem apagar a busca nem o foco. Quando o teste nem chega a dar veredito
   * (rede fora, erro 500) nada foi gravado, e a linha precisa dizer isso.
   */
  const testSource = useCallback(
    async (src: EnrichmentSource) => {
      setTestingSourceId(src.id)
      setSourceNotice(null)
      setTestErrors(({ [src.id]: _previous, ...others }) => others)
      try {
        const result = await testEnrichmentSource(src.id)
        await refreshSources({ silent: true })
        if (result?.ok) setSourceNotice({ source: src, kind: "tested" })
      } catch (err) {
        setTestErrors((prev) => ({ ...prev, [src.id]: describeError(err, t) }))
      } finally {
        setTestingSourceId(null)
      }
    },
    [refreshSources, t],
  )

  // Tiles do catálogo. Continua 100% plugin-driven: o que a galeria mostra vem
  // do registry do backend, então um enricher novo não toca este arquivo.
  const catalogTiles = useMemo(
    () =>
      [...enrichers]
        .sort((a, b) => a.order - b.order || a.label.localeCompare(b.label))
        .map((e) => ({
          id: e.name,
          label: catalog.label(e),
          // O modo entra na descrição, não em badge: o tile só tem um badge e
          // ele é do egresso. Ainda assim precisa aparecer na ESCOLHA, porque
          // enricher por lote não alimenta a detecção em voo e tem orçamento
          // de tempo por lote, o que muda o que se pode esperar dele.
          description: `${t(`catalog.mode.${e.mode}`)} · ${catalog.description(e)}`,
          category: catalog.category(e.category),
          icon: <SparklesIcon size={18} className="text-stage-enrich" aria-hidden />,
          // O selo de egresso vira badge do tile: é consentimento de privacidade
          // e precisa estar visível na ESCOLHA, não escondido depois.
          badge:
            e.egress === "third_party"
              ? t("egress.thirdParty")
              : e.egress === "internal"
                ? t("egress.internal")
                : t("egress.none"),
          badgeTone: (e.egress === "third_party"
            ? "warning"
            : e.egress === "internal"
              ? "primary"
              : "success") as "warning" | "primary" | "success",
        })),
    [enrichers, catalog, t],
  )

  const thirdPartyCount = useMemo(
    () => enrichers.filter((e) => e.egress === "third_party").length,
    [enrichers],
  )

  /** Lista, erro próprio ou carga: cada aba responde por si. */
  function resourceView<T>(res: AsyncResourceState<T>, view: () => React.ReactNode): React.ReactNode {
    if (res.data === null) {
      if (res.error) {
        return (
          <ErrorState
            title={t("errorTitle")}
            message={describeError(res.error, t)}
            onRetry={() => void res.refetch()}
          />
        )
      }
      return (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          <SkeletonCard />
          <SkeletonCard />
          <SkeletonCard />
        </div>
      )
    }
    return (
      <div className="space-y-4">
        {res.error ? (
          <Notice variant="warning" title={t("loadFailure.stale")}>
            <Button variant="outline" size="xs" className="mt-2" onClick={() => void res.refetch()}>
              {t("loadFailure.retry")}
            </Button>
          </Notice>
        ) : null}
        {view()}
      </div>
    )
  }

  /** Sem a lista carregada, a aba não afirma "0". */
  const tabLabel = (key: "policies" | "sources" | "tables" | "catalog", res: { data: unknown }, n: number) =>
    res.data === null ? t(`tabs.${key}Plain`) : t(`tabs.${key}`, { count: n })

  const openTable = tableOpen
    ? (tablesRes.data?.find((tb) => tb.id === tableOpen.id) ?? tableOpen)
    : null

  const isList = tab === "sources" || tab === "tables" || tab === "policies"

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("title")}
        description={t("description")}
        icon={<SparklesIcon size={20} className="text-stage-enrich" aria-hidden />}
        actions={
          <>
            {/*
              Ação primária ESTÁVEL: sempre "Nova política", em todas as abas.
              Antes ela mudava de nome conforme a aba e sumia em duas delas,
              então o operador tinha de LER o botão antes de clicar. Política é
              a escolha certa para fixar: é a única entidade que faz o
              enriquecimento acontecer. Fonte e tabela têm botão próprio na lista.
            */}
            <Button
              variant="primary"
              onClick={() => setCreatePolicy({})}
              leftIcon={<PlusIcon size={16} />}
            >
              {t("policies.form.create")}
            </Button>
            <Button
              variant="secondary"
              onClick={() => {
                setRefreshToken((n) => n + 1)
                for (const res of [enrichersRes, policiesRes, sourcesRes, tablesRes]) void res.refetch()
              }}
              leftIcon={<RefreshCcwIcon size={16} />}
            >
              {t("actions.refresh")}
            </Button>
          </>
        }
      />

      <Tabs
        value={tab}
        onValueChange={(v) => {
          if (isEnrichmentTab(v)) setTab(v)
        }}
      >
        <TabsList ariaLabel={t("title")}>
          {/* Primeira porque é a pergunta que traz o operador até aqui. */}
          <TabsTrigger value="overview">{t("tabs.overview")}</TabsTrigger>
          <TabsTrigger value="policies">{tabLabel("policies", policiesRes, policies.length)}</TabsTrigger>
          <TabsTrigger value="sources">{tabLabel("sources", sourcesRes, sources.length)}</TabsTrigger>
          <TabsTrigger value="tables">{tabLabel("tables", tablesRes, tables.length)}</TabsTrigger>
          {/* O catálogo é leitura de apoio: quem chega nele está criando
              uma fonte, e esse fluxo começa no botão de Fontes. */}
          <TabsTrigger value="catalog">{tabLabel("catalog", enrichersRes, enrichers.length)}</TabsTrigger>
          {/* Última porque é onde se volta DEPOIS de configurar, para
              conferir se a consulta está de pé. */}
          <TabsTrigger value="execution">{t("tabs.execution")}</TabsTrigger>
        </TabsList>

        {/* Escopo: o resolver do Core é FLAT (core/tenant.py), então um token
            escopado enxerga UMA organização. Sem este aviso, um MSP olha uma
            lista curta e conclui que perdeu dado. Só nas abas em que a LISTA é
            o conteúdo: repetido em todas, vira moldura que ninguém lê. */}
        {isList && organizations.length <= 1 && (
          <Notice variant="info" title={t("scope.title")}>
            {t("scope.body")}
          </Notice>
        )}
        {isList && selectedOrgId != null && organizations.length > 1 && (
          <p className="text-sm text-text-secondary" data-testid="scope-filter">
            {t("scope.filtered", { org: orgName(selectedOrgId) })}
          </p>
        )}

        {/* R4-8.1: um só `TabsPanel` que troca de identidade com a aba. O
            conteúdo é mutuamente exclusivo, e o `aria-controls` de cada aba
            precisa apontar para um painel que existe. */}
        <TabsPanel value={tab}>
          {tab === "overview" ? (
            <ReadinessPanel
              organizations={organizations}
              selectedOrgId={selectedOrgId}
              pickedOrgId={pickedOrgId}
              onPickOrg={setPickedOrgId}
              refreshToken={refreshToken}
              onNavigateTab={(next) => {
                if (isEnrichmentTab(next)) setTab(next)
              }}
            />
          ) : tab === "execution" ? (
            <ExecutionPanel
              organizations={organizations}
              selectedOrgId={selectedOrgId}
              pickedOrgId={pickedOrgId}
              onPickOrg={setPickedOrgId}
              refreshToken={refreshToken}
            />
          ) : tab === "catalog" ? (
            resourceView(enrichersRes, () => (
              <>
                {thirdPartyCount > 0 ? (
                  <Notice variant="warning" title={t("egress.warning", { count: thirdPartyCount })} />
                ) : null}
                {/* Mesma galeria das integrações e dos destinos: o operador
                    busca, filtra por categoria e SELECIONA, e o card abre o
                    cadastro já com o enricher preenchido. Tabela do cliente não
                    é fonte: o cadastro dela é outro. */}
                <TileGallery
                  tiles={catalogTiles}
                  value=""
                  onChange={(id) => {
                    if (id.startsWith("table_")) {
                      setCreateTable({ matchMode: id === "table_cidr" ? "cidr" : "exact" })
                    } else {
                      setSourceForm({ source: null, enricher: id })
                    }
                  }}
                  showSearch
                  searchPlaceholder={t("catalog.searchPlaceholder")}
                  ariaLabel={t("tabs.catalog", { count: enrichers.length })}
                  emptyLabel={t("catalog.empty")}
                  columns={3}
                />
              </>
            ))
          ) : tab === "sources" ? (
            resourceView(sourcesRes, () => (
              <>
                {sourceNotice ? (
                  <Notice
                    variant="success"
                    announce="action"
                    title={t(
                      sourceNotice.kind === "tested" ? "sources.testedTitle" : "sources.savedTitle",
                      { name: sourceNotice.source.name },
                    )}
                    onDismiss={() => setSourceNotice(null)}
                    data-testid="source-notice"
                  >
                    {sourceNotice.kind === "saved" ? (
                      t("sources.savedBody")
                    ) : sourceNotice.source.used_by?.length || sourceNotice.source.used_elsewhere ? null : (
                      <NextStep
                        rule={{ enricher: sourceNotice.source.enricher, source: sourceNotice.source.name }}
                        organizationId={selectedOrgId ?? sourceNotice.source.organization_id}
                        policies={allPolicies}
                        onCreatePolicy={() =>
                          setCreatePolicy({
                            organizationId: selectedOrgId ?? sourceNotice.source.organization_id,
                            rule: {
                              enricher: sourceNotice.source.enricher,
                              source: sourceNotice.source.name,
                            },
                          })
                        }
                      />
                    )}
                  </Notice>
                ) : null}
                <SourcesTable
                  {...listProps}
                  sources={sources}
                  enrichers={enrichers}
                  organizations={organizations}
                  refreshing={sourcesRes.isRefreshing}
                  testingId={testingSourceId}
                  testErrors={testErrors}
                  onCreate={() => setSourceForm({ source: null })}
                  onEdit={(source) => setSourceForm({ source })}
                  onDelete={setSourceToDelete}
                  onTest={(source) => void testSource(source)}
                />
              </>
            ))
          ) : tab === "tables" ? (
            resourceView(tablesRes, () => (
              <TablesTable
                {...listProps}
                tables={tables}
                organizations={organizations}
                refreshing={tablesRes.isRefreshing}
                onCreate={() => setCreateTable({})}
                onOpen={setTableOpen}
                onDelete={setTableToDelete}
              />
            ))
          ) : (
            resourceView(policiesRes, () => (
              <PoliciesList
                {...listProps}
                policies={policies}
                organizations={organizations}
                onCreate={() => setCreatePolicy({})}
              />
            ))
          )}
        </TabsPanel>
      </Tabs>

      {/* ── Modais de tabela ────────────────────────────────────────────── */}
      <CreateTableModal
        open={createTable !== null}
        initialMatchMode={createTable?.matchMode}
        onClose={() => setCreateTable(null)}
        onCreated={(table) => {
          setCreateTable(null)
          void tablesRes.refetch()
          setTableOpen(table)
        }}
      />
      <TableVersionsModal
        open={openTable !== null}
        table={openTable}
        organizationName={openTable ? orgName(openTable.organization_id) : undefined}
        onClose={() => setTableOpen(null)}
        onChanged={() => void tablesRes.refetch()}
        nextStep={
          openTable ? (
            <NextStep
              rule={{
                enricher: openTable.match_mode === "cidr" ? "table_cidr" : "table_exact",
                table: openTable.name,
              }}
              organizationId={openTable.organization_id}
              policies={allPolicies}
              onCreatePolicy={() => {
                setCreatePolicy({
                  organizationId: openTable.organization_id,
                  rule: {
                    enricher: openTable.match_mode === "cidr" ? "table_cidr" : "table_exact",
                    table: openTable.name,
                  },
                })
                setTableOpen(null)
              }}
            />
          ) : null
        }
      />
      <DeleteDialog
        target={tableToDelete}
        title={t("tables.deleteConfirm.title")}
        description={(name) => t("tables.deleteConfirm.description", { name })}
        organizationName={tableToDelete ? orgName(tableToDelete.organization_id) : ""}
        onDelete={(target) => deleteEnrichmentTable(target.id)}
        onDeleted={() => void tablesRes.refetch()}
        onClose={() => setTableToDelete(null)}
      />

      {/* ── Modais de fonte configurada ─────────────────────────────────── */}
      <SourceFormModal
        open={sourceForm !== null}
        source={sourceForm?.source ?? null}
        preselectEnricher={sourceForm?.enricher ?? null}
        enrichers={enrichers}
        organizations={organizations}
        onClose={() => {
          setSourceForm(null)
          // O formulário de edição testa a fonte gravada, e o veredito fica no
          // servidor mesmo que a pessoa feche sem salvar.
          void sourcesRes.refetch({ silent: true })
        }}
        onSaved={(saved, { tested }) => {
          setSourceForm(null)
          void sourcesRes.refetch()
          if (tab !== "sources") setTab("sources")
          // Aprovada no formulário com exatamente estes valores: grava o
          // veredito na fonte em vez de listá-la como "nunca testada".
          if (tested) void testSource(saved)
          else setSourceNotice({ source: saved, kind: "saved" })
        }}
      />
      <DeleteDialog
        target={sourceToDelete}
        title={t("sources.deleteConfirm.title")}
        description={(name) => t("sources.deleteConfirm.description", { name })}
        organizationName={sourceToDelete ? orgName(sourceToDelete.organization_id) : ""}
        onDelete={(target) => deleteEnrichmentSource(target.id)}
        onDeleted={() => void sourcesRes.refetch()}
        onClose={() => setSourceToDelete(null)}
      />

      {/* ── Modal de política ───────────────────────────────────────────── */}
      <CreatePolicyModal
        open={createPolicy !== null}
        initialOrganizationId={createPolicy?.organizationId}
        onClose={() => setCreatePolicy(null)}
        onCreated={(policy) => {
          const rule = createPolicy?.rule
          setCreatePolicy(null)
          // Direto ao editor: criar uma política sem versão e sem regra não
          // faz nada sozinho, e voltar para a lista esconderia o passo que
          // falta.
          navigate(rule ? newRulePath(policy.id, rule) : `/enrichment/policies/${policy.id}`)
        }}
      />
    </div>
  )
}

interface DeleteTarget {
  id: string
  name: string
}

/** Confirmação de exclusão. O motivo da recusa (quem usa) fica no diálogo. */
function DeleteDialog<T extends DeleteTarget>({
  target,
  title,
  description,
  organizationName,
  onDelete,
  onDeleted,
  onClose,
}: {
  target: T | null
  title: string
  description: (name: string) => string
  organizationName: string
  onDelete: (target: T) => Promise<unknown>
  onDeleted: () => void
  onClose: () => void
}): React.ReactElement {
  const { t } = useTranslation(["enrichment", "common"])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  function close() {
    setError(null)
    onClose()
  }
  return (
    <ConfirmDialog
      open={target !== null}
      title={title}
      description={
        <div className="space-y-2">
          <p>{description(target?.name ?? "")}</p>
          <p>{t("enrichment:scope.owner", { org: organizationName })}</p>
          {error && <Notice variant="danger" title={error} announce="action" />}
        </div>
      }
      confirmVariant="danger"
      confirmLabel={t("common:actions.delete")}
      loading={busy}
      onConfirm={async () => {
        if (!target) return
        setBusy(true)
        setError(null)
        try {
          await onDelete(target)
          close()
          onDeleted()
        } catch (err) {
          // "Em uso por..." chega como mensagem legível: é a informação que o
          // operador precisa para agir, e fechar o diálogo a esconderia.
          setError(describeError(err, t))
        } finally {
          setBusy(false)
        }
      }}
      onClose={close}
    />
  )
}

export default EnrichmentPage
