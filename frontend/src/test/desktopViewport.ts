/**
 * Faz `matchMedia` responder como tela larga.
 *
 * O jsdom responde `false` a tudo, e com isso a `DataTable` que tem
 * `renderMobileCard` desenha cartões. Quem testa linha e coluna precisa pedir a
 * tela larga e desfazer no fim.
 */
export function mockDesktopViewport(): () => void {
  const original = window.matchMedia
  window.matchMedia = ((query: string) => ({
    matches: query.includes("min-width"),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  return () => {
    window.matchMedia = original
  }
}
