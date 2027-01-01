import { formatNumber } from "@/lib/intl"

/** 90112 vira "88 KiB", com o separador decimal do idioma. */
export function formatBytes(n: number): string {
  if (n < 1024) return `${formatNumber(n)} B`
  const unit = n < 1024 * 1024 ? "KiB" : "MiB"
  const value = n / (unit === "KiB" ? 1024 : 1024 * 1024)
  return `${formatNumber(value, { maximumFractionDigits: 1 })} ${unit}`
}
