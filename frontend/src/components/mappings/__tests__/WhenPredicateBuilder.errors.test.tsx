/**
 * Erros de literal no `when` e no JsonLiteralInput (revisão do editor):
 * - M3: trocar o operador ou remover a condição tira o literal do rascunho —
 *   o erro dele sai do store (antes ficava órfão e bloqueava o salvar sem
 *   campo visível).
 * - B2: trocar Texto → Número com texto não numérico mostra erro em vez de
 *   gravar 0 em silêncio; 1e999 e inteiros > 2^53 são recusados.
 */

import React from "react"
import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { WhenPredicateBuilder } from "@/components/mappings/WhenPredicateBuilder"
import { JsonLiteralInput } from "@/components/mappings/JsonLiteralInput"
import {
  DraftFieldErrorsContext,
  createDraftFieldErrorsStore,
  type DraftFieldErrorsStore,
} from "@/components/mappings/draftFieldErrors"
import type { MappingPredicate } from "@/types"
import i18n from "@/i18n"

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

function Builder({ initial, store }: { initial: MappingPredicate | null; store: DraftFieldErrorsStore }) {
  const [value, setValue] = React.useState<MappingPredicate | null>(initial)
  return (
    <DraftFieldErrorsContext.Provider value={store}>
      <WhenPredicateBuilder value={value} onChange={setValue} errorKeyPrefix="r1:when" errorLabel="normalized.x" />
    </DraftFieldErrorsContext.Provider>
  )
}

async function pickOption(trigger: HTMLElement, name: string | RegExp) {
  fireEvent.click(trigger)
  await waitFor(() => screen.getByRole("option", { name }))
  fireEvent.click(screen.getByRole("option", { name }))
}

describe("WhenPredicateBuilder — M3: erro do literal sai do store com o campo", () => {
  it("trocar o operador limpa o erro do literal de equals", async () => {
    const store = createDraftFieldErrorsStore()
    render(<Builder initial={{ equals: { source: "k", value: 1 } }} store={store} />)
    fireEvent.change(screen.getByTestId("when-equals-value"), { target: { value: "abc" } })
    expect(store.get("r1:when:0:equals")).toBeDefined()

    await pickOption(screen.getByTestId("when-operator-select"), /^exists:/)

    expect(screen.queryByTestId("when-equals-value")).not.toBeInTheDocument()
    expect(store.getSnapshot().size).toBe(0)
  })

  it("remover a condição limpa o erro", () => {
    const store = createDraftFieldErrorsStore()
    render(<Builder initial={{ equals: { source: "k", value: 1 } }} store={store} />)
    fireEvent.change(screen.getByTestId("when-equals-value"), { target: { value: "abc" } })
    expect(store.getSnapshot().size).toBe(1)

    fireEvent.click(screen.getByTestId("when-remove-condition"))

    expect(screen.getByTestId("when-add-condition")).toBeInTheDocument()
    expect(store.getSnapshot().size).toBe(0)
  })

  it("remover a sub-condição do `not` limpa o erro aninhado (e só ele)", () => {
    const store = createDraftFieldErrorsStore()
    store.set("r2:when:0:equals", { text: "x", message: "m", label: "l" })
    render(<Builder initial={{ not: { equals: { source: "k", value: 1 } } }} store={store} />)
    fireEvent.change(screen.getByTestId("when-equals-value"), { target: { value: "abc" } })
    expect(store.get("r1:when:1:equals")).toBeDefined()

    fireEvent.click(screen.getAllByTestId("when-remove-condition")[1])

    expect([...store.getSnapshot().keys()]).toEqual(["r2:when:0:equals"])
  })
})

describe("JsonLiteralInput — B2: número sem conversão silenciosa", () => {
  function Literal({ initial, onChange }: { initial: unknown; onChange: (v: unknown) => void }) {
    const [value, setValue] = React.useState<unknown>(initial)
    return (
      <JsonLiteralInput
        id="lit"
        fieldLabel="const"
        value={value}
        onChange={(v) => {
          onChange(v)
          setValue(v)
        }}
        errorKey="r1:const"
        errorLabel="const de x"
        data-testid="lit"
        inputTestId="lit-input"
      />
    )
  }

  it("Texto → Número com texto não numérico mostra erro e não grava 0", async () => {
    const onChange = vi.fn()
    render(<Literal initial="abc" onChange={onChange} />)
    await pickOption(screen.getByTestId("lit-type"), "Número")
    expect(onChange).not.toHaveBeenCalled()
    expect(screen.getByTestId("lit-input")).toHaveValue("abc")
    expect(screen.getByRole("alert")).toHaveTextContent(/Número inválido/)
  })

  it("Texto → Número com texto numérico converte", async () => {
    const onChange = vi.fn()
    render(<Literal initial="42" onChange={onChange} />)
    await pickOption(screen.getByTestId("lit-type"), "Número")
    expect(onChange).toHaveBeenLastCalledWith(42)
  })

  it("1e999 e inteiro acima de 2^53 são recusados com mensagem própria", () => {
    const onChange = vi.fn()
    render(<Literal initial={1} onChange={onChange} />)
    fireEvent.change(screen.getByTestId("lit-input"), { target: { value: "1e999" } })
    expect(screen.getByRole("alert")).toHaveTextContent(/fora do intervalo/)
    fireEvent.change(screen.getByTestId("lit-input"), { target: { value: "12345678901234567890" } })
    expect(screen.getByRole("alert")).toHaveTextContent(/grande demais/)
    expect(onChange).not.toHaveBeenCalled()
  })
})
