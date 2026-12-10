/**
 * Exportação CSV das detecções selecionadas (ação em lote "Exportar CSV").
 *
 * - Instantes em ISO-8601 UTC (`Z`), legíveis por qualquer planilha e sem
 *   ambiguidade de fuso; o cabeçalho diz que é UTC.
 * - Proteção contra injeção de fórmula: célula que começa com `=`, `+`, `-`,
 *   `@`, TAB ou CR ganha um apóstrofo — nome de regra vem de usuário.
 * - BOM UTF-8 para o Excel abrir acentos corretamente.
 */
import { toUtcIso } from "@/lib/intl"
import type { DetectionRead } from "@/types"

export interface DetectionCsvLabels {
  headers: {
    id: string
    organization: string
    rule: string
    ruleId: string
    severity: string
    status: string
    source: string
    occurrences: string
    firstSeen: string
    lastSeen: string
    createdAt: string
    dedupKey: string
  }
  severity: (severityId: number) => string
  status: (status: DetectionRead["status"]) => string
  source: (source: string) => string
}

function cell(value: unknown): string {
  let s = value == null ? "" : String(value)
  if (/^[=+\-@\t\r]/.test(s)) s = `'${s}`
  if (/[",\n\r;]/.test(s)) s = `"${s.replace(/"/g, '""')}"`
  return s
}

export function detectionsToCsv(rows: DetectionRead[], labels: DetectionCsvLabels): string {
  const h = labels.headers
  const header = [
    h.id,
    h.organization,
    h.rule,
    h.ruleId,
    h.severity,
    h.status,
    h.source,
    h.occurrences,
    h.firstSeen,
    h.lastSeen,
    h.createdAt,
    h.dedupKey,
  ]
  const lines = rows.map((d) =>
    [
      d.id,
      d.organization_name ?? d.organization_id,
      d.rule_name ?? "",
      d.rule_id ?? "",
      labels.severity(d.severity_id),
      labels.status(d.status),
      labels.source(d.source),
      d.count ?? 1,
      toUtcIso(d.first_seen) ?? "",
      toUtcIso(d.last_seen) ?? "",
      toUtcIso(d.created_at) ?? "",
      d.dedup_key,
    ]
      .map(cell)
      .join(","),
  )
  return [header.map(cell).join(","), ...lines].join("\r\n")
}

/** Dispara o download no navegador. */
export function downloadCsv(filename: string, csv: string): void {
  const blob = new Blob(["﻿", csv], { type: "text/csv;charset=utf-8" })
  const url = URL.createObjectURL(blob)
  const a = document.createElement("a")
  a.href = url
  a.download = filename
  a.rel = "noopener"
  document.body.appendChild(a)
  a.click()
  a.remove()
  // Revoga no próximo tick: alguns navegadores ainda leem o blob após o click.
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/** `detections-20261209-1342.csv` (hora local de quem exporta). */
export function detectionsCsvFilename(now: Date = new Date()): string {
  const p = (n: number) => String(n).padStart(2, "0")
  return `detections-${now.getFullYear()}${p(now.getMonth() + 1)}${p(now.getDate())}-${p(now.getHours())}${p(now.getMinutes())}.csv`
}
