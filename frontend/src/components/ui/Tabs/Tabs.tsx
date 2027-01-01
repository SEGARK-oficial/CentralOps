"use client"

import type React from "react"
import { createContext, Suspense, useContext, useCallback, useEffect, useId, useMemo, useRef, useState } from "react"
import { cn } from "@/lib/utils"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"

/**
 * Componente Tabs acessível (ARIA + navegação por teclado).
 *
 * Filosofia alinhada com o design system: sem Radix (para manter bundle
 * enxuto — já temos @radix-ui/react-slot apenas), uso de CVA/cn quando
 * agrega valor, variantes visuais compatíveis com o design system, etc.
 *
 * Uso:
 *
 *   const [tab, setTab] = useState<"a" | "b">("a")
 *   <Tabs value={tab} onValueChange={setTab}>
 *     <TabsList>
 *       <TabsTrigger value="a" icon={<MailIcon size={16} />}>Email</TabsTrigger>
 *       <TabsTrigger value="b">Collector</TabsTrigger>
 *     </TabsList>
 *     <TabsPanel value="a">…</TabsPanel>
 *     <TabsPanel value="b">…</TabsPanel>
 *   </Tabs>
 *
 * Navegação por teclado (padrão WAI-ARIA):
 * - ArrowLeft/ArrowRight movem o foco e ativam a tab.
 * - Home/End vão para primeira/última.
 * - Tabs com prop ``disabled`` são puladas.
 */

interface TabsContextValue {
  value: string
  onValueChange: (v: string) => void
  idBase: string
  /**
   * R4-8.1: defesa em profundidade contra `TabsTrigger` sem `TabsPanel`
   * correspondente (achado real em `EnrichmentPage`/`IntegrationDetailPage`/
   * `TableVersionsModal` — as 3 páginas montavam o CONTEÚDO da aba via
   * `tab === "x" ? ... : ...` manual, nunca com `<TabsPanel>`, então o
   * `aria-controls` do trigger sempre apontava pra um id que não existe em
   * lugar nenhum do DOM). Cada `TabsPanel` se registra aqui ao montar
   * (independente de estar ativo — `hasPanel` responde "existe esse painel
   * DECLARADO", não "está visível agora"); o trigger só emite `aria-controls`
   * quando o valor está registrado.
   */
  registerPanel: (value: string) => void
  unregisterPanel: (value: string) => void
  hasPanel: (value: string) => boolean
}

const TabsContext = createContext<TabsContextValue | null>(null)

function useTabsCtx(component: string): TabsContextValue {
  const ctx = useContext(TabsContext)
  if (!ctx) {
    throw new Error(`<${component}> precisa estar dentro de <Tabs>`)
  }
  return ctx
}

export interface TabsProps {
  value: string
  onValueChange: (value: string) => void
  children: React.ReactNode
  className?: string
}

export const Tabs: React.FC<TabsProps> = ({ value, onValueChange, children, className }) => {
  const idBase = useId().replace(/:/g, "")
  const [panelValues, setPanelValues] = useState<ReadonlySet<string>>(() => new Set())

  const registerPanel = useCallback((v: string) => {
    setPanelValues((prev) => (prev.has(v) ? prev : new Set(prev).add(v)))
  }, [])
  const unregisterPanel = useCallback((v: string) => {
    setPanelValues((prev) => {
      if (!prev.has(v)) return prev
      const next = new Set(prev)
      next.delete(v)
      return next
    })
  }, [])
  const hasPanel = useCallback((v: string) => panelValues.has(v), [panelValues])

  const ctx = useMemo<TabsContextValue>(
    () => ({ value, onValueChange, idBase, registerPanel, unregisterPanel, hasPanel }),
    [value, onValueChange, idBase, registerPanel, unregisterPanel, hasPanel],
  )
  return (
    <TabsContext.Provider value={ctx}>
      <div className={cn("flex flex-col gap-3", className)}>{children}</div>
    </TabsContext.Provider>
  )
}

// ── TabsList ────────────────────────────────────────────────────────

export interface TabsListProps {
  children: React.ReactNode
  className?: string
  ariaLabel?: string
}

export const TabsList: React.FC<TabsListProps> = ({ children, className, ariaLabel }) => {
  const listRef = useRef<HTMLDivElement>(null)

  /** Setinha → próxima/anterior tab **não-disabled**. */
  const handleKeyDown = useCallback((event: React.KeyboardEvent<HTMLDivElement>) => {
    const triggers = Array.from(
      listRef.current?.querySelectorAll<HTMLButtonElement>(
        '[role="tab"]:not([aria-disabled="true"])',
      ) ?? [],
    )
    if (triggers.length === 0) return

    const currentIdx = triggers.findIndex((el) => el === document.activeElement)
    let nextIdx = -1
    switch (event.key) {
      case "ArrowRight":
        nextIdx = currentIdx < 0 ? 0 : (currentIdx + 1) % triggers.length
        break
      case "ArrowLeft":
        nextIdx =
          currentIdx < 0
            ? triggers.length - 1
            : (currentIdx - 1 + triggers.length) % triggers.length
        break
      case "Home":
        nextIdx = 0
        break
      case "End":
        nextIdx = triggers.length - 1
        break
      default:
        return
    }
    event.preventDefault()
    triggers[nextIdx].focus()
    triggers[nextIdx].click()
  }, [])

  return (
    // Padrão APG de tablist: o CONTAINER captura as setas/Home/End (roving
    // tabindex nos <button role="tab"> filhos) — não precisa ser um tab-stop.
    // eslint-disable-next-line jsx-a11y/interactive-supports-focus
    <div
      ref={listRef}
      role="tablist"
      aria-label={ariaLabel}
      onKeyDown={handleKeyDown}
      className={cn(
        // LAY-21: `flex-wrap` empilhava as abas em 2+ linhas em telas
        // estreitas ou com muitas abas — `flex-nowrap overflow-x-auto` rola
        // horizontalmente em vez disso (padrão de tab bar).
        "flex flex-nowrap items-center gap-1 overflow-x-auto border-b border-border",
        className,
      )}
    >
      {children}
    </div>
  )
}

// ── TabsTrigger ─────────────────────────────────────────────────────

export interface TabsTriggerProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  value: string
  icon?: React.ReactNode
  /** Badge à direita (útil para contadores tipo "3 pendentes"). */
  badge?: React.ReactNode
}

export const TabsTrigger: React.FC<TabsTriggerProps> = ({
  value,
  children,
  icon,
  disabled = false,
  className,
  badge,
  ...rest
}) => {
  const ctx = useTabsCtx("TabsTrigger")
  const selected = ctx.value === value
  return (
    <button
      {...rest}
      type="button"
      role="tab"
      id={`${ctx.idBase}-tab-${value}`}
      aria-controls={ctx.hasPanel(value) ? `${ctx.idBase}-panel-${value}` : undefined}
      aria-selected={selected}
      aria-disabled={disabled}
      tabIndex={selected ? 0 : -1}
      disabled={disabled}
      onClick={() => !disabled && ctx.onValueChange(value)}
      className={cn(
        // focus-ring: estratégia única de foco do design system.
        // shrink-0: com o TabsList em overflow-x-auto (LAY-21), sem isso o
        // flex comprimiria/truncaria os rótulos em vez de rolar.
        "inline-flex shrink-0 items-center gap-2 border-b-2 px-3 py-2 text-sm font-medium transition-colors focus-ring",
        "-mb-px", // alinha a border-b do trigger sobre a border-b do TabsList
        selected
          ? "border-primary-600 text-primary-700 forced-colors:border-[Highlight]"
          : // Em alto contraste a borda transparente vira cor de texto, e todas as
            // abas pareciam ativas.
            "border-transparent text-text-secondary hover:text-text hover:border-border forced-colors:border-[Canvas]",
        disabled && "cursor-not-allowed opacity-50",
        className,
      )}
    >
      {icon && (
        <span className="shrink-0" aria-hidden="true">
          {icon}
        </span>
      )}
      <span>{children}</span>
      {badge && <span className="shrink-0">{badge}</span>}
    </button>
  )
}

// ── TabsPanel ───────────────────────────────────────────────────────

export interface TabsPanelProps extends React.HTMLAttributes<HTMLDivElement> {
  value: string
  /** Se true, mantém a árvore renderizada (apenas oculta). Útil para
   *  preservar scroll/input state ao trocar de aba. Default: false (unmount). */
  keepMounted?: boolean
}

export const TabsPanel: React.FC<TabsPanelProps> = ({
  value,
  children,
  className,
  keepMounted = false,
  ...rest
}) => {
  const ctx = useTabsCtx("TabsPanel")
  // Registra ESTE valor como "existe painel" independente de estar ativo —
  // `hasPanel` responde por declaração, não por montagem visível (o próprio
  // painel inativo sem `keepMounted` retorna `null` mais abaixo, mas o
  // registro já rodou).
  // Deps: SÓ `registerPanel`/`unregisterPanel` (estáveis via `useCallback([])`
  // em `Tabs`) + `value` — nunca `ctx` inteiro. `ctx` muda de identidade a
  // cada `registerPanel`/`unregisterPanel` (o `useMemo` depende de `hasPanel`,
  // que depende de `panelValues`), então `[ctx, value]` reexecutava este
  // efeito a cada registro: registra → `ctx` muda → cleanup desregistra →
  // `ctx` muda de novo → registra de novo → looping infinito de render.
  useEffect(() => {
    ctx.registerPanel(value)
    return () => ctx.unregisterPanel(value)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ctx.registerPanel, ctx.unregisterPanel, value])
  const active = ctx.value === value
  if (!active && !keepMounted) return null
  return (
    <div
      {...rest}
      role="tabpanel"
      id={`${ctx.idBase}-panel-${value}`}
      aria-labelledby={`${ctx.idBase}-tab-${value}`}
      hidden={!active}
      className={cn("focus-ring", className)}
      tabIndex={0}
    >
      {/*
        R3-8.1: com namespaces de i18n sob demanda (`useSuspense: true`), um
        componente de outro namespace montado dentro de uma aba (ex.:
        IntegrationDetailPage — abas com ns `dashboard`/`config`) suspende até
        o ÚNICO `<Suspense>` da rota, em `AppLayout` — a PÁGINA inteira some,
        não só o painel. Um `<Suspense>` local aqui contém isso: só a aba
        pisca o fallback compacto, o resto da tela (incluindo as OUTRAS abas e
        o Modal/Drawer em volta, se houver) continua visível.
      */}
      <Suspense fallback={<LoadingSpinner size="sm" className="py-6" />}>{children}</Suspense>
    </div>
  )
}
