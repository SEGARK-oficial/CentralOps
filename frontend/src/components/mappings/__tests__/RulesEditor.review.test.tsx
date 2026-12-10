/**
 * RulesEditor — achados da revisão do editor de mapping:
 * - A1: o "Desfazer" vale só enquanto o rascunho ainda é o resultado da ação;
 *   qualquer edição posterior invalida (antes desfazer apagava a edição
 *   posterior).
 * - M3: erro de literal/value_map inválido não fica órfão no store quando o
 *   campo sai do rascunho (regra excluída, `when` substituído em lote,
 *   const → source) nem quando o lote tem literal inválido.
 */

import React from "react"
import { render, screen, fireEvent, within, waitFor } from "@testing-library/react"
import { RulesEditor } from "@/components/mappings/RulesEditor"
import {
  DraftFieldErrorsContext,
  createDraftFieldErrorsStore,
  type DraftFieldErrorsStore,
} from "@/components/mappings/draftFieldErrors"
import { ruleIdOf } from "@/lib/mappingRuleIds"
import type { MappingRule, ScalarMappingRule } from "@/types"
import i18n from "@/i18n"

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

vi.mock("@/hooks/useTypeCasts", () => ({
  useTypeCasts: () => ({ data: [{ name: "to_int", description: "", signature: "" }], loading: false, error: null }),
}))

let latest: MappingRule[] = []

function Wrapper({ initial, store }: { initial: MappingRule[]; store?: DraftFieldErrorsStore }) {
  const [rules, setRules] = React.useState<MappingRule[]>(initial)
  latest = rules
  const editor = <RulesEditor rules={rules} mode="edit" onChange={setRules} />
  return store ? <DraftFieldErrorsContext.Provider value={store}>{editor}</DraftFieldErrorsContext.Provider> : editor
}

function rowAction(target: string, action: string) {
  const row = screen.getByTestId(`rule-row-${target}`)
  fireEvent.click(within(row).getByTestId("rule-actions"))
  fireEvent.click(within(row).getByTestId(`rule-actions-${action}`))
}

function openRow(target: string) {
  fireEvent.click(within(screen.getByTestId(`rule-row-${target}`)).getByRole("button", { name: /abrir regra/i }))
}

function select(target: string) {
  fireEvent.click(within(screen.getByTestId(`rule-row-${target}`)).getByTestId("rule-select"))
}

async function pickOption(trigger: HTMLElement, name: string | RegExp) {
  fireEvent.click(trigger)
  await waitFor(() => screen.getByRole("option", { name }))
  fireEvent.click(screen.getByRole("option", { name }))
}

beforeEach(() => {
  latest = []
})

describe("RulesEditor — A1: Desfazer invalidado por edição posterior", () => {
  it("editar OUTRA regra depois de excluir some com o Desfazer (não apaga a edição)", () => {
    render(
      <Wrapper
        initial={[
          { target: "a", source: "sa" },
          { target: "b", source: "sb" },
        ]}
      />,
    )
    rowAction("a", "delete")
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()

    openRow("b")
    fireEvent.change(screen.getByDisplayValue("b"), { target: { value: "b2" } })

    expect(screen.queryByTestId("rules-undo")).not.toBeInTheDocument()
    expect(latest.map((r) => r.target)).toEqual(["b2"])
  })

  it("mover outra regra depois de excluir também invalida o Desfazer", () => {
    render(
      <Wrapper
        initial={[
          { target: "a", source: "sa" },
          { target: "b", source: "sb" },
          { target: "c", source: "sc" },
        ]}
      />,
    )
    rowAction("a", "delete")
    expect(screen.getByTestId("rules-undo")).toBeInTheDocument()
    rowAction("c", "moveTop")
    expect(screen.queryByTestId("rules-undo")).not.toBeInTheDocument()
    expect(latest.map((r) => r.target)).toEqual(["c", "b"])
  })

  it("sem edição posterior, o Desfazer continua restaurando", () => {
    render(
      <Wrapper
        initial={[
          { target: "a", source: "sa" },
          { target: "b", source: "sb" },
        ]}
      />,
    )
    rowAction("a", "delete")
    fireEvent.click(screen.getByTestId("rules-undo-button"))
    expect(latest.map((r) => r.target)).toEqual(["a", "b"])
  })
})

describe("RulesEditor — M3: erros de campo não ficam órfãos", () => {
  it("excluir a regra limpa as chaves dela no store (inclusive as do `when`)", () => {
    const rules: MappingRule[] = [
      { target: "a", source: "sa" },
      { target: "b", source: "sb" },
    ]
    const store = createDraftFieldErrorsStore()
    const idA = ruleIdOf(rules[0])
    const idB = ruleIdOf(rules[1])
    store.set(`${idA}:value_map`, { text: "{", message: "JSON inválido", label: "value_map de a" })
    store.set(`${idA}:when:0:equals`, { text: "x", message: "Número inválido", label: "condição de a" })
    store.set(`${idB}:default`, { text: "y", message: "Número inválido", label: "default de b" })
    render(<Wrapper initial={rules} store={store} />)

    rowAction("a", "delete")

    expect([...store.getSnapshot().keys()]).toEqual([`${idB}:default`])
  })

  it("substituir o `when` em lote limpa o erro do `when` antigo", async () => {
    const rules: MappingRule[] = [
      { target: "a", source: "sa", when: { equals: { source: "k", value: 1 } } },
      { target: "b", source: "sb" },
    ]
    const store = createDraftFieldErrorsStore()
    const idA = ruleIdOf(rules[0])
    store.set(`${idA}:when:0:equals`, { text: "abc", message: "Número inválido", label: "condição de a" })
    render(<Wrapper initial={rules} store={store} />)

    select("a")
    fireEvent.click(screen.getByTestId("bulk-rules-edit"))
    await pickOption(screen.getByTestId("bulk-edit-when-mode"), "Remover a condição")
    fireEvent.click(screen.getByTestId("bulk-edit-apply"))

    expect((latest[0] as ScalarMappingRule).when).toBeUndefined()
    expect(store.getSnapshot().size).toBe(0)
  })

  it("trocar const → source limpa o erro do literal do const", () => {
    const rules: MappingRule[] = [{ target: "k", const: 1 }]
    const store = createDraftFieldErrorsStore()
    const { container } = render(<Wrapper initial={rules} store={store} />)
    openRow("k")
    fireEvent.change(screen.getByTestId("rule-const-input"), { target: { value: "abc" } })
    expect(store.get(`${ruleIdOf(latest[0])}:const`)).toBeDefined()

    fireEvent.click(container.querySelector('input[type="radio"][value="source"]') as HTMLInputElement)

    expect(store.getSnapshot().size).toBe(0)
  })

  it("lote: literal inválido no `when` bloqueia Aplicar e não vaza para o store do rascunho", async () => {
    const rules: MappingRule[] = [{ target: "a", source: "sa" }]
    const store = createDraftFieldErrorsStore()
    render(<Wrapper initial={rules} store={store} />)
    select("a")
    fireEvent.click(screen.getByTestId("bulk-rules-edit"))
    await pickOption(screen.getByTestId("bulk-edit-when-mode"), "Aplicar a mesma condição")
    await pickOption(screen.getByTestId("when-operator-select"), /^equals:/)
    fireEvent.change(screen.getByTestId("when-equals-source"), { target: { value: "data.k" } })
    await pickOption(screen.getByTestId("when-equals-literal-type"), "Número")
    fireEvent.change(screen.getByTestId("when-equals-value"), { target: { value: "5" } })
    expect(screen.getByTestId("bulk-edit-apply")).not.toBeDisabled()

    fireEvent.change(screen.getByTestId("when-equals-value"), { target: { value: "5x" } })
    expect(screen.getByRole("alert")).toHaveTextContent(/Número inválido/)
    // Antes: Aplicar seguia habilitado e gravava a condição com o valor antigo.
    expect(screen.getByTestId("bulk-edit-apply")).toBeDisabled()
    expect(store.getSnapshot().size).toBe(0)

    // Fechar e reabrir: nada de erro herdado.
    fireEvent.click(screen.getByRole("button", { name: "Cancelar" }))
    fireEvent.click(screen.getByTestId("bulk-rules-edit"))
    await pickOption(screen.getByTestId("bulk-edit-when-mode"), "Aplicar a mesma condição")
    await pickOption(screen.getByTestId("when-operator-select"), /^equals:/)
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
  })
})
