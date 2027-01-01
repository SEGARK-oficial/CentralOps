"""Índice de prefixos IP para lookup por **longest-prefix** (ADR-LOCAL-0002).

É a primitiva que resolve, com uma estrutura só, três problemas que hoje exigiriam
três soluções: plano de endereçamento corporativo (``10.0.0.0/16`` genérico com
``10.0.5.0/24`` específico por andar), listas de bloqueio distribuídas em CIDR
(Spamhaus DROP) e inventário de rede exportado do NetBox.

**Por que importa comercialmente.** Nem o Vector nem o Cribl fazem longest-prefix
nativamente; o ``prefix`` do Edge Delta é prefixo de *string*, que é outra coisa.
Com uma tabela contendo ``10.0.0.0/16`` → *matriz* e ``10.0.5.0/24`` → *filial SP*,
sondar ``10.0.5.7`` tem de devolver **filial SP**. Um dict de igualdade exata
devolveria nada; um match "primeiro que casar" devolveria o que viesse antes.

**Por que um índice e não ``ipaddress`` + varredura.** A varredura é O(n) por evento
sobre a lista de prefixos, e o aplicador tem orçamento de ~4 µs por regra. Aqui o
custo não depende do número de linhas: uma tabela de 50 mil CIDRs custa o mesmo que
uma de 10.

**PURO.** Sem I/O, sem log, sem métrica: este módulo é importado pelo ``applier``,
que está sob guard estrutural de CI.
"""

from __future__ import annotations

import ipaddress
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from .sizing import measure_table_bytes

__all__ = ["RadixTree", "embedded_ipv4", "parse_network", "ip_to_bits"]

#: Sentinela de rede ausente. ``None`` não serve: uma entrada pode legitimamente
#: mapear para ``None``, e confundir "sem prefixo aqui" com "prefixo mapeado para
#: nada" produziria miss silencioso.
_MISSING = object()


def parse_network(text: str) -> Optional[ipaddress._BaseNetwork]:
    """``"10.0.5.0/24"`` → rede, ou ``None`` se não parsear.

    Aceita IP nu (``"10.0.5.7"``) tratando-o como /32 (ou /128), porque é o que o
    operador escreve quando quer uma exceção pontual dentro de uma faixa.
    ``strict=False`` deixa passar ``10.0.5.7/24`` — que é erro de digitação comum e,
    recusado, obrigaria o cliente a limpar o CSV inteiro antes de subir a tabela.
    """
    try:
        return ipaddress.ip_network(text.strip(), strict=False)
    except (ValueError, AttributeError):
        return None


def ip_to_bits(text: str) -> Optional[Tuple[int, int]]:
    """``"10.0.5.7"`` → ``(inteiro, versão)``, ou ``None``.

    Devolve a versão junto porque IPv4 e IPv6 vivem em árvores SEPARADAS: unificar
    mapeando IPv4 para ``::ffff:a.b.c.d`` faria um prefixo IPv6 amplo capturar
    tráfego IPv4 sem ninguém perceber.
    """
    try:
        addr = ipaddress.ip_address(text.strip())
    except (ValueError, AttributeError):
        return None
    return int(addr), addr.version


def embedded_ipv4(key: str) -> Optional[str]:
    """``"::ffff:10.0.5.7"`` → ``"10.0.5.7"``; ``None`` se a chave não for isso."""
    if ":ffff:" not in key.lower():
        return None
    try:
        mapped = ipaddress.IPv6Address(key.strip()).ipv4_mapped
    except ValueError:
        return None
    return None if mapped is None else str(mapped)


class RadixTree:
    """Prefixos IP com busca por longest-prefix.

    Um dict por comprimento de prefixo, sondados do mais longo para o mais curto: a
    primeira resposta é, por construção, a mais específica. Uma trie de nós binários
    daria o mesmo resultado com um objeto por BIT: o dobro da memória e da carga.

    Duas famílias (v4/v6) pelo motivo em :func:`ip_to_bits`. O custo por lookup é o
    número de comprimentos DISTINTOS na tabela (poucos, na prática), e não o de linhas.
    """

    __slots__ = ("_families", "_count")

    def __init__(self) -> None:
        #: versão → {bits de host: {rede: valor}}, do menor para o maior número de
        #: bits de host, ou seja, do prefixo mais longo para o mais curto.
        self._families: Dict[int, Dict[int, Dict[int, Any]]] = {4: {}, 6: {}}
        self._count = 0

    def insert(self, cidr: str, value: Mapping[str, Any]) -> bool:
        """Insere ``cidr`` → ``value``. ``False`` se o CIDR for inválido.

        Prefixo repetido SOBRESCREVE, e isso é deliberado: um CSV do cliente com a
        mesma rede duas vezes deve terminar com a última linha valendo (semântica de
        planilha), não com a primeira — que é o que um "insere se ausente" faria e
        seria invisível para quem editou o arquivo.
        """
        net = parse_network(cidr)
        if net is None:
            return False
        family = self._families[net.version]
        shift = net.max_prefixlen - net.prefixlen
        networks = family.get(shift)
        if networks is None:
            networks = family[shift] = {}
            self._families[net.version] = dict(sorted(family.items()))
        address = int(net.network_address) >> shift
        if address not in networks:
            self._count += 1
        networks[address] = value
        return True

    def search(self, ip: str) -> Optional[Mapping[str, Any]]:
        """Valor do prefixo MAIS ESPECÍFICO que contém ``ip``, ou ``None``."""
        parsed = ip_to_bits(ip)
        if parsed is None:
            return None
        addr, version = parsed
        for shift, networks in self._families[version].items():
            value = networks.get(addr >> shift, _MISSING)
            if value is not _MISSING:
                return value
        return None

    @classmethod
    def from_rows(cls, rows: Mapping[str, Any]) -> Tuple["RadixTree", int]:
        """Constrói a partir de ``{cidr: {campo: valor}}``.

        Devolve ``(árvore, n_inválidos)``. As linhas inválidas são CONTADAS e não
        levantam: um CSV de 50 mil linhas com três erros de digitação deve subir com
        as 49.997 boas e reportar 3 — recusar o arquivo inteiro é o comportamento que
        faz o operador desistir da feature.
        """
        tree = cls()
        invalid = 0
        for cidr, value in rows.items():
            if not tree.insert(str(cidr), value):
                invalid += 1
        return tree, invalid

    @property
    def entry_count(self) -> int:
        return self._count

    @property
    def approx_bytes(self) -> int:
        return measure_table_bytes(dict(self.iter_prefixes()), "cidr")

    def iter_prefixes(self) -> Iterable[Tuple[str, Any]]:
        """Para diagnóstico/dry-run. NÃO usar no caminho por evento."""
        for version, family in self._families.items():
            bits = 32 if version == 4 else 128
            for shift, networks in family.items():
                for address, value in networks.items():
                    yield str(ipaddress.ip_network((address << shift, bits - shift))), value
