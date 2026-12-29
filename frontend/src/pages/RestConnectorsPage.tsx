/** RestConnectorsPage — /rest-connectors: conectores de API criados sem código. */
import type React from "react"
import { useCallback, useState } from "react"
import { Link } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { PlugZapIcon } from "lucide-react"
import { PageHeader } from "@/components/ui/PageHeader/PageHeader"
import { Button } from "@/components/ui/Button/Button"
import { Card } from "@/components/ui/Card/Card"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { LoadingSpinner } from "@/components/ui/LoadingSpinner/LoadingSpinner"
import { Notice } from "@/components/ui/Notice/Notice"
import { useAuth } from "@/contexts/AuthContext"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { canManageConnectors } from "@/components/sources/connectorModel"
import { deleteRestConnector, listRestConnectors } from "@/services/api"
import type { RestConnector } from "@/services/api"

export const RestConnectorsPage: React.FC = () => {
  const { t } = useTranslation("sources")
  const { user } = useAuth()
  const canManage = canManageConnectors(user)
  const fetcher = useCallback((signal: AbortSignal) => listRestConnectors({ signal }), [])
  const { data, error, isInitialLoading, refetch } = useAsyncResource(fetcher, [])
  const [removing, setRemoving] = useState<RestConnector | null>(null)
  const [busy, setBusy] = useState(false)
  const [failure, setFailure] = useState<string | null>(null)

  const remove = async () => {
    if (!removing) return
    setBusy(true)
    setFailure(null)
    try {
      await deleteRestConnector(removing.id)
      await refetch()
    } catch (e) {
      setFailure(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
      setRemoving(null)
    }
  }
  const create = canManage ? (
    <Button asChild>
      <Link to="/rest-connectors/new">
        {t("connectors.new")}
      </Link>
    </Button>
  ) : undefined

  return (
    <div className="flex flex-col gap-5">
      <PageHeader title={t("connectors.title")} description={t("connectors.description")} icon={<PlugZapIcon size={20} />} actions={create} />
      {!canManage && <Notice variant="info">{t("connectors.readOnly")}</Notice>}
      {failure && <Notice variant="danger" announce="action">{failure}</Notice>}
      {error ? (
        <ErrorState title={t("connectors.loadError")} message={error.message} onRetry={() => void refetch()} />
      ) : isInitialLoading || !data ? (
        <LoadingSpinner />
      ) : data.length === 0 ? (
        <EmptyState icon={<PlugZapIcon size={24} />} title={t("connectors.empty")} description={t("connectors.emptyHint")} action={create} />
      ) : (
        <ul className="flex flex-col gap-3">
          {data.map((c) => (
            <li key={c.id}>
              <Card padding="md" className="flex flex-wrap items-center gap-3">
                <div className="min-w-48 flex-1">
                  <h2 className="text-sm font-semibold text-text">{c.display_name}</h2>
                  <p className="text-sm text-text-secondary">
                    {t("connectors.streams", { count: c.spec.streams.length })} · {t("connectors.integrations", { count: c.integrations })}
                  </p>
                </div>
                <Button asChild variant="outline" size="sm">
                  <Link to={`/rest-connectors/${c.id}`} aria-label={t("connectors.openOf", { name: c.display_name })}>
                    {canManage ? t("connectors.edit") : t("connectors.view")}
                  </Link>
                </Button>
                {canManage && (
                  <Button variant="ghost" size="sm" aria-label={t("connectors.removeOf", { name: c.display_name })} onClick={() => setRemoving(c)}>
                    {t("connectors.remove")}
                  </Button>
                )}
              </Card>
            </li>
          ))}
        </ul>
      )}
      <ConfirmDialog
        open={removing !== null}
        title={t("connectors.removeTitle", { name: removing?.display_name ?? "" })}
        description={t("connectors.removeText")}
        confirmLabel={t("connectors.remove")}
        loading={busy}
        onConfirm={remove}
        onClose={() => setRemoving(null)}
      />
    </div>
  )
}

export default RestConnectorsPage
