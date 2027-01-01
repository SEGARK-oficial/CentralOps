import type React from "react"
import { useEffect, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { Link } from "react-router-dom"
import { PlayIcon } from "lucide-react"
import { Badge, type BadgeProps } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { JsonViewer } from "@/components/shared/JsonViewer"
import { describeError } from "./enrichmentErrors"
import { LoadFailure } from "./LoadFailure"
import * as api from "@/services/api"
import type {
  EnrichmentDryRunResponse,
  EnrichmentDryRunStatus,
  EnrichmentPolicy,
  EnrichmentRule,
  EnrichmentSampleSource,
} from "@/services/api"

const SAMPLE_PLACEHOLDER = `{
  "_centralops": { "organization_id": 1 },
  "normalized": { "src_endpoint": { "ip": "10.0.5.7" } },
  "raw": {}
}`

const STATUS_VARIANT: Record<EnrichmentDryRunStatus, BadgeProps["variant"]> = {
  hit: "success",
  miss: "warning",
  not_applicable: "default",
  not_tested: "primary",
  error: "danger",
}

interface Props {
  policy: EnrichmentPolicy
  rules: EnrichmentRule[]
}

function printValue(value: unknown): string {
  return typeof value === "string" ? value : (JSON.stringify(value) ?? "")
}

/**
 * Teste a seco das regras do editor, com as tabelas publicadas da organização.
 *
 * O resultado é POR REGRA e com motivo. Antes vinha só "+0 bytes", que não
 * separava "a chave não está na tabela" de "o evento não tem o campo" nem de
 * "isto não foi testado porque depende de consulta externa".
 */
export const DryRunPanel: React.FC<Props> = ({ policy, rules }) => {
  const { t } = useTranslation("enrichment")
  const [sampleText, setSampleText] = useState(SAMPLE_PLACEHOLDER)
  const [sampleLabel, setSampleLabel] = useState<string | null>(null)
  const [sampleNote, setSampleNote] = useState<string | null>(null)
  const [sampleError, setSampleError] = useState<string | null>(null)
  const [origins, setOrigins] = useState<EnrichmentSampleSource[]>([])
  const [originsState, setOriginsState] = useState<"ok" | "failed" | "unavailable">("ok")
  const [pick, setPick] = useState("")
  const [loadingSample, setLoadingSample] = useState(false)
  const [running, setRunning] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<{ data: EnrichmentDryRunResponse; rules: EnrichmentRule[] } | null>(null)
  const sampleRef = useRef<HTMLTextAreaElement>(null)
  const organizationId = policy.organization_id

  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let cancelled = false
    void (async () => {
      try {
        const res = await api.listEnrichmentSampleSources({ organization_id: organizationId })
        if (cancelled) return
        const list = res?.sources ?? []
        setOrigins(list)
        setOriginsState(res && res.available === false ? "unavailable" : "ok")
        setPick((current) => current || (list[0] ? `${list[0].vendor}|${list[0].event_type}` : ""))
      } catch {
        // O teste com JSON colado continua funcionando sem isto.
        if (!cancelled) setOriginsState("failed")
      }
    })()
    return () => {
      cancelled = true
    }
  }, [organizationId, attempt])

  async function loadRealEvent() {
    const [vendor, eventType] = pick.split("|")
    if (!vendor || !eventType) return
    setLoadingSample(true)
    setSampleNote(null)
    setError(null)
    try {
      const res = await api.getEnrichmentSampleEvent({
        organization_id: organizationId,
        vendor,
        event_type: eventType,
      })
      if (!res.event) {
        setSampleNote(res.message ?? t("policies.page.noSamples"))
        return
      }
      setSampleText(JSON.stringify(res.event, null, 2))
      setSampleError(null)
      setSampleLabel(
        res.mapping_version_number != null
          ? t("policies.versions.dryRun.sampleFrom", {
              origin: `${vendor} · ${eventType}`,
              version: res.mapping_version_number,
            })
          : `${vendor} · ${eventType}`,
      )
    } catch (err) {
      setError(describeError(err, t))
    } finally {
      setLoadingSample(false)
    }
  }

  async function run() {
    setError(null)
    setSampleError(null)
    setResult(null)
    if (rules.length === 0) {
      setError(t("policies.versions.dryRun.needsRules"))
      return
    }
    let sample: Record<string, unknown>
    try {
      sample = JSON.parse(sampleText)
      if (typeof sample !== "object" || sample === null || Array.isArray(sample)) throw new Error()
    } catch {
      setSampleError(t("policies.versions.dryRun.invalidSample"))
      sampleRef.current?.focus()
      return
    }
    setRunning(true)
    try {
      const data = await api.dryRunEnrichment({ rules, sample, policy_id: policy.id })
      setResult({ data, rules })
    } catch (err) {
      setError(describeError(err, t))
    } finally {
      setRunning(false)
    }
  }

  const byRule = result?.data.rules ?? []
  const hits = byRule.filter((r) => r.status === "hit").length
  const external = byRule.some((r) => r.status === "not_tested" && r.reason === "external")

  return (
    <Card>
      <div className="space-y-3 p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold">{t("policies.versions.dryRun.title")}</h3>
          <Button
            type="button"
            variant="outline"
            size="sm"
            loading={running}
            onClick={() => void run()}
            leftIcon={<PlayIcon size={12} />}
          >
            {t("policies.versions.dryRun.run")}
          </Button>
        </div>
        <p className="text-xs text-text-tertiary">{t("policies.versions.dryRun.scope")}</p>

        {originsState === "failed" ? (
          <LoadFailure
            title={t("policies.versions.dryRun.originsFailed")}
            onRetry={() => setAttempt((n) => n + 1)}
          />
        ) : originsState === "unavailable" ? (
          <Notice variant="warning" title={t("policies.versions.dryRun.originsUnavailable")} />
        ) : origins.length > 0 ? (
          <div className="flex flex-wrap items-end gap-2">
            <div className="min-w-0 flex-1 basis-44">
              <Select
                label={t("policies.page.sampleSource")}
                value={pick}
                onValueChange={(v) => setPick(String(v))}
                options={origins.map((o) => ({
                  value: `${o.vendor}|${o.event_type}`,
                  label: t("policies.versions.dryRun.origin", {
                    origin: `${o.vendor} · ${o.event_type}`,
                    count: o.sample_count,
                  }),
                }))}
                size="sm"
              />
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              loading={loadingSample}
              onClick={() => void loadRealEvent()}
            >
              {t("policies.page.useRealSample")}
            </Button>
          </div>
        ) : null}
        {sampleNote && <Notice variant="warning" title={sampleNote} announce="action" />}
        {sampleLabel && (
          <Badge variant="default" className="max-w-full whitespace-normal break-words" data-testid="sample-label">
            {sampleLabel}
          </Badge>
        )}
        <Textarea
          ref={sampleRef}
          label={t("policies.versions.dryRun.sample")}
          value={sampleText}
          onChange={(e) => {
            setSampleText(e.target.value)
            setSampleLabel(null)
          }}
          rows={8}
          className="font-mono text-xs"
          error={sampleError ?? undefined}
        />
        {error && <Notice variant="danger" title={error} announce="action" />}

        {result && (
          <div className="space-y-3" data-testid="dry-run-result">
            <p role="status" className="text-sm font-medium">
              {byRule.length > 0
                ? t("policies.versions.dryRun.summary", { hits, count: byRule.length })
                : t("policies.versions.dryRun.bytesAdded", { count: result.data.bytes_added })}
            </p>
            {result.rules !== rules && (
              <p className="text-xs text-warning-800">{t("policies.versions.dryRun.outdated")}</p>
            )}
            <ul className="space-y-2">
              {byRule.map((r) => (
                <li
                  key={`${r.rule_index}-${r.rule_id}`}
                  className="rounded-md border border-border p-2 text-xs"
                  data-testid={`dry-run-rule-${r.rule_index}`}
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="break-all font-mono">{r.rule_id}</span>
                    <Badge variant={STATUS_VARIANT[r.status] ?? "default"}>
                      {t(`policies.versions.dryRun.status.${r.status}`)}
                    </Badge>
                  </div>
                  <p className="mt-1 break-words text-text-secondary">{r.message}</p>
                  {r.written.length > 0 && (
                    <ul className="mt-1 space-y-0.5">
                      {r.written.map((w) => (
                        <li key={w.target} className="break-all font-mono text-text-tertiary">
                          {w.target.replace(/^_centralops\.enrichment\./, "")} = {printValue(w.value)}
                        </li>
                      ))}
                    </ul>
                  )}
                </li>
              ))}
            </ul>
            {external && (
              <p className="text-xs">
                {t("policies.versions.dryRun.external")}{" "}
                <Link to="/enrichment/sources" className="rounded text-stage-enrich underline focus-ring">
                  {t("policies.versions.dryRun.externalLink")}
                </Link>
              </p>
            )}
            <details className="text-xs">
              <summary className="cursor-pointer rounded text-text-secondary focus-ring">
                {t("policies.versions.dryRun.enriched")}
              </summary>
              <div className="mt-2 max-h-64 overflow-auto rounded-md border border-border p-2">
                <JsonViewer data={result.data.enriched} collapseLevel={4} />
              </div>
            </details>
          </div>
        )}
      </div>
    </Card>
  )
}

export default DryRunPanel
