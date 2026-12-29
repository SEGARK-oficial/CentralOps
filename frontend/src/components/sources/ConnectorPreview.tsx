/** Faz um pedido real com a credencial digitada e mostra o que a definição enxerga. */
import type React from "react"
import { useState } from "react"
import { useTranslation } from "react-i18next"
import { PlayIcon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { previewRestConnector } from "@/services/api"
import type { RestPreview, RestSpec } from "@/services/api"
import { cleanSpec, credentialFields } from "./connectorModel"

export const ConnectorPreview: React.FC<{ spec: RestSpec; stream: string; initialBaseUrl?: string }> = ({ spec, stream, initialBaseUrl = "" }) => {
  const { t } = useTranslation("sources")
  const [config, setConfig] = useState<Record<string, string>>({ base_url: initialBaseUrl })
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<RestPreview | null>(null)
  const [error, setError] = useState<string | null>(null)
  const fields = credentialFields(spec.auth)

  const run = async () => {
    setBusy(true)
    setError(null)
    setResult(null)
    try {
      const sent = Object.fromEntries(fields.map((f) => [f.key, config[f.key] ?? ""]))
      setResult(await previewRestConnector(cleanSpec(spec), stream, sent))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm text-text-secondary">{t("preview.help")}</p>
      <div className="grid gap-3 md:grid-cols-2">
        {fields.map((f) => (
          <Input
            key={f.key}
            type={f.secret ? "password" : "text"}
            autoComplete="off"
            label={t(`preview.fields.${f.key}`)}
            value={config[f.key] ?? ""}
            onChange={(e) => setConfig((c) => ({ ...c, [f.key]: e.target.value }))}
          />
        ))}
      </div>
      <div>
        <Button type="button" variant="outline" loading={busy} disabled={!config.base_url?.trim()} leftIcon={<PlayIcon size={14} />} onClick={() => void run()}>
          {t("preview.run", { stream })}
        </Button>
      </div>
      {error && <Notice variant="danger" announce="action">{error}</Notice>}
      {result && !result.ok && <Notice variant="danger" announce="action" title={t("preview.failed")}>{result.detail}</Notice>}
      {result?.ok && (
        <>
          <Notice variant={result.warnings.length ? "warning" : "success"} announce="action" title={t("preview.read", { count: result.record_count })}>
            {result.warnings.length > 0 && (
              <ul className="list-disc pl-4">
                {result.warnings.map((w) => (
                  <li key={w}>{t(`preview.warnings.${w}`, { keys: result.top_level_keys.join(", ") || "—" })}</li>
                ))}
              </ul>
            )}
            <p>{result.has_next_page ? t("preview.hasNext") : t("preview.noNext")}</p>
          </Notice>
          {result.records.length > 0 && (
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
            <pre tabIndex={0} role="region" aria-label={t("preview.sample")} className="focus-ring max-h-96 overflow-auto rounded-md border border-border bg-surface-tertiary p-3 font-mono text-xs text-text">
              {JSON.stringify(result.records, null, 2)}
            </pre>
          )}
        </>
      )}
    </div>
  )
}
