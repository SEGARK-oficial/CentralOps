"""Esqueleto comum dos enrichers REMOTOS de reputação (W4.4).

VirusTotal, AbuseIPDB, OTX e GreyNoise têm o mesmo formato: uma API HTTP por
indicador, chave no header, cota por chave, 429 com ``Retry-After``, 404 (ou
"zero relatos") = indicador desconhecido. O que muda é o parse da resposta.
Este módulo carrega o que é igual — para que um bug de cota ou de privacidade
seja corrigido UMA vez, não quatro:

* **cota ANTES da requisição** (token-bucket por processo, identidade = digest
  da chave + nome do provedor): chave além da cota fica AUSENTE do mapa, que o
  runtime trata como UNKNOWN e repergunta no próximo ciclo — nunca como MISS;
* **429 trava o bucket** pelo ``Retry-After`` e as demais chaves do lote nem saem;
* **401/403 é ``ProviderUnauthorized``** (classificado ``auth`` na métrica, não
  ``unknown`` — o operador precisa saber que é a credencial);
* **falha nunca parece sucesso**: se nenhuma chave consultada teve resposta, a
  exceção sobe (breaker, métrica, log de atividade); com resultado parcial o lote
  segue e ``BulkResult.failed`` diz quantas falharam e por quê;
* **IP privado/loopback/link-local NÃO sai** para o provedor: é cota queimada e
  dado interno vazando para um terceiro em troca de um 422 ou de lixo. Fica
  ausente do mapa, sem contar como consulta;
* **teto por lote** com log do que ficou de fora — truncar em silêncio faria a
  cobertura parecer total.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Sequence

import aiohttp
from pydantic import BaseModel, Field

from ...core.network_guard import is_public_address
from .contract import NOT_APPLICABLE, BulkResult, EnrichContext
from .ratelimit import buckets_for
from .tables import TableError

logger = logging.getLogger(__name__)


class RemoteQuotaExceeded(RuntimeError):
    """429 do provedor (ou Retry-After ainda vigente). ``rate_limit`` na métrica;
    ``retry_after_s`` vira cooldown mínimo do breaker."""

    def __init__(self, message: str, *, retry_after_s: float = 60.0) -> None:
        super().__init__(message)
        self.retry_after_s = float(retry_after_s)


class ProviderUnauthorized(PermissionError):
    """401/403: a credencial. O nome carrega ``Unauthorized`` de propósito —
    ``_error_reason`` classifica pelo nome da classe e ``PermissionError`` puro
    cairia em ``unknown``."""


class RemoteBatchConfig(BaseModel):
    """Campos que TODO enricher remoto de reputação tem. Subclasses acrescentam
    os seus e sobrescrevem os defaults de cota com os limites públicos do
    provedor."""

    #: Teto de chaves por LOTE — o controle de custo mais importante.
    max_keys_per_batch: int = Field(25, ge=1, le=500)
    concurrency: int = Field(4, ge=1, le=32)
    timeout_s: float = Field(10.0, gt=0, le=60)
    #: Cota local, respeitada ANTES da requisição. N workers com a mesma chave:
    #: divida por N (o bucket é por processo); entre processos quem segura é o
    #: breaker por fonte, no Redis.
    requests_per_minute: int = Field(60, ge=1, le=100_000)
    requests_per_day: Optional[int] = Field(None, ge=1, le=10_000_000)


def is_public_ip(value: str) -> bool:
    """Só IP público sai para um provedor. Inválido também não sai.

    A regra é a de ``core.network_guard``: CGNAT (100.64.0.0/10), IPv4 embutido em
    IPv6 e túneis também são rede do cliente."""
    return is_public_address(str(value).strip())


def error_reason(exc: BaseException) -> str:
    """Classifica a exceção numa causa de cardinalidade FECHADA.

    String livre virando label de métrica é explosão de cardinalidade no OTLP, que
    não tem TTL — o mesmo raciocínio de ``SAVING_REASONS``.
    """
    if isinstance(exc, TableError):
        return exc.reason
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "timeout"
    if isinstance(exc, PermissionError) or "auth" in name or "forbidden" in name:
        return "auth"
    if "ratelimit" in name or "toomany" in name or "quota" in name:
        return "rate_limit"
    # Tipo EXATO: ``KeyError``/``IndexError`` também são ``LookupError``, e ali o
    # problema é a resposta, não o cadastro.
    if type(exc) in (LookupError, FileNotFoundError):
        return "config"
    if any(t in name for t in ("json", "decode", "parse", "value", "database")):
        return "parse"
    if isinstance(exc, (aiohttp.ClientError, OSError)) or any(
        t in name for t in ("http", "connect", "network")
    ):
        return "http"
    return "unknown"


async def resolve_api_key(ctx: EnrichContext) -> Optional[str]:
    """Credencial do cofre, 1×/lote. A referência vem SÓ do servidor
    (``ctx.secret_ref``, da ``EnrichmentSource`` escopada à org) — nunca da
    config, que um admin de org escreve."""
    ref = ctx.secret_ref
    if not ref:
        return None
    from ...core import secrets as secrets_mod

    backend = secrets_mod.get_default_backend()
    return await asyncio.to_thread(backend.decrypt, ref)


Fetch = Callable[[aiohttp.ClientSession, str], Awaitable[Optional[Mapping[str, Any]]]]


async def resolve_bulk(
    *,
    name: str,
    keys: Sequence[str],
    cfg: RemoteBatchConfig,
    quota_identity: str,
    headers: Mapping[str, str],
    fetch: Fetch,
    only_public_ips: bool = False,
    on_result: Optional[Callable[[str, Any], None]] = None,
) -> BulkResult:
    """Resolve ``keys`` com cota, teto por lote, concorrência limitada e a
    semântica de 429 descrita no módulo. ``fetch(session, key)`` devolve a linha
    (HIT), ``None`` (MISS) ou levanta. Exceção numa chave deixa só ela sem
    resposta (``failed``); em todas, sobe."""
    out = BulkResult()
    wanted = list(keys)
    if only_public_ips:
        skipped_private = [k for k in wanted if not is_public_ip(k)]
        if skipped_private:
            logger.debug(
                "%s: %d chave(s) não-públicas não consultadas (privado/loopback/inválido)",
                name, len(skipped_private),
            )
            out.not_applicable.update(skipped_private)
            if on_result is not None:
                for key in skipped_private:
                    on_result(key, NOT_APPLICABLE)
            wanted = [k for k in wanted if k not in out.not_applicable]
    selected = wanted[: cfg.max_keys_per_batch]
    if len(wanted) > len(selected):
        logger.info(
            "%s: lote com %d chaves distintas, resolvendo %d (max_keys_per_batch). "
            "As demais seguem sem enriquecimento.",
            name, len(wanted), len(selected),
            extra={"event": f"enrich.{name}.capped", "dropped": len(wanted) - len(selected)},
        )
        out.failed.update(dict.fromkeys(wanted[cfg.max_keys_per_batch:], "capped"))
    if not selected:
        return out

    quota = buckets_for(
        hashlib.sha256(f"{name}:{quota_identity}".encode("utf-8")).hexdigest()[:16],
        requests_per_minute=cfg.requests_per_minute,
        requests_per_day=cfg.requests_per_day,
    )
    blocked = quota.minute.blocked_remaining()
    if blocked > 0:
        raise RemoteQuotaExceeded(
            f"{name}: Retry-After do provedor ainda vigente por {blocked:.0f}s",
            retry_after_s=blocked,
        )
    within_quota: List[str] = []
    for k in selected:
        if quota.try_acquire():
            within_quota.append(k)
        else:
            out.failed[k] = "quota"
    deferred = len(selected) - len(within_quota)
    if deferred:
        logger.info(
            "%s: %d de %d chaves além da cota local (%d/min, %s/dia) — ficam para o "
            "próximo ciclo, sem consulta.",
            name, deferred, len(selected), cfg.requests_per_minute, cfg.requests_per_day,
            extra={"event": f"enrich.{name}.quota_deferred", "deferred": deferred},
        )
    if not within_quota:
        return out

    sem = asyncio.Semaphore(cfg.concurrency)
    timeout = aiohttp.ClientTimeout(total=cfg.timeout_s)
    errors: Dict[str, Exception] = {}
    rejected: List[ProviderUnauthorized] = []

    async with aiohttp.ClientSession(timeout=timeout, headers=dict(headers)) as session:

        async def one(key: str) -> None:
            async with sem:
                try:
                    # Credencial recusada ou 429 numa chave anterior deste MESMO
                    # lote: as seguintes nem saem.
                    if rejected:
                        raise rejected[0]
                    remaining = quota.minute.blocked_remaining()
                    if remaining > 0:
                        raise RemoteQuotaExceeded(
                            f"{name}: Retry-After vigente por {remaining:.0f}s",
                            retry_after_s=remaining,
                        )
                    out[key] = await fetch(session, key)
                    if on_result is not None:
                        on_result(key, out[key])
                    return
                except RemoteQuotaExceeded as exc:
                    quota.block_for(exc.retry_after_s)
                    errors[key] = exc
                except ProviderUnauthorized as exc:
                    rejected.append(exc)
                    errors[key] = exc
                except Exception as exc:  # noqa: BLE001 — só ESTA chave fica sem resposta
                    logger.debug(
                        "%s: falha em uma chave: %s", name, type(exc).__name__, exc_info=True
                    )
                    errors[key] = exc

        await asyncio.gather(*(one(k) for k in within_quota))

    out.failed.update({k: error_reason(exc) for k, exc in errors.items()})
    if rejected:
        # Credencial errada é erro do lote inteiro, não de uma chave: subir é o
        # que leva o 401 ao log de atividade em vez de "miss de 100%".
        raise rejected[0]
    if errors:
        quota_hit = next((e for e in errors.values() if isinstance(e, RemoteQuotaExceeded)), None)
        logger.warning(
            "%s: %d de %d chaves sem resposta no lote%s.",
            name, len(errors), len(within_quota),
            " (cota esgotada, 429: restrinja o `when` da regra ou suba a cota da chave)"
            if quota_hit is not None else "",
            extra={"event": f"enrich.{name}.{'quota' if quota_hit is not None else 'failed'}"},
        )
        if not out:
            # O 429 primeiro: é ele que carrega o Retry-After para o breaker.
            raise quota_hit or next(iter(errors.values()))
    return out


async def read_json(resp: aiohttp.ClientResponse, *, name: str) -> Any:
    """Status → semântica comum. 404 = ``None`` (desconhecido). Devolve o JSON."""
    from .ratelimit import parse_retry_after

    if resp.status == 404:
        return None
    if resp.status == 429:
        raise RemoteQuotaExceeded(
            f"{name}: 429 (cota esgotada)", retry_after_s=parse_retry_after(resp.headers.get("Retry-After")),
        )
    if resp.status in (401, 403):
        raise ProviderUnauthorized(f"{name} recusou a credencial (HTTP {resp.status})")
    resp.raise_for_status()
    return await resp.json(content_type=None)
