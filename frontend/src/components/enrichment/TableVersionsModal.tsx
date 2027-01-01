import type React from "react"
import { useCallback, useEffect, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Modal } from "@/components/ui/Modal/Modal"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { Input } from "@/components/ui/Input/Input"
import { Badge } from "@/components/ui/Badge/Badge"
import { Notice } from "@/components/ui/Notice/Notice"
import { SkeletonCard } from "@/components/ui/Skeleton"
import { Tabs, TabsList, TabsTrigger, TabsPanel } from "@/components/ui/Tabs/Tabs"
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard"
import { formatDateTime } from "@/lib/intl"
import { CsvImportPanel, type CsvImportInfo } from "./CsvImportPanel"
import { diffRows } from "./csv"
import { describeError, errorField, staleBaseOf, type StaleBase } from "./enrichmentErrors"
import { LoadFailure } from "./LoadFailure"
import { StaleBaseNotice } from "./StaleBaseNotice"
import * as api from "@/services/api"
import type { EnrichmentTable, EnrichmentTableVersion } from "@/services/api"

interface TableVersionsModalProps {
  open: boolean
  table: EnrichmentTable | null
  /** De quem é a tabela: nomes se repetem entre clientes. */
  organizationName?: string
  onClose: () => void
  /** Chamado após publicar uma versão ou reverter — o pai recarrega a lista de tabelas. */
  onChanged: () => void
  /** O que fazer depois de publicar, quando nenhuma regra usa a tabela ainda. */
  nextStep?: React.ReactNode
}

type Rows = Record<string, Record<string, unknown>>

/** Versão sobre a qual a tela trabalha, e o conteúdo dela para comparar. */
interface Base {
  id: string | null
  number: number | null
  /** `null` = ainda não chegou ou não pôde ser lido. */
  rows: Rows | null
  failed: boolean
}

interface Problem {
  field: "rows" | "commit" | null
  message: string
}

const NO_BASE: Base = { id: null, number: null, rows: {}, failed: false }
const NO_CSV: CsvImportInfo = { discarded: 0, hasContent: false }

const EXAMPLE_EXACT = `{
  "10.0.5.7": { "site": "filial-sp", "criticality": "alta" }
}`

const EXAMPLE_CIDR = `{
  "10.0.0.0/16": { "site": "matriz", "criticality": "normal" },
  "10.0.5.0/24": { "site": "filial-sp", "criticality": "alta" }
}`

/**
 * Publica novas versões de uma tabela e mostra o histórico com rollback.
 *
 * O corpo vem de planilha ou de JSON `{chave: {campo: valor}}`, a mesma forma
 * que a API espera. Publicar SUBSTITUI a tabela inteira, e por isso a tela
 * trabalha sobre uma versão de partida: compara contra ela, a envia junto, e
 * quando outra pessoa publicou no meio o arquivo continua carregado.
 */
export const TableVersionsModal: React.FC<TableVersionsModalProps> = ({
  open,
  table,
  organizationName,
  onClose,
  onChanged,
  nextStep,
}) => {
  const { t } = useTranslation("enrichment")
  const [versions, setVersions] = useState<EnrichmentTableVersion[] | null>(null)
  const [listError, setListError] = useState<string | null>(null)
  const [base, setBase] = useState<Base>(NO_BASE)

  //: "csv" é o padrão porque CMDB, plano de rede e allowlist nascem em
  //: planilha; o JSON continua para quem já exporta nesse formato ou automatiza.
  const [inputMode, setInputMode] = useState<"csv" | "json">("csv")
  const [csvRows, setCsvRows] = useState<Record<string, Record<string, string>> | null>(null)
  const [csvInfo, setCsvInfo] = useState<CsvImportInfo>(NO_CSV)
  //: Trocar a chave remonta o importador vazio depois de publicar.
  const [csvKey, setCsvKey] = useState(0)
  const [rowsText, setRowsText] = useState("")
  const [commitMessage, setCommitMessage] = useState("")
  const [publishing, setPublishing] = useState(false)
  const [problem, setProblem] = useState<Problem | null>(null)
  const [pending, setPending] = useState<Rows | null>(null)
  const [published, setPublished] = useState<{ version: EnrichmentTableVersion; discarded: number } | null>(null)
  const [conflict, setConflict] = useState<{ stale: StaleBase; rows: Rows; base: Base } | null>(null)

  const [rollbackTarget, setRollbackTarget] = useState<EnrichmentTableVersion | null>(null)
  const [rollingBack, setRollingBack] = useState(false)
  const [historyNote, setHistoryNote] = useState<{ ok: boolean; text: string } | null>(null)

  const resultRef = useRef<HTMLDivElement>(null)
  const historyRef = useRef<HTMLDivElement>(null)
  const rowsRef = useRef<HTMLTextAreaElement>(null)
  const commitRef = useRef<HTMLInputElement>(null)

  const tableId = table?.id ?? null
  // Resposta de uma tabela não pode cair na tela de outra, aberta em seguida.
  const currentTable = useRef<string | null>(null)
  currentTable.current = open ? tableId : null

  const dirty = csvInfo.hasContent || rowsText.trim() !== "" || commitMessage.trim() !== ""
  const guard = useUnsavedChangesGuard({
    when: open && dirty && !publishing,
    message: t("tables.versions.discardMessage"),
  })

  /** Traz o conteúdo de uma versão e passa a trabalhar sobre ela. */
  const adoptBase = useCallback(
    async (id: string | null, number: number | null) => {
      if (!tableId || id === null) {
        setBase(NO_BASE)
        return
      }
      setBase({ id, number, rows: null, failed: false })
      try {
        const v = await api.getEnrichmentTableVersion(tableId, id)
        if (currentTable.current !== tableId) return
        setBase({ id, number, rows: v?.rows ?? {}, failed: false })
      } catch {
        if (currentTable.current !== tableId) return
        // Sem o conteúdo vigente não há comparação. A tela diz isso, em vez de
        // afirmar que nada é removido.
        setBase({ id, number, rows: null, failed: true })
      }
    },
    [tableId],
  )

  const loadVersions = useCallback(async (): Promise<EnrichmentTableVersion[] | null> => {
    if (!tableId) return null
    setListError(null)
    try {
      const list = (await api.listEnrichmentTableVersions(tableId)) ?? []
      if (currentTable.current !== tableId) return null
      setVersions(list)
      return list
    } catch (err) {
      if (currentTable.current === tableId) setListError(describeError(err, t))
      return null
    }
  }, [tableId, t])

  const clearDraft = useCallback(() => {
    setCsvRows(null)
    setCsvInfo(NO_CSV)
    setCsvKey((k) => k + 1)
    setRowsText("")
    setCommitMessage("")
    setProblem(null)
    setConflict(null)
  }, [])

  useEffect(() => {
    if (!open || !table) return
    clearDraft()
    setInputMode("csv")
    setPublished(null)
    setHistoryNote(null)
    setVersions(null)
    void (async () => {
      const list = await loadVersions()
      const current = list?.find((v) => v.is_current)
      await adoptBase(current?.id ?? table.current_version_id, current?.version_number ?? null)
    })()
    // Por id: o pai entrega o objeto novo a cada recarga da lista, e recomeçar
    // aí apagaria o arquivo carregado logo depois de publicar.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tableId])

  if (!table) return null

  function fail(field: Problem["field"], message: string) {
    setProblem({ field, message })
    if (field === "rows") rowsRef.current?.focus()
    if (field === "commit") commitRef.current?.focus()
  }

  function handlePublish(e: React.FormEvent) {
    e.preventDefault()
    setProblem(null)
    setPublished(null)

    let rows: Rows
    if (inputMode === "csv") {
      // O importador já entregou o corpo pronto e validado linha a linha; aqui
      // só resta checar que existe algo para publicar.
      if (!csvRows || Object.keys(csvRows).length === 0) {
        fail(null, t("tables.csv.needsRows"))
        return
      }
      rows = csvRows
    } else {
      try {
        const parsed: unknown = JSON.parse(rowsText)
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
          fail("rows", t("tables.versions.mustBeObject"))
          return
        }
        rows = parsed as Rows
      } catch {
        fail("rows", t("tables.versions.invalidJson"))
        return
      }
    }
    if (!commitMessage.trim()) {
      fail("commit", t("tables.versions.commitMessageRequired"))
      return
    }
    // Ficar linha de fora e publicar sem comparar são decisões, não detalhes de
    // um aviso que a pessoa pode não ter lido.
    if ((inputMode === "csv" && csvInfo.discarded > 0) || base.failed) setPending(rows)
    else void publish(rows, base.id)
  }

  /** O commit em si. Compartilhado pelos dois modos de entrada. */
  async function publish(rows: Rows, baseId: string | null) {
    if (!table) return
    const discarded = inputMode === "csv" ? csvInfo.discarded : 0
    setPublishing(true)
    setConflict(null)
    try {
      const version = await api.commitEnrichmentTableVersion(table.id, {
        rows,
        commit_message: commitMessage.trim(),
        base_version_id: baseId,
      })
      clearDraft()
      setHistoryNote(null)
      setPublished({ version, discarded: discarded + (version.invalid_rows ?? 0) })
      // A versão recém-publicada vira a base do próximo diff.
      setBase({ id: version.id, number: version.version_number, rows, failed: false })
      void loadVersions()
      onChanged()
      // O formulário fica longe do aviso num arquivo grande: o foco vai até ele.
      requestAnimationFrame(() => resultRef.current?.focus())
    } catch (err) {
      const stale = staleBaseOf(err)
      if (stale) await showConflict(stale, rows)
      else fail(errorField(err) === "rows" && inputMode === "json" ? "rows" : null, describeError(err, t))
    } finally {
      setPublishing(false)
    }
  }

  async function showConflict(stale: StaleBase, rows: Rows) {
    setConflict({ stale, rows, base })
    void loadVersions()
    await adoptBase(stale.versionId, stale.versionNumber)
  }

  async function handleRollback() {
    if (!table || !rollbackTarget) return
    setRollingBack(true)
    setHistoryNote(null)
    setPublished(null)
    try {
      await api.rollbackEnrichmentTable(table.id, rollbackTarget.id, base.id)
      setHistoryNote({
        ok: true,
        text: t("tables.versions.rolledBack", { version: rollbackTarget.version_number }),
      })
      await Promise.all([loadVersions(), adoptBase(rollbackTarget.id, rollbackTarget.version_number)])
      onChanged()
    } catch (err) {
      const stale = staleBaseOf(err)
      if (stale) {
        await Promise.all([loadVersions(), adoptBase(stale.versionId, stale.versionNumber)])
      }
      setHistoryNote({
        ok: false,
        text: stale ? t("conflict.rollback", { version: stale.versionNumber }) : describeError(err, t),
      })
    } finally {
      setRollingBack(false)
      setRollbackTarget(null)
      // O botão usado some da lista quando a versão passa a ser a vigente.
      requestAnimationFrame(() => historyRef.current?.focus())
    }
  }

  const since =
    conflict && conflict.base.rows && base.rows ? diffRows(conflict.base.rows, base.rows) : null
  const unused = (table.used_by?.length ?? 0) === 0

  return (
    <Modal
      open={open}
      onClose={() => guard.requestDiscard(onClose)}
      title={t("tables.versions.title", { name: table.name })}
      size="xl"
    >
      <div className="space-y-6">
        {organizationName ? (
          <p className="text-sm text-text-secondary" data-testid="table-organization">
            {t("scope.owner", { org: organizationName })}
          </p>
        ) : null}

        <div ref={resultRef} tabIndex={-1} className="rounded focus-ring empty:hidden">
          {published && (
            <Notice
              variant={published.discarded > 0 ? "warning" : "success"}
              title={t("tables.versions.published")}
              data-testid="table-published"
            >
              <p>
                {t("tables.versions.publishedEntries", {
                  version: published.version.version_number,
                  count: published.version.entry_count,
                })}{" "}
                {published.discarded > 0
                  ? t("tables.versions.publishedDiscarded", { count: published.discarded })
                  : null}
              </p>
              {unused ? nextStep : null}
            </Notice>
          )}
        </div>

        {/* ── Publicar nova versão ─────────────────────────────────────── */}
        <form onSubmit={handlePublish} className="min-w-0 space-y-3 rounded-lg border border-border p-4" noValidate>
          <h3 className="text-sm font-semibold">{t("tables.versions.publishNew")}</h3>

          {problem && problem.field === null && (
            <Notice variant="danger" title={problem.message} announce="action" />
          )}

          {conflict && (
            <StaleBaseNotice
              title={t("conflict.tableTitle", { version: conflict.stale.versionNumber })}
              author={conflict.stale.author}
              createdAt={conflict.stale.createdAt}
              message={conflict.stale.message}
              changes={
                since
                  ? t("conflict.tableChanges", {
                      added: since.added.length,
                      changed: since.changed.length,
                      removed: since.removed.length,
                    })
                  : null
              }
              reloadLabel={t("conflict.tableReload", { version: conflict.stale.versionNumber })}
              onReload={() => setConflict(null)}
              overwriteLabel={t("conflict.overwrite")}
              overwriteConfirm={t("conflict.tableOverwriteConfirm", {
                version: conflict.stale.versionNumber,
                author: conflict.stale.author ?? t("conflict.someone"),
              })}
              onOverwrite={() => publish(conflict.rows, conflict.stale.versionId)}
              busy={publishing}
            />
          )}

          {base.failed && (
            <LoadFailure
              title={t("tables.versions.currentUnread")}
              onRetry={() => void adoptBase(base.id, base.number)}
            />
          )}

          {/* Duas origens para o MESMO corpo. O CSV é o padrão porque é o
              formato em que estas tabelas de fato existem; o JSON continua
              para quem automatiza ou já exporta assim. */}
          <Tabs value={inputMode} onValueChange={(v) => setInputMode(v as "csv" | "json")}>
            <TabsList ariaLabel={t("tables.csv.modeLabel")}>
              <TabsTrigger value="csv">{t("tables.csv.modeCsv")}</TabsTrigger>
              <TabsTrigger value="json">{t("tables.csv.modeJson")}</TabsTrigger>
            </TabsList>

            {/* R4-8.1: `TabsTrigger` sem `TabsPanel` correspondente — o
                `aria-controls` de "csv"/"json" apontava pra um id inexistente. */}
            <TabsPanel value={inputMode}>
              {/* Escondido, não desmontado: espiar a aba JSON apagava o arquivo. */}
              <div hidden={inputMode !== "csv"}>
                <CsvImportPanel
                  key={csvKey}
                  matchMode={table.match_mode}
                  currentRows={base.rows ?? undefined}
                  comparable={base.rows !== null}
                  maxBytes={table.max_bytes}
                  onChange={(rows, info) => {
                    setCsvRows(rows)
                    setCsvInfo(info)
                  }}
                />
              </div>
              {inputMode === "json" && (
                <Textarea
                  ref={rowsRef}
                  label={t("tables.versions.rowsLabel")}
                  value={rowsText}
                  onChange={(e) => setRowsText(e.target.value)}
                  rows={8}
                  className="font-mono text-xs"
                  placeholder={table.match_mode === "cidr" ? EXAMPLE_CIDR : EXAMPLE_EXACT}
                  error={problem?.field === "rows" ? problem.message : undefined}
                  helperText={
                    table.match_mode === "cidr"
                      ? t("tables.versions.rowsHelperCidr")
                      : t("tables.versions.rowsHelperExact")
                  }
                />
              )}
            </TabsPanel>
          </Tabs>

          <Input
            ref={commitRef}
            label={t("tables.versions.commitMessage")}
            value={commitMessage}
            onChange={(e) => setCommitMessage(e.target.value)}
            placeholder={t("tables.versions.commitMessagePlaceholder")}
            error={problem?.field === "commit" ? problem.message : undefined}
          />

          <div className="flex justify-end">
            <Button type="submit" variant="primary" loading={publishing}>
              {t("tables.versions.publish")}
            </Button>
          </div>
        </form>

        {/* ── Histórico ────────────────────────────────────────────────── */}
        <div className="space-y-2">
          <h3 className="text-sm font-semibold">{t("tables.versions.history")}</h3>

          <div ref={historyRef} tabIndex={-1} className="rounded focus-ring empty:hidden">
            {historyNote && (
              <Notice
                variant={historyNote.ok ? "success" : "danger"}
                title={historyNote.text}
                announce="action"
              />
            )}
          </div>

          {listError ? (
            <LoadFailure title={listError} onRetry={() => void loadVersions()} />
          ) : versions === null ? (
            <SkeletonCard />
          ) : versions.length === 0 ? (
            <p className="text-sm text-text-tertiary">{t("tables.versions.empty")}</p>
          ) : (
            <ul className="divide-y divide-border rounded-lg border border-border">
              {versions.map((v) => (
                <li key={v.id} className="flex flex-wrap items-center justify-between gap-3 p-3">
                  <div className="min-w-0 flex-1 basis-48">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono text-sm">v{v.version_number}</span>
                      {v.is_current && <Badge variant="success">{t("tables.versions.current")}</Badge>}
                      {v.invalid_rows > 0 && (
                        <Badge variant="warning">
                          {t("tables.versions.invalidCount", { count: v.invalid_rows })}
                        </Badge>
                      )}
                    </div>
                    <p className="break-words text-sm text-text-secondary">{v.commit_message}</p>
                    <p className="text-xs text-text-tertiary">
                      {t("tables.versions.entriesShort", { count: v.entry_count })}
                      {v.created_at
                        ? ` · ${formatDateTime(v.created_at, { dateStyle: "short", timeStyle: "short", withZone: true })}`
                        : ""}
                      {v.author ? ` · ${v.author}` : ""}
                    </p>
                  </div>
                  {!v.is_current && (
                    <Button variant="outline" size="sm" onClick={() => setRollbackTarget(v)}>
                      {t("tables.versions.rollback")}
                    </Button>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <ConfirmDialog
        open={pending !== null}
        title={
          csvInfo.discarded > 0 && inputMode === "csv"
            ? t("tables.versions.discardTitle", { count: csvInfo.discarded })
            : t("tables.versions.blindTitle")
        }
        description={
          <div className="space-y-2">
            {csvInfo.discarded > 0 && inputMode === "csv" ? (
              <p>
                {t("tables.versions.discardBody", {
                  count: csvInfo.discarded,
                  valid: Object.keys(pending ?? {}).length,
                })}
              </p>
            ) : null}
            {base.failed ? <p>{t("tables.versions.blindBody")}</p> : null}
          </div>
        }
        confirmLabel={t("tables.versions.publishAnyway")}
        onConfirm={() => {
          const rows = pending
          setPending(null)
          if (rows) void publish(rows, base.id)
        }}
        onClose={() => setPending(null)}
      />
      <ConfirmDialog
        open={rollbackTarget !== null}
        title={t("tables.versions.rollbackTitle", { version: rollbackTarget?.version_number })}
        description={t("tables.versions.rollbackBody", {
          version: rollbackTarget?.version_number,
          count: rollbackTarget?.entry_count,
        })}
        confirmVariant="primary"
        confirmLabel={t("tables.versions.rollbackConfirm", { version: rollbackTarget?.version_number })}
        loading={rollingBack}
        onConfirm={handleRollback}
        onClose={() => setRollbackTarget(null)}
      />
      {guard.dialog}
    </Modal>
  )
}

export default TableVersionsModal
