"""Alcance de rede por integração (``integrations.network_scope``).

``any`` (padrão) conecta em qualquer endereço: muitas instalações leem a fonte por
rede privada ou VPN. ``public_only`` recusa todo destino que não seja da internet
pública. É o que nasce quando quem cadastra é um chamador restrito
(``integration.onboard`` sem ``integration.write``): a URL vem de fora, e sem isto o
servidor viraria uma ponte para a rede interna.

A checagem vale em três momentos, e só o último é a barreira de fato:

1. ao gravar (``non_public_url_fields``) e 2. no teste pré-gravação: erro cedo e claro;
3. **em cada conexão** (``client_session`` / ``httpx_client``): o DNS pode mudar depois
   de gravado e um redirecionamento leva a outro host. O endereço conferido é o mesmo
   em que se conecta, sem uma segunda resolução no meio.

Como o escopo chega até a conexão:

- coletores, refreshers de token e probes abrem sessão longe do registro, então leem o
  escopo do contexto (``activate`` / ``scope``). ``asyncio.to_thread`` copia o contexto;
- providers têm a integração na mão e passam ``integration`` para ``httpx_client``.

Código novo de fabricante NÃO abre ``aiohttp.ClientSession`` nem ``httpx.Client``
direto: usa estes dois (``test_network_scope.py`` cobra).

A mensagem é a mesma para "resolve para dentro" e "não resolve": distinguir as duas
diria a quem cadastra quais nomes internos existem. O motivo vai só para o log.
"""

from __future__ import annotations

import asyncio
import errno
import ipaddress
import logging
import socket
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterable, Iterator, List, Mapping, Optional, Union
from urllib.parse import urlsplit

import aiohttp
import httpx
from aiohttp.abc import AbstractResolver

from .errors import ApiError

logger = logging.getLogger(__name__)

SCOPE_ANY = "any"
SCOPE_PUBLIC_ONLY = "public_only"

BLOCKED_MESSAGE = "o endereço não é público ou não pôde ser resolvido"

_current: ContextVar[str] = ContextVar("centralops_network_scope", default=SCOPE_ANY)

#: NAT64 (RFC 6052): em rede só-IPv6 o DNS64 devolve o IPv4 público embutido aqui.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
#: Único bloco IPv6 de unicast global alocado hoje pela IANA.
_GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")
#: Túneis que embutem um IPv4 qualquer (Teredo e 6to4).
_TUNNELS_V6 = (ipaddress.ip_network("2001::/32"), ipaddress.ip_network("2002::/16"))


class BlockedAddressError(OSError):
    """Destino recusado pelo escopo ``public_only``. Nunca carrega o IP resolvido.

    É ``OSError`` para o aiohttp tratá-la como falha de conexão comum."""

    def __init__(self) -> None:
        super().__init__(errno.EACCES, BLOCKED_MESSAGE)


# ── Endereços ────────────────────────────────────────────────────────────


def is_public_address(address: Union[str, ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
    """True só para endereço unicast da internet pública.

    ``is_global`` e não ``not is_private``: ``is_private`` é False para 100.64.0.0/10
    (CGNAT). Multicast à parte: ``is_global`` é True para 224.0.0.0/4.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return is_public_address(ip.ipv4_mapped)
        if ip in _NAT64:
            return is_public_address(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip not in _GLOBAL_UNICAST_V6 or any(ip in net for net in _TUNNELS_V6):
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def resolve_public(host: str, port: Optional[int] = None) -> List[str]:
    """IPs de ``host``, todos públicos, ou ``BlockedAddressError``.

    Basta UM endereço interno para recusar: o nome que devolve um público e um
    interno é o jeito clássico de passar pela checagem e conectar no outro.
    Sem cache: quem chama conecta já.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        logger.info("network_guard: %r não resolve (%s)", host, type(exc).__name__)
        raise BlockedAddressError() from None
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or not all(is_public_address(a) for a in addresses):
        logger.warning("network_guard: %r recusado (endereço não público)", host)
        raise BlockedAddressError()
    return addresses


def is_public_url(url: str) -> bool:
    """A URL aponta para host público AGORA? Aceita a forma sem esquema."""
    value = (url or "").strip()
    if "://" not in value:
        value = f"https://{value}"
    try:
        host = urlsplit(value).hostname
        if not host:
            return False
        resolve_public(host)
    except (BlockedAddressError, ValueError):
        return False
    return True


def non_public_url_fields(auth_fields: Iterable[Any], values: Mapping[str, Any]) -> List[str]:
    """Chaves dos campos ``type="url"`` preenchidos que não apontam para host público."""
    return [
        f.key
        for f in auth_fields
        if f.type == "url" and values.get(f.key) and not is_public_url(str(values[f.key]))
    ]


def require_public_urls(auth_fields: Iterable[Any], values: Mapping[str, Any]) -> None:
    """400 ``integration.url_not_public`` se algum campo de URL não for público."""
    fields = non_public_url_fields(auth_fields, values)
    if fields:
        raise ApiError(
            "integration.url_not_public",
            400,
            messages={
                "pt": "Só endereços públicos são aceitos, e o nome precisa resolver. Confira: {fields}.",
                "en": "Only public addresses are accepted, and the name must resolve. Check: {fields}.",
                "es": "Solo se aceptan direcciones públicas y el nombre debe resolver. Revise: {fields}.",
            },
            params={"fields": ", ".join(fields)},
        )


# ── Escopo corrente ──────────────────────────────────────────────────────


def scope_of(integration: Any) -> str:
    """Escopo gravado na integração. Texto desconhecido conta como ``public_only``."""
    value = getattr(integration, "network_scope", None)
    if not isinstance(value, str) or not value or value == SCOPE_ANY:
        return SCOPE_ANY
    return SCOPE_PUBLIC_ONLY


def activate(integration: Any) -> None:
    """Aplica o escopo da integração até o fim da task asyncio corrente.

    Cada ciclo (coleta ou backfill) chama isto ao carregar a integração, antes de
    qualquer I/O, então um ciclo nunca herda o escopo do anterior.
    """
    _current.set(scope_of(integration))


@contextmanager
def scope(value: str) -> Iterator[None]:
    """Aplica ``value`` só dentro do bloco (probe pré-gravação)."""
    token = _current.set(value)
    try:
        yield
    finally:
        _current.reset(token)


def is_public_only() -> bool:
    return _current.get() != SCOPE_ANY


async def ensure_host_allowed(host: str) -> None:
    """Para protocolo sem gancho de conexão (Kafka do Event Hubs)."""
    if is_public_only():
        await asyncio.to_thread(resolve_public, host)


def connection_error_text(exc: BaseException) -> str:
    """Texto do erro para a tela. Em ``public_only`` não repassa o do SDK, que pode
    trazer o IP em que tentou conectar."""
    seen: Optional[BaseException] = exc
    while seen is not None:
        if isinstance(seen, BlockedAddressError):
            return BLOCKED_MESSAGE
        seen = seen.__cause__ or seen.__context__
    return type(exc).__name__ if is_public_only() else str(exc)


# ── aiohttp ──────────────────────────────────────────────────────────────


class _PublicResolver(AbstractResolver):
    """Recusa o nome inteiro se qualquer IP dele for interno."""

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_UNSPEC
    ) -> List[Any]:
        addresses = await asyncio.to_thread(resolve_public, host, port)
        results = [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": socket.AF_INET6 if ":" in address else socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
            for address in addresses
        ]
        if family == socket.AF_UNSPEC:
            return results
        return [r for r in results if r["family"] == family]

    async def close(self) -> None:
        return None


def _public_socket(addr_info: Any) -> socket.socket:
    """Última porta antes do ``connect``: vê o endereço final de TODA conexão,
    inclusive o IP literal, para o qual o aiohttp não chama o resolver."""
    family, type_, proto, _, address = addr_info
    if not is_public_address(address[0]):
        logger.warning("network_guard: conexão recusada (endereço não público)")
        raise BlockedAddressError()
    return socket.socket(family=family, type=type_, proto=proto)


def client_session(
    *, connector_options: Optional[Mapping[str, Any]] = None, **kwargs: Any
) -> aiohttp.ClientSession:
    """``aiohttp.ClientSession`` no escopo corrente.

    ``connector_options`` são os kwargs do ``TCPConnector`` (TLS, limites).
    """
    options = dict(connector_options or {})
    if is_public_only():
        options.update(resolver=_PublicResolver(), socket_factory=_public_socket)
    if options:
        kwargs["connector"] = aiohttp.TCPConnector(**options)
    return aiohttp.ClientSession(**kwargs)


# ── httpx (providers síncronos) ──────────────────────────────────────────


class _PublicTransport(httpx.HTTPTransport):
    """Resolve, confere e conecta NO IP conferido.

    ``Host`` e o nome do certificado (SNI) seguem os originais. O cliente chama o
    transporte de novo a cada redirecionamento, então ele também é conferido.
    """

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.raw_host.decode("ascii")
        try:
            addresses = resolve_public(host, request.url.port)
        except BlockedAddressError as exc:
            raise httpx.ConnectError(BLOCKED_MESSAGE, request=request) from exc
        failure: Optional[Exception] = None
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=address),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return super().handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                failure = exc
        assert failure is not None
        raise failure


def httpx_client(
    integration: Any, *, verify: Union[bool, ssl.SSLContext] = True, **kwargs: Any
) -> httpx.Client:
    """``httpx.Client`` no escopo da integração (ou de um valor de escopo)."""
    value = integration if isinstance(integration, str) else scope_of(integration)
    if value != SCOPE_ANY:
        kwargs["transport"] = _PublicTransport(verify=verify)
    return httpx.Client(verify=verify, **kwargs)
