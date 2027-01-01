import { useMemo } from "react"
import { useTranslation } from "react-i18next"
import type { JsonSchema, JsonSchemaProperty } from "@/types"
import type { EnricherCatalogItem } from "@/services/api"

/**
 * Textos do catálogo no idioma da tela.
 *
 * O registry do servidor é a fonte dos enrichers e escreve em português. A
 * tradução é por ID e cai no texto do servidor: um enricher novo aparece na
 * tela sem tocar o frontend, só que em português até alguém traduzir.
 */

/** Convenção do backend para campo de valores fixos: `"ip | domain | url"`. */
const CHOICES = /^\s*[\w-]+(\s*\|\s*[\w-]+)+\s*$/

function slug(text: string): string {
  return text
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_|_$/g, "")
}

export interface CatalogText {
  label: (enricher: EnricherCatalogItem) => string
  description: (enricher: EnricherCatalogItem) => string
  category: (category: string) => string
  /** Explicação de um campo que o enricher devolve. */
  output: (field: string, fallback: string) => string
  keyKind: (kind: string) => string
  /** Esquema com rótulo, ajuda e escolhas legíveis para o formulário. */
  schema: (schema: JsonSchema) => JsonSchema
  /** Rótulo de um valor de escolha (`auth_mode: bearer`). */
  choice: (field: string, value: string) => string
}

export function useCatalogText(): CatalogText {
  const { t } = useTranslation("enrichment")
  return useMemo<CatalogText>(() => {
    const text = (key: string, fallback: string) => t(key, { defaultValue: fallback })
    return {
      label: (e) => text(`catalog.items.${e.name}.label`, e.label),
      description: (e) => text(`catalog.items.${e.name}.description`, e.description),
      category: (c) => text(`catalog.categories.${slug(c)}`, c),
      output: (field, fallback) => text(`catalog.outputs.${field}`, fallback),
      keyKind: (kind) => text(`keyKinds.${kind}`, kind),
      choice: (field, value) => text(`catalog.choices.${field}.${value}`, value),
      schema: (schema) => {
        const properties: Record<string, JsonSchemaProperty> = {}
        for (const [key, prop] of Object.entries(schema.properties ?? {})) {
          const described = typeof prop.description === "string" ? prop.description : ""
          const choices =
            prop.type === "string" && !prop.enum && CHOICES.test(described)
              ? described.split("|").map((c) => c.trim())
              : null
          properties[key] = {
            ...prop,
            title: text(`catalog.fields.${key}.label`, (prop.title as string) || key),
            description:
              text(`catalog.fields.${key}.hint`, choices ? "" : described) || undefined,
            ...(choices ? { enum: choices } : {}),
          }
        }
        return { ...schema, properties }
      },
    }
  }, [t])
}
