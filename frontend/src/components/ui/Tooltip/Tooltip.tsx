/**
 * Tooltip — camada visual curta ancorada num gatilho FOCÁVEL.
 *
 * Substitui o `title=` sozinho (padrão 8 da revisão de UI/UX): `title` não
 * abre por teclado nem por toque e é lido de forma inconsistente. Aqui:
 *
 *   - abre com hover, com foco (Tab) e com toque/clique (toque fixa aberto;
 *     um segundo toque ou um toque fora fecha);
 *   - Escape fecha (WCAG 1.4.13 — dispensável); o cursor pode passar para a
 *     camada sem ela sumir (hoverable);
 *   - leitor de tela NÃO depende da camada: com `describe` (padrão) o
 *     conteúdo fica numa cópia `sr-only` sempre presente, ligada ao gatilho
 *     por `aria-describedby`; sem `describe`, o próprio gatilho já carrega o
 *     texto (caso do `TruncatedText`). A camada flutuante é `aria-hidden`.
 *
 * Gatilho: por padrão um `<button type="button">` com `children` dentro. Para
 * ancorar em outro controle (ex.: checkbox de linha), passe uma função em
 * `children` e espalhe as props recebidas no elemento focável.
 *
 * Só para texto curto, não interativo. Conteúdo com link ou ação → `HelpTooltip`
 * com `learnMoreHref` (disclosure) ou `Drawer`/`Modal`.
 *
 * @example
 *   <Tooltip content={reasonText}>{label}</Tooltip>
 *   <Tooltip content={reason}>{(p) => <input type="checkbox" {...p} />}</Tooltip>
 */
import type React from "react"
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react"
import { createPortal } from "react-dom"
import { cn } from "@/lib/utils"

/** Props que o gatilho customizado precisa espalhar no elemento focável. */
export interface TooltipTriggerProps {
  ref: (el: HTMLElement | null) => void
  onMouseEnter: (e: React.MouseEvent) => void
  onMouseLeave: (e: React.MouseEvent) => void
  onFocus: (e: React.FocusEvent) => void
  onBlur: (e: React.FocusEvent) => void
  onPointerDown: (e: React.PointerEvent) => void
  onClick: (e: React.MouseEvent) => void
  "aria-describedby"?: string
}

export interface TooltipProps {
  /** Conteúdo da camada (texto curto). */
  content: React.ReactNode
  /** Conteúdo do botão-gatilho padrão, ou render-prop para gatilho próprio. */
  children: React.ReactNode | ((trigger: TooltipTriggerProps) => React.ReactNode)
  /**
   * Liga `content` ao gatilho por `aria-describedby` (cópia sr-only sempre
   * presente). Desligue quando o gatilho já contém o mesmo texto. Padrão: true.
   */
  describe?: boolean
  /** Classes do botão-gatilho padrão. */
  triggerClassName?: string
  /** Nome acessível do botão-gatilho padrão, se o conteúdo não bastar. */
  triggerAriaLabel?: string
  /** Classes da camada flutuante. */
  className?: string
  /** `data-testid` do botão-gatilho padrão. */
  "data-testid"?: string
  /** Para o clique no gatilho não chegar à linha/cartão clicável por baixo. Padrão: true. */
  stopPropagation?: boolean
}

const OFFSET = 6
const VIEWPORT_MARGIN = 8
const HOVER_BRIDGE_MS = 120

interface Position {
  top: number
  left: number
}

export const Tooltip: React.FC<TooltipProps> = ({
  content,
  children,
  describe = true,
  triggerClassName,
  triggerAriaLabel,
  className,
  "data-testid": dataTestId,
  stopPropagation = true,
}) => {
  const baseId = useId()
  const panelId = `${baseId}-tooltip`
  const descriptionId = `${baseId}-description`
  const [hovered, setHovered] = useState(false)
  const [focused, setFocused] = useState(false)
  const [pinned, setPinned] = useState(false)
  const open = hovered || focused || pinned
  const [position, setPosition] = useState<Position | null>(null)

  const triggerRef = useRef<HTMLElement | null>(null)
  const panelRef = useRef<HTMLDivElement | null>(null)
  const closeTimer = useRef<number | null>(null)
  const pointerTypeRef = useRef<string | null>(null)
  const wasOpenAtPointerDown = useRef(false)

  const cancelClose = useCallback(() => {
    if (closeTimer.current != null) {
      window.clearTimeout(closeTimer.current)
      closeTimer.current = null
    }
  }, [])

  const closeAll = useCallback(() => {
    cancelClose()
    setHovered(false)
    setFocused(false)
    setPinned(false)
  }, [cancelClose])

  useEffect(() => cancelClose, [cancelClose])

  const computePosition = useCallback(() => {
    const trigger = triggerRef.current
    if (!trigger) return
    const rect = trigger.getBoundingClientRect()
    const panelHeight = panelRef.current?.offsetHeight ?? 0
    const panelWidth = panelRef.current?.offsetWidth ?? 0
    let top = rect.bottom + OFFSET
    if (panelHeight > 0 && top + panelHeight > window.innerHeight - VIEWPORT_MARGIN && rect.top - panelHeight - OFFSET > VIEWPORT_MARGIN) {
      top = rect.top - panelHeight - OFFSET
    }
    let left = rect.left
    if (panelWidth > 0 && left + panelWidth > window.innerWidth - VIEWPORT_MARGIN) {
      left = Math.max(VIEWPORT_MARGIN, window.innerWidth - panelWidth - VIEWPORT_MARGIN)
    }
    setPosition((prev) => (prev && prev.top === top && prev.left === left ? prev : { top, left }))
  }, [])

  useLayoutEffect(() => {
    if (!open) {
      setPosition(null)
      return
    }
    computePosition()
  }, [open, computePosition])

  // Segunda passada: com a camada montada, mede a altura real para decidir o flip.
  useLayoutEffect(() => {
    if (open && position) computePosition()
    // Só depois da primeira posição; recalcula uma vez por abertura.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, position === null])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        // Não fecha o Modal por baixo junto.
        e.stopPropagation()
        closeAll()
      }
    }
    const onPointerDown = (e: PointerEvent) => {
      const target = e.target as Node
      if (triggerRef.current?.contains(target) || panelRef.current?.contains(target)) return
      closeAll()
    }
    const onReposition = () => computePosition()
    document.addEventListener("keydown", onKey, true)
    document.addEventListener("pointerdown", onPointerDown)
    window.addEventListener("scroll", onReposition, true)
    window.addEventListener("resize", onReposition)
    return () => {
      document.removeEventListener("keydown", onKey, true)
      document.removeEventListener("pointerdown", onPointerDown)
      window.removeEventListener("scroll", onReposition, true)
      window.removeEventListener("resize", onReposition)
    }
  }, [open, closeAll, computePosition])

  const triggerProps: TooltipTriggerProps = {
    ref: (el) => {
      triggerRef.current = el
    },
    onMouseEnter: () => {
      cancelClose()
      setHovered(true)
    },
    onMouseLeave: () => {
      cancelClose()
      closeTimer.current = window.setTimeout(() => setHovered(false), HOVER_BRIDGE_MS)
    },
    onFocus: () => setFocused(true),
    onBlur: () => {
      setFocused(false)
      setPinned(false)
    },
    onPointerDown: (e) => {
      pointerTypeRef.current = e.pointerType || "mouse"
      wasOpenAtPointerDown.current = open
    },
    onClick: (e) => {
      if (stopPropagation) e.stopPropagation()
      const pointerType = pointerTypeRef.current
      pointerTypeRef.current = null
      // Toque: o foco do próprio toque já "abriu" — decide pelo estado de
      // ANTES do toque. Mouse/teclado: o clique alterna a fixação.
      const shouldClose = pointerType === "touch" || pointerType === "pen" ? wasOpenAtPointerDown.current : pinned
      if (shouldClose) closeAll()
      else setPinned(true)
    },
    "aria-describedby": describe ? descriptionId : undefined,
  }

  const trigger =
    typeof children === "function" ? (
      children(triggerProps)
    ) : (
      <button
        type="button"
        {...triggerProps}
        aria-label={triggerAriaLabel}
        data-testid={dataTestId}
        className={cn("rounded-sm text-left focus-ring", triggerClassName)}
      >
        {children}
      </button>
    )

  const panel =
    open && typeof document !== "undefined"
      ? createPortal(
          <div
            ref={panelRef}
            id={panelId}
            role="tooltip"
            // Camada visual: o leitor de tela recebe o texto pelo gatilho ou
            // pela cópia sr-only (ver cabeçalho do arquivo).
            aria-hidden="true"
            onMouseEnter={() => {
              cancelClose()
              setHovered(true)
            }}
            onMouseLeave={() => {
              cancelClose()
              closeTimer.current = window.setTimeout(() => setHovered(false), HOVER_BRIDGE_MS)
            }}
            style={{
              position: "fixed",
              top: position?.top ?? 0,
              left: position?.left ?? 0,
              zIndex: "var(--z-index-tooltip)",
              visibility: position ? "visible" : "hidden",
            }}
            className={cn(
              "max-w-[min(32rem,calc(100vw-1rem))] whitespace-pre-wrap break-words rounded-md border border-border bg-surface px-2.5 py-1.5 text-xs text-text shadow-lg",
              className,
            )}
          >
            {content}
          </div>,
          document.body,
        )
      : null

  return (
    <>
      {trigger}
      {describe && (
        <span id={descriptionId} className="sr-only">
          {content}
        </span>
      )}
      {panel}
    </>
  )
}

export default Tooltip
