/**
 * TruncatedText + Tooltip — valor completo alcançável por teclado, toque e
 * leitor de tela (padrão 8: informação só em `title`).
 */
import { act, fireEvent, render, screen } from "@testing-library/react"
import { TruncatedText } from "@/components/ui/TruncatedText/TruncatedText"
import { Tooltip } from "@/components/ui/Tooltip/Tooltip"
import { installPointerEventPolyfill } from "@/test/pointerEvent"

let restorePointer: () => void
beforeAll(() => {
  restorePointer = installPointerEventPolyfill()
})
afterAll(() => restorePointer())

const LONG = "Regra de correlação: múltiplas falhas de login seguidas de sucesso a partir do mesmo IP"

/** jsdom não tem layout: simula "não cabe" via scrollWidth > clientWidth. */
function mockOverflow(overflow: boolean): () => void {
  const sw = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollWidth")
  const cw = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth")
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", { configurable: true, get: () => (overflow ? 400 : 100) })
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 100 })
  return () => {
    if (sw) Object.defineProperty(HTMLElement.prototype, "scrollWidth", sw)
    if (cw) Object.defineProperty(HTMLElement.prototype, "clientWidth", cw)
  }
}

describe("TruncatedText", () => {
  let restore: (() => void) | null = null
  afterEach(() => {
    restore?.()
    restore = null
  })

  it("texto que cabe: só texto, sem parada de Tab, sem title", () => {
    restore = mockOverflow(false)
    render(<TruncatedText text="curto" />)
    expect(screen.getByText("curto").tagName).toBe("SPAN")
    expect(screen.queryByRole("button")).not.toBeInTheDocument()
    expect(screen.getByText("curto")).not.toHaveAttribute("title")
  })

  it("texto cortado: vira alvo focável cujo nome é o texto COMPLETO; foco abre o tooltip", () => {
    restore = mockOverflow(true)
    render(<TruncatedText text={LONG} />)
    const trigger = screen.getByRole("button", { name: LONG })
    act(() => trigger.focus())
    expect(screen.getByRole("tooltip", { hidden: true })).toHaveTextContent(LONG)
    // sem leitura dupla: o tooltip é visual (aria-hidden), o nome já é o texto
    expect(screen.getByRole("tooltip", { hidden: true })).toHaveAttribute("aria-hidden", "true")
    expect(trigger).not.toHaveAttribute("aria-describedby")
  })

  it("toque abre e um segundo toque fecha", () => {
    restore = mockOverflow(true)
    render(<TruncatedText text={LONG} />)
    const trigger = screen.getByRole("button", { name: LONG })
    fireEvent.pointerDown(trigger, { pointerType: "touch" })
    act(() => trigger.focus())
    fireEvent.click(trigger)
    expect(screen.getByRole("tooltip", { hidden: true })).toBeInTheDocument()
    fireEvent.pointerDown(trigger, { pointerType: "touch" })
    fireEvent.click(trigger)
    expect(screen.queryByRole("tooltip", { hidden: true })).not.toBeInTheDocument()
  })

  it("Escape fecha", () => {
    restore = mockOverflow(true)
    render(<TruncatedText text={LONG} />)
    const trigger = screen.getByRole("button", { name: LONG })
    act(() => trigger.focus())
    fireEvent.keyDown(document, { key: "Escape" })
    expect(screen.queryByRole("tooltip", { hidden: true })).not.toBeInTheDocument()
  })

  it("interactive=false (dentro de link/botão): não cria botão aninhado", () => {
    restore = mockOverflow(true)
    render(
      <button type="button">
        <TruncatedText text={LONG} interactive={false} />
      </button>,
    )
    expect(screen.getAllByRole("button")).toHaveLength(1)
    expect(screen.getByRole("button", { name: LONG })).toBeInTheDocument()
  })
})

describe("Tooltip", () => {
  it("describe=true: conteúdo sempre disponível como descrição do gatilho", () => {
    render(<Tooltip content="Explicação curta">Gatilho</Tooltip>)
    expect(screen.getByRole("button", { name: "Gatilho" })).toHaveAccessibleDescription("Explicação curta")
  })

  it("hover abre; clique de mouse fixa e segundo clique fecha", () => {
    render(<Tooltip content="Dica">Gatilho</Tooltip>)
    const trigger = screen.getByRole("button", { name: "Gatilho" })
    fireEvent.mouseEnter(trigger)
    expect(screen.getByRole("tooltip", { hidden: true })).toBeInTheDocument()
    fireEvent.pointerDown(trigger, { pointerType: "mouse" })
    fireEvent.click(trigger)
    fireEvent.pointerDown(trigger, { pointerType: "mouse" })
    fireEvent.click(trigger)
    fireEvent.mouseLeave(trigger)
    // fechamento do hover tem pequeno atraso (ponte trigger → camada)
    return new Promise<void>((resolve) =>
      setTimeout(() => {
        expect(screen.queryByRole("tooltip", { hidden: true })).not.toBeInTheDocument()
        resolve()
      }, 200),
    )
  })

  it("toque fora fecha", () => {
    render(
      <>
        <Tooltip content="Dica">Gatilho</Tooltip>
        <button type="button">fora</button>
      </>,
    )
    const trigger = screen.getByRole("button", { name: "Gatilho" })
    fireEvent.pointerDown(trigger, { pointerType: "touch" })
    fireEvent.click(trigger)
    expect(screen.getByRole("tooltip", { hidden: true })).toBeInTheDocument()
    fireEvent.pointerDown(screen.getByRole("button", { name: "fora" }))
    expect(screen.queryByRole("tooltip", { hidden: true })).not.toBeInTheDocument()
  })
})
