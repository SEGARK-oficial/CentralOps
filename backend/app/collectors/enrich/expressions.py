"""Teto de complexidade das expressões JMESPath de uma política. Puro.

A expressão é avaliada por evento, dentro do laço de todas as organizações, e quem a
escreve é o administrador de uma delas. Contar caracteres não basta: poucas dezenas
deles dobram o dado a cada passo. Por isso o limite é sobre quanto o resultado pode
CRESCER em relação ao evento, seguindo a árvore da expressão; listas de literais, por
longas que sejam, não crescem nada.
"""

from __future__ import annotations

from typing import Any, Mapping

import jmespath

#: Folga para listas grandes de literais (centenas de valores num ``contains``).
MAX_CHARS: int = 4_096
#: Aninhamento da árvore. Expressões reais ficam abaixo de 15.
MAX_DEPTH: int = 40
#: Quantas vezes o tamanho do evento o resultado de um passo pode alcançar.
MAX_GROWTH: int = 64


class ExpressionTooComplex(ValueError):
    """A expressão passa do teto de complexidade."""


def check_expression(source: str) -> None:
    """Levanta :class:`ExpressionTooComplex` se ``source`` custa demais por evento."""
    if len(source) > MAX_CHARS:
        raise ExpressionTooComplex(
            f"expressão com {len(source)} caracteres; o teto é {MAX_CHARS}"
        )
    _growth(jmespath.compile(source).parsed, 1, 0)


#: Funções que devolvem número, texto curto ou booleano, seja qual for a entrada.
_SCALAR_FUNCTIONS = frozenset({
    "abs", "avg", "ceil", "contains", "ends_with", "floor", "length", "starts_with",
    "sum", "to_number", "type",
})


def _growth(node: Mapping[str, Any], size: float, depth: int) -> float:
    """Maior tamanho que ``node`` devolve para uma entrada de tamanho ``size``."""
    if depth > MAX_DEPTH:
        raise ExpressionTooComplex(f"expressão aninhada demais (mais de {MAX_DEPTH} níveis)")
    kind, kids = node["type"], node["children"]
    below = depth + 1

    if kind == "literal":
        # Pequeno, mas não zero: encadeado, também dobra a cada passo.
        return max(1, len(str(node["value"]))) / MAX_GROWTH
    if kind == "filter_projection":
        source, body, condition = kids
        mid = _growth(source, size, below)
        _growth(condition, mid, below)
        return _growth(body, mid, below)
    if kind in ("subexpression", "pipe", "index_expression", "projection", "value_projection"):
        for kid in kids:  # a saída de um é a entrada do próximo
            size = _growth(kid, size, below)
        return size
    if kind in ("or_expression", "and_expression"):
        return max(_growth(kid, size, below) for kid in kids)
    if kind in ("comparator", "not_expression"):
        for kid in kids:
            _growth(kid, size, below)
        return 1

    if kind in ("multi_select_list", "multi_select_dict"):
        out = sum(_growth(kid, size, below) for kid in kids)
    elif kind == "function_expression":
        name = node["value"]
        if name == "join":
            return _join_growth(kids, size, below)
        out = sum(_growth(kid, size, below) for kid in kids if kid["type"] != "expref")
        for kid in kids:
            if kid["type"] == "expref":  # avaliada em cada elemento da lista
                per_item = _growth(kid["children"][0], out, below)
                out = per_item if name == "map" else out
        if name in _SCALAR_FUNCTIONS:
            return 1
        if name == "to_string":  # escapa aspas e barras
            out *= 2
    elif kind in ("key_val_pair", "flatten"):
        return _growth(kids[0], size, below)
    else:  # campo, índice, fatia, ``@``
        return size
    return _within_limit(out)


def _join_growth(kids: Any, size: float, depth: int) -> float:
    """O separador se repete a cada item. Tirado do evento, ele tem o tamanho do evento,
    e o resultado cresce com o quadrado dele; por isso só vale texto fixo."""
    if len(kids) != 2 or kids[0]["type"] != "literal":
        raise ExpressionTooComplex("o separador de ``join`` precisa ser um texto fixo")
    # Um item vazio ocupa três caracteres na lista (``"",``) e traz um separador inteiro.
    return _within_limit(_growth(kids[1], size, depth) * (1 + len(str(kids[0]["value"])) / 3))


def _within_limit(out: float) -> float:
    if out > MAX_GROWTH:
        raise ExpressionTooComplex(
            f"a expressão pode multiplicar o tamanho do evento por mais de {MAX_GROWTH}: "
            "reduza as listas ``[a, b]`` encadeadas"
        )
    return out
