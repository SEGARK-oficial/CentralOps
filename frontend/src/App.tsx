import { lazy, useEffect, useMemo, useState } from "react"
import type React from "react"
import {
  createBrowserRouter,
  createRoutesFromElements,
  Navigate,
  Outlet,
  Route,
  RouterProvider,
  useNavigate,
  useRouteError,
} from "react-router-dom"
import { useTranslation } from "react-i18next"
import { AppLayout } from "./components/layout/AppLayout"
import { AuthProvider, useAuth } from "./contexts/AuthContext"
import { EditionProvider } from "./contexts/EditionContext"
import { PlatformProvider } from "./contexts/PlatformContext"
import { ErrorBoundary } from "./components/shared/ErrorBoundary"
import { RequirePermission } from "./components/auth/RequirePermission"
import * as api from "./services/api"
import { CommandPalette } from "./components/ui/CommandPalette"
import type { PaletteCommand } from "./components/ui/CommandPalette"
import {
  LayoutDashboardIcon,
  PlugZapIcon,
  ServerIcon,
  RouteIcon,
  DatabaseIcon,
  ShieldAlertIcon,
  NetworkIcon,
  MapIcon,
  LibraryIcon,
} from "lucide-react"

// Pages — code-splitting por rota (React.lazy). O usuário que abre só o Dashboard
// não baixa mais o JS de editores/admin pesados no bundle inicial. LoginPage e
// NotFoundPage ficam eager por serem leves e estarem fora do <Suspense> do shell.
import LoginPage from "./pages/LoginPage"
import NotFoundPage from "./pages/NotFoundPage"

// Enterprise edition routes. Empty in the Community build; the Enterprise
// build overrides `@/ee/routes` via resolve.alias.
import { eeRoutes } from "@/ee/routes"
const DashboardPage = lazy(() => import("./pages/DashboardPage"))
const OrganizationsPage = lazy(() => import("./pages/OrganizationsPage"))
const IntegrationsPage = lazy(() => import("./pages/IntegrationsPage"))
const IntegrationDetailPage = lazy(() => import("./pages/IntegrationDetailPage"))
const HistoryPage = lazy(() => import("./pages/HistoryPage"))
const QueriesPage = lazy(() => import("./pages/QueriesPage"))
const SchedulesPage = lazy(() => import("./pages/SchedulesPage"))
// QueryJobsPage + CorrelationRulesPage (federated search)
// ship only in the EE overlay (lazy-loaded via @/ee/routes). DetectionsPage STAYS — the
// Community scheduler emits Detections; triage is base SOC.
const DetectionsPage = lazy(() => import("./pages/DetectionsPage"))
const ConfigPage = lazy(() => import("./pages/ConfigPage"))
const CollectorsPage = lazy(() => import("./pages/CollectorsPage"))
const DestinationsPage = lazy(() => import("./pages/DestinationsPage"))
const EnrichmentPage = lazy(() => import("./pages/EnrichmentPage"))
const EnrichmentPolicyPage = lazy(() => import("./pages/EnrichmentPolicyPage"))
const AgentsPage = lazy(() => import("./pages/AgentsPage"))
const AgentDetailPage = lazy(() => import("./pages/AgentDetailPage"))
const DestinationDetailPage = lazy(() => import("./pages/DestinationDetailPage"))
const RoutesPage = lazy(() => import("./pages/RoutesPage"))
const FlowPage = lazy(() => import("./pages/FlowPage"))
const AdminUsersPage = lazy(() => import("./pages/AdminUsersPage"))
const OcsfGovernancePage = lazy(() => import("./pages/OcsfGovernancePage"))
// Rota keyed pelo id (`MappingEditorRoute`): /mappings/A → /mappings/B monta
// um editor novo, sem herdar o rascunho de A.
const MappingEditorPage = lazy(() =>
  import("./pages/MappingEditorPage").then((m) => ({ default: m.MappingEditorRoute })),
)
const PipelineHealthPage = lazy(() => import("./pages/PipelineHealthPage"))
const DriftExplorerPage = lazy(() => import("./pages/DriftExplorerPage"))
const QuarantinePage = lazy(() => import("./pages/QuarantinePage"))
const SourceCatalogPage = lazy(() => import("./pages/SourceCatalogPage"))
const RestConnectorsPage = lazy(() => import("./pages/RestConnectorsPage"))
const RestConnectorEditorPage = lazy(() => import("./pages/RestConnectorEditorPage"))
const MappingsListPage = lazy(() => import("./pages/MappingsListPage"))
const ServiceAccountsPage = lazy(() => import("./pages/ServiceAccountsPage"))
const TokensPage = lazy(() => import("./pages/TokensPage"))
const AccountSettingsPage = lazy(() => import("./pages/AccountSettingsPage"))

const AppLoadingScreen: React.FC = () => {
  // Mostra `companyName` do AuthContext quando já carregou o /api/auth/status;
  // antes disso, exibe um placeholder neutro ("Carregando..."). Evita
  // hardcode "CentralOps" que ignora a customização via APP_COMPANY_NAME.
  const { t } = useTranslation("nav")
  const { companyName, loading } = useAuth()
  return (
    <div className="flex min-h-screen items-center justify-center bg-sidebar px-6" role="status" aria-live="polite">
      <div className="w-full max-w-sm rounded-3xl border border-border bg-surface p-8 text-center shadow-xl">
        <div className="mx-auto mb-5 h-10 w-10 animate-spin rounded-full border-4 border-primary-100 border-t-primary-600" aria-hidden="true" />
        {/* <p> em vez de <h1>: tela transitória; o anúncio acessível já vem de role=status. */}
        <p className="text-lg font-semibold text-text">
          {loading ? t("appLoading.loading") : companyName}
        </p>
        <p className="mt-2 text-sm text-text-secondary">{t("appLoading.validatingSession")}</p>
      </div>
    </div>
  )
}

const HomeRedirect: React.FC = () => {
  const { user } = useAuth()

  if (!user) {
    return <Navigate to="/login" replace />
  }

  return <Navigate to="/dashboard" replace />
}

const LoginRoute: React.FC = () => {
  const { user, loading } = useAuth()

  if (loading) {
    return <AppLoadingScreen />
  }

  if (user) {
    return <HomeRedirect />
  }

  return <LoginPage />
}

const ProtectedLayout: React.FC = () => {
  const { user, loading } = useAuth()

  if (loading) {
    return <AppLoadingScreen />
  }

  if (!user) {
    return <Navigate to="/login" replace />
  }

  return (
    <PlatformProvider>
      <EditionProvider>
        <AppLayout />
      </EditionProvider>
    </PlatformProvider>
  )
}

interface RoleGuardProps {
  // "requiredRole", não "role": um prop chamado `role` no JSX colide com o
  // atributo ARIA `role` — o `jsx-a11y/aria-role` (R4-9.1) não sabe distinguir
  // "isto é um componente React" de "isto é um elemento DOM", e reprovava
  // `role="admin"` como um valor ARIA inválido. Nome inequívoco em vez de
  // silenciar a regra.
  requiredRole: "admin"
  children: React.ReactElement
}

const ForbiddenRedirectListener: React.FC = () => {
  const navigate = useNavigate()

  useEffect(() => {
    const handleForbidden = (event: Event) => {
      const redirectTo = (event as CustomEvent<{ redirectTo?: string }>).detail?.redirectTo || "/dashboard"
      navigate(redirectTo, { replace: true })
    }

    window.addEventListener("app-api-forbidden", handleForbidden)
    return () => {
      window.removeEventListener("app-api-forbidden", handleForbidden)
    }
  }, [navigate])

  return null
}

export const RoleGuard: React.FC<RoleGuardProps> = ({ requiredRole, children }) => {
  const { user } = useAuth()
  const [adminAccessState, setAdminAccessState] = useState<"idle" | "checking" | "allowed" | "blocked">("idle")

  useEffect(() => {
    // Só acessa `user?.id`/`user?.role` (nunca o objeto `user` inteiro) — as
    // duas sub-propriedades já estão na dependency list abaixo. `user` vem de
    // `useState` (identidade estável entre renders) e `updateUser` faz merge
    // parcial (`{...prev, ...partial}`): uma edição de campo NÃO relacionado
    // (ex.: nome de exibição) troca a identidade do objeto sem tocar id/role,
    // e não deveria re-disparar a checagem de admin. Depender do objeto
    // inteiro reabriria essa checagem à toa a cada edição de perfil.
    if (user?.id == null || requiredRole !== "admin" || user?.role !== "admin") {
      setAdminAccessState("idle")
      return
    }

    let isCancelled = false
    setAdminAccessState("checking")

    void api
      .verifyAdminAccess()
      .then(() => {
        if (!isCancelled) {
          setAdminAccessState("allowed")
        }
      })
      .catch(() => {
        if (!isCancelled) {
          setAdminAccessState("blocked")
        }
      })

    return () => {
      isCancelled = true
    }
  }, [requiredRole, user?.id, user?.role])

  if (!user) {
    return <Navigate to="/login" replace />
  }

  if (requiredRole === "admin") {
    if (user.role !== "admin") {
      return <Navigate to="/dashboard" replace />
    }

    if (adminAccessState === "idle" || adminAccessState === "checking") {
      return <AppLoadingScreen />
    }

    if (adminAccessState === "blocked") {
      return <Navigate to="/dashboard" replace />
    }

    return children
  }

  return children
}

/**
 * AppCommandPalette — monta a paleta ⌘K uma única vez no nível do app.
 * Precisa estar dentro do roteador (rota raiz) para usar useNavigate.
 */
const AppCommandPalette: React.FC = () => {
  const { t } = useTranslation("nav")
  const navigate = useNavigate()

  const commands: PaletteCommand[] = useMemo(
    () => [
      {
        id: "nav-dashboard",
        label: t("commandPalette.items.dashboard.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.dashboard.keywords").split(", "),
        icon: <LayoutDashboardIcon size={16} />,
        run: () => navigate("/dashboard"),
      },
      {
        id: "nav-integrations",
        label: t("commandPalette.items.integrations.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.integrations.keywords").split(", "),
        icon: <PlugZapIcon size={16} />,
        run: () => navigate("/integrations"),
      },
      {
        id: "nav-agents",
        label: t("commandPalette.items.agents.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.agents.keywords").split(", "),
        icon: <ServerIcon size={16} />,
        run: () => navigate("/agents"),
      },
      {
        id: "nav-collectors",
        label: t("commandPalette.items.collectors.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.collectors.keywords").split(", "),
        icon: <ServerIcon size={16} />,
        run: () => navigate("/collectors"),
      },
      {
        id: "nav-destinations",
        label: t("commandPalette.items.destinations.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.destinations.keywords").split(", "),
        icon: <DatabaseIcon size={16} />,
        run: () => navigate("/destinations"),
      },
      {
        id: "nav-routes",
        label: t("commandPalette.items.routes.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.routes.keywords").split(", "),
        icon: <RouteIcon size={16} />,
        run: () => navigate("/routes"),
      },
      {
        id: "nav-quarantine",
        label: t("commandPalette.items.quarantine.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.quarantine.keywords").split(", "),
        icon: <ShieldAlertIcon size={16} />,
        run: () => navigate("/quarantine"),
      },
      {
        id: "nav-mappings",
        label: t("commandPalette.items.mappings.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.mappings.keywords").split(", "),
        icon: <MapIcon size={16} />,
        run: () => navigate("/mappings"),
      },
      {
        id: "nav-catalog",
        label: t("commandPalette.items.catalog.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.catalog.keywords").split(", "),
        icon: <LibraryIcon size={16} />,
        run: () => navigate("/catalog"),
      },
      {
        id: "nav-pipeline-health",
        label: t("commandPalette.items.pipelineHealth.label"),
        group: t("commandPalette.groups.navigate"),
        keywords: t("commandPalette.items.pipelineHealth.keywords").split(", "),
        icon: <NetworkIcon size={16} />,
        run: () => navigate("/pipeline-health"),
      },
    ],
    [navigate, t],
  )

  return <CommandPalette commands={commands} />
}

/**
 * Rota raiz (sem path): o que antes ficava solto dentro do `<BrowserRouter>`
 * — listener de 403 e paleta ⌘K — passa a ser o layout de TODAS as rotas.
 */
const RootLayout: React.FC = () => (
  <>
    <ForbiddenRedirectListener />
    {/* Paleta ⌘K — montada uma vez; funciona em qualquer rota */}
    <AppCommandPalette />
    <Outlet />
  </>
)

/**
 * Data router e erro de render: o `RouterProvider` captura exceções das rotas
 * no próprio boundary e, sem `errorElement`, mostraria a tela padrão do
 * react-router. Repassar o erro mantém o contrato anterior — quem trata é o
 * `ErrorBoundary variant="page"` em volta do roteador (páginas dentro do
 * shell continuam no `ErrorBoundary` inline do `AppLayout`, que é mais
 * interno e captura antes).
 */
const RethrowRouteError: React.FC = () => {
  const error = useRouteError()
  throw error instanceof Error ? error : new Error(String(error))
}

/**
 * Árvore de rotas do app, como OBJETOS de rota (data router). Escrita em JSX
 * por `createRoutesFromElements` — o seam `@/ee/routes` continua devolvendo
 * elementos `<Route>`, aceitos aqui sem mudança no overlay Enterprise.
 *
 * Exportada para testes montarem o app num `createMemoryRouter`.
 */
export const appRoutes = createRoutesFromElements(
  <Route element={<RootLayout />} errorElement={<RethrowRouteError />}>
    <Route path="/login" element={<LoginRoute />} />

    <Route path="/" element={<ProtectedLayout />}>
      <Route index element={<HomeRedirect />} />

      {/* Overview */}
      <Route path="dashboard" element={<DashboardPage />} />
      <Route
        path="organizations"
        element={
          <RoleGuard requiredRole="admin">
            <OrganizationsPage />
          </RoleGuard>
        }
      />
      <Route path="integrations" element={<IntegrationsPage />} />
      <Route path="integrations/:id" element={<IntegrationDetailPage />} />
      <Route
        path="agents"
        element={
          <RoleGuard requiredRole="admin">
            <AgentsPage />
          </RoleGuard>
        }
      />
      <Route
        path="agents/:id"
        element={
          <RoleGuard requiredRole="admin">
            <AgentDetailPage />
          </RoleGuard>
        }
      />
      <Route path="catalog" element={<SourceCatalogPage />} />
      <Route path="rest-connectors" element={<RestConnectorsPage />} />
      <Route path="rest-connectors/new" element={<RestConnectorEditorPage />} />
      <Route path="rest-connectors/:id" element={<RestConnectorEditorPage />} />
      <Route path="mappings" element={<MappingsListPage />} />
      <Route path="mappings/:id" element={<MappingEditorPage />} />
      <Route path="drift" element={<DriftExplorerPage />} />
      <Route path="quarantine" element={<QuarantinePage />} />
      {/* "pipeline-health" e não "health": o nginx serve um healthcheck em /health
          que sombreava a rota SPA (page-load direto retornava "healthy"). */}
      <Route path="pipeline-health" element={<PipelineHealthPage />} />

      {/* Operations */}
      <Route path="collectors" element={<CollectorsPage />} />
      {/* Enriquecimento (ADR-LOCAL-0002): catálogo plugin-driven, tabelas do
          cliente e políticas versionadas. Admin — a política decide o que sai
          do ambiente do cliente para terceiros. */}
      {/* `:tab?` e não uma rota por aba: o MESMO elemento atende todas, então
          trocar de aba não remonta a página nem refaz as 5 chamadas de carga. */}
      <Route
        path="enrichment/:tab?"
        element={
          <RoleGuard requiredRole="admin">
            <EnrichmentPage />
          </RoleGuard>
        }
      />
      {/* Editor de política em página própria. Ter URL não é conveniência: o
          editor é onde se decide o que sai do ambiente do cliente, e sem
          endereço não dá para revisar a quatro mãos nem voltar ao mesmo
          ponto depois de recarregar. */}
      <Route
        path="enrichment/policies/:id"
        element={
          <RoleGuard requiredRole="admin">
            <EnrichmentPolicyPage />
          </RoleGuard>
        }
      />
      <Route
        path="destinations"
        element={
          <RoleGuard requiredRole="admin">
            <DestinationsPage />
          </RoleGuard>
        }
      />
      <Route
        path="destinations/:id"
        element={
          <RoleGuard requiredRole="admin">
            <DestinationDetailPage />
          </RoleGuard>
        }
      />
      <Route
        path="routes"
        element={
          <RoleGuard requiredRole="admin">
            <RoutesPage />
          </RoleGuard>
        }
      />
      <Route
        path="flow"
        element={
          <RoleGuard requiredRole="admin">
            <FlowPage />
          </RoleGuard>
        }
      />
      {/* triagem de detecções (QUERY_RUN; PATCH exige query.run).
          query-jobs (busca federada) ship via @/ee/routes (EE overlay). */}
      <Route
        path="detections"
        element={
          <RequirePermission perm="query.run" fallback={<Navigate to="/dashboard" replace />}>
            <DetectionsPage />
          </RequirePermission>
        }
      />
      <Route path="history" element={<HistoryPage />} />

      {/* Detecta: queries salvas (leitura aberta; escrita exige query.save,
          checada na página) e agendamentos (o backend autoriza query.save —
          o engineer que gerencia as queries alcança os agendamentos delas). */}
      <Route path="queries" element={<QueriesPage />} />
      {/* correlation-rules ship via @/ee/routes. */}
      <Route
        path="schedules"
        element={
          <RequirePermission perm="query.save" fallback={<Navigate to="/dashboard" replace />}>
            <SchedulesPage />
          </RequirePermission>
        }
      />
      {/* Histórico de um agendamento em rota própria (compartilhável). */}
      <Route
        path="schedules/:id"
        element={
          <RequirePermission perm="query.save" fallback={<Navigate to="/dashboard" replace />}>
            <SchedulesPage />
          </RequirePermission>
        }
      />

      {/* /users (legado) → /admin/users com RBAC granular. */}
      <Route path="users" element={<Navigate to="/admin/users" replace />} />
      <Route
        path="admin/users"
        element={
          <RequirePermission perm="user.manage" fallback={<Navigate to="/dashboard" replace />}>
            <AdminUsersPage />
          </RequirePermission>
        }
      />
      <Route
        path="config"
        element={
          <RoleGuard requiredRole="admin">
            <ConfigPage />
          </RoleGuard>
        }
      />
      <Route
        path="admin/ocsf"
        element={
          <RoleGuard requiredRole="admin">
            <OcsfGovernancePage />
          </RoleGuard>
        }
      />

      {/* Conta do próprio usuário (qualquer user autenticado) — self-service */}
      <Route path="settings/account" element={<AccountSettingsPage />} />

      {/* Personal Access Tokens (qualquer user autenticado) */}
      <Route path="settings/tokens" element={<TokensPage />} />

      {/* Service Accounts (admin only via user.manage) */}
      <Route
        path="admin/service-accounts"
        element={
          <RequirePermission perm="user.manage" fallback={<Navigate to="/dashboard" replace />}>
            <ServiceAccountsPage />
          </RequirePermission>
        }
      />

      {/* Enterprise edition screens — injected at build time via the
          `virtual:ee-routes` seam, inside the protected shell and BEFORE the
          catch-all so EE paths are not shadowed by the 404. Empty in Community. */}
      {eeRoutes}

      {/* 404 dentro do shell (mantém sidebar/header) — substitui o redirect mudo para "/". */}
      <Route path="*" element={<NotFoundPage />} />
    </Route>
  </Route>,
)

/**
 * `useTransitions: false` mantém o comportamento do React Router 6. Na 7 o
 * padrão embrulha TODA mudança de estado do roteador em
 * `React.startTransition`; como filtro, busca e página vivem na URL
 * (`useUrlState`), um input controlado pela URL deixava de atualizar no
 * próprio evento: o React devolvia o valor antigo ao DOM e só depois
 * aplicava o novo (o checkbox "Mostrar todos" dos mappings não ficava
 * marcado ao clicar e o E2E reprovava).
 */
export const routerProviderOptions = { useTransitions: false } as const

export default function App() {
  // Data router (createBrowserRouter + RouterProvider) em vez de
  // <BrowserRouter>: é o que habilita `useBlocker` — base de
  // `useUnsavedChangesGuard` (padrão 7 da revisão de UI/UX). Criado uma vez
  // por montagem (não no import do módulo: testes importam `RoleGuard`
  // daqui sem querer um roteador ligado ao `window.history`).
  const [router] = useState(() => createBrowserRouter(appRoutes))
  return (
    // Boundary global: último recurso para erros de render (inclusive nos providers/guards),
    // exibindo um fallback de página cheia acionável em vez de tela branca.
    <ErrorBoundary variant="page">
      <AuthProvider>
        <RouterProvider router={router} {...routerProviderOptions} />
      </AuthProvider>
    </ErrorBoundary>
  )
}
