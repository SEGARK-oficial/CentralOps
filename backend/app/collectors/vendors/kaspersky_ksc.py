"""Kaspersky Security Center — eventos (detecções de ameaça e demais) e incidentes pela KSC Open API.

Para quem tem o KSC (Windows/Linux, ou o OSMP do XDR Expert) e não tem — ou não
quer só — a REST API do XDR (``kaspersky_xdr``). A KSC Open API (KLOAPI) é RPC
sobre HTTPS: ``POST /api/v1.0/<Classe>.<Método>`` com corpo JSON, porta padrão
13299 (443 no OSMP).

**Sessão.** ``Session.StartSession`` com ``Authorization: KSCBasic user="<b64>",
pass="<b64>", internal="1"`` (usuário interno do KSC; ``DOMÍNIO\\usuário`` vira
conta de domínio, ``internal="0"``) e, se informado, ``X-KSC-VServer`` com o nome
do servidor virtual em base64. O id devolvido vai em ``X-KSC-Session`` em toda
chamada — NÃO é preso à conexão TCP, então o pool do aiohttp serve. O modo
``/login`` (autentica só aquele socket) não é usado por isso. Uma sessão por
ciclo, encerrada com ``Session.EndSession`` no fim; 401/403 no meio do ciclo
reabre a sessão uma vez (ela expira por inatividade).

**Erros com HTTP 200.** Método que falha devolve 200 com ``{"PxgError": {code,
module, message}}`` — toda resposta é checada antes de ler ``PxgRetVal``.
Credencial errada / conta bloqueada / sem acesso sobem como 403 (o pipeline
marca a integração); ``STDE_UNAVAIL`` (servidor iniciando) e 503 são throttling.

**Tipos.** Valores dentro de containers vêm embrulhados
(``{"type":"long","value":N}``, ``{"type":"datetime",...}``,
``{"type":"params","value":{...}}``) e o coletor desembrulha recursivamente antes
de emitir. Campo NULL simplesmente não vem.

**Streams.**

- ``events``: ``SrvView`` sobre ``EventsSrvViewName`` em ordem CRESCENTE de
  ``event_db_id`` (id de 64 bits do banco do KSC — o cursor). Com
  ``EVP_MAX_EVENTS_SRCH_AREA=0``: sem ele o KSC só procura nos últimos N eventos
  e um coletor atrasado perderia o resto em silêncio. O cursor guarda o maior id
  emitido; o ciclo seguinte relê os últimos :data:`_ID_OVERLAP` ids (um id menor
  pode ficar visível depois de um maior — transação longa no banco) e pula os
  que já saíram (``recent``). Teto de :data:`_MAX_CHUNKS_PER_CYCLE` blocos de
  :data:`_CHUNK` por ciclo; como a leitura é crescente, retomar é só pedir
  ``event_db_id > cursor``. Filtro de coleta opcional por severidade mínima
  (1 info … 4 crítico) empurrado para a consulta.
- ``incidents``: incidentes do KSC (``HostGroup.FindIncidents`` +
  ``ChunkAccessor``), por ``KLINCDT_ID`` crescente. Não há data de modificação
  no modelo: os não tratados ficam em acompanhamento no cursor e são relidos
  pelo id a cada 5 min — quando viram tratados, saem de novo (versão nova).

**Limites do KSC que o coletor não resolve (documentados):** o banco do KSC
guarda por padrão 400 mil eventos e apaga os mais antigos; tipos de evento que a
política não manda guardar no banco do Servidor de Administração nunca aparecem
na API.

Docs: https://support.kaspersky.com/help/KSC/15/KSCAPI/index.html (transporte,
tipos, sessão), ``a00208`` (EventsSrvViewName), ``a00585`` (SrvView), ``a00001``
(sintaxe de filtro), ``a00092`` (atributos de incidente), ``a00519``
(HostGroup.FindIncidents), ``a00499`` (ChunkAccessor).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

from ...core import network_guard
from ..base import BaseCollector, CollectorContext, _parse_iso_utc_naive
from ..metrics import API_LATENCY
from ._rate_limit import VendorRateLimitedError

logger = logging.getLogger(__name__)

PLATFORM = "kaspersky_ksc"
_API_PREFIX = "/api/v1.0"

#: Linhas por ``GetRecordRange``/``GetItemsChunk`` (a API aceita até 65535).
_CHUNK = 500
#: Blocos por ciclo (10 mil eventos). No teto o cursor já é o maior id emitido.
_MAX_CHUNKS_PER_CYCLE = 20
#: Ids relidos a cada ciclo para pegar commit atrasado no banco do KSC.
_ID_OVERLAP = 500
_ITERATOR_LIFETIME = 300
_COLD_START = timedelta(hours=24)
_INCIDENTS_COLD_START = timedelta(days=7)
_WATCH_INTERVAL = timedelta(minutes=5)
_WATCH_MAX = 500
_WATCH_BATCH = 50

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=120)
_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=25)
_MAX_INLINE_WAIT = 30
_INLINE_RETRIES = 3
_DEFAULT_RETRY_AFTER = 30
_ERROR_TEXT_MAX = 200

#: Códigos de ``PxgError`` que são credencial/permissão (sobem como 403).
_AUTH_CODES = {1184: "acesso negado", 2011: "usuário ou senha inválidos", 2013: "conta bloqueada",
               2009: "servidor virtual não definido para o usuário", 2010: "servidor virtual não encontrado"}
_UNAVAILABLE_CODE = 1195

#: Campos pedidos à view de eventos (todos opcionais na resposta).
EVENT_FIELDS: Tuple[str, ...] = (
    "event_db_id", "event_type", "event_type_id", "event_type_display_name", "GNRL_EA_SEVERITY",
    "GNRL_EA_DESCRIPTION", "GNRL_EA_ID", "rise_time", "registration_time", "task_display_name",
    "product_name", "product_displ_version", "host_id", "hostname", "hostdn", "group_id", "group_name",
    "domain_name", "KLEVP_EVENT_DOMAIN", "KLEVP_EVENT_HOST_NETBIOSNAME", "KLEVP_EVENT_HOST_IP_ADDRESS",
    "KLEVP_EVENT_HOST_CONN_IP_ADDRESS", "KLVSRV_ID", "KLVSRV_DN",
    *(f"GNRL_EA_PARAM_{i}" for i in range(1, 10)),
)

INCIDENT_FIELDS: Tuple[str, ...] = (
    "KLINCDT_ID", "KLINCDT_SEVERITY", "KLINCDT_ADDED", "KLINCDT_BODY", "KLINCDT_IS_HANDLED",
    "KLINCDT_TYPE", "KLINCDT_TYPE_DISPLAY_NAME", "KLHST_WKS_HOSTNAME", "KLHST_WKS_DN",
    "KLHST_WKS_WINHOSTNAME", "KLHST_WKS_GROUPID", "KLHSTUSER_ID", "KLHSTUSER_DN",
    "KLHSTUSER_PRINCIPAL", "KLHSTUSER_SAMNAME", "GNRL_EXTRA_PARAMS",
)

#: Campo que o COLETOR acrescenta ao incidente: quando esta versão foi vista
#: (o modelo do KSC não tem data de modificação).
OBSERVED_AT = "CentralOpsObservedAt"


# ── Erros ────────────────────────────────────────────────────────────────


class KasperskyKscRateLimitedError(VendorRateLimitedError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(retry_after, vendor=PLATFORM)


class KasperskyKscConfigError(ValueError):
    """URL, usuário ou senha inválidos (mensagem sem segredo)."""


class KasperskyKscContractError(RuntimeError):
    """Resposta fora do contrato documentado, ou ``PxgError`` que não é de acesso."""


class KasperskyKscApiError(aiohttp.ClientResponseError):
    """Erro HTTP/acesso do KSC (401/403 marcam a integração no pipeline).

    Montado SÓ a partir da resposta: o ``request_info`` de um ``raise_for_status``
    levaria o header ``Authorization`` (usuário e senha em base64) para o log.
    """

    def __init__(self, resp: aiohttp.ClientResponse, message: str, *, status: Optional[int] = None) -> None:
        info = aiohttp.RequestInfo(resp.url, resp.method, resp.headers, resp.url)
        super().__init__(
            info, getattr(resp, "history", ()), status=status or resp.status, message=message,
            headers=resp.headers,
        )


class _Throttled(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__(f"throttled retry_after={retry_after}")
        self.retry_after = retry_after


# ── Configuração ─────────────────────────────────────────────────────────


def server_url(raw: Optional[str]) -> str:
    """``https://host[:porta]`` validada pela política de URL do core (sem caminho)."""
    from ...core.url_policy import normalize_service_url

    text = (raw or "").strip().rstrip("/")
    if text.lower().endswith(_API_PREFIX):
        text = text[: -len(_API_PREFIX)]
    try:
        base = normalize_service_url(text)
    except ValueError as exc:
        raise KasperskyKscConfigError(f"URL do Servidor de Administração inválida: {exc}") from exc
    if not base:
        raise KasperskyKscConfigError(
            "informe a URL da Open API do KSC (ex.: https://ksc.example.com:13299)"
        )
    if urlsplit(base).scheme != "https":
        raise KasperskyKscConfigError("use https:// — usuário e senha não podem trafegar em claro")
    return base.rstrip("/")


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def basic_authorization(username: Optional[str], password: Optional[str]) -> str:
    """Header ``KSCBasic``. ``DOMÍNIO\\usuário`` ou ``usuário@domínio`` = conta de domínio."""
    user = (username or "").strip()
    pwd = password or ""
    if not user:
        raise KasperskyKscConfigError("usuário da Open API não configurado")
    if not pwd:
        raise KasperskyKscConfigError("senha do usuário da Open API não configurada")
    if "\\" in user:
        domain, _, name = user.partition("\\")
        if not domain or not name:
            raise KasperskyKscConfigError("usuário de domínio no formato DOMÍNIO\\usuário")
        return f'KSCBasic user="{_b64(name)}", pass="{_b64(pwd)}", domain="{_b64(domain)}", internal="0"'
    if "@" in user:
        return f'KSCBasic user="{_b64(user)}", pass="{_b64(pwd)}", internal="0"'
    return f'KSCBasic user="{_b64(user)}", pass="{_b64(pwd)}", internal="1"'


def _load_settings(integration_id: int) -> Dict[str, Any]:
    """URL, usuário, senha, servidor virtual e TLS da integração (sync, rodar em thread)."""
    from ...db import database, models
    from ...services import integration_secrets

    with database.SessionLocal() as db:
        integ = db.get(models.Integration, integration_id)
        if integ is None:
            raise RuntimeError(f"kaspersky_ksc: integração {integration_id} não encontrada")
        return {
            "base_url": integ.base_url or "",
            "username": integ.client_id or "",
            "password": integration_secrets.read_secret(integ, "client_secret") or "",
            "vserver": (integ.tenant_id or "").strip(),
            "verify_ssl": True if integ.verify_ssl is None else bool(integ.verify_ssl),
        }


# ── Tipos da KLOAPI ──────────────────────────────────────────────────────


def unwrap(value: Any) -> Any:
    """Desembrulha ``{"type": ..., "value": ...}`` recursivamente (containers e arrays)."""
    if isinstance(value, dict):
        if set(value) == {"type", "value"} and isinstance(value.get("type"), str):
            inner = value["value"]
            if value["type"] == "params":
                return unwrap(inner) if isinstance(inner, dict) else {}
            return unwrap(inner)
        return {k: unwrap(v) for k, v in value.items()}
    if isinstance(value, list):
        return [unwrap(v) for v in value]
    return value


def ipv4_from_le(value: Any) -> Optional[str]:
    """IPv4 que o KSC grava como inteiro em ordem little-endian → ``a.b.c.d``."""
    if isinstance(value, bool) or not isinstance(value, int) or value == 0:
        return None
    raw = (value & 0xFFFFFFFF).to_bytes(4, "little")
    return ".".join(str(b) for b in raw)


def _filter_time(moment: datetime) -> str:
    """Literal de data da sintaxe de filtro do KSC (UTC)."""
    return 'T"' + moment.strftime("%Y-%m-%d %H:%M:%S") + '"'


def _and(*parts: str) -> str:
    parts = tuple(p for p in parts if p)
    if len(parts) == 1:
        return f"({parts[0]})"
    return "(&" + "".join(f"({p})" for p in parts) + ")"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _scrub(text: Any, secrets: Tuple[str, ...]) -> str:
    out = str(text)[:_ERROR_TEXT_MAX]
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def _parse_retry_after(value: Optional[str], default: int) -> int:
    try:
        return max(1, int(str(value).strip()))
    except (TypeError, ValueError):
        return default


# ── Cliente ──────────────────────────────────────────────────────────────


class KscClient:
    """Chamadas KLOAPI numa sessão (``X-KSC-Session``), uma por vez."""

    def __init__(self, session: aiohttp.ClientSession, base: str, authorization: str, vserver: str, *,
                 ssl: Any, timeout: aiohttp.ClientTimeout, secrets: Tuple[str, ...]) -> None:
        self._http = session
        self._base = base
        self._authorization = authorization
        self._vserver = vserver
        self._ssl = ssl
        self._timeout = timeout
        self._secrets = secrets
        self.session_id: Optional[str] = None

    async def _post(self, method: str, body: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        url = f"{self._base}{_API_PREFIX}/{method}"
        hdrs = {"Content-Type": "application/json", "Accept": "application/json", **headers}
        async with self._http.post(
            url, json=body, headers=hdrs, allow_redirects=False, ssl=self._ssl, timeout=self._timeout,
        ) as resp:
            if resp.status == 503:
                raise _Throttled(_parse_retry_after(resp.headers.get("Retry-After"), _DEFAULT_RETRY_AFTER))
            if 300 <= resp.status < 400:
                raise KasperskyKscApiError(resp, f"redirecionamento recusado (HTTP {resp.status}) — confira a URL e a porta")
            if resp.status == 401:
                raise KasperskyKscApiError(resp, "autenticação exigida ou recusada pela Open API do KSC")
            if resp.status == 403:
                raise KasperskyKscApiError(
                    resp, "acesso negado pelo KSC — usuário/senha errados, sessão expirada ou usuário sem "
                    "permissão de leitura de eventos/incidentes",
                )
            if resp.status == 404:
                raise KasperskyKscApiError(
                    resp, f"método {method} não existe neste Servidor de Administração — versão antiga do KSC "
                    "ou URL que não é a da Open API (porta 13299)",
                )
            if resp.status != 200:
                raise KasperskyKscApiError(resp, f"HTTP {resp.status} da Open API do KSC")
            try:
                body_out = await resp.json(content_type=None)
            except (ValueError, aiohttp.ClientError):
                raise KasperskyKscContractError(f"{method}: resposta não é JSON") from None
            if not isinstance(body_out, dict):
                raise KasperskyKscContractError(f"{method}: resposta não é um objeto JSON")
            err = body_out.get("PxgError")
            if isinstance(err, dict):
                code = err.get("code")
                msg = _scrub(err.get("message") or "", self._secrets)
                if code == _UNAVAILABLE_CODE:
                    raise _Throttled(_DEFAULT_RETRY_AFTER)
                if code in _AUTH_CODES:
                    raise KasperskyKscApiError(resp, f"{method}: {_AUTH_CODES[code]} ({msg})", status=403)
                raise KasperskyKscContractError(f"{method}: erro {code} do KSC ({err.get('module') or '?'}): {msg}")
            return body_out

    async def start(self) -> None:
        headers = {"Authorization": self._authorization}
        if self._vserver:
            headers["X-KSC-VServer"] = _b64(self._vserver)
        body = await self._post("Session.StartSession", {}, headers)
        sid = body.get("PxgRetVal")
        if not isinstance(sid, str) or not sid:
            raise KasperskyKscContractError("Session.StartSession sem id de sessão")
        self.session_id = sid

    async def end(self) -> None:
        if not self.session_id:
            return
        try:
            await self.call("Session.EndSession", {})
        except Exception:  # pragma: no cover - fim de sessão é best-effort
            logger.debug("kaspersky_ksc: EndSession falhou (sessão expira sozinha)", exc_info=True)
        self.session_id = None

    async def call(self, method: str, body: Dict[str, Any]) -> Dict[str, Any]:
        if not self.session_id:
            await self.start()
        return await self._post(method, body, {"X-KSC-Session": self.session_id or ""})


# ── Coletor ──────────────────────────────────────────────────────────────


class _KasperskyKscCollector(BaseCollector):
    platform = PLATFORM

    def __init__(self, ctx: CollectorContext) -> None:
        super().__init__(ctx)
        self._host = ""
        self._client: Optional[KscClient] = None
        self._renewed = False
        self._progress = False

    @property
    def domain(self) -> str:
        return self._host or "kaspersky-ksc"

    async def _call(self, method: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """Uma chamada com throttling curto no ciclo e UMA renovação de sessão."""
        assert self._client is not None
        attempt = 0
        while True:
            await self.ctx.rate_limiter.acquire(self.ctx.integration_id, self.platform)
            started = time.monotonic()
            try:
                async with self.ctx.domain_limiter.slot(self.domain):
                    return await self._client.call(method, body)
            except _Throttled as exc:
                attempt += 1
                if exc.retry_after > _MAX_INLINE_WAIT or attempt > _INLINE_RETRIES:
                    raise
                logger.info(
                    "kaspersky_ksc %s: servidor ocupado — nova tentativa em %ss (%d/%d, integration=%s)",
                    self.stream, exc.retry_after, attempt, _INLINE_RETRIES, self.ctx.integration_id,
                )
                await asyncio.sleep(exc.retry_after)
            except KasperskyKscApiError as exc:
                # Sessão expirada no meio do ciclo: reabre uma vez. Credencial errada
                # falha de novo no StartSession e sobe.
                if exc.status in (401, 403) and self._client.session_id and not self._renewed \
                        and method != "Session.StartSession":
                    self._renewed = True
                    logger.info(
                        "kaspersky_ksc %s: sessão recusada em %s — reabrindo (integration=%s)",
                        self.stream, method, self.ctx.integration_id,
                    )
                    self._client.session_id = None
                    continue
                raise
            finally:
                API_LATENCY.labels(vendor=self.platform, stream=self.stream).observe(time.monotonic() - started)

    async def collect(self) -> AsyncIterator[Dict[str, Any]]:
        cfg = await asyncio.to_thread(_load_settings, self.ctx.integration_id)
        base = server_url(cfg["base_url"])
        authorization = basic_authorization(cfg["username"], cfg["password"])
        self._host = urlsplit(base).hostname or "kaspersky-ksc"
        ssl: Any = None if cfg["verify_ssl"] else False
        self._client = KscClient(
            self.ctx.session, base, authorization, cfg["vserver"], ssl=ssl, timeout=_REQUEST_TIMEOUT,
            secrets=(cfg["password"], authorization),
        )
        try:
            async for item in self._collect(dict(self.ctx.cursor or {})):
                yield item
        except _Throttled as exc:
            if not self._progress:
                raise KasperskyKscRateLimitedError(exc.retry_after) from None
            logger.warning(
                "kaspersky_ksc %s: servidor ocupado (Retry-After %ss) — ciclo encerrado no último ponto lido "
                "(integration=%s)", self.stream, exc.retry_after, self.ctx.integration_id,
            )
        finally:
            await self._client.end()

    async def _collect(self, cursor: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        raise NotImplementedError
        yield  # pragma: no cover


class KasperskyKscEventsCollector(_KasperskyKscCollector):
    """Eventos do Servidor de Administração (detecções e demais) → Detection Finding / Base Event."""

    stream = "events"
    event_type = "kaspersky_ksc.event"

    def _filter(self, cursor: Dict[str, Any]) -> str:
        parts: List[str] = []
        if "backfill_from_ts" in cursor:
            lo = _parse_iso_utc_naive(str(cursor.get("backfill_from_ts") or "")) or (_utcnow() - _COLD_START)
            parts.append(f"registration_time>{_filter_time(lo)}")
            hi = _parse_iso_utc_naive(str(cursor.get("backfill_to_ts") or ""))
            if hi is not None:
                parts.append(f"registration_time<{_filter_time(hi)}")
        else:
            last = cursor.get("last_id")
            if isinstance(last, int) and not isinstance(last, bool) and last >= 0:
                parts.append(f"event_db_id>{max(-1, last - _ID_OVERLAP)}")
            else:
                parts.append(f"registration_time>{_filter_time(_utcnow() - _COLD_START)}")
        min_sev = self.filter_value("min_severity")
        if isinstance(min_sev, int) and min_sev > 1:
            # A sintaxe de filtro do KSC só tem = > < <> (sem >=).
            parts.append(f"GNRL_EA_SEVERITY>{min_sev - 1}")
        return _and(*parts)

    async def _collect(self, cursor: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        backfill = "backfill_from_ts" in cursor
        last_id = cursor.get("last_id") if isinstance(cursor.get("last_id"), int) else None
        last_time = cursor.get("last_time")
        recent = {i for i in (cursor.get("recent") or []) if isinstance(i, int) and not isinstance(i, bool)}
        emitted: set = set()

        reset = await self._call("SrvView.ResetIterator", {
            "wstrViewName": "EventsSrvViewName",
            "wstrFilter": self._filter(cursor),
            "vecFieldsToReturn": list(EVENT_FIELDS),
            "vecFieldsToOrder": [{"type": "params", "value": {"Name": "event_db_id", "Asc": True}}],
            # Sem isto o KSC só procura nos últimos N eventos (default do SGBD).
            "pParams": {"EVP_MAX_EVENTS_SRCH_AREA": 0},
            "lifetimeSec": _ITERATOR_LIFETIME,
        })
        iterator = reset.get("wstrIteratorId")
        if not isinstance(iterator, str) or not iterator:
            raise KasperskyKscContractError("SrvView.ResetIterator sem wstrIteratorId")
        capped = False
        try:
            count = (await self._call("SrvView.GetRecordCount", {"wstrIteratorId": iterator})).get("PxgRetVal")
            total = count if isinstance(count, int) and not isinstance(count, bool) else 0
            start = 0
            chunks = 0
            while start < total:
                if self.ctx.bounded_per_cycle and chunks >= _MAX_CHUNKS_PER_CYCLE and not backfill:
                    self.mark_cycle_capped()
                    capped = True
                    logger.info(
                        "kaspersky_ksc events: teto de %d blocos/ciclo — %d de %d lidos, retomando do id %s "
                        "(integration=%s)", _MAX_CHUNKS_PER_CYCLE, start, total, last_id, self.ctx.integration_id,
                    )
                    break
                body = await self._call("SrvView.GetRecordRange", {
                    "wstrIteratorId": iterator, "nStart": start, "nEnd": start + _CHUNK,
                })
                rows = unwrap((body.get("pRecords") or {}).get("KLCSP_ITERATOR_ARRAY") or [])
                if not isinstance(rows, list):
                    raise KasperskyKscContractError("SrvView.GetRecordRange sem KLCSP_ITERATOR_ARRAY")
                if not rows:
                    break
                for rec in rows:
                    if not isinstance(rec, dict):
                        continue
                    eid = rec.get("event_db_id")
                    if isinstance(eid, bool) or not isinstance(eid, int):
                        continue
                    if eid in recent or eid in emitted:
                        continue
                    emitted.add(eid)
                    ip = ipv4_from_le(rec.get("KLEVP_EVENT_HOST_IP_ADDRESS"))
                    if ip:
                        rec["KLEVP_EVENT_HOST_IP"] = ip
                    yield rec
                    if last_id is None or eid > last_id:
                        last_id = eid
                        last_time = rec.get("registration_time") or rec.get("rise_time") or last_time
                start += len(rows)
                chunks += 1
                self._progress = True
        finally:
            try:
                await self._call("SrvView.ReleaseIterator", {"wstrIteratorId": iterator})
            except Exception:  # pragma: no cover - o iterador expira sozinho
                logger.debug("kaspersky_ksc: ReleaseIterator falhou", exc_info=True)
            if not backfill:
                self._save(last_id, last_time, recent | emitted, capped)

    def _save(self, last_id: Optional[int], last_time: Any, seen: set, capped: bool) -> None:
        if last_id is None:
            self.ctx.cursor = dict(self.ctx.cursor or {})
            return
        floor = last_id - _ID_OVERLAP
        cursor: Dict[str, Any] = {"last_id": last_id, "recent": sorted(i for i in seen if i > floor)}
        if isinstance(last_time, str) and last_time:
            cursor["last_time"] = last_time
        self.ctx.cursor = cursor

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        return str(event.get("event_db_id") or "")

    @classmethod
    def watermark_at(cls, cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
        """``last_time`` — registro do último evento lido no Servidor de Administração."""
        return cls.watermark_from_iso(cursor, "last_time")


class KasperskyKscIncidentsCollector(_KasperskyKscCollector):
    """Incidentes do KSC (``KLINCDT``) → Incident Finding."""

    stream = "incidents"
    event_type = "kaspersky_ksc.incident"

    async def _find(self, flt: str) -> AsyncIterator[Dict[str, Any]]:
        found = await self._call("HostGroup.FindIncidents", {
            "strFilter": flt,
            "pFieldsToReturn": list(INCIDENT_FIELDS),
            "pFieldsToOrder": [{"type": "params", "value": {"Name": "KLINCDT_ID", "Asc": True}}],
            "lMaxLifeTime": _ITERATOR_LIFETIME,
        })
        accessor = found.get("strAccessor")
        if not isinstance(accessor, str) or not accessor:
            raise KasperskyKscContractError("HostGroup.FindIncidents sem strAccessor")
        try:
            count = (await self._call("ChunkAccessor.GetItemsCount", {"strAccessor": accessor})).get("PxgRetVal")
            total = count if isinstance(count, int) and not isinstance(count, bool) else 0
            start = 0
            while start < total:
                body = await self._call("ChunkAccessor.GetItemsChunk", {
                    "strAccessor": accessor, "nStart": start, "nCount": _CHUNK,
                })
                rows = unwrap((body.get("pChunk") or {}).get("KLCSP_ITERATOR_ARRAY") or [])
                if not isinstance(rows, list):
                    raise KasperskyKscContractError("ChunkAccessor.GetItemsChunk sem KLCSP_ITERATOR_ARRAY")
                if not rows:
                    break
                for rec in rows:
                    if isinstance(rec, dict) and isinstance(rec.get("KLINCDT_ID"), int):
                        yield rec
                start += len(rows)
                self._progress = True
        finally:
            try:
                await self._call("ChunkAccessor.Release", {"strAccessor": accessor})
            except Exception:  # pragma: no cover
                logger.debug("kaspersky_ksc: ChunkAccessor.Release falhou", exc_info=True)

    async def _collect(self, cursor: Dict[str, Any]) -> AsyncIterator[Dict[str, Any]]:
        now = _utcnow()
        backfill = "backfill_from_ts" in cursor
        if backfill:
            lo = _parse_iso_utc_naive(str(cursor.get("backfill_from_ts") or "")) or (now - _INCIDENTS_COLD_START)
            parts = [f"KLINCDT_ADDED>{_filter_time(lo)}"]
            hi = _parse_iso_utc_naive(str(cursor.get("backfill_to_ts") or ""))
            if hi is not None:
                parts.append(f"KLINCDT_ADDED<{_filter_time(hi)}")
            async for rec in self._find(_and(*parts)):
                rec[OBSERVED_AT] = _iso(now)
                yield rec
            return

        last_id = cursor.get("last_id") if isinstance(cursor.get("last_id"), int) else None
        watch: Dict[str, Any] = {
            k: v for k, v in (cursor.get("watch") or {}).items() if isinstance(k, str) and k.isdigit()
        }
        watch_at = cursor.get("watch_at") or _iso(now)
        last_time = cursor.get("last_time")

        flt = f"(KLINCDT_ID>{last_id})" if last_id is not None else _and(
            f"KLINCDT_ADDED>{_filter_time(now - _INCIDENTS_COLD_START)}"
        )
        async for rec in self._find(flt):
            iid = rec["KLINCDT_ID"]
            rec[OBSERVED_AT] = _iso(now)
            if not rec.get("KLINCDT_IS_HANDLED"):
                watch[str(iid)] = rec.get("KLINCDT_ADDED") or _iso(now)
            yield rec
            if last_id is None or iid > last_id:
                last_id = iid
                last_time = rec.get("KLINCDT_ADDED") or last_time

        due = _parse_iso_utc_naive(str(watch_at))
        if watch and (due is None or now - due >= _WATCH_INTERVAL):
            if len(watch) > _WATCH_MAX:
                for k in sorted(watch, key=int)[: len(watch) - _WATCH_MAX]:
                    watch.pop(k, None)
            ids = sorted(watch, key=int)
            for i in range(0, len(ids), _WATCH_BATCH):
                batch = ids[i:i + _WATCH_BATCH]
                flt = "(|" + "".join(f"(KLINCDT_ID={k})" for k in batch) + ")" if len(batch) > 1 \
                    else f"(KLINCDT_ID={batch[0]})"
                seen = set()
                async for rec in self._find(flt):
                    key = str(rec["KLINCDT_ID"])
                    seen.add(key)
                    if rec.get("KLINCDT_IS_HANDLED"):
                        watch.pop(key, None)
                        rec[OBSERVED_AT] = _iso(now)
                        yield rec
                for key in batch:
                    if key not in seen:
                        watch.pop(key, None)  # apagado no KSC
            watch_at = _iso(now)

        out: Dict[str, Any] = {}
        if last_id is not None:
            out["last_id"] = last_id
        if isinstance(last_time, str) and last_time:
            out["last_time"] = last_time
        if watch:
            out["watch"] = watch
            out["watch_at"] = watch_at
        self.ctx.cursor = out

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        """``id:tratado`` — o incidente sai ao aparecer e de novo quando é tratado."""
        return f"{event.get('KLINCDT_ID') or ''}:{1 if event.get('KLINCDT_IS_HANDLED') else 0}"

    @classmethod
    def watermark_at(cls, cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
        return cls.watermark_from_iso(cursor, "last_time")


COLLECTORS = (KasperskyKscEventsCollector, KasperskyKscIncidentsCollector)


# ── Refresher + teste de conexão ─────────────────────────────────────────


async def _kaspersky_ksc_refresher(integration_id: int) -> Dict[str, object]:
    """No-op p/ o framework: a sessão KLOAPI é aberta pelo próprio coletor a cada ciclo."""
    return {"access_token": "", "expires_in": 3600}


async def _kaspersky_ksc_probe(cfg: Dict[str, Any]) -> Any:
    """Teste STATELESS pré-save: abre sessão, conta eventos das últimas 24 h e incidentes, fecha.

    Usuário e senha nunca são ecoados.
    """
    from ..output.base import TestResult

    try:
        base = server_url(cfg.get("base_url"))
        authorization = basic_authorization(cfg.get("client_id"), cfg.get("client_secret"))
    except KasperskyKscConfigError as exc:
        return TestResult.failed(str(exc))
    verify = cfg.get("verify_ssl")
    ssl: Any = None if (verify is None or bool(verify)) else False
    secrets = (str(cfg.get("client_secret") or ""), authorization)
    t0 = time.perf_counter()
    states: List[str] = []
    try:
        async with network_guard.client_session(timeout=_PROBE_TIMEOUT) as session:
            client = KscClient(session, base, authorization, str(cfg.get("tenant_id") or "").strip(),
                               ssl=ssl, timeout=_PROBE_TIMEOUT, secrets=secrets)
            try:
                await client.start()
                reset = await client.call("SrvView.ResetIterator", {
                    "wstrViewName": "EventsSrvViewName",
                    "wstrFilter": _and(f"registration_time>{_filter_time(_utcnow() - _COLD_START)}"),
                    "vecFieldsToReturn": ["event_db_id"],
                    "vecFieldsToOrder": [],
                    "pParams": {"EVP_MAX_EVENTS_SRCH_AREA": 0},
                    "lifetimeSec": 60,
                })
                it = reset.get("wstrIteratorId")
                count = (await client.call("SrvView.GetRecordCount", {"wstrIteratorId": it})).get("PxgRetVal")
                await client.call("SrvView.ReleaseIterator", {"wstrIteratorId": it})
                states.append(f"events: ok ({count} nas últimas 24 h)")
                found = await client.call("HostGroup.FindIncidents", {
                    "strFilter": "", "pFieldsToReturn": ["KLINCDT_ID"], "pFieldsToOrder": [],
                    "lMaxLifeTime": 60,
                })
                states.append(f"incidents: ok ({found.get('PxgRetVal')} no servidor)")
                if isinstance(found.get("strAccessor"), str):
                    await client.call("ChunkAccessor.Release", {"strAccessor": found["strAccessor"]})
            finally:
                await client.end()
    except KasperskyKscApiError as exc:
        return TestResult.failed(f"Open API do KSC recusou: {_scrub(exc.message, secrets)}")
    except KasperskyKscContractError as exc:
        return TestResult.failed(f"Resposta inesperada do KSC: {_scrub(exc, secrets)}")
    except _Throttled:
        return TestResult.failed("Servidor de Administração ocupado ou iniciando — tente de novo em instantes")
    except aiohttp.ClientSSLError:
        return TestResult.failed(
            "Falha de TLS ao falar com o KSC — o certificado do Servidor de Administração costuma ser "
            "autoassinado: importe-o como confiável ou desligue a verificação SSL"
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return TestResult.failed(f"Falha ao falar com o KSC ({urlsplit(base).hostname}): {type(exc).__name__}")
    return TestResult.passed(f"Conexão OK — {'; '.join(states)}", latency_ms=(time.perf_counter() - t0) * 1000.0)


# ── Self-registration ────────────────────────────────────────────────────


def _register() -> None:
    from datetime import timedelta as _td

    from ..queues import Q_BULK, Q_PRIORITY, T_COLLECT_BULK, T_COLLECT_PRIORITY
    from ..registry import (
        AuthField,
        CollectionFilterField,
        CollectorRegistration,
        PlatformRegistration,
        register,
        register_platform,
    )

    register_platform(
        PlatformRegistration(
            platform=PLATFORM,
            display_name="Kaspersky Security Center",
            category="EDR / XDR",
            description=(
                "Kaspersky Security Center (Open API) — eventos do Servidor de Administração (detecções de "
                "ameaça, ataques de rede, controle de aplicativos e demais) e incidentes do KSC, com usuário "
                "dedicado de leitura."
            ),
            icon_id="kaspersky",  # logo da marca (Simple Icons) no catálogo
            docs_url=None,
            order=18,
            test_fn=_kaspersky_ksc_probe,
            required_secrets=("client_secret",),
            capabilities=frozenset({"catalog", "auth:test", "collect:events", "collect:incidents"}),
            auth_fields=(
                AuthField(key="base_url", label="URL da Open API", type="url", required=True,
                          help_text="Servidor de Administração com a porta da Open API (ex.: https://ksc.example.com:13299)."),
                AuthField(key="client_id", label="Usuário", type="string", required=True,
                          help_text=(
                              "Usuário interno do KSC dedicado à integração, sem 2FA, com leitura de eventos e "
                              "incidentes. Conta de domínio: DOMÍNIO\\usuário."
                          )),
                AuthField(key="client_secret", label="Senha", type="secret", required=True),
                AuthField(key="tenant_id", label="Servidor virtual (opcional)", type="string", required=False,
                          help_text="Nome do servidor virtual do KSC. Vazio = servidor principal."),
                AuthField(key="verify_ssl", label="Verificar SSL", type="bool", required=False,
                          help_text="O certificado do KSC costuma ser autoassinado: importe-o ou desative aqui."),
            ),
        )
    )

    register(
        CollectorRegistration(
            platform=PLATFORM,
            stream="events",
            collector_cls=KasperskyKscEventsCollector,
            refresh_fn=_kaspersky_ksc_refresher,
            schedule=_td(minutes=1),
            queue=Q_BULK,
            task_name=T_COLLECT_BULK,
            filters=(
                CollectionFilterField(
                    key="min_severity",
                    label="Severidade mínima do evento do KSC",
                    type="int_range",
                    default=1,
                    min=1,
                    max=4,
                    help_text=(
                        "1 Informação, 2 Aviso, 3 Erro, 4 Crítico. As detecções de ameaça do KSC costumam ser "
                        "Crítico; use 3 para deixar de transportar eventos de tarefa e de status."
                    ),
                    warning_text=(
                        "O que for filtrado aqui NUNCA entra na plataforma: não aparece na captura ao vivo, "
                        "não gera campos novos no Drift Explorer e não fica disponível para uma regra de "
                        "roteamento futura."
                    ),
                ),
            ),
        )
    )
    register(
        CollectorRegistration(
            platform=PLATFORM,
            stream="incidents",
            collector_cls=KasperskyKscIncidentsCollector,
            refresh_fn=_kaspersky_ksc_refresher,
            schedule=_td(minutes=2),
            queue=Q_PRIORITY,
            task_name=T_COLLECT_PRIORITY,
        )
    )


_register()
