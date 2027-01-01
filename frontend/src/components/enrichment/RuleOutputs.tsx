import type React from "react"
import { useTranslation } from "react-i18next"
import { PlusIcon, Trash2Icon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { JMESPathInput } from "@/components/mappings/JMESPathInput"
import { useCatalogText } from "./catalogText"
import { usesTable } from "./ruleShape"
import type { EnricherCatalogItem, EnrichmentRule } from "@/services/api"

/** Prefixo obrigatório de todo output (ADR-LOCAL-0002 §3.1). */
const TARGET_PREFIX = "_centralops.enrichment."

type Output = EnrichmentRule["outputs"][number]

interface Props {
  rule: EnrichmentRule
  index: number
  enricher?: EnricherCatalogItem
  /** Colunas reais da tabela citada; ausente = ainda não se sabe. */
  tableFields?: string[]
  problem: (field: string) => string | undefined
  onUpdate: (outputIndex: number, patch: Partial<Output>) => void
  onAdd: () => void
  onRemove: (outputIndex: number) => void
  coerceDefault: (raw: string, declared?: string) => unknown
}

/** O que a consulta devolve e onde cada valor é gravado no evento. */
export const RuleOutputs: React.FC<Props> = ({
  rule,
  index,
  enricher,
  tableFields,
  problem,
  onUpdate,
  onAdd,
  onRemove,
  coerceDefault,
}) => {
  const { t } = useTranslation("enrichment")
  const catalog = useCatalogText()
  const declared = enricher?.output_fields ?? {}
  const providerFields = Object.keys(declared)

  /**
   * Campo que não existe na tabela publica com 201 e nunca grava nada. A lista
   * real só é conhecida depois da primeira versão publicada, então é aviso.
   */
  function unknownField(from: string): string | undefined {
    if (!from) return undefined
    if (providerFields.length > 0) {
      return providerFields.includes(from)
        ? undefined
        : t("policies.versions.outputFromUnknownSource", { field: from })
    }
    if (!tableFields || tableFields.length === 0 || tableFields.includes(from)) return undefined
    return t("policies.versions.outputFromUnknown", {
      field: from,
      table: rule.table,
      fields: tableFields.slice(0, 8).join(", "),
    })
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium text-text-tertiary">{t("policies.versions.outputs")}</span>
        <Button
          type="button"
          variant="outline"
          size="xs"
          onClick={onAdd}
          data-testid={`add-output-${index}`}
          leftIcon={<PlusIcon size={12} />}
        >
          {t("policies.versions.addOutput")}
        </Button>
      </div>
      {problem("outputs") ? (
        <p role="alert" className="text-xs text-danger-500">{problem("outputs")}</p>
      ) : null}
      {rule.outputs.map((out, oi) => {
        const fromProblem = problem(`outputs[${oi}].from`) ?? unknownField(out.from)
        const suffix = out.target.startsWith(TARGET_PREFIX)
          ? out.target.slice(TARGET_PREFIX.length)
          : out.target
        return (
          <div
            key={`out-${oi}`}
            data-testid={`output-${index}-${oi}`}
            className="grid grid-cols-1 items-start gap-2 rounded-md border border-border p-2 sm:grid-cols-2 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)_minmax(0,0.8fr)_auto]"
          >
            {providerFields.length > 0 ? (
              <Select
                label={t("policies.versions.outputFrom")}
                value={out.from}
                onValueChange={(v) => onUpdate(oi, { from: String(v) })}
                options={[
                  { value: "", label: t("policies.versions.outputFromNone") },
                  ...providerFields.map((f) => ({
                    value: f,
                    label: `${f} (${catalog.output(f, String(declared[f] ?? ""))})`,
                  })),
                  // Um valor fora da lista continua visível: sumir do seletor
                  // esconderia justamente o que precisa ser corrigido.
                  ...(out.from && !providerFields.includes(out.from)
                    ? [{ value: out.from, label: out.from }]
                    : []),
                ]}
                size="sm"
                error={fromProblem}
              />
            ) : (
              <JMESPathInput
                label={t("policies.versions.outputFrom")}
                value={out.from}
                onChange={(from) => onUpdate(oi, { from })}
                suggestions={tableFields ?? []}
                placeholder="site"
                inputClassName="font-mono text-xs"
                error={fromProblem}
                helperText={
                  usesTable(rule.enricher) && tableFields && tableFields.length > 0
                    ? t("policies.versions.outputFromHint", { fields: tableFields.slice(0, 6).join(", ") })
                    : undefined
                }
              />
            )}

            {/* O prefixo é fixo e não editável: escrever fora de
                `_centralops.enrichment.` é 422 no commit, e fora dessa raiz o
                dado não é protegido pela redação de PII. */}
            <div className="min-w-0">
              <span className="mb-1.5 block text-sm font-medium text-text" aria-hidden="true">
                {t("policies.versions.outputTarget")}
              </span>
              <span className="mb-1 block break-all font-mono text-xs text-text-tertiary">
                {TARGET_PREFIX}
              </span>
              <Input
                aria-label={t("policies.versions.outputTargetSuffix")}
                value={suffix}
                onChange={(e) =>
                  onUpdate(oi, { target: `${TARGET_PREFIX}${e.target.value.replace(/^\.+/, "")}` })
                }
                placeholder="src.site"
                className="font-mono text-xs"
                error={problem(`outputs[${oi}].target`)}
              />
            </div>

            {/* Valor a escrever quando a consulta não acha nada. Só tem efeito
                com `on_miss: default`, e é o que habilita aquela opção. */}
            <Input
              label={t("policies.versions.outputDefault")}
              value={out.default == null ? "" : String(out.default)}
              onChange={(e) => onUpdate(oi, { default: coerceDefault(e.target.value, declared[out.from]) })}
              placeholder={t("policies.versions.outputDefaultPlaceholder")}
              className="font-mono text-xs"
            />

            <Button
              type="button"
              variant="outline"
              size="sm"
              className="justify-self-end sm:mt-6"
              onClick={() => onRemove(oi)}
              disabled={rule.outputs.length <= 1}
              aria-label={t("policies.versions.removeOutputOf", { number: oi + 1, rule: rule.id })}
            >
              <Trash2Icon size={12} aria-hidden />
            </Button>
          </div>
        )
      })}
    </div>
  )
}

export default RuleOutputs
