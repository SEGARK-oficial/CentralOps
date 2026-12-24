"""Conector REST declarativo — API de log nova sem código novo.

Cada linha de ``rest_connectors`` vira a plataforma ``rest_<slug>``, com card, campos
de credencial e um coletor por stream. O resto do produto (agenda, dedupe, mapping,
rota, saúde) a trata como qualquer fabricante.

**Posição da coleta.** ``since_ms`` só avança quando a janela foi lida até o fim, então
a ordem em que a API devolve os registros não importa. Se o ciclo bate no teto de
páginas, o cursor guarda a página e o maior instante visto (``high_ms``), e o próximo
ciclo continua dali.

**Sobreposição.** API de auditoria indexa com atraso: um registro das 10:00 pode aparecer
às 10:02, depois de já termos lido um das 10:01. Cada ciclo pede ``overlap_minutes`` a
menos que ``since_ms``, e o cursor leva os IDs já entregues desse trecho (``seen``) para
não os repetir. Isso cobre também o ``since`` inclusivo, que sempre devolve o último.

**Fim da janela.** Só avança com prova de que a lista acabou. Na dúvida (página repetida,
páginas vazias com token), a janela fica onde está: reler custa pouco, perder não volta.

**Credencial.** Não segue redirecionamento nem link para outra origem, e a URL sai do
texto de erro sem a query, que pode carregar a chave.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from ...core import network_guard
from ..base import BaseCollector
from ..metrics import API_LATENCY
from ..normalize.dotpath import compile_source
from ..normalize.ocsf.query_rows import _to_epoch_ms
from ..rest_spec import ConnectorSpec, StreamSpec, check_spec
from ._cursor_selfheal import is_stale_cursor_response, log_stale_cursor
from ._rate_limit import VendorRateLimitedError

logger = logging.getLogger(__name__)

PLATFORM_PREFIX = "rest_"

_MAX_PAGES_PER_CYCLE = 50
#: Teto do corpo de UMA resposta. Acima disso a página está grande demais.
_MAX_BODY_BYTES = 32 * 1024 * 1024
#: Páginas vazias seguidas aceitas quando a API ainda anuncia uma próxima.
_MAX_EMPTY_PAGES = 5
#: IDs da sobreposição guardados no cursor. Acima disso o dedupe do pipeline cobre o resto.
_MAX_SEEN_IDS = 2000
#: No backfill, 429 seguidos e páginas vazias seguidas aceitos antes de falhar o job.
_MAX_BACKFILL_STALLS = 50
#: Paginação por posição opaca: um 4xx pode ser token vencido.
_OPAQUE = ("cursor", "link_header", "next_url")
_LINK_RE = re.compile(r"<([^>]*)>([^<]*)")
_REL_NEXT_RE = re.compile(r";\s*rel\s*=\s*(?:\"[^\"]*\bnext\b[^\"]*\"|next\b)", re.IGNORECASE)
_SYNC_TTL_S = 5.0


class RestRateLimitedError(VendorRateLimitedError):
    pass


class RestResponseError(RuntimeError):
    """A API respondeu algo que a definição do conector não sabe ler."""


class _StatusError(aiohttp.ClientResponseError):
    """Status de erro da API, já com a URL sem query."""


# ── Pedido ───────────────────────────────────────────────────────────────


@dataclass
class Connection:
    base_url: str
    headers: Dict[str, str] = field(default_factory=dict)
    #: Credencial que vai na query: (parâmetro, valor).
    query_auth: Optional[Tuple[str, str]] = None


@dataclass
class Page:
    records: List[Dict[str, Any]]
    #: Posição da próxima página (``None`` = acabou).
    next: Optional[Dict[str, Any]]
    #: O caminho dos registros existe na resposta?
    found: bool = True


def build_connection(
    spec: ConnectorSpec, base_url: str, secrets: Mapping[str, Any], bearer: str = ""
) -> Connection:
    """Cabeçalhos e credencial do pedido. ``bearer`` é o token OAuth já emitido."""
    headers = {"Accept": "application/json", "User-Agent": "centralops-collector/1.0"}
    headers.update(spec.headers)
    auth = spec.auth
    conn = Connection(base_url=base_url.rstrip("/"), headers=headers)

    def _need(key: str) -> str:
        value = str(secrets.get(key) or "")
        if not value:
            raise RestResponseError(f"credencial ausente: {key}")
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise RestResponseError(f"credencial com caractere inválido: {key}")
        return value

    if auth.type == "bearer":
        headers["Authorization"] = f"Bearer {_need('api_token')}"
    elif auth.type == "header":
        headers[auth.name or ""] = f"{auth.prefix}{_need('api_token')}"
    elif auth.type == "query":
        conn.query_auth = (auth.name or "", _need("api_token"))
    elif auth.type == "basic":
        pair = f"{_need('username')}:{_need('password')}".encode()
        headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
    elif auth.type == "oauth2_client_credentials":
        if not bearer:
            raise RestResponseError("token OAuth ausente")
        headers["Authorization"] = f"Bearer {bearer}"
    return conn


def _origin(url: str) -> Tuple[str, Optional[str], Optional[int]]:
    parts = urlsplit(url)
    default = {"https": 443, "http": 80}.get(parts.scheme)
    return parts.scheme, parts.hostname, parts.port or default


def _without_auth(url: str, conn: Connection) -> str:
    if conn.query_auth is None:
        return url
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != conn.query_auth[0]]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))


def _same_origin(url: str, current: str, conn: Connection) -> str:
    target = urljoin(current, url)
    if _origin(target) != _origin(conn.base_url):
        raise RestResponseError(
            "a próxima página aponta para outro endereço; o conector não envia a credencial para lá"
        )
    return _without_auth(target, conn)


def format_since(since_ms: int, fmt: str) -> str:
    # Segundo cheio: APIs diferem na precisão, e a borda é resolvida pelos IDs.
    seconds = since_ms // 1000
    if fmt == "epoch_s":
        return str(seconds)
    if fmt == "epoch_ms":
        return str(seconds * 1000)
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def page_url(
    conn: Connection, stream: StreamSpec, since_ms: Optional[int], position: Mapping[str, Any]
) -> str:
    if position.get("url"):
        return str(position["url"])
    params: Dict[str, str] = dict(stream.query)
    page = stream.pagination
    if page.size_param:
        params[page.size_param] = str(page.page_size)
    if stream.cursor is not None and since_ms is not None:
        params[stream.cursor.param] = format_since(since_ms, stream.cursor.format)
    if page.type in ("page", "offset", "cursor"):
        value = position.get("value")
        if value is None and page.type != "cursor":
            value = page.first_page if page.type == "page" else 0
        if value is not None:
            params[page.param or ""] = str(value)
    query = urlencode(params)
    return f"{conn.base_url}{stream.path}" + (f"?{query}" if query else "")


def _http_error(resp: aiohttp.ClientResponse) -> aiohttp.ClientResponseError:
    """Mesmo tipo de ``raise_for_status`` (o pipeline renova o token no 401), sem a
    query na URL: ela acaba em ``last_error`` e pode conter a chave."""
    url = resp.url.with_query(None)
    info = aiohttp.RequestInfo(url, resp.method, CIMultiDictProxy(CIMultiDict()), url)
    return _StatusError(
        info, (), status=resp.status, message=resp.reason or "erro da API"
    )


async def _read_json(resp: aiohttp.ClientResponse) -> Any:
    body = bytearray()
    async for chunk in resp.content.iter_chunked(65_536):
        body += chunk
        if len(body) > _MAX_BODY_BYTES:
            raise RestResponseError("resposta maior que 32 MiB; diminua o tamanho da página")
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        raise RestResponseError("a resposta não é JSON") from None


async def request_json(
    session: aiohttp.ClientSession, conn: Connection, url: str
) -> Tuple[int, Any, Any]:
    """``(status, corpo, cabeçalhos)``. Só devolve corpo em 200; 429 levanta."""
    target = url
    if conn.query_auth is not None:
        sep = "&" if urlsplit(url).query else "?"
        target = f"{url}{sep}{urlencode([conn.query_auth])}"
    try:
        async with session.get(
            URL(target, encoded=True), headers=conn.headers, allow_redirects=False
        ) as resp:
            if resp.status == 429:
                raise RestRateLimitedError(_retry_after(resp.headers))
            if 300 <= resp.status < 400:
                raise RestResponseError(
                    f"a API redirecionou (HTTP {resp.status}); confira a URL base e o caminho"
                )
            if resp.status == 204:
                return 204, None, resp.headers
            if resp.status != 200:
                raise _http_error(resp)
            return 200, await _read_json(resp), resp.headers
    except _StatusError:
        raise
    except (aiohttp.ClientResponseError, aiohttp.InvalidURL) as exc:
        # Resposta malformada: o texto do aiohttp traz a URL inteira, com a chave da query.
        raise RestResponseError(f"resposta HTTP inválida ({type(exc).__name__})") from None


def _refuse_link_local(host: str) -> None:
    """Endereço de metadados de nuvem devolve credencial da máquina, e a prévia mostra a
    resposta na tela. Nenhuma API de log mora ali."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return  # sem DNS, a conexão falha sozinha com a mensagem certa
    for info in infos:
        address = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        address = getattr(address, "ipv4_mapped", None) or address
        if address.is_link_local or address == ipaddress.ip_address("fd00:ec2::254"):
            raise RestResponseError("endereço não permitido para um conector REST")


async def refuse_metadata(*urls: str) -> None:
    for host in {urlsplit(u).hostname or "" for u in urls}:
        await asyncio.to_thread(_refuse_link_local, host)


def _retry_after(headers: Any) -> int:
    try:
        return max(1, min(3600, int(headers.get("Retry-After") or 30)))
    except (TypeError, ValueError):
        return 30


def _search(expr: str, data: Any) -> Any:
    try:
        return compile_source(expr).search(data)
    except Exception:  # noqa: BLE001 — JMESPath com função sobre tipo inesperado
        return None


def _next_link(headers: Any) -> Optional[str]:
    # Por ``<...>``, não por vírgula: a URL pode ter vírgula (``fields=a,b``).
    for url, params in _LINK_RE.findall(", ".join(headers.getall("Link", ()))):
        if _REL_NEXT_RE.search(params):
            return url
    return None


def read_page(
    stream: StreamSpec, conn: Connection, url: str, body: Any, headers: Any,
    position: Mapping[str, Any],
) -> Page:
    """Registros + posição da próxima página, conforme a definição."""
    raw = body if stream.records_path == "@" else _search(stream.records_path, body)
    if raw is None:
        items: List[Any] = []
    elif isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        items = [raw]
    else:
        raise RestResponseError(
            f"{stream.records_path!r} não é uma lista de registros na resposta"
        )
    records = [r if isinstance(r, dict) else {"value": r} for r in items]
    page = stream.pagination
    nxt: Optional[Dict[str, Any]] = None
    if page.type == "page" and records:
        current = position.get("value")
        nxt = {"value": (page.first_page if current is None else int(current)) + 1}
    elif page.type == "offset" and records:
        nxt = {"value": int(position.get("value") or 0) + len(records)}
    elif page.type == "cursor":
        token = _search(page.next_path or "", body)
        if token not in (None, "", False):
            nxt = {"value": str(token)}
    elif page.type in ("link_header", "next_url"):
        link = _next_link(headers) if page.type == "link_header" else _search(page.next_path or "", body)
        if isinstance(link, str) and link:
            nxt = {"url": _same_origin(link, url, conn)}
    return Page(records=records, next=nxt, found=raw is not None or body in (None, [], {}))


def record_id(stream: StreamSpec, record: Mapping[str, Any]) -> str:
    if stream.id_path:
        value = _search(stream.id_path, record)
        if value not in (None, "") and not isinstance(value, (dict, list)):
            return str(value)
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def record_time_ms(stream: StreamSpec, record: Mapping[str, Any]) -> Optional[int]:
    if stream.cursor is None:
        return None
    value = _search(stream.cursor.field, record)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    try:
        ms = _to_epoch_ms(value)
    except (OverflowError, ValueError):
        return None
    return ms if ms is not None and ms > 0 else None


def _shape(stream: StreamSpec) -> str:
    """Impressão digital do que define a consulta. Descrição e agenda ficam fora."""
    parts = stream.model_dump(include={"path", "query", "pagination", "cursor"})
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


def _short_id(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _newest(seen: Dict[str, int], floor: int) -> Dict[str, int]:
    """IDs a partir do segundo ``floor``, no máximo ``_MAX_SEEN_IDS``, os mais novos."""
    kept = [(k, v) for k, v in seen.items() if v >= floor]
    if len(kept) > _MAX_SEEN_IDS:
        kept = sorted(kept, key=lambda kv: -kv[1])[:_MAX_SEEN_IDS]
    return dict(kept)


def _iso_ms(value: Any) -> int:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def _past_the_end(status: int, stream: StreamSpec, read: int, last: int, largest: int) -> bool:
    """Um 4xx em página/offset é fim de lista? 400 também é "offset acima do limite":
    só conta como fim se a última página veio incompleta."""
    if status in (404, 416):
        return True
    if status not in (400, 422):
        return False
    if read == 1:
        return bool(stream.pagination.size_param) and last < stream.pagination.page_size
    return last < largest


# ── Coletor ──────────────────────────────────────────────────────────────


class RestDeclarativeCollector(BaseCollector):
    """Base; ``collector_class`` fabrica uma subclasse por stream."""

    spec: ConnectorSpec
    stream_spec: StreamSpec

    def __init__(self, ctx) -> None:
        super().__init__(ctx)
        self._host = ""

    @property
    def domain(self) -> str:
        return self._host or self.platform

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        # Com o stream: o dedupe só separa por integração, e dois streams podem usar 1, 2, 3.
        return f"{self.stream}:{record_id(self.stream_spec, event)}"

    @classmethod
    def watermark_at(cls, cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
        return cls.watermark_from_epoch_ms(cursor, "since_ms")

    def _load_conn(self) -> Connection:
        base_url, _, secrets = load_credentials(self.ctx.integration_id)
        bearer = ""
        if self.spec.auth.type == "oauth2_client_credentials":
            bearer = (self.ctx.headers.get("Authorization") or "").removeprefix("Bearer ")
        return build_connection(self.spec, base_url, secrets, bearer)

    async def _fetch(self, conn: Connection, url: str) -> Tuple[Any, Any]:
        await self.ctx.rate_limiter.acquire(self.ctx.integration_id, self.platform)
        started = time.monotonic()
        try:
            async with self.ctx.domain_limiter.slot(self.domain):
                _, body, headers = await request_json(self.ctx.session, conn, url)
        except RestRateLimitedError as exc:
            await self.ctx.rate_limiter.backoff(self.platform, exc.retry_after)
            raise
        API_LATENCY.labels(vendor=self.platform, stream=self.stream).observe(
            time.monotonic() - started
        )
        return body, headers

    async def collect(self) -> AsyncIterator[Dict[str, Any]]:
        stream = self.stream_spec
        conn = await asyncio.to_thread(self._load_conn)
        self._host = urlsplit(conn.base_url).hostname or self.platform
        await refuse_metadata(conn.base_url)

        state = dict(self.ctx.cursor or {})
        backfill = "backfill_from_ts" in state
        until: Optional[int] = None
        overlap_ms = 0
        shape = _shape(stream)
        if backfill:
            if stream.cursor is None:
                raise RestResponseError(
                    "este stream não tem coleta incremental; sem data, não há janela a refazer"
                )
            until = _iso_ms(state["backfill_to_ts"])
            state = {"since_ms": _iso_ms(state["backfill_from_ts"])}
        elif state.get("shape") != shape:
            # A definição mudou: a página salva é de outra consulta. O horário continua.
            state = {k: state[k] for k in ("since_ms", "seen") if k in state}
        since: Optional[int] = None
        if stream.cursor is not None:
            since = state.get("since_ms")
            if not isinstance(since, int):
                since = int(time.time() * 1000) - stream.cursor.lookback_minutes * 60_000
            if not backfill:
                overlap_ms = stream.cursor.overlap_minutes * 60_000
        asked = None if since is None else since - overlap_ms
        seen: Dict[str, int] = dict(state.get("seen") or {})
        high: Optional[int] = state.get("high_ms")
        position: Dict[str, Any] = dict(state.get("page") or {})
        if position.get("url") and _origin(str(position["url"])) != _origin(conn.base_url):
            # A URL base da integração mudou; a página salva levaria a credencial ao host antigo.
            position = {}
        # Páginas com registro já lidas nesta janela, tamanho da última e da maior.
        read, last, largest = (state.get("progress") or (0, 0, 0)) if position else (0, 0, 0)

        def _save(page: Optional[Dict[str, Any]]) -> None:
            if backfill:
                return  # o job não retoma do meio: ou lê a janela toda, ou falha
            cursor: Dict[str, Any] = {"shape": shape}
            if since is not None:
                cursor.update(since_ms=since, seen=seen)
            if page:
                cursor.update(page=page, progress=[read, last, largest])
                if high is not None:
                    cursor["high_ms"] = high
            self.ctx.cursor = cursor

        def _trim(moment: Optional[int]) -> None:
            nonlocal seen
            seen = _newest(seen, 0 if moment is None else (moment - overlap_ms) // 1000)

        pages = empty = throttled = 0
        untimed = False
        previous_ids: Optional[List[str]] = None
        while True:
            url = page_url(conn, stream, asked, position)
            try:
                body, headers = await self._fetch(conn, url)
            except RestRateLimitedError:
                # Levantar aqui restauraria o cursor do começo do ciclo, e o próximo tomaria
                # 429 na mesma página para sempre. A página já lida fica valendo.
                if backfill:
                    throttled += 1
                    if throttled > _MAX_BACKFILL_STALLS:
                        raise
                    continue  # o ``acquire`` espera o Retry-After
                if pages == 0:
                    raise
                _trim(asked)
                _save(position)
                self.mark_cycle_capped()
                return
            except aiohttp.ClientResponseError as exc:
                numbered = stream.pagination.type in ("page", "offset")
                if numbered and read and _past_the_end(exc.status, stream, read, last, largest):
                    break
                # Token de página vencido: volta ao começo da janela, sem travar.
                opaque = stream.pagination.type in _OPAQUE and bool(position)
                if backfill or not is_stale_cursor_response(exc.status, has_opaque_token=opaque):
                    raise
                log_stale_cursor(
                    f"{self.platform}/{self.stream}", status=exc.status,
                    integration_id=self.ctx.integration_id, token_field="page",
                    resume_from=since,
                )
                _trim(asked)
                _save(None)
                return
            throttled = 0

            page = read_page(stream, conn, url, body, headers, position)
            if not page.found:
                logger.warning(
                    "%s/%s: %r não existe na resposta; nenhum registro lido",
                    self.platform, self.stream, stream.records_path,
                )
            ids = [record_id(stream, r) for r in page.records]
            if ids and ids == previous_ids:
                if stream.pagination.type == "page" and read >= 2:
                    break  # a API repete a última página quando o número passa do fim
                message = "página repetida; a API parece ignorar a paginação configurada"
                if backfill:
                    raise RestResponseError(message)
                logger.warning("%s/%s: %s", self.platform, self.stream, message)
                _trim(asked)
                _save(None)
                return
            previous_ids = ids

            now_ms = int(time.time() * 1000)
            for record, rid in zip(page.records, ids):
                moment = record_time_ms(stream, record)
                if moment is None:
                    untimed = untimed or stream.cursor is not None
                else:
                    if until is not None and not (asked or 0) // 1000 <= moment // 1000 <= until // 1000:
                        continue
                    # Relógio adiantado na fonte não pode empurrar a janela para o futuro.
                    moment = min(moment, now_ms)
                    high = moment if high is None else max(high, moment)
                    short = _short_id(rid)
                    known = short in seen
                    seen[short] = moment // 1000
                    if known:
                        continue
                yield record

            if page.records:
                empty = 0
                read, last, largest = read + 1, len(page.records), max(largest, len(page.records))
            else:
                empty += 1
            if page.next is None or page.next == position:
                break
            position = page.next
            if len(seen) > 2 * _MAX_SEEN_IDS:
                _trim(asked)
            _save(position)

            pages += 1
            if backfill and empty >= _MAX_BACKFILL_STALLS:
                raise RestResponseError("a API anuncia próximas páginas, mas elas vêm vazias")
            if self.ctx.bounded_per_cycle and (
                pages >= _MAX_PAGES_PER_CYCLE or empty >= _MAX_EMPTY_PAGES
            ):
                _trim(asked)
                _save(position)
                self.mark_cycle_capped()
                return

        if untimed:
            logger.warning(
                "%s/%s: registro sem horário legível em %r; ele não avança a janela",
                self.platform, self.stream, stream.cursor.field if stream.cursor else "",
            )
        if since is not None and high is not None:
            since = max(since, high)
        _trim(since)
        _save(None)


# ── Credenciais ──────────────────────────────────────────────────────────

_SECRET_KEYS = {
    "bearer": ("api_token",),
    "header": ("api_token",),
    "query": ("api_token",),
    "basic": ("password",),
    "oauth2_client_credentials": ("client_secret",),
}


def load_credentials(integration_id: int) -> Tuple[str, str, Dict[str, str]]:
    """``(url base, url do token, credenciais)`` da integração (síncrono)."""
    from ...core.url_policy import normalize_service_url
    from ...db import database, models
    from ...services import integration_secrets

    with database.SessionLocal() as db:
        integ = db.get(models.Integration, integration_id)
        if integ is None:
            raise RestResponseError(f"integração {integration_id} não encontrada")
        base = normalize_service_url(integ.base_url or "")
        if not base:
            raise RestResponseError(f"integração {integration_id} sem URL base")
        config = json.loads(integ.config_json or "{}")
        values = {"username": config.get("username") or "", "client_id": integ.client_id or ""}
        for keys in _SECRET_KEYS.values():
            for key in keys:
                values[key] = integration_secrets.read_secret(integ, key) or ""
        auth_url = normalize_service_url(config.get("auth_url") or "") or base
        return base, auth_url, values


async def fetch_token(
    session: aiohttp.ClientSession, spec: ConnectorSpec, auth_url: str, creds: Mapping[str, Any]
) -> Dict[str, Any]:
    """OAuth2 ``client_credentials`` com a credencial no corpo."""
    form = {
        "grant_type": "client_credentials",
        "client_id": str(creds.get("client_id") or ""),
        "client_secret": str(creds.get("client_secret") or ""),
    }
    if not form["client_id"] or not form["client_secret"]:
        raise RestResponseError("credencial ausente: client_id/client_secret")
    if spec.auth.scope:
        form["scope"] = spec.auth.scope
    async with session.post(
        f"{auth_url.rstrip('/')}{spec.auth.token_path}", data=form,
        headers={"Accept": "application/json"}, allow_redirects=False,
    ) as resp:
        if resp.status != 200:
            raise _http_error(resp)
        data = await _read_json(resp)
    token = data.get("access_token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        raise RestResponseError("o endpoint de token não devolveu access_token")
    try:
        expires = max(60, int(data.get("expires_in") or 3600))
    except (TypeError, ValueError):
        expires = 3600
    return {"access_token": token, "expires_in": expires}


def _refresher(spec: ConnectorSpec):
    async def _refresh(integration_id: int) -> Dict[str, object]:
        if spec.auth.type != "oauth2_client_credentials":
            return {"access_token": "", "expires_in": 3600}
        _, auth_url, creds = await asyncio.to_thread(load_credentials, integration_id)
        await refuse_metadata(auth_url)
        timeout = aiohttp.ClientTimeout(total=30)
        async with network_guard.client_session(timeout=timeout) as session:
            return await fetch_token(session, spec, auth_url, creds)

    return _refresh


# ── Prévia (uma página, sem gravar nada) ─────────────────────────────────


async def preview(
    spec: ConnectorSpec, stream: StreamSpec, config: Mapping[str, Any], *, limit: int = 5
) -> Dict[str, Any]:
    """Faz o primeiro pedido com credencial digitada na tela e diz o que a definição
    enxerga: registros, ID, horário e próxima página."""
    from ...core.url_policy import normalize_service_url

    base = normalize_service_url(str(config.get("base_url") or ""))
    if not base:
        raise RestResponseError("informe a URL base")
    auth_url = normalize_service_url(str(config.get("auth_url") or "")) or base
    await refuse_metadata(base, auth_url)
    timeout = aiohttp.ClientTimeout(total=25)
    async with network_guard.client_session(timeout=timeout) as session:
        bearer = ""
        if spec.auth.type == "oauth2_client_credentials":
            bearer = (await fetch_token(session, spec, auth_url, config))["access_token"]
        conn = build_connection(spec, base, config, bearer)
        since = None
        if stream.cursor is not None:
            since = int(time.time() * 1000) - stream.cursor.lookback_minutes * 60_000
        url = page_url(conn, stream, since, {})
        started = time.monotonic()
        _, body, headers = await request_json(session, conn, url)
        elapsed = (time.monotonic() - started) * 1000.0
        page = read_page(stream, conn, url, body, headers, {})
    warnings: List[str] = []
    if not page.found:
        warnings.append("records_missing")
    elif not page.records:
        warnings.append("no_records")
    ids = [record_id(stream, r) for r in page.records]
    if page.records:
        if stream.id_path and any(i.startswith("sha256:") for i in ids):
            warnings.append("id_missing")
        elif len(set(ids)) != len(ids):
            warnings.append("id_repeated")
        if stream.cursor and any(record_time_ms(stream, r) is None for r in page.records):
            warnings.append("time_unreadable")
    return {
        "records": page.records[:limit],
        "record_count": len(page.records),
        "has_next_page": page.next is not None,
        "warnings": warnings,
        "top_level_keys": sorted(body)[:50] if isinstance(body, dict) else [],
        "latency_ms": round(elapsed, 1),
    }


def _probe(spec: ConnectorSpec):
    async def _test(config: Dict[str, Any]):
        from ..output.base import TestResult

        try:
            result = await preview(spec, spec.streams[0], config)
        except RestRateLimitedError:
            return TestResult.passed("A API respondeu com limite de taxa (429): credencial aceita.")
        except aiohttp.ClientResponseError as exc:
            hint = "Confira a credencial." if exc.status in (401, 403) else "Confira a URL base."
            return TestResult.failed(f"Falha (HTTP {exc.status}). {hint}")
        except (RestResponseError, ValueError) as exc:
            return TestResult.failed(str(exc))
        except Exception as exc:  # noqa: BLE001
            return TestResult.failed(
                f"Não foi possível conectar: {network_guard.connection_error_text(exc)}"
            )
        return TestResult.passed(
            f"Conexão OK — {result['record_count']} registro(s) na primeira página.",
            latency_ms=result["latency_ms"],
        )

    return _test


# ── Banco → registry ─────────────────────────────────────────────────────


def platform_for(slug: str) -> str:
    return PLATFORM_PREFIX + slug


def parse_spec(raw: Any) -> ConnectorSpec:
    spec = ConnectorSpec.model_validate(json.loads(raw) if isinstance(raw, str) else raw)
    check_spec(spec)
    return spec


def _auth_fields(spec: ConnectorSpec) -> tuple:
    from ..registry import AuthField

    hint = f"Ex.: {spec.base_url_example}" if spec.base_url_example else None
    fields = [AuthField(key="base_url", label="URL base", type="url", required=True, help_text=hint)]
    kind = spec.auth.type
    if kind == "oauth2_client_credentials":
        if spec.auth.separate_host:
            fields.append(AuthField(key="auth_url", label="URL do servidor de token", type="url", required=True))
        fields += [
            AuthField(key="client_id", label="Client ID", type="string", required=True),
            AuthField(key="client_secret", label="Client Secret", type="secret", required=True),
        ]
    elif kind == "basic":
        fields += [
            AuthField(key="username", label="Usuário", type="string", required=True),
            AuthField(key="password", label="Senha", type="secret", required=True),
        ]
    elif kind != "none":
        fields.append(AuthField(key="api_token", label="Chave ou token da API", type="secret", required=True))
    return tuple(fields)


def publish(
    slug: str, display_name: str, description: str, docs_url: Optional[str], spec: ConnectorSpec
) -> None:
    """Coloca o conector no registry deste processo."""
    from ..queues import Q_BULK, T_COLLECT_BULK
    from ..registry import CollectorRegistration, PlatformRegistration, replace_dynamic_platform

    platform = platform_for(slug)
    refresh = _refresher(spec)
    streams = [
        CollectorRegistration(
            platform=platform,
            stream=s.name,
            collector_cls=type(
                f"Rest_{slug}_{s.name}_Collector",
                (RestDeclarativeCollector,),
                {"platform": platform, "stream": s.name, "event_type": f"{platform}.{s.name}",
                 "spec": spec, "stream_spec": s,
                 "supports_backfill": s.cursor is not None},
            ),
            refresh_fn=refresh,
            schedule=timedelta(seconds=s.schedule_seconds),
            queue=Q_BULK,
            task_name=T_COLLECT_BULK,
        )
        for s in spec.streams
    ]
    replace_dynamic_platform(
        PlatformRegistration(
            platform=platform,
            display_name=display_name,
            category="Conectores REST",
            description=description,
            icon_id="network",
            docs_url=docs_url,
            order=85,
            test_fn=_probe(spec),
            required_secrets=_SECRET_KEYS.get(spec.auth.type, ()),
            capabilities=frozenset(
                {"catalog", "auth:test", *(f"collect:{s.name}" for s in spec.streams)}
            ),
            auth_fields=_auth_fields(spec),
        ),
        streams,
    )


_lock = threading.RLock()
_state: Dict[str, Any] = {"expires": 0.0, "published": {}, "busy": False, "epoch": 0}


def invalidate() -> None:
    _state["epoch"] += 1  # uma leitura em curso não pode valer por cima deste aviso
    _state["expires"] = 0.0


def sync() -> None:
    """Espelha ``rest_connectors`` no registry, com cache de ``_SYNC_TTL_S``. Banco
    fora mantém o que já está publicado. Só republica o que mudou de revisão."""
    if time.monotonic() < _state["expires"]:
        return
    with _lock:
        # ``busy``: a publicação consulta o registry, que volta aqui na mesma thread.
        if _state["busy"] or time.monotonic() < _state["expires"]:
            return
        _state["busy"], epoch = True, _state["epoch"]
        try:
            _load()
        finally:
            # Só no fim: antes disso outra thread veria o registry vazio como atual. Vale
            # também na falha, para banco fora não virar uma tentativa por chamada.
            _state["busy"] = False
            if _state["epoch"] == epoch:
                _state["expires"] = time.monotonic() + _SYNC_TTL_S


def _load() -> None:
    from ...db import database, models
    from ..registry import remove_dynamic_platform

    table = models.RestConnector
    published: Dict[str, Any] = _state["published"]
    with database.SessionLocal() as db:
        current = {
            slug: (rid, rev) for slug, rid, rev in db.query(table.slug, table.id, table.revision)
        }
        changed = [s for s, version in current.items() if published.get(s) != version]
        rows = db.query(table).filter(table.slug.in_(changed)).all() if changed else []
    for row in rows:
        try:
            publish(row.slug, row.display_name, row.description or "", row.docs_url,
                    parse_spec(row.spec))
        except ValueError:
            # Definição de outra versão do produto: não derruba as demais.
            logger.exception("conector REST %r inválido; não publicado", row.slug)
        published[row.slug] = current[row.slug]
    for slug in set(published) - set(current):
        remove_dynamic_platform(platform_for(slug))
        published.pop(slug, None)


def skeleton_rules(display_name: str, stream: StreamSpec) -> Dict[str, Any]:
    """Versão 1 do mapping de um stream: OCSF válido, com horário e ID do registro."""
    from .custom_json import skeleton_rules as base

    payload = base(stream.name, stream.ocsf_class_uid)
    for rule in payload["rules"]:
        if rule["target"] == "normalized.metadata.product.vendor_name":
            rule["const"] = display_name
        if rule["target"] == "normalized.time" and stream.cursor is not None:
            rule.clear()
            rule.update(
                target="normalized.time", source=stream.cursor.field, type_cast="iso_to_epoch",
                default_from="ingest_time", required=True,
            )
        elif rule["target"] == "normalized.time":
            rule.clear()
            rule.update(
                target="normalized.time", source="_ingest.received_at", type_cast="iso_to_epoch",
                default_from="ingest_time", required=True,
            )
    if stream.id_path:
        payload["rules"].append(
            {"target": "normalized.metadata.uid", "source": stream.id_path, "type_cast": "to_str"}
        )
    return payload


def _register() -> None:
    from ..registry import register_platform_resolver

    register_platform_resolver(PLATFORM_PREFIX, sync)


_register()
