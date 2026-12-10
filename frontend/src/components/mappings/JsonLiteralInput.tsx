/**
 * JsonLiteralInput — campo de valor literal com TIPO visível e editável
 * (Texto, Número, Booleano, Nulo, Lista/objeto JSON e, se opcional, "Sem valor").
 *
 * Substitui o `<Input value={String(x)}>` que convertia 2005 em "2005" ao editar
 * `const`/`default`. O valor só sobe para a regra quando é válido para o tipo;
 * texto inválido fica no campo, com erro no próprio campo, e é registrado em
 * `draftFieldErrors` (bloqueia o salvar enquanto existir).
 */

import type React from "react"
import { useEffect, useId, useState } from "react"
import { useTranslation } from "react-i18next"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"
import { Textarea } from "@/components/ui/Textarea/Textarea"
import {
  coerceLiteral,
  formatLiteral,
  literalTypeOf,
  parseLiteral,
  type LiteralType,
} from "@/lib/jsonLiteral"
import { useDraftFieldError } from "@/components/mappings/draftFieldErrors"

type EditorType = LiteralType | "unset"

export interface JsonLiteralInputProps {
  /** id do campo de valor (para `<label htmlFor>`). */
  id: string
  /** Nome do campo, para os nomes acessíveis ("Tipo de default"). */
  fieldLabel: string
  /** Valor atual; `undefined` = sem valor (só quando `optional`). */
  value: unknown
  /** Oferece "Sem valor" (a chave sai da regra). */
  optional?: boolean
  onChange: (value: unknown) => void
  /** Chave no store de erros do rascunho (`${ruleId}:default`). */
  errorKey: string
  /** Rótulo para o resumo de erros ("default de normalized.x"). */
  errorLabel: string
  placeholder?: string
  "data-testid"?: string
  /** data-testid do campo de valor (texto/número/JSON). */
  inputTestId?: string
}

function sameValue(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b)
}

export const JsonLiteralInput: React.FC<JsonLiteralInputProps> = ({
  id,
  fieldLabel,
  value,
  optional = false,
  onChange,
  errorKey,
  errorLabel,
  placeholder,
  "data-testid": testId,
  inputTestId,
}) => {
  const { t } = useTranslation("mappings")
  const uid = useId()
  const errorId = `${uid}-error`
  const [fieldError, setFieldError] = useDraftFieldError(errorKey)

  const valueType: EditorType = value === undefined ? (optional ? "unset" : "string") : literalTypeOf(value)
  const [type, setType] = useState<EditorType>(() => (fieldError?.meta as EditorType | undefined) ?? valueType)
  const [text, setText] = useState<string>(() =>
    fieldError ? fieldError.text : valueType === "unset" ? "" : formatLiteral(value, valueType),
  )

  // Valor mudou por fora (desfazer, ação em lote, importação): ressincroniza o
  // campo — a menos que o texto local já represente esse mesmo valor ou haja
  // edição inválida pendente.
  useEffect(() => {
    if (fieldError) return
    if (type !== "unset") {
      const parsed = parseLiteral(text, type)
      if (parsed.ok && sameValue(parsed.value, value) && literalTypeOf(value) === type) return
    } else if (value === undefined) {
      return
    }
    setType(valueType)
    setText(valueType === "unset" ? "" : formatLiteral(value, valueType))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value])

  const commit = (nextType: EditorType, nextText: string) => {
    if (nextType === "unset") {
      setFieldError(undefined)
      onChange(undefined)
      return
    }
    const parsed = parseLiteral(nextText, nextType)
    if (parsed.ok) {
      setFieldError(undefined)
      onChange(parsed.value)
    } else {
      setFieldError({
        text: nextText,
        meta: nextType,
        label: errorLabel,
        message: t(`literalInput.errors.${parsed.error}`),
      })
    }
  }

  const handleTypeChange = (raw: string | number | (string | number)[]) => {
    const nextType = String(raw) as EditorType
    setType(nextType)
    if (nextType === "unset") {
      setText("")
      commit("unset", "")
      return
    }
    const base = type === "unset" ? undefined : (() => {
      const parsed = parseLiteral(text, type)
      return parsed.ok ? parsed.value : text
    })()
    const coerced = coerceLiteral(base, nextType)
    // Texto que não é número (ou valor sem equivalente numérico): o campo
    // mostra o que havia + o erro, em vez de gravar 0 em silêncio.
    const nextText =
      nextType === "number" && coerced === undefined
        ? typeof base === "string"
          ? base
          : ""
        : formatLiteral(coerced, nextType)
    setText(nextText)
    commit(nextType, nextText)
  }

  const handleTextChange = (nextText: string) => {
    setText(nextText)
    commit(type, nextText)
  }

  const typeOptions = [
    ...(optional ? [{ value: "unset", label: t("literalInput.types.unset") }] : []),
    { value: "string", label: t("literalInput.types.string") },
    { value: "number", label: t("literalInput.types.number") },
    { value: "boolean", label: t("literalInput.types.boolean") },
    { value: "null", label: t("literalInput.types.null") },
    { value: "json", label: t("literalInput.types.json") },
  ]

  const error = fieldError?.message
  const describedBy = error ? errorId : undefined

  return (
    <div className="flex flex-col gap-1.5" data-testid={testId}>
      <div className="flex flex-wrap items-start gap-2">
        <div className="w-44 shrink-0">
          <Select
            size="sm"
            options={typeOptions}
            value={type}
            onValueChange={handleTypeChange}
            aria-label={t("literalInput.typeAriaLabel", { field: fieldLabel })}
            data-testid={testId ? `${testId}-type` : undefined}
          />
        </div>
        <div className="min-w-[10rem] flex-1">
          {type === "string" && (
            <Input
              id={id}
              value={text}
              onChange={(e) => handleTextChange(e.target.value)}
              placeholder={placeholder}
              aria-invalid={error ? true : undefined}
              aria-describedby={describedBy}
              className="w-full font-mono"
              data-testid={inputTestId}
            />
          )}
          {type === "number" && (
            <Input
              id={id}
              inputMode="decimal"
              value={text}
              onChange={(e) => handleTextChange(e.target.value)}
              placeholder="0"
              aria-invalid={error ? true : undefined}
              aria-describedby={describedBy}
              className="w-full font-mono tabular-nums"
              data-testid={inputTestId}
            />
          )}
          {type === "boolean" && (
            <Select
              id={id}
              size="sm"
              options={[
                { value: "true", label: "true" },
                { value: "false", label: "false" },
              ]}
              value={text === "true" ? "true" : "false"}
              onValueChange={(v) => handleTextChange(String(v))}
              aria-label={t("literalInput.booleanAriaLabel", { field: fieldLabel })}
            />
          )}
          {type === "null" && (
            <p id={id} className="flex h-8 items-center font-mono text-sm text-text-secondary">
              null
            </p>
          )}
          {type === "unset" && (
            <p id={id} className="flex h-8 items-center text-sm text-text-secondary">
              {t("literalInput.unsetHint")}
            </p>
          )}
          {type === "json" && (
            <Textarea
              id={id}
              rows={3}
              value={text}
              onChange={(e) => handleTextChange(e.target.value)}
              placeholder='["a", "b"]'
              aria-invalid={error ? true : undefined}
              aria-describedby={describedBy}
              className="font-mono text-xs"
              data-testid={inputTestId}
            />
          )}
        </div>
      </div>
      {error && (
        <p id={errorId} className="text-xs text-danger-600" role="alert">
          {error}
        </p>
      )}
    </div>
  )
}

export default JsonLiteralInput
