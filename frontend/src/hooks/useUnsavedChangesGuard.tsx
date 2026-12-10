/**
 * useUnsavedChangesGuard — protege trabalho não salvo (padrão 7 da revisão).
 *
 * Cobre as três saídas:
 *   1. Navegação interna (link, Voltar, `navigate()`): `useBlocker` do data
 *      router segura a navegação e abre um `ConfirmDialog`
 *      "Descartar alterações?" — [Continuar editando] [Descartar].
 *   2. Fechar/recarregar a aba: `beforeunload` (o navegador mostra o aviso
 *      nativo; o texto não é customizável).
 *   3. Descartes que NÃO são navegação (Cancelar de drawer, Esc, clique fora):
 *      `requestDiscard(fn)` abre o mesmo diálogo e só chama `fn` se o usuário
 *      confirmar (ou direto, se não houver alterações).
 *
 * Fora de um data router (ex.: testes de página com `<MemoryRouter>`) o item 1
 * vira no-op seguro — não lança; 2 e 3 continuam funcionando.
 *
 * Depois de salvar, chame `allowNextNavigation()` IMEDIATAMENTE antes do
 * `navigate()` do próprio fluxo (mesma tarefa, sem `await` no meio): o
 * `when` ainda pode estar `true` no render corrente.
 *
 * @example
 *   const guard = useUnsavedChangesGuard({ when: isDirty })
 *   const onCancel = () => guard.requestDiscard(() => navigate("/mappings"))
 *   const onSave = async () => { await save(); guard.allowNextNavigation(); navigate("/mappings") }
 *   return <>{form}{guard.dialog}</>
 */
import type React from "react"
import { useCallback, useContext, useEffect, useRef, useState } from "react"
import { UNSAFE_DataRouterContext, useBlocker, type BlockerFunction } from "react-router-dom"
import { useTranslation } from "react-i18next"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"

export interface UnsavedChangesGuardOptions {
  /** Há alterações não salvas? Enquanto `true`, a guarda está armada. */
  when: boolean
  /** Texto do diálogo (já traduzido). Padrão: "As alterações não salvas serão perdidas." */
  message?: string
  /**
   * O que conta como "sair": `"path"` (padrão) só bloqueia mudança de
   * caminho — trocar `?filtro=` com `useUrlState` não dispara a guarda;
   * `"location"` bloqueia também mudança de search/hash (ex.: editor aberto
   * por `?item=`, em que Voltar fecha o editor).
   */
  scope?: "path" | "location"
}

export interface UnsavedChangesGuard {
  /** Renderize em qualquer lugar da tela (diálogo + bloqueador). */
  dialog: React.ReactElement
  /** Pede confirmação antes de um descarte que não é navegação. */
  requestDiscard: (onDiscard: () => void) => void
  /** Libera a PRÓXIMA navegação (use logo depois de salvar). */
  allowNextNavigation: () => void
  /** `true` quando há um data router e a navegação interna está protegida. */
  blocksNavigation: boolean
}

interface DialogTexts {
  title: string
  description: string
  confirmLabel: string
  cancelLabel: string
}

function NavigationBlocker({
  shouldBlockRef,
  texts,
}: {
  shouldBlockRef: React.MutableRefObject<BlockerFunction>
  texts: DialogTexts
}) {
  // A função lê refs: o react-router a chama NO MOMENTO da navegação, então
  // ela vê `when`/bypass atuais mesmo sem re-render.
  const blocker = useBlocker(useCallback<BlockerFunction>((args) => shouldBlockRef.current(args), [shouldBlockRef]))
  return (
    <ConfirmDialog
      open={blocker.state === "blocked"}
      title={texts.title}
      description={texts.description}
      confirmLabel={texts.confirmLabel}
      cancelLabel={texts.cancelLabel}
      onConfirm={() => blocker.proceed?.()}
      onClose={() => blocker.reset?.()}
      data-testid="unsaved-changes-dialog"
    />
  )
}

export function useUnsavedChangesGuard({ when, message, scope = "path" }: UnsavedChangesGuardOptions): UnsavedChangesGuard {
  const { t } = useTranslation("ui")
  const inDataRouter = useContext(UNSAFE_DataRouterContext) != null
  const whenRef = useRef(when)
  whenRef.current = when
  const bypassRef = useRef(false)
  const [pendingDiscard, setPendingDiscard] = useState<(() => void) | null>(null)

  const shouldBlockRef = useRef<BlockerFunction>(() => false)
  shouldBlockRef.current = ({ currentLocation, nextLocation }) => {
    if (!whenRef.current) return false
    if (bypassRef.current) {
      bypassRef.current = false
      return false
    }
    if (currentLocation.pathname !== nextLocation.pathname) return true
    return scope === "location" && (currentLocation.search !== nextLocation.search || currentLocation.hash !== nextLocation.hash)
  }

  // Quando a guarda desarma (salvou/descartou), um bypass pendente não vaza
  // para uma edição futura.
  useEffect(() => {
    if (!when) bypassRef.current = false
  }, [when])

  useEffect(() => {
    if (!when) return
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      // Chrome < 119 e Safari exigem returnValue definido.
      e.returnValue = ""
    }
    window.addEventListener("beforeunload", onBeforeUnload)
    return () => window.removeEventListener("beforeunload", onBeforeUnload)
  }, [when])

  const requestDiscard = useCallback((onDiscard: () => void) => {
    if (!whenRef.current) {
      onDiscard()
      return
    }
    // Função em estado: o updater precisa devolvê-la, não chamá-la.
    setPendingDiscard(() => onDiscard)
  }, [])

  const allowNextNavigation = useCallback(() => {
    bypassRef.current = true
    // Vale só para a navegação disparada logo em seguida (mesma tarefa).
    window.setTimeout(() => {
      bypassRef.current = false
    }, 0)
  }, [])

  const texts: DialogTexts = {
    title: t("unsavedChanges.title"),
    description: message ?? t("unsavedChanges.description"),
    confirmLabel: t("unsavedChanges.discard"),
    cancelLabel: t("unsavedChanges.keepEditing"),
  }

  const dialog = (
    <>
      {inDataRouter && <NavigationBlocker shouldBlockRef={shouldBlockRef} texts={texts} />}
      <ConfirmDialog
        open={pendingDiscard != null}
        title={texts.title}
        description={texts.description}
        confirmLabel={texts.confirmLabel}
        cancelLabel={texts.cancelLabel}
        onConfirm={() => {
          const fn = pendingDiscard
          setPendingDiscard(null)
          // O descarte confirmado pode navegar (`navigate()` consulta o
          // bloqueador de forma síncrona): libera só durante a chamada.
          bypassRef.current = true
          try {
            fn?.()
          } finally {
            bypassRef.current = false
          }
        }}
        onClose={() => setPendingDiscard(null)}
        data-testid="unsaved-changes-discard-dialog"
      />
    </>
  )

  return { dialog, requestDiscard, allowNextNavigation, blocksNavigation: inDataRouter }
}

/** Atalho declarativo: `<UnsavedChangesGuard when={isDirty} />`. */
export function UnsavedChangesGuard(props: UnsavedChangesGuardOptions): React.ReactElement {
  return useUnsavedChangesGuard(props).dialog
}

export default useUnsavedChangesGuard
