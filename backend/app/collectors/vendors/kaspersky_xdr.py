"""Kaspersky Next XDR Expert — alertas e incidentes (casos) pela REST API do XDR.

Vendor novo = 1 módulo, ZERO core. A API é a REST do XDR Expert (OSMP), servida
em ``https://api.<FQDN do XDR>/xdr/api/v1`` e autenticada por **token de API de
usuário** (``Authorization: Bearer <token>``, criado em *Configurações → Tokens
de API*, com os métodos marcados um a um):

- ``GET /xdr/api/v1/alerts`` — alertas (``{"Total": N, "Alerts": [...]}``);
- ``GET /xdr/api/v1/incidents`` — incidentes (``{"Total": N, "Incidents": [...]}``);
- ``GET /xdr/api/v1/tenants`` — tenants que o dono do token lê (descoberta).

Os dois de listagem exigem ``tenantID`` (repetível, OU), devolvem 100 itens por
página (``page`` 1-based), ordenados de forma DECRESCENTE pelo ``timestampField``,
e filtram por ``from``/``to`` (RFC 3339) nesse mesmo campo.

**Por que não paginar.** Ordem decrescente + dado mudando durante a leitura é o
pior caso de paginação por offset: um alerta atualizado sai da janela entre a
página 1 e a 2, a lista anda uma posição e o vizinho nunca é lido. O coletor
então NÃO pagina: dimensiona cada janela ``[from, to]`` pelo ``Total`` da
resposta para que ela caiba numa página só (uma leitura = um retrato atômico).
``Total`` maior que a página encolhe a janela na proporção e repete; a largura
fica no cursor (``span``) e dobra a cada janela que coube. Só quando nem uma
janela de 1 ms cabe (rajada real no mesmo milissegundo) ele pagina — com aviso.
Se o servidor recusar frações de segundo, o piso vira 1 s.

**Campo de tempo e o que muda.** Incidentes filtram por ``updatedAt``: toda
mudança (status, responsável, alerta novo) volta como versão nova. Alertas
também, nas versões do XDR que aceitam ``timestampField=updatedAt``; a 1.1.9 só
documenta ``lastSeen``/``firstSeen`` e responde 400 ``invalid timestamp field``.
Nesse caso o coletor cai para ``lastSeen`` SOZINHO (e tenta ``updatedAt`` de novo
uma vez por dia — um upgrade do XDR volta ao modo bom sem intervenção), e liga
duas compensações:

- **sobreposição de 1 h**: ``lastSeen`` é o instante do último EVENTO, que pode
  ser bem anterior à criação do alerta (correlação sobre janela de eventos);
- **lista de acompanhamento**: alertas abertos (``new``/``inProgress``) ficam no
  cursor (até 300, por 7 dias) e são relidos pelo ``id`` a cada 5 min — é assim
  que o fechamento, a atribuição e a entrada num incidente chegam mesmo sem um
  filtro por ``updatedAt``.

**Cursor.** ``{"since", "span", "ts", "ts_checked", "caught_up", "boundary",
"watch", "watch_at", "tenants", "tenants_at", "whole_seconds"}``. ``since`` é o
progresso real (o watermark). Quando o ciclo anterior alcançou o "agora", o
seguinte recomeça ``overlap`` antes (2 min no modo ``updatedAt``, 1 h no
``lastSeen``) e a memória de fronteira (``cursor_boundary``) pula o que já saiu,
pela chave ``InternalID:UpdatedAt`` — uma versão nova sai de novo, como deve. No
meio de um backlog (teto por ciclo) não há sobreposição: reler 1 h a cada ciclo
sem avançar seria poison-loop. O ``to`` nunca passa de ``agora − 60 s``.

**Volume por item.** ``withAffected=true`` traz ativos e contas com detalhe;
``withEvents=true`` traz os eventos normalizados de origem, cortados nos
:data:`_MAX_ORIGINAL_EVENTS` primeiros (o total real fica em
``OriginalEventsTotal``) para um alerta com milhares de eventos não estourar o
teto de mensagem do pipeline.

**Erros.** 429/503 esperam o ``Retry-After`` curto dentro do ciclo; longo vai ao
Celery, ou encerra o ciclo no último ponto gravado se ele já andou. 403 (o XDR
responde 403 também para token inexistente/desativado) e 401 sobem como erro
HTTP — o pipeline marca a integração. O token vem do store de segredos, vai só
no header e nunca aparece em erro, log ou teste de conexão; sem seguir redirect,
URL pela política de URL do core.

Docs: https://support.kaspersky.com/xdr-expert/1.1.9/249604 (REST API),
``269296`` (alerts), ``269340`` (incidents), ``269295`` (tenants), ``268775``
(autorização), ``269125``/``269168`` (modelos de alerta e incidente).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

import aiohttp

from ...core import network_guard
from ..base import BaseCollector, CollectorContext, _parse_iso_utc_naive
from ..cursor_boundary import BoundaryKeys
from ..metrics import API_LATENCY
from ._rate_limit import VendorRateLimitedError

logger = logging.getLogger(__name__)

PLATFORM = "kaspersky_xdr"
_API_PREFIX = "/xdr/api/v1"
#: Sufixos que o operador costuma colar junto da URL (o da API e o da API KUMA).
_PASTED_SUFFIXES = ("/xdr/api/v1", "/xdr/api/v2.1/kuma", "/xdr/api", "/xdr")

#: Página fixa da API (não há ``pageSize``).
_PAGE_SIZE = 100
#: ``tenantID`` vai na query string, repetido: 100 UUIDs ≈ 4,7 KB de URL, abaixo
#: do teto de 8 KB comum em proxy reverso. Mais que isso: uma integração por grupo.
_MAX_TENANTS = 100
#: Pedidos por ciclo, por stream. No teto o cursor já aponta para o que falta.
_MAX_REQUESTS_PER_CYCLE = 40
#: Páginas lidas numa janela mínima que ainda não cabe numa página (raro).
_MAX_DENSE_PAGES = 30
#: A janela não chega ao "agora": item gravado com instante anterior pode ainda
#: não estar visível na leitura.
_SETTLE_LAG = timedelta(seconds=60)
_MIN_SPAN_FRACTION = timedelta(milliseconds=1)
_MIN_SPAN_WHOLE = timedelta(seconds=1)
#: Janelas consecutivas dentro do mesmo ciclo se sobrepõem 1 s (a inclusividade de
#: ``from``/``to`` não é documentada); o dedupe do ciclo segura a repetição.
_SEAM = timedelta(seconds=1)
_TENANTS_TTL = timedelta(hours=1)
_TS_REPROBE = timedelta(hours=24)
_MAX_ORIGINAL_EVENTS = 20

#: Lista de acompanhamento (só no modo sem ``updatedAt``).
_WATCH_MAX = 300
_WATCH_BATCH = 50
_WATCH_INTERVAL = timedelta(minutes=5)
_WATCH_TTL = timedelta(days=7)

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=90)
_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=25)
_MAX_INLINE_WAIT = 30
_INLINE_RETRIES = 3
_DEFAULT_INLINE_WAIT = 5
_DEFAULT_RETRY_AFTER = 60
_ERROR_TEXT_MAX = 200

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


# ── Streams ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TimeMode:
    """Um ``timestampField`` aceito pela API: o parâmetro, o campo do item e a sobreposição."""

    param: str
    field: str
    overlap: timedelta


@dataclass(frozen=True)
class StreamSpec:
    path: str
    list_key: str
    #: Em ordem de preferência; o 1º é o que acompanha toda mudança do item.
    modes: Tuple[TimeMode, ...]
    #: Status "em aberto" — acompanhados pelo ``id`` quando o modo não é o 1º.
    open_statuses: frozenset
    extra_params: Tuple[Tuple[str, str], ...]
    max_window: timedelta
    cold_start: timedelta


ALERTS = StreamSpec(
    path="alerts",
    list_key="Alerts",
    modes=(
        TimeMode("updatedAt", "UpdatedAt", timedelta(minutes=2)),
        TimeMode("lastSeen", "LastEventTime", timedelta(hours=1)),
    ),
    open_statuses=frozenset({"new", "inProgress"}),
    extra_params=(("withAffected", "true"), ("withEvents", "true")),
    max_window=timedelta(hours=24),
    cold_start=timedelta(hours=24),
)

INCIDENTS = StreamSpec(
    path="incidents",
    list_key="Incidents",
    modes=(
        TimeMode("updatedAt", "UpdatedAt", timedelta(minutes=2)),
        TimeMode("createdAt", "CreatedAt", timedelta(minutes=10)),
    ),
    open_statuses=frozenset({"open", "new", "inProgress", "hold"}),
    extra_params=(("withAffected", "true"),),
    max_window=timedelta(hours=24),
    cold_start=timedelta(hours=24),
)

SPECS: Dict[str, StreamSpec] = {"alerts": ALERTS, "incidents": INCIDENTS}


# ── Erros ────────────────────────────────────────────────────────────────


class KasperskyXdrRateLimitedError(VendorRateLimitedError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(retry_after, vendor=PLATFORM)


class KasperskyXdrConfigError(ValueError):
    """URL, token ou tenants inválidos (mensagem sem segredo)."""


class KasperskyXdrContractError(RuntimeError):
    """A resposta não segue o contrato documentado da API."""


class KasperskyXdrApiError(aiohttp.ClientResponseError):
    """Erro HTTP do XDR (401/403 marcam erro de autenticação no pipeline).

    Montado SÓ a partir da resposta: o ``request_info`` de um ``raise_for_status``
    levaria o header ``Authorization`` do pedido para o log de exceção.
    """

    def __init__(self, resp: aiohttp.ClientResponse, message: str) -> None:
        info = aiohttp.RequestInfo(resp.url, resp.method, resp.headers, resp.url)
        super().__init__(
            info, getattr(resp, "history", ()), status=resp.status, message=message, headers=resp.headers,
        )


class _Throttled(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"throttled retry_after={retry_after}")
        self.retry_after = retry_after


class _BadTimestampField(Exception):
    """400 ``invalid timestamp field``: esta versão do XDR não aceita o campo."""


class _BadTimeFormat(Exception):
    """400 ``cannot parse from/to``: o servidor não aceita o formato do instante."""


# ── Configuração ─────────────────────────────────────────────────────────


def api_base(raw: Optional[str]) -> str:
    """``https://api.<fqdn>[:porta]`` validada pela política de URL do core.

    Aceita a URL colada com o caminho da API (``…/xdr/api/v1``) e o remove. HTTPS
    obrigatório: o token de API dá acesso aos alertas de todos os tenants dele.
    """
    from ...core.url_policy import normalize_service_url

    text = (raw or "").strip()
    stripped = text.rstrip("/")
    for suffix in _PASTED_SUFFIXES:
        if stripped.lower().endswith(suffix):
            stripped = stripped[: -len(suffix)]
            break
    try:
        base = normalize_service_url(stripped)
    except ValueError as exc:
        raise KasperskyXdrConfigError(f"URL da API inválida: {exc}") from exc
    if not base:
        raise KasperskyXdrConfigError(
            "informe a URL da API do XDR (ex.: https://api.xdr.example.com)"
        )
    if urlsplit(base).scheme != "https":
        raise KasperskyXdrConfigError("use https:// — o token de API não pode trafegar em claro")
    return base.rstrip("/")


def check_token(raw: Optional[str]) -> str:
    token = (raw or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise KasperskyXdrConfigError("token de API não configurado")
    if len(token) < 16 or any(c.isspace() for c in token):
        raise KasperskyXdrConfigError(
            "token em formato inesperado — copie o token exibido UMA vez em Configurações → Tokens de API"
        )
    return token


def parse_tenants(raw: Optional[str]) -> Tuple[str, ...]:
    """``"uuid1, uuid2"`` → tenants sem repetição (minúsculas). Vazio = descobrir."""
    parts = [p for p in re.split(r"[,;\s]+", (raw or "").strip()) if p]
    bad = [p for p in parts if not _UUID_RE.match(p)]
    if bad:
        raise KasperskyXdrConfigError(
            "ID de tenant inválido (esperado UUID): " + ", ".join(p[:40] for p in bad[:3])
        )
    tenants = tuple(dict.fromkeys(p.lower() for p in parts))
    if len(tenants) > _MAX_TENANTS:
        raise KasperskyXdrConfigError(
            f"{len(tenants)} tenants numa integração — o limite é {_MAX_TENANTS}; divida em mais integrações"
        )
    return tenants


def _load_settings(integration_id: int) -> Dict[str, Any]:
    """URL, token, TLS e tenants da integração (sync, rodar em thread)."""
    from ...db import database, models
    from ...services import integration_secrets

    with database.SessionLocal() as db:
        integ = db.get(models.Integration, integration_id)
        if integ is None:
            raise RuntimeError(f"kaspersky_xdr: integração {integration_id} não encontrada")
        return {
            "base_url": integ.base_url or "",
            "token": integration_secrets.read_secret(integ, "client_secret") or "",
            "verify_ssl": True if integ.verify_ssl is None else bool(integ.verify_ssl),
            "tenants": integ.tenant_id or "",
        }


# ── Tempo ────────────────────────────────────────────────────────────────


def _utcnow() -> datetime:
    """Agora em UTC, naive e truncado ao milissegundo."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def _iso(moment: datetime) -> str:
    """RFC 3339 UTC; frações só quando existem (até ms)."""
    if moment.microsecond:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _floor_second(moment: datetime) -> datetime:
    return moment.replace(microsecond=0)


def _ceil_second(moment: datetime) -> datetime:
    return moment if not moment.microsecond else moment.replace(microsecond=0) + timedelta(seconds=1)


def _round_span(span: timedelta, whole_seconds: bool) -> timedelta:
    """Largura de janela representável no formato que o servidor aceita (ms ou s)."""
    if whole_seconds:
        return max(_MIN_SPAN_WHOLE, timedelta(seconds=math.floor(span.total_seconds())))
    return max(_MIN_SPAN_FRACTION, timedelta(milliseconds=math.floor(span.total_seconds() * 1000)))


def _bounds(frm: datetime, span: timedelta, limit: datetime, whole_seconds: bool) -> Tuple[datetime, datetime]:
    """``[frm, to]`` exatamente como vai na query: o ``to - frm`` medido é o enviado.

    Em segundos inteiros o início é truncado e o fim arredondado para cima, sem
    passar de ``frm + span`` — senão uma janela de 1 s pedida a partir de ``:10.3``
    viraria ``:10..:12`` e nunca chegaria ao piso.
    """
    if whole_seconds:
        frm = _floor_second(frm)
        return frm, min(frm + span, _ceil_second(limit))
    return frm, min(frm + span, limit)


def _parse_retry_after(value: Optional[str], default: int) -> int:
    try:
        return max(1, int(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _get_ci(body: Dict[str, Any], key: str) -> Any:
    """Campo de topo sem depender da caixa (a doc mostra ``Total``/``Alerts``)."""
    if key in body:
        return body[key]
    low = key.lower()
    for k, v in body.items():
        if isinstance(k, str) and k.lower() == low:
            return v
    return None


# ── Transporte ───────────────────────────────────────────────────────────


def _scrub(text: Any, token: str) -> str:
    out = str(text)[:_ERROR_TEXT_MAX]
    return out.replace(token, "***") if token else out


async def _json_or_none(resp: aiohttp.ClientResponse) -> Any:
    try:
        return await resp.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return None


def _api_message(body: Any, token: str) -> str:
    """``{"message", "details"}`` → texto sem token."""
    if not isinstance(body, dict):
        return ""
    msg = _scrub(body.get("message") or body.get("Message") or "", token)
    details = body.get("details") or body.get("Details")
    if details and isinstance(details, (str, int, float)):
        msg = f"{msg} ({_scrub(details, token)})" if msg else _scrub(details, token)
    return msg


_HINT_403 = (
    "o XDR responde 403 para token inexistente, expirado ou de usuário desativado, para token "
    "sem o método da API marcado e para usuário sem o direito 'Alertas e incidentes' nos tenants "
    "pedidos — confira o token em Configurações → Tokens de API e os papéis do dono dele"
)


async def _get(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    path: str,
    params: Sequence[Tuple[str, str]],
    *,
    ssl: Any,
    timeout: aiohttp.ClientTimeout,
) -> Any:
    """Um GET na API → JSON decodificado, ou exceção com mensagem limpa."""
    url = f"{base}{_API_PREFIX}/{path}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with session.get(
        url, params=list(params), headers=headers, allow_redirects=False, timeout=timeout, ssl=ssl,
    ) as resp:
        if resp.status in (429, 503):
            default = _DEFAULT_INLINE_WAIT if resp.status == 429 else _DEFAULT_RETRY_AFTER
            raise _Throttled(_parse_retry_after(resp.headers.get("Retry-After"), default))
        if 300 <= resp.status < 400:
            raise KasperskyXdrApiError(
                resp, f"redirecionamento recusado (HTTP {resp.status}) — informe a URL da API (https://api.<FQDN do XDR>)"
            )
        body = await _json_or_none(resp)
        message = _api_message(body, token)
        low = message.lower()
        if resp.status == 400:
            if "timestamp" in low:
                raise _BadTimestampField(message)
            if "parse" in low and ("from" in low or "to" in low):
                raise _BadTimeFormat(message)
            if "authorization" in low:
                raise KasperskyXdrApiError(resp, "header de autorização recusado — confira o token de API")
            raise KasperskyXdrApiError(resp, f"pedido recusado pelo XDR: {message or 'HTTP 400'}")
        if resp.status == 401:
            raise KasperskyXdrApiError(resp, "token de API inválido ou expirado — gere outro em Configurações → Tokens de API")
        if resp.status == 403:
            raise KasperskyXdrApiError(resp, f"acesso negado ({message or 'access denied'}) — {_HINT_403}")
        if resp.status == 404:
            raise KasperskyXdrApiError(
                resp, "rota da API não encontrada — informe a URL da API do XDR sem caminho "
                "(ex.: https://api.xdr.example.com)",
            )
        if resp.status != 200:
            raise KasperskyXdrApiError(resp, message or f"HTTP {resp.status}")
    return body


def _page_body(body: Any, spec: StreamSpec) -> Tuple[int, List[Dict[str, Any]]]:
    """``{"Total", "Alerts"|"Incidents"}`` → (total, itens), validado."""
    if not isinstance(body, dict):
        raise KasperskyXdrContractError(f"resposta de /{spec.path} não é um objeto JSON")
    items = _get_ci(body, spec.list_key)
    if items is None:
        items = []
    if not isinstance(items, list):
        raise KasperskyXdrContractError(f"resposta de /{spec.path} sem a lista {spec.list_key}")
    items = [i for i in items if isinstance(i, dict)]
    total = _get_ci(body, "Total")
    if isinstance(total, bool) or not isinstance(total, int) or total < len(items):
        # Sem Total confiável: página cheia é tratada como "pode haver mais".
        total = len(items) + (1 if len(items) >= _PAGE_SIZE else 0)
    return total, items


def _tenant_ids(body: Any) -> Tuple[str, ...]:
    if isinstance(body, dict):
        body = _get_ci(body, "Tenants")
    if not isinstance(body, list):
        raise KasperskyXdrContractError("resposta de /tenants não é uma lista")
    ids = []
    for t in body:
        if isinstance(t, dict):
            tid = t.get("ID") or t.get("Id") or t.get("id")
            if isinstance(tid, str) and _UUID_RE.match(tid):
                ids.append(tid.lower())
    return tuple(dict.fromkeys(ids))


def _trim_events(item: Dict[str, Any]) -> Dict[str, Any]:
    events = item.get("OriginalEvents")
    if isinstance(events, list) and len(events) > _MAX_ORIGINAL_EVENTS:
        item["OriginalEventsTotal"] = len(events)
        item["OriginalEvents"] = events[:_MAX_ORIGINAL_EVENTS]
    return item


# ── Coletor ──────────────────────────────────────────────────────────────


class _Budget:
    """Pedidos restantes no ciclo (``None`` = sem teto: backfill)."""

    def __init__(self, limit: Optional[int]) -> None:
        self.limit = limit
        self.used = 0

    def exhausted(self) -> bool:
        return self.limit is not None and self.used >= self.limit


class _KasperskyXdrCollector(BaseCollector):
    """Janelas de uma página só, dimensionadas pelo ``Total``."""

    platform = PLATFORM
    spec: StreamSpec

    def __init__(self, ctx: CollectorContext) -> None:
        super().__init__(ctx)
        self._host = ""
        self._base = ""
        self._token = ""
        self._ssl: Any = None
        self._tenants: Tuple[str, ...] = ()
        self._whole_seconds = False
        self._progress = False
        self._emitted: Set[str] = set()

    @property
    def domain(self) -> str:
        return self._host or "kaspersky-xdr"

    # ── HTTP com throttling ───────────────────────────────────────────────

    async def _call(self, path: str, params: Sequence[Tuple[str, str]], budget: _Budget) -> Any:
        attempt = 0
        while True:
            await self.ctx.rate_limiter.acquire(self.ctx.integration_id, self.platform)
            budget.used += 1
            started = time.monotonic()
            try:
                async with self.ctx.domain_limiter.slot(self.domain):
                    return await _get(
                        self.ctx.session, self._base, self._token, path, params,
                        ssl=self._ssl, timeout=_REQUEST_TIMEOUT,
                    )
            except _Throttled as exc:
                attempt += 1
                if exc.retry_after > _MAX_INLINE_WAIT or attempt > _INLINE_RETRIES:
                    raise
                logger.info(
                    "kaspersky_xdr %s: throttling — nova tentativa em %ss (%d/%d, integration=%s)",
                    self.stream, exc.retry_after, attempt, _INLINE_RETRIES, self.ctx.integration_id,
                )
                await asyncio.sleep(exc.retry_after)
            finally:
                API_LATENCY.labels(vendor=self.platform, stream=self.stream).observe(time.monotonic() - started)

    def _list_params(
        self, mode: Optional[TimeMode], frm: Optional[datetime], to: Optional[datetime], page: int,
        ids: Sequence[str] = (),
    ) -> List[Tuple[str, str]]:
        params: List[Tuple[str, str]] = [("tenantID", t) for t in self._tenants]
        if mode is not None and frm is not None and to is not None:
            params += [("timestampField", mode.param), ("from", _iso(frm)), ("to", _iso(to))]
        params += [("id", i) for i in ids]
        params += list(self.spec.extra_params)
        if page > 1:
            params.append(("page", str(page)))
        return params

    # ── tenants ───────────────────────────────────────────────────────────

    async def _resolve_tenants(self, configured: Tuple[str, ...], cursor: Dict[str, Any], budget: _Budget) -> Dict[str, Any]:
        """Tenants configurados, ou os descobertos (cacheados no cursor por 1 h)."""
        if configured:
            self._tenants = configured
            return {}
        now = _utcnow()
        cached = cursor.get("tenants")
        at = _parse_iso_utc_naive(str(cursor.get("tenants_at") or ""))
        if isinstance(cached, list) and cached and at is not None and now - at < _TENANTS_TTL:
            valid = tuple(t for t in cached if isinstance(t, str) and _UUID_RE.match(t))
            if valid:
                self._tenants = valid[:_MAX_TENANTS]
                return {"tenants": list(self._tenants), "tenants_at": cursor["tenants_at"]}
        try:
            body = await self._call("tenants", (), budget)
        except KasperskyXdrApiError as exc:
            if exc.status == 403:
                raise KasperskyXdrConfigError(
                    "sem tenants configurados e o token não lista tenants (/tenants respondeu 403) — "
                    "informe os IDs de tenant na integração ou marque o método de tenants no token"
                ) from None
            raise
        found = _tenant_ids(body)
        if not found:
            raise KasperskyXdrConfigError(
                "o XDR não devolveu nenhum tenant legível para o dono do token — confira os papéis dele"
            )
        if len(found) > _MAX_TENANTS:
            raise KasperskyXdrConfigError(
                f"o token lê {len(found)} tenants (limite {_MAX_TENANTS} por integração) — "
                "informe os IDs de tenant e divida em mais integrações"
            )
        self._tenants = found
        return {"tenants": list(found), "tenants_at": _iso(now)}

    # ── coleta ───────────────────────────────────────────────────────────

    async def collect(self) -> AsyncIterator[Dict[str, Any]]:
        cfg = await asyncio.to_thread(_load_settings, self.ctx.integration_id)
        self._base = api_base(cfg["base_url"])
        self._host = urlsplit(self._base).hostname or "kaspersky-xdr"
        self._token = check_token(cfg["token"])
        self._ssl = None if cfg["verify_ssl"] else False
        configured = parse_tenants(cfg["tenants"])

        cursor = dict(self.ctx.cursor or {})
        self._whole_seconds = bool(cursor.get("whole_seconds"))
        if "backfill_from_ts" in cursor:
            budget = _Budget(None)
            await self._resolve_tenants(configured, {}, budget)
            async for event in self._backfill(cursor, budget):
                yield event
            return
        # O teto só ENCERRA o ciclo no polling agendado (ver o gate em ``_poll``).
        budget = _Budget(_MAX_REQUESTS_PER_CYCLE)
        tenant_state = await self._resolve_tenants(configured, cursor, budget)
        async for event in self._poll(cursor, tenant_state, budget):
            yield event

    def _mode(self, cursor: Dict[str, Any]) -> Tuple[int, bool]:
        """(índice do modo, é uma re-sonda do modo preferido?)."""
        modes = self.spec.modes
        saved = cursor.get("ts")
        idx = next((i for i, m in enumerate(modes) if m.param == saved), 0)
        if idx == 0:
            return 0, False
        checked = _parse_iso_utc_naive(str(cursor.get("ts_checked") or ""))
        if checked is None or _utcnow() - checked >= _TS_REPROBE:
            return 0, True
        return idx, False

    def _key_instant(self, item: Dict[str, Any], mode: TimeMode) -> Any:
        return item.get(mode.field) or item.get("UpdatedAt") or item.get("CreatedAt")

    def _accept(self, item: Dict[str, Any], mode: TimeMode, boundary: Optional[BoundaryKeys]) -> bool:
        """Emite o item uma vez por ciclo e pula o que a fronteira já emitiu."""
        key = self.extract_message_id(item)
        if boundary is not None and boundary.seen(self._key_instant(item, mode), key):
            return False
        if key in self._emitted:
            return False
        self._emitted.add(key)
        return True

    async def _window(
        self, mode: TimeMode, frm: datetime, to: datetime, budget: _Budget,
    ) -> Tuple[Optional[List[Dict[str, Any]]], Optional[timedelta]]:
        """Lê ``[frm, to]`` numa página. → (itens, None) ou (None, largura menor sugerida).

        Levanta ``_BadTimestampField``/``_BadTimeFormat``/``_Throttled`` para o chamador.
        """
        span = to - frm
        total, items = _page_body(
            await self._call(self.spec.path, self._list_params(mode, frm, to, 1), budget), self.spec,
        )
        if total <= len(items):
            return items, None
        floor = _MIN_SPAN_WHOLE if self._whole_seconds else _MIN_SPAN_FRACTION
        if span > floor:
            # Proporção: com itens espalhados, a próxima janela traz ~80 deles.
            ratio = (_PAGE_SIZE * 0.8) / max(total, 1)
            smaller = min(span / 2, span * ratio)
            # Rajada: a página traz os MAIS NOVOS da janela, então o mais antigo dela
            # (``oldest``) delimita o que sobra. Cortar logo antes dele isola uma rajada
            # em poucos pedidos em vez de ~20 metades; rajada colada no início da
            # janela vai direto para a janela mínima (e a paginação de último recurso).
            oldest = min(
                (t for t in (_parse_iso_utc_naive(str(self._key_instant(i, mode) or "")) for i in items) if t),
                default=None,
            )
            if oldest is not None and oldest >= frm:
                gap = oldest - frm
                smaller = min(smaller, gap - floor) if gap > 2 * floor else floor
            return None, _round_span(smaller, self._whole_seconds)
        # Janela mínima e ainda não cabe: rajada real no mesmo instante. Pagina,
        # aceitando o risco de deslocamento (o dedupe absorve repetição).
        pages = min(_MAX_DENSE_PAGES, math.ceil(total / _PAGE_SIZE))
        logger.warning(
            "kaspersky_xdr %s: %d itens em %s..%s (janela mínima) — paginando %d páginas "
            "(integration=%s)",
            self.stream, total, _iso(frm), _iso(to), pages, self.ctx.integration_id,
        )
        out = list(items)
        for page in range(2, pages + 1):
            _, more = _page_body(
                await self._call(self.spec.path, self._list_params(mode, frm, to, page), budget), self.spec,
            )
            out.extend(more)
            if len(more) < _PAGE_SIZE:
                break
        return out, None

    async def _poll(
        self, cursor: Dict[str, Any], tenant_state: Dict[str, Any], budget: _Budget,
    ) -> AsyncIterator[Dict[str, Any]]:
        spec = self.spec
        now = _utcnow()
        ceiling = now - _SETTLE_LAG
        mode_idx, reprobe = self._mode(cursor)
        ts_checked = cursor.get("ts_checked")

        since = _parse_iso_utc_naive(str(cursor.get("since") or ""))
        if since is None:
            if cursor.get("since"):
                logger.warning(
                    "kaspersky_xdr %s: since ilegível no cursor — recomeçando a frio (integration=%s)",
                    self.stream, self.ctx.integration_id,
                )
            since = ceiling - spec.cold_start
        try:
            span = timedelta(seconds=float(cursor.get("span") or spec.max_window.total_seconds()))
        except (TypeError, ValueError):
            span = spec.max_window
        span = _round_span(min(span, spec.max_window), self._whole_seconds)
        watch: Dict[str, List[Any]] = {}
        if isinstance(cursor.get("watch"), dict):
            watch = {
                k: list(v) for k, v in cursor["watch"].items()
                if isinstance(k, str) and isinstance(v, list) and len(v) == 2
            }
        # Sem watch_at, o intervalo começa agora: reler pelo id o que este mesmo
        # ciclo acabou de ler seria só custo.
        watch_at = cursor.get("watch_at") or _iso(now)

        def start_for(idx: int) -> datetime:
            # Sobreposição só depois de um ciclo que alcançou o "agora": no meio de um
            # backlog, reler ``overlap`` a cada ciclo podia impedir o avanço.
            return since - spec.modes[idx].overlap if cursor.get("caught_up") else since

        frm = start_for(mode_idx)
        boundary = BoundaryKeys.load(cursor, window_start=_iso(frm))
        caught_up = frm >= ceiling and bool(cursor.get("caught_up"))
        retried_format = False

        def remember(item: Dict[str, Any]) -> None:
            """Abertos entram na lista de acompanhamento; fechados saem."""
            if not mode_idx:
                return
            iid = item.get("InternalID")
            if not isinstance(iid, str) or not _UUID_RE.match(iid):
                return
            if item.get("Status") in spec.open_statuses:
                first = watch[iid][1] if iid in watch else _iso(now)
                watch[iid] = [item.get("UpdatedAt") or "", first]
            else:
                watch.pop(iid, None)

        while frm < ceiling:
            if self.ctx.bounded_per_cycle and budget.exhausted():
                self.mark_cycle_capped()
                logger.info(
                    "kaspersky_xdr %s: teto de %d pedidos/ciclo com backlog a partir de %s (integration=%s)",
                    self.stream, _MAX_REQUESTS_PER_CYCLE, _iso(since), self.ctx.integration_id,
                )
                break
            frm, to = _bounds(frm, span, ceiling, self._whole_seconds)
            mode = spec.modes[mode_idx]
            try:
                items, smaller = await self._window(mode, frm, to, budget)
            except _BadTimestampField as exc:
                if mode_idx + 1 >= len(spec.modes):
                    raise KasperskyXdrContractError(
                        f"kaspersky_xdr {self.stream}: o XDR recusou todos os campos de tempo ({exc})"
                    ) from None
                if not reprobe:
                    logger.warning(
                        "kaspersky_xdr %s: esta versão do XDR não filtra por %s — usando %s com "
                        "sobreposição de %s e acompanhamento dos abertos (integration=%s)",
                        self.stream, mode.param, spec.modes[mode_idx + 1].param,
                        spec.modes[mode_idx + 1].overlap, self.ctx.integration_id,
                    )
                mode_idx, reprobe = mode_idx + 1, False
                ts_checked = _iso(now)
                if not self._progress:
                    # Nada lido ainda: recomeça com a sobreposição do modo novo.
                    frm = start_for(mode_idx)
                    boundary = BoundaryKeys.load(cursor, window_start=_iso(frm))
                continue
            except _BadTimeFormat as exc:
                if self._whole_seconds or retried_format:
                    raise KasperskyXdrContractError(
                        f"kaspersky_xdr {self.stream}: o XDR recusou o intervalo de tempo ({exc})"
                    ) from None
                logger.warning(
                    "kaspersky_xdr %s: o XDR não aceita fração de segundo em from/to — usando segundos "
                    "inteiros (integration=%s)", self.stream, self.ctx.integration_id,
                )
                self._whole_seconds, retried_format = True, True
                span = _round_span(span, True)
                continue
            except _Throttled as exc:
                if not self._progress:
                    raise KasperskyXdrRateLimitedError(exc.retry_after) from None
                # Encerra normalmente: o cursor final guarda o que já foi lido.
                logger.warning(
                    "kaspersky_xdr %s: throttling persistente (Retry-After %ss) — ciclo encerrado "
                    "no último ponto lido (integration=%s)",
                    self.stream, exc.retry_after, self.ctx.integration_id,
                )
                break

            if reprobe and mode_idx == 0:
                logger.info(
                    "kaspersky_xdr %s: o XDR passou a aceitar %s — saindo do modo de compatibilidade "
                    "(integration=%s)", self.stream, mode.param, self.ctx.integration_id,
                )
                reprobe = False
                watch.clear()
            if items is None:
                span = smaller or span
                continue

            # Ordem crescente: o que sai primeiro é o mais antigo.
            items.sort(key=lambda i: str(self._key_instant(i, mode) or ""))
            for item in items:
                emit = self._accept(item, mode, boundary)
                remember(item)
                if emit:
                    yield _trim_events(item)
            self._progress = True
            since = max(since, to)
            span = _round_span(min(spec.max_window, span * 2), self._whole_seconds)
            if to >= ceiling:
                caught_up = True
                break
            # Costura de 1 s entre janelas consecutivas (inclusividade não documentada).
            frm = to - _SEAM if (to - frm) > 2 * _SEAM else to

        # ── acompanhamento dos abertos (só no modo de compatibilidade) ──────
        if mode_idx and watch and not budget.exhausted():
            due = _parse_iso_utc_naive(str(watch_at or ""))
            if due is None or now - due >= _WATCH_INTERVAL:
                async for item in self._refresh_watch(watch, spec.modes[mode_idx], budget, now):
                    yield item
                watch_at = _iso(now)

        final: Dict[str, Any] = {
            "since": _iso(since),
            "span": round(span.total_seconds(), 3),
            "ts": spec.modes[mode_idx].param,
            **tenant_state,
        }
        if mode_idx:
            final["ts_checked"] = ts_checked or _iso(now)
            if watch:
                final["watch"] = watch
                if watch_at:
                    final["watch_at"] = watch_at
        if self._whole_seconds:
            final["whole_seconds"] = True
        if caught_up:
            final["caught_up"] = True
        # A memória vale para o início que o PRÓXIMO ciclo vai pedir.
        next_start = since - spec.modes[mode_idx].overlap if caught_up else since
        final.update(boundary.dump(_iso(next_start)))
        if boundary.skipped:
            logger.debug(
                "kaspersky_xdr %s: %d item(ns) da sobreposição já emitidos — pulados",
                self.stream, boundary.skipped,
            )
        self.ctx.cursor = final

    async def _refresh_watch(
        self, watch: Dict[str, List[Any]], mode: TimeMode, budget: _Budget, now: datetime,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Relê os abertos pelo ``id``; emite os que mudaram, solta os fechados e os velhos."""
        for iid, (_, first) in list(watch.items()):
            first_at = _parse_iso_utc_naive(str(first or ""))
            if first_at is None or now - first_at > _WATCH_TTL:
                watch.pop(iid, None)
        if len(watch) > _WATCH_MAX:
            for iid in sorted(watch, key=lambda k: str(watch[k][1]))[: len(watch) - _WATCH_MAX]:
                watch.pop(iid, None)
        ids = sorted(watch)
        for start in range(0, len(ids), _WATCH_BATCH):
            if budget.exhausted():
                return
            batch = ids[start:start + _WATCH_BATCH]
            try:
                body = await self._call(self.spec.path, self._list_params(None, None, None, 1, batch), budget)
            except _Throttled:
                return
            _, items = _page_body(body, self.spec)
            seen = set()
            for item in items:
                iid = item.get("InternalID")
                if not isinstance(iid, str) or iid not in watch:
                    continue
                seen.add(iid)
                changed = (item.get("UpdatedAt") or "") != watch[iid][0]
                if item.get("Status") in self.spec.open_statuses:
                    watch[iid] = [item.get("UpdatedAt") or "", watch[iid][1]]
                else:
                    watch.pop(iid, None)
                if changed and self._accept(item, mode, None):
                    yield _trim_events(item)
            # Pedido por id que não voltou: apagado ou fora dos tenants — para de acompanhar.
            for iid in batch:
                if iid not in seen:
                    watch.pop(iid, None)

    # ── backfill ─────────────────────────────────────────────────────────

    async def _backfill(self, cursor: Dict[str, Any], budget: _Budget) -> AsyncIterator[Dict[str, Any]]:
        """``[lo, hi]`` drenado inteiro, no modo que o XDR aceitar; o cursor do polling não é tocado."""
        spec = self.spec
        now = _utcnow()
        ceiling = now - _SETTLE_LAG
        lo = _parse_iso_utc_naive(str(cursor.get("backfill_from_ts") or "")) or (now - spec.cold_start)
        hi = min(_parse_iso_utc_naive(str(cursor.get("backfill_to_ts") or "")) or ceiling, ceiling)
        mode_idx = 0
        span = spec.max_window
        frm = lo
        while frm < hi:
            frm, to = _bounds(frm, span, hi, self._whole_seconds)
            mode = spec.modes[mode_idx]
            try:
                items, smaller = await self._window(mode, frm, to, budget)
            except _BadTimestampField:
                if mode_idx + 1 >= len(spec.modes):
                    raise
                mode_idx += 1
                continue
            except _BadTimeFormat:
                if self._whole_seconds:
                    raise
                self._whole_seconds = True
                span = _round_span(span, True)
                continue
            except _Throttled as exc:
                raise KasperskyXdrRateLimitedError(exc.retry_after) from None
            if items is None:
                span = smaller or span
                continue
            for item in items:
                if self._accept(item, mode, None):
                    yield _trim_events(item)
            span = _round_span(min(spec.max_window, span * 2), self._whole_seconds)
            if to >= hi:
                break
            frm = to - _SEAM if (to - frm) > 2 * _SEAM else to

    # ── identidade / watermark ───────────────────────────────────────────

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        """``InternalID:UpdatedAt`` — a mesma versão sai uma vez; uma atualização sai de novo."""
        ident = event.get("InternalID") or event.get("ID") or ""
        return f"{ident}:{event.get('UpdatedAt') or event.get('CreatedAt') or ''}"

    @classmethod
    def watermark_at(cls, cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
        """``since`` — até onde a linha do tempo do XDR já foi lida (sem a sobreposição)."""
        return cls.watermark_from_iso(cursor, "since")


class KasperskyXdrAlertsCollector(_KasperskyXdrCollector):
    """Alertas → Detection Finding."""

    stream = "alerts"
    event_type = "kaspersky_xdr.alert"
    spec = ALERTS


class KasperskyXdrIncidentsCollector(_KasperskyXdrCollector):
    """Incidentes (casos) → Incident Finding."""

    stream = "incidents"
    event_type = "kaspersky_xdr.incident"
    spec = INCIDENTS


COLLECTORS = (KasperskyXdrAlertsCollector, KasperskyXdrIncidentsCollector)


# ── Refresher + teste de conexão ─────────────────────────────────────────


async def _kaspersky_xdr_refresher(integration_id: int) -> Dict[str, object]:
    """No-op p/ o framework: o token de API é estático (expira e é revogado no console)."""
    return {"access_token": "", "expires_in": 3600}


async def _kaspersky_xdr_probe(cfg: Dict[str, Any]) -> Any:
    """Teste STATELESS pré-save: tenants e uma página de alertas e de incidentes dos últimos 5 min.

    Passa só se os dois responderem — um stream sem o método no token falharia em
    todo ciclo. Diz também se os alertas rodam no modo ``updatedAt`` ou no de
    compatibilidade. O token nunca é ecoado.
    """
    from ..output.base import TestResult

    try:
        base = api_base(cfg.get("base_url"))
        token = check_token(cfg.get("client_secret"))
        tenants = parse_tenants(cfg.get("tenant_id"))
    except KasperskyXdrConfigError as exc:
        return TestResult.failed(str(exc))
    verify = cfg.get("verify_ssl")
    ssl: Any = None if (verify is None or bool(verify)) else False
    now = _utcnow()
    t0 = time.perf_counter()
    states: List[str] = []
    failed = False
    try:
        async with network_guard.client_session(timeout=_PROBE_TIMEOUT) as session:
            async def get(path: str, params: Sequence[Tuple[str, str]]) -> Any:
                return await _get(session, base, token, path, params, ssl=ssl, timeout=_PROBE_TIMEOUT)

            if not tenants:
                try:
                    tenants = _tenant_ids(await get("tenants", ()))
                except KasperskyXdrApiError as exc:
                    return TestResult.failed(
                        f"Não foi possível listar os tenants ({exc.message}) — informe os IDs de tenant "
                        "ou marque o método de tenants no token"
                    )
                if not tenants:
                    return TestResult.failed("O token não lê nenhum tenant — confira os papéis do dono do token")
                if len(tenants) > _MAX_TENANTS:
                    return TestResult.failed(
                        f"O token lê {len(tenants)} tenants (limite {_MAX_TENANTS}) — informe os IDs de tenant"
                    )
                states.append(f"tenants: {len(tenants)} descoberto(s)")
            else:
                states.append(f"tenants: {len(tenants)} configurado(s)")
            for stream, spec in SPECS.items():
                base_params = [("tenantID", t) for t in tenants]
                window = [("from", _iso(now - timedelta(minutes=5))), ("to", _iso(now))]
                try:
                    try:
                        body = await get(spec.path, base_params + [("timestampField", spec.modes[0].param)] + window)
                        mode = spec.modes[0].param
                    except _BadTimestampField:
                        body = await get(spec.path, base_params + [("timestampField", spec.modes[1].param)] + window)
                        mode = f"{spec.modes[1].param} (compatibilidade)"
                    _page_body(body, spec)
                    states.append(f"{stream}: ok, por {mode}")
                except _Throttled as exc:
                    failed = True
                    states.append(f"{stream}: limite de requisições do XDR (tente em {exc.retry_after}s)")
                except (_BadTimestampField, _BadTimeFormat) as exc:
                    failed = True
                    states.append(f"{stream}: o XDR recusou o filtro de tempo ({_scrub(exc, token)})")
                except KasperskyXdrApiError as exc:
                    failed = True
                    states.append(f"{stream}: {exc.message}")
                except KasperskyXdrContractError as exc:
                    failed = True
                    states.append(f"{stream}: {exc}")
    except aiohttp.ClientSSLError:
        return TestResult.failed(
            "Falha de TLS ao falar com a API do XDR — confira o certificado ou desligue a verificação "
            "SSL se o XDR usa certificado próprio"
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return TestResult.failed(f"Falha ao falar com a API do XDR ({urlsplit(base).hostname}): {type(exc).__name__}")
    detail = "; ".join(states)
    if failed:
        return TestResult.failed(f"Nem todo fluxo está acessível — {detail}")
    return TestResult.passed(f"Conexão OK — {detail}", latency_ms=(time.perf_counter() - t0) * 1000.0)


# ── Self-registration ────────────────────────────────────────────────────


def _register() -> None:
    from datetime import timedelta as _td

    from ..queues import Q_PRIORITY, T_COLLECT_PRIORITY
    from ..registry import (
        AuthField,
        CollectorRegistration,
        PlatformRegistration,
        register,
        register_platform,
    )

    register_platform(
        PlatformRegistration(
            platform=PLATFORM,
            display_name="Kaspersky Next XDR Expert",
            category="EDR / XDR",
            description=(
                "Kaspersky Next XDR Expert — alertas (regras, MITRE ATT&CK, observáveis, ativos, "
                "contas e eventos de origem) e incidentes/casos (status, prioridade, responsável, "
                "resolução e alertas vinculados) pela REST API do XDR, com token de API."
            ),
            icon_id="kaspersky",  # logo da marca (Simple Icons) no catálogo
            docs_url=None,
            order=17,
            test_fn=_kaspersky_xdr_probe,
            required_secrets=("client_secret",),
            capabilities=frozenset({"catalog", "auth:test", *(f"collect:{s}" for s in SPECS)}),
            auth_fields=(
                AuthField(key="base_url", label="URL da API", type="url", required=True,
                          help_text="https://api.<FQDN do XDR>, sem caminho (ex.: https://api.xdr.example.com)."),
                AuthField(key="client_secret", label="Token de API", type="secret", required=True,
                          help_text=(
                              "Criado em Configurações → Tokens de API, com os métodos de alertas, incidentes "
                              "e tenants marcados. O dono do token precisa ler 'Alertas e incidentes'."
                          )),
                AuthField(key="tenant_id", label="IDs de tenant (opcional)", type="string", required=False,
                          help_text=(
                              "UUIDs separados por vírgula. Vazio = todos os tenants que o token lê "
                              f"(até {_MAX_TENANTS}). Para MSSP, uma integração por cliente com os tenants dele."
                          )),
                AuthField(key="verify_ssl", label="Verificar SSL", type="bool", required=False,
                          help_text="Desative só se o XDR usa certificado próprio que o CentralOps não confia."),
            ),
        )
    )

    for cls in COLLECTORS:
        register(
            CollectorRegistration(
                platform=PLATFORM,
                stream=cls.stream,
                collector_cls=cls,
                refresh_fn=_kaspersky_xdr_refresher,
                schedule=_td(minutes=1),
                queue=Q_PRIORITY,
                task_name=T_COLLECT_PRIORITY,
            )
        )


_register()
