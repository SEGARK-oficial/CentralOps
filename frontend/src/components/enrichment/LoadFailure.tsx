import type React from "react"
import { useLayoutEffect, useRef } from "react"
import { useTranslation } from "react-i18next"
import { Button } from "@/components/ui/Button/Button"
import { Notice } from "@/components/ui/Notice/Notice"

interface Props {
  title: string
  onRetry: () => void
  busy?: boolean
}

function nearestHeading(from: Element | null): HTMLElement | null {
  for (let scope = from; scope; scope = scope.parentElement) {
    const heading = scope.querySelector<HTMLElement>("h1, h2, h3")
    if (heading) return heading
  }
  return null
}

/** Falha de LEITURA, com nova tentativa. Zero é outra coisa. */
export const LoadFailure: React.FC<Props> = ({ title, onRetry, busy = false }) => {
  const { t } = useTranslation("enrichment")
  const ref = useRef<HTMLDivElement>(null)
  const retried = useRef(false)

  // Se a nova tentativa dá certo, o aviso some e leva o foco junto: ele vai para
  // o título do bloco, e não para o começo da página.
  useLayoutEffect(() => {
    const node = ref.current
    const scope = node?.parentElement ?? null
    return () => {
      const current = document.activeElement
      if (!retried.current || (current !== document.body && !node?.contains(current))) return
      const heading = nearestHeading(scope)
      if (!heading) return
      heading.tabIndex = -1
      heading.focus({ preventScroll: true })
    }
  }, [])

  return (
    <div ref={ref}>
      <Notice variant="warning" title={title} className="mt-2" data-testid="load-failure">
        <p>{t("loadFailure.body")}</p>
        <Button
          type="button"
          variant="outline"
          size="xs"
          className="mt-2"
          loading={busy}
          onClick={() => {
            retried.current = true
            onRetry()
          }}
        >
          {t("loadFailure.retry")}
        </Button>
      </Notice>
    </div>
  )
}

export default LoadFailure
