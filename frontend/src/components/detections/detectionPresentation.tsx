/**
 * Vocabulário visual único das detecções — lista, cartão mobile, drawer,
 * confirmação e CSV leem daqui. Antes a tabela e o drawer tinham cada um seu
 * mapa de cor de status/severidade (e discordavam: "Aberta" âmbar na lista,
 * vermelha no drawer).
 *
 * Regra de cor: SEVERIDADE é o único canal com matiz de alerta (Alta = âmbar,
 * Crítica/Fatal = vermelho, via `detectionSeverityEncoding`). STATUS é estado
 * de triagem, não urgência: fica neutro, distinguido por rótulo + ícone, para
 * não competir com a severidade nem repetir o âmbar de "Alta".
 */
import type React from "react"
import { useTranslation } from "react-i18next"
import { CheckIcon, CircleDotIcon, EyeIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { detectionSeverityEncoding } from "@/lib/severity"
import { cn } from "@/lib/utils"
import type { DetectionSource, DetectionStatus } from "@/types"

export const DETECTION_STATUSES: readonly DetectionStatus[] = ["open", "ack", "closed"] as const
export const DETECTION_SOURCES: readonly DetectionSource[] = ["scheduled_query", "live_query", "correlation", "inflight"] as const
/** Severidades OCSF selecionáveis no filtro (99/Other fica de fora, como no backend). */
export const DETECTION_SEVERITY_IDS: readonly number[] = [6, 5, 4, 3, 2, 1] as const
/** Crítica (5) e Fatal (6) — o que a confirmação de "Encerrar" destaca. */
export const isCriticalSeverity = (severityId: number) => severityId >= 5 && severityId <= 6

const SOURCE_KEYS: Record<DetectionSource, string> = {
  scheduled_query: "detections:source.scheduled_query",
  live_query: "detections:source.live_query",
  correlation: "detections:source.correlation",
  inflight: "detections:source.inflight",
}

/** Chave i18n da fonte; fonte desconhecida cai num rótulo genérico com o valor. */
export function sourceLabel(t: (key: string, opts?: Record<string, unknown>) => string, source: string): string {
  const key = SOURCE_KEYS[source as DetectionSource]
  return key ? t(key) : t("detections:source.unknown", { value: source })
}

export function statusLabel(t: (key: string) => string, status: DetectionStatus): string {
  return t(`detections:status.${status}`)
}

export function severityLabel(t: (key: string, opts?: Record<string, unknown>) => string, severityId: number): string {
  const enc = detectionSeverityEncoding(severityId)
  return t(enc.labelKey, enc.labelParams)
}

export function DetectionSeverityBadge({ severityId }: { severityId: number }): React.ReactElement {
  const { t } = useTranslation()
  const enc = detectionSeverityEncoding(severityId)
  return (
    <Badge variant={enc.badgeVariant} size="sm">
      {t(enc.labelKey, enc.labelParams)}
    </Badge>
  )
}

const STATUS_ICON: Record<DetectionStatus, React.ReactNode> = {
  open: <CircleDotIcon size={12} aria-hidden="true" />,
  ack: <EyeIcon size={12} aria-hidden="true" />,
  closed: <CheckIcon size={12} aria-hidden="true" />,
}

/** Status neutro com ícone (nunca só cor). Mesmo componente na lista e no drawer. */
export function DetectionStatusBadge({ status, className }: { status: DetectionStatus; className?: string }): React.ReactElement {
  const { t } = useTranslation()
  return (
    <Badge
      variant={status === "open" ? "outline" : "default"}
      size="sm"
      className={cn(status === "open" && "text-text", status === "closed" && "text-text-tertiary", className)}
      data-status={status}
    >
      {STATUS_ICON[status]}
      {statusLabel(t, status)}
    </Badge>
  )
}

/** "3600" → "1 h"; "90" → "1 min 30 s". Unidades SI, traduzidas por chave. */
export function formatDurationSeconds(t: (key: string, opts?: Record<string, unknown>) => string, totalSeconds: number): string {
  const s = Math.max(0, Math.round(totalSeconds))
  if (s === 0) return t("detections:duration.seconds", { count: 0 })
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  const parts: string[] = []
  if (h) parts.push(t("detections:duration.hours", { count: h }))
  if (m) parts.push(t("detections:duration.minutes", { count: m }))
  if (sec) parts.push(t("detections:duration.seconds", { count: sec }))
  return parts.join(" ")
}
