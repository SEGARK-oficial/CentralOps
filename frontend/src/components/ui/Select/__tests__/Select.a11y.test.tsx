/**
 * Select — nome acessível inclui rótulo E valor atual (WCAG 4.1.2; padrão 9
 * da revisão de UI/UX). Num <button>, `<label for>`/`aria-label` substituem o
 * conteúdo no cálculo do nome; o valor visível sumia para o leitor de tela.
 */
import { render, screen } from "@testing-library/react"
import { Select } from "../Select"

const OPTIONS = [
  { value: "active", label: "Ativo" },
  { value: "paused", label: "Pausado" },
]

describe("Select — nome acessível = rótulo + valor", () => {
  it("com `label` visível", () => {
    render(<Select label="Status" options={OPTIONS} value="active" />)
    const trigger = screen.getByRole("button", { name: "Status Ativo" })
    expect(trigger).toHaveAttribute("aria-haspopup", "listbox")
    expect(trigger).toHaveAttribute("aria-expanded", "false")
  })

  it("com `aria-label` (sem rótulo visível)", () => {
    render(<Select aria-label="Status" options={OPTIONS} value="paused" />)
    expect(screen.getByRole("button", { name: "Status Pausado" })).toBeInTheDocument()
  })

  it("com `aria-labelledby` do chamador", () => {
    render(
      <>
        <span id="ext">Organização</span>
        <Select aria-labelledby="ext" options={OPTIONS} value="active" />
      </>,
    )
    expect(screen.getByRole("button", { name: "Organização Ativo" })).toBeInTheDocument()
  })

  it("com `<label for>` externo (ex.: paginação do DataTable)", () => {
    render(
      <>
        <label htmlFor="pg">Por página</label>
        <Select id="pg" options={OPTIONS} value="active" />
      </>,
    )
    expect(screen.getByRole("button", { name: "Por página Ativo" })).toBeInTheDocument()
  })

  it("sem valor, o placeholder entra no nome", () => {
    render(<Select label="Status" options={OPTIONS} placeholder="Escolha" />)
    expect(screen.getByRole("button", { name: "Status Escolha" })).toBeInTheDocument()
  })

  it("o nome acompanha a troca de valor", () => {
    const { rerender } = render(<Select label="Status" options={OPTIONS} value="active" />)
    rerender(<Select label="Status" options={OPTIONS} value="paused" />)
    expect(screen.getByRole("button", { name: "Status Pausado" })).toBeInTheDocument()
  })
})

describe("Select — estados do campo", () => {
  it("diz 'obrigatório' no nome (sem aria-required no button), aria-invalid e descreve pelo erro", () => {
    render(<Select label="Status" options={OPTIONS} required error="Obrigatório" helperText="Ajuda" />)
    const trigger = screen.getByRole("button", { name: /Status/ })
    // aria-required não é permitido no role button (axe aria-allowed-attr).
    expect(trigger).not.toHaveAttribute("aria-required")
    expect(trigger).toHaveAccessibleName(/^Status \(obrigatório\)/)
    expect(trigger).toHaveAttribute("aria-invalid", "true")
    expect(trigger).toHaveAccessibleDescription("Obrigatório")
  })

  it("descreve pelo helper quando não há erro", () => {
    render(<Select label="Status" options={OPTIONS} helperText="Escolha um estado" />)
    const trigger = screen.getByRole("button", { name: /Status/ })
    expect(trigger).not.toHaveAttribute("aria-required")
    expect(trigger).toHaveAttribute("aria-invalid", "false")
    expect(trigger).toHaveAccessibleDescription("Escolha um estado")
  })
})
