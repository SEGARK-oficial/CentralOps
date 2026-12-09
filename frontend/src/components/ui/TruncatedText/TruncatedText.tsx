/**
 * TruncatedText — corta visualmente (reticências) sem esconder o valor.
 *
 * Substitui `<span className="truncate" title={x}>{x}</span>` (padrão 8 da
 * revisão de UI/UX: `title` não abre por teclado nem por toque).
 *
 *   - Leitor de tela: o texto COMPLETO está sempre no DOM (o corte é só CSS),
 *     então é lido inteiro, sem duplicar.
 *   - Teclado e toque: SÓ quando o texto de fato não cabe, o trecho vira um
 *     alvo focável que abre um tooltip com o valor completo (foco, hover,
 *     toque). Texto que cabe não cria parada de Tab.
 *   - Dentro de algo já interativo (link, botão, cartão-botão), passe
 *     `interactive={false}`: não aninha um botão no outro; o valor completo
 *     continua no nome acessível do pai.
 *
 * @example
 *   <TruncatedText text={rule.name} className="max-w-[24ch]" />
 *   <TruncatedText text={query.statement} lines={2} mono />
 */
import type React from "react"
import { useCallback, useEffect, useState } from "react"
import { cn } from "@/lib/utils"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"

export interface TruncatedTextProps {
  /** Valor completo. */
  text: string
  /** Linhas visíveis antes do corte (1 = reticências numa linha). Padrão 1. */
  lines?: 1 | 2 | 3
  /** Fonte mono (ids, hashes, consultas). */
  mono?: boolean
  /** `false` dentro de link/botão: sem segundo alvo focável. Padrão true. */
  interactive?: boolean
  /** Classes do texto (ex.: `max-w-[20ch]`). Precisa de largura limitada para cortar. */
  className?: string
  "data-testid"?: string
}

const CLAMP: Record<2 | 3, string> = { 2: "line-clamp-2", 3: "line-clamp-3" }

function isOverflowing(el: HTMLElement): boolean {
  return el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1
}

export const TruncatedText: React.FC<TruncatedTextProps> = ({
  text,
  lines = 1,
  mono = false,
  interactive = true,
  className,
  "data-testid": dataTestId,
}) => {
  const [el, setEl] = useState<HTMLElement | null>(null)
  const [overflowing, setOverflowing] = useState(false)

  const measure = useCallback(() => {
    if (el) setOverflowing(isOverflowing(el))
  }, [el])

  useEffect(() => {
    if (!el) return
    measure()
    if (typeof ResizeObserver === "undefined") return
    const ro = new ResizeObserver(() => measure())
    ro.observe(el)
    return () => ro.disconnect()
  }, [el, measure, text])

  const textClass = cn(
    "min-w-0 max-w-full",
    lines === 1 ? "block truncate" : cn("block break-words", CLAMP[lines]),
    mono && "font-mono",
    className,
  )

  if (!interactive || !overflowing) {
    return (
      <span ref={setEl} className={textClass} data-testid={dataTestId} data-truncated={overflowing || undefined}>
        {text}
      </span>
    )
  }

  return (
    <Tooltip
      content={text}
      // O gatilho já contém o texto inteiro: descrever de novo seria leitura dupla.
      describe={false}
      triggerClassName={cn("max-w-full align-bottom", lines === 1 ? "inline-block" : "block")}
    >
      <span ref={setEl} className={textClass} data-testid={dataTestId} data-truncated="true">
        {text}
      </span>
    </Tooltip>
  )
}

export default TruncatedText
