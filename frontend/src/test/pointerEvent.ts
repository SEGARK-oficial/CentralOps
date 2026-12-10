/**
 * jsdom não implementa `PointerEvent`: `fireEvent.pointerDown(el, { pointerType: "touch" })`
 * cai num `Event` genérico e PERDE o `pointerType`. Componentes que distinguem
 * toque de mouse (Tooltip, HelpTooltip) precisam dele nos testes.
 *
 * Instale só nos arquivos que precisam (não no setup global: bibliotecas como
 * dnd-kit mudam de caminho quando `window.PointerEvent` existe).
 *
 * @example
 *   let restore: () => void
 *   beforeAll(() => { restore = installPointerEventPolyfill() })
 *   afterAll(() => restore())
 */
export function installPointerEventPolyfill(): () => void {
  const w = window as unknown as { PointerEvent?: typeof MouseEvent }
  const original = w.PointerEvent
  if (original) return () => {}
  class PointerEventPolyfill extends MouseEvent {
    readonly pointerType: string
    readonly pointerId: number
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init)
      this.pointerType = init.pointerType ?? "mouse"
      this.pointerId = init.pointerId ?? 1
    }
  }
  w.PointerEvent = PointerEventPolyfill as unknown as typeof MouseEvent
  return () => {
    delete w.PointerEvent
  }
}
