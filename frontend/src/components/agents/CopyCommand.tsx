import type React from "react"
import { Fragment, useEffect, useRef, useState } from "react"
import { CheckIcon, CopyIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"

/**
 * Seleciona o texto na própria tela. Sem HTTPS o navegador não oferece a área
 * de transferência, e um campo auxiliar fora do Modal perderia o foco para ele.
 */
function selectContents(el: HTMLElement): void {
  const selection = window.getSelection()
  if (!selection) return
  const range = document.createRange()
  range.selectNodeContents(el)
  selection.removeAllRanges()
  selection.addRange(range)
}

async function copy(el: HTMLElement, text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    selectContents(el)
    try {
      return document.execCommand("copy")
    } catch {
      return false
    }
  }
}

interface CopyCommandProps {
  command: string
  /** O que será copiado, para o nome do botão ("Copiar o comando de registro"). */
  copyLabel: string
  "data-testid"?: string
}

export const CopyCommand: React.FC<CopyCommandProps> = ({ command, copyLabel, "data-testid": dataTestId }) => {
  const { t } = useTranslation("agents")
  const codeRef = useRef<HTMLElement>(null)
  const [result, setResult] = useState<"copied" | "selected" | null>(null)

  useEffect(() => {
    if (result !== "copied") return
    const id = window.setTimeout(() => setResult(null), 3000)
    return () => window.clearTimeout(id)
  }, [result])

  const handleCopy = async () => {
    if (!codeRef.current) return
    setResult((await copy(codeRef.current, command)) ? "copied" : "selected")
  }

  return (
    <div>
      <div className="flex flex-col gap-2 rounded-md border border-border bg-surface-tertiary p-2 sm:flex-row sm:items-start">
        <code ref={codeRef} className="min-w-0 flex-1 px-1 py-1 text-xs text-text" data-testid={dataTestId}>
          {/* Uma palavra por bloco: em tela estreita a linha quebra entre elas, e não no meio de "--code". */}
          {command.split(" ").map((word, i) => (
            <Fragment key={i}>
              {i > 0 && " "}
              <span className="inline-block max-w-full [overflow-wrap:anywhere]">{word}</span>
            </Fragment>
          ))}
        </code>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="shrink-0 self-end sm:self-start"
          leftIcon={result === "copied" ? <CheckIcon size={14} /> : <CopyIcon size={14} />}
          onClick={() => void handleCopy()}
          aria-label={copyLabel}
        >
          {result === "copied" ? t("copy.copied") : t("copy.copy")}
        </Button>
      </div>
      <p role="status" className={result === "selected" ? "mt-1 text-xs text-text-secondary" : "sr-only"}>
        {result === "copied" ? t("copy.copied") : result === "selected" ? t("copy.selected") : ""}
      </p>
    </div>
  )
}
