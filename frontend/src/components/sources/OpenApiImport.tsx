/** Documento OpenAPI (colado ou arquivo) → escolha dos endpoints que viram stream. */
import type React from "react"
import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { importOpenApi } from "@/services/api"
import type { OpenApiCandidate, OpenApiDraft } from "@/services/api"

const MAX_BYTES = 5 * 1024 * 1024
const MAX_STREAMS = 30
/** Endpoints mostrados sem busca: APIs grandes passam de quinhentos. */
const VISIBLE = 25

export const OpenApiImport: React.FC<{ onApply: (draft: OpenApiDraft, chosen: OpenApiCandidate[]) => void }> = ({ onApply }) => {
  const { t } = useTranslation("sources")
  const [content, setContent] = useState("")
  const [draft, setDraft] = useState<OpenApiDraft | null>(null)
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set())
  const [filter, setFilter] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const read = async (text: string) => {
    setBusy(true)
    setError(null)
    setDraft(null)
    try {
      const result = await importOpenApi(text)
      setDraft(result)
      setChosen(new Set(result.candidates.filter((c) => c.suggested).slice(0, 5).map((c) => c.stream.name)))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }
  const readFile = async (file: File | undefined) => {
    if (!file) return
    if (file.size > MAX_BYTES) {
      setError(t("import.tooLarge"))
      return
    }
    await read(await file.text())
  }
  const toggle = (name: string) =>
    setChosen((prev) => {
      const next = new Set(prev)
      if (!next.delete(name)) next.add(name)
      return next
    })

  const wanted = filter.trim().toLowerCase()
  const matching = (draft?.candidates ?? []).filter((c) => `${c.stream.path} ${c.stream.description}`.toLowerCase().includes(wanted))

  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm text-text-secondary">{t("import.help")}</p>
      <Input type="file" accept=".json,.yaml,.yml" label={t("import.file")} disabled={busy} onChange={(e) => void readFile(e.target.files?.[0])} />
      <Textarea label={t("import.paste")} rows={4} className="font-mono" value={content} onChange={(e) => setContent(e.target.value)} />
      <div>
        <Button type="button" variant="outline" loading={busy} disabled={!content.trim()} onClick={() => void read(content)}>
          {t("import.read")}
        </Button>
      </div>
      {error && <Notice variant="danger" announce="action">{error}</Notice>}
      {draft && draft.candidates.length === 0 && <Notice variant="warning" announce="action">{t("import.none")}</Notice>}
      {draft && draft.candidates.length > 0 && (
        <fieldset className="flex flex-col gap-3">
          <legend className="mb-2 text-sm font-semibold text-text">{t("import.choose", { count: draft.candidates.length })}</legend>
          {draft.skipped.path_params > 0 && (
            <p className="text-sm text-text-secondary">{t("import.skipped", { count: draft.skipped.path_params })}</p>
          )}
          {draft.candidates.length > VISIBLE && <Input type="search" label={t("import.filter")} value={filter} onChange={(e) => setFilter(e.target.value)} />}
          <div className="flex max-h-80 flex-col gap-2 overflow-auto">
            {matching.slice(0, VISIBLE).map((c) => (
              <Checkbox
                key={c.stream.name}
                label={<span className="break-all font-mono">{c.stream.path}</span>}
                description={c.stream.description || undefined}
                checked={chosen.has(c.stream.name)}
                disabled={!chosen.has(c.stream.name) && chosen.size >= MAX_STREAMS}
                onChange={() => toggle(c.stream.name)}
              />
            ))}
          </div>
          {matching.length > VISIBLE && <p className="text-sm text-text-secondary">{t("import.more", { count: matching.length - VISIBLE })}</p>}
          <div>
            <Button type="button" disabled={chosen.size === 0} onClick={() => onApply(draft, draft.candidates.filter((c) => chosen.has(c.stream.name)))}>
              {t("import.apply", { count: chosen.size })}
            </Button>
          </div>
        </fieldset>
      )}
    </div>
  )
}
