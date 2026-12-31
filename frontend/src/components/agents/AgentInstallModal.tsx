/**
 * Passo a passo de instalação, com o código de registro.
 *
 * O código só existe aqui: a API não o devolve de novo. Por isso ele fica no
 * estado deste componente, nunca na URL, e nada que recarregue por trás (lista,
 * detalhe, consulta do agente) pode desmontar ou trocar o que está na tela.
 */
import type React from "react"
import { useEffect, useState } from "react"
import { useTranslation } from "react-i18next"
import { CheckCircle2Icon, ExternalLinkIcon } from "lucide-react"
import * as api from "@/services/api"
import type { Agent, AgentEnrollCode } from "@/services/api"
import { Button } from "@/components/ui/Button/Button"
import { Modal } from "@/components/ui/Modal/Modal"
import { Notice } from "@/components/ui/Notice/Notice"
import { Select } from "@/components/ui/Select/Select"
import { useAsyncResource } from "@/hooks/useAsyncResource"
import { formatDateTime, parseApiDate } from "@/lib/intl"
import { CopyCommand } from "./CopyCommand"

const RELEASES_URL = "https://github.com/SEGARK-oficial/centralops-agent/releases/latest"
const POLL_MS = 5000
/** O agente só fala HTTPS, mesmo que este console tenha sido aberto por http. */
const CONSOLE_URL = window.location.origin.replace(/^http:/, "https:")

const DISTROS = ["debian", "rhel"] as const
const ARCHS = ["amd64", "arm64"] as const
type Distro = (typeof DISTROS)[number]
type Arch = (typeof ARCHS)[number]

const PACKAGE: Record<Distro, { tool: string; ext: string }> = {
  debian: { tool: "apt", ext: "deb" },
  rhel: { tool: "dnf", ext: "rpm" },
}

/** O agente como estava ao gerar o código, e o código. */
export interface InstallSession extends AgentEnrollCode {
  agent: Agent
}

interface AgentInstallModalProps {
  session: InstallSession | null
  onClose: () => void
}

export const AgentInstallModal: React.FC<AgentInstallModalProps> = ({ session, onClose }) => {
  const { t } = useTranslation("agents")
  return (
    <Modal
      open={session !== null}
      onClose={onClose}
      title={session ? t("install.title", { name: session.agent.name }) : undefined}
      size="lg"
      closeOnOverlayClick={false}
    >
      {session && <InstallGuide key={session.enroll_code} session={session} onClose={onClose} />}
    </Modal>
  )
}

/** Minutos que faltam, sempre para cima; 0 = venceu. */
function useMinutesLeft(expiresAt: string): number {
  const read = () => Math.max(0, Math.ceil(((parseApiDate(expiresAt)?.getTime() ?? 0) - Date.now()) / 60000))
  const [minutes, setMinutes] = useState(read)
  useEffect(() => {
    setMinutes(read())
    const id = window.setInterval(() => setMinutes(read()), 1000)
    return () => window.clearInterval(id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [expiresAt])
  return minutes
}

type Progress = "waiting" | "registered" | "online"

const InstallGuide: React.FC<{ session: InstallSession; onClose: () => void }> = ({ session, onClose }) => {
  const { t } = useTranslation("agents")
  const [enroll, setEnroll] = useState<AgentEnrollCode>(session)
  const [distro, setDistro] = useState<Distro>("debian")
  const [arch, setArch] = useState<Arch>("amd64")
  const [renewing, setRenewing] = useState(false)
  const [renewError, setRenewError] = useState<string | null>(null)
  const [renewed, setRenewed] = useState(false)
  const [online, setOnline] = useState(false)

  const { data: current, error: pollError } = useAsyncResource((signal) => api.getAgent(session.agent.id, { signal }), [session.agent.id], {
    pollIntervalMs: POLL_MS,
    enabled: !online,
  })

  // Numa reinstalação o agente antigo pode estar no ar: só conta quem usou ESTE código.
  const before = session.agent
  const usedCode = current != null && current.enrolled_at !== null && current.enrolled_at !== before.enrolled_at
  const isOnline = current?.state === "online" && (usedCode || before.state !== "online")
  useEffect(() => {
    if (isOnline) setOnline(true)
  }, [isOnline])
  const progress: Progress = online || isOnline ? "online" : usedCode ? "registered" : "waiting"

  const minutesLeft = useMinutesLeft(enroll.enroll_expires_at)
  const expired = minutesLeft === 0 && progress === "waiting"

  const renew = async () => {
    setRenewing(true)
    setRenewError(null)
    setRenewed(false)
    try {
      setEnroll(await api.createAgentEnrollCode(session.agent.id))
      setRenewed(true)
    } catch (e) {
      setRenewError(e instanceof Error ? e.message : t("enroll.renewError"))
    } finally {
      setRenewing(false)
    }
  }

  const { tool, ext } = PACKAGE[distro]
  const file = `centralops-agent_*_linux_${arch}.${ext}`

  return (
    <div className="space-y-5" data-testid="agent-install">
      {before.state !== "pending" && <p className="text-sm text-text-secondary">{t(before.state === "revoked" ? "install.reactivateIntro" : "install.reinstallIntro")}</p>}

      <div className="grid gap-3 sm:grid-cols-2">
        <Select
          label={t("install.distro")}
          options={DISTROS.map((d) => ({ value: d, label: t(`install.distros.${d}`) }))}
          value={distro}
          onChange={(v) => setDistro(v as Distro)}
          data-testid="install-distro"
        />
        <Select
          label={t("install.arch")}
          options={ARCHS.map((a) => ({ value: a, label: t(`install.archs.${a}`) }))}
          value={arch}
          onChange={(v) => setArch(v as Arch)}
          helperText={t("install.archHelp")}
          data-testid="install-arch"
        />
      </div>

      <ol className="space-y-5">
        <Step n={1} title={t("install.steps.download")}>
          <p>{t("install.downloadHelp")}</p>
          <p className="break-all font-mono text-xs text-text">{t("install.fileName", { arch, ext })}</p>
          <Button asChild size="sm" variant="outline" rightIcon={<ExternalLinkIcon size={14} />}>
            <a href={RELEASES_URL} target="_blank" rel="noopener noreferrer">
              {t("install.openDownloads")}
              <span className="sr-only"> {t("install.newTab")}</span>
            </a>
          </Button>
        </Step>

        <Step n={2} title={t("install.steps.install")}>
          <p>{t("install.installHelp")}</p>
          <CopyCommand command={`sudo ${tool} install ./${file}`} copyLabel={t("copy.installCommand")} data-testid="cmd-install" />
        </Step>

        <Step n={3} title={t("install.steps.enroll")}>
          {expired ? (
            <Notice
              variant="warning"
              title={t("enroll.expiredTitle")}
              action={
                <Button size="sm" variant="outline" loading={renewing} onClick={() => void renew()}>
                  {t("enroll.renew")}
                </Button>
              }
            >
              {t("enroll.expiredBody")}
            </Notice>
          ) : (
            <>
              <CopyCommand
                command={`sudo centralops-agent enroll --url ${CONSOLE_URL} --code ${enroll.enroll_code}`}
                copyLabel={t("copy.enrollCommand")}
                data-testid="cmd-enroll"
              />
              {progress === "waiting" && (
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p data-testid="enroll-deadline">
                    <strong className="font-medium text-text">
                      {t("enroll.validUntil", { time: formatDateTime(enroll.enroll_expires_at, { timeStyle: "short" }), count: minutesLeft })}
                    </strong>{" "}
                    {t("enroll.shownOnce")}
                  </p>
                  <Button size="xs" variant="outline" loading={renewing} onClick={() => void renew()}>
                    {t("enroll.renew")}
                  </Button>
                </div>
              )}
              <p>{t("install.urlHelp")}</p>
            </>
          )}
          <p role="status" className="sr-only">
            {renewed ? t("enroll.renewed") : ""}
          </p>
          {renewError && (
            <Notice variant="danger" title={t("enroll.renewError")} announce="action">
              {renewError}
            </Notice>
          )}
        </Step>

        <Step n={4} title={t("install.steps.start")}>
          <CopyCommand command="sudo systemctl enable --now centralops-agent" copyLabel={t("copy.startCommand")} data-testid="cmd-start" />
        </Step>

        <Step n={5} title={t("install.steps.point")}>
          <p>{t("install.pointHelp")}</p>
        </Step>
      </ol>

      <div className="sticky -bottom-5 -mx-5 -mb-5 flex flex-wrap items-center justify-between gap-3 rounded-b-lg border-t border-border bg-surface px-5 py-3">
        <InstallProgress progress={progress} hostname={current?.hostname ?? null} pollFailed={pollError !== null} />
        <Button variant={progress === "online" ? "primary" : "outline"} onClick={onClose}>
          {progress === "online" ? t("install.done") : t("common:actions.close")}
        </Button>
      </div>
    </div>
  )
}

const Step: React.FC<{ n: number; title: string; children: React.ReactNode }> = ({ n, title, children }) => (
  <li className="grid grid-cols-[1.5rem_minmax(0,1fr)] gap-x-3">
    <span aria-hidden="true" className="flex h-6 w-6 items-center justify-center rounded-full border border-border-strong text-xs font-medium tabular-nums text-text">
      {n}
    </span>
    <div className="min-w-0 space-y-2 text-sm text-text-secondary">
      <h3 className="pt-0.5 font-medium text-text">{title}</h3>
      {children}
    </div>
  </li>
)

const InstallProgress: React.FC<{ progress: Progress; hostname: string | null; pollFailed: boolean }> = ({ progress, hostname, pollFailed }) => {
  const { t } = useTranslation("agents")
  const text =
    progress === "online"
      ? hostname
        ? t("install.progress.onlineHost", { hostname })
        : t("install.progress.online")
      : pollFailed
        ? t("install.progress.pollFailed")
        : t(`install.progress.${progress}`)
  return (
    <p role="status" className="flex min-w-0 flex-1 items-center gap-2 text-sm text-text" data-testid="install-progress" data-progress={progress}>
      {progress === "online" ? (
        <CheckCircle2Icon size={18} aria-hidden="true" className="shrink-0 text-success-600" />
      ) : (
        <span aria-hidden="true" className="h-2 w-2 shrink-0 animate-pulse rounded-full bg-text-tertiary" />
      )}
      <span className="min-w-0 break-words">{text}</span>
    </p>
  )
}
