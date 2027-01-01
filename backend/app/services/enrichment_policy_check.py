"""Problemas de uma política de enriquecimento, com código, campo e três idiomas.

O compilador (``collectors.enrich.dsl``) decide se uma regra é válida e continua
sendo a única autoridade sobre isso. O que ele devolve é uma frase técnica em
português com um caminho interno (``enrichment[4].outputs[0]``). Aqui a frase
vira um problema que a tela consegue posicionar: qual regra, qual campo, qual
motivo, no idioma de quem pediu.

O reconhecimento é por texto de propósito: reescrever as regras do compilador
aqui criaria uma segunda verdade. Uma frase que este módulo não conhece continua
sendo recusada, com a razão original dentro da mensagem genérica, e os testes
compilam cada caso de verdade para que uma frase renomeada apareça no CI.
"""

from __future__ import annotations

import re
import dataclasses
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from ..collectors.enrich import registry as enrich_registry
from ..collectors.enrich.contract import EnrichmentConfigError
from ..collectors.enrich.dsl import MAX_RULES, CompiledPolicy, compile_policy
from . import enrichment_inheritance as inheritance

Texts = Tuple[str, str, str]

#: Os enrichers de tabela do cliente. Reconhecidos pelo prefixo para que uma
#: tabela nova no catálogo entre na régua sem editar este arquivo.
_TABLE_PREFIX = "table_"


def uses_table(enricher: str) -> bool:
    return str(enricher or "").startswith(_TABLE_PREFIX)


@dataclasses.dataclass(frozen=True)
class PolicyProblem:
    code: str
    reason: str
    texts: Texts
    field: Optional[str] = None
    rule_index: Optional[int] = None
    rule: Optional[str] = None
    params: Mapping[str, Any] = dataclasses.field(default_factory=dict)

    def message(self, locale: str) -> str:
        pt, en, es = self.texts
        text = {"pt": pt, "en": en, "es": es}.get(locale, pt)
        values = {"rule": self.rule or "?", **self.params}
        try:
            return text.format(**values)
        except (KeyError, IndexError, ValueError):
            return text

    def as_dict(self, locale: str) -> Dict[str, Any]:
        return {
            "code": self.code,
            "reason": self.reason,
            "field": self.field,
            "rule_index": self.rule_index,
            "rule": self.rule,
            "message": self.message(locale),
        }


# ── frases do compilador → motivo + campo ───────────────────────────────────
#
# ``{out}`` no campo vira o índice da saída. O primeiro padrão que casa vence.

_PATTERNS: Sequence[Tuple[str, str, Optional[str], Texts]] = (
    (r"'id' é obrigatório", "rule_id_required", "id", (
        "Dê um nome a esta regra.",
        "Give this rule a name.",
        "Ponle un nombre a esta regla.",
    )),
    (r"'id' duplicado na política", "rule_id_duplicated", "id", (
        "Já existe outra regra chamada {rule}. Cada regra precisa de um nome próprio.",
        "Another rule is already called {rule}. Each rule needs its own name.",
        "Ya existe otra regla llamada {rule}. Cada regla necesita un nombre propio.",
    )),
    (r"'enricher' é obrigatório", "enricher_required", "enricher", (
        "Regra {rule}: escolha o que consultar.",
        "Rule {rule}: choose what to look up.",
        "Regla {rule}: elige qué consultar.",
    )),
    (r"enricher desconhecido: '(?P<value>[^']*)'(?:\. Registrados: (?P<options>\[[^\]]*\]))?", "enricher_unknown", "enricher", (
        "Regra {rule}: o tipo de consulta {value} não existe nesta instalação. Disponíveis: {options}.",
        "Rule {rule}: the lookup type {value} does not exist in this installation. Available: {options}.",
        "Regla {rule}: el tipo de consulta {value} no existe en esta instalación. Disponibles: {options}.",
    )),
    (r"\.key\.source: expressão inválida", "key_source_invalid", "key.source", (
        "Regra {rule}: a origem da chave não é um caminho válido.",
        "Rule {rule}: the key source is not a valid path.",
        "Regla {rule}: el origen de la clave no es una ruta válida.",
    )),
    (r"\.key: 'source' deve ser|'key' deve ser objeto", "key_source_required", "key.source", (
        "Regra {rule}: informe de qual campo do evento sai a chave.",
        "Rule {rule}: tell which event field the key comes from.",
        "Regla {rule}: indica de qué campo del evento sale la clave.",
    )),
    (r"não resolve chave do tipo '(?P<value>[^']*)'\. Suportados: (?P<options>.*)$",
     "key_kind_unsupported", "key.kind", (
        "Regra {rule}: esta consulta não aceita chave do tipo {value}. Aceita: {options}.",
        "Rule {rule}: this lookup does not accept a key of type {value}. It accepts: {options}.",
        "Regla {rule}: esta consulta no acepta una clave de tipo {value}. Acepta: {options}.",
    )),
    (r"\.key: 'kind' inválido", "key_kind_invalid", "key.kind", (
        "Regra {rule}: escolha o tipo da chave.",
        "Rule {rule}: choose the key type.",
        "Regla {rule}: elige el tipo de la clave.",
    )),
    (r"\.key\.normalize|'normalize' deve ser", "key_normalize_invalid", "key.normalize", (
        "Regra {rule}: há um ajuste de chave que não existe.",
        "Rule {rule}: one of the key adjustments does not exist.",
        "Regla {rule}: uno de los ajustes de la clave no existe.",
    )),
    (r"\.when", "condition_invalid", "when", (
        "Regra {rule}: a condição está incompleta ou inválida.",
        "Rule {rule}: the condition is incomplete or invalid.",
        "Regla {rule}: la condición está incompleta o no es válida.",
    )),
    (r"'outputs' é obrigatório", "outputs_required", "outputs", (
        "Regra {rule}: diga pelo menos um campo a gravar no evento.",
        "Rule {rule}: list at least one field to write to the event.",
        "Regla {rule}: indica al menos un campo para guardar en el evento.",
    )),
    (r"'from' deve ser", "output_from_required", "outputs[{out}].from", (
        "Regra {rule}: escolha o campo do resultado na saída {out_number}.",
        "Rule {rule}: choose the result field in output {out_number}.",
        "Regla {rule}: elige el campo del resultado en la salida {out_number}.",
    )),
    (r"não devolve o campo '(?P<value>[^']*)'\. Devolve: (?P<options>.*)$",
     "output_from_unknown", "outputs[{out}].from", (
        "Regra {rule}: a consulta não devolve o campo {value}. Ela devolve: {options}.",
        "Rule {rule}: the lookup does not return the field {value}. It returns: {options}.",
        "Regla {rule}: la consulta no devuelve el campo {value}. Devuelve: {options}.",
    )),
    (r"precisa de ao menos um campo sob|'target' deve ser string",
     "output_target_required", "outputs[{out}].target", (
        "Regra {rule}: diga em que campo gravar a saída {out_number}.",
        "Rule {rule}: tell which field output {out_number} writes to.",
        "Regla {rule}: indica en qué campo guardar la salida {out_number}.",
    )),
    (r"'target' deve começar com", "output_target_root", "outputs[{out}].target", (
        "Regra {rule}: o resultado só pode ser gravado dentro de _centralops.enrichment.",
        "Rule {rule}: the result can only be written under _centralops.enrichment.",
        "Regla {rule}: el resultado solo puede guardarse dentro de _centralops.enrichment.",
    )),
    (r"reservados ao runtime", "output_target_reserved", "outputs[{out}].target", (
        "Regra {rule}: nomes que começam com _ são reservados. Use outro nome na saída {out_number}.",
        "Rule {rule}: names starting with _ are reserved. Use another name in output {out_number}.",
        "Regla {rule}: los nombres que empiezan por _ están reservados. Usa otro nombre en la salida {out_number}.",
    )),
    (r"dois outputs da mesma regra", "output_target_duplicated", "outputs[{out}].target", (
        "Regra {rule}: duas saídas gravam no mesmo campo.",
        "Rule {rule}: two outputs write to the same field.",
        "Regla {rule}: dos salidas guardan en el mismo campo.",
    )),
    (r"'tags' deve ser lista", "tags_invalid", "tags", (
        "Regra {rule}: as marcas precisam ser uma lista de textos.",
        "Rule {rule}: tags must be a list of text values.",
        "Regla {rule}: las etiquetas deben ser una lista de textos.",
    )),
    (r"on_miss='default' mas nenhum output", "on_miss_needs_default", "on_miss", (
        "Regra {rule}: para gravar o valor padrão quando não achar, preencha o padrão de pelo menos uma saída.",
        "Rule {rule}: to write the default when nothing is found, fill in the default of at least one output.",
        "Regla {rule}: para guardar el valor predeterminado cuando no haya resultado, completa el predeterminado de al menos una salida.",
    )),
    (r"'on_miss' inválido", "on_miss_invalid", "on_miss", (
        "Regra {rule}: a ação para quando não achar não é válida.",
        "Rule {rule}: the action for when nothing is found is not valid.",
        "Regla {rule}: la acción para cuando no haya resultado no es válida.",
    )),
    (r"'on_error' inválido", "on_error_invalid", "on_error", (
        "Regra {rule}: a ação em caso de erro não é válida.",
        "Rule {rule}: the action on error is not valid.",
        "Regla {rule}: la acción en caso de error no es válida.",
    )),
    (r"'on_multi' inválido", "on_multi_invalid", "on_multi", (
        "Regra {rule}: a ação para mais de um resultado não é válida.",
        "Rule {rule}: the action for more than one result is not valid.",
        "Regla {rule}: la acción para más de un resultado no es válida.",
    )),
    (r"'table' deve ser string", "table_invalid", "table", (
        "Regra {rule}: escolha uma tabela.",
        "Rule {rule}: choose a table.",
        "Regla {rule}: elige una tabla.",
    )),
    (r"exige credencial, então a regra|'source' deve ser string não-vazia quando",
     "source_required", "source", (
        "Regra {rule}: esta consulta precisa de uma fonte com credencial. Escolha uma.",
        "Rule {rule}: this lookup needs a source with a credential. Choose one.",
        "Regla {rule}: esta consulta necesita una fuente con credencial. Elige una.",
    )),
    (r"'(ttl_s|negative_ttl_s)' (deve ser inteiro|não pode)", "ttl_invalid", "ttl_s", (
        "Regra {rule}: a validade do resultado precisa ser um número de segundos.",
        "Rule {rule}: the result lifetime must be a number of seconds.",
        "Regla {rule}: la vigencia del resultado debe ser un número de segundos.",
    )),
    (r"chave\(s\) desconhecida\(s\) (?P<value>\[[^\]]*\])", "unknown_keys", None, (
        "Regra {rule}: há campos que não existem: {value}.",
        "Rule {rule}: some fields do not exist: {value}.",
        "Regla {rule}: hay campos que no existen: {value}.",
    )),
)

_TOO_MANY: Texts = (
    "A política tem {count} regras e o limite é {limit}.",
    "The policy has {count} rules and the limit is {limit}.",
    "La política tiene {count} reglas y el límite es {limit}.",
)
_GENERIC_RULE: Texts = (
    "Regra {rule}: {detail}",
    "Rule {rule} is not valid. Technical detail: {detail}",
    "La regla {rule} no es válida. Detalle técnico: {detail}",
)
_GENERIC_POLICY: Texts = (
    "A política não é válida: {detail}",
    "The policy is not valid. Technical detail: {detail}",
    "La política no es válida. Detalle técnico: {detail}",
)

_OUT_INDEX = re.compile(r"\.outputs\[(\d+)\]")
_WHERE = re.compile(r"^enrichment\[\d+\](\.\w+|\.outputs\[\d+\])*:\s*")


def _list_text(raw: str) -> str:
    """``['a', 'b']`` → ``a, b``: a tela não mostra sintaxe de Python."""
    return ", ".join(re.findall(r"'([^']*)'", raw)) or raw.strip("[]. ")


def _classify(text: str, index: Optional[int], rule_name: Optional[str]) -> PolicyProblem:
    out = _OUT_INDEX.search(text)
    out_index = int(out.group(1)) if out else 0
    for pattern, reason, field_path, texts in _PATTERNS:
        match = re.search(pattern, text, flags=re.S)
        if match is None:
            continue
        params: Dict[str, Any] = {"out_number": out_index + 1}
        for name, value in match.groupdict(default="").items():
            params[name] = _list_text(value) if name == "options" or value.startswith("[") else value
        return PolicyProblem(
            code="enrichment.policy_invalid",
            reason=reason,
            texts=texts,
            field=field_path.format(out=out_index) if field_path else None,
            rule_index=index,
            rule=rule_name,
            params=params,
        )
    return PolicyProblem(
        code="enrichment.policy_invalid",
        reason="invalid",
        texts=_GENERIC_POLICY if index is None else _GENERIC_RULE,
        rule_index=index,
        rule=rule_name,
        params={"detail": _WHERE.sub("", text)},
    )


def _rule_name(raw: Any, index: int) -> str:
    name = raw.get("id") if isinstance(raw, Mapping) else None
    return str(name).strip() if isinstance(name, str) and name.strip() else f"#{index + 1}"


def raw_rules(document: Any) -> List[Any]:
    rules = document.get("enrichment") if isinstance(document, Mapping) else document
    return list(rules) if isinstance(rules, (list, tuple)) else []


def compile_or_problems(document: Any) -> Tuple[Optional[CompiledPolicy], List[PolicyProblem]]:
    """Compila; em caso de recusa, lista TODOS os problemas, um por regra.

    O compilador para no primeiro erro. Recompilar regra a regra devolve os
    demais de uma vez, para o operador não corrigir um campo por publicação.
    """
    try:
        return compile_policy(document), []
    except EnrichmentConfigError as exc:
        whole = str(exc)

    rules = raw_rules(document)
    if len(rules) > MAX_RULES:
        return None, [
            PolicyProblem(
                code="enrichment.policy_invalid",
                reason="too_many_rules",
                texts=_TOO_MANY,
                params={"count": len(rules), "limit": MAX_RULES},
            )
        ]
    problems: List[PolicyProblem] = []
    seen: Dict[str, int] = {}
    for index, raw in enumerate(rules):
        name = _rule_name(raw, index)
        try:
            compile_policy([raw])
        except EnrichmentConfigError as exc:
            problems.append(_classify(str(exc), index, name))
            continue
        if name in seen:
            problems.append(_classify("'id' duplicado na política", index, name))
        seen[name] = index
    return None, problems or [_classify(whole, None, None)]


# ── pré-requisitos na organização ───────────────────────────────────────────

_TABLE_REQUIRED: Texts = (
    "Regra {rule}: escolha a tabela que ela consulta.",
    "Rule {rule}: choose the table it looks up.",
    "Regla {rule}: elige la tabla que consulta.",
)
_SOURCE_REQUIRED: Texts = (
    "Regra {rule}: esta consulta precisa de uma fonte configurada. Escolha uma.",
    "Rule {rule}: this lookup needs a configured source. Choose one.",
    "Regla {rule}: esta consulta necesita una fuente configurada. Elige una.",
)
_TABLE_MISSING: Texts = (
    "Regra {rule}: a tabela {name} não existe nesta organização.",
    "Rule {rule}: the table {name} does not exist in this organization.",
    "Regla {rule}: la tabla {name} no existe en esta organización.",
)
_SOURCE_MISSING: Texts = (
    "Regra {rule}: a fonte {name} não existe nesta organização.",
    "Rule {rule}: the source {name} does not exist in this organization.",
    "Regla {rule}: la fuente {name} no existe en esta organización.",
)
_SOURCE_PROVIDER: Texts = (
    "Regra {rule}: a fonte {name} é do provedor {actual}, e a regra consulta {expected}.",
    "Rule {rule}: the source {name} belongs to provider {actual}, but the rule queries {expected}.",
    "Regla {rule}: la fuente {name} es del proveedor {actual}, y la regla consulta {expected}.",
)


def _provider_label(name: str) -> str:
    reg = enrich_registry.get(name)
    return str(getattr(reg, "label", "") or name)


def needs_source(enricher: str) -> bool:
    """Consulta que não roda sem fonte, mesmo sem credencial.

    O compilador só cobra a fonte de quem exige segredo. Uma base local também
    guarda na fonte o que não tem padrão (o nome do arquivo), e sem ela a regra
    publicava e falhava em todo ciclo.
    """
    reg = enrich_registry.get(enricher)
    if reg is None or uses_table(enricher):
        return False
    if getattr(reg, "required_secrets", ()):
        return True
    fields = getattr(getattr(reg, "config_schema", None), "model_fields", None) or {}
    return any(field.is_required() for field in fields.values())


def organization_problems(
    db: Session, org_id: int, compiled: CompiledPolicy
) -> List[PolicyProblem]:
    """O que impede ESTAS regras de rodarem nesta organização.

    Só o que é erro certo: regra de tabela sem tabela, consulta sem a fonte de
    que depende, nome que não existe e fonte de outro provedor. Tabela sem versão publicada não entra, porque
    publicar a política antes do arquivo é uma ordem legítima de trabalho.
    """
    missing_tables = inheritance.missing_tables(db, org_id, compiled)
    sources = inheritance.resolve_sources(
        db, org_id, {r.source for r in compiled.rules if r.source}
    )
    problems: List[PolicyProblem] = []
    for index, rule in enumerate(compiled.rules):
        base = {"rule_index": index, "rule": rule.rule_id}
        if uses_table(rule.enricher) and not rule.table:
            problems.append(PolicyProblem(
                code="enrichment.rule_table_required", reason="table_required",
                texts=_TABLE_REQUIRED, field="table", **base,
            ))
        elif rule.table and rule.table in missing_tables:
            problems.append(PolicyProblem(
                code="enrichment.table_missing", reason="table_missing",
                texts=_TABLE_MISSING, field="table", params={"name": rule.table}, **base,
            ))
        if not rule.source:
            if needs_source(rule.enricher):
                problems.append(PolicyProblem(
                    code="enrichment.rule_source_required", reason="source_required",
                    texts=_SOURCE_REQUIRED, field="source", **base,
                ))
            continue
        source = sources.get(rule.source)
        if source is None:
            problems.append(PolicyProblem(
                code="enrichment.source_missing", reason="source_missing",
                texts=_SOURCE_MISSING, field="source", params={"name": rule.source}, **base,
            ))
        elif str(source.enricher) != rule.enricher:
            problems.append(PolicyProblem(
                code="enrichment.source_wrong_provider", reason="source_wrong_provider",
                texts=_SOURCE_PROVIDER, field="source",
                params={
                    "name": rule.source,
                    "actual": _provider_label(str(source.enricher)),
                    "expected": _provider_label(rule.enricher),
                },
                **base,
            ))
    return problems
