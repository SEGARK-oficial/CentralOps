import type React from "react"
import { Suspense, useCallback, useEffect, useRef, useState } from "react"
import { matchPath, Outlet, useLocation } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { Navigation } from "./Navigation"
import { Header } from "./Header"
import { GlobalFilters } from "./GlobalFilters"
import { Breadcrumbs } from "./Breadcrumbs"
import { ErrorBoundary } from "@/components/shared/ErrorBoundary"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { useDocumentTitle } from "@/hooks/useDocumentTitle"
import { cn } from "@/lib/utils"
import { safeStorage } from "@/lib/safeStorage"

const COLLAPSE_KEY = "centralops_sidebar_collapsed"
const LG_BREAKPOINT = 1024

/**
 * Shell global da aplicação.
 * Orquestra dois eixos de estado da sidebar e os distribui para Header/Navigation:
 *  - `sidebarOpen`: drawer mobile/tablet (<lg).
 *  - `collapsed`: rail só-ícones no desktop (>=lg), persistido.
 * Também trava o scroll do corpo enquanto o drawer está aberto e isola falhas de
 * render por rota num ErrorBoundary, preservando o chrome (sidebar/header).
 */
export const AppLayout: React.FC = () => {
  const { t } = useTranslation("nav")
  const location = useLocation()
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    if (typeof window === "undefined") return false
    return safeStorage.getItem(COLLAPSE_KEY) === "1"
  })

  // Editores densos (ex.: /mappings/:id) ocupam largura total e colapsam a
  // sidebar por padrão para maximizar a área de trabalho — sem alterar a
  // preferência global persistida; o usuário ainda pode expandir dentro do editor.
  const isEditorRoute = matchPath("/mappings/:id", location.pathname) != null
  const [editorRailExpanded, setEditorRailExpanded] = useState(false)
  const effectiveCollapsed = isEditorRoute ? !editorRailExpanded : collapsed

  const openSidebar = useCallback(() => setSidebarOpen(true), [])
  const closeSidebar = useCallback(() => setSidebarOpen(false), [])
  const toggleCollapse = useCallback(() => {
    if (isEditorRoute) {
      setEditorRailExpanded((v) => !v)
      return
    }
    setCollapsed((prev) => {
      const next = !prev
      safeStorage.setItem(COLLAPSE_KEY, next ? "1" : "0")
      return next
    })
  }, [isEditorRoute])

  // Ao cruzar para o desktop, garante que o drawer mobile não fique "preso" aberto.
  useEffect(() => {
    const onResize = () => {
      if (window.innerWidth >= LG_BREAKPOINT) setSidebarOpen(false)
    }
    window.addEventListener("resize", onResize)
    return () => window.removeEventListener("resize", onResize)
  }, [])

  // Trava o scroll do corpo enquanto o drawer está aberto (evita scroll do conteúdo atrás).
  useEffect(() => {
    if (!sidebarOpen) return
    const previous = document.body.style.overflow
    document.body.style.overflow = "hidden"
    return () => {
      document.body.style.overflow = previous
    }
  }, [sidebarOpen])

  const mainRef = useRef<HTMLElement>(null)
  const isFirstRender = useRef(true)

  // A11Y-07: título do documento por rota, derivado do <h1> real da página.
  useDocumentTitle(mainRef, location.pathname)

  // A11Y-08: ao trocar de rota, move o foco para o <main> (sem roubar o foco
  // no carregamento inicial) para que leitores de tela anunciem o novo
  // conteúdo — sem essa âncora o foco fica "preso" no link/botão da rota
  // anterior, que não existe mais na página nova.
  useEffect(() => {
    if (isFirstRender.current) {
      isFirstRender.current = false
      return
    }
    // Aba que é rota (ex.: `/enrichment/sources`) troca de caminho sem trocar de
    // página: o controle usado continua na tela, e tirar o foco dele mandaria
    // quem navega por setas de volta ao topo. Só vale se ele de fato ficou.
    const keep = (location.state as { preserveFocus?: boolean } | null)?.preserveFocus === true
    const active = document.activeElement
    if (keep && active !== mainRef.current && mainRef.current?.contains(active)) return
    mainRef.current?.focus()
    // `location.state` viaja com o caminho; sozinho ele não é troca de página.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.pathname])

  return (
    <div className="flex h-dvh flex-col overflow-hidden bg-surface-secondary">
      <a href="#main-content" className="skip-link">
        {t("skipToContent")}
      </a>

      <Header
        onToggleSidebar={sidebarOpen ? closeSidebar : openSidebar}
        sidebarOpen={sidebarOpen}
        collapsed={effectiveCollapsed}
        onToggleCollapse={toggleCollapse}
      />

      <div className="flex flex-1 overflow-hidden">
        {/* Backdrop — só mobile/tablet, fecha o drawer ao clicar */}
        <div
          className={cn(
            "fixed inset-0 z-modal-backdrop bg-overlay transition-opacity duration-200 lg:hidden",
            sidebarOpen ? "opacity-100 pointer-events-auto" : "opacity-0 pointer-events-none",
          )}
          aria-hidden="true"
          onClick={closeSidebar}
        />

        <Navigation open={sidebarOpen} onClose={closeSidebar} collapsed={effectiveCollapsed} />

        {/* Coluna de conteúdo. aria-hidden quando o drawer cobre a tela (a11y do modal). */}
        <div className="flex flex-1 flex-col overflow-hidden" aria-hidden={sidebarOpen || undefined}>
          <GlobalFilters />

          <main
            ref={mainRef}
            id="main-content"
            tabIndex={-1}
            // Página com rodapé fixo marca o rodapé com `data-sticky-footer`: o
            // recuo de rolagem impede que ele cubra o campo que recebe foco.
            className="flex-1 overflow-y-auto bg-surface-secondary focus:outline-none has-[[data-sticky-footer]]:scroll-pb-36"
            aria-label={t("mainContent")}
          >
            {/* Editor denso = full-bleed (sem max-w-screen-2xl); demais rotas = container centrado de leitura. */}
            <div className={isEditorRoute ? "px-3 py-4 sm:px-4" : "mx-auto max-w-screen-2xl px-4 py-6 sm:px-6"}>
              <Breadcrumbs />
              {/* Boundary por-rota: um erro de página não derruba o shell; reseta ao navegar.
                  Suspense cobre o carregamento dos chunks lazy das rotas, preservando o shell. */}
              <ErrorBoundary variant="inline" resetKey={location.pathname}>
                <Suspense fallback={<LoadingSpinner size="lg" text={t("appLoading.loading")} className="py-20" />}>
                  <Outlet />
                </Suspense>
              </ErrorBoundary>
            </div>
          </main>
        </div>
      </div>
    </div>
  )
}
