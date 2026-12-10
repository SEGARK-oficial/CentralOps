/**
 * RulesEditor — operação em escala (mapping de ~150 regras):
 * ações por linha (mover respeitando o filtro, topo/fim, duplicar, excluir com
 * Desfazer) e ações em lote (selecionar visíveis, mover em bloco, duplicar,
 * excluir com confirmação, editar em lote pulando array_builder).
 */

import React from "react"
import { render, screen, fireEvent, within, waitFor } from "@testing-library/react"
import { RulesEditor } from "@/components/mappings/RulesEditor"
import type { MappingRule, ScalarMappingRule } from "@/types"
import i18n from "@/i18n"

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/hooks/useTypeCasts", () => ({
  useTypeCasts: () => ({ data: [{ name: "to_int", description: "", signature: "" }], loading: false, error: null }),
}))

const BASE: MappingRule[] = [
  { target: "a", source: "sa" },
  { target: "b", source: "sb", required: true },
  { target: "c", source: "sc" },
  { target: "d", source: "sd", required: true },
  { target: "obs", kind: "array_builder", items: [], skip_null: true },
]

let latest: MappingRule[] = []

function Wrapper({ initial = BASE }: { initial?: MappingRule[] }) {
  const [rules, setRules] = React.useState<MappingRule[]>(initial)
  latest = rules
  return <RulesEditor rules={rules} mode="edit" onChange={setRules} />
}

function order(): string[] {
  return Array.from(document.querySelectorAll("[data-testid^='rule-row-']")).map((el) =>
    (el.getAttribute("data-testid") ?? "").replace("rule-row-", ""),
  )
}

function rowAction(target: string, action: string) {
  const row = screen.getByTestId(`rule-row-${target}`)
  fireEvent.click(within(row).getByTestId("rule-actions"))
  fireEvent.click(within(row).getByTestId(`rule-actions-${action}`))
}

function select(target: string) {
  fireEvent.click(within(screen.getByTestId(`rule-row-${target}`)).getByTestId("rule-select"))
}

beforeEach(() => {
  latest = []
})

describe("RulesEditor — ações por linha", () => {
  it("mover para o topo e para o fim", () => {
    render(<Wrapper />)
    rowAction("c", "moveTop")
    expect(order()).toEqual(["c", "a", "b", "d", "obs"])
    rowAction("a", "moveBottom")
    expect(order()).toEqual(["c", "b", "d", "obs", "a"])
  })

  it("com filtro ativo, mover troca com o vizinho VISÍVEL (não com um oculto)", () => {
    render(<Wrapper />)
    fireEvent.click(screen.getByTestId("filter-required"))
    // visíveis: b, d — 'c' está oculto entre eles
    rowAction("d", "moveUp")
    fireEvent.click(screen.getByTestId("filter-required"))
    expect(order()).toEqual(["a", "d", "b", "c", "obs"])
  })

  it("primeira regra visível não pode subir (ação desabilitada com motivo)", () => {
    render(<Wrapper />)
    const row = screen.getByTestId("rule-row-a")
    fireEvent.click(within(row).getByTestId("rule-actions"))
    expect(within(row).getByTestId("rule-actions-moveUp")).toHaveAttribute("aria-disabled", "true")
  })

  it("duplicar insere a cópia logo abaixo, aberta", () => {
    render(<Wrapper />)
    rowAction("b", "duplicate")
    expect(order()).toEqual(["a", "b", "b", "c", "d", "obs"])
    expect(latest[2]).toEqual(latest[1])
    expect(latest[2]).not.toBe(latest[1])
  })

  it("excluir mostra Desfazer, que restaura a regra na mesma posição", () => {
    render(<Wrapper />)
    rowAction("b", "delete")
    expect(order()).toEqual(["a", "c", "d", "obs"])
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()
    fireEvent.click(screen.getByTestId("rules-undo-button"))
    expect(order()).toEqual(["a", "b", "c", "d", "obs"])
    expect(screen.queryByTestId("rules-undo")).not.toBeInTheDocument()
  })

  it("depois de excluir, o foco vai para a próxima regra visível", async () => {
    render(<Wrapper />)
    rowAction("b", "delete")
    await waitFor(() =>
      expect(document.activeElement).toBe(within(screen.getByTestId("rule-row-c")).getByTestId("rule-toggle")),
    )
  })

  it("regra nova recebe foco no target", async () => {
    render(<Wrapper />)
    fireEvent.click(screen.getByTestId("add-rule-button"))
    fireEvent.click(screen.getByTestId("add-scalar-rule"))
    await waitFor(() => expect(document.activeElement?.tagName).toBe("INPUT"))
    expect((document.activeElement as HTMLInputElement).value).toBe("")
  })
})

describe("RulesEditor — ações em lote", () => {
  it("selecionar visíveis respeita o filtro", () => {
    render(<Wrapper />)
    fireEvent.click(screen.getByTestId("filter-required"))
    fireEvent.click(screen.getByTestId("rules-select-all"))
    expect(screen.getByTestId("bulk-action-bar-count")).toHaveTextContent("2")
  })

  it("mover em bloco para o topo preserva a ordem relativa", () => {
    render(<Wrapper />)
    select("c")
    select("d")
    fireEvent.click(screen.getByTestId("bulk-rules-top"))
    expect(order()).toEqual(["c", "d", "a", "b", "obs"])
  })

  it("mover em bloco para o fim", () => {
    render(<Wrapper />)
    select("a")
    select("b")
    fireEvent.click(screen.getByTestId("bulk-rules-bottom"))
    expect(order()).toEqual(["c", "d", "obs", "a", "b"])
  })

  it("duplicar em lote insere cada cópia abaixo da original", () => {
    render(<Wrapper />)
    select("a")
    select("c")
    fireEvent.click(screen.getByTestId("bulk-rules-duplicate"))
    expect(order()).toEqual(["a", "a", "b", "c", "c", "d", "obs"])
  })

  it("excluir em lote pede confirmação e oferece Desfazer", () => {
    render(<Wrapper />)
    select("a")
    select("d")
    fireEvent.click(screen.getByTestId("bulk-rules-delete"))
    expect(screen.getByTestId("bulk-delete-confirm")).toBeInTheDocument()
    fireEvent.click(screen.getByTestId("bulk-delete-confirm-confirm"))
    expect(order()).toEqual(["b", "c", "obs"])
    fireEvent.click(screen.getByTestId("rules-undo-button"))
    expect(order()).toEqual(["a", "b", "c", "d", "obs"])
  })

  it("editar em lote: marca obrigatório e pula array_builder", async () => {
    render(<Wrapper />)
    select("a")
    select("c")
    select("obs")
    fireEvent.click(screen.getByTestId("bulk-rules-edit"))
    const modal = screen.getByTestId("bulk-edit-modal")
    expect(within(modal).getByText(/array_builder/)).toBeInTheDocument()
    expect(screen.getByTestId("bulk-edit-apply")).toBeDisabled()
    fireEvent.click(screen.getByTestId("bulk-edit-required"))
    await waitFor(() => screen.getByRole("option", { name: "Sim" }))
    fireEvent.click(screen.getByRole("option", { name: "Sim" }))
    expect(screen.getByTestId("bulk-edit-apply")).toHaveTextContent("2")
    fireEvent.click(screen.getByTestId("bulk-edit-apply"))
    expect((latest.find((r) => r.target === "a") as ScalarMappingRule | undefined)?.required).toBe(true)
    expect((latest.find((r) => r.target === "c") as ScalarMappingRule | undefined)?.required).toBe(true)
    expect(latest.find((r) => r.target === "obs")).toEqual(BASE[4])
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()
  })

  it("editar em lote: aplicar when avisa quando vai sobrescrever condição existente", async () => {
    render(
      <Wrapper
        initial={[
          { target: "a", source: "sa", when: { exists: "x" } },
          { target: "b", source: "sb" },
        ]}
      />,
    )
    select("a")
    select("b")
    fireEvent.click(screen.getByTestId("bulk-rules-edit"))
    fireEvent.click(screen.getByTestId("bulk-edit-when-mode"))
    await waitFor(() => screen.getByRole("option", { name: "Aplicar a mesma condição" }))
    fireEvent.click(screen.getByRole("option", { name: "Aplicar a mesma condição" }))
    expect(screen.getByTestId("bulk-edit-when-overwrite")).toBeInTheDocument()
    // condição incompleta não aplica
    expect(screen.getByTestId("bulk-edit-apply")).toBeDisabled()
    fireEvent.change(screen.getByTestId("when-exists-source"), { target: { value: "data.y" } })
    fireEvent.click(screen.getByTestId("bulk-edit-apply"))
    expect(latest.every((r) => r.kind !== "array_builder" && JSON.stringify(r.when) === '{"exists":"data.y"}')).toBe(true)
  })
})
