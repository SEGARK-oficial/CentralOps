/**
 * Nome do registro aberto na trilha de navegação.
 *
 * A trilha é montada pela rota, e rota com id só rende "Detalhe". A página que
 * carregou o registro declara o nome dele; enquanto não declara (ou ao sair),
 * a trilha volta ao rótulo genérico.
 */
import { useEffect, useSyncExternalStore } from "react"
import { useLocation } from "react-router-dom"

let labels: ReadonlyMap<string, string> = new Map()
const listeners = new Set<() => void>()

function write(path: string, label: string | null): void {
  const next = new Map(labels)
  if (label) next.set(path, label)
  else next.delete(path)
  labels = next
  listeners.forEach((notify) => notify())
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function useBreadcrumbLabel(label: string | null | undefined): void {
  const { pathname } = useLocation()
  useEffect(() => {
    if (!label) return
    write(pathname, label)
    return () => write(pathname, null)
  }, [pathname, label])
}

/** Nomes declarados, por caminho. */
export function useBreadcrumbLabels(): ReadonlyMap<string, string> {
  return useSyncExternalStore(subscribe, () => labels)
}
