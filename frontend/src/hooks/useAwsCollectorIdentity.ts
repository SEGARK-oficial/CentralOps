import { useCallback, useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import * as api from "@/services/api"
import type {
  AwsCollectorIdentity,
  AwsCollectorIdentityTestRequest,
  AwsCollectorIdentityTestResult,
  AwsIdentityField,
  UpdateAwsCollectorIdentityRequest,
} from "@/types"

/** Troca de principal que o backend devolveu como 409: quem confia hoje, quem
 *  passa a ser confiado e quantas integrações em modo papel param. */
export interface PrincipalChange {
  current: string
  next: string
  affected: number
}

export type SaveOutcome =
  | { ok: true }
  | { ok: false; field: AwsIdentityField | null; message: string }
  | { ok: false; confirm: PrincipalChange }

const FIELDS: AwsIdentityField[] = ["access_key_id", "secret_access_key", "principal_arn_override"]

function asField(value: unknown): AwsIdentityField | null {
  return FIELDS.includes(value as AwsIdentityField) ? (value as AwsIdentityField) : null
}

export function useAwsCollectorIdentity() {
  const { t } = useTranslation("config")
  const [identity, setIdentity] = useState<AwsCollectorIdentity | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [removing, setRemoving] = useState(false)

  const refetch = useCallback(async () => {
    try {
      setLoading(true)
      setLoadError(null)
      setIdentity(await api.getAwsCollectorIdentity())
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : t("awsIdentity.loadError"))
    } finally {
      setLoading(false)
    }
  }, [t])

  useEffect(() => {
    void refetch()
  }, [refetch])

  const save = useCallback(
    async (data: UpdateAwsCollectorIdentityRequest): Promise<SaveOutcome> => {
      try {
        setSaving(true)
        setIdentity(await api.saveAwsCollectorIdentity(data))
        return { ok: true }
      } catch (err) {
        if (err instanceof api.ApiRequestError) {
          const d = err.details ?? {}
          if (err.code === "aws_identity.principal_change_requires_confirmation") {
            return {
              ok: false,
              confirm: {
                current: String(d.current ?? ""),
                next: String(d.new ?? ""),
                affected: Number(d.affected ?? 0),
              },
            }
          }
          return { ok: false, field: asField(d.field), message: err.message }
        }
        return {
          ok: false,
          field: null,
          message: err instanceof Error ? err.message : t("awsIdentity.saveError"),
        }
      } finally {
        setSaving(false)
      }
    },
    [t],
  )

  /** Sem `data`: testa a identidade em uso e recarrega o estado (o backend grava
   *  o resultado). Com `data`: testa a credencial digitada, sem salvar. */
  const test = useCallback(
    async (data?: AwsCollectorIdentityTestRequest): Promise<AwsCollectorIdentityTestResult> => {
      try {
        setTesting(true)
        const result = await api.testAwsCollectorIdentity(data)
        if (!data) {
          try {
            setIdentity(await api.getAwsCollectorIdentity())
          } catch {
            /* o resultado do teste continua valendo; a recarga é melhor esforço */
          }
        }
        return result
      } catch (err) {
        return {
          ok: false,
          detail: err instanceof Error ? err.message : t("awsIdentity.testError"),
          arn: null,
          account_id: null,
          field: null,
          latency_ms: null,
        }
      } finally {
        setTesting(false)
      }
    },
    [t],
  )

  const remove = useCallback(async (): Promise<string | null> => {
    try {
      setRemoving(true)
      setIdentity(await api.deleteAwsCollectorIdentity())
      return null
    } catch (err) {
      return err instanceof Error ? err.message : t("awsIdentity.removeError")
    } finally {
      setRemoving(false)
    }
  }, [t])

  return { identity, loading, loadError, saving, testing, removing, refetch, save, test, remove }
}
