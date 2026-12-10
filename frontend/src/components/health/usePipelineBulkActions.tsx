/**
 * Ações em lote da Saúde do pipeline (só integrações):
 *   - Testar conexão — fan-out com `runBulk` (concorrência 4), confirmação
 *     leve acima de 10;
 *   - Reexecutar coleta — `POST /collectors/bulk/run`; "enfileirada" não é
 *     "concluída", recusas listadas por integração e por stream;
 *   - Pausar / Retomar coleta — `POST /integrations/bulk/pause|resume`, com
 *     confirmação que nomeia as integrações e diz o efeito.
 * "Reconhecer alerta" fica de fora de propósito: não há backend.
 */
import type React from "react"
import { useCallback, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { PauseIcon, PlayIcon, PlugZapIcon, RotateCwIcon } from "lucide-react"
import * as api from "@/services/api"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"
import type { BulkAction } from "@/components/ui/BulkActionBar/BulkActionBar"
import { Notice } from "@/components/ui/Notice/Notice"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { chunkedToBulkResult, runBulk, runChunkedBulk, defaultBulkErrorMessage, type BulkResult } from "@/lib/bulk"
import { formatNumber } from "@/lib/intl"
import type { CollectorBulkRunResponse, TestConnectionResponse } from "@/types"
import type { IntegrationRow } from "./pipelineHealthModel"

export type PipelineBulkKind = "test" | "run" | "pause" | "resume"

/** Teste leve sem confirmação até este tamanho. */
export const TEST_CONFIRM_THRESHOLD = 10
const NAME_PREVIEW = 8

interface Outcome {
  kind: PipelineBulkKind
  result: BulkResult<number>
  /** Run: streams enfileirados; pause/resume: já estavam no estado pedido. */
  enqueuedStreams?: number
  unchanged?: number
  /** Run: streams recusados em integrações que tiveram outros enfileirados. */
  streamRefusals?: { integrationId: number; stream: string | null; message: string }[]
}

export function runResultFrom(ids: number[], res: CollectorBulkRunResponse): Outcome {
  const failed = res.errors.map((e) => ({ id: Number(e.id), error: e.message }))
  const succeeded: number[] = []
  const streamRefusals: Outcome["streamRefusals"] = []
  for (const item of res.items) {
    if (item.enqueued.length > 0) {
      succeeded.push(item.integration_id)
      for (const r of item.refused) streamRefusals.push({ integrationId: item.integration_id, stream: r.stream, message: r.message })
    } else {
      failed.push({ id: item.integration_id, error: item.refused.map((r) => r.message).join(" · ") })
    }
  }
  const order = new Map(ids.map((id, i) => [id, i]))
  failed.sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0))
  return { kind: "run", result: { succeeded, failed, skipped: [] }, enqueuedStreams: res.enqueued_streams, streamRefusals }
}

function testFailureDetail(res: TestConnectionResponse): string | null {
  const details = res.details ?? {}
  for (const key of ["error", "message", "detail", "reason"]) {
    const v = (details as Record<string, unknown>)[key]
    if (typeof v === "string" && v.trim()) return v.trim()
  }
  return null
}

export interface UsePipelineBulkActionsParams {
  selectedIds: number[]
  rowsById: ReadonlyMap<number, IntegrationRow>
  canTest: boolean
  canPause: boolean
  /** Depois do lote: manter selecionadas só as falhas. */
  keepSelected: (ids: number[]) => void
  /** Recarrega a tela (o resultado real aparece na saúde). */
  onDone: () => void
}

export function usePipelineBulkActions({
  selectedIds,
  rowsById,
  canTest,
  canPause,
  keepSelected,
  onDone,
}: UsePipelineBulkActionsParams): {
  actions: BulkAction[]
  dialogs: React.ReactNode
  notice: React.ReactNode
  running: PipelineBulkKind | null
} {
  const { t } = useTranslation("dashboard")
  const [confirm, setConfirm] = useState<{ kind: PipelineBulkKind; ids: number[] } | null>(null)
  const [running, setRunning] = useState<PipelineBulkKind | null>(null)
  const [outcome, setOutcome] = useState<Outcome | null>(null)

  const nameOf = useCallback((id: number) => rowsById.get(id)?.name ?? `#${id}`, [rowsById])

  // Contagem de streams por plataforma para a confirmação de "Reexecutar".
  const platformsStreams = useAsyncResource(() => api.listPlatformsStreams(), [], {
    enabled: confirm?.kind === "run",
  })

  const execute = useCallback(
    async (kind: PipelineBulkKind, ids: number[]) => {
      setRunning(kind)
      setOutcome(null)
      try {
        let next: Outcome
        if (kind === "test") {
          const result = await runBulk(
            ids,
            async (id, signal) => {
              const res = await api.testIntegrationConnection(id, { signal, redirectOnForbidden: false })
              if (res.status !== "healthy" && res.status !== "degraded") {
                const detail = testFailureDetail(res)
                throw new Error(
                  detail
                    ? t("pipelineHealthPage.bulk.results.testFailedDetail", { status: res.status, detail })
                    : t("pipelineHealthPage.bulk.results.testFailed", { status: res.status }),
                )
              }
            },
            { concurrency: 4 },
          )
          next = { kind, result }
        } else if (kind === "run") {
          // Blocos de até 500 (o backend recusa o pedido inteiro acima disso).
          const out = await runChunkedBulk(ids, (chunk) => api.bulkRunCollection(chunk))
          next = runResultFrom(ids, {
            processed: out.processed,
            enqueued_integrations: out.responses.reduce((n, r) => n + r.enqueued_integrations, 0),
            enqueued_streams: out.responses.reduce((n, r) => n + r.enqueued_streams, 0),
            items: out.items,
            errors: out.errors,
          })
        } else {
          const out = await runChunkedBulk(ids, (chunk) =>
            kind === "pause" ? api.bulkPauseIntegrations(chunk) : api.bulkResumeIntegrations(chunk),
          )
          next = { kind, result: chunkedToBulkResult(ids, out), unchanged: out.unchanged }
        }
        setOutcome(next)
        keepSelected(next.result.failed.map((f) => f.id))
      } catch (err) {
        // Falha do PEDIDO inteiro (rede, 403, 422): todos falharam com a mensagem do servidor.
        const message = defaultBulkErrorMessage(err)
        setOutcome({ kind, result: { succeeded: [], failed: ids.map((id) => ({ id, error: message })), skipped: [] } })
      } finally {
        setRunning(null)
        onDone()
      }
    },
    [keepSelected, onDone, t],
  )

  const request = useCallback(
    (kind: PipelineBulkKind) => {
      const ids = [...selectedIds]
      if (ids.length === 0) return
      if (kind === "test" && ids.length <= TEST_CONFIRM_THRESHOLD) {
        void execute(kind, ids)
        return
      }
      setConfirm({ kind, ids })
    },
    [execute, selectedIds],
  )

  const count = selectedIds.length
  const pausedSelected = selectedIds.filter((id) => rowsById.get(id)?.state === "paused").length
  const busy = running != null

  const actions: BulkAction[] = [
    {
      key: "test",
      label: t("pipelineHealthPage.bulk.testConnection"),
      icon: <PlugZapIcon size={14} />,
      onClick: () => request("test"),
      disabled: !canTest || busy,
      disabledReason: !canTest ? t("pipelineHealthPage.bulk.needsWrite") : undefined,
      loading: running === "test",
      "data-testid": "pipeline-bulk-test",
    },
    {
      key: "run",
      label: t("pipelineHealthPage.bulk.runCollection"),
      icon: <RotateCwIcon size={14} />,
      onClick: () => request("run"),
      disabled: busy,
      loading: running === "run",
      "data-testid": "pipeline-bulk-run",
    },
    {
      key: "pause",
      label: t("pipelineHealthPage.bulk.pause"),
      icon: <PauseIcon size={14} />,
      onClick: () => request("pause"),
      disabled: !canPause || busy || pausedSelected === count,
      disabledReason: !canPause
        ? t("pipelineHealthPage.bulk.needsPause")
        : pausedSelected === count
          ? t("pipelineHealthPage.bulk.allPaused")
          : undefined,
      loading: running === "pause",
      "data-testid": "pipeline-bulk-pause",
    },
    {
      key: "resume",
      label: t("pipelineHealthPage.bulk.resume"),
      icon: <PlayIcon size={14} />,
      onClick: () => request("resume"),
      disabled: !canPause || busy || pausedSelected === 0,
      disabledReason: !canPause
        ? t("pipelineHealthPage.bulk.needsPause")
        : pausedSelected === 0
          ? t("pipelineHealthPage.bulk.nonePaused")
          : undefined,
      loading: running === "resume",
      "data-testid": "pipeline-bulk-resume",
    },
  ]

  const confirmIds = useMemo(() => confirm?.ids ?? [], [confirm])
  const preview = confirmIds.slice(0, NAME_PREVIEW).map(nameOf)
  const more = confirmIds.length - preview.length
  const confirmPaused = confirmIds.filter((id) => rowsById.get(id)?.state === "paused").length

  const streamCount = useMemo(() => {
    const map = platformsStreams.data?.platforms
    if (!map || confirm?.kind !== "run") return null
    return confirmIds.reduce((sum, id) => {
      const row = rowsById.get(id)
      if (!row || row.state === "paused") return sum
      return sum + (map[row.platform]?.length ?? 0)
    }, 0)
  }, [confirm?.kind, confirmIds, platformsStreams.data, rowsById])

  const namesBlock = (
    <div className="mt-3">
      <p className="text-sm font-medium text-text">{t("pipelineHealthPage.bulk.itemsLabel")}</p>
      <ul className="mt-1 list-disc pl-5 text-sm text-text-secondary" data-testid="pipeline-bulk-confirm-names">
        {preview.map((name, i) => (
          <li key={`${name}-${i}`}>{name}</li>
        ))}
        {more > 0 && <li>{t("pipelineHealthPage.bulk.moreItems", { count: more })}</li>}
      </ul>
    </div>
  )

  const dialogContent: Record<PipelineBulkKind, { title: string; body: React.ReactNode; confirmLabel: string; variant: "primary" | "danger" }> = {
    test: {
      title: t("pipelineHealthPage.bulk.confirmTest.title", { count: confirmIds.length }),
      body: (
        <>
          <p>{t("pipelineHealthPage.bulk.confirmTest.description", { count: confirmIds.length })}</p>
          {namesBlock}
        </>
      ),
      confirmLabel: t("pipelineHealthPage.bulk.testConnection"),
      variant: "primary",
    },
    run: {
      title: t("pipelineHealthPage.bulk.confirmRun.title", { count: confirmIds.length }),
      body: (
        <>
          <p>{t("pipelineHealthPage.bulk.confirmRun.description")}</p>
          {streamCount != null && streamCount > 0 && (
            <p className="mt-2 font-medium text-text" data-testid="pipeline-bulk-run-streams">
              {t("pipelineHealthPage.bulk.confirmRun.streams", { count: streamCount })}
            </p>
          )}
          {confirmPaused > 0 && (
            <p className="mt-2">{t("pipelineHealthPage.bulk.confirmRun.pausedExcluded", { count: confirmPaused })}</p>
          )}
          {namesBlock}
        </>
      ),
      confirmLabel: t("pipelineHealthPage.bulk.runCollection"),
      variant: "primary",
    },
    pause: {
      title: t("pipelineHealthPage.bulk.confirmPause.title", { count: confirmIds.length }),
      body: (
        <>
          <p>{t("pipelineHealthPage.bulk.confirmPause.description")}</p>
          {namesBlock}
        </>
      ),
      confirmLabel: t("pipelineHealthPage.bulk.pause"),
      variant: "danger",
    },
    resume: {
      title: t("pipelineHealthPage.bulk.confirmResume.title", { count: confirmIds.length }),
      body: (
        <>
          <p>{t("pipelineHealthPage.bulk.confirmResume.description")}</p>
          {namesBlock}
        </>
      ),
      confirmLabel: t("pipelineHealthPage.bulk.resume"),
      variant: "primary",
    },
  }

  const dialogs = confirm ? (
    <ConfirmDialog
      open
      title={dialogContent[confirm.kind].title}
      description={dialogContent[confirm.kind].body}
      confirmLabel={dialogContent[confirm.kind].confirmLabel}
      confirmVariant={dialogContent[confirm.kind].variant}
      loading={running != null}
      data-testid="pipeline-bulk-confirm"
      onClose={() => setConfirm(null)}
      onConfirm={async () => {
        const { kind, ids } = confirm
        setConfirm(null)
        await execute(kind, ids)
      }}
    />
  ) : null

  let notice: React.ReactNode = null
  if (outcome) {
    const ok = outcome.result.succeeded.length
    const failed = outcome.result.failed.length
    let title: string | undefined
    if (outcome.kind === "run") {
      title =
        ok > 0
          ? t("pipelineHealthPage.bulk.results.runQueued", {
              count: outcome.enqueuedStreams ?? 0,
              integrations: formatNumber(ok),
            })
          : t("pipelineHealthPage.bulk.results.runNothingQueued")
      if (failed > 0) title = `${title} ${t("pipelineHealthPage.bulk.results.refused", { count: failed })}`
    } else if (outcome.kind === "pause" || outcome.kind === "resume") {
      const changed = ok - (outcome.unchanged ?? 0)
      title = [
        t(`pipelineHealthPage.bulk.results.${outcome.kind}Done`, { count: changed }),
        outcome.unchanged ? t(`pipelineHealthPage.bulk.results.${outcome.kind}Unchanged`, { count: outcome.unchanged }) : null,
        failed > 0 ? t("pipelineHealthPage.bulk.results.failed", { count: failed }) : null,
      ]
        .filter(Boolean)
        .join(" ")
    } else {
      title = t("pipelineHealthPage.bulk.results.testDone", { count: ok }) +
        (failed > 0 ? ` ${t("pipelineHealthPage.bulk.results.failed", { count: failed })}` : "")
    }
    notice = (
      <div className="space-y-2" data-testid="pipeline-bulk-outcome">
        <BulkResultNotice
          result={outcome.result}
          getItemLabel={nameOf}
          title={title}
          retrying={running === outcome.kind}
          onRetryFailed={failed > 0 ? () => void execute(outcome.kind, outcome.result.failed.map((f) => f.id)) : undefined}
          onDismiss={() => setOutcome(null)}
        />
        {outcome.kind === "run" && ok > 0 && (
          <p className="text-xs text-text-secondary">{t("pipelineHealthPage.bulk.results.runNotDone")}</p>
        )}
        {outcome.kind === "run" && (outcome.streamRefusals?.length ?? 0) > 0 && (
          <Notice variant="warning" title={t("pipelineHealthPage.bulk.results.streamRefusals")}>
            <ul className="list-disc pl-5 text-sm">
              {outcome.streamRefusals!.map((r, i) => (
                <li key={`${r.integrationId}-${r.stream ?? "all"}-${i}`}>
                  {t("pipelineHealthPage.bulk.results.streamRefusalItem", {
                    integration: nameOf(r.integrationId),
                    stream: r.stream ?? "—",
                    message: r.message,
                  })}
                </li>
              ))}
            </ul>
          </Notice>
        )}
      </div>
    )
  }

  return { actions, dialogs, notice, running }
}
