import type React from "react"
import { AlertCircleIcon, AlertTriangleIcon, CheckCircleIcon, InfoIcon, XIcon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { cn } from "@/lib/utils"

type NoticeVariant = "info" | "success" | "warning" | "danger"

// `title` aqui é o cabeçalho do aviso (ReactNode), não o atributo `title` do
// HTML (string). Sem o Omit, a interface conflitava com HTMLAttributes e o tsc
// reprovava o arquivo (TS2430).
interface NoticeProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "title"> {
  variant?: NoticeVariant
  title?: React.ReactNode
  icon?: React.ReactNode
  action?: React.ReactNode
  /**
   * R2-8.2: TODA variante nasce `polite`/`status` por padrão, mesmo
   * `warning`/`danger` — um Notice é, na imensa maioria dos usos deste
   * componente, montado ESTATICAMENTE junto com o resto da página (banner de
   * erro de carga, aviso de config desatualizada), não como reação imediata a
   * uma ação do usuário. `assertive`/`role=alert` interrompe o leitor de tela
   * ativamente e por isso vira OPT-IN: só quando o chamador sabe que o Notice
   * aparece EM RESPOSTA a uma ação (ex.: erro de submit de formulário) ele
   * passa `live="assertive"` explicitamente. `role` acompanha (`alert`),
   * porque `role=alert` já IMPLICA `assertive` — as duas coisas mudam juntas.
   *
   * Antes disto (A11Y-31), `warning`/`danger` eram `assertive` por padrão — um
   * Notice de erro que já estava na tela ao montar a página (não uma reação a
   * clique) interrompia o leitor de tela sem ter havido ação nenhuma do
   * usuário para justificar a interrupção.
   */
  live?: "polite" | "assertive"
  /**
   * Atalho para o `live` certo sem pensar em ARIA:
   *   - `"static"` (padrão): banner montado com a página → `polite` sempre.
   *   - `"action"`: resposta a uma ação do usuário (salvar, lote) →
   *     `danger`/`warning` viram `assertive` (role=alert); `success`/`info`
   *     ficam `polite`.
   * `live` explícito vence.
   */
  announce?: "static" | "action"
  /**
   * Torna o aviso dispensável: botão "Dispensar aviso" (X) à direita. O
   * chamador remove o Notice da tela neste callback.
   */
  onDismiss?: () => void
}

const variantStyles: Record<NoticeVariant, { wrapper: string; icon: React.ReactNode }> = {
  info: {
    wrapper: "border border-primary-200 bg-primary-50 text-primary-800",
    icon: <InfoIcon size={16} />,
  },
  success: {
    wrapper: "border border-success-200 bg-success-50 text-success-800",
    icon: <CheckCircleIcon size={16} />,
  },
  warning: {
    wrapper: "border border-warning-200 bg-warning-50 text-warning-800",
    icon: <AlertTriangleIcon size={16} />,
  },
  danger: {
    wrapper: "border border-danger-200 bg-danger-50 text-danger-800",
    icon: <AlertCircleIcon size={16} />,
  },
}

export const Notice: React.FC<NoticeProps> = ({
  className,
  variant = "info",
  title,
  icon,
  action,
  children,
  live,
  announce = "static",
  onDismiss,
  ...props
}) => {
  const { t } = useTranslation("ui")
  // R2-8.2: `polite`/`status` é o padrão para TODA variante — `assertive`
  // exige opt-in explícito via `live="assertive"` (ver comentário no tipo
  // acima). role e aria-live sempre andam juntos (role=alert já injeta
  // assertive sozinho).
  const ariaLive =
    live ?? (announce === "action" && (variant === "danger" || variant === "warning") ? "assertive" : "polite")
  const role = ariaLive === "assertive" ? "alert" : "status"

  return (
  <div
    className={cn("flex items-start gap-2.5 rounded-md px-3.5 py-2.5 text-sm", variantStyles[variant].wrapper, className)}
    // role/aria-live derivam da variante; props (se passar role/aria-live) sobrescrevem.
    role={role}
    aria-live={ariaLive}
    {...props}
  >
    <div className="mt-0.5 shrink-0" aria-hidden="true">
      {icon ?? variantStyles[variant].icon}
    </div>
    <div className="min-w-0 flex-1">
      {title && <div className="font-semibold">{title}</div>}
      {children && <div className={cn(title && "mt-0.5", "leading-relaxed")}>{children}</div>}
    </div>
    {action && <div className="shrink-0">{action}</div>}
    {onDismiss && (
      <button
        type="button"
        onClick={onDismiss}
        aria-label={t("notice.dismiss")}
        // Alvo de 24px (WCAG 2.5.8) sem inflar a altura do aviso.
        className="-my-0.5 -mr-1 inline-flex min-h-6 min-w-6 shrink-0 items-center justify-center rounded opacity-80 transition-opacity hover:opacity-100 focus-ring"
      >
        <XIcon size={14} aria-hidden="true" />
      </button>
    )}
  </div>
  )
}

export default Notice
