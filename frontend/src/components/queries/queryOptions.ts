import type { TFunction } from "i18next"
import type { Query, QueryFindingShape } from "@/types"

/**
 * Severidade OCSF que a query grava na Detection e carrega nos eventos
 * 1006/2004. O valor vira o PRI do syslog e o level da regra no Wazuh: uma
 * hunt exploratória em Critical gera alerta level 12 a cada execução.
 *
 * A11Y-23: os rótulos são texto voltado ao usuário — viraram função de `t`
 * (as constantes originais eram module-level, sem acesso a hook de i18n).
 */
export function getQuerySeverityOptions(t: TFunction): { value: number; label: string }[] {
  return [
    { value: 1, label: t("queries:severityOptions.informational") },
    { value: 2, label: t("queries:severityOptions.low") },
    { value: 3, label: t("queries:severityOptions.medium") },
    { value: 4, label: t("queries:severityOptions.high") },
    { value: 5, label: t("queries:severityOptions.critical") },
  ]
}

export const DEFAULT_QUERY_SEVERITY = 4

/** Rótulo curto da severidade para tabela/detalhe (sem o "— padrão" do formulário). */
export function getQuerySeverityLabel(t: TFunction, severityId: number | null | undefined): string {
  switch (severityId) {
    case null:
    case undefined:
      return t("queries:severityShort.serverDefault")
    case 0:
      return t("queries:severityShort.unknown")
    case 1:
      return t("queries:severityShort.informational")
    case 2:
      return t("queries:severityShort.low")
    case 3:
      return t("queries:severityShort.medium")
    case 4:
      return t("queries:severityShort.high")
    case 5:
      return t("queries:severityShort.critical")
    case 6:
      return t("queries:severityShort.fatal")
    default:
      return t("queries:severityShort.other", { id: severityId })
  }
}

export function getQueryFindingShapeOptions(t: TFunction): { value: QueryFindingShape; label: string }[] {
  return [
    { value: "both", label: t("queries:findingShapeOptions.both") },
    { value: "per_row", label: t("queries:findingShapeOptions.perRow") },
    { value: "summary", label: t("queries:findingShapeOptions.summary") },
  ]
}

export const DEFAULT_QUERY_FINDING_SHAPE: QueryFindingShape = "both"

export function getQueryFindingShapeLabel(t: TFunction, shape: QueryFindingShape | null | undefined): string {
  if (shape === "per_row") return t("queries:findingShapeShort.perRow")
  if (shape === "summary") return t("queries:findingShapeShort.summary")
  return t("queries:findingShapeShort.both")
}

export function getQueryFindingShapeHelp(t: TFunction): string {
  return t("queries:findingShapeOptions.help")
}

export function getSpecKindLabel(t: TFunction, specKind: Query["spec_kind"]): string {
  if (specKind === "sigma") return t("queries:shared.specKindSigma")
  return t("queries:shared.specKindPassthrough")
}

/** Ordenações oferecidas pela lista (valor gravado na URL). */
export const QUERY_SORTS = ["title", "-title", "severity", "-severity", "schedules", "-schedules", "-id", "id"] as const
export type QuerySort = (typeof QUERY_SORTS)[number]

export function compareQueries(sort: QuerySort): (a: Query, b: Query) => number {
  const desc = sort.startsWith("-")
  const field = desc ? sort.slice(1) : sort
  const dir = desc ? -1 : 1
  return (a, b) => {
    let cmp = 0
    if (field === "title") cmp = a.title.localeCompare(b.title, undefined, { sensitivity: "base", numeric: true })
    else if (field === "severity") cmp = (a.severity_id ?? DEFAULT_QUERY_SEVERITY) - (b.severity_id ?? DEFAULT_QUERY_SEVERITY)
    else if (field === "schedules") cmp = (a.schedule_count ?? 0) - (b.schedule_count ?? 0)
    else cmp = a.id - b.id
    // Desempate estável pelo id: a ordem não "pula" entre atualizações.
    return cmp !== 0 ? cmp * dir : a.id - b.id
  }
}

/** Busca por título, descrição e SQL (sem acento/caixa). */
export function matchesQuerySearch(query: Query, term: string): boolean {
  const needle = normalizeText(term.trim())
  if (!needle) return true
  return [query.title, query.description ?? "", query.statement].some((value) => normalizeText(value).includes(needle))
}

function normalizeText(value: string): string {
  return value.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase()
}

/** Definição exportável (JSON) — o que recria a query; sem vínculos calculados. */
export function toExportableQuery(query: Query) {
  return {
    id: query.id,
    title: query.title,
    description: query.description ?? null,
    statement: query.statement,
    table: query.table,
    client_ids: query.client_ids ?? [],
    dialect: query.dialect ?? null,
    spec_kind: query.spec_kind ?? null,
    severity_id: query.severity_id ?? null,
    finding_shape: query.finding_shape ?? null,
  }
}
