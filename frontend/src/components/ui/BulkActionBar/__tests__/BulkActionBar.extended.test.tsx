/**
 * BulkActionBar (contagem por entidade, fora do filtro, selecionar todas,
 * ações com motivo) e BulkResultNotice (falha parcial).
 */
import { act, fireEvent, render, screen } from "@testing-library/react"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { BulkResultNotice } from "@/components/ui/BulkActionBar/BulkResultNotice"

describe("BulkActionBar — contrato estendido", () => {
  it("usa o rótulo já pluralizado pela tela e avisa seleção fora do filtro", () => {
    render(<BulkActionBar count={3} onClear={() => {}} selectionLabel="3 detecções selecionadas" outOfScopeCount={2} />)
    const counter = screen.getByTestId("bulk-action-bar-count")
    expect(counter).toHaveTextContent("3 detecções selecionadas · 2 fora do filtro")
    expect(counter).toHaveAttribute("aria-live", "polite")
  })

  it("plural correto de 'fora do filtro' e sem aviso quando 0", () => {
    const { rerender } = render(<BulkActionBar count={3} onClear={() => {}} outOfScopeCount={1} />)
    expect(screen.getByTestId("bulk-action-bar-out-of-scope")).toHaveTextContent("1 fora do filtro")
    rerender(<BulkActionBar count={3} onClear={() => {}} outOfScopeCount={0} />)
    expect(screen.queryByTestId("bulk-action-bar-out-of-scope")).not.toBeInTheDocument()
  })

  it("'Selecionar todas as N' só aparece quando há mais itens que os selecionados", () => {
    const onSelectAll = vi.fn()
    const { rerender } = render(<BulkActionBar count={20} onClear={() => {}} selectAll={{ total: 137, onSelectAll }} />)
    fireEvent.click(screen.getByRole("button", { name: "Selecionar todas as 137" }))
    expect(onSelectAll).toHaveBeenCalled()
    rerender(<BulkActionBar count={137} onClear={() => {}} selectAll={{ total: 137, onSelectAll }} />)
    expect(screen.queryByRole("button", { name: /Selecionar todas/ })).not.toBeInTheDocument()
  })

  it("ação desabilitada com motivo: focável, descrita pelo motivo, não executa", () => {
    const onClick = vi.fn()
    render(
      <BulkActionBar
        count={2}
        onClear={() => {}}
        actions={[
          { key: "close", label: "Encerrar", onClick, disabled: true, disabledReason: "Sem permissão para encerrar" },
          { key: "ack", label: "Reconhecer", onClick: vi.fn() },
        ]}
      />,
    )
    const btn = screen.getByRole("button", { name: "Encerrar" })
    expect(btn).not.toBeDisabled()
    expect(btn).toHaveAttribute("aria-disabled", "true")
    expect(btn).toHaveAccessibleDescription("Sem permissão para encerrar")
    fireEvent.click(btn)
    expect(onClick).not.toHaveBeenCalled()
    // o clique/toque mostra o motivo
    expect(screen.getByRole("tooltip", { hidden: true })).toHaveTextContent("Sem permissão para encerrar")
    expect(screen.getByRole("button", { name: "Reconhecer" })).toBeEnabled()
  })

  it("Limpar seleção chama onClear", () => {
    const onClear = vi.fn()
    render(<BulkActionBar count={2} onClear={onClear} />)
    fireEvent.click(screen.getByRole("button", { name: "Limpar seleção" }))
    expect(onClear).toHaveBeenCalled()
  })
})

describe("BulkResultNotice", () => {
  const names: Record<string, string> = { a: "Regra A", b: "Regra B", c: "Regra C" }

  it("tudo certo: sucesso polite, sem lista de falhas", () => {
    render(<BulkResultNotice result={{ succeeded: ["a", "b"], failed: [], skipped: [] }} getItemLabel={(id) => names[id]} />)
    const notice = screen.getByTestId("bulk-result-notice")
    expect(notice).toHaveAttribute("role", "status")
    expect(notice).toHaveTextContent("2 concluídas")
    expect(screen.queryByRole("button", { name: /falhas/ })).not.toBeInTheDocument()
  })

  it("falha parcial: resumo, lista expansível com nome e motivo, retry das falhas", () => {
    const onRetry = vi.fn()
    render(
      <BulkResultNotice
        result={{ succeeded: ["a"], failed: [{ id: "b", error: "Sem permissão" }, { id: "c", error: "Não encontrada" }], skipped: [] }}
        getItemLabel={(id) => names[id]}
        onRetryFailed={onRetry}
      />,
    )
    const notice = screen.getByTestId("bulk-result-notice")
    expect(notice).toHaveAttribute("role", "alert")
    expect(notice).toHaveTextContent("1 concluída, 2 falharam")
    const toggle = screen.getByRole("button", { name: "Mostrar falhas (2)" })
    expect(toggle).toHaveAttribute("aria-expanded", "false")
    expect(screen.queryByText("Sem permissão")).not.toBeVisible()
    fireEvent.click(toggle)
    expect(screen.getByRole("button", { name: "Ocultar falhas" })).toHaveAttribute("aria-expanded", "true")
    expect(screen.getByText("Regra B")).toBeVisible()
    expect(screen.getByText("Sem permissão")).toBeVisible()
    fireEvent.click(screen.getByRole("button", { name: "Tentar as que falharam" }))
    expect(onRetry).toHaveBeenCalled()
  })

  it("dispensável", () => {
    const onDismiss = vi.fn()
    render(
      <BulkResultNotice result={{ succeeded: [], failed: [{ id: "a", error: "x" }], skipped: [] }} getItemLabel={(id) => names[id]} onDismiss={onDismiss} />,
    )
    expect(screen.getByTestId("bulk-result-notice")).toHaveTextContent("1 falhou")
    act(() => {
      fireEvent.click(screen.getByRole("button", { name: "Dispensar aviso" }))
    })
    expect(onDismiss).toHaveBeenCalled()
  })
})
