/**
 * RuleActionsMenu — menu "⋯" por regra: mover (±1, topo, fim), duplicar, excluir.
 *
 * Um único ponto de Tab por linha (antes eram ↑ ↓ só com a regra aberta e um
 * botão vermelho "Remover" repetido 153 vezes com o mesmo nome). O nome do
 * gatilho carrega o target e a posição da regra — targets se repetem.
 * Padrão APG de menu: setas/Home/End navegam, Esc fecha e devolve o foco.
 */

import type React from "react"
import { useCallback, useEffect, useId, useRef, useState } from "react"
import { MoreHorizontalIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"

export type RuleAction = "moveUp" | "moveDown" | "moveTop" | "moveBottom" | "duplicate" | "delete"

export interface RuleActionsMenuProps {
  /** Nome acessível do gatilho, já traduzido ("Ações da regra x (posição 3)"). */
  triggerLabel: string
  onAction: (action: RuleAction) => void
  /** Ações indisponíveis, com o motivo (já traduzido). */
  disabled?: Partial<Record<RuleAction, string>>
  "data-testid"?: string
}

const ACTIONS: RuleAction[] = ["moveUp", "moveDown", "moveTop", "moveBottom", "duplicate", "delete"]

export const RuleActionsMenu: React.FC<RuleActionsMenuProps> = ({
  triggerLabel,
  onAction,
  disabled = {},
  "data-testid": testId,
}) => {
  const { t } = useTranslation("mappings")
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const listRef = useRef<HTMLDivElement>(null)
  const menuId = useId()

  useEffect(() => {
    if (!open) return
    const onPointerDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) setOpen(false)
    }
    document.addEventListener("mousedown", onPointerDown)
    return () => document.removeEventListener("mousedown", onPointerDown)
  }, [open])

  const items = useCallback(
    () => Array.from(listRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([aria-disabled="true"])') ?? []),
    [],
  )

  useEffect(() => {
    if (!open) return
    const raf = requestAnimationFrame(() => items()[0]?.focus())
    return () => cancelAnimationFrame(raf)
  }, [open, items])

  const close = (refocus: boolean) => {
    setOpen(false)
    if (refocus) triggerRef.current?.focus()
  }

  const handleKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    const list = items()
    if (list.length === 0) return
    const current = list.findIndex((el) => el === document.activeElement)
    const focusAt = (i: number) => list[(i + list.length) % list.length]?.focus()
    switch (e.key) {
      case "ArrowDown":
        e.preventDefault()
        focusAt(current + 1)
        break
      case "ArrowUp":
        e.preventDefault()
        focusAt(current < 0 ? list.length - 1 : current - 1)
        break
      case "Home":
        e.preventDefault()
        focusAt(0)
        break
      case "End":
        e.preventDefault()
        focusAt(list.length - 1)
        break
      case "Escape":
        e.preventDefault()
        e.stopPropagation()
        close(true)
        break
      case "Tab":
        setOpen(false)
        break
    }
  }

  return (
    <div ref={rootRef} className="relative shrink-0">
      <button
        ref={triggerRef}
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        aria-label={triggerLabel}
        onClick={() => setOpen((p) => !p)}
        onKeyDown={(e) => {
          if ((e.key === "ArrowDown" || e.key === "ArrowUp") && !open) {
            e.preventDefault()
            setOpen(true)
          }
        }}
        className="flex h-7 w-7 items-center justify-center rounded text-text-secondary transition-colors hover:bg-surface-tertiary hover:text-text focus-ring"
        data-testid={testId}
      >
        <MoreHorizontalIcon size={16} aria-hidden="true" />
      </button>
      {open && (
        // eslint-disable-next-line jsx-a11y/interactive-supports-focus
        <div
          ref={listRef}
          id={menuId}
          role="menu"
          aria-label={triggerLabel}
          onKeyDown={handleKeyDown}
          className="absolute right-0 top-full z-dropdown mt-1 min-w-[13rem] rounded-md border border-border bg-surface py-1 shadow-md"
        >
          {ACTIONS.map((action) => {
            const reason = disabled[action]
            return (
              <button
                key={action}
                type="button"
                role="menuitem"
                tabIndex={-1}
                aria-disabled={reason ? true : undefined}
                aria-keyshortcuts={t(`ruleActions.shortcuts.${action}`)}
                onClick={() => {
                  if (reason) return
                  close(action !== "delete" && action !== "duplicate")
                  onAction(action)
                }}
                className={cn(
                  "flex w-full items-center justify-between gap-4 px-3 py-1.5 text-left text-sm focus-ring",
                  reason ? "cursor-not-allowed text-text-tertiary" : "text-text hover:bg-surface-tertiary focus:bg-surface-tertiary",
                  action === "delete" && !reason && "text-danger-700",
                )}
                data-testid={testId ? `${testId}-${action}` : undefined}
              >
                <span>
                  {t(`ruleActions.${action}`)}
                  {reason && <span className="block text-xs text-text-tertiary">{reason}</span>}
                </span>
                <kbd className="font-sans text-xs text-text-tertiary">{t(`ruleActions.shortcutHints.${action}`)}</kbd>
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}

export default RuleActionsMenu
