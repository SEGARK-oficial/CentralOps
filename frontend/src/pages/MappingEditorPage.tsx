/**
 * MappingEditorPage
 * Página /mappings/:id — editor de mapping com edição, salvar/diff/restaurar e auditoria.
 *
 * Trabalho não salvo:
 * - `isDirty` compara regras E pré-processamento do rascunho com a versão atual.
 * - `useUnsavedChangesGuard` (data router → `useBlocker`) segura Voltar, links e
 *   `navigate()`; `beforeunload` cobre F5/fechar a aba. O comentário antigo
 *   dizia que `useBlocker` não existia aqui porque o app usava <BrowserRouter> —
 *   o app já roda em `createBrowserRouter`, então a guarda vale para tudo.
 * - Abas na URL (`?tab=`) e painel do editor montado sempre (`keepMounted`):
 *   trocar de aba não perde o JSON colado nem as regras abertas.
 * - Recarregar o mapping (depois de salvar, restaurar, conflito) não troca a
 *   página por um spinner.
 *
 * - `isDirty` também conta texto inválido ainda não aplicado (store de erros).
 * - O RulesEditor remonta por modo (`key`): "Desfazer", seleção e filtros de
 *   uma sessão de edição não vazam para a próxima.
 *
 * Salvar: funciona sem versão, manda `base_version_id`, trata 409 com
 * "recarregar e ver diferenças" mantendo o rascunho — e só declara a recarga
 * feita se ela trouxe a versão nova.
 *
 * Restaurar com rascunho: a confirmação avisa que o rascunho será descartado;
 * ele só é descartado depois que a restauração dá certo.
 *
 * Simulação: em leitura usa o pré-processamento SALVO; em edição, o do
 * rascunho (com debounce). Falhas vão para a regra culpada.
 */

import { useState, useCallback, useMemo, useRef, useEffect } from "react"
import type React from "react"
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ArrowLeftIcon, GitBranchIcon, HistoryIcon, ClipboardListIcon, PencilIcon, BookOpenIcon } from "lucide-react"
import { useMapping } from "@/hooks/useMapping"
import { useMappingDryRun } from "@/hooks/useMappingDryRun"
import { usePlatform } from "@/contexts/PlatformContext"
import { useAuth } from "@/contexts/AuthContext"
import { useDiscoveredFields } from "@/hooks/useDiscoveredFields"
import { usePermission } from "@/hooks/usePermission"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import { enumParam, useSearchParamState } from "@/hooks/useUrlState"
import { ApiRequestError } from "@/services/api"
import { DOCS } from "@/lib/docs"
import { ruleIdOf } from "@/lib/mappingRuleIds"
import { ocsfClassLabel } from "@/data/ocsfTargetCatalog"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Button } from "@/components/ui/Button/Button"
import { Badge } from "@/components/ui/Badge/Badge"
import { Notice } from "@/components/ui/Notice/Notice"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Tabs, TabsList, TabsTrigger, TabsPanel } from "@/components/ui/Tabs/Tabs"
import { MappingEditorLayout } from "@/components/mappings/MappingEditorLayout"
import { PayloadPanel } from "@/components/mappings/PayloadPanel"
import { RulesEditor, type RevealRuleRequest, type SourcePathRequest } from "@/components/mappings/RulesEditor"
import type { RuleIssue } from "@/components/mappings/RuleRow"
import { PreprocessEditor } from "@/components/mappings/PreprocessEditor"
import { EnvelopePreview } from "@/components/mappings/EnvelopePreview"
import { SaveModal, type ReloadCurrentResult, type SaveBlockingError } from "@/components/mappings/SaveModal"
import { MappingVersionsTable } from "@/components/mappings/MappingVersionsTable"
import { MappingAuditTable } from "@/components/mappings/MappingAuditTable"
import {
  DraftFieldErrorsContext,
  createDraftFieldErrorsStore,
  useDraftFieldErrors,
} from "@/components/mappings/draftFieldErrors"
import type { MappingPayload, MappingRule, MappingVersion, PreprocessOp } from "@/types"

// ── Helpers ───────────────────────────────────────────────────────────────────

function resolveCurrentVersion(versions: MappingVersion[], currentVersionId: string | null): MappingVersion | null {
  if (!currentVersionId) return null
  return versions.find((v) => v.id === currentVersionId) ?? null
}

function deepEqual(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b)
}

const NO_RULES: MappingRule[] = []
const NO_OPS: PreprocessOp[] = []
const DRY_RUN_DEBOUNCE_MS = 400
const TABS = ["editor", "versions", "audit"] as const

type EditorMode = "view" | "edit"

interface BackState {
  from?: string
}

// ── Componente ────────────────────────────────────────────────────────────────

export const MappingEditorPage: React.FC = () => {
  const { t } = useTranslation("mappings")
  const { id } = useParams<{ id: string }>()
  const location = useLocation()
  const [searchParams, setSearchParams] = useSearchParams()
  const { selectedOrgId } = usePlatform()
  // Admin global sem org escolhida não tem reservoir para consultar.
  const { user } = useAuth()
  const needsOrgChoice = user?.organization_id == null && selectedOrgId == null

  const { data: mapping, isLoading, isRefreshing, error: mappingError, refetch, reload } = useMapping(id ?? "")
  const canWrite = usePermission("mapping.write")

  const [activeTab, setActiveTab] = useSearchParamState("tab", enumParam(TABS, "editor"))
  const prefillPath = searchParams.get("prefill_path")

  // Volta para a lista com os filtros com que ela foi deixada.
  const backHref = (location.state as BackState | null)?.from ?? "/mappings"

  const [editorMode, setEditorMode] = useState<EditorMode>("view")
  const [draftRules, setDraftRules] = useState<MappingRule[] | null>(null)
  const [draftPreprocess, setDraftPreprocess] = useState<PreprocessOp[] | null>(null)
  const [preprocessExpanded, setPreprocessExpanded] = useState(false)
  const [showSaveModal, setShowSaveModal] = useState(false)
  const [savedNotice, setSavedNotice] = useState<number | null>(null)
  const [revealRequest, setRevealRequest] = useState<RevealRuleRequest | null>(null)
  const [pathRequest, setPathRequest] = useState<SourcePathRequest | null>(null)
  const [focusedTarget, setFocusedTarget] = useState<string | null>(null)
  const nonceRef = useRef(0)
  const nextNonce = () => ++nonceRef.current

  const [fieldErrorStore] = useState(createDraftFieldErrorsStore)
  const fieldErrors = useDraftFieldErrors(fieldErrorStore)

  const [rawEvent, setRawEvent] = useState<Record<string, unknown> | null>(null)
  const handleRawEventChange = useCallback((event: Record<string, unknown> | null) => setRawEvent(event), [])

  const currentVersion = mapping ? resolveCurrentVersion(mapping.versions, mapping.current_version_id) : null
  const currentPayload: MappingPayload | null = currentVersion?.rules ?? null
  const currentRules: MappingRule[] = useMemo(() => currentVersion?.rules?.rules ?? NO_RULES, [currentVersion])
  const currentPreprocess: PreprocessOp[] = useMemo(() => currentVersion?.rules?.preprocess ?? NO_OPS, [currentVersion])

  useEffect(() => {
    if (editorMode === "view" && currentPreprocess.length > 0) setPreprocessExpanded(true)
  }, [editorMode, currentVersion?.id, currentPreprocess.length])

  const isEditing = editorMode === "edit"
  const activeRules = isEditing && draftRules !== null ? draftRules : currentRules
  const activePreprocess = isEditing && draftPreprocess !== null ? draftPreprocess : currentPreprocess

  // Texto digitado que ainda não virou regra (value_map/literal inválido) fica
  // só no store de erros: também é trabalho a perder.
  const hasPendingFieldText = useMemo(() => {
    if (!isEditing || fieldErrors.size === 0) return false
    const ids = new Set(activeRules.map(ruleIdOf))
    for (const key of fieldErrors.keys()) if (ids.has(key.split(":")[0])) return true
    return false
  }, [isEditing, activeRules, fieldErrors])

  const isDirty = useMemo(
    () =>
      isEditing &&
      ((draftRules !== null && !deepEqual(draftRules, currentRules)) ||
        (draftPreprocess !== null && !deepEqual(draftPreprocess, currentPreprocess)) ||
        hasPendingFieldText),
    [isEditing, draftRules, currentRules, draftPreprocess, currentPreprocess, hasPendingFieldText],
  )

  const guard = useUnsavedChangesGuard({ when: isDirty, message: t("editor.discardConfirm.description") })

  // O dict v2 é aberto (`raw_reduction` e outros blocos): o spread preserva o
  // que o editor não edita — sem ele, salvar apagava esses blocos.
  const savePayload: MappingPayload = useMemo(
    () => ({ ...(currentPayload ?? {}), preprocess: activePreprocess, rules: activeRules }),
    [currentPayload, activePreprocess, activeRules],
  )

  // ── Debounce do que alimenta a simulação ──────────────────────────────────
  const [effectiveRules, setEffectiveRules] = useState<MappingRule[]>(activeRules)
  const [effectivePreprocess, setEffectivePreprocess] = useState<PreprocessOp[]>(activePreprocess)
  const debounceTimerRef = useRef<number | null>(null)
  const preprocessTimerRef = useRef<number | null>(null)

  useEffect(() => {
    if (!isEditing || draftRules === null) {
      if (debounceTimerRef.current) window.clearTimeout(debounceTimerRef.current)
      setEffectiveRules(activeRules)
    }
    if (!isEditing || draftPreprocess === null) {
      if (preprocessTimerRef.current) window.clearTimeout(preprocessTimerRef.current)
      setEffectivePreprocess(activePreprocess)
    }
    // Depende do id da versão (não de activeRules): ver histórico no git.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editorMode, draftRules === null, draftPreprocess === null, currentVersion?.id])

  const handleRulesChange = useCallback((rules: MappingRule[]) => {
    setDraftRules(rules)
    if (debounceTimerRef.current) window.clearTimeout(debounceTimerRef.current)
    debounceTimerRef.current = window.setTimeout(() => setEffectiveRules(rules), DRY_RUN_DEBOUNCE_MS)
  }, [])

  const handlePreprocessChange = useCallback((ops: PreprocessOp[]) => {
    setDraftPreprocess(ops)
    if (ops.length > 0) setPreprocessExpanded(true)
    if (preprocessTimerRef.current) window.clearTimeout(preprocessTimerRef.current)
    preprocessTimerRef.current = window.setTimeout(() => setEffectivePreprocess(ops), DRY_RUN_DEBOUNCE_MS)
  }, [])

  useEffect(
    () => () => {
      if (debounceTimerRef.current) window.clearTimeout(debounceTimerRef.current)
      if (preprocessTimerRef.current) window.clearTimeout(preprocessTimerRef.current)
    },
    [],
  )

  // ── Modo ──────────────────────────────────────────────────────────────────
  const enterEditMode = useCallback(
    (rules: MappingRule[] = currentRules) => {
      setDraftRules(rules)
      setEffectiveRules(rules)
      const seed = [...currentPreprocess]
      setDraftPreprocess(seed)
      setEffectivePreprocess(seed)
      setPreprocessExpanded(seed.length > 0)
      setEditorMode("edit")
      setSavedNotice(null)
      // O RulesEditor remonta por modo (`key`): pedidos antigos de revelar/usar
      // caminho não podem ser reaplicados na instância nova.
      setRevealRequest(null)
      setPathRequest(null)
    },
    [currentRules, currentPreprocess],
  )

  const leaveEditMode = useCallback(() => {
    if (debounceTimerRef.current) window.clearTimeout(debounceTimerRef.current)
    if (preprocessTimerRef.current) window.clearTimeout(preprocessTimerRef.current)
    setEditorMode("view")
    setDraftRules(null)
    setDraftPreprocess(null)
    setEffectiveRules(currentRules)
    setEffectivePreprocess(currentPreprocess)
    setRevealRequest(null)
    setPathRequest(null)
    fieldErrorStore.clear()
  }, [currentRules, currentPreprocess, fieldErrorStore])

  function handleDiscard() {
    guard.requestDiscard(leaveEditMode)
  }

  function handleSaveSuccess(version?: MappingVersion) {
    guard.allowNextNavigation()
    setShowSaveModal(false)
    leaveEditMode()
    setSavedNotice(version?.version_number ?? -1)
    void refetch()
  }

  // 409 → "recarregar a versão atual": sucesso só se ESTA recarga chegou e a
  // versão atual de fato mudou; senão o conflito continua (salvar daria 409).
  const conflictBaseId = currentVersion?.id ?? null
  const handleReloadCurrent = useCallback(async (): Promise<ReloadCurrentResult> => {
    if (!reload) {
      await refetch()
      return { ok: true }
    }
    const result = await reload()
    if (!result.ok) {
      return { ok: false, message: `${t("saveModal.conflict.reloadFailed")} ${result.error.message}`.trim() }
    }
    if ((result.data.current_version_id ?? null) === conflictBaseId) {
      return { ok: false, message: t("saveModal.conflict.reloadUnchanged") }
    }
    return { ok: true }
  }, [reload, refetch, conflictBaseId, t])

  // ── prefill_path (DriftTable → "criar regra para este campo") ─────────────
  const prefillConsumedRef = useRef(false)
  useEffect(() => {
    if (!prefillPath || prefillConsumedRef.current || !mapping || !canWrite || editorMode !== "view") return
    prefillConsumedRef.current = true
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        next.delete("prefill_path")
        return next
      },
      { replace: true },
    )
    const prefilled: MappingRule = { target: "", source: prefillPath }
    enterEditMode([...currentRules, prefilled])
    setActiveTab("editor")
    // A regra chega aberta, rolada até a vista e com foco no target.
    setRevealRequest({ ruleId: ruleIdOf(prefilled), nonce: nextNonce(), focus: "target" })
    setPrefillBanner(prefillPath)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [prefillPath, mapping, canWrite, editorMode])

  const [prefillBanner, setPrefillBanner] = useState<string | null>(null)

  // ── Simulação ─────────────────────────────────────────────────────────────
  const rawEvents = useMemo(() => (rawEvent !== null ? [rawEvent] : null), [rawEvent])
  const {
    result: dryRunResult,
    isPending: dryRunPending,
    error: dryRunError,
    isStale: dryRunStale,
  } = useMappingDryRun(effectiveRules, rawEvents, {
    vendor: mapping?.vendor,
    eventType: mapping?.event_type,
    organizationId: selectedOrgId,
    debounceMs: 0,
    limit: 1,
    preprocess: effectivePreprocess,
    enabled: !(needsOrgChoice && rawEvent === null),
  })

  const { fields: jmespathSuggestions } = useDiscoveredFields(id)

  // Diagnóstico por regra (o backend agrega por target).
  const issuesByTarget = useMemo<Record<string, RuleIssue>>(() => {
    if (!dryRunResult || dryRunStale) return {}
    const out: Record<string, RuleIssue> = {}
    for (const f of dryRunResult.rule_failures ?? []) {
      if (f.fail_count > 0) out[f.target] = { ...out[f.target], failure: f.fail_examples[0] ?? t("editor.ruleFailedGeneric", { count: f.fail_count }) }
    }
    for (const w of dryRunResult.default_hit_warnings ?? []) {
      out[w.target] = { ...out[w.target], defaultHit: { hitCount: w.hit_count, sampleSize: w.sample_size } }
    }
    return out
  }, [dryRunResult, dryRunStale, t])

  const simulationOutput = dryRunStale ? null : dryRunResult?.output_examples?.[0] ?? null

  const handleMarkIntentional = useCallback(
    (target: string) => {
      const rules = draftRules ?? currentRules
      handleRulesChange(
        rules.map((r) => (r.target !== target || r.kind === "array_builder" ? r : { ...r, expected_always_default: true })),
      )
    },
    [draftRules, currentRules, handleRulesChange],
  )

  const handleRevealTarget = useCallback((target: string) => {
    setRevealRequest({ target, nonce: nextNonce(), focus: "source" })
  }, [])

  const handleUsePath = useCallback((path: string) => setPathRequest({ path, nonce: nextNonce() }), [])

  // ── Campos inválidos do rascunho bloqueiam o salvar ───────────────────────
  const blockingErrors = useMemo<SaveBlockingError[]>(() => {
    if (!isEditing) return []
    const ids = new Set(activeRules.map(ruleIdOf))
    const out: SaveBlockingError[] = []
    fieldErrors.forEach((entry, key) => {
      if (ids.has(key.split(":")[0])) out.push({ label: entry.label, message: entry.message })
    })
    activeRules.forEach((r, i) => {
      if (!r.target.trim()) out.push({ label: t("editor.rulePosition", { position: i + 1 }), message: t("editor.emptyTarget") })
    })
    return out
  }, [isEditing, activeRules, fieldErrors, t])

  // ── Carga ─────────────────────────────────────────────────────────────────
  if (isLoading && !mapping) {
    return (
      <div className="flex min-h-[50vh] items-center justify-center">
        <LoadingSpinner size="lg" text={t("editor.loading")} />
      </div>
    )
  }

  if (mappingError && !mapping) {
    const is404 = mappingError instanceof ApiRequestError && mappingError.statusCode === 404
    return (
      <div className="mx-auto mt-12 flex max-w-xl flex-col gap-4 px-4">
        <Notice
          variant="danger"
          title={is404 ? t("editor.notFound") : t("editor.loadError")}
          action={
            <div className="flex gap-2">
              {!is404 && (
                <Button variant="outline" size="sm" type="button" onClick={() => void refetch()}>
                  {t("common:actions.retry")}
                </Button>
              )}
              <Button variant="ghost" size="sm" asChild leftIcon={<ArrowLeftIcon size={14} />}>
                <Link to={backHref}>{t("editor.backToList")}</Link>
              </Button>
            </div>
          }
        >
          {mappingError.message}
        </Notice>
      </div>
    )
  }

  if (!mapping) return null

  const classLabel = mapping.ocsf_class_uid != null ? ocsfClassLabel(mapping.ocsf_class_uid) : null

  return (
    <DraftFieldErrorsContext.Provider value={fieldErrorStore}>
      <div data-testid="mapping-editor-page" className="flex flex-col gap-6 px-1" aria-busy={isRefreshing || undefined}>
        <PageHeader
          eyebrow={t("editor.eyebrow")}
          title={`${mapping.vendor} · ${mapping.event_type}`}
          description={mapping.description ?? undefined}
          icon={<GitBranchIcon size={20} />}
          actions={
            <div className="flex flex-wrap items-center gap-2">
              {currentVersion ? (
                <Badge variant="default">v{currentVersion.version_number}</Badge>
              ) : (
                <Badge variant="warning" data-testid="no-version-badge">
                  {t("list.columns.noVersion")}
                </Badge>
              )}
              {classLabel && (
                <Badge variant="outline" size="sm">
                  {classLabel}
                </Badge>
              )}
              {activePreprocess.length > 0 && (
                <Badge variant="outline" size="sm" data-testid="preprocess-badge">
                  {t("editor.preprocessBadge")}
                </Badge>
              )}
              <a
                href={DOCS.mappingEditorGuide}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-sm text-primary-600 hover:underline"
                data-testid="help-link"
              >
                <BookOpenIcon size={14} aria-hidden="true" /> {t("editor.helpLink")}
                <span className="sr-only">{t("editor.opensInNewTab")}</span>
              </a>

              {activeTab === "editor" && (
                <>
                  {editorMode === "view" && canWrite && (
                    <Button
                      variant="outline"
                      size="sm"
                      onClick={() => enterEditMode()}
                      leftIcon={<PencilIcon size={14} />}
                      data-testid="edit-mode-button"
                      type="button"
                    >
                      {t("editor.editRules")}
                    </Button>
                  )}
                  {isEditing && (
                    <>
                      <Button variant="outline" size="sm" onClick={handleDiscard} data-testid="discard-button" type="button">
                        {t("editor.discard")}
                      </Button>
                      <Button
                        variant="primary"
                        size="sm"
                        onClick={() => setShowSaveModal(true)}
                        data-testid="save-button"
                        type="button"
                      >
                        {t("common:actions.save")}
                      </Button>
                    </>
                  )}
                </>
              )}

              <Button variant="outline" size="sm" asChild leftIcon={<ArrowLeftIcon size={14} />}>
                <Link to={backHref} data-testid="back-to-list">
                  {t("editor.backToList")}
                </Link>
              </Button>
            </div>
          }
        />

        {mappingError && (
          <Notice
            variant="danger"
            title={t("editor.reloadError")}
            action={
              <Button variant="outline" size="xs" type="button" onClick={() => void refetch()}>
                {t("common:actions.retry")}
              </Button>
            }
          >
            {mappingError.message}
          </Notice>
        )}

        {!currentVersion && (
          <Notice variant="warning" title={t("editor.noVersion.title")} data-testid="no-version-notice">
            {t("editor.noVersion.description")}
          </Notice>
        )}

        {savedNotice !== null && (
          <Notice variant="success" announce="action" onDismiss={() => setSavedNotice(null)} data-testid="saved-notice">
            {savedNotice > 0 ? t("editor.savedVersion", { version: savedNotice }) : t("editor.savedVersionUnknown")}
          </Notice>
        )}

        {isDirty && (
          <Notice variant="warning" data-testid="unsaved-notice">
            {t("editor.unsavedChanges")}
          </Notice>
        )}

        {prefillBanner && (
          <Notice variant="info" data-testid="prefill-banner" onDismiss={() => setPrefillBanner(null)}>
            {t("editor.prefillBanner.text", { path: prefillBanner })}
          </Notice>
        )}

        <Tabs value={activeTab} onValueChange={(v) => setActiveTab(v as (typeof TABS)[number])}>
          <TabsList ariaLabel={t("editor.tabsAriaLabel")}>
            <TabsTrigger value="editor" icon={<GitBranchIcon size={16} />}>
              {t("editor.tabs.editor")}
            </TabsTrigger>
            <TabsTrigger value="versions" icon={<HistoryIcon size={16} />} data-testid="versions-tab">
              {t("editor.tabs.versions")}
            </TabsTrigger>
            <TabsTrigger value="audit" icon={<ClipboardListIcon size={16} />} data-testid="audit-tab">
              {t("editor.tabs.audit")}
            </TabsTrigger>
          </TabsList>

          <TabsPanel value="editor" keepMounted>
            <MappingEditorLayout
              payload={
                <PayloadPanel
                  onRawEventChange={handleRawEventChange}
                  vendor={mapping.vendor}
                  eventType={mapping.event_type}
                  orgId={selectedOrgId}
                  needsOrgChoice={needsOrgChoice}
                  onUsePath={isEditing ? handleUsePath : undefined}
                />
              }
              rules={
                <>
                  <PreprocessEditor
                    ops={activePreprocess}
                    expanded={preprocessExpanded}
                    onToggleExpand={() => setPreprocessExpanded((p) => !p)}
                    onChange={handlePreprocessChange}
                    readOnly={!isEditing}
                  />
                  {/* `key` por modo: seleção, filtros e o "Desfazer" de uma sessão de
                      edição não sobrevivem a Descartar/Salvar/Restaurar. */}
                  {isEditing ? (
                    <RulesEditor
                      key="edit"
                      rules={activeRules}
                      mode="edit"
                      onChange={handleRulesChange}
                      jmespathSuggestions={jmespathSuggestions}
                      vendor={mapping.vendor}
                      eventType={mapping.event_type}
                      preprocess={activePreprocess}
                      issuesByTarget={issuesByTarget}
                      simulationOutput={simulationOutput}
                      onFocusedTargetChange={setFocusedTarget}
                      revealRequest={revealRequest}
                      pathRequest={pathRequest}
                      onImportPayload={(payload) => {
                        handlePreprocessChange(payload.preprocess ?? [])
                        handleRulesChange(payload.rules)
                      }}
                    />
                  ) : (
                    <RulesEditor
                      key="view"
                      rules={currentRules}
                      mode="view"
                      vendor={mapping.vendor}
                      eventType={mapping.event_type}
                      preprocess={currentPreprocess}
                      issuesByTarget={issuesByTarget}
                      simulationOutput={simulationOutput}
                      onFocusedTargetChange={setFocusedTarget}
                      revealRequest={revealRequest}
                    />
                  )}
                </>
              }
              envelope={
                <EnvelopePreview
                  result={dryRunResult}
                  isPending={dryRunPending}
                  error={dryRunError}
                  isStale={dryRunStale}
                  sampleSource={rawEvent ? "selected" : "reservoir"}
                  onMarkIntentional={isEditing ? handleMarkIntentional : undefined}
                  focusedTarget={focusedTarget}
                  onRevealTarget={handleRevealTarget}
                />
              }
            />
          </TabsPanel>

          <TabsPanel value="versions" data-testid="versions-tab-panel">
            <MappingVersionsTable
              mappingId={mapping.id}
              versions={mapping.versions}
              currentVersionId={mapping.current_version_id}
              onRefetch={refetch}
              hasUnsavedDraft={isDirty}
              onRollbackSuccess={leaveEditMode}
            />
          </TabsPanel>

          <TabsPanel value="audit" data-testid="audit-tab-panel">
            <MappingAuditTable mappingId={mapping.id} />
          </TabsPanel>
        </Tabs>

        {guard.dialog}

        {showSaveModal && (
          <SaveModal
            open={showSaveModal}
            onClose={() => setShowSaveModal(false)}
            mappingId={mapping.id}
            currentPayload={currentPayload}
            draftPayload={savePayload}
            currentVersionNumber={currentVersion?.version_number ?? null}
            baseVersionId={currentVersion?.id ?? null}
            onSuccess={handleSaveSuccess}
            onReloadCurrent={handleReloadCurrent}
            onInvalidRule={(index) => {
              const rule = activeRules[index]
              if (rule) setRevealRequest({ ruleId: ruleIdOf(rule), nonce: nextNonce(), focus: "source" })
            }}
            blockingErrors={blockingErrors}
            vendor={mapping.vendor}
            eventType={mapping.event_type}
            organizationId={selectedOrgId}
            canSimulate={!needsOrgChoice}
          />
        )}
      </div>
    </DraftFieldErrorsContext.Provider>
  )
}

/**
 * Elemento da rota `/mappings/:id`. O `key` pelo id faz /mappings/A →
 * /mappings/B montar um editor NOVO: sem ele a instância (modo edição,
 * rascunho, store de erros) de A seguia viva em B, e "Salvar" gravaria as
 * regras de A como nova versão de B.
 */
export const MappingEditorRoute: React.FC = () => {
  const { id } = useParams<{ id: string }>()
  return <MappingEditorPage key={id} />
}

export default MappingEditorPage
