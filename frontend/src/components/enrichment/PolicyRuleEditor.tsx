import type React from "react"
import { useEffect, useId, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { GitBranchIcon, PlusIcon, Trash2Icon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Badge } from "@/components/ui/Badge/Badge"
import { Checkbox } from "@/components/ui/Checkbox/Checkbox"
import { Notice } from "@/components/ui/Notice/Notice"
import { JMESPathInput } from "@/components/mappings/JMESPathInput"
import { EnrichWhenBuilder } from "./EnrichWhenBuilder"
import { TagChipsInput } from "./TagChipsInput"
import { RuleSummary } from "./ruleSummary"
import { RuleOutputs } from "./RuleOutputs"
import { useCatalogText } from "./catalogText"
import { blankRule, needsSource, nextRuleId, tableFits, usesTable, withEnricher, withLower } from "./ruleShape"
import type { RuleProblem } from "./enrichmentErrors"
import type {
  EnricherCatalogItem,
  EnrichmentRule,
  EnrichmentSourceOption,
  EnrichmentTable,
} from "@/services/api"

/**
 * Tags que o runtime escreve sozinho. Entram nas sugestões porque uma regra
 * pode legitimamente reagir a elas com `has_tag`, e ninguém as adivinha.
 */
const RUNTIME_TAGS = ["enrich_degraded", "enrich_ambiguous"]

/**
 * Converte o texto do campo "Padrão" para o tipo que o enricher devolve no hit.
 *
 * `applier._write_outputs` escreve `out.default` CRU. Guardar sempre string faz
 * o MESMO target sair number no acerto e string no miss, e quem consome depois
 * (regra de rota com `range`, mapeamento de destino que espera número) quebra
 * só no evento de miss, longe daqui.
 *
 * Usa o tipo declarado em `output_fields` quando existe; sem declaração, cai
 * numa inferência conservadora (só number e boolean, nunca objeto).
 */
function coerceDefault(raw: string, declared?: string): unknown {
  const text = raw.trim()
  if (text === "") return undefined

  const kind = (declared ?? "").toLowerCase()
  if (kind.includes("number") || kind.includes("int") || kind.includes("float")) {
    const n = Number(text)
    return Number.isFinite(n) ? n : text
  }
  if (kind.includes("bool")) {
    if (text === "true") return true
    if (text === "false") return false
    return text
  }
  if (kind.includes("str")) return raw

  // Sem declaração: infere o mínimo que não surpreende.
  if (text === "true") return true
  if (text === "false") return false
  if (/^-?\d+(\.\d+)?$/.test(text)) return Number(text)
  return raw
}

/** `on_miss: "default"` só faz efeito se algum output tiver valor padrão. */
function hasDefault(rule: EnrichmentRule): boolean {
  return rule.outputs.some((o) => o.default !== undefined && o.default !== null && o.default !== "")
}

interface PolicyRuleEditorProps {
  rules: EnrichmentRule[]
  enrichers: EnricherCatalogItem[]
  tables: EnrichmentTable[]
  /** Fontes que a organização da política enxerga, inclusive as herdadas. */
  sources?: EnrichmentSourceOption[]
  /** Colunas reais de cada tabela citada, por nome. */
  tableFields?: Record<string, string[]>
  /** Recusas do servidor, já posicionadas por regra e campo. */
  problems?: RuleProblem[]
  /**
   * Caminhos que a organização de fato produz, para sugerir em `key.source`.
   * Vem de `GET /collectors/enrichment/key-sources`.
   */
  keySources?: string[]
  /** `true` quando `keySources` veio dos mappings ativos, não do catálogo comum. */
  keySourcesFromMappings?: boolean
  onChange: (rules: EnrichmentRule[]) => void
}

/** Id livre para a alternativa. Dois cliques no mesmo botão colidiriam. */
function nextAlternativeId(existing: EnrichmentRule[], baseId: string, suffix: string): string {
  const taken = new Set(existing.map((r) => r.id))
  const first = `${baseId}-${suffix}`
  if (!taken.has(first)) return first
  let n = 2
  while (taken.has(`${first}-${n}`)) n += 1
  return `${first}-${n}`
}

/**
 * Editor estruturado de uma lista de regras de política.
 *
 * Deliberadamente MAIS SIMPLES que o `RulesEditor` de mappings: a DSL de
 * enriquecimento tem 6 campos por regra (contra ~12 da DSL de mapping, com
 * value_map/type_cast/array_builder), então um construtor por campo — sem
 * reorder, sem import/export, sem agrupamento — já cobre o formato inteiro
 * sem reproduzir a complexidade de uma feature diferente.
 *
 * O que o editor NÃO valida (fica para o servidor, no commit): se o `target`
 * de cada output começa com `_centralops.enrichment.` — isso é regra do
 * compilador (ADR-LOCAL-0002 §3.1) e a mensagem de erro do backend já explica
 * o porquê; duplicá-la aqui divergiria da fonte da verdade.
 */
export const PolicyRuleEditor: React.FC<PolicyRuleEditorProps> = ({
  rules,
  enrichers,
  tables,
  sources = [],
  tableFields = {},
  problems = [],
  keySources = [],
  keySourcesFromMappings = false,
  onChange,
}) => {
  const { t } = useTranslation("enrichment")
  const headingId = useId()
  const catalog = useCatalogText()
  const [removed, setRemoved] = useState<{ rule: EnrichmentRule; index: number } | null>(null)
  const undoRef = useRef<HTMLButtonElement>(null)

  // O botão de remover some junto com a regra; sem isto o foco cai no <body>.
  useEffect(() => {
    if (removed) undoRef.current?.focus()
  }, [removed])

  const enricherOptions = enrichers.map((e) => ({ value: e.name, label: catalog.label(e) }))

  function problemOf(index: number, field: string): string | undefined {
    return problems.find((p) => p.ruleIndex === index && p.field === field)?.message
  }

  function enricherOf(name: string): EnricherCatalogItem | undefined {
    return enrichers.find((e) => e.name === name)
  }

  function updateRule(index: number, patch: Partial<EnrichmentRule>) {
    const next = [...rules]
    next[index] = { ...next[index], ...patch }
    onChange(next)
  }

  function removeRule(index: number) {
    setRemoved({ rule: rules[index], index })
    onChange(rules.filter((_, i) => i !== index))
  }

  function undoRemove() {
    if (!removed) return
    const next = [...rules]
    next.splice(removed.index, 0, removed.rule)
    setRemoved(null)
    onChange(next)
  }

  function addRule() {
    const id = nextRuleId(rules, t("policies.versions.newRuleId"))
    onChange([...rules, blankRule(id, enrichers[0], { tables, sources })])
  }

  function updateOutput(ruleIndex: number, outputIndex: number, patch: Partial<EnrichmentRule["outputs"][number]>) {
    const rule = rules[ruleIndex]
    const outputs = [...rule.outputs]
    outputs[outputIndex] = { ...outputs[outputIndex], ...patch }

    // Apagar o último valor padrão deixava `on_miss: "default"` no objeto com a
    // opção já desabilitada na tela: estado que a UI não deixa escolher mas
    // continua publicando, e que não escreve nada no evento.
    const stillHasDefault = outputs.some(
      (o) => o.default !== undefined && o.default !== null && o.default !== "",
    )
    const patchRule: Partial<EnrichmentRule> = { outputs }
    if (!stillHasDefault && rule.on_miss === "default") patchRule.on_miss = "skip"

    updateRule(ruleIndex, patchRule)
  }

  function addOutput(ruleIndex: number) {
    const rule = rules[ruleIndex]
    updateRule(ruleIndex, {
      outputs: [...rule.outputs, { from: "", target: "_centralops.enrichment." }],
    })
  }

  function removeOutput(ruleIndex: number, outputIndex: number) {
    const rule = rules[ruleIndex]
    if (rule.outputs.length <= 1) return // sempre pelo menos 1 output — a API exige
    updateRule(ruleIndex, { outputs: rule.outputs.filter((_, i) => i !== outputIndex) })
  }

  /**
   * Cria a regra "se a anterior não casou, tente esta".
   *
   * A DSL não tem `or`: um gate tem exatamente uma chave (`dsl.py:203-207`).
   * O jeito de escrever alternativa é encadear regras, uma marcando com tag e a
   * seguinte consumindo `lacks_tag`. Esse encadeamento é fácil de errar à mão
   * (a tag tem que bater exatamente), então o botão monta o par.
   */
  /**
   * A base só pode virar cascata se o gate dela for ausente ou `lacks_tag`.
   *
   * Um gate tem EXATAMENTE uma chave (`dsl.py:203-207`), então não existe como
   * somar `lacks_tag` a um `exists`/`equals`/`in`/`not`/`has_tag` que já esteja
   * lá. Substituir seria descartar em silêncio a condição que o operador
   * escreveu, e a alternativa passaria a rodar justamente nos eventos que ele
   * excluiu. Melhor desabilitar o botão e dizer por quê.
   */
  function canChain(rule: EnrichmentRule): boolean {
    const w = rule.when as Record<string, unknown> | null | undefined
    if (!w) return true
    return Object.keys(w).length === 1 && "lacks_tag" in w
  }

  function addAlternative(ruleIndex: number) {
    const base = rules[ruleIndex]
    if (!canChain(base)) return
    const marker = (base.tags ?? [])[0] ?? `${base.id}_ok`
    const withTag: EnrichmentRule = {
      ...base,
      tags: (base.tags ?? []).includes(marker) ? base.tags : [...(base.tags ?? []), marker],
    }

    // ACUMULA os marcadores em vez de substituir. `lacks_tag` é "pula se
    // QUALQUER uma destas estiver presente" (`applier.py:138`), então numa
    // cascata de três níveis o terceiro elo precisa recusar os marcadores dos
    // DOIS anteriores. Sobrescrever o gate faria o terceiro rodar mesmo quando
    // o primeiro já resolveu, e o compilador aceitaria: continua uma chave só.
    const inherited = Array.isArray(base.when?.lacks_tag)
      ? (base.when?.lacks_tag as unknown[]).map(String)
      : typeof base.when?.lacks_tag === "string"
        ? [base.when.lacks_tag as string]
        : []
    const markers = Array.from(new Set([...inherited, marker]))

    const alternative: EnrichmentRule = {
      ...base,
      id: nextAlternativeId(rules, base.id, t("policies.versions.alternativeSuffix")),
      when: { lacks_tag: markers },
      tags: [],
    }
    const next = [...rules]
    next[ruleIndex] = withTag
    next.splice(ruleIndex + 1, 0, alternative)
    onChange(next)
  }

  /**
   * Tags que o operador pode escolher sem inventar uma que não existe.
   *
   * Junta o que as regras deste editor já escrevem, o que elas já consomem em
   * `has_tag`/`lacks_tag`, e as que o runtime gera sozinho. Errar uma letra
   * numa tag é silencioso: a tag "errada" é válida e a regra que a consome
   * simplesmente para de casar, sem erro em lugar nenhum.
   */
  /**
   * Caminhos oferecidos no campo "Origem da chave", em ordem de confiança.
   *
   * 1. O que as OUTRAS regras desta política já usam. É grátis (já está em
   *    memória) e é o mais contextual: reusar a mesma chave entre regras com
   *    enrichers diferentes é o padrão mais comum.
   * 2. O que a organização de fato produz, vindo dos mappings ativos dela.
   *
   * Deduplicado preservando a ordem, então um caminho que aparece nos dois
   * lugares fica no topo uma vez só.
   */
  const keySourceOptions = useMemo(() => {
    const seen = new Set<string>()
    const out: string[] = []
    for (const path of [...rules.map((r) => r.key?.source), ...keySources]) {
      if (!path || seen.has(path)) continue
      seen.add(path)
      out.push(path)
    }
    return out
  }, [rules, keySources])

  /** `true` quando a lista reflete o inventário REAL da org, não o catálogo. */
  const keySourceHint = keySourcesFromMappings

  const tagSuggestions = useMemo(() => {
    const out = new Set<string>(RUNTIME_TAGS)
    for (const r of rules) {
      for (const tg of r.tags ?? []) out.add(tg)
      const w = r.when as Record<string, unknown> | null | undefined
      for (const k of ["has_tag", "lacks_tag"] as const) {
        const raw = w?.[k]
        if (typeof raw === "string") out.add(raw)
        else if (Array.isArray(raw)) for (const tg of raw) out.add(String(tg))
      }
    }
    return Array.from(out)
  }, [rules])

  return (
    <section aria-labelledby={headingId} className="space-y-3" data-testid="policy-rule-editor">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id={headingId} className="text-sm font-semibold">
          {t("policies.versions.rules")}
        </h3>
        <Badge variant="default">{t("policies.versions.ruleCount", { count: rules.length })}</Badge>
      </div>

      {rules.length === 0 && (
        <p className="text-sm text-text-tertiary" data-testid="rules-empty">
          {t("policies.versions.rulesEmpty")}
        </p>
      )}

      {removed && (
        <Notice
          variant="info"
          title={t("policies.versions.removed", { rule: removed.rule.id })}
          onDismiss={() => setRemoved(null)}
          action={
            <Button ref={undoRef} type="button" variant="outline" size="xs" onClick={undoRemove}>
              {t("policies.versions.undoRemove")}
            </Button>
          }
        />
      )}

      <div className="space-y-4">
        {rules.map((rule, index) => {
          const enricher = enricherOf(rule.enricher)
          const problem = (field: string) => problemOf(index, field)
          const onTable = usesTable(rule.enricher)
          const onSource = needsSource(enricher)
          const fitting = tables.filter((tb) => tableFits(rule.enricher, tb))
          const chosen = tables.find((tb) => tb.name === rule.table)
          const own = sources.filter((s) => s.enricher === rule.enricher)
          const source = own.find((s) => s.name === rule.source)
          const kinds = enricher?.key_kinds ?? [
            "ip", "domain", "url", "file_hash", "cve", "mac", "user", "container_id",
          ]
          return (
            <div
              key={`rule-${index}`}
              id={`rule-${index}`}
              // Alvo do índice e do atalho da visão geral: recebe o foco.
              tabIndex={-1}
              role="group"
              aria-label={t("policies.versions.ruleNamed", { rule: rule.id })}
              className="min-w-0 space-y-3 rounded-lg border border-border p-3 scroll-mt-4 focus-ring sm:p-4"
              data-testid={`rule-card-${index}`}
            >
              <div className="flex items-start justify-between gap-2">
                <div className="grid grid-cols-1 min-w-0 flex-1 gap-3 sm:grid-cols-2">
                  <Input
                    label={t("policies.versions.ruleId")}
                    value={rule.id}
                    error={problem("id")}
                    onChange={(e) => updateRule(index, { id: e.target.value })}
                  />
                  <Select
                    label={t("policies.versions.enricher")}
                    value={rule.enricher}
                    error={problem("enricher")}
                    onValueChange={(v) => {
                      const next = enricherOf(String(v))
                      if (next) updateRule(index, withEnricher(rule, next, { tables, sources }))
                    }}
                    options={enricherOptions}
                    size="sm"
                  />
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => removeRule(index)}
                  aria-label={t("policies.versions.removeRuleNamed", { rule: rule.id })}
                  data-testid={`remove-rule-${index}`}
                >
                  <Trash2Icon size={14} aria-hidden />
                </Button>
              </div>

              {/* A regra em uma linha, no vocabulário do operador.
                  
                  Os campos abaixo estão no vocabulário do MOTOR (`enricher`,
                  `key.source`, `on_miss`), e nenhum deles, isolado, diz o que a
                  regra faz — revisar quatro regras exigia ler doze campos e
                  montar a frase de cabeça. O resumo não substitui o formulário:
                  ele responde "é esta a regra?" antes de o olho descer para os
                  campos. */}
              <p className="break-words" data-testid={`rule-summary-${index}`}>
                <RuleSummary rule={rule} enrichers={enrichers} />
              </p>

              {/* ── 1. de onde vem a chave ─────────────────────────────────── */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {/* Combobox, não texto livre: um caminho errado aqui NÃO dá
                    422. A regra publica com 201 e simplesmente nunca casa, e
                    nos painéis aparece com zero em tudo — indistinguível de
                    "nenhum evento tinha o campo". Sugerir o que a organização
                    de fato produz é a única defesa possível. Degrada para
                    texto livre quando não há sugestão (org sem integração
                    ativa e sem fallback), que é o comportamento do próprio
                    JMESPathInput. */}
                <JMESPathInput
                  label={t("policies.versions.keySource")}
                  value={rule.key.source}
                  onChange={(next) => updateRule(index, { key: { ...rule.key, source: next } })}
                  suggestions={keySourceOptions}
                  inputClassName="font-mono text-xs"
                  error={problem("key.source")}
                  helperText={
                    keySourceHint
                      ? t("policies.versions.keySourceHintMapped")
                      : t("policies.versions.keySourceHint")
                  }
                  placeholder="normalized.src_endpoint.ip"
                />
                <Select
                  label={t("policies.versions.keyKind")}
                  value={rule.key.kind}
                  onValueChange={(v) => updateRule(index, { key: { ...rule.key, kind: String(v) } })}
                  options={kinds.map((k) => ({ value: k, label: catalog.keyKind(k) }))}
                  error={problem("key.kind")}
                  size="sm"
                />
              </div>

              {/* As chaves da tabela são gravadas em minúsculas. Sem normalizar a
                  chave do evento, "ALICE" nunca acha "alice" e a regra aparece
                  nos painéis só como "sem resposta". */}
              {rule.enricher === "table_exact" && (
                <Checkbox
                  label={t("policies.versions.ignoreCase")}
                  description={t("policies.versions.ignoreCaseHint")}
                  checked={(rule.key.normalize ?? []).includes("lower")}
                  onChange={(e) => {
                    const normalize = withLower(rule.key.normalize, e.target.checked)
                    const key = { ...rule.key }
                    if (normalize) key.normalize = normalize
                    else delete key.normalize
                    updateRule(index, { key })
                  }}
                />
              )}
              {problem("key.normalize") ? (
                <p role="alert" className="text-xs text-danger-500">{problem("key.normalize")}</p>
              ) : null}

              {/* ── 2. onde consultar ─────────────────────────────────── */}
              {onTable && (
                <Select
                  label={t("policies.versions.table")}
                  value={rule.table ?? ""}
                  onValueChange={(v) => updateRule(index, { table: String(v) || null })}
                  options={[
                    { value: "", label: t("policies.versions.tableNone") },
                    ...fitting.map((tb) => ({
                      value: tb.name,
                      label: tb.current_version_id
                        ? tb.name
                        : t("policies.versions.tableUnpublished", { name: tb.name }),
                    })),
                    ...(rule.table && !fitting.some((tb) => tb.name === rule.table)
                      ? [{
                          value: rule.table,
                          label: t(
                            chosen
                              ? "policies.versions.tableWrongFormat"
                              : "policies.versions.tableGone",
                            { name: rule.table },
                          ),
                        }]
                      : []),
                  ]}
                  size="sm"
                  error={
                    problem("table") ??
                    (rule.table ? undefined : t("policies.versions.tableRequired"))
                  }
                  helperText={
                    fitting.length === 0
                      ? t("policies.versions.tableNoneAvailable")
                      : chosen && !chosen.current_version_id
                        ? t("policies.versions.tableUnpublishedHint")
                        : t("policies.versions.tableHint")
                  }
                />
              )}

              {/* A regra cita o NOME da fonte; a credencial vive na linha
                  escopada à organização e nunca trafega no JSON da política. */}
              {onSource && (
                <Select
                  label={t("policies.versions.source")}
                  value={rule.source ?? ""}
                  onValueChange={(v) => updateRule(index, { source: String(v) || null })}
                  options={[
                    { value: "", label: t("policies.versions.sourceNone") },
                    ...own.map((s) => ({
                      value: s.name,
                      label: !s.enabled
                        ? t("policies.versions.sourceOff", { name: s.name })
                        : s.inherited
                          ? t("policies.versions.sourceInherited", { name: s.name })
                          : s.name,
                    })),
                    ...(rule.source && !source
                      ? [{
                          value: rule.source,
                          label: t("policies.versions.sourceGone", { name: rule.source }),
                        }]
                      : []),
                  ]}
                  size="sm"
                  error={
                    problem("source") ??
                    (rule.source ? undefined : t("policies.versions.sourceRequired"))
                  }
                  helperText={
                    own.length === 0
                      ? t("policies.versions.sourceNoneAvailable")
                      : source?.last_test_ok === false
                        ? t("policies.versions.sourceFailedTest")
                        : t("policies.versions.sourceHint")
                  }
                />
              )}

              <RuleOutputs
                rule={rule}
                index={index}
                enricher={enricher}
                tableFields={rule.table ? tableFields[rule.table] : undefined}
                problem={problem}
                onUpdate={(oi, patch) => updateOutput(index, oi, patch)}
                onAdd={() => addOutput(index)}
                onRemove={(oi) => removeOutput(index, oi)}
                coerceDefault={coerceDefault}
              />

              {/* Condição: decide se a regra roda. Fica logo abaixo dos
                  outputs porque é o que o operador ajusta depois de ver o
                  resultado do dry-run. */}
              <EnrichWhenBuilder
                value={rule.when}
                tagSuggestions={tagSuggestions}
                onChange={(next) => updateRule(index, { when: next })}
              />
              {problem("when") ? (
                <p role="alert" className="text-xs text-danger-500">{problem("when")}</p>
              ) : null}

              <div className="flex justify-end">
                <Button
                  type="button"
                  variant="ghost"
                  size="xs"
                  onClick={() => addAlternative(index)}
                  disabled={!canChain(rule)}
                  title={canChain(rule) ? undefined : t("policies.versions.cannotChain")}
                  data-testid={`add-alternative-${index}`}
                  leftIcon={<GitBranchIcon size={12} />}
                >
                  {t("policies.versions.addAlternative")}
                </Button>
              </div>

              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <TagChipsInput
                  label={t("policies.versions.tags")}
                  value={rule.tags ?? []}
                  suggestions={tagSuggestions}
                  onChange={(tags) => updateRule(index, { tags })}
                  placeholder="asset_known"
                  helperText={t("policies.versions.tagsHint")}
                  data-testid={`tags-${index}`}
                />
                <Select
                  label={t("policies.versions.onMiss")}
                  value={rule.on_miss ?? "skip"}
                  onValueChange={(v) => updateRule(index, { on_miss: v as EnrichmentRule["on_miss"] })}
                  options={(["skip", "tag", "default"] as const).map((v) => ({
                    value: v,
                    label: t(`policies.versions.onMissOptions.${v}`),
                    // `default` sem nenhum output com valor padrão não escreve
                    // nada: a opção parece configurada e não faz efeito.
                    disabled: v === "default" && !hasDefault(rule),
                  }))}
                  size="sm"
                  error={problem("on_miss")}
                  helperText={
                    rule.on_miss === "default" && !hasDefault(rule)
                      ? t("policies.versions.onMissNeedsDefault")
                      : undefined
                  }
                />
                <Select
                  label={t("policies.versions.onError")}
                  value={rule.on_error ?? "skip"}
                  onValueChange={(v) => updateRule(index, { on_error: v as EnrichmentRule["on_error"] })}
                  options={(["skip", "tag"] as const).map((v) => ({
                    value: v,
                    label: t(`policies.versions.onErrorOptions.${v}`),
                  }))}
                  size="sm"
                />
              </div>
            </div>
          )
        })}
      </div>

      <Button
        type="button"
        variant="outline"
        size="sm"
        onClick={addRule}
        data-testid="add-rule"
        leftIcon={<PlusIcon size={14} />}
      >
        {t("policies.versions.addRule")}
      </Button>
    </section>
  )
}

export default PolicyRuleEditor
