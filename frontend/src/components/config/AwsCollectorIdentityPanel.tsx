/**
 * AwsCollectorIdentityPanel — aba "Identidade AWS" da Configuração.
 *
 * A identidade AWS PRÓPRIA do CentralOps: o principal em que a trust policy de
 * cada cliente confia e com que o coletor chama `sts:AssumeRole` (modo papel +
 * External ID, inclusive as contas filhas do modo AWS Organization). Uma por
 * deploy; só o admin de plataforma vê.
 *
 * Ordem da tela pela tarefa: primeiro a situação e o ARN que vai para os
 * clientes (é o que se copia), depois a troca da chave, depois o roteiro de
 * criação do usuário IAM e, por fim, a remoção. Nada é salvo sem a STS
 * confirmar a credencial, e trocar o principal com clientes já configurados
 * pede confirmação explícita mostrando o antes, o depois e quantas integrações
 * param.
 */
import type React from "react"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { CheckIcon, CopyIcon, RefreshCwIcon, Trash2Icon } from "lucide-react"
import { useTranslation } from "react-i18next"
import { Badge } from "@/components/ui/Badge/Badge"
import { Button } from "@/components/ui/Button/Button"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { ErrorState } from "@/components/ui/ErrorState"
import { Input } from "@/components/ui/Input/Input"
import { Notice } from "@/components/ui/Notice/Notice"
import { type PrincipalChange, useAwsCollectorIdentity } from "@/hooks/useAwsCollectorIdentity"
import type {
  AwsCollectorIdentity,
  AwsCollectorIdentityTestResult,
  AwsIdentityField,
  UpdateAwsCollectorIdentityRequest,
} from "@/types"

// Mesmas regras do backend (collectors/auth/aws_identity.py): o erro aparece no
// campo antes da ida à rede, e o backend continua sendo quem decide.
const ACCESS_KEY_RE = /^AKIA[A-Z0-9]{16}$/
const TEMP_KEY_RE = /^ASIA[A-Z0-9]{16}$/
const SECRET_RE = /^[A-Za-z0-9/+=]{40}$/
const PRINCIPAL_RE = /^arn:aws(?:-[a-z]+)*:iam::\d{12}:(?:user|role)\/[\w+=,.@/-]{1,512}$/

const IAM_USER = "centralops-collector"
const POLICY_FILE = "centralops-assume-role.json"

type Status = "verified" | "failed" | "unverified" | "environment" | "missing"
type Errors = Partial<Record<AwsIdentityField, string>>

const STATUS_VARIANT: Record<Status, "success" | "danger" | "warning" | "default"> = {
  verified: "success",
  failed: "danger",
  unverified: "warning",
  environment: "default",
  missing: "warning",
}

function statusOf(identity: AwsCollectorIdentity | null): Status {
  if (!identity) return "missing"
  if (identity.source === "database") {
    if (identity.last_check_ok === true) return "verified"
    if (identity.last_check_ok === false) return "failed"
    return "unverified"
  }
  return identity.source === "environment" ? "environment" : "missing"
}

function maskKey(value: string): string {
  return value.length >= 8 ? `${value.slice(0, 4)}…${value.slice(-4)}` : value
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const { t } = useTranslation("config")
  const [copied, setCopied] = useState(false)
  useEffect(() => {
    if (!copied) return
    const timer = setTimeout(() => setCopied(false), 1500)
    return () => clearTimeout(timer)
  }, [copied])
  return (
    <Button
      type="button"
      variant="outline"
      size="xs"
      aria-label={label}
      leftIcon={copied ? <CheckIcon size={12} /> : <CopyIcon size={12} />}
      onClick={() => {
        void navigator.clipboard
          ?.writeText(text)
          .then(() => setCopied(true))
          .catch(() => {
            /* clipboard indisponível (http, iframe): o texto segue selecionável */
          })
      }}
    >
      {copied ? t("awsIdentity.copied") : t("awsIdentity.copy")}
    </Button>
  )
}

function CodeBlock({ text, label, testId }: { text: string; label: string; testId?: string }) {
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-text-secondary">{label}</span>
        <CopyButton text={text} label={label} />
      </div>
      <pre
        className="overflow-x-auto rounded-lg border border-border bg-bg-subtle p-3 font-mono text-xs text-text"
        data-testid={testId}
      >
        {text}
      </pre>
    </div>
  )
}

export const AwsCollectorIdentityPanel: React.FC = () => {
  const { t } = useTranslation("config")
  const { identity, loading, loadError, saving, testing, removing, refetch, save, test, remove } =
    useAwsCollectorIdentity()

  const [accessKeyId, setAccessKeyId] = useState("")
  const [secret, setSecret] = useState("")
  const [override, setOverride] = useState("")
  const [errors, setErrors] = useState<Errors>({})
  const [formMessage, setFormMessage] = useState<{ type: "success" | "danger"; text: string } | null>(null)
  const [typedTest, setTypedTest] = useState<AwsCollectorIdentityTestResult | null>(null)
  const [inUseTest, setInUseTest] = useState<AwsCollectorIdentityTestResult | null>(null)
  const [pendingChange, setPendingChange] = useState<PrincipalChange | null>(null)
  const [pendingPayload, setPendingPayload] = useState<UpdateAwsCollectorIdentityRequest | null>(null)
  const [removeOpen, setRemoveOpen] = useState(false)
  const [removeError, setRemoveError] = useState<string | null>(null)

  const keyRef = useRef<HTMLInputElement>(null)
  const secretRef = useRef<HTMLInputElement>(null)
  const overrideRef = useRef<HTMLInputElement>(null)
  const refs: Record<AwsIdentityField, React.RefObject<HTMLInputElement | null>> = {
    access_key_id: keyRef,
    secret_access_key: secretRef,
    principal_arn_override: overrideRef,
  }

  const savedOverride = identity?.principal_arn_override ?? ""
  useEffect(() => {
    setOverride(savedOverride)
  }, [savedOverride])

  const status = statusOf(identity)
  const persisted = identity?.is_persisted ?? false
  const hasTyped = accessKeyId.trim() !== "" || secret.trim() !== ""
  const dirty = hasTyped || override.trim() !== savedOverride
  const busy = loading || saving || testing || removing

  const envLabel = identity?.environment_source
    ? t(`awsIdentity.envSource.${identity.environment_source}`)
    : null

  const policyJson = useMemo(
    () => (identity ? JSON.stringify(identity.assume_role_policy, null, 2) : ""),
    [identity],
  )
  const cliCommands = useMemo(
    () =>
      [
        `aws iam create-user --user-name ${IAM_USER}`,
        `aws iam put-user-policy --user-name ${IAM_USER} \\`,
        "  --policy-name CentralOpsAssumeReadOnly \\",
        `  --policy-document file://${POLICY_FILE}`,
        `aws iam create-access-key --user-name ${IAM_USER}`,
      ].join("\n"),
    [],
  )

  const focusField = useCallback((field: AwsIdentityField) => {
    refs[field].current?.focus()
    // refs é estável (useRef); a lista existe só para indexar.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  /** Valida o que foi digitado, para salvar ou para testar. Campo vazio vale
   *  "manter o salvo"; sem identidade salva, ou com uma chave nova, a
   *  credencial precisa vir completa (a secret antiga nunca serve à chave nova). */
  const validate = (): Errors => {
    const next: Errors = {}
    const key = accessKeyId.trim()
    const sec = secret.trim()
    if (key) {
      if (TEMP_KEY_RE.test(key)) next.access_key_id = t("awsIdentity.errors.temporaryKey")
      else if (!ACCESS_KEY_RE.test(key)) next.access_key_id = t("awsIdentity.errors.accessKeyFormat")
    } else if (!persisted) {
      next.access_key_id = t("awsIdentity.errors.accessKeyRequired")
    }
    const keyChanged = key !== "" && maskKey(key) !== identity?.access_key_id_masked
    if (sec) {
      if (!SECRET_RE.test(sec)) next.secret_access_key = t("awsIdentity.errors.secretFormat")
    } else if (!persisted || keyChanged) {
      next.secret_access_key = t("awsIdentity.errors.secretRequired")
    }
    const ov = override.trim()
    if (ov && !PRINCIPAL_RE.test(ov)) next.principal_arn_override = t("awsIdentity.errors.principalFormat")
    return next
  }

  const showErrors = (next: Errors): boolean => {
    setErrors(next)
    const first = (Object.keys(refs) as AwsIdentityField[]).find((f) => next[f])
    if (first) {
      focusField(first)
      return false
    }
    return true
  }

  const buildPayload = (): UpdateAwsCollectorIdentityRequest => {
    const body: UpdateAwsCollectorIdentityRequest = {}
    if (accessKeyId.trim()) body.access_key_id = accessKeyId.trim()
    if (secret.trim()) body.secret_access_key = secret.trim()
    if (override.trim() !== savedOverride) body.principal_arn_override = override.trim()
    return body
  }

  const submit = async (body: UpdateAwsCollectorIdentityRequest) => {
    setFormMessage(null)
    const outcome = await save(body)
    if (outcome.ok) {
      setAccessKeyId("")
      setSecret("")
      setErrors({})
      setTypedTest(null)
      setInUseTest(null)
      setFormMessage({ type: "success", text: t("awsIdentity.saved") })
      return
    }
    if ("confirm" in outcome) {
      setPendingPayload(body)
      setPendingChange(outcome.confirm)
      return
    }
    if (outcome.field) {
      showErrors({ [outcome.field]: outcome.message })
    } else {
      setFormMessage({ type: "danger", text: outcome.message })
    }
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setTypedTest(null)
    if (!showErrors(validate())) return
    await submit(buildPayload())
  }

  const handleTestTyped = async () => {
    setFormMessage(null)
    setTypedTest(null)
    if (!showErrors(validate())) return
    const result = await test({
      access_key_id: accessKeyId.trim() || undefined,
      secret_access_key: secret.trim() || undefined,
    })
    setTypedTest(result)
    if (!result.ok && result.field) showErrors({ [result.field]: result.detail })
  }

  const confirmPrincipalChange = async () => {
    const body = pendingPayload
    setPendingChange(null)
    setPendingPayload(null)
    if (body) await submit({ ...body, confirm_principal_change: true })
  }

  const handleRemove = async () => {
    const err = await remove()
    setRemoveError(err)
    setRemoveOpen(false)
    if (!err) {
      setInUseTest(null)
      setFormMessage({ type: "success", text: t("awsIdentity.removed") })
    }
  }

  if (loadError && !identity) {
    return (
      <ErrorState title={t("awsIdentity.loadError")} message={loadError} onRetry={() => void refetch()} />
    )
  }

  const clearError = (field: AwsIdentityField) =>
    setErrors((prev) => (prev[field] ? { ...prev, [field]: undefined } : prev))

  return (
    <div className="space-y-8" data-testid="aws-identity-panel">
      {/* ── Situação: o que está em uso e o ARN que vai para os clientes ── */}
      <section aria-labelledby="aws-identity-status-title" className="space-y-4">
        <h3 id="aws-identity-status-title" className="text-sm font-semibold text-text">
          {t("awsIdentity.status.title")}
        </h3>
        <dl className="grid gap-4 sm:grid-cols-3">
          <div>
            <dt className="text-xs font-semibold uppercase tracking-wider text-text-tertiary">
              {t("awsIdentity.status.state")}
            </dt>
            <dd className="mt-1">
              <Badge variant={STATUS_VARIANT[status]} data-testid="aws-identity-status">
                {loading && !identity ? t("awsIdentity.status.loading") : t(`awsIdentity.status.${status}`)}
              </Badge>
            </dd>
          </div>
          <div>
            <dt className="text-xs font-semibold uppercase tracking-wider text-text-tertiary">
              {t("awsIdentity.status.source")}
            </dt>
            <dd className="mt-1 text-sm text-text" data-testid="aws-identity-source">
              {identity?.source === "database"
                ? t("awsIdentity.status.sourceDatabase", { key: identity.access_key_id_masked ?? "" })
                : identity?.source === "environment"
                  ? t("awsIdentity.status.sourceEnvironment", { source: envLabel })
                  : t("awsIdentity.status.sourceNone")}
            </dd>
          </div>
          <div>
            <dt className="text-xs font-semibold uppercase tracking-wider text-text-tertiary">
              {t("awsIdentity.status.lastCheck")}
            </dt>
            <dd className="mt-1 text-sm text-text">
              <DateTime value={identity?.last_check_at} relative fallback={t("awsIdentity.status.never")} />
            </dd>
          </div>
        </dl>

        {identity?.trust_principal_arn ? (
          <div className="space-y-1">
            <div className="text-xs font-medium text-text-secondary">{t("awsIdentity.principal.label")}</div>
            <div className="flex items-center gap-2">
              <code
                className="min-w-0 flex-1 break-all rounded bg-surface-tertiary px-2 py-1 font-mono text-xs text-text"
                data-testid="aws-identity-principal"
              >
                {identity.trust_principal_arn}
              </code>
              <CopyButton text={identity.trust_principal_arn} label={t("awsIdentity.principal.copyLabel")} />
            </div>
            <p className="text-xs text-text-tertiary">
              {identity.role_mode_integrations > 0
                ? t("awsIdentity.principal.helpWithIntegrations", { count: identity.role_mode_integrations })
                : t("awsIdentity.principal.help")}
            </p>
          </div>
        ) : (
          identity && (
            <Notice variant="warning" title={t("awsIdentity.principal.missingTitle")}>
              {t("awsIdentity.principal.missing")}
              {identity.trust_principal_error && (
                <span className="mt-1 block text-xs text-text-secondary">{identity.trust_principal_error}</span>
              )}
            </Notice>
          )
        )}

        {status === "failed" && identity?.last_check_detail && !inUseTest && (
          <Notice variant="danger" title={t("awsIdentity.status.failedTitle")}>
            {identity.last_check_detail}
          </Notice>
        )}

        <div className="flex flex-wrap items-center gap-3">
          <Button
            type="button"
            variant="outline"
            size="sm"
            leftIcon={<RefreshCwIcon size={14} />}
            loading={testing && !hasTyped}
            disabled={busy}
            onClick={async () => setInUseTest(await test())}
          >
            {t("awsIdentity.testInUse")}
          </Button>
          <div role="status" aria-live="polite" className="text-xs" data-testid="aws-identity-inuse-result">
            {inUseTest &&
              (inUseTest.ok ? (
                <span className="text-success-700">
                  {t("awsIdentity.testOk", { arn: inUseTest.arn ?? "", account: inUseTest.account_id ?? "—" })}
                </span>
              ) : (
                <span className="text-danger-700">{inUseTest.detail}</span>
              ))}
          </div>
        </div>
      </section>

      {/* ── Chave do usuário IAM ── */}
      <section aria-labelledby="aws-identity-form-title" className="space-y-4 border-t border-border pt-6">
        <div>
          <h3 id="aws-identity-form-title" className="text-sm font-semibold text-text">
            {persisted ? t("awsIdentity.form.titleReplace") : t("awsIdentity.form.titleNew")}
          </h3>
          <p className="mt-1 text-xs text-text-secondary">{t("awsIdentity.form.intro")}</p>
        </div>

        {formMessage && (
          <Notice variant={formMessage.type} live={formMessage.type === "danger" ? "assertive" : undefined}>
            {formMessage.text}
          </Notice>
        )}

        <form onSubmit={handleSubmit} noValidate className="space-y-4" data-testid="aws-identity-form">
          <div className="grid gap-4 md:grid-cols-2">
            <Input
              ref={keyRef}
              id="aws-identity-access-key"
              name="access_key_id"
              label={t("awsIdentity.form.accessKeyId")}
              required={!persisted}
              autoComplete="off"
              spellCheck={false}
              className="font-mono"
              placeholder={
                persisted && identity?.access_key_id_masked
                  ? t("awsIdentity.form.keepCurrent", { key: identity.access_key_id_masked })
                  : "AKIA…"
              }
              helperText={t("awsIdentity.form.accessKeyIdHelp")}
              error={errors.access_key_id}
              value={accessKeyId}
              disabled={busy}
              onChange={(e) => {
                setAccessKeyId(e.target.value)
                clearError("access_key_id")
              }}
            />
            <Input
              ref={secretRef}
              id="aws-identity-secret"
              name="secret_access_key"
              type="password"
              label={t("awsIdentity.form.secret")}
              required={!persisted}
              autoComplete="new-password"
              spellCheck={false}
              className="font-mono"
              placeholder={persisted && identity?.secret_configured ? t("awsIdentity.form.secretSaved") : ""}
              helperText={persisted ? t("awsIdentity.form.secretHelpSaved") : t("awsIdentity.form.secretHelp")}
              error={errors.secret_access_key}
              value={secret}
              disabled={busy}
              onChange={(e) => {
                setSecret(e.target.value)
                clearError("secret_access_key")
              }}
            />
          </div>

          <details className="rounded-lg border border-border p-3" open={Boolean(savedOverride) || undefined}>
            <summary className="cursor-pointer text-sm text-text-secondary">
              {t("awsIdentity.form.advanced")}
            </summary>
            <div className="mt-3">
              <Input
                ref={overrideRef}
                id="aws-identity-override"
                name="principal_arn_override"
                label={t("awsIdentity.form.override")}
                autoComplete="off"
                spellCheck={false}
                className="font-mono"
                placeholder="arn:aws:iam::<conta>:role/caminho/Nome"
                helperText={t("awsIdentity.form.overrideHelp")}
                error={errors.principal_arn_override}
                value={override}
                disabled={busy}
                onChange={(e) => {
                  setOverride(e.target.value)
                  clearError("principal_arn_override")
                }}
              />
            </div>
          </details>

          <div role="status" aria-live="polite" data-testid="aws-identity-test-result">
            {typedTest &&
              (typedTest.ok ? (
                <Notice variant="success">
                  {t("awsIdentity.testOk", { arn: typedTest.arn ?? "", account: typedTest.account_id ?? "—" })}
                </Notice>
              ) : (
                !typedTest.field && <Notice variant="danger">{typedTest.detail}</Notice>
              ))}
          </div>

          <div className="flex flex-wrap justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              loading={testing && hasTyped}
              disabled={busy || !hasTyped}
              onClick={() => void handleTestTyped()}
            >
              {t("awsIdentity.form.testTyped")}
            </Button>
            <Button type="submit" loading={saving} disabled={busy || !dirty}>
              {t("awsIdentity.form.save")}
            </Button>
          </div>
        </form>
      </section>

      {/* ── Como criar o usuário IAM ── */}
      <section aria-labelledby="aws-identity-guide-title" className="space-y-3 border-t border-border pt-6">
        <details open={!persisted || undefined} className="space-y-3">
          <summary className="cursor-pointer">
            <h3 id="aws-identity-guide-title" className="inline text-sm font-semibold text-text">
              {t("awsIdentity.guide.title")}
            </h3>
          </summary>
          <div className="mt-3 space-y-4">
            <Notice variant="info">{t("awsIdentity.guide.preferInstanceRole")}</Notice>
            <ol className="list-decimal space-y-2 pl-5 text-sm text-text">
              <li>{t("awsIdentity.guide.step1", { user: IAM_USER })}</li>
              <li>{t("awsIdentity.guide.step2")}</li>
              <li>{t("awsIdentity.guide.step3")}</li>
              <li>{t("awsIdentity.guide.step4")}</li>
            </ol>
            {policyJson && (
              <CodeBlock
                text={policyJson}
                label={t("awsIdentity.guide.policyLabel", { file: POLICY_FILE })}
                testId="aws-identity-policy"
              />
            )}
            <p className="text-xs text-text-tertiary">{t("awsIdentity.guide.policyHelp")}</p>
            <CodeBlock text={cliCommands} label={t("awsIdentity.guide.cliLabel")} />
          </div>
        </details>
      </section>

      {/* ── Remover ── */}
      {persisted && (
        <section aria-labelledby="aws-identity-remove-title" className="space-y-3 border-t border-border pt-6">
          <h3 id="aws-identity-remove-title" className="text-sm font-semibold text-text">
            {t("awsIdentity.remove.title")}
          </h3>
          <p className="text-xs text-text-secondary">{t("awsIdentity.remove.description")}</p>
          {removeError && (
            <Notice variant="danger" live="assertive">
              {removeError}
            </Notice>
          )}
          <Button
            type="button"
            variant="danger"
            size="sm"
            leftIcon={<Trash2Icon size={14} />}
            disabled={busy}
            onClick={() => setRemoveOpen(true)}
          >
            {t("awsIdentity.remove.action")}
          </Button>
        </section>
      )}

      <ConfirmDialog
        open={pendingChange !== null}
        title={t("awsIdentity.confirmChange.title")}
        description={
          pendingChange && (
            <div className="space-y-2 text-sm">
              <p>{t("awsIdentity.confirmChange.body", { count: pendingChange.affected })}</p>
              <dl className="space-y-1 text-xs">
                <dt className="font-semibold">{t("awsIdentity.confirmChange.current")}</dt>
                <dd className="break-all font-mono">{pendingChange.current}</dd>
                <dt className="font-semibold">{t("awsIdentity.confirmChange.next")}</dt>
                <dd className="break-all font-mono">{pendingChange.next}</dd>
              </dl>
            </div>
          )
        }
        confirmLabel={t("awsIdentity.confirmChange.confirm")}
        loading={saving}
        data-testid="aws-identity-confirm-change"
        onConfirm={confirmPrincipalChange}
        onClose={() => {
          setPendingChange(null)
          setPendingPayload(null)
        }}
      />

      <ConfirmDialog
        open={removeOpen}
        title={t("awsIdentity.remove.confirmTitle")}
        description={
          <div className="space-y-2 text-sm">
            <p>
              {envLabel
                ? t("awsIdentity.remove.confirmWithEnv", { source: envLabel })
                : t("awsIdentity.remove.confirmWithoutEnv")}
            </p>
            {identity && identity.role_mode_integrations > 0 && (
              <p>{t("awsIdentity.remove.affected", { count: identity.role_mode_integrations })}</p>
            )}
            <p>{t("awsIdentity.remove.deactivateKey")}</p>
          </div>
        }
        confirmLabel={t("awsIdentity.remove.action")}
        loading={removing}
        data-testid="aws-identity-confirm-remove"
        onConfirm={handleRemove}
        onClose={() => setRemoveOpen(false)}
      />
    </div>
  )
}

export default AwsCollectorIdentityPanel
