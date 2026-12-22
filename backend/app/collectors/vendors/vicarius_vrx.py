"""Vicarius vRx — eventos de vulnerabilidade, log de atividade e inventário de ativos.

Vendor novo = 1 módulo, ZERO core. A API é a *External Data API* do vRx, servida
no host do dashboard (``https://<dashboard>.vicarius.cloud/vicarius-external-data-api``)
e autenticada por **chave de API** criada em *Settings → Integrations → API*
(exige perfil Owner; a chave não expira até ser revogada) e enviada no header
``vicarius-token``. Três streams:

- ``events`` — ``GET /incidentEvent/filter``: o log de eventos do vRx (CVE
  detectada/mitigada, abuso de memória de processo monitorado/protegido, ativo
  novo/removido, app novo, SO novo). CVE → Vulnerability Finding (2002); abuso de
  memória → Detection Finding (2004); o resto → Base Event.
- ``activity`` — ``GET /taskEndpointsEvent/filter``: o resultado de cada tarefa
  (patch, script, ação) em cada ativo — Succeeded/Notice/Failed → Scheduled Job
  Activity (1006). É a trilha de quem remediou o quê, e quando falhou.
- ``assets`` — ``GET /endpoint/search``: retrato do inventário (hostname, SO,
  status, score de risco) a cada :data:`_SNAPSHOT_EVERY` → Device Inventory Info
  (5001).

**Paginação: keyset, nunca offset.** A API pagina por ``from``/``size`` com
``size`` ≤ 500 e ``from`` ≤ 10 000 (acima disso é erro). A própria Vicarius
recomenda manter ``from=0`` e andar pelo valor do campo ordenado (``sort=+campo`` +
``q=campo>último``). É o que o coletor faz, nos dois streams temporais sobre o
instante de criação do evento (``analyticsEventCreatedAtNano``, ns; e
``analyticsEventCreatedAt``, ms) e no inventário sobre ``endpointId``.

**Empate no limite.** A doc só mostra ``>``; ``>=`` não é documentado. O pedido
usa ``campo > último − 1`` (≡ ``>= último``) e o cursor lembra as chaves já
emitidas NO instante ``último`` (``seen``), puladas no ciclo seguinte — nada se
perde num empate e nada sai duas vezes. Uma página CHEIA de itens no MESMO
instante (lote gravado de uma vez) não deixa o keyset andar; aí, e só aí, o
coletor pagina por offset DENTRO daquele instante (``campo == valor``), com a
posição no cursor (``dense_from``), até o teto de 10 000 da API.

**Instante que ainda está chegando.** A janela nunca chega ao "agora": ela para
em ``agora − 5 min`` (:data:`_SETTLE_LAG`) para não pular um evento gravado com
instante anterior mas ainda não indexado. Quando o ciclo alcança esse teto, o
cursor avança até ele (watermark em dia mesmo num stream quieto).

**Cota.** 60 consultas por 60 s por organização, compartilhada por todos os
clientes da chave. O limiter distribuído (``RATE_LIMITS_BY_VENDOR``) segura o
CentralOps em 50/min; um 429 mesmo assim espera
``X-Rate-Limit-Retry-After-Seconds`` dentro do ciclo se for curto, vai ao Celery
se for longo, ou encerra o ciclo no último ponto lido se ele já andou.

**Erros e segredo.** A API sinaliza falha também com HTTP 200 e
``serverResponseResult.serverResponseResultCode == "FAILED"`` — tratado como erro.
A chave vem do store de segredos, vai só no header e nunca aparece em erro, log ou
teste de conexão; sem seguir redirect; URL pela política de URL do core; HTTPS
obrigatório. Alguns exemplos antigos da Vicarius usam ``Authorization: Bearer``:
se o header ``vicarius-token`` for recusado (401/403), o coletor tenta o Bearer
uma vez e grava o esquema que funcionou no cursor.

Docs: https://customer-portal.vicarius.io/api-integration (índice),
``/getting-started-with-vrx-rest-api``, ``/apis-for-over-than-10k-items``,
``/api-max-throughput``, ``/api-for-listing-events-log``,
``/api-for-listing-cve-events``, ``/api-for-listing-completed-tasks-by-task-status``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

import aiohttp

from ...core import network_guard
from ..base import BaseCollector, CollectorContext, _parse_iso_utc_naive
from ..metrics import API_LATENCY
from ._rate_limit import VendorRateLimitedError

logger = logging.getLogger(__name__)

PLATFORM = "vicarius_vrx"
_API_PREFIX = "/vicarius-external-data-api"
_CLOUD_SUFFIX = ".vicarius.cloud"

#: Máximo documentado de ``size`` (e o recomendado pela Vicarius).
_PAGE_SIZE = 500
#: ``from`` acima disto é erro da API.
_MAX_OFFSET = 10_000
#: Pedidos por ciclo, por stream. No teto o cursor já aponta para o que falta.
_MAX_REQUESTS_PER_CYCLE = 20
#: A janela não chega ao "agora" (ver o docstring do módulo).
_SETTLE_LAG = timedelta(minutes=5)
#: Primeiro ciclo de um stream temporal: o último dia.
_COLD_START = timedelta(hours=24)
#: Intervalo entre retratos do inventário.
_SNAPSHOT_EVERY = timedelta(hours=12)
#: Chaves lembradas no instante do cursor (a página tem 500; a folga é para a
#: união com a memória anterior num empate que atravessa ciclos).
_MAX_SEEN = 1_000

_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=90)
_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=25)
_MAX_INLINE_WAIT = 30
_INLINE_RETRIES = 3
#: O exemplo oficial em Python espera 10 s num 429 sem header.
_DEFAULT_RETRY_AFTER = 10
_ERROR_TEXT_MAX = 200

_DASHBOARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")

#: Esquemas de autenticação, em ordem de preferência.
_AUTH_TOKEN = "token"
_AUTH_BEARER = "bearer"
_AUTH_SCHEMES = (_AUTH_TOKEN, _AUTH_BEARER)


# ── Erros ────────────────────────────────────────────────────────────────


class VicariusRateLimitedError(VendorRateLimitedError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(retry_after, vendor=PLATFORM)


class VicariusConfigError(ValueError):
    """URL ou chave inválidas (mensagem sem segredo)."""


class VicariusContractError(RuntimeError):
    """A resposta não segue o contrato documentado, ou a API respondeu FAILED."""


class VicariusApiError(aiohttp.ClientResponseError):
    """Erro HTTP do vRx (401/403 marcam erro de autenticação no pipeline).

    Montado SÓ a partir da resposta: o ``request_info`` de um ``raise_for_status``
    levaria o header com a chave para o log de exceção.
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


# ── Configuração ─────────────────────────────────────────────────────────


def api_base(raw: Optional[str]) -> str:
    """``https://<dashboard>.vicarius.cloud`` validada pela política de URL do core.

    Aceita o nome do dashboard sozinho (``acme`` → ``https://acme.vicarius.cloud``),
    o host sem esquema e a URL colada com qualquer caminho (o do dashboard ou o
    da API) — a API mora sempre na raiz do host. HTTPS obrigatório.
    """
    from ...core.url_policy import normalize_service_url

    text = (raw or "").strip()
    if not text:
        raise VicariusConfigError(
            "informe a URL do dashboard do vRx (ex.: https://acme.vicarius.cloud) ou só o nome dele"
        )
    if "://" not in text:
        text = f"https://{text}{_CLOUD_SUFFIX}" if _DASHBOARD_RE.match(text) else f"https://{text}"
    parts = urlsplit(text)
    if parts.scheme.lower() != "https":
        raise VicariusConfigError("use https:// — a chave de API não pode trafegar em claro")
    if not parts.netloc:
        raise VicariusConfigError("URL do dashboard sem host")
    try:
        base = normalize_service_url(f"https://{parts.netloc}")
    except ValueError as exc:
        raise VicariusConfigError(f"URL do dashboard inválida: {exc}") from exc
    if not base:
        raise VicariusConfigError("URL do dashboard inválida")
    return base.rstrip("/")


def check_token(raw: Optional[str]) -> str:
    token = (raw or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise VicariusConfigError("chave de API não configurada")
    if len(token) < 16 or any(c.isspace() for c in token):
        raise VicariusConfigError(
            "chave de API em formato inesperado — copie a chave inteira exibida em Settings → Integrations → API"
        )
    return token


def _load_settings(integration_id: int) -> Dict[str, Any]:
    """URL, chave e TLS da integração (sync, rodar em thread)."""
    from ...db import database, models
    from ...services import integration_secrets

    with database.SessionLocal() as db:
        integ = db.get(models.Integration, integration_id)
        if integ is None:
            raise RuntimeError(f"vicarius_vrx: integração {integration_id} não encontrada")
        return {
            "base_url": integ.base_url or "",
            "token": integration_secrets.read_secret(integ, "client_secret") or "",
            "verify_ssl": True if integ.verify_ssl is None else bool(integ.verify_ssl),
        }


# ── Tempo ────────────────────────────────────────────────────────────────

_NS_PER_UNIT = {"ns": 1, "ms": 1_000_000}


def _utcnow() -> datetime:
    """Agora em UTC, naive e truncado ao milissegundo."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


def _iso(moment: datetime) -> str:
    """RFC 3339 UTC; frações só quando existem (até µs)."""
    if moment.microsecond:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0") + "Z"
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_native(moment: datetime, unit: str) -> int:
    """Instante naive-UTC → epoch na unidade do campo (``ns`` ou ``ms``)."""
    aware = moment.replace(tzinfo=timezone.utc)
    micros = int(aware.timestamp()) * 1_000_000 + aware.microsecond
    return micros * 1000 // _NS_PER_UNIT[unit]


def _from_native(value: int, unit: str) -> datetime:
    ns = value * _NS_PER_UNIT[unit]
    secs, rem = divmod(ns, 1_000_000_000)
    return datetime(1970, 1, 1) + timedelta(seconds=secs, microseconds=rem // 1000)


def _as_int(value: Any) -> Optional[int]:
    """Número inteiro de um campo da API (int, float ou string numérica)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == value:
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def epoch_to_iso(value: Any) -> Optional[str]:
    """Epoch de unidade desconhecida (s, ms, µs ou ns, pela magnitude) → ISO-8601 ``Z``.

    O vRx mistura unidades: ``analyticsEventCreatedAtNano`` tem 19 dígitos,
    ``analyticsEventCreatedAt`` 13 (ms). O engine de mapping só conhece s/ms, então
    o coletor entrega o instante já em ISO (``vrxTime``).
    """
    n = _as_int(value)
    if n is None or n <= 0:
        return None
    if n >= 10**17:
        ns = n
    elif n >= 10**14:
        ns = n * 1_000
    elif n >= 10**11:
        ns = n * 1_000_000
    else:
        ns = n * 1_000_000_000
    try:
        return _iso(_from_native(ns, "ns"))
    except (OverflowError, ValueError):
        return None


def _parse_retry_after(*values: Optional[str]) -> int:
    for value in values:
        try:
            return max(1, int(float(str(value).strip())))
        except (TypeError, ValueError):
            continue
    return _DEFAULT_RETRY_AFTER


def _get_ci(body: Dict[str, Any], key: str) -> Any:
    """Campo de topo sem depender da caixa (a doc mostra ``ServerResponseObject`` e ``serverResponseObject``)."""
    if key in body:
        return body[key]
    low = key.lower()
    for k, v in body.items():
        if isinstance(k, str) and k.lower() == low:
            return v
    return None


def _dig(obj: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


# ── Transporte ───────────────────────────────────────────────────────────


def _scrub(text: Any, token: str) -> str:
    out = str(text)[:_ERROR_TEXT_MAX]
    return out.replace(token, "***") if token else out


def _auth_headers(token: str, scheme: str) -> Dict[str, str]:
    if scheme == _AUTH_BEARER:
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    return {"vicarius-token": token, "Accept": "application/json"}


async def _json_or_none(resp: aiohttp.ClientResponse) -> Any:
    try:
        return await resp.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return None


def _result_message(body: Any, token: str) -> str:
    """Texto do ``serverResponseResult`` (ou ``message``) sem a chave."""
    if not isinstance(body, dict):
        return ""
    result = _get_ci(body, "serverResponseResult")
    parts: List[str] = []
    if isinstance(result, dict):
        for key, value in result.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and key != "serverResponseResultCode":
                parts.append(str(value))
    for key in ("message", "error", "errorMessage"):
        value = body.get(key)
        if isinstance(value, str) and value:
            parts.append(value)
    return _scrub("; ".join(parts), token)


_HINT_AUTH = (
    "confira a chave em Settings → Integrations → API (ela é revogável e só um usuário Owner cria) "
    "e a URL do dashboard"
)


async def _get(
    session: aiohttp.ClientSession,
    base: str,
    token: str,
    scheme: str,
    path: str,
    params: Sequence[Tuple[str, str]],
    *,
    ssl: Any,
    timeout: aiohttp.ClientTimeout,
) -> Any:
    """Um GET na API → corpo JSON validado, ou exceção com mensagem limpa."""
    url = f"{base}{_API_PREFIX}/{path}"
    async with session.get(
        url, params=list(params), headers=_auth_headers(token, scheme), allow_redirects=False,
        timeout=timeout, ssl=ssl,
    ) as resp:
        if resp.status in (429, 503):
            raise _Throttled(_parse_retry_after(
                resp.headers.get("X-Rate-Limit-Retry-After-Seconds"), resp.headers.get("Retry-After"),
            ))
        if 300 <= resp.status < 400:
            raise VicariusApiError(
                resp, f"redirecionamento recusado (HTTP {resp.status}) — informe a URL do dashboard (https://<nome>.vicarius.cloud)"
            )
        body = await _json_or_none(resp)
        message = _result_message(body, token)
        if resp.status == 401:
            raise VicariusApiError(resp, f"chave de API recusada (HTTP 401) — {_HINT_AUTH}")
        if resp.status == 403:
            raise VicariusApiError(resp, f"acesso negado (HTTP 403{': ' + message if message else ''}) — {_HINT_AUTH}")
        if resp.status == 404:
            raise VicariusApiError(
                resp, "rota da API não encontrada — confira o nome do dashboard (https://<nome>.vicarius.cloud)",
            )
        if resp.status != 200:
            raise VicariusApiError(resp, f"HTTP {resp.status}{': ' + message if message else ''}")
    if isinstance(body, dict):
        result = _get_ci(body, "serverResponseResult")
        code = result.get("serverResponseResultCode") if isinstance(result, dict) else None
        if isinstance(code, str) and code.upper() == "FAILED":
            raise VicariusContractError(f"o vRx respondeu FAILED em /{path}: {message or 'sem detalhe'}")
    return body


def _records(body: Any, path: str) -> List[Dict[str, Any]]:
    """``{"serverResponseObject": [...]}`` → registros, validado."""
    if not isinstance(body, dict):
        raise VicariusContractError(f"resposta de /{path} não é um objeto JSON")
    items = _get_ci(body, "serverResponseObject")
    if items is None:
        return []
    if not isinstance(items, list):
        raise VicariusContractError(f"resposta de /{path} sem a lista serverResponseObject")
    return [i for i in items if isinstance(i, dict)]


def _content_key(item: Dict[str, Any]) -> str:
    """Chave estável de um registro sem ``_id`` (hash do conteúdo)."""
    blob = json.dumps(item, sort_keys=True, default=str, separators=(",", ":"))
    return "sha1:" + hashlib.sha1(blob.encode("utf-8")).hexdigest()


# ── Enriquecimento (campos sem ``_``: o engine reserva o prefixo) ─────────

_MEMORY_HINTS = ("memory", "abuse", "exploit", "protect", "attack", "threat")
_MITIGATED_HINTS = ("mitigat", "resolv", "fixed", "patched", "remediat", "removed", "closed")


def _event_kind(item: Dict[str, Any]) -> Tuple[str, str]:
    """(tipo, ação) de um ``incidentEvent``: vulnerability/detection/event × detected/mitigated.

    A Vicarius não publica o enum de ``incidentEventIncidentEventType`` (a doc só
    mostra ``DetectedVulnerability``); a tela de eventos lista "CVEs Detected",
    "CVEs Mitigated" e "Process Memory Abuse - Monitored/Protected". A decisão
    olha a PRESENÇA do objeto de vulnerabilidade primeiro e o nome depois.
    """
    raw_type = str(item.get("incidentEventIncidentEventType") or item.get("analyticsEventAction") or "")
    low = raw_type.lower()
    action = "mitigated" if any(h in low for h in _MITIGATED_HINTS) else "detected"
    vuln = item.get("incidentEventVulnerability")
    if (isinstance(vuln, dict) and vuln) or "vulnerab" in low or "cve" in low:
        return "vulnerability", action
    if any(h in low for h in _MEMORY_HINTS):
        return "detection", "protected" if "protect" in low else "monitored"
    return "event", action


def _os_family(name: Any, family: Any) -> str:
    text = f"{family or ''} {name or ''}".lower()
    if "windows" in text:
        return "windows"
    if "mac" in text or "darwin" in text or "os x" in text:
        return "macos"
    if any(h in text for h in ("linux", "ubuntu", "debian", "centos", "red hat", "rhel", "suse", "fedora", "amazon", "oracle", "rocky", "alma")):
        return "linux"
    return "other" if text.strip() else "unknown"


def _endpoint_os_family(endpoint: Any) -> Optional[str]:
    """Família do SO de um objeto ``endpoint`` do vRx, ou ``None`` se ele não traz SO."""
    os_obj = endpoint.get("endpointOperatingSystem") if isinstance(endpoint, dict) else None
    if not isinstance(os_obj, dict) or not (
        os_obj.get("operatingSystemName") or _dig(os_obj, "operatingSystemOperatingSystemFamily", "operatingSystemFamilyName")
    ):
        return None
    return _os_family(
        os_obj.get("operatingSystemName"),
        _dig(os_obj, "operatingSystemOperatingSystemFamily", "operatingSystemFamilyName"),
    )


def _enrich_event(item: Dict[str, Any]) -> Dict[str, Any]:
    item["vrxTime"] = epoch_to_iso(item.get("analyticsEventCreatedAtNano")) or epoch_to_iso(
        item.get("analyticsEventCreatedAt")
    )
    kind, action = _event_kind(item)
    item["vrxEventKind"] = kind
    item["vrxEventAction"] = action
    family = _endpoint_os_family(item.get("incidentEventEndpoint"))
    if family:
        item["vrxOsFamily"] = family
    return item


def _enrich_activity(item: Dict[str, Any]) -> Dict[str, Any]:
    item["vrxTime"] = epoch_to_iso(item.get("analyticsEventCreatedAt")) or epoch_to_iso(
        item.get("analyticsEventCreatedAtNano")
    )
    status = _dig(item, "taskEndpointsEventActionStatus", "actionStatusName") or _dig(
        item, "taskEndpointsEventOrganizationEndpointPatchPatchPackages",
        "organizationEndpointPatchPatchPackagesActionStatus", "actionStatusName",
    )
    if isinstance(status, str) and status:
        item["vrxTaskStatus"] = status
    family = _endpoint_os_family(item.get("taskEndpointsEventEndpoint"))
    if family:
        item["vrxOsFamily"] = family
    return item


def _enrich_asset(item: Dict[str, Any], run: str) -> Dict[str, Any]:
    item["vrxTime"] = run
    item["vrxSnapshotAt"] = run
    item["vrxOsFamily"] = _endpoint_os_family(item) or "unknown"
    for key in ("endpointCreatedAt", "endpointUpdatedAt"):
        iso = epoch_to_iso(item.get(key))
        if iso:
            item[f"{key}Iso"] = iso
    return item


# ── Coletor ──────────────────────────────────────────────────────────────


class _Budget:
    """Pedidos restantes no ciclo (``None`` = sem teto: backfill)."""

    def __init__(self, limit: Optional[int]) -> None:
        self.limit = limit
        self.used = 0

    def exhausted(self) -> bool:
        return self.limit is not None and self.used >= self.limit


class _VicariusCollector(BaseCollector):
    """Transporte, autenticação e throttling comuns aos três streams."""

    platform = PLATFORM
    path: str

    def __init__(self, ctx: CollectorContext) -> None:
        super().__init__(ctx)
        self._host = ""
        self._base = ""
        self._token = ""
        self._ssl: Any = None
        self._scheme = _AUTH_TOKEN
        self._scheme_confirmed = False
        self._progress = False
        self._emitted: Set[str] = set()

    @property
    def domain(self) -> str:
        return self._host or "vicarius-vrx"

    async def _setup(self) -> Dict[str, Any]:
        cfg = await asyncio.to_thread(_load_settings, self.ctx.integration_id)
        self._base = api_base(cfg["base_url"])
        self._host = urlsplit(self._base).hostname or "vicarius-vrx"
        self._token = check_token(cfg["token"])
        self._ssl = None if cfg["verify_ssl"] else False
        cursor = dict(self.ctx.cursor or {})
        if cursor.get("auth") in _AUTH_SCHEMES:
            self._scheme = cursor["auth"]
            self._scheme_confirmed = True
        return cursor

    async def _call(self, params: Sequence[Tuple[str, str]], budget: _Budget) -> List[Dict[str, Any]]:
        """Uma página do stream, com espera curta de 429 e o fallback de esquema."""
        attempt = 0
        while True:
            try:
                await self.ctx.rate_limiter.acquire(self.ctx.integration_id, self.platform)
            except TimeoutError:
                # A cota local (50/min, compartilhada pelos streams) não abriu a tempo.
                raise _Throttled(_DEFAULT_RETRY_AFTER) from None
            budget.used += 1
            started = time.monotonic()
            try:
                async with self.ctx.domain_limiter.slot(self.domain):
                    body = await _get(
                        self.ctx.session, self._base, self._token, self._scheme, self.path, params,
                        ssl=self._ssl, timeout=_REQUEST_TIMEOUT,
                    )
                self._scheme_confirmed = True
                return _records(body, self.path)
            except _Throttled as exc:
                attempt += 1
                if exc.retry_after > _MAX_INLINE_WAIT or attempt > _INLINE_RETRIES:
                    raise
                logger.info(
                    "vicarius_vrx %s: limite de consultas — nova tentativa em %ss (%d/%d, integration=%s)",
                    self.stream, exc.retry_after, attempt, _INLINE_RETRIES, self.ctx.integration_id,
                )
                await asyncio.sleep(exc.retry_after)
            except VicariusApiError as exc:
                if exc.status in (401, 403) and not self._scheme_confirmed and self._scheme == _AUTH_TOKEN:
                    # Exemplos antigos da Vicarius usam Bearer: tenta uma vez.
                    logger.info(
                        "vicarius_vrx %s: header vicarius-token recusado (HTTP %s) — tentando Authorization: Bearer "
                        "(integration=%s)", self.stream, exc.status, self.ctx.integration_id,
                    )
                    self._scheme = _AUTH_BEARER
                    try:
                        return await self._call(params, budget)
                    except VicariusApiError as second:
                        if second.status in (401, 403):
                            self._scheme = _AUTH_TOKEN
                            raise exc from None
                        raise
                raise
            finally:
                API_LATENCY.labels(vendor=self.platform, stream=self.stream).observe(time.monotonic() - started)

    def _key(self, item: Dict[str, Any]) -> str:
        """``_id`` do documento; sem ele, o hash do conteúdo CRU.

        ``vrxId`` (gravado antes do ``yield``) vem primeiro: o pipeline chama
        ``extract_message_id`` no registro JÁ enriquecido, cujo hash seria outro.
        O mapping também lê ``vrxId`` — o engine reserva o prefixo ``_``.
        """
        if isinstance(item.get("vrxId"), str) and item["vrxId"]:
            return item["vrxId"]
        ident = item.get("_id") or item.get("id")
        if isinstance(ident, (str, int)) and not isinstance(ident, bool) and str(ident):
            return str(ident)
        return _content_key(item)

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        return self._key(event)

    def _first(self, key: str) -> bool:
        """Cada registro sai uma vez por ciclo (página relida após 429, bloco denso)."""
        if key in self._emitted:
            return False
        self._emitted.add(key)
        return True


@dataclass(frozen=True)
class KeysetSpec:
    path: str
    #: Campo numérico de criação, crescente, usado como keyset.
    field: str
    #: Unidade do campo: ``ns`` ou ``ms``.
    unit: str


EVENTS = KeysetSpec(path="incidentEvent/filter", field="analyticsEventCreatedAtNano", unit="ns")
ACTIVITY = KeysetSpec(path="taskEndpointsEvent/filter", field="analyticsEventCreatedAt", unit="ms")


class _VicariusTimelineCollector(_VicariusCollector):
    """Keyset crescente sobre o instante de criação, com memória de empate."""

    spec: KeysetSpec

    def __init__(self, ctx: CollectorContext) -> None:
        super().__init__(ctx)
        self.path = self.spec.path
        self._lower = 0
        self._seen: Set[str] = set()
        self._dense_from: Optional[int] = None
        self._caught_up = False

    def _enrich(self, item: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError

    def _value(self, item: Dict[str, Any]) -> Optional[int]:
        return _as_int(item.get(self.spec.field))

    def _params(self, query: str, offset: int = 0) -> List[Tuple[str, str]]:
        return [
            ("from", str(offset)),
            ("size", str(_PAGE_SIZE)),
            ("sort", f"+{self.spec.field}"),
            ("q", query),
        ]

    # ── coleta ───────────────────────────────────────────────────────────

    async def collect(self) -> AsyncIterator[Dict[str, Any]]:
        cursor = await self._setup()
        now = _utcnow()
        ceiling = now - _SETTLE_LAG
        if "backfill_from_ts" in cursor:
            lo = _parse_iso_utc_naive(str(cursor.get("backfill_from_ts") or "")) or (ceiling - _COLD_START)
            hi = min(_parse_iso_utc_naive(str(cursor.get("backfill_to_ts") or "")) or ceiling, ceiling)
            async for event in self._drain(_to_native(lo, self.spec.unit), set(), None,
                                           _to_native(hi, self.spec.unit), _Budget(None)):
                yield event
            return

        lower = _as_int(cursor.get("after"))
        if lower is None or lower <= 0:
            if cursor.get("after") is not None:
                logger.warning(
                    "vicarius_vrx %s: cursor ilegível — recomeçando a frio (integration=%s)",
                    self.stream, self.ctx.integration_id,
                )
            lower = _to_native(ceiling - _COLD_START, self.spec.unit)
        seen = {k for k in cursor.get("seen") or [] if isinstance(k, str) and k}
        dense = _as_int(cursor.get("dense_from"))
        upper = _to_native(ceiling, self.spec.unit)
        async for event in self._drain(lower, seen, dense, upper, _Budget(_MAX_REQUESTS_PER_CYCLE)):
            yield event

        lower, seen, dense = self._lower, self._seen, self._dense_from
        if self._caught_up and dense is None and lower < upper:
            # Tudo abaixo do teto foi lido: o cursor anda até ele. Nenhum item tem
            # valor == ``upper`` (o pedido é ``< upper``), então a memória zera.
            lower, seen = upper, set()
        final: Dict[str, Any] = {
            "after": lower,
            "since": _iso(_from_native(lower, self.spec.unit)),
            "auth": self._scheme,
        }
        if seen:
            final["seen"] = sorted(seen)[:_MAX_SEEN]
        if dense is not None:
            final["dense_from"] = dense
        self.ctx.cursor = final

    async def _drain(
        self, lower: int, seen: Set[str], dense: Optional[int], upper: int, budget: _Budget,
    ) -> AsyncIterator[Dict[str, Any]]:
        """Lê ``[lower, upper)`` em ordem crescente; o estado final fica em ``self``."""
        self._lower, self._seen, self._dense_from = lower, set(seen), dense
        self._caught_up = False
        field = self.spec.field
        while self._lower < upper:
            if self.ctx.bounded_per_cycle and budget.exhausted():
                self.mark_cycle_capped()
                logger.info(
                    "vicarius_vrx %s: teto de %d pedidos/ciclo com backlog a partir de %s (integration=%s)",
                    self.stream, _MAX_REQUESTS_PER_CYCLE,
                    _iso(_from_native(self._lower, self.spec.unit)), self.ctx.integration_id,
                )
                return
            try:
                if self._dense_from is not None:
                    finished = False
                    async for event in self._dense_page(budget):
                        yield event
                    finished = self._dense_from is None
                    if finished:
                        self._lower, self._seen = self._lower + 1, set()
                    continue
                items = await self._call(
                    self._params(f"{field}>{self._lower - 1};{field}<{upper}"), budget,
                )
            except _Throttled as exc:
                if not self._progress:
                    raise VicariusRateLimitedError(exc.retry_after) from None
                logger.warning(
                    "vicarius_vrx %s: limite de consultas persistente (%ss) — ciclo encerrado no último "
                    "ponto lido (integration=%s)", self.stream, exc.retry_after, self.ctx.integration_id,
                )
                return
            if not items:
                self._caught_up = True
                return
            pairs = sorted(
                ((self._value(i), i) for i in items),
                key=lambda p: p[0] if p[0] is not None else self._lower,
            )
            values = [v if v is not None else self._lower for v, _ in pairs]
            if len(items) >= _PAGE_SIZE and all(v == self._lower for v in values):
                # Página cheia no MESMO instante: o keyset não anda — offset dentro dele.
                logger.warning(
                    "vicarius_vrx %s: mais de %d registros no instante %s — paginando por offset "
                    "dentro dele (integration=%s)",
                    self.stream, _PAGE_SIZE, self._lower, self.ctx.integration_id,
                )
                self._dense_from = 0
                continue
            last = max(values)
            fresh_seen: Set[str] = set(self._seen) if last == self._lower else set()
            for (raw_value, item), value in zip(pairs, values):
                key = self._key(item)
                if value == last:
                    fresh_seen.add(key)
                if value == self._lower and key in self._seen:
                    continue
                if raw_value is None:
                    logger.debug("vicarius_vrx %s: registro sem %s — emitido sem avançar", self.stream, field)
                if self._first(key):
                    item["vrxId"] = key
                    yield self._enrich(item)
            self._lower, self._seen = last, fresh_seen
            self._progress = True
            if len(items) < _PAGE_SIZE:
                self._caught_up = True
                return

    async def _dense_page(self, budget: _Budget) -> AsyncIterator[Dict[str, Any]]:
        """Uma página do bloco ``campo == self._lower`` a partir de ``self._dense_from``."""
        offset = self._dense_from or 0
        if offset >= _MAX_OFFSET:
            logger.error(
                "vicarius_vrx %s: mais de %d registros no instante %s — a API não pagina além disso; "
                "o excedente desse instante não é lido (integration=%s)",
                self.stream, _MAX_OFFSET, self._lower, self.ctx.integration_id,
            )
            self._dense_from = None
            return
        items = await self._call(self._params(f"{self.spec.field}=={self._lower}", offset), budget)
        for item in items:
            key = self._key(item)
            if key in self._seen:
                continue
            if self._first(key):
                item["vrxId"] = key
                yield self._enrich(item)
        self._progress = True
        self._dense_from = None if len(items) < _PAGE_SIZE else offset + len(items)

    @classmethod
    def watermark_at(cls, cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
        """``since`` — o instante de criação até onde o log do vRx já foi lido."""
        return cls.watermark_from_iso(cursor, "since")


class VicariusEventsCollector(_VicariusTimelineCollector):
    """Log de eventos (``incidentEvent``) → Vulnerability/Detection Finding ou Base Event."""

    stream = "events"
    event_type = "vicarius_vrx.event"
    spec = EVENTS

    def _enrich(self, item: Dict[str, Any]) -> Dict[str, Any]:
        return _enrich_event(item)


class VicariusActivityCollector(_VicariusTimelineCollector):
    """Resultado das tarefas por ativo (``taskEndpointsEvent``) → Scheduled Job Activity."""

    stream = "activity"
    event_type = "vicarius_vrx.activity"
    spec = ACTIVITY

    def _enrich(self, item: Dict[str, Any]) -> Dict[str, Any]:
        return _enrich_activity(item)


class VicariusAssetsCollector(_VicariusCollector):
    """Retrato do inventário (``endpoint/search``) a cada :data:`_SNAPSHOT_EVERY`.

    Cursor: ``{"run", "after", "done_at", "auth"}`` — ``run`` é o início do retrato
    em andamento (identifica a emissão: cada retrato reemite todo ativo), ``after``
    o maior ``endpointId`` já lido nele e ``done_at`` o fim do último completo.
    """

    stream = "assets"
    event_type = "vicarius_vrx.asset"
    path = "endpoint/search"

    async def collect(self) -> AsyncIterator[Dict[str, Any]]:
        cursor = await self._setup()
        now = _utcnow()
        run = cursor.get("run") if isinstance(cursor.get("run"), str) else None
        after = _as_int(cursor.get("after")) if run else None
        done_at = cursor.get("done_at") if isinstance(cursor.get("done_at"), str) else None
        forced = "backfill_from_ts" in cursor
        if forced:
            run, after = _iso(now), None
        elif run is None:
            last = _parse_iso_utc_naive(done_at or "")
            if not forced and last is not None and now - last < _SNAPSHOT_EVERY:
                self.ctx.cursor = {"done_at": done_at, "auth": self._scheme}
                return
            run, after = _iso(now), None

        budget = _Budget(None if forced else _MAX_REQUESTS_PER_CYCLE)
        finished = False
        while True:
            if self.ctx.bounded_per_cycle and budget.exhausted():
                self.mark_cycle_capped()
                logger.info(
                    "vicarius_vrx assets: teto de %d pedidos/ciclo no retrato %s após endpointId=%s (integration=%s)",
                    _MAX_REQUESTS_PER_CYCLE, run, after, self.ctx.integration_id,
                )
                break
            params: List[Tuple[str, str]] = [
                ("from", "0"), ("size", str(_PAGE_SIZE)), ("sort", "+endpointId"),
            ]
            if after is not None:
                params.append(("q", f"endpointId>{after}"))
            try:
                items = await self._call(params, budget)
            except _Throttled as exc:
                if not self._progress:
                    raise VicariusRateLimitedError(exc.retry_after) from None
                logger.warning(
                    "vicarius_vrx assets: limite de consultas persistente (%ss) — retrato retomado no próximo "
                    "ciclo (integration=%s)", exc.retry_after, self.ctx.integration_id,
                )
                break
            ids = [_as_int(i.get("endpointId")) for i in items]
            if items and all(v is None for v in ids):
                raise VicariusContractError("ativos sem endpointId — o keyset do inventário não tem como andar")
            for item in items:
                ident = str(item.get("endpointHash") or item.get("endpointId") or self._key(item))
                if self._first(f"{ident}@{run}"):
                    item["vrxId"] = ident
                    yield _enrich_asset(item, run)
            self._progress = True
            known = [v for v in ids if v is not None]
            if known:
                after = max(known) if after is None else max(after, max(known))
            if len(items) < _PAGE_SIZE:
                finished = True
                break

        if forced:
            # Backfill: retrato avulso e completo; o cursor do polling não é tocado.
            return
        if finished:
            self.ctx.cursor = {"done_at": run, "auth": self._scheme}
        else:
            self.ctx.cursor = {"run": run, "after": after, "auth": self._scheme,
                               **({"done_at": done_at} if done_at else {})}

    def extract_message_id(self, event: Dict[str, Any]) -> str:
        """Ativo + retrato: o mesmo ativo sai de novo a cada retrato, nunca duas vezes no mesmo."""
        ident = event.get("endpointHash") or event.get("endpointId") or self._key(event)
        return f"{ident}@{event.get('vrxSnapshotAt') or ''}"


COLLECTORS = (VicariusEventsCollector, VicariusActivityCollector, VicariusAssetsCollector)


# ── Refresher + teste de conexão ─────────────────────────────────────────


async def _vicarius_refresher(integration_id: int) -> Dict[str, object]:
    """No-op p/ o framework: a chave de API é estática (revogada no dashboard)."""
    return {"access_token": "", "expires_in": 3600}


_PROBES = (
    ("ativos", "endpoint/search", (("from", "0"), ("size", "1"))),
    ("eventos", EVENTS.path, (("from", "0"), ("size", "1"), ("sort", f"-{EVENTS.field}"))),
    ("atividade", ACTIVITY.path, (("from", "0"), ("size", "1"), ("sort", f"-{ACTIVITY.field}"))),
)


async def _vicarius_probe(cfg: Dict[str, Any]) -> Any:
    """Teste STATELESS pré-save: uma consulta de 1 registro em cada stream.

    Passa só se os três responderem. Diz qual header de autenticação o vRx aceitou
    e o instante do evento mais recente. A chave nunca é ecoada.
    """
    from ..output.base import TestResult

    try:
        base = api_base(cfg.get("base_url"))
        token = check_token(cfg.get("client_secret"))
    except VicariusConfigError as exc:
        return TestResult.failed(str(exc))
    verify = cfg.get("verify_ssl")
    ssl: Any = None if (verify is None or bool(verify)) else False
    host = urlsplit(base).hostname
    t0 = time.perf_counter()
    states: List[str] = []
    failed = False
    scheme = _AUTH_TOKEN
    try:
        async with network_guard.client_session(timeout=_PROBE_TIMEOUT) as session:
            async def get(path: str, params: Sequence[Tuple[str, str]], how: str) -> Any:
                return await _get(session, base, token, how, path, params, ssl=ssl, timeout=_PROBE_TIMEOUT)

            # Autenticação primeiro: o inventário é a consulta mais barata.
            label, path, params = _PROBES[0]
            try:
                try:
                    body = await get(path, params, scheme)
                except VicariusApiError as exc:
                    if exc.status not in (401, 403):
                        raise
                    scheme = _AUTH_BEARER
                    try:
                        body = await get(path, params, scheme)
                    except VicariusApiError as second:
                        if second.status in (401, 403):
                            raise exc from None
                        raise
                _records(body, path)
                states.append(f"{label}: ok")
            except VicariusApiError as exc:
                return TestResult.failed(f"Falha de autenticação ou URL — {exc.message}")
            for label, path, params in _PROBES[1:]:
                try:
                    items = _records(await get(path, params, scheme), path)
                    latest = None
                    if items:
                        latest = epoch_to_iso(items[0].get("analyticsEventCreatedAtNano")) or epoch_to_iso(
                            items[0].get("analyticsEventCreatedAt")
                        )
                    states.append(f"{label}: ok" + (f", mais recente em {latest}" if latest else ", vazio"))
                except _Throttled as exc:
                    failed = True
                    states.append(f"{label}: limite de consultas do vRx (tente em {exc.retry_after}s)")
                except (VicariusApiError, VicariusContractError) as exc:
                    failed = True
                    states.append(f"{label}: {_scrub(getattr(exc, 'message', exc), token)}")
    except _Throttled as exc:
        return TestResult.failed(f"Limite de consultas do vRx atingido — tente de novo em {exc.retry_after}s")
    except VicariusContractError as exc:
        return TestResult.failed(_scrub(exc, token))
    except aiohttp.ClientSSLError:
        return TestResult.failed(
            "Falha de TLS ao falar com o vRx — confira o certificado ou desligue a verificação SSL"
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        return TestResult.failed(f"Falha ao falar com o vRx ({host}): {type(exc).__name__}")
    header = "vicarius-token" if scheme == _AUTH_TOKEN else "Authorization: Bearer"
    detail = f"autenticação pelo header {header}; " + "; ".join(states)
    if failed:
        return TestResult.failed(f"Nem todo fluxo está acessível — {detail}")
    return TestResult.passed(f"Conexão OK — {detail}", latency_ms=(time.perf_counter() - t0) * 1000.0)


# ── Self-registration ────────────────────────────────────────────────────


def _register() -> None:
    from datetime import timedelta as _td

    from ..queues import Q_BULK, Q_PRIORITY, T_COLLECT_BULK, T_COLLECT_PRIORITY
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
            display_name="Vicarius vRx",
            category="Vulnerabilidades / Patch",
            description=(
                "Vicarius vRx — log de eventos (CVE detectada e mitigada com CVSS, sensibilidade, app e "
                "ativo; abuso de memória de processo), resultado das tarefas de patch/script por ativo e "
                "inventário de ativos, pela External Data API com chave de API."
            ),
            icon_id="vicarius",  # símbolo oficial vendado no frontend (src/assets/vicarius.svg)
            docs_url="https://customer-portal.vicarius.io/api-integration",
            order=44,
            test_fn=_vicarius_probe,
            required_secrets=("client_secret",),
            capabilities=frozenset({"catalog", "auth:test", *(f"collect:{c.stream}" for c in COLLECTORS)}),
            auth_fields=(
                AuthField(key="base_url", label="URL do dashboard", type="url", required=True,
                          help_text=(
                              "https://<nome>.vicarius.cloud — ou só o nome do dashboard. "
                              "A API é lida em /vicarius-external-data-api no mesmo host."
                          )),
                AuthField(key="client_secret", label="Chave de API", type="secret", required=True,
                          help_text=(
                              "Criada por um usuário Owner em Settings → Integrations → API → Create Integration. "
                              "Não expira até ser revogada; a cota é de 60 consultas/min por organização, "
                              "compartilhada com outras integrações que usem a API."
                          )),
                AuthField(key="verify_ssl", label="Verificar SSL", type="bool", required=False,
                          help_text="Mantenha ligado; desligue só num vRx com certificado próprio."),
            ),
        )
    )

    schedules = {
        "events": (_td(minutes=5), Q_PRIORITY, T_COLLECT_PRIORITY),
        "activity": (_td(minutes=10), Q_PRIORITY, T_COLLECT_PRIORITY),
        # O retrato sai a cada 12 h; o ciclo de 30 min só retoma um retrato capado.
        "assets": (_td(minutes=30), Q_BULK, T_COLLECT_BULK),
    }
    for cls in COLLECTORS:
        every, queue, task = schedules[cls.stream]
        register(
            CollectorRegistration(
                platform=PLATFORM,
                stream=cls.stream,
                collector_cls=cls,
                refresh_fn=_vicarius_refresher,
                schedule=every,
                queue=queue,
                task_name=task,
            )
        )


_register()
