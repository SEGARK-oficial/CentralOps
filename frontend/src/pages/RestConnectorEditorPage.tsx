/**
 * RestConnectorEditorPage — /rest-connectors/new e /rest-connectors/:id
 *
 * A definição não guarda credencial: a digitada na prévia vive só nesta tela, e a de
 * verdade é informada no cadastro da integração.
 */
import type React from "react"
import { useCallback, useState } from "react"
import { Link, useLocation, useNavigate, useParams } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { PlugZapIcon, PlusIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { useAuth } from "@/contexts/AuthContext"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { useFirstInvalidFocus } from "@/hooks/useFirstInvalidFocus"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import { ConnectorPreview } from "@/components/sources/ConnectorPreview"
import { OpenApiImport } from "@/components/sources/OpenApiImport"
import { PairsField, StreamFields } from "@/components/sources/StreamFields"
import { AUTH_TYPES, authOf, canManageConnectors, cleanSpec, emptySpec, newStream, SLUG_RE } from "@/components/sources/connectorModel"
import { createRestConnector, listRestConnectors, updateRestConnector } from "@/services/api"
import type { OpenApiCandidate, OpenApiDraft, RestAuthType, RestConnector, RestSpec, RestStream } from "@/services/api"

const MAX_STREAMS = 30

const Editor: React.FC<{ initial: RestConnector | null; canManage: boolean }> = ({ initial, canManage }) => {
  const { t } = useTranslation("sources")
  const navigate = useNavigate()
  const [saved, setSaved] = useState(initial)
  const [slug, setSlug] = useState(initial?.slug ?? "")
  const [name, setName] = useState(initial?.display_name ?? "")
  const [docsUrl, setDocsUrl] = useState(initial?.docs_url ?? "")
  const [spec, setSpec] = useState<RestSpec>(initial?.spec ?? emptySpec())
  const [index, setIndex] = useState(0)
  const [dirty, setDirty] = useState(false)
  const [saving, setSaving] = useState(false)
  // Criar troca de rota e remonta a tela: o aviso atravessa pelo estado da navegação.
  const [done, setDone] = useState((useLocation().state as { saved?: boolean } | null)?.saved === true)
  /** O importador não confirma estes itens; somem quando o operador salva. */
  const [review, setReview] = useState<Record<string, string[]>>({})
  const [baseUrl, setBaseUrl] = useState(initial?.spec.base_url_example ?? "")
  /** Remonta os campos com texto próprio quando o conteúdo vem da importação. */
  const [generation, setGeneration] = useState(0)
  /** Remover desloca os índices: sem isto o campo de texto mostraria o stream removido. */
  const [removals, setRemovals] = useState(0)
  const { error, failField, failGeneral, clearError, registerField, fieldErrorProps } = useFirstInvalidFocus<"slug" | "name">()
  const guard = useUnsavedChangesGuard({ when: dirty })

  const stream = spec.streams[Math.min(index, spec.streams.length - 1)]
  const edit = (patch: Partial<RestSpec>) => {
    setSpec((s) => ({ ...s, ...patch }))
    setDirty(true)
    setDone(false)
  }
  const editStream = (next: RestStream) => edit({ streams: spec.streams.map((s, i) => (i === index ? next : s)) })
  const addStream = () => {
    const used = new Set(spec.streams.map((s) => s.name))
    let n = spec.streams.length + 1
    while (used.has(`stream_${n}`)) n += 1
    edit({ streams: [...spec.streams, newStream(`stream_${n}`)] })
    setIndex(spec.streams.length)
  }
  const removeStream = () => {
    edit({ streams: spec.streams.filter((_, i) => i !== index) })
    setIndex(0)
    setRemovals((n) => n + 1)
  }
  const applyImport = (draft: OpenApiDraft, chosen: OpenApiCandidate[]) => {
    setSlug(draft.slug)
    setName(draft.display_name)
    setBaseUrl(draft.base_url)
    edit({ auth: draft.auth, base_url_example: draft.base_url, streams: chosen.map((c) => c.stream) })
    setReview({ "": draft.auth_review, ...Object.fromEntries(chosen.map((c) => [c.stream.name, c.review])) })
    setIndex(0)
    setGeneration((g) => g + 1)
  }

  const save = async () => {
    clearError()
    if (!saved && !SLUG_RE.test(slug)) return failField("slug", t("editor.slugInvalid"))
    if (!name.trim()) return failField("name", t("editor.nameRequired"))
    setSaving(true)
    const body = { display_name: name.trim(), description: saved?.description ?? null, docs_url: docsUrl.trim() || null, spec: cleanSpec(spec) }
    try {
      const result = saved ? await updateRestConnector(saved.id, { ...body, revision: saved.revision }) : await createRestConnector({ ...body, slug })
      setSpec(result.spec)
      setDirty(false)
      setReview({})
      setDone(true)
      if (!saved) {
        guard.allowNextNavigation()
        navigate(`/rest-connectors/${result.id}`, { replace: true, state: { saved: true } })
      }
      setSaved(result)
    } catch (e) {
      failGeneral(e instanceof Error ? e.message : String(e))
    } finally {
      setSaving(false)
    }
  }

  const authLocked = (saved?.integrations ?? 0) > 0
  const pending = [...new Set([...(review[""] ?? []), ...(review[stream.name] ?? [])])]
  const mapping = saved?.mappings.find((m) => m.stream === stream.name)?.definition_id

  return (
    <div className="flex flex-col gap-5">
      {guard.dialog}
      <PageHeader
        title={saved ? saved.display_name : t("editor.newTitle")}
        description={t("editor.description")}
        icon={<PlugZapIcon size={20} />}
        actions={
          canManage ? (
            <Button loading={saving} disabled={!dirty} onClick={() => void save()}>{t("editor.save")}</Button>
          ) : undefined
        }
      />
      {!canManage && <Notice variant="info">{t("connectors.readOnly")}</Notice>}
      {error && <Notice id="connector-error" variant="danger" announce="action">{error}</Notice>}
      {done && saved && (
        <Notice variant="success" announce="action" title={t("editor.saved")}>
          {t("editor.savedHint")} <Link className="underline" to="/integrations">{t("editor.goIntegrations")}</Link>
        </Notice>
      )}

      {!saved && canManage && (
        <Card padding="lg" className="flex flex-col gap-3">
          <h2 className="text-base font-semibold text-text">{t("import.title")}</h2>
          <OpenApiImport onApply={applyImport} />
        </Card>
      )}

      <fieldset disabled={!canManage} className="flex min-w-0 flex-col gap-5">
        <legend className="sr-only">{t("editor.definition")}</legend>
        <Card padding="lg" className="flex flex-col gap-4">
          <h2 className="text-base font-semibold text-text">{t("editor.identity")}</h2>
          <div className="grid gap-3 md:grid-cols-2">
            <Input ref={registerField("name")} label={t("editor.name")} value={name} maxLength={120} {...fieldErrorProps("name", "connector-error")} onChange={(e) => { setName(e.target.value); setDirty(true) }} />
            <Input ref={registerField("slug")} label={t("editor.slug")} helperText={t("editor.slugHelp")} value={slug} maxLength={41} disabled={saved != null} className="font-mono" {...fieldErrorProps("slug", "connector-error")} onChange={(e) => { setSlug(e.target.value); setDirty(true) }} />
            <Input type="url" label={t("editor.docs")} value={docsUrl} onChange={(e) => { setDocsUrl(e.target.value); setDirty(true) }} />
            <Input label={t("editor.baseUrlExample")} helperText={t("editor.baseUrlExampleHelp")} value={spec.base_url_example} onChange={(e) => edit({ base_url_example: e.target.value })} />
          </div>
        </Card>

        <Card padding="lg" className="flex flex-col gap-4">
          <h2 className="text-base font-semibold text-text">{t("editor.auth")}</h2>
          {authLocked && <p className="text-sm text-text-secondary">{t("editor.authLocked")}</p>}
          <div className="grid gap-3 md:grid-cols-2">
            <Select
              label={t("editor.authType")}
              value={spec.auth.type}
              disabled={authLocked || !canManage}
              options={AUTH_TYPES.map((a) => ({ value: a, label: t(`editor.authTypes.${a}`) }))}
              onChange={(v) => edit({ auth: authOf(v as RestAuthType) })}
            />
            {(spec.auth.type === "header" || spec.auth.type === "query") && (
              <Input label={t(spec.auth.type === "header" ? "editor.headerName" : "editor.queryName")} value={spec.auth.name ?? ""} className="font-mono" onChange={(e) => edit({ auth: { ...spec.auth, name: e.target.value } })} />
            )}
            {spec.auth.type === "header" && (
              <Input label={t("editor.prefix")} helperText={t("editor.prefixHelp")} value={spec.auth.prefix ?? ""} className="font-mono" onChange={(e) => edit({ auth: { ...spec.auth, prefix: e.target.value } })} />
            )}
            {spec.auth.type === "oauth2_client_credentials" && (
              <>
                <Input label={t("editor.tokenPath")} value={spec.auth.token_path ?? ""} className="font-mono" onChange={(e) => edit({ auth: { ...spec.auth, token_path: e.target.value } })} />
                <Input label={t("editor.scope")} value={spec.auth.scope ?? ""} className="font-mono" onChange={(e) => edit({ auth: { ...spec.auth, scope: e.target.value } })} />
                <Checkbox label={t("editor.separateHost")} description={t("editor.separateHostHelp")} disabled={authLocked} checked={spec.auth.separate_host ?? false} onChange={(e) => edit({ auth: { ...spec.auth, separate_host: e.target.checked } })} />
              </>
            )}
          </div>
          <PairsField key={generation} label={t("editor.headers")} helperText={t("editor.headersHelp")} value={spec.headers} onChange={(headers) => edit({ headers })} />
        </Card>

        <Card padding="lg" className="flex flex-col gap-4">
          <h2 className="text-base font-semibold text-text">{t("editor.streams")}</h2>
          <div className="flex flex-wrap items-end gap-3">
            <Select
              className="min-w-56"
              label={t("editor.stream")}
              value={index}
              options={spec.streams.map((s, i) => ({ value: i, label: s.name || t("editor.unnamed") }))}
              onChange={(v) => setIndex(Number(v))}
            />
            {canManage && (
              <>
                <Button type="button" variant="outline" disabled={spec.streams.length >= MAX_STREAMS} leftIcon={<PlusIcon size={14} />} onClick={addStream}>{t("editor.addStream")}</Button>
                <Button type="button" variant="ghost" disabled={spec.streams.length <= 1} onClick={removeStream}>{t("editor.removeStream")}</Button>
              </>
            )}
            {mapping && <Button asChild variant="ghost"><Link to={`/mappings/${mapping}`}>{t("editor.openMapping")}</Link></Button>}
          </div>
          {pending.length > 0 && (
            <Notice variant="warning" title={t("editor.reviewTitle")}>
              <ul className="list-disc pl-4">
                {pending.map((r) => <li key={r}>{t(`editor.review.${r}`)}</li>)}
              </ul>
            </Notice>
          )}
          <StreamFields key={`${generation}-${removals}-${index}`} stream={stream} onChange={editStream} />
        </Card>
      </fieldset>

      {canManage && (
        <Card padding="lg" className="flex flex-col gap-3">
          <h2 className="text-base font-semibold text-text">{t("preview.title")}</h2>
          <ConnectorPreview key={generation} spec={spec} stream={stream.name} initialBaseUrl={baseUrl} />
        </Card>
      )}
    </div>
  )
}

export const RestConnectorEditorPage: React.FC = () => {
  const { t } = useTranslation("sources")
  const { id } = useParams()
  const { user } = useAuth()
  const canManage = canManageConnectors(user)
  const isNew = id === undefined
  const fetcher = useCallback(async (signal: AbortSignal) => (isNew ? [] : listRestConnectors({ signal })), [isNew])
  const { data, error, isInitialLoading, refetch } = useAsyncResource(fetcher, [isNew])

  if (error) return <ErrorState title={t("connectors.loadError")} message={error.message} onRetry={() => void refetch()} />
  if (isInitialLoading || !data) return <LoadingSpinner />
  if (isNew) return <Editor initial={null} canManage={canManage} />
  const connector = data.find((c) => String(c.id) === id)
  if (!connector) return <ErrorState title={t("editor.notFound")} />
  return <Editor key={connector.id} initial={connector} canManage={canManage} />
}

export default RestConnectorEditorPage
