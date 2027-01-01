import type React from "react"
import { useEffect, useMemo, useRef, useState } from "react"
import { useTranslation } from "react-i18next"
import { FileUpIcon } from "lucide-react"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import { formatBytes } from "./bytes"
import {
  approxBytes,
  buildRows,
  fileLine,
  parseCsv,
  type BuildResult,
  type ParsedCsv,
} from "./csv"

/**
 * Importa o conteúdo de uma tabela a partir de CSV, com pré-visualização.
 *
 * A entrada anterior era um `{chave: {campo: valor}}` colado numa textarea, e
 * CMDB, plano de endereçamento e allowlist nascem em planilha. A conversão
 * acontecia fora do produto, à mão, e o erro só aparecia depois de publicar —
 * como "N linhas inválidas descartadas", sem dizer quais.
 *
 * Três coisas que a tela mostra ANTES de publicar, porque depois é tarde:
 *
 * 1. **Quais linhas estão erradas**, com o número da linha do arquivo e o
 *    motivo. Contagem sem identificação não permite corrigir a planilha.
 * 2. **O diff contra a versão vigente.** Publicar substitui a versão inteira;
 *    "12 novas, 2 removidas" é como se percebe que o arquivo exportado é o
 *    errado antes de a regra parar de casar em produção.
 * 3. **O tamanho contra o teto por tabela**, porque estourar é recusa no
 *    servidor e o operador descobriria só no envio.
 */

/** O que acompanha o corpo e decide a confirmação antes de publicar. */
export interface CsvImportInfo {
  /** Linhas do arquivo que ficam de fora (chave vazia, inválida ou repetida). */
  discarded: number
  /** Há algo digitado ou carregado que se perderia ao fechar. */
  hasContent: boolean
}

interface Props {
  matchMode: "exact" | "cidr"
  /** Corpo da versão vigente, para o diff. Vazio na primeira publicação. */
  currentRows?: Record<string, Record<string, unknown>>
  /**
   * `false` = a versão vigente não pôde ser lida. Sem ela não há comparação, e
   * mostrar "0 removidas" faria o operador publicar por cima sem saber.
   */
  comparable?: boolean
  /** Teto por tabela da instalação. Sem ele a tela não inventa um. */
  maxBytes?: number | null
  /** Entrega o corpo pronto ao formulário que publica. */
  onChange: (rows: Record<string, Record<string, string>> | null, info: CsvImportInfo) => void
}

/** Constante: um `{}` novo por render refaria o resultado, avisaria o pai e renderizaria de novo, sem fim. */
const NO_ROWS: Record<string, Record<string, unknown>> = {}
const PREVIEW_LIMIT = 8
/** No filtro o operador está corrigindo a planilha: precisa ver bem mais. */
const PREVIEW_STEP = 50

export const CsvImportPanel: React.FC<Props> = ({
  matchMode,
  currentRows = NO_ROWS,
  comparable = true,
  maxBytes = null,
  onChange,
}) => {
  const { t } = useTranslation("enrichment")
  const fileRef = useRef<HTMLInputElement>(null)

  const [text, setText] = useState("")
  const [fileName, setFileName] = useState<string | null>(null)
  const [keyColumn, setKeyColumn] = useState("")
  const [valueColumns, setValueColumns] = useState<string[]>([])
  const [onlyProblems, setOnlyProblems] = useState(false)
  const [limit, setLimit] = useState(PREVIEW_LIMIT)

  const parsed: ParsedCsv | null = useMemo(() => {
    if (!text.trim()) return null
    return parseCsv(text)
  }, [text])

  /** Reconcilia a seleção quando o arquivo troca e as colunas mudam. */
  function adopt(next: ParsedCsv) {
    const headers = next.headers
    const key = headers.includes(keyColumn) ? keyColumn : (headers[0] ?? "")
    setKeyColumn(key)
    // Todas as colunas menos a chave, por padrão: é o que o operador quer na
    // esmagadora maioria dos casos, e desmarcar é mais rápido que marcar sete.
    setValueColumns(headers.filter((h) => h !== key))
  }

  function handleText(value: string) {
    setText(value)
    setLimit(onlyProblems ? PREVIEW_STEP : PREVIEW_LIMIT)
    if (!value.trim()) {
      setKeyColumn("")
      setValueColumns([])
      return
    }
    adopt(parseCsv(value))
  }

  async function handleFile(file: File) {
    const content = await file.text()
    setFileName(file.name)
    handleText(content)
  }

  const result: BuildResult | null = useMemo(() => {
    if (!parsed || !keyColumn) return null
    return buildRows(parsed, keyColumn, valueColumns, matchMode, currentRows)
  }, [parsed, keyColumn, valueColumns, matchMode, currentRows])

  const bytes = useMemo(() => (result ? approxBytes(result.rows) : 0), [result])
  const overLimit = maxBytes != null && bytes > maxBytes
  const discarded = result?.issues.length ?? 0
  const hasContent = text.trim() !== ""

  // Entrega ao pai a cada mudança de resultado. Sem isto o botão de publicar
  // ficaria com o corpo de uma seleção anterior.
  //
  // Em EFEITO, não durante a renderização: chamar o `setState` do pai enquanto
  // o filho renderiza é a origem do aviso "Cannot update a component while
  // rendering a different component" e, no React 18, de uma renderização a mais
  // por tecla digitada. A primeira versão deste componente fazia exatamente
  // isso.
  const onChangeRef = useRef(onChange)
  onChangeRef.current = onChange
  useEffect(() => {
    onChangeRef.current(result && !overLimit ? result.rows : null, { discarded, hasContent })
    // `result` é memoizado sobre as entradas reais; depender dele evita
    // recalcular a assinatura à mão e sair de sincronia com o memo.
  }, [result, overLimit, discarded, hasContent])

  const issuesByLine = useMemo(() => {
    const map = new Map<number, string>()
    for (const i of result?.issues ?? []) map.set(i.line, i.reason)
    return map
  }, [result])

  const added = useMemo(() => new Set(result?.added), [result])
  const changed = useMemo(() => new Set(result?.changed), [result])

  const candidates = useMemo(() => {
    if (!parsed) return []
    const withLine = parsed.rows.map((row, idx) => ({ row, line: fileLine(parsed, idx) }))
    if (!onlyProblems) return withLine
    // Inválidas primeiro: são as que o operador precisa corrigir, e num arquivo
    // grande as novas as empurravam para fora da tela.
    const rank = ({ line, row }: (typeof withLine)[number]) => {
      if (issuesByLine.has(line)) return 0
      const key = (row[keyColumn] ?? "").trim()
      return !comparable ? 3 : changed.has(key) ? 1 : added.has(key) ? 2 : 3
    }
    return withLine
      .map((entry) => ({ ...entry, rank: rank(entry) }))
      .filter((entry) => entry.rank < 3)
      .sort((a, b) => a.rank - b.rank || a.line - b.line)
  }, [parsed, onlyProblems, issuesByLine, keyColumn, changed, added, comparable])
  const previewRows = candidates.slice(0, limit)
  const hidden = candidates.length - previewRows.length

  return (
    <div className="space-y-3" data-testid="csv-import">
      <div className="flex flex-wrap items-center gap-3">
        <input
          ref={fileRef}
          type="file"
          accept=".csv,.tsv,.txt,text/csv"
          className="hidden"
          data-testid="csv-file-input"
          onChange={(e) => {
            const file = e.target.files?.[0]
            if (file) void handleFile(file)
          }}
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={() => fileRef.current?.click()}
          leftIcon={<FileUpIcon size={14} />}
        >
          {t("tables.csv.choose")}
        </Button>
        {fileName && (
          <span className="text-xs text-text-tertiary">
            {fileName}
            {parsed ? ` · ${t("tables.csv.lines", { count: parsed.rows.length })}` : ""}
            {parsed ? ` · ${t("tables.csv.delimiter", { value: parsed.delimiter === "\t" ? "tab" : parsed.delimiter })}` : ""}
          </span>
        )}
      </div>

      <Textarea
        label={t("tables.csv.pasteLabel")}
        value={text}
        onChange={(e) => handleText(e.target.value)}
        rows={5}
        className="font-mono text-xs"
        placeholder={
          matchMode === "cidr"
            ? "cidr;site;criticidade\n10.0.0.0/16;matriz;media"
            : "chave;dono\nservidor-01;infra"
        }
        helperText={t("tables.csv.pasteHint")}
      />

      {parsed && parsed.headers.length > 0 && (
        <>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Select
              label={t("tables.csv.keyColumn")}
              value={keyColumn}
              onValueChange={(v) => {
                const next = String(v)
                setKeyColumn(next)
                setValueColumns((prev) => prev.filter((c) => c !== next))
              }}
              options={parsed.headers.map((h) => ({ value: h, label: h }))}
              size="sm"
              helperText={
                matchMode === "cidr"
                  ? t("tables.csv.keyColumnHintCidr")
                  : t("tables.csv.keyColumnHintExact")
              }
            />
            <div>
              <span className="mb-1.5 block text-sm font-medium text-text">
                {t("tables.csv.valueColumns")}
              </span>
              <div className="flex flex-wrap gap-2">
                {parsed.headers
                  .filter((h) => h !== keyColumn)
                  .map((h) => {
                    const on = valueColumns.includes(h)
                    return (
                      <label key={h} className="flex items-center gap-1.5 text-xs">
                        <input
                          type="checkbox"
                          checked={on}
                          onChange={(e) =>
                            setValueColumns((prev) =>
                              e.target.checked
                                ? [...prev, h]
                                : prev.filter((c) => c !== h),
                            )
                          }
                        />
                        <span className={on ? "text-text" : "text-text-tertiary"}>{h}</span>
                      </label>
                    )
                  })}
              </div>
              <p className="mt-1 text-xs text-text-tertiary">{t("tables.csv.valueColumnsHint")}</p>
            </div>
          </div>

          {result && (
            <>
              <div className="flex flex-wrap items-center gap-2" data-testid="csv-summary">
                {comparable && (
                  <>
                    <Badge variant="success">
                      {t("tables.csv.added", { count: result.added.length })}
                    </Badge>
                    <Badge variant="warning">
                      {t("tables.csv.changed", { count: result.changed.length })}
                    </Badge>
                    <Badge variant={result.removed.length > 0 ? "danger" : "default"}>
                      {t("tables.csv.removed", { count: result.removed.length })}
                    </Badge>
                  </>
                )}
                {result.issues.length > 0 && (
                  <Badge variant="danger">
                    {t("tables.csv.invalid", { count: result.issues.length })}
                  </Badge>
                )}
                <Badge variant={overLimit ? "danger" : "default"}>
                  {maxBytes != null
                    ? t("tables.csv.sizeOf", { size: formatBytes(bytes), max: formatBytes(maxBytes) })
                    : formatBytes(bytes)}
                </Badge>
                <Button
                  type="button"
                  variant={onlyProblems ? "primary" : "ghost"}
                  size="xs"
                  aria-pressed={onlyProblems}
                  onClick={() => {
                    setLimit(onlyProblems ? PREVIEW_LIMIT : PREVIEW_STEP)
                    setOnlyProblems(!onlyProblems)
                  }}
                >
                  {t("tables.csv.onlyProblems")}
                </Button>
              </div>

              {overLimit && (
                <Notice variant="danger" title={t("tables.csv.overLimitTitle")}>
                  {t("tables.csv.overLimitBody")}
                </Notice>
              )}

              {comparable && result.removed.length > 0 && (
                // Publicar substitui a versão inteira. Remoção em massa é o
                // sintoma de ter exportado o arquivo errado, e é silenciosa.
                <Notice variant="warning" title={t("tables.csv.removalTitle")}>
                  {t("tables.csv.removalBody", {
                    count: result.removed.length,
                    sample: result.removed.slice(0, 3).join(", "),
                  })}
                </Notice>
              )}

              <div
                className="max-h-96 overflow-auto rounded-md border border-border focus-ring"
                // Área com rolagem própria precisa ser alcançável pelo teclado.
                // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
                tabIndex={0}
                role="region"
                aria-label={t("tables.csv.preview")}
              >
                <table className="w-full text-xs">
                  <thead>
                    <tr className="border-b border-border text-left text-text-tertiary">
                      <th className="p-2 font-medium">#</th>
                      <th className="p-2 font-medium">{keyColumn}</th>
                      {valueColumns.map((c) => (
                        <th key={c} className="p-2 font-medium">
                          {c}
                        </th>
                      ))}
                      <th className="p-2 font-medium">{t("tables.csv.state")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {previewRows.map(({ row, line }) => {
                      const issue = issuesByLine.get(line)
                      const key = (row[keyColumn] ?? "").trim()
                      return (
                        <tr
                          key={line}
                          className="border-b border-border last:border-0"
                          data-testid={`csv-row-${line}`}
                        >
                          <td className="p-2 text-text-tertiary">{line}</td>
                          <td
                            className={`p-2 font-mono ${issue ? "text-danger-500" : ""}`}
                          >
                            {key || "-"}
                          </td>
                          {valueColumns.map((c) => (
                            <td key={c} className="p-2">
                              {row[c]}
                            </td>
                          ))}
                          <td className="p-2">
                            {issue ? (
                              <Badge variant="danger">
                                {t(`tables.csv.issue.${issue}`)}
                              </Badge>
                            ) : !comparable ? null : added.has(key) ? (
                              <Badge variant="success">{t("tables.csv.new")}</Badge>
                            ) : changed.has(key) ? (
                              <Badge variant="warning">{t("tables.csv.updated")}</Badge>
                            ) : (
                              <Badge variant="default">{t("tables.csv.same")}</Badge>
                            )}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
              {onlyProblems && candidates.length === 0 && (
                <p className="text-xs text-text-tertiary">{t("tables.csv.noProblems")}</p>
              )}
              {hidden > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-text-tertiary">
                  <span>{t("tables.csv.more", { count: hidden })}</span>
                  <Button
                    type="button"
                    variant="outline"
                    size="xs"
                    onClick={() => setLimit((n) => n + PREVIEW_STEP)}
                  >
                    {t("tables.csv.showMore")}
                  </Button>
                </div>
              )}
            </>
          )}
        </>
      )}
    </div>
  )
}

export default CsvImportPanel
