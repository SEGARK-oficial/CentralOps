/**
 * Peças de estado da fundação: Notice dispensável e `announce`, StatusBadge,
 * ConfirmDialog com confirmação por digitação, DateTime (UTC/fuso), toque no
 * HelpTooltip e nível de cabeçalho de EmptyState/ErrorState.
 */
import { act, fireEvent, render, screen } from "@testing-library/react"
import { Notice } from "@/components/ui/Notice/Notice"
import { StatusBadge, HEALTH_STATUSES } from "@/components/ui/StatusBadge/StatusBadge"
import { ConfirmDialog } from "@/components/ui/ConfirmDialog/ConfirmDialog"
import { DateTime } from "@/components/ui/DateTime/DateTime"
import { HelpTooltip } from "@/components/ui/HelpTooltip/HelpTooltip"
import { EmptyState } from "@/components/ui/EmptyState/EmptyState"
import { ErrorState } from "@/components/ui/ErrorState"
import { installPointerEventPolyfill } from "@/test/pointerEvent"

let restorePointer: () => void
beforeAll(() => {
  restorePointer = installPointerEventPolyfill()
})
afterAll(() => restorePointer())

describe("Notice — dispensável e announce", () => {
  it("onDismiss mostra botão 'Dispensar aviso'", () => {
    const onDismiss = vi.fn()
    render(<Notice variant="success" onDismiss={onDismiss}>Salvo</Notice>)
    fireEvent.click(screen.getByRole("button", { name: "Dispensar aviso" }))
    expect(onDismiss).toHaveBeenCalled()
  })

  it("sem onDismiss, não há botão", () => {
    render(<Notice>Info</Notice>)
    expect(screen.queryByRole("button")).not.toBeInTheDocument()
  })

  it("announce='action': erro assertive (alert), sucesso polite (status)", () => {
    const { rerender } = render(<Notice variant="danger" announce="action">Falhou</Notice>)
    expect(screen.getByRole("alert")).toHaveAttribute("aria-live", "assertive")
    rerender(<Notice variant="success" announce="action">Ok</Notice>)
    expect(screen.getByRole("status")).toHaveAttribute("aria-live", "polite")
  })

  it("padrão continua 'static' (banner montado com a página → polite)", () => {
    render(<Notice variant="danger">Falha de carga</Notice>)
    expect(screen.getByRole("status")).toHaveAttribute("aria-live", "polite")
  })

  it("live explícito vence announce", () => {
    render(<Notice variant="danger" announce="action" live="polite">x</Notice>)
    expect(screen.getByRole("status")).toBeInTheDocument()
  })
})

describe("StatusBadge", () => {
  it("todo estado tem rótulo textual e ícone decorativo", () => {
    render(
      <>
        {HEALTH_STATUSES.map((s) => (
          <StatusBadge key={s} status={s} data-testid={`b-${s}`} />
        ))}
      </>,
    )
    const expected: Record<string, string> = {
      healthy: "Saudável",
      degraded: "Degradado",
      unhealthy: "Com falha",
      unknown: "Desconhecido",
      no_data: "Sem dados",
      paused: "Pausado",
    }
    for (const s of HEALTH_STATUSES) {
      const badge = screen.getByTestId(`b-${s}`)
      expect(badge).toHaveTextContent(expected[s])
      expect(badge.querySelector("svg")).toHaveAttribute("aria-hidden", "true")
      expect(badge).toHaveAttribute("data-status", s)
    }
  })

  it("healthy é neutro (regra do Badge: 'continua ok' não grita)", () => {
    render(<StatusBadge status="healthy" data-testid="h" />)
    expect(screen.getByTestId("h").className).toContain("bg-surface-tertiary")
  })

  it("label substitui o texto padrão", () => {
    render(<StatusBadge status="no_data" label="Sem leitura" />)
    expect(screen.getByText("Sem leitura")).toBeInTheDocument()
  })
})

describe("ConfirmDialog — typedConfirmation", () => {
  it("só habilita confirmar com a frase exata; limpa ao reabrir", () => {
    const onConfirm = vi.fn()
    const { rerender } = render(
      <ConfirmDialog open title="Excluir 40 regras?" description="Irreversível." typedConfirmation="EXCLUIR" onConfirm={onConfirm} onClose={() => {}} confirmLabel="Excluir" />,
    )
    const confirm = screen.getByRole("button", { name: "Excluir" })
    expect(confirm).toBeDisabled()
    const input = screen.getByLabelText("Digite EXCLUIR para confirmar")
    fireEvent.change(input, { target: { value: "excluir" } })
    expect(confirm).toBeDisabled()
    fireEvent.change(input, { target: { value: " EXCLUIR " } })
    expect(confirm).toBeEnabled()
    fireEvent.click(confirm)
    expect(onConfirm).toHaveBeenCalled()

    rerender(<ConfirmDialog open={false} title="Excluir 40 regras?" description="Irreversível." typedConfirmation="EXCLUIR" onConfirm={onConfirm} onClose={() => {}} confirmLabel="Excluir" />)
    rerender(<ConfirmDialog open title="Excluir 40 regras?" description="Irreversível." typedConfirmation="EXCLUIR" onConfirm={onConfirm} onClose={() => {}} confirmLabel="Excluir" />)
    expect(screen.getByLabelText("Digite EXCLUIR para confirmar")).toHaveValue("")
  })

  it("sem typedConfirmation, nada muda", () => {
    render(<ConfirmDialog open title="T" description="D" onConfirm={() => {}} onClose={() => {}} />)
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Confirmar" })).toBeEnabled()
  })
})

describe("DateTime", () => {
  it("ISO sem Z vira <time dateTime=…Z>; UTC e fuso local na descrição acessível", () => {
    render(<DateTime value="2026-12-09T13:00:00" data-testid="dt" />)
    const time = screen.getByTestId("dt")
    expect(time.tagName).toBe("TIME")
    expect(time).toHaveAttribute("datetime", "2026-12-09T13:00:00.000Z")
    const trigger = screen.getByRole("button")
    expect(trigger).toHaveAccessibleDescription(/UTC: 09\/12\/2026,? 13:00:00/)
    expect(trigger).toHaveAccessibleDescription(/No seu fuso:/)
  })

  it("zone='inline' não cria parada de Tab e mostra o fuso no texto", () => {
    render(<DateTime value="2026-12-09T13:00:00Z" zone="inline" options={{ dateStyle: "short", timeStyle: "short", timeZone: "UTC" }} data-testid="dt" />)
    expect(screen.queryByRole("button")).not.toBeInTheDocument()
    expect(screen.getByTestId("dt")).toHaveTextContent(/13:00 UTC/)
  })

  it("valor nulo/inválido mostra o fallback", () => {
    render(<DateTime value={null} data-testid="dt" />)
    expect(screen.getByTestId("dt")).toHaveTextContent("—")
  })
})

describe("HelpTooltip — toque", () => {
  it("toque abre; segundo toque fecha (o foco do toque não prende aberto)", () => {
    render(<HelpTooltip label="campo" description="Explicação" />)
    const trigger = screen.getByRole("button", { name: /ajuda: campo/i })
    fireEvent.pointerDown(trigger, { pointerType: "touch" })
    act(() => trigger.focus())
    fireEvent.click(trigger)
    expect(screen.getByRole("tooltip")).toBeInTheDocument()
    fireEvent.pointerDown(trigger, { pointerType: "touch" })
    fireEvent.click(trigger)
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument()
  })
})

describe("EmptyState/ErrorState — nível de cabeçalho", () => {
  it("aceita níveis 2 a 6", () => {
    render(
      <>
        <EmptyState title="Vazio" headingLevel={2} />
        <ErrorState title="Erro" headingLevel={5} />
      </>,
    )
    expect(screen.getByRole("heading", { level: 2, name: "Vazio" })).toBeInTheDocument()
    expect(screen.getByRole("heading", { level: 5, name: "Erro" })).toBeInTheDocument()
  })
})
