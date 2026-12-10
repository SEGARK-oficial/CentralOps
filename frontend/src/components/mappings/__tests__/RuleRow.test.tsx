/**
 * Testes de RuleRow
 * Cobre: modo view, modo edit com tooltips, controlled expand.
 * Fase 1.3: dropdown de type_cast dinâmico (useTypeCasts).
 */

import type React from "react"
import { render, screen, fireEvent, waitFor } from "@testing-library/react"
import { RuleRow } from "@/components/mappings/RuleRow"
import type { MappingRule } from "@/types"
import i18n from "@/i18n"

// Testes fazem assertions no texto literal em pt (idioma padrão do produto).
beforeAll(() => {
  void i18n.changeLanguage("pt")
})

// A11Y-18: RuleRow sempre passa `learnMoreHref` ao HelpTooltip, então o popover
// aqui é SEMPRE o disclosure focável (sem `role="tooltip"` — ver HelpTooltip.tsx).
// O contrato observável passa a ser `aria-expanded`/`aria-controls` no trigger;
// este helper resolve o painel pelo id referenciado em `aria-controls`, a mesma
// ligação que um leitor de tela usa.
function getDisclosurePanel(trigger: HTMLElement): HTMLElement {
  const panelId = trigger.getAttribute("aria-controls")
  expect(panelId).toBeTruthy()
  const panel = document.getElementById(panelId!)
  expect(panel).not.toBeNull()
  return panel as HTMLElement
}

// ── Mock de useTypeCasts ──────────────────────────────────────────────────────
// Os testes existentes não precisam de dados reais; o mock retorna estado
// resolvido por padrão para não quebrar o comportamento anterior.

vi.mock("@/hooks/useTypeCasts", () => ({
  useTypeCasts: vi.fn(() => ({
    data: [
      { name: "epoch_to_iso", description: "Epoch ms para ISO 8601", signature: "epoch_to_iso(ts: int) -> str" },
      { name: "iso_to_epoch", description: "ISO 8601 para epoch ms", signature: "iso_to_epoch(ts: str) -> int" },
      { name: "to_bool", description: "Coerce para bool", signature: "to_bool(value: any) -> bool" },
      { name: "to_int", description: "Coerce para inteiro", signature: "to_int(value: any) -> int" },
      { name: "to_str", description: "Coerce para string", signature: "to_str(value: any) -> str" },
    ],
    loading: false,
    error: null,
  })),
}))

import { useTypeCasts } from "@/hooks/useTypeCasts"
const mockedUseTypeCasts = vi.mocked(useTypeCasts)

const RULE_SIMPLE: MappingRule = {
  target: "event.action",
  source: "action",
}

const RULE_FULL: MappingRule = {
  target: "event.severity",
  source: "severity",
  required: true,
  type_cast: "to_str",
  value_map: { high: 4, medium: 3, low: 1 },
  default: "0",
}

describe("RuleRow — view mode", () => {
  it("renderiza target e source em modo view", () => {
    render(<RuleRow rule={RULE_SIMPLE} mode="view" />)
    expect(screen.getByText("event.action")).toBeInTheDocument()
    expect(screen.getByText("action")).toBeInTheDocument()
  })

  it("exibe badges de required, type_cast e value_map quando presentes", () => {
    render(<RuleRow rule={RULE_FULL} mode="view" />)
    expect(screen.getByText("obrigatório")).toBeInTheDocument()
    expect(screen.getByText("to_str")).toBeInTheDocument()
    expect(screen.getByText("value_map")).toBeInTheDocument()
  })


  it("o cabeçalho inteiro é um botão nomeado pela regra e pela posição", () => {
    render(<RuleRow rule={RULE_SIMPLE} mode="view" position={3} />)
    const btn = screen.getByRole("button", { name: "Abrir regra event.action (posição 3)" })
    expect(btn).toHaveAttribute("aria-expanded", "false")
    fireEvent.click(btn)
    expect(screen.getByRole("button", { name: "Fechar regra event.action (posição 3)" })).toHaveAttribute(
      "aria-expanded",
      "true",
    )
  })

  it("resumo em leitura descreve a condição when de forma legível", () => {
    render(
      <RuleRow
        rule={{ target: "a", source: "b", when: { equals: { source: "data.kind", value: 2005 } } }}
        mode="view"
        expanded
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByText("data.kind == 2005")).toBeInTheDocument()
  })

  it("modo uncontrolled: expande ao clicar no chevron", () => {
    render(<RuleRow rule={RULE_FULL} mode="view" />)
    const btn = screen.getByRole("button", { name: /abrir regra/i })
    fireEvent.click(btn)
    expect(screen.getByText(/value_map:/)).toBeInTheDocument()
  })

  it("modo controlled: usa expanded prop e chama onToggleExpand", () => {
    const onToggle = vi.fn()
    render(
      <RuleRow
        rule={RULE_FULL}
        mode="view"
        expanded={false}
        onToggleExpand={onToggle}
      />,
    )
    expect(screen.queryByText(/value_map:/)).not.toBeInTheDocument()

    const btn = screen.getByRole("button", { name: /abrir regra/i })
    fireEvent.click(btn)
    expect(onToggle).toHaveBeenCalledTimes(1)
  })

  it("modo controlled expanded=true mostra detalhes", () => {
    render(
      <RuleRow
        rule={RULE_FULL}
        mode="view"
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByText(/value_map:/)).toBeInTheDocument()
  })
})

// Helper: cria props de edit mode com index e callbacks estáveis
function editProps(overrides: Partial<React.ComponentProps<typeof RuleRow>> = {}) {
  return {
    index: 0,
    onChange: vi.fn(),
    onRemove: vi.fn(),
    onMoveUp: vi.fn(),
    onMoveDown: vi.fn(),
    ...overrides,
  }
}

describe("RuleRow — edit mode tooltips", () => {
  it("renderiza o tooltip de ajuda do campo target", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // O trigger do HelpTooltip para "target" deve estar visível
    const helpBtn = screen.getByRole("button", { name: /ajuda: target/i })
    expect(helpBtn).toBeInTheDocument()
  })

  it("tooltip do campo target abre e exibe example ao clicar", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    const helpBtn = screen.getByRole("button", { name: /ajuda: target/i })
    fireEvent.click(helpBtn)

    // Popover disclosure deve estar aberto (aria-expanded) e visível com o example
    expect(helpBtn).toHaveAttribute("aria-expanded", "true")
    expect(getDisclosurePanel(helpBtn)).toBeInTheDocument()
    const codeEl = screen.getByText("normalized.finding_info.title")
    expect(codeEl.tagName).toBe("CODE")
  })

  it("tooltip do campo value_map exibe example de JSON em <code>", () => {
    render(
      <RuleRow
        rule={RULE_FULL}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    const helpBtn = screen.getByRole("button", { name: /ajuda: value_map/i })
    fireEvent.click(helpBtn)

    expect(helpBtn).toHaveAttribute("aria-expanded", "true")

    // O example do value_map é renderizado num <code> dentro do painel
    const panel = getDisclosurePanel(helpBtn)
    const codeEl = panel.querySelector("code")
    expect(codeEl).not.toBeNull()
    expect(codeEl!.textContent).toMatch(/high/)
  })

  it("todos os campos de edit mode têm seu HelpTooltip trigger", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // Espera triggers para: target, Tipo de fonte, source (JMESPath), default, value_map, type_cast, Obrigatório, valor padrão intencional
    expect(screen.getByRole("button", { name: /ajuda: target/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ajuda: tipo de fonte/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ajuda: source \(jmespath\)/i })).toBeInTheDocument()
    // Usa expressão exata para não confundir com "Ajuda: valor padrão intencional"
    expect(screen.getByRole("button", { name: /^ajuda: default$/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ajuda: value_map/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ajuda: type_cast/i })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ajuda: obrigatório/i })).toBeInTheDocument()
  })
})

describe("RuleRow — edit mode collapse", () => {
  it("vem colapsado por padrão (uncontrolled)", () => {
    render(
      <RuleRow
        rule={RULE_FULL}
        mode="edit"
        {...editProps()}
      />,
    )
    // Sem prop expanded, body fica oculto: tooltip do target não aparece.
    expect(screen.queryByRole("button", { name: /ajuda: target/i })).toBeNull()
    // Header compacto sempre visível: target preview + menu de ações nomeado.
    expect(screen.getByText("event.severity")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: /ações da regra event\.severity/i })).toBeInTheDocument()
  })

  it("expande ao clicar no chevron (uncontrolled)", () => {
    render(
      <RuleRow
        rule={RULE_FULL}
        mode="edit"
        {...editProps()}
      />,
    )
    fireEvent.click(screen.getByRole("button", { name: /abrir regra/i }))
    expect(screen.getByRole("button", { name: /ajuda: target/i })).toBeInTheDocument()
  })

  it("respeita prop expanded controlled", () => {
    const onToggle = vi.fn()
    const stableProps = editProps()
    const { rerender } = render(
      <RuleRow
        rule={RULE_FULL}
        mode="edit"
        {...stableProps}
        expanded={false}
        onToggleExpand={onToggle}
      />,
    )
    // Body oculto
    expect(screen.queryByRole("button", { name: /ajuda: target/i })).toBeNull()

    // Click no chevron deve chamar onToggle, não atualizar estado interno
    fireEvent.click(screen.getByRole("button", { name: /abrir regra/i }))
    expect(onToggle).toHaveBeenCalledTimes(1)
    // Continua oculto até o pai mudar a prop
    expect(screen.queryByRole("button", { name: /ajuda: target/i })).toBeNull()

    rerender(
      <RuleRow
        rule={RULE_FULL}
        mode="edit"
        {...stableProps}
        expanded={true}
        onToggleExpand={onToggle}
      />,
    )
    expect(screen.getByRole("button", { name: /ajuda: target/i })).toBeInTheDocument()
  })
})

describe("HelpTooltip — interação click + hover", () => {
  it("click após hover MANTÉM tooltip aberto (não fecha)", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    const helpBtn = screen.getByRole("button", { name: /ajuda: target/i })
    // Simula hover: tooltip abre via mouseEnter
    fireEvent.mouseEnter(helpBtn)
    expect(helpBtn).toHaveAttribute("aria-expanded", "true")
    expect(getDisclosurePanel(helpBtn)).toBeInTheDocument()

    // Agora o usuário clica no ícone — antes da fix isso fechava.
    // Comportamento esperado: clicar fixa o tooltip aberto.
    fireEvent.click(helpBtn)
    expect(helpBtn).toHaveAttribute("aria-expanded", "true")
    expect(getDisclosurePanel(helpBtn)).toBeInTheDocument()

    // Mouse sai — tooltip permanece (sticky via click).
    fireEvent.mouseLeave(helpBtn)
    expect(helpBtn).toHaveAttribute("aria-expanded", "true")
  })
})

// ── Fase 1.3: dropdown type_cast dinâmico ────────────────────────────────────

// Há dois selects de cast (pre_cast e type_cast) — pega o de type_cast pelo
// rótulo associado, como um leitor de tela faz.
function typeCastTrigger(): HTMLElement {
  const label = screen.getAllByText("type_cast").find((el) => el.tagName === "LABEL")
  expect(label).toBeDefined()
  const id = label!.getAttribute("for")!
  return document.getElementById(id) as HTMLElement
}

describe("RuleRow — type_cast dropdown dinâmico", () => {
  afterEach(() => {
    // Restaura mock padrão após cada teste que o modifica.
    mockedUseTypeCasts.mockReturnValue({
      data: [
        { name: "epoch_to_iso", description: "Epoch ms para ISO 8601", signature: "epoch_to_iso(ts: int) -> str" },
        { name: "iso_to_epoch", description: "ISO 8601 para epoch ms", signature: "iso_to_epoch(ts: str) -> int" },
        { name: "to_bool", description: "Coerce para bool", signature: "to_bool(value: any) -> bool" },
        { name: "to_int", description: "Coerce para inteiro", signature: "to_int(value: any) -> int" },
        { name: "to_str", description: "Coerce para string", signature: "to_str(value: any) -> str" },
      ],
      loading: false,
      error: null,
    })
  })

  it("renderiza opções dinamicamente após resolução do hook", async () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // Abre o dropdown clicando no trigger do Select de type_cast.
    // Identifica o trigger pelo aria-haspopup="listbox" (único no componente).
    const typecastTrigger = typeCastTrigger()
    expect(typecastTrigger).toBeDefined()
    fireEvent.click(typecastTrigger)

    // Opções dinâmicas devem aparecer no listbox.
    await waitFor(() => {
      expect(screen.getByRole("option", { name: "Nenhum" })).toBeInTheDocument()
      expect(screen.getByRole("option", { name: "iso_to_epoch" })).toBeInTheDocument()
      expect(screen.getByRole("option", { name: "epoch_to_iso" })).toBeInTheDocument()
      expect(screen.getByRole("option", { name: "to_str" })).toBeInTheDocument()
    })
  })

  it("regra existente com type_cast 'epoch_to_iso' continua sendo exibida no select e no badge", () => {
    const ruleWithCast: MappingRule = { target: "ts", source: "timestamp", type_cast: "epoch_to_iso" }
    render(
      <RuleRow
        rule={ruleWithCast}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // O trigger do Select deve exibir o nome do cast atual como texto.
    const selectTrigger = typeCastTrigger()
    expect(selectTrigger).toHaveTextContent("epoch_to_iso")

    // Badge no header compacto (pode haver múltiplas ocorrências do texto — usa getAllByText).
    expect(screen.getAllByText("epoch_to_iso").length).toBeGreaterThanOrEqual(1)
  })

  it("R3-6.4: badge de type_cast do header compacto (modo edit) não usa violeta decorativo", () => {
    const ruleWithCast: MappingRule = { target: "ts", source: "timestamp", type_cast: "epoch_to_iso" }
    render(
      <RuleRow
        rule={ruleWithCast}
        mode="edit"
        {...editProps()}
        expanded={false}
        onToggleExpand={vi.fn()}
      />,
    )

    // O texto aparece 2x: no trigger do Select (button) e no Badge (span) do
    // header compacto — isola o `<span>` pra testar a classe do Badge.
    const occurrences = screen.getAllByText("epoch_to_iso")
    const badge = occurrences.find((el) => el.tagName === "SPAN")!
    expect(badge).toBeDefined()
    // R3-6.4: violeta (`bg-primary-100`) é o estágio "normalizado" do
    // pipeline — o chip de type_cast é metadado de configuração, não sinal
    // de dado. Badge neutro (contorno), sem cor de estado.
    expect(badge.className).not.toMatch(/bg-primary-100/)
    expect(badge.className).toMatch(/border-border/)
  })

  it("estado loading: dropdown desabilitado, exibe texto 'Carregando...'", () => {
    mockedUseTypeCasts.mockReturnValue({ data: null, loading: true, error: null })

    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // O Select trigger está desabilitado e o texto do placeholder é "Carregando..."
    const selectTrigger = typeCastTrigger()
    expect(selectTrigger).toBeDisabled()
    expect(selectTrigger).toHaveTextContent("Carregando...")
  })

  it("estado error: dropdown desabilitado, exibe texto 'Erro ao carregar'", () => {
    mockedUseTypeCasts.mockReturnValue({ data: null, loading: false, error: new Error("500") })

    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    const selectTrigger = typeCastTrigger()
    expect(selectTrigger).toBeDisabled()
    expect(selectTrigger).toHaveTextContent("Erro ao carregar")
  })

  it("selecionar uma opção dispara onChange com o nome do cast", async () => {
    const onChange = vi.fn()
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    // Abre o dropdown — identifica o trigger pelo aria-haspopup="listbox"
    const selectTrigger = typeCastTrigger()
    fireEvent.click(selectTrigger)

    // Clica em "to_int"
    await waitFor(() => screen.getByRole("option", { name: "to_int" }))
    fireEvent.click(screen.getByRole("option", { name: "to_int" }))

    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ type_cast: "to_int" }),
    )
  })

  it("selecionar 'Nenhum' emite type_cast=null", async () => {
    const onChange = vi.fn()
    const ruleWithCast: MappingRule = { target: "x", source: "x", type_cast: "to_str" }
    render(
      <RuleRow
        rule={ruleWithCast}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )

    const selectTrigger = typeCastTrigger()
    fireEvent.click(selectTrigger)

    await waitFor(() => screen.getByRole("option", { name: "Nenhum" }))
    fireEvent.click(screen.getByRole("option", { name: "Nenhum" }))

    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ type_cast: null }),
    )
  })

  it("editor não crasha quando error=true e rule tem type_cast definido", () => {
    mockedUseTypeCasts.mockReturnValue({ data: null, loading: false, error: new Error("fetch failed") })
    const ruleWithCast: MappingRule = { target: "ts", source: "ts", type_cast: "iso_to_epoch" }

    expect(() =>
      render(
        <RuleRow
          rule={ruleWithCast}
          mode="edit"
          {...editProps()}
          expanded={true}
          onToggleExpand={vi.fn()}
        />,
      ),
    ).not.toThrow()
  })
})

// ── Fase 3.3: array_builder dispatch ─────────────────────────────────────────

import type { ArrayBuilderRule } from "@/types"

const ARRAY_BUILDER_RULE: ArrayBuilderRule = {
  target: "normalized.observables",
  kind: "array_builder",
  items: [
    { name: "src_ip", type: "IP Address", type_id: 2, source: "data.clientIp" },
  ],
  skip_null: true,
}

describe("RuleRow — array_builder kind (view mode)", () => {
  it("renderiza o chip 'array_builder (1 item)' em view mode", () => {
    render(<RuleRow rule={ARRAY_BUILDER_RULE} mode="view" />)
    expect(screen.getByTestId("array-builder-chip")).toBeInTheDocument()
    expect(screen.getByTestId("array-builder-chip")).toHaveTextContent("array_builder (1 item)")
  })

  it("NOT renderiza o editor scalar em view mode para array_builder", () => {
    render(<RuleRow rule={ARRAY_BUILDER_RULE} mode="view" />)
    // Em view mode não há body expandível para array_builder — sem ArrayBuilderEditor
    expect(screen.queryByTestId("array-builder-editor")).not.toBeInTheDocument()
  })

  it("target aparece no header", () => {
    render(<RuleRow rule={ARRAY_BUILDER_RULE} mode="view" />)
    expect(screen.getByText("normalized.observables")).toBeInTheDocument()
  })
})

describe("RuleRow — array_builder kind (edit mode)", () => {
  it("em edit mode colapsado exibe chip array_builder no header", () => {
    render(
      <RuleRow
        rule={ARRAY_BUILDER_RULE}
        mode="edit"
        {...editProps()}
        expanded={false}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByTestId("array-builder-chip")).toBeInTheDocument()
  })

  it("em edit mode expandido renderiza ArrayBuilderEditor (não scalar editor)", () => {
    render(
      <RuleRow
        rule={ARRAY_BUILDER_RULE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByTestId("array-builder-editor")).toBeInTheDocument()
    // Não deve ter nenhum tooltip de campo scalar como "source (JMESPath)"
    expect(screen.queryByRole("button", { name: /ajuda: source \(jmespath\)/i })).not.toBeInTheDocument()
  })

  it("botão de remover está presente no header do array_builder", () => {
    render(
      <RuleRow
        rule={ARRAY_BUILDER_RULE}
        mode="edit"
        {...editProps()}
        expanded={false}
        onToggleExpand={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId("rule-actions"))
    expect(screen.getByTestId("rule-actions-delete")).toHaveTextContent("Excluir regra")
  })

  it("array_builder com 0 items exibe '0 item' no chip", () => {
    const emptyRule: ArrayBuilderRule = {
      target: "normalized.observables",
      kind: "array_builder",
      items: [],
    }
    render(
      <RuleRow
        rule={emptyRule}
        mode="edit"
        {...editProps()}
        expanded={false}
        onToggleExpand={vi.fn()}
      />,
    )
    // CLDR pluraliza "pt" (não "pt-BR") com categoria "one" para n=0 (i18next _one).
    expect(screen.getByTestId("array-builder-chip")).toHaveTextContent("array_builder (0 item)")
  })
})

describe("RuleRow — scalar rule (backward compat)", () => {
  it("scalar rule sem kind renderiza editor scalar normalmente", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByRole("button", { name: /ajuda: target/i })).toBeInTheDocument()
    expect(screen.queryByTestId("array-builder-editor")).not.toBeInTheDocument()
    expect(screen.queryByTestId("array-builder-chip")).not.toBeInTheDocument()
  })

  it("scalar rule com kind='scalar' (explicito) também renderiza editor scalar", () => {
    const explicitScalar: MappingRule = { target: "x", source: "y", kind: "scalar" }
    render(
      <RuleRow
        rule={explicitScalar}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByRole("button", { name: /ajuda: target/i })).toBeInTheDocument()
    expect(screen.queryByTestId("array-builder-editor")).not.toBeInTheDocument()
  })
})

// ── Fase 4.1b: checkbox expected_always_default ───────────────────────────────

describe("RuleRow — expected_always_default checkbox (scalar, edit mode)", () => {
  it("renderiza o checkbox 'valor padrão intencional' em scalar edit mode expandido", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    expect(checkbox).toBeInTheDocument()
  })

  it("checkbox começa desmarcado quando expected_always_default é undefined", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    expect(checkbox).not.toBeChecked()
  })

  it("checkbox começa marcado quando expected_always_default=true na regra", () => {
    const ruleWithFlag: MappingRule = { target: "event.action", source: "action", expected_always_default: true }
    render(
      <RuleRow
        rule={ruleWithFlag}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    expect(checkbox).toBeChecked()
  })

  it("marcar o checkbox emite onChange com expected_always_default: true", () => {
    const onChange = vi.fn()
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    fireEvent.click(checkbox)
    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ expected_always_default: true }),
    )
  })

  it("desmarcar o checkbox emite onChange com expected_always_default: false", () => {
    const onChange = vi.fn()
    const ruleWithFlag: MappingRule = { target: "event.action", source: "action", expected_always_default: true }
    render(
      <RuleRow
        rule={ruleWithFlag}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    fireEvent.click(checkbox)
    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ expected_always_default: false }),
    )
  })

  it("checkbox tem associação explícita via htmlFor (label clicável)", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    // Queremos um label que wraps ou está associado ao checkbox
    const checkbox = screen.getByRole("checkbox", { name: /valor padrão intencional/i })
    const checkboxId = checkbox.getAttribute("id")
    expect(checkboxId).toBeTruthy()
    const label = document.querySelector(`label[for="${checkboxId}"]`)
    expect(label).not.toBeNull()
  })

  it("NÃO renderiza o checkbox 'valor padrão intencional' em array_builder mode", () => {
    render(
      <RuleRow
        rule={ARRAY_BUILDER_RULE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.queryByRole("checkbox", { name: /valor padrão intencional/i })).not.toBeInTheDocument()
  })
})

// ── Fase 2.3: campo when — WhenPredicateBuilder integrado ─────────────────────

describe("RuleRow — campo when (scalar, edit mode)", () => {
  it("renderiza a seção 'Condição (when)' em scalar edit mode expandido", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByRole("button", { name: /ajuda: condição \(when\)/i })).toBeInTheDocument()
  })

  it("exibe botão 'Adicionar condição' quando regra não tem when", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByTestId("when-add-condition")).toBeInTheDocument()
  })

  it("exibe builder preenchido quando regra tem when: { exists: 'x.y' }", () => {
    const ruleWithWhen: MappingRule = {
      target: "event.action",
      source: "action",
      when: { exists: "x.y" },
    }
    render(
      <RuleRow
        rule={ruleWithWhen}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.getByTestId("when-predicate-builder")).toBeInTheDocument()
    expect(screen.getByTestId("when-exists-source")).toHaveValue("x.y")
  })

  it("adicionar condição (when: null → exists) emite onChange com when.exists=''", () => {
    const onChange = vi.fn()
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId("when-add-condition"))
    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ when: { exists: "" } }),
    )
  })

  it("alterar operador para 'equals' emite onChange com when.equals", () => {
    const onChange = vi.fn()
    const ruleWithWhen: MappingRule = {
      target: "event.action",
      source: "action",
      when: { exists: "x.y" },
    }
    render(
      <RuleRow
        rule={ruleWithWhen}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    // Encontra o trigger do Select dentro do WhenPredicateBuilder via testid do container
    const whenBuilder = screen.getByTestId("when-predicate-builder")
    const opTrigger = Array.from(whenBuilder.querySelectorAll("button")).find(
      (btn) => btn.getAttribute("aria-haspopup") === "listbox",
    )!
    fireEvent.click(opTrigger)
    fireEvent.click(screen.getByRole("option", { name: /equals/i }))
    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ when: { equals: { source: "", value: "" } } }),
    )
  })

  it("remover condição emite onChange com chave when AUSENTE (não null)", () => {
    const onChange = vi.fn()
    const ruleWithWhen: MappingRule = {
      target: "event.action",
      source: "action",
      when: { exists: "x.y" },
    }
    render(
      <RuleRow
        rule={ruleWithWhen}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByTestId("when-remove-condition"))
    const [, updatedRule] = onChange.mock.calls[0]
    // when deve estar AUSENTE, não null
    expect(updatedRule).not.toHaveProperty("when")
  })

  it("salvar com when: { exists: 'data.action' } inclui campo when no payload", () => {
    const onChange = vi.fn()
    const ruleWithWhen: MappingRule = {
      target: "event.action",
      source: "action",
      when: { exists: "data.action" },
    }
    render(
      <RuleRow
        rule={ruleWithWhen}
        mode="edit"
        {...editProps({ onChange })}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    // Altera source para triggerar onChange com a estrutura completa
    fireEvent.change(screen.getByTestId("when-exists-source"), {
      target: { value: "data.action.updated" },
    })
    expect(onChange).toHaveBeenCalledWith(
      0,
      expect.objectContaining({ when: { exists: "data.action.updated" } }),
    )
  })

  it("NÃO renderiza seção 'when' em array_builder mode", () => {
    render(
      <RuleRow
        rule={ARRAY_BUILDER_RULE}
        mode="edit"
        {...editProps()}
        expanded={true}
        onToggleExpand={vi.fn()}
      />,
    )
    expect(screen.queryByRole("button", { name: /ajuda: condição \(when\)/i })).not.toBeInTheDocument()
  })
})

// ── Revisão de UI/UX: literais tipados, value_map inválido, ações ──────────────

import { DraftFieldErrorsContext, createDraftFieldErrorsStore } from "@/components/mappings/draftFieldErrors"
import { ruleIdOf } from "@/lib/mappingRuleIds"

describe("RuleRow — default/const tipados", () => {
  it("default numérico continua número ao editar (2005 não vira \"2005\")", () => {
    const onChange = vi.fn()
    render(
      <RuleRow
        rule={{ target: "class_uid", source: "x", default: 2005 }}
        mode="edit"
        {...editProps({ onChange })}
        expanded
        onToggleExpand={vi.fn()}
      />,
    )
    const input = screen.getByTestId("rule-default-input")
    expect(input).toHaveValue("2005")
    fireEvent.change(input, { target: { value: "2006" } })
    expect(onChange).toHaveBeenLastCalledWith(0, expect.objectContaining({ default: 2006 }))
  })

  it("número inválido no default não emite e mostra erro", () => {
    const onChange = vi.fn()
    render(
      <RuleRow
        rule={{ target: "class_uid", source: "x", default: 1 }}
        mode="edit"
        {...editProps({ onChange })}
        expanded
        onToggleExpand={vi.fn()}
      />,
    )
    fireEvent.change(screen.getByTestId("rule-default-input"), { target: { value: "12abc" } })
    expect(onChange).not.toHaveBeenCalled()
    expect(screen.getByTestId("rule-default-input")).toHaveAttribute("aria-invalid", "true")
  })
})

describe("RuleRow — value_map inválido bloqueia o salvar", () => {
  it("JSON inválido fica no campo, não emite e registra erro no store do rascunho", () => {
    const store = createDraftFieldErrorsStore()
    const onChange = vi.fn()
    const rule: MappingRule = { target: "sev", source: "s", value_map: { a: 1 } }
    const rid = ruleIdOf(rule)
    render(
      <DraftFieldErrorsContext.Provider value={store}>
        <RuleRow rule={rule} mode="edit" {...editProps({ onChange })} expanded onToggleExpand={vi.fn()} />
      </DraftFieldErrorsContext.Provider>,
    )
    const field = screen.getByDisplayValue(/"a": 1/)
    fireEvent.change(field, { target: { value: '{"a": ' } })
    expect(onChange).not.toHaveBeenCalled()
    expect(field).toHaveValue('{"a": ')
    expect(store.get(`${rid}:value_map`)?.message).toBeTruthy()
    // JSON válido limpa o erro e emite
    fireEvent.change(field, { target: { value: '{"a": 2}' } })
    expect(store.get(`${rid}:value_map`)).toBeUndefined()
    expect(onChange).toHaveBeenLastCalledWith(0, expect.objectContaining({ value_map: { a: 2 } }))
  })

  it("linha recolhida com erro pendente mostra o marcador de inválido", () => {
    const store = createDraftFieldErrorsStore()
    const rule: MappingRule = { target: "sev", source: "s" }
    const rid = ruleIdOf(rule)
    store.set(`${rid}:value_map`, { text: "{", message: "x", label: "value_map de sev" })
    render(
      <DraftFieldErrorsContext.Provider value={store}>
        <RuleRow rule={rule} mode="edit" {...editProps()} expanded={false} onToggleExpand={vi.fn()} />
      </DraftFieldErrorsContext.Provider>,
    )
    expect(screen.getByTestId("rule-invalid-marker")).toBeInTheDocument()
  })
})

describe("RuleRow — menu de ações e atalhos", () => {
  it("menu emite a ação escolhida", () => {
    const onAction = vi.fn()
    render(<RuleRow rule={RULE_SIMPLE} mode="edit" {...editProps({ onAction })} />)
    fireEvent.click(screen.getByTestId("rule-actions"))
    fireEvent.click(screen.getByTestId("rule-actions-duplicate"))
    expect(onAction).toHaveBeenCalledWith(0, "duplicate")
  })

  it("atalhos de teclado no cabeçalho: Alt+↓, Alt+Shift+↑, Alt+D, Delete", () => {
    const onAction = vi.fn()
    render(<RuleRow rule={RULE_SIMPLE} mode="edit" {...editProps({ onAction })} />)
    const header = screen.getByTestId("rule-toggle")
    fireEvent.keyDown(header, { key: "ArrowDown", altKey: true })
    fireEvent.keyDown(header, { key: "ArrowUp", altKey: true, shiftKey: true })
    fireEvent.keyDown(header, { key: "d", altKey: true })
    fireEvent.keyDown(header, { key: "Delete" })
    expect(onAction.mock.calls.map((c) => c[1])).toEqual(["moveDown", "moveTop", "duplicate", "delete"])
  })

  it("ação desabilitada (vizinho oculto pelo filtro) não dispara pelo atalho", () => {
    const onAction = vi.fn()
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        {...editProps({ onAction, disabledActions: { moveUp: "Já é a primeira" } })}
      />,
    )
    fireEvent.keyDown(screen.getByTestId("rule-toggle"), { key: "ArrowUp", altKey: true })
    expect(onAction).not.toHaveBeenCalled()
  })

  it("nomes acessíveis únicos: seleção e ações levam target e posição", () => {
    render(
      <RuleRow
        rule={RULE_SIMPLE}
        mode="edit"
        position={7}
        {...editProps({ onSelectChange: vi.fn(), selected: false })}
      />,
    )
    expect(screen.getByRole("checkbox", { name: /event\.action.*7/ })).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Ações da regra event.action (posição 7)" })).toBeInTheDocument()
  })
})

describe("RuleRow — fallback_source", () => {
  it("uma linha por caminho vira array; vazio remove a chave", () => {
    const onChange = vi.fn()
    const { container } = render(
      <RuleRow rule={{ target: "t", source: "a" }} mode="edit" {...editProps({ onChange })} expanded onToggleExpand={vi.fn()} />,
    )
    const field = container.querySelector('textarea[id$="-fallback"]') as HTMLTextAreaElement
    expect(field).not.toBeNull()
    fireEvent.change(field, { target: { value: "data.b\n\n data.c " } })
    expect(onChange).toHaveBeenLastCalledWith(0, expect.objectContaining({ fallback_source: ["data.b", "data.c"] }))
  })
})
