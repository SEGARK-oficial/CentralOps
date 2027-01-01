import type React from "react"
import { cloneElement, forwardRef, isValidElement, useCallback, useLayoutEffect, useRef } from "react"
import { Slot } from "@radix-ui/react-slot"
import { cva, type VariantProps } from "class-variance-authority"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"

// touch-target: em viewport de toque (pointer:coarse), expande padding vertical
// para garantir área mínima de 44px sem alterar a altura visual em desktop (data-dense).
const TOUCH_TARGET_XS = "[@media(pointer:coarse)]:py-[8px]" // h-7 (28px) + 2×8 = 44px
const TOUCH_TARGET_SM = "[@media(pointer:coarse)]:py-[6px]" // h-8 (32px) + 2×6 = 44px

const buttonVariants = cva(
  // focus-ring: estratégia única de foco do design system (globals.css:288-295).
  // Remove variantes ad-hoc anteriores (focus-visible:outline-* / focus-visible:ring-*).
  "inline-flex items-center justify-center gap-2 font-medium transition-colors rounded-md cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed focus-ring " +
    // Em alto contraste o preenchimento some, e um botão sem borda vira texto solto.
    "forced-colors:border forced-colors:border-[ButtonBorder]",
  {
    variants: {
      variant: {
        // Texto sobre preenchimento de matiz é o GROUND, não branco. As matizes
        // do sistema são claras (L~0.70-0.80): branco sobre violeta-600 rende
        // 2.7:1 e reprova; o ground rende 5.96:1.
        primary: "bg-primary-600 text-text-inverse hover:bg-primary-500 active:bg-primary-400",
        secondary: "bg-surface-hover text-text hover:bg-surface-active active:bg-surface-active",
        outline: "border border-border-hover text-text hover:bg-surface-hover hover:border-border-strong active:bg-surface-active",
        ghost: "text-text-secondary hover:bg-surface-hover hover:text-text active:bg-surface-active",
        danger: "bg-danger-500 text-text-inverse hover:bg-danger-600 active:bg-danger-600",
      },
      size: {
        xs: `h-7 px-2 text-xs rounded ${TOUCH_TARGET_XS}`,
        sm: `h-8 px-3 text-sm ${TOUCH_TARGET_SM}`,
        md: "h-9 px-4 text-sm",
        lg: "h-11 px-6 text-base",
      },
    },
    defaultVariants: {
      variant: "primary",
      size: "md",
    },
  },
)

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean
  loading?: boolean
  leftIcon?: React.ReactNode
  rightIcon?: React.ReactNode
}

/**
 * Devolve o foco ao botão quando `loading` termina.
 *
 * `loading` desabilita o botão, e o navegador tira o foco de um botão
 * desabilitado: quem usa teclado voltava ao começo da página a cada "Testar" ou
 * "Salvar". Se o foco já está em outro lugar, ele fica onde está.
 */
function useFocusAfterLoading(loading: boolean, outer: React.ForwardedRef<HTMLButtonElement>) {
  const node = useRef<HTMLButtonElement | null>(null)
  const hadFocus = useRef(false)
  useLayoutEffect(() => {
    if (loading) {
      hadFocus.current = node.current !== null && document.activeElement === node.current
      return
    }
    if (hadFocus.current && document.activeElement === document.body) {
      node.current?.focus({ preventScroll: true })
    }
    hadFocus.current = false
  }, [loading])
  return useCallback(
    (element: HTMLButtonElement | null) => {
      node.current = element
      if (typeof outer === "function") outer(element)
      else if (outer) outer.current = element
    },
    [outer],
  )
}

const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, loading = false, leftIcon, rightIcon, children, disabled, type, ...props }, ref) => {
    const { t } = useTranslation("ui")
    const buttonRef = useFocusAfterLoading(loading, ref)

    // A11Y-41: `asChild` (Radix Slot) existia mas nunca tinha sido usado no
    // app — e tinha um bug latente: o `Slot` só aceita EXATAMENTE UM filho
    // React válido. Com `leftIcon`/`rightIcon`/`loading`, o Button sempre
    // renderizava 2+ elementos (`<span>{leftIcon}</span>` + `<span>{children}</span>`
    // + ...), o que quebra em runtime ("React.Children.only") assim que
    // `asChild` fosse combinado com QUALQUER prop de ícone. O fix: quando
    // `asChild`, a decoração (ícone/spinner) entra DENTRO do único filho
    // (ex.: um `<Link>`) via `cloneElement`, em vez de como irmãos dele.
    const decoratedContent = (
      <>
        {loading && (
          <svg className="animate-spin h-4 w-4" viewBox="0 0 24 24" fill="none" aria-hidden="true">
            <circle cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" strokeDasharray="32" strokeDashoffset="32" />
          </svg>
        )}
        {leftIcon && !loading && <span aria-hidden="true">{leftIcon}</span>}
        <span className={loading ? "opacity-0" : ""}>
          {asChild && isValidElement<{ children?: React.ReactNode }>(children) ? children.props.children : children}
        </span>
        {rightIcon && !loading && <span aria-hidden="true">{rightIcon}</span>}
        {loading && <span className="sr-only">{t("button.loading")}</span>}
      </>
    )

    if (asChild) {
      // `children` é o elemento único a renderizar NO LUGAR do <button> (ex.:
      // `<Link to="...">Rótulo</Link>`) — clonamos pra injetar ícone/spinner
      // como filhos DELE (não como irmãos), satisfazendo o "um filho só" do Slot.
      const child = isValidElement(children) ? children : null
      return (
        <Slot className={cn(buttonVariants({ variant, size, className }))} ref={ref} {...props}>
          {child ? cloneElement(child, undefined, decoratedContent) : children}
        </Slot>
      )
    }

    return (
      <button
        className={cn(buttonVariants({ variant, size, className }))}
        ref={buttonRef}
        disabled={disabled || loading}
        aria-disabled={disabled || loading}
        type={type ?? "button"}
        {...props}
      >
        {decoratedContent}
      </button>
    )
  },
)

Button.displayName = "Button"

export { Button, buttonVariants }
