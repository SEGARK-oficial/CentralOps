/**
 * Sincronia do catálogo de targets OCSF (autocomplete do editor) com os
 * mappings de fábrica do backend. Se um mapping de fábrica passar a escrever
 * num target fora do catálogo, regenere `src/data/ocsfTargetCatalog.ts`.
 *
 * Lê `backend/app/collectors/normalize/defaults/*.json` do monorepo; quando o
 * frontend roda isolado (sem o backend ao lado), o teste de sincronia é pulado.
 */

import { existsSync, readdirSync, readFileSync } from "node:fs"
import { join } from "node:path"
import { describe, it, expect } from "vitest"
import { OCSF_TARGET_CATALOG, ocsfClassLabel } from "@/data/ocsfTargetCatalog"

const DEFAULTS_DIR = join(process.cwd(), "..", "backend", "app", "collectors", "normalize", "defaults")
const hasBackend = existsSync(DEFAULTS_DIR)

function factoryTargets(): Set<string> {
  const targets = new Set<string>()
  for (const file of readdirSync(DEFAULTS_DIR).filter((f) => f.endsWith(".json"))) {
    const parsed = JSON.parse(readFileSync(join(DEFAULTS_DIR, file), "utf8")) as unknown
    const rules = Array.isArray(parsed) ? parsed : ((parsed as { rules?: unknown[] }).rules ?? [])
    for (const rule of rules as Array<{ target?: string }>) {
      if (rule.target) targets.add(rule.target)
    }
  }
  return targets
}

describe("ocsfTargetCatalog", () => {
  it("não tem caminhos duplicados e todos começam por normalized.", () => {
    const paths = OCSF_TARGET_CATALOG.map((e) => e.path)
    expect(new Set(paths).size).toBe(paths.length)
    expect(paths.every((p) => p.startsWith("normalized."))).toBe(true)
  })

  it("rótulo da classe OCSF", () => {
    expect(ocsfClassLabel(2004)).toBe("2004 · Detection Finding")
    expect(ocsfClassLabel(999999)).toBe("999999")
    expect(ocsfClassLabel(null)).toBeNull()
  })

  it.skipIf(!hasBackend)("cobre todo target escrito pelos mappings de fábrica", () => {
    const catalog = new Set(OCSF_TARGET_CATALOG.map((e) => e.path))
    const missing = [...factoryTargets()].filter((t) => !catalog.has(t)).sort()
    expect(missing).toEqual([])
  })
})
