import type React from "react"
import { useState } from "react"
import { useTranslation } from "react-i18next"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { OCSF_CLASS_NAMES } from "@/data/ocsfTargetCatalog"
import type { RestCursor, RestPagination, RestPaginationType, RestStream } from "@/services/api"
import { formatPairs, PAGINATION_TYPES, parsePairs } from "./connectorModel"

/** Inteiro digitado. Vazio vira 0 e o backend diz qual é o limite. */
const int = (value: string) => Number.parseInt(value, 10) || 0

export const PairsField: React.FC<{
  label: string
  helperText?: string
  value: Record<string, string>
  onChange: (value: Record<string, string>) => void
}> = ({ label, helperText, value, onChange }) => {
  // O texto é a fonte enquanto se digita: reformatar a cada tecla apagaria a linha incompleta.
  const [text, setText] = useState(() => formatPairs(value))
  return (
    <Textarea
      label={label}
      helperText={helperText}
      rows={2}
      className="font-mono"
      value={text}
      onChange={(e) => {
        setText(e.target.value)
        onChange(parsePairs(e.target.value))
      }}
    />
  )
}

export const StreamFields: React.FC<{ stream: RestStream; onChange: (stream: RestStream) => void }> = ({ stream, onChange }) => {
  const { t } = useTranslation("sources")
  const set = (patch: Partial<RestStream>) => onChange({ ...stream, ...patch })
  const page = stream.pagination
  const setPage = (patch: Partial<RestPagination>) => set({ pagination: { ...page, ...patch } })
  const cursor = stream.cursor
  const setCursor = (patch: Partial<RestCursor>) => cursor && set({ cursor: { ...cursor, ...patch } })
  const hasParam = page.type === "page" || page.type === "offset" || page.type === "cursor"
  const hasNext = page.type === "cursor" || page.type === "next_url"

  return (
    <div className="flex flex-col gap-5">
      <div className="grid gap-3 md:grid-cols-2">
        <Input label={t("stream.name")} helperText={t("stream.nameHelp")} value={stream.name} maxLength={41} onChange={(e) => set({ name: e.target.value })} />
        <Input label={t("stream.path")} helperText={t("stream.pathHelp")} value={stream.path} className="font-mono" onChange={(e) => set({ path: e.target.value })} />
        <Input label={t("stream.records")} helperText={t("stream.recordsHelp")} value={stream.records_path} className="font-mono" onChange={(e) => set({ records_path: e.target.value })} />
        <Input label={t("stream.id")} helperText={t("stream.idHelp")} value={stream.id_path ?? ""} className="font-mono" onChange={(e) => set({ id_path: e.target.value })} />
        <Select
          label={t("stream.ocsfClass")}
          helperText={t("stream.ocsfClassHelp")}
          value={stream.ocsf_class_uid}
          options={Object.entries(OCSF_CLASS_NAMES).map(([uid, name]) => ({ value: Number(uid), label: `${uid} · ${name}` }))}
          onChange={(v) => set({ ocsf_class_uid: Number(v) })}
        />
        <Input type="number" min={1} max={1440} label={t("stream.every")} value={Math.round(stream.schedule_seconds / 60)} onChange={(e) => set({ schedule_seconds: int(e.target.value) * 60 })} />
      </div>
      <PairsField label={t("stream.query")} helperText={t("stream.queryHelp")} value={stream.query} onChange={(query) => set({ query })} />

      <fieldset className="flex flex-col gap-3">
        <legend className="mb-2 text-sm font-semibold text-text">{t("stream.incremental")}</legend>
        <Checkbox
          label={t("stream.incrementalOn")}
          description={t("stream.incrementalHelp")}
          checked={cursor != null}
          onChange={(e) => set({ cursor: e.target.checked ? { param: "since", field: "timestamp", format: "iso", lookback_minutes: 60, overlap_minutes: 5 } : null })}
        />
        {cursor && (
          <div className="grid gap-3 md:grid-cols-2">
            <Input label={t("stream.cursorParam")} value={cursor.param} className="font-mono" onChange={(e) => setCursor({ param: e.target.value })} />
            <Input label={t("stream.cursorField")} helperText={t("stream.cursorFieldHelp")} value={cursor.field} className="font-mono" onChange={(e) => setCursor({ field: e.target.value })} />
            <Select
              label={t("stream.cursorFormat")}
              value={cursor.format}
              options={(["iso", "epoch_s", "epoch_ms"] as const).map((f) => ({ value: f, label: t(`stream.formats.${f}`) }))}
              onChange={(v) => setCursor({ format: v as RestCursor["format"] })}
            />
            <Input type="number" min={1} label={t("stream.lookback")} value={cursor.lookback_minutes} onChange={(e) => setCursor({ lookback_minutes: int(e.target.value) })} />
            <Input type="number" min={0} max={1440} label={t("stream.overlap")} helperText={t("stream.overlapHelp")} value={cursor.overlap_minutes} onChange={(e) => setCursor({ overlap_minutes: int(e.target.value) })} />
          </div>
        )}
      </fieldset>

      <fieldset className="flex flex-col gap-3">
        <legend className="mb-2 text-sm font-semibold text-text">{t("stream.pagination")}</legend>
        <div className="grid gap-3 md:grid-cols-2">
          <Select
            label={t("stream.paginationType")}
            value={page.type}
            options={PAGINATION_TYPES.map((p) => ({ value: p, label: t(`stream.paginationTypes.${p}`) }))}
            onChange={(v) => setPage({ type: v as RestPaginationType })}
          />
          {hasParam && <Input label={t("stream.pageParam")} value={page.param ?? ""} className="font-mono" onChange={(e) => setPage({ param: e.target.value })} />}
          {hasNext && (
            <Input
              label={page.type === "cursor" ? t("stream.nextCursor") : t("stream.nextUrl")}
              value={page.next_path ?? ""}
              className="font-mono"
              onChange={(e) => setPage({ next_path: e.target.value })}
            />
          )}
          {page.type === "page" && (
            <Select
              label={t("stream.firstPage")}
              value={page.first_page}
              options={[0, 1].map((n) => ({ value: n, label: String(n) }))}
              onChange={(v) => setPage({ first_page: Number(v) })}
            />
          )}
          <Input label={t("stream.sizeParam")} value={page.size_param ?? ""} className="font-mono" onChange={(e) => setPage({ size_param: e.target.value })} />
          {page.size_param && <Input type="number" min={1} max={10000} label={t("stream.pageSize")} value={page.page_size} onChange={(e) => setPage({ page_size: int(e.target.value) })} />}
        </div>
      </fieldset>
    </div>
  )
}
