"""Sessão HTTP dos enrichers: para onde se conecta e quanto se aceita de volta.

O endereço do feed é escrito pelo administrador de uma organização e recebe a
credencial dela, então a checagem no cadastro não basta: o nome pode passar a resolver
para outro lugar e o servidor pode redirecionar. Aqui vale em TODA conexão:

- a própria máquina, link-local e serviços de metadados de nuvem nunca. Rede privada
  pode: TIP interno é o caso comum, e quem restringe é ``OUTBOUND_URL_ALLOWED_*``;
- redirecionamento só dentro da mesma origem;
- o corpo tem teto contado DEPOIS de descomprimir, por resposta e por carga.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
from functools import partial
from typing import Any, List, Mapping, Optional, Union

import aiohttp
from aiohttp.abc import AbstractResolver
from yarl import URL

logger = logging.getLogger(__name__)

#: Soma de uma carga inteira (todas as páginas de um feed), em respostas cheias.
_MAX_FULL_RESPONSES = 8
#: Acima disto o JSON é lido em thread: 30 MiB seguram o laço por um quarto de segundo.
_PARSE_IN_THREAD_BYTES = 256 * 1024

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
#: Metadados de nuvem fora do link-local: AWS por IPv6, Alibaba e Azure.
_METADATA = frozenset(
    ipaddress.ip_address(a) for a in ("fd00:ec2::254", "100.100.100.200", "168.63.129.16")
)

_Address = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


class UnexpectedRedirect(aiohttp.ClientError):
    """O servidor mandou ir para outra origem."""


class ResponseTooLarge(aiohttp.ClientError):
    """Resposta acima do teto."""


def _real_address(address: str) -> _Address:
    """O IPv4 que um IPv6 embute, ou o próprio endereço."""
    ip = ipaddress.ip_address(address.partition("%")[0])
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        return embedded or ip
    return ip


def is_forbidden_address(address: str) -> bool:
    """A própria máquina, a rede de enlace ou um serviço de metadados."""
    try:
        ip = _real_address(address)
    except ValueError:
        return True
    return (
        ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast
        # ``is_reserved`` no IPv6 cobre faixas que o DNS64 e o ULA não usam, mas pega
        # o próprio NAT64; no IPv4 é a classe E e o broadcast.
        or (ip.version == 4 and ip.is_reserved)
        or ip in _METADATA
    )


class _Resolver(AbstractResolver):
    """Recusa o nome inteiro se qualquer endereço dele for proibido, e devolve os
    endereços conferidos: é neles que o aiohttp conecta, sem resolver de novo."""

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_UNSPEC
    ) -> List[Any]:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM, family=family
        )
        addresses = {str(info[4][0]): info[0] for info in infos}
        if not addresses:
            raise OSError(f"{host} não resolve")
        for address in addresses:
            if is_forbidden_address(address) or not _in_outbound_policy(host, address):
                # Sem o IP: a mensagem vai para a tela de quem cadastrou o nome.
                logger.warning("enrich: destino %r recusado", host)
                raise OSError(f"{host} resolve para um endereço não permitido")
        return [
            {
                "hostname": host, "host": address, "port": port, "family": fam,
                "proto": 0, "flags": socket.AI_NUMERICHOST,
            }
            for address, fam in addresses.items()
        ]

    async def close(self) -> None:
        return None


def _in_outbound_policy(host: str, address: str) -> bool:
    """A lista de CIDR de ``OUTBOUND_URL_ALLOWED_CIDRS`` no endereço em que se conecta.

    O cadastro já a aplicou, mas sobre a resolução daquele momento."""
    from ...core.config import settings
    from ...core.url_policy import _host_matches_allowlist, _parse_csv

    cidrs = _parse_csv(settings.OUTBOUND_URL_ALLOWED_CIDRS)
    if not cidrs or _host_matches_allowlist(host, _parse_csv(settings.OUTBOUND_URL_ALLOWED_HOSTS)):
        return True
    ip = _real_address(address)
    return any(ip in ipaddress.ip_network(c, strict=False) for c in cidrs)


def _checked_socket(addr_info: Any) -> socket.socket:
    """Última porta antes do ``connect``: pega também o IP literal na URL, para o qual
    o aiohttp não chama o resolver."""
    family, type_, proto, _, address = addr_info
    if is_forbidden_address(str(address[0])):
        logger.warning("enrich: conexão recusada (endereço não permitido)")
        raise OSError("endereço não permitido")
    return socket.socket(family=family, type=type_, proto=proto)


async def _only_same_origin(_session: Any, _ctx: Any, params: Any) -> None:
    # ``URI`` é a forma antiga, e o aiohttp também a segue.
    headers = params.response.headers
    location = headers.get("Location") or headers.get("URI") or ""
    target = params.response.url.join(URL(location))
    if target.origin() != params.response.url.origin():
        raise UnexpectedRedirect(
            f"o servidor redirecionou para outro endereço ({target.origin()}): "
            "cadastre na fonte o endereço final"
        )


class _Budget:
    """Bytes que uma sessão ainda aceita, já descomprimidos."""

    __slots__ = ("per_response", "left")

    def __init__(self, per_response: int) -> None:
        self.per_response = per_response
        self.left = per_response * _MAX_FULL_RESPONSES


class _CappedResponse(aiohttp.ClientResponse):
    def __init__(self, *args: Any, budget: _Budget, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._budget = budget

    async def json(self, **_kwargs: Any) -> Any:
        """O corpo como JSON, lido aos pedaços para parar no teto.

        ``Content-Length`` não serve para isso: conta o que veio comprimido, e meio
        megabyte vira um gigabyte."""
        chunks: List[bytes] = []
        limit = min(self._budget.per_response, self._budget.left)
        size = 0
        async for chunk in self.content.iter_any():
            size += len(chunk)
            if size > limit:
                self.close()
                raise ResponseTooLarge(
                    f"resposta acima de {limit} bytes: peça páginas menores ou filtre mais "
                    "na fonte (limite em ENRICH_HTTP_MAX_BYTES)"
                )
            chunks.append(chunk)
        self._budget.left -= size
        raw = b"".join(chunks)
        if not raw.strip():
            return None
        if size < _PARSE_IN_THREAD_BYTES:
            return json.loads(raw)
        return await asyncio.to_thread(json.loads, raw)


def client_session(
    *,
    timeout_s: float,
    headers: Optional[Mapping[str, str]] = None,
    verify_tls: bool = True,
) -> aiohttp.ClientSession:
    """Sessão com as regras do módulo. Uma por carga ou por lote: o teto total é dela."""
    from ...core.config import settings

    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(_only_same_origin)
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout_s),
        headers=dict(headers or {}),
        connector=aiohttp.TCPConnector(
            ssl=True if verify_tls else False,
            resolver=_Resolver(),
            socket_factory=_checked_socket,
        ),
        response_class=partial(
            _CappedResponse, budget=_Budget(int(settings.ENRICH_HTTP_MAX_BYTES))
        ),
        trace_configs=[trace],
    )
