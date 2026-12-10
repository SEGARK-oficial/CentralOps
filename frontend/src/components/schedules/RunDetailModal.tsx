"use client"

import type React from "react"
import { useCallback, useState } from "react"
import { useTranslation } from "react-i18next"
import { DownloadIcon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { ErrorState } from "@/components/ui/ErrorState"
import LoadingSpinner from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import * as api from "@/services/api"
import { runResultCount, runStatusLabel } from "./scheduleFormat"

export interface RunDetailModalProps {
  scheduleId: number
  /** `null` = fechado. */
  runId: number | null
  /** Nome da integração que executou. */
  getClientName: (integrationId: number | null | undefined) => string | null
  onClose: () => void
}

function prettyPayload(raw: string | null | undefined): string | null {
  if (!raw?.trim()) return null
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

/** Detalhe de UMA execução (`GET /schedules/{id}/runs/{run_id}`), com o payload. */
export const RunDetailModal: React.FC<RunDetailModalProps> = ({ scheduleId, runId, getClientName, onClose }) => {
  const { t } = useTranslation("schedules")
  const fetcher = useCallback((signal: AbortSignal) => api.getScheduleRun(scheduleId, runId as number, { signal }), [scheduleId, runId])
  const resource = useAsyncResource(fetcher, [fetcher], { enabled: runId !== null, resetOnDepsChange: true })
  const [downloadError, setDownloadError] = useState<string | null>(null)
  const [downloading, setDownloading] = useState(false)

  const run = resource.data
  const count = run ? runResultCount(run) : null
  const payload = prettyPayload(run?.result_json)

  const download = async () => {
    if (!run) return
    setDownloading(true)
    setDownloadError(null)
    try {
      await api.downloadStoredCSV(run.search_id)
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : String(err))
    } finally {
      setDownloading(false)
    }
  }

  return (
    <Modal open={runId !== null} onClose={onClose} title={t("schedules:runDetail.title")} size="xl">
      {resource.isInitialLoading || (!run && !resource.error) ? (
        <LoadingSpinner text={t("schedules:runDetail.loading")} />
      ) : resource.error && !run ? (
        <ErrorState title={t("schedules:runDetail.loadError")} message={resource.error.message} onRetry={() => void resource.refetch()} headingLevel={3} />
      ) : run ? (
        <div className="space-y-4">
          <dl className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:runs.columns.when")}</dt>
              <dd className="text-sm text-text">
                <DateTime value={run.created_at} zone="inline" />
              </dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:runs.columns.status")}</dt>
              <dd className="text-sm text-text">{runStatusLabel(t, run.status)}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:runs.columns.client")}</dt>
              <dd className="text-sm text-text">{getClientName(run.integration_id) ?? t("schedules:runs.clientUnknown")}</dd>
            </div>
            <div>
              <dt className="text-xs text-text-tertiary">{t("schedules:runs.columns.results")}</dt>
              <dd className="text-sm tabular-nums text-text">{count ?? t("schedules:runs.noReading")}</dd>
            </div>
            <div className="sm:col-span-2 lg:col-span-4">
              <dt className="text-xs text-text-tertiary">{t("schedules:runDetail.searchId")}</dt>
              <dd className="break-all font-mono text-xs text-text">{run.search_id}</dd>
            </div>
          </dl>

          {run.error_message && (
            <Notice variant="danger" title={t("schedules:runDetail.errorTitle")}>
              {run.error_message}
            </Notice>
          )}
          {downloadError && (
            <Notice variant="danger" title={t("schedules:runDetail.downloadError")} announce="action">
              {downloadError}
            </Notice>
          )}

          {payload ? (
            <pre className="max-h-[28rem] overflow-auto rounded-lg border border-border bg-surface-tertiary/50 p-4 font-mono text-xs leading-relaxed text-text-secondary">
              {payload}
            </pre>
          ) : (
            <p className="text-sm text-text-secondary">{t("schedules:runDetail.noPayload")}</p>
          )}

          <div className="flex justify-end">
            <Button
              variant="outline"
              size="sm"
              leftIcon={<DownloadIcon size={14} aria-hidden="true" />}
              onClick={() => void download()}
              loading={downloading}
              disabled={!count}
            >
              {t("schedules:runDetail.downloadCsv")}
            </Button>
          </div>
        </div>
      ) : null}
    </Modal>
  )
}

export default RunDetailModal
