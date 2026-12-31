/**
 * SyslogSourcesPanel — fontes syslog de uma integração push.
 *
 * Auto-oculta para fontes pull (mesmo critério do IngestSourcePanel: 422 em
 * getIngestInfo). Cadastra QUEM pode falar syslog conosco (CIDR de origem,
 * porta/transporte), POR ONDE chega (direto no receptor ou por um agente do
 * cliente) e PARA QUAL stream, por conteúdo (classificador com detectores de
 * fábrica ou JMESPath). Traz um testador de linha: cola o que o aparelho manda
 * e vê o stream escolhido antes de salvar.
 */
import type React from "react"
import { useCallback, useEffect, useState } from "react"
import { PencilIcon, RadioIcon, Trash2Icon, FlaskConicalIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import type { SyslogSource } from "@/services/api"
import { Card } from "@/components/ui/Card/Card"
import { Button } from "@/components/ui/Button/Button"
import { Badge } from "@/components/ui/Badge/Badge"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { ErrorState } from "@/components/ui/ErrorState"
import { Notice } from "@/components/ui/Notice/Notice"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { SyslogSourceForm, type SourceClassifierDraft } from "@/components/integrations/SyslogSourceForm"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { formatDate } from "@/lib/intl"

interface Props {
  integrationId: number
  /** Cliente da integração: de onde saem os agentes oferecidos em "Por onde chega". */
  organizationId?: number
  canManage?: boolean
}

export const SyslogSourcesPanel: React.FC<Props> = ({ integrationId, organizationId, canManage = true }) => {
  const { t } = useTranslation("integrations")
  const [hidden, setHidden] = useState(false)
  const [streams, setStreams] = useState<string[]>([])
  // null = ainda sem resposta. "Nenhuma fonte" só se afirma com a lista em mãos.
  const [sources, setSources] = useState<SyslogSource[] | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const [editing, setEditing] = useState<SyslogSource | null>(null)
  // Troca a `key` do formulário para ele renascer limpo depois de um cadastro.
  const [formRound, setFormRound] = useState(0)
  const [draft, setDraft] = useState<SourceClassifierDraft | null>(null)
  const [deleting, setDeleting] = useState<SyslogSource | null>(null)
  const [removing, setRemoving] = useState(false)

  const [testLine, setTestLine] = useState("")
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<api.SyslogClassifyTest | null>(null)

  const agents = useAsyncResource((signal) => api.listAgents(organizationId, { signal }), [organizationId], {
    enabled: canManage && !hidden && organizationId !== undefined,
    resetOnDepsChange: true,
  })

  const reload = useCallback(async () => {
    setLoadError(null)
    try {
      const list = await api.listSyslogSources(integrationId)
      setSources(Array.isArray(list) ? list : [])
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : t("syslog.loadError"))
    }
  }, [integrationId, t])

  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const info = await api.getIngestInfo(integrationId)
        if (cancelled) return
        if (!info || info.transport !== "push") {
          setHidden(true)
          return
        }
        setStreams(info.streams ?? [])
        await reload()
      } catch {
        if (!cancelled) setHidden(true)
      }
    })()
    return () => {
      cancelled = true
    }
  }, [integrationId, reload])

  const startEdit = (src: SyslogSource) => {
    setActionError(null)
    setNotice(null)
    setEditing(src)
  }

  // O formulário renasce a cada edição (`key`): o foco vai para o primeiro campo dele.
  useEffect(() => {
    if (editing) document.getElementById("syslog-source-name")?.focus()
  }, [editing])

  /** Sai da edição devolvendo o foco a quem a abriu. */
  const endEdit = (src: SyslogSource) => {
    setEditing(null)
    document.getElementById(`syslog-edit-${src.id}`)?.focus()
  }

  const handleSaved = (saved: SyslogSource) => {
    if (editing) {
      setSources((prev) => (prev ?? []).map((s) => (s.id === saved.id ? saved : s)))
      endEdit(editing)
      setNotice(saved.agent_id ? t("syslog.form.updatedAgent", { name: saved.name }) : t("syslog.form.updated", { name: saved.name }))
    } else {
      setSources((prev) => [...(prev ?? []), saved])
      setFormRound((n) => n + 1)
      setNotice(saved.agent_id ? t("syslog.form.createdAgent", { name: saved.name }) : t("syslog.form.created", { name: saved.name }))
    }
  }

  const handleDelete = async () => {
    if (!deleting) return
    setActionError(null)
    setNotice(null)
    setRemoving(true)
    try {
      await api.deleteSyslogSource(deleting.id)
      setSources((prev) => (prev ?? []).filter((s) => s.id !== deleting.id))
      if (editing?.id === deleting.id) setEditing(null)
      setNotice(t("syslog.form.deleted", { name: deleting.name }))
    } catch (e) {
      setActionError(e instanceof Error ? e.message : t("syslog.form.deleteError"))
    } finally {
      setRemoving(false)
      setDeleting(null)
    }
  }

  const handleTest = async () => {
    if (!testLine.trim()) return
    const rules = draft?.rules ?? []
    setTesting(true)
    setTestResult(null)
    setActionError(null)
    try {
      const res = await api.testSyslogClassifier({
        line: testLine,
        classifier: rules.length ? { rules } : undefined,
        default_stream: draft?.defaultStream || streams[0] || undefined,
      })
      setTestResult(res)
    } catch (e) {
      setActionError(e instanceof Error ? e.message : String(e))
    } finally {
      setTesting(false)
    }
  }

  if (hidden) return null

  return (
    <Card className="space-y-4 p-5" data-testid="syslog-sources">
      <div className="flex items-center gap-3">
        <RadioIcon size={18} className="shrink-0 text-primary-600" aria-hidden />
        <div>
          <h3 className="text-sm font-semibold text-text">{t("syslog.title")}</h3>
          <p className="text-xs text-text-secondary">{t("syslog.help")}</p>
        </div>
      </div>

      {loadError ? (
        <ErrorState title={t("syslog.loadError")} message={loadError} onRetry={() => void reload()} headingLevel={4} />
      ) : !sources ? (
        <div role="status" aria-label={t("syslog.loading")}>
          <SkeletonCard lines={2} />
        </div>
      ) : sources.length === 0 ? (
        <Notice variant="warning">{t("syslog.empty")}</Notice>
      ) : (
        // `relative`: sem ele o `sr-only` do cabeçalho escapa da rolagem e alarga a página.
        <div className="relative overflow-x-auto">
          <table className="w-full text-xs">
            <thead className="text-left text-text-tertiary">
              <tr>
                <th className="py-1 pr-3">{t("syslog.col.name")}</th>
                <th className="py-1 pr-3">{t("syslog.col.cidr")}</th>
                <th className="py-1 pr-3">{t("syslog.col.via")}</th>
                <th className="py-1 pr-3">{t("syslog.col.port")}</th>
                <th className="py-1 pr-3">{t("syslog.col.transport")}</th>
                <th className="py-1 pr-3">{t("syslog.col.defaultStream")}</th>
                <th className="py-1 pr-3">{t("syslog.col.rules")}</th>
                <th className="py-1 pr-3">{t("syslog.col.state")}</th>
                {canManage && <th className="py-1"><span className="sr-only">{t("syslog.col.actions")}</span></th>}
              </tr>
            </thead>
            <tbody>
              {sources.map((s) => (
                <tr key={s.id} className="border-t border-border" data-testid={`syslog-source-${s.id}`}>
                  <td className="py-1.5 pr-3 font-medium text-text">
                    {s.name}
                    <span className="block font-normal text-text-tertiary">{t("syslog.col.timezone", { tz: s.timezone ?? "UTC" })}</span>
                  </td>
                  <td className="py-1.5 pr-3"><code>{s.source_cidr}</code></td>
                  <td className="py-1.5 pr-3">
                    {s.agent_id ? t("syslog.col.viaAgent", { name: s.agent_name ?? `#${s.agent_id}` }) : t("syslog.col.viaDirect")}
                  </td>
                  <td className="py-1.5 pr-3">
                    {s.agent_id ? <span className="text-text-tertiary">{t("syslog.col.portUnused")}</span> : s.listen_port ?? t("syslog.col.anyPort")}
                  </td>
                  <td className="py-1.5 pr-3">
                    <span className="uppercase">{s.transport === "any" ? t("syslog.col.anyPort") : s.transport}</span>
                    {s.client_cert && (
                      <span className="block text-text-tertiary">
                        {t("syslog.col.clientCert", { subject: s.client_cert.subject, date: formatDate(s.client_cert.expires_at) })}
                      </span>
                    )}
                  </td>
                  <td className="py-1.5 pr-3"><Badge variant="default" size="sm">{s.default_stream}</Badge></td>
                  <td className="py-1.5 pr-3">{s.classifier.rules.length}</td>
                  <td className="py-1.5 pr-3">
                    <Badge variant={s.enabled ? "success" : "default"} size="sm">
                      {s.enabled ? t("syslog.col.enabled") : t("syslog.col.disabled")}
                    </Badge>
                  </td>
                  {canManage && (
                    <td className="whitespace-nowrap py-1.5 text-right">
                      <Button id={`syslog-edit-${s.id}`} type="button" size="sm" variant="ghost" aria-label={t("syslog.form.editAria", { name: s.name })} onClick={() => startEdit(s)}>
                        <PencilIcon size={14} />
                      </Button>
                      <Button type="button" size="sm" variant="ghost" aria-label={t("syslog.form.deleteAria", { name: s.name })} onClick={() => setDeleting(s)}>
                        <Trash2Icon size={14} />
                      </Button>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {canManage && (
        <SyslogSourceForm
          key={editing ? `edit-${editing.id}` : `new-${formRound}`}
          className="rounded-md border border-border p-3"
          title={editing ? t("syslog.form.editTitle", { name: editing.name }) : t("syslog.form.newTitle")}
          integrationId={integrationId}
          streams={streams}
          editing={editing}
          agentChoices={
            organizationId === undefined
              ? undefined
              : { agents: agents.data, error: agents.data ? null : agents.error?.message, onRetry: () => void agents.refetch() }
          }
          onSaved={handleSaved}
          onCancel={editing ? () => endEdit(editing) : undefined}
          onClassifierChange={setDraft}
        />
      )}
      <p role="status" className="text-xs text-text-secondary">{notice}</p>

      {/* Testador de linha: vê o stream antes de salvar. */}
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <FlaskConicalIcon size={14} className="text-primary-600" aria-hidden />
          <span className="text-xs font-medium text-text-secondary">{t("syslog.test.title")}</span>
        </div>
        <Textarea rows={2} placeholder={t("syslog.test.placeholder")} value={testLine} onChange={(e) => setTestLine(e.target.value)} data-testid="syslog-test-line" />
        <div className="flex items-center gap-3">
          <Button type="button" size="sm" variant="outline" loading={testing} disabled={!testLine.trim()} onClick={() => void handleTest()} data-testid="syslog-test-run">
            {t("syslog.test.run")}
          </Button>
          {testResult && (
            <span className="text-xs text-text" data-testid="syslog-test-result">
              {t("syslog.test.stream")}: <Badge variant="default" size="sm">{testResult.stream ?? "—"}</Badge>{" "}
              ({testResult.matched_rule ? t("syslog.test.matched") : t("syslog.test.noMatch")}) · {t("syslog.test.format")}:{" "}
              {String(testResult.parsed.format)} · {t("syslog.test.host")}: {String(testResult.parsed.host ?? "—")} · {t("syslog.test.app")}:{" "}
              {String(testResult.parsed.app ?? "—")}
            </span>
          )}
        </div>
      </div>

      {actionError && (
        <p className="text-xs text-danger-600" role="alert" aria-live="assertive">
          {actionError}
        </p>
      )}

      <ConfirmDialog
        open={deleting !== null}
        title={t("syslog.form.deleteTitle")}
        description={
          deleting?.agent_id
            ? t("syslog.form.deleteConfirmAgent", { name: deleting.name })
            : t("syslog.form.deleteConfirm", { name: deleting?.name ?? "" })
        }
        confirmLabel={t("syslog.form.deleteAction")}
        confirmVariant="danger"
        loading={removing}
        onConfirm={handleDelete}
        onClose={() => setDeleting(null)}
        data-testid="syslog-delete-dialog"
      />
    </Card>
  )
}
