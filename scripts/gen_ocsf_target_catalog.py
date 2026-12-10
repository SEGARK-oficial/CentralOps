"""Gera frontend/src/data/ocsfTargetCatalog.ts a partir dos mappings de fábrica.

Uso (na raiz do repo):
    python scripts/gen_ocsf_target_catalog.py \\
        backend/app/collectors/normalize/defaults \\
        backend/app/collectors/normalize/ocsf/schemas/1.8.0/manifest.json \\
        frontend/src/data/ocsfTargetCatalog.ts

Rode quando frontend/src/data/__tests__/ocsfTargetCatalog.test.ts acusar um
target de fábrica fora do catálogo.
"""
import collections
import glob
import json
import os
import sys

defaults_dir, manifest_path, out_path = sys.argv[1], sys.argv[2], sys.argv[3]

counter = collections.Counter()
files = sorted(glob.glob(os.path.join(defaults_dir, "*.json")))
for f in files:
    d = json.load(open(f))
    rules = d if isinstance(d, list) else d.get("rules", [])
    for t in sorted({r["target"] for r in rules}):
        counter[t] += 1

manifest = json.load(open(manifest_path))
classes = {int(k): v["name"] for k, v in manifest["classes"].items()}

items = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
lines = []
lines.append("/**")
lines.append(" * ocsfTargetCatalog — catálogo de caminhos OCSF de destino (`target`) usados")
lines.append(" * pelos mappings de fábrica do produto, com quantos mappings escrevem em cada um.")
lines.append(" *")
lines.append(" * GERADO a partir de `backend/app/collectors/normalize/defaults/*.json` (a fonte")
lines.append(" * real do que o produto emite em OCSF 1.8) — não edite à mão. O teste")
lines.append(" * `src/data/__tests__/ocsfTargetCatalog.test.ts` falha se um mapping de fábrica")
lines.append(" * passar a escrever num target fora deste catálogo; regenere com")
lines.append(" * `python scripts/gen_ocsf_target_catalog.py` (uso no cabeçalho do script).")
lines.append(" *")
lines.append(f" * {len(files)} mappings, {len(items)} caminhos distintos.")
lines.append(" */")
lines.append("")
lines.append("export interface OcsfTargetEntry {")
lines.append("  path: string")
lines.append("  /** Quantos mappings de fábrica escrevem neste caminho. */")
lines.append("  mappings: number")
lines.append("}")
lines.append("")
lines.append("export const OCSF_TARGET_CATALOG: ReadonlyArray<OcsfTargetEntry> = [")
for path, n in items:
    lines.append(f"  {{ path: {json.dumps(path)}, mappings: {n} }},")
lines.append("]")
lines.append("")
lines.append("/** Nomes das classes OCSF 1.8 emitidas pelo produto (manifest vendorado do backend). */")
lines.append("export const OCSF_CLASS_NAMES: Readonly<Record<number, string>> = {")
for uid in sorted(classes):
    lines.append(f"  {uid}: {json.dumps(classes[uid])},")
lines.append("}")
lines.append("")
lines.append("/** \"2004 · Detection Finding\" (ou só o número, se a classe não estiver no manifest). */")
lines.append("export function ocsfClassLabel(uid: number | null | undefined): string | null {")
lines.append("  if (uid == null) return null")
lines.append("  const name = OCSF_CLASS_NAMES[uid]")
lines.append("  return name ? `${uid} · ${name}` : String(uid)")
lines.append("}")
lines.append("")
open(out_path, "w").write("\n".join(lines))
print(len(files), len(items))
