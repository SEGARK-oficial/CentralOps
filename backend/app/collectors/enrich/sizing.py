"""Quanto uma tabela de enriquecimento ocupa na memória do processo.

UMA conta para dois leitores: a API, ao publicar, e o motor, ao carregar. Com contas
diferentes, uma tabela aceita na tela era recusada no worker, sem aviso a quem a
publicou. Por isso o resultado depende só do CONTEÚDO: nem da ordem das linhas (a
API as vê na ordem do arquivo; o motor, na ordem gravada) nem de como cada objeto foi
montado, que é o que ``sys.getsizeof`` mede.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping

__all__ = ["measure_table_bytes"]

#: Linhas medidas por inteiro; o resto é extrapolado delas.
_SAMPLE = 512
#: Cabeçalho de um dict do CPython (objeto, GC e o bloco de chaves).
_DICT_HEADER = 96


def _slots(n: int) -> int:
    """Posições que o CPython reserva para ``n`` chaves: potência de 2, 2/3 ocupáveis."""
    size = 8
    while (size << 1) // 3 < n:
        size <<= 1
    return size


def _dict_bytes(n: int, entry: int = 16) -> int:
    size = _slots(n)
    index = 1 if size <= 128 else 2 if size <= 32768 else 4
    return _DICT_HEADER + size * index + ((size << 1) // 3) * entry


def _round(n: int) -> int:
    return (n + 15) & ~15  # o alocador entrega blocos múltiplos de 16


def _str_bytes(s: str) -> int:
    if s.isascii():
        return _round(41 + len(s))
    top = max(s)
    width = 1 if top < "\u0100" else 2 if top < "\U00010000" else 4
    return _round(56 + width * (len(s) + 1))


def _value_bytes(value: Any, names: Dict[str, int]) -> int:
    """Bytes próprios de um valor JSON. Nome de campo vai para ``names``: o leitor de
    JSON guarda cada nome uma vez só, por mais linhas que o repitam."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, str):
        return _str_bytes(value)
    if isinstance(value, int):
        return 0 if -5 <= value <= 256 else _round(24 + 4 * (value.bit_length() // 30 + 1))
    if isinstance(value, Mapping):
        total = _dict_bytes(len(value))
        for name, item in value.items():
            if name not in names:
                names[name] = _str_bytes(str(name))
            total += _value_bytes(item, names)
        return total
    if isinstance(value, (list, tuple)):
        return _round(72 + 8 * len(value)) + sum(_value_bytes(v, names) for v in value)
    return 32


def measure_table_bytes(
    rows: Mapping[str, Any], match_mode: str = "exact", key_kind: str = "ip"
) -> int:
    """Bytes residentes de uma tabela ``{chave: linha}`` já carregada pelo motor.

    ``match_mode`` é ``exact`` ou ``cidr``, que guarda a rede como inteiro em vez de
    texto. ``key_kind`` faz parte da assinatura porque descreve a tabela inteira, mas
    nenhum tipo de chave muda a conta hoje.
    """
    n = len(rows)
    if n == 0:
        return 0
    # Ordenar torna a amostra a mesma nos dois lados, qualquer que seja a ordem.
    keys = sorted(rows, key=str)
    sample = keys[:: max(n // _SAMPLE, 1)]
    cidr = match_mode == "cidr"
    names: Dict[str, int] = {}
    own = 0
    for key in sample:
        text = str(key)
        own += (48 if ":" in text else 32) if cidr else _str_bytes(text)
        own += _value_bytes(rows[key], names)
    total = own * n // len(sample) + _dict_bytes(n, entry=24 if cidr else 16)
    shared = sum(names.values())
    if len(names) > len(sample):
        # Nome novo a cada linha: não há o que compartilhar, e o total cresce com elas.
        return total + shared * n // len(sample)
    return total + shared
