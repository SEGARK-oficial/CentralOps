/**
 * MappingDiffModal
 * Diff entre duas versões de um mapping (ou versão atual → rascunho).
 *
 * - Sempre ANTIGA → NOVA (a ordem vem de quem monta o diff).
 * - Regras modificadas mostram só os CAMPOS que mudaram, lado a lado, com o
 *   campo destacado — antes eram dois JSONs inteiros para o leitor caçar a
 *   diferença.
 * - Inclui o pré-processamento.
 * - Chaves por regra estável (`key`), nunca por target (targets se repetem).
 */

import type React from "react"
import { useTranslation } from "react-i18next"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import { Badge } from "@/components/ui/Badge/Badge"
import { JsonViewer } from "@/components/shared/JsonViewer"
import type { MappingPayloadDiff, MappingVersionDiff } from "@/lib/mappingDiff"
import type { MappingRule } from "@/types"

interface MappingDiffModalProps {
  open: boolean
  onClose: () => void
  diff: MappingVersionDiff | MappingPayloadDiff | null
  /** Rótulo do header, ex: "v2 → v3" */
  versionLabel?: string
  isLoading?: boolean
}

const RULE_FIELD_ORDER = ["target", "kind", "source", "const", "fallback_source", "when", "default", "pre_cast", "value_map", "type_cast", "required", "expected_always_default", "items", "skip_null", "dedup_by", "_comment"]

function fieldValue(rule: MappingRule, field: string): string {
  const v = (rule as unknown as Record<string, unknown>)[field]
  return v === undefined ? "—" : JSON.stringify(v, null, 2)
}

const RuleCard: React.FC<{ rule: MappingRule; tone: "added" | "removed" }> = ({ rule, tone }) => (
  <div
    className={
      tone === "added"
        ? "rounded-md border border-success-300 bg-success-50 px-3 py-2 text-xs"
        : "rounded-md border border-danger-300 bg-danger-50 px-3 py-2 text-xs"
    }
  >
    <JsonViewer data={rule} collapseLevel={1} />
  </div>
)

export const MappingDiffModal: React.FC<MappingDiffModalProps> = ({ open, onClose, diff, versionLabel, isLoading = false }) => {
  const { t } = useTranslation("mappings")
  const title = versionLabel ? t("diffModal.titleWithVersion", { versionLabel }) : t("diffModal.title")
  const preprocess = diff && "preprocess" in diff ? diff.preprocess : null
  const nothingChanged =
    !!diff && diff.added.length === 0 && diff.removed.length === 0 && diff.modified.length === 0 && !diff.reordered && !diff.reordered_only && !preprocess?.changed

  return (
    <Modal open={open} onClose={onClose} title={title} size="xl">
      <div data-testid="diff-modal" className="flex flex-col gap-6">
        {isLoading && <div className="py-8 text-center text-sm text-text-secondary">{t("diffModal.loading")}</div>}

        {!isLoading && !diff && <Notice variant="info">{t("diffModal.noDiffAvailable")}</Notice>}

        {!isLoading && diff && nothingChanged && (
          <Notice variant="success" title={t("diffModal.noChangesTitle")}>
            {t("diffModal.noChangesDescription")}
          </Notice>
        )}

        {!isLoading && diff && diff.reordered_only && !preprocess?.changed && (
          <Notice variant="info" title={t("diffModal.reorderedOnlyTitle")}>
            {t("diffModal.reorderedOnlyDescription")}
          </Notice>
        )}

        {!isLoading && diff && !diff.reordered_only && diff.reordered && (
          <Notice variant="info" data-testid="diff-reordered">
            {t("diffModal.alsoReordered")}
          </Notice>
        )}

        {!isLoading && preprocess?.changed && (
          <section className="flex flex-col gap-2" data-testid="diff-preprocess">
            <h3 className="text-sm font-semibold text-text">{t("diffModal.preprocess")}</h3>
            <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs font-medium text-text-tertiary">{t("diffModal.before")}</span>
                <div className="overflow-auto rounded-md border border-danger-300 bg-danger-50 px-3 py-2 text-xs">
                  <JsonViewer data={preprocess.before} collapseLevel={2} />
                </div>
              </div>
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs font-medium text-text-tertiary">{t("diffModal.after")}</span>
                <div className="overflow-auto rounded-md border border-success-300 bg-success-50 px-3 py-2 text-xs">
                  <JsonViewer data={preprocess.after} collapseLevel={2} />
                </div>
              </div>
            </div>
          </section>
        )}

        {!isLoading && diff && diff.modified.length > 0 && (
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h3 className="text-sm font-semibold text-text">{t("diffModal.modified")}</h3>
              <Badge variant="warning" size="sm">
                {diff.modified.length}
              </Badge>
            </div>
            <div className="flex flex-col gap-4">
              {diff.modified.map((mod, i) => {
                const fields = (mod.changedFields?.length ? mod.changedFields : RULE_FIELD_ORDER).slice()
                return (
                  <div key={mod.key ?? `${mod.target}-${i}`} className="flex flex-col gap-2" data-testid="diff-modified-rule">
                    <div className="font-mono text-xs font-semibold text-text-secondary">{mod.target}</div>
                    <table className="w-full table-fixed border-collapse text-xs">
                      <caption className="sr-only">{t("diffModal.changedFieldsCaption", { target: mod.target })}</caption>
                      <thead>
                        <tr className="text-left text-text-tertiary">
                          <th scope="col" className="w-36 py-1 pr-2 font-medium">
                            {t("diffModal.field")}
                          </th>
                          <th scope="col" className="py-1 pr-2 font-medium">
                            {t("diffModal.before")}
                          </th>
                          <th scope="col" className="py-1 font-medium">
                            {t("diffModal.after")}
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {fields.map((field) => (
                          <tr key={field} className="align-top" data-testid={`diff-field-${field}`}>
                            <th scope="row" className="py-1 pr-2 text-left font-mono font-medium text-text">
                              {field}
                            </th>
                            <td className="py-1 pr-2">
                              <pre className="whitespace-pre-wrap break-all rounded border border-danger-200 bg-danger-50 px-2 py-1 font-mono text-danger-800">
                                <span className="sr-only">{t("diffModal.before")}: </span>
                                {fieldValue(mod.before, field)}
                              </pre>
                            </td>
                            <td className="py-1">
                              <pre className="whitespace-pre-wrap break-all rounded border border-success-200 bg-success-50 px-2 py-1 font-mono text-success-800">
                                <span className="sr-only">{t("diffModal.after")}: </span>
                                {fieldValue(mod.after, field)}
                              </pre>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )
              })}
            </div>
          </section>
        )}

        {!isLoading && diff && diff.added.length > 0 && (
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h3 className="text-sm font-semibold text-text">{t("diffModal.added")}</h3>
              <Badge variant="success" size="sm">
                {diff.added.length}
              </Badge>
            </div>
            <div className="flex flex-col gap-2">
              {diff.added.map((rule, i) => (
                <RuleCard key={`added-${i}`} rule={rule} tone="added" />
              ))}
            </div>
          </section>
        )}

        {!isLoading && diff && diff.removed.length > 0 && (
          <section className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <h3 className="text-sm font-semibold text-text">{t("diffModal.removed")}</h3>
              <Badge variant="danger" size="sm">
                {diff.removed.length}
              </Badge>
            </div>
            <div className="flex flex-col gap-2">
              {diff.removed.map((rule, i) => (
                <RuleCard key={`removed-${i}`} rule={rule} tone="removed" />
              ))}
            </div>
          </section>
        )}
      </div>
    </Modal>
  )
}

export default MappingDiffModal
