"""Cache de duas camadas do enriquecimento REMOTO (ADR-LOCAL-0002, Fase 3).

Só o seam remoto usa cache. O local não precisa: a tabela está inteira em memória,
então "não achei" já é um ``dict.get`` — pôr cache ali seria acrescentar uma camada
na frente de uma consulta que custa nanossegundos.

**L1** — LRU+TTL em processo. Absorve a repetição dentro do ciclo (o mesmo host
aparece em dezenas de eventos) sem tocar a rede.
**L2** — Redis COMPARTILHADO entre workers. É o que faz o segundo worker não repagar
a chamada que o primeiro já fez.

Três decisões que não são detalhe:

1. **Instância dedicada, e fail-closed por default.** Sem ``ENRICH_REDIS_URL``
   explícita, o L2 **não liga** — e sem L2 o enriquecimento remoto também não. O
   caminho fácil (cair no ``REDIS_URL`` principal) é o errado: aquela instância roda
   ``--maxmemory 512mb --maxmemory-policy volatile-lru`` (``docker-compose.yml:210``)
   e a política é GLOBAL por instância, então chave de cache com TTL disputaria
   memória com o dedupe — cuja evicção é silenciosa e reaparece como reentrega no
   SIEM, sem erro, sem log, sem alerta. DB lógico não isola memória. Já custou um
   incidente (310k chaves evicted); um default inseguro documentado continua sendo
   um default inseguro.

2. **Três estados, não dois.** ``HIT`` (valor), ``MISS`` (o provedor respondeu
   "não conheço" — cacheável com TTL curto) e ``UNKNOWN`` (não resolvemos: cota,
   timeout, erro). Colapsar MISS e UNKNOWN faria uma cota estourada virar "indicador
   limpo" no cache pelas próximas 6 horas — falso negativo de segurança que se
   propaga. Era o bug do ``services/threat_intel`` legado, removido em W4.3.

3. **Single-flight por CHAVE, nunca por lote.** Travar em ``sha1(chaves_do_lote)``
   não previne stampede nenhum: basta um evento diferir e o hash muda, e os dois
   lotes batem na origem para as ~199 chaves em comum. A trava tem dono e só ele a
   solta: apagar a alheia reabre a estampida que ela existe para impedir.
4. **L2 fora do ar não custa um timeout por lote.** O cliente tem prazo curto e, na
   primeira falha de conexão, o L2 sai de cena por alguns segundos.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from enum import Enum
from typing import Any, Dict, Mapping, Optional, Sequence, Set, Tuple
from uuid import uuid4

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)

__all__ = [
    "CacheState",
    "EnrichCache",
    "L1Cache",
    "cache_key",
    "value_version",
]


class CacheState(str, Enum):
    """Estado de uma entrada. Ver decisão (2) no docstring do módulo."""

    HIT = "hit"
    #: Provedor respondeu e não conhece o indicador. Cacheável (TTL curto).
    MISS = "miss"
    #: Não conseguimos resolver. **Nunca cacheado.**
    UNKNOWN = "unknown"


def cache_key(org_id: int, enricher: str, version: str, key: str) -> str:
    """Chave canônica. ``organization_id`` é OBRIGATÓRIO e vem primeiro.

    Não há afinidade por tenant no data-plane (``queues.py`` particiona por
    ``sha1(destination_id)``) e ``worker_max_tasks_per_child=500`` faz o mesmo fork
    atender centenas de orgs. Chave sem org serve o resultado do CMDB da Org A para
    a Org B no ciclo seguinte, dentro do mesmo processo — a classe exata dos 11 gaps
    cross-org já fechados no projeto.

    A chave do indicador é hasheada: um valor cru (URL, hostname) pode conter
    espaço, ``:`` e caracteres que quebram o namespace, e o dado do cliente não
    precisa ficar legível no Redis.
    """
    digest = hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:24]
    return f"enr:{org_id}:{enricher}:{version}:{digest}"


#: Formato do valor gravado. Suba ao mudar os campos que um enricher devolve:
#: entrada no formato antigo deixa de ser lida em vez de chegar torta ao evento.
VALUE_FORMAT = 2


def value_version(source: str, policy: str) -> str:
    """Segmento de versão de :func:`cache_key`: formato, fonte e política publicada.

    Sem a fonte, duas fontes do mesmo enricher (duas contas, dois ``key_kind``)
    liam o resultado uma da outra, e editar a fonte só valia quando o TTL vencesse."""
    digest = hashlib.sha1(f"{source}|{policy}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"{VALUE_FORMAT}-{digest}"


class L1Cache:
    """LRU com TTL, em processo. Não é thread-safe por design.

    O worker Celery é prefork e cada task roda num único thread por processo, então
    lock aqui seria custo puro. Se o modelo de execução mudar (gevent/solo), isto
    precisa ser revisto — está escrito para ser encontrado.
    """

    __slots__ = ("_max", "_data", "hits", "misses")

    def __init__(self, max_entries: int = 10_000) -> None:
        self._max = max(int(max_entries), 1)
        #: chave → (expira_em_monotonic, estado, valor)
        self._data: "OrderedDict[str, Tuple[float, CacheState, Any]]" = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Tuple[CacheState, Any]:
        entry = self._data.get(key)
        if entry is None:
            self.misses += 1
            return CacheState.UNKNOWN, None
        expires_at, state, value = entry
        if expires_at <= time.monotonic():
            # Expirada: remove agora em vez de deixar ocupando espaço no LRU.
            self._data.pop(key, None)
            self.misses += 1
            return CacheState.UNKNOWN, None
        self._data.move_to_end(key)
        self.hits += 1
        return state, value

    def put(self, key: str, state: CacheState, value: Any, ttl_s: float) -> None:
        if state is CacheState.UNKNOWN or ttl_s <= 0:
            # UNKNOWN nunca entra: é ausência de resposta, não resposta.
            return
        self._data[key] = (time.monotonic() + ttl_s, state, value)
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)


#: Falha de transporte: o L2 não está respondendo, e insistir custa um timeout.
_UNREACHABLE = (RedisConnectionError, RedisTimeoutError, OSError, asyncio.TimeoutError)
#: Quanto tempo o L2 fica de lado depois de uma falha de transporte.
_L2_RETRY_S = 5.0
#: Teto do eco de um valor do L2 no L1: o TTL que resta no L2 não é conhecido.
_L1_ECHO_TTL_S = 60.0

#: Solta só as travas deste dono. Sem comparar, um worker lento que passou do TTL
#: apagaria a trava de quem assumiu a chave depois dele.
_RELEASE_LUA = """
local n = 0
for _, k in ipairs(KEYS) do
  if redis.call('get', k) == ARGV[1] then n = n + redis.call('del', k) end
end
return n
"""


class EnrichCache:
    """L1 + L2 com single-flight por chave.

    O cliente Redis é injetado (não criado aqui) e pertence ao laço de eventos em
    que nasceu: quem guarda este objeto entre lotes é ``shared.SharedState``, um por
    laço.
    """

    #: Marcador de MISS no L2. Precisa ser distinguível de um valor real e de
    #: ausência de chave — daí a sentinela explícita em vez de string vazia.
    _MISS_SENTINEL = "\x00miss"

    def __init__(
        self,
        redis: Any,
        *,
        l1: Optional[L1Cache] = None,
        singleflight_wait_ms: int = 300,
        lock_ttl_ms: int = 5_000,
    ) -> None:
        self._redis = redis
        self.l1 = l1 or L1Cache()
        self._wait_ms = max(int(singleflight_wait_ms), 0)
        self._lock_ttl_ms = max(int(lock_ttl_ms), 100)
        self._owner = uuid4().hex
        self._down_until = 0.0

    @property
    def l2(self) -> Any:
        """Cliente do L2, ou ``None`` enquanto ele está de lado por falha."""
        if self._redis is None or time.monotonic() < self._down_until:
            return None
        return self._redis

    @property
    def peer_wait_s(self) -> float:
        return self._wait_ms / 1000.0

    def _failed(self, op: str, exc: Exception) -> None:
        """Conta a falha e, se foi de transporte, tira o L2 de cena por um tempo."""
        _count_l2_error(op)
        if isinstance(exc, _UNREACHABLE):
            self._down_until = time.monotonic() + _L2_RETRY_S
            logger.warning(
                "enrich: Redis de enriquecimento não responde (%s) — seguindo sem ele "
                "por %.0f s: cada worker volta a consultar o provedor por conta própria",
                type(exc).__name__, _L2_RETRY_S,
                extra={"event": "enrich.l2_unreachable"},
            )
        else:
            logger.debug("enrich cache: %s falhou", op, exc_info=True)

    def _decode(self, blob: Any) -> Tuple[CacheState, Any]:
        if blob is None:
            return CacheState.UNKNOWN, None
        if blob == self._MISS_SENTINEL:
            return CacheState.MISS, None
        try:
            return CacheState.HIT, json.loads(blob)
        except Exception:  # noqa: BLE001 — entrada corrompida = tratar como ausente
            return CacheState.UNKNOWN, None

    # ── leitura ─────────────────────────────────────────────────────────────
    async def get_many(
        self, keys: Sequence[str]
    ) -> Tuple[Dict[str, Any], Dict[str, CacheState], list]:
        """``(valores, estados, faltantes)``.

        ``faltantes`` são as chaves que precisam ir à origem — L1 e L2 não sabem
        responder. MISS cacheado NÃO entra em faltantes: já sabemos que o provedor
        não conhece o indicador, e reperguntar queima cota por nada.
        """
        values: Dict[str, Any] = {}
        states: Dict[str, CacheState] = {}
        pending: list = []

        def _take(k: str, state: CacheState, value: Any) -> None:
            states[k] = state
            if state is CacheState.HIT:
                values[k] = value

        for k in keys:
            state, value = self.l1.get(k)
            if state is CacheState.UNKNOWN:
                pending.append(k)
            else:
                _take(k, state, value)

        redis = self.l2
        if not pending or redis is None:
            return values, states, pending
        try:
            raw = await redis.mget(pending)
        except Exception as exc:  # noqa: BLE001 — L2 fora do ar degrada para a origem
            self._failed("read", exc)
            return values, states, pending

        still_missing = []
        for k, blob in zip(pending, raw or []):
            state, value = self._decode(blob)
            if state is CacheState.UNKNOWN:
                still_missing.append(k)
                continue
            _take(k, state, value)
            self.l1.put(k, state, value, _L1_ECHO_TTL_S)
        return values, states, still_missing

    # ── escrita ─────────────────────────────────────────────────────────────
    def put_local(
        self, key: str, value: Optional[Mapping[str, Any]], *, ttl_s: int, negative_ttl_s: int
    ) -> None:
        if value is None:
            self.l1.put(key, CacheState.MISS, None, negative_ttl_s)
        else:
            self.l1.put(key, CacheState.HIT, value, ttl_s)

    async def put_many(
        self,
        resolved: Mapping[str, Optional[Mapping[str, Any]]],
        *,
        ttl_s: int,
        negative_ttl_s: int,
    ) -> None:
        """Grava HIT e MISS. Chave AUSENTE do mapa é UNKNOWN e não é gravada.

        Essa assimetria é o ponto: ``resolve`` omite a chave quando não conseguiu
        resolver (cota estourada, timeout). Gravar isso como MISS transformaria uma
        indisponibilidade momentânea em "indicador limpo" pelas próximas horas.
        """
        for key, value in resolved.items():
            self.put_local(key, value, ttl_s=ttl_s, negative_ttl_s=negative_ttl_s)

        redis = self.l2
        if redis is None or not resolved:
            return
        try:
            pipe = redis.pipeline()
            for key, value in resolved.items():
                if value is None:
                    pipe.set(key, self._MISS_SENTINEL, ex=max(int(negative_ttl_s), 1))
                else:
                    pipe.set(key, json.dumps(value, separators=(",", ":")), ex=max(int(ttl_s), 1))
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — cache é best-effort
            self._failed("write", exc)

    # ── single-flight ───────────────────────────────────────────────────────
    async def claim(
        self, keys: Sequence[str]
    ) -> Tuple[Set[str], Dict[str, Tuple[CacheState, Any]]]:
        """``(minhas, já respondidas)``; o que sobra está com outro worker.

        Trava POR CHAVE — travar por lote não previne stampede algum. Relê o valor na
        mesma ida: quem o gravou entre a nossa leitura e a trava já pagou a consulta.
        Sem L2, todas são minhas: perder o enriquecimento é pior que uma chamada
        duplicada."""
        redis = self.l2
        if redis is None or not keys:
            return set(keys), {}
        try:
            pipe = redis.pipeline()
            for key in keys:
                pipe.set(f"{key}:lock", self._owner, nx=True, px=self._lock_ttl_ms)
                pipe.get(key)
            raw = await pipe.execute()
        except Exception as exc:  # noqa: BLE001 — sem trava, resolve mesmo assim
            self._failed("lock", exc)
            return set(keys), {}
        mine: Set[str] = set()
        answered: Dict[str, Tuple[CacheState, Any]] = {}
        for key, got, blob in zip(keys, raw[::2], raw[1::2]):
            state, value = self._decode(blob)
            if state is not CacheState.UNKNOWN:
                answered[key] = (state, value)
                self.l1.put(key, state, value, _L1_ECHO_TTL_S)
            elif got:
                mine.add(key)
        return mine, answered

    async def release(self, keys: Sequence[str]) -> None:
        """Solta as travas que ainda são deste worker. As alheias ficam."""
        redis = self.l2
        if redis is None or not keys:
            return
        try:
            await redis.eval(_RELEASE_LUA, len(keys), *(f"{k}:lock" for k in keys), self._owner)
        except Exception as exc:  # noqa: BLE001 — o TTL da trava cobre
            self._failed("lock", exc)

    async def poll_peers(
        self, keys: Sequence[str]
    ) -> Tuple[Dict[str, Tuple[CacheState, Any]], Set[str]]:
        """``(respondidas, abandonadas)`` entre as chaves que outro worker travou.

        Abandonada: a trava sumiu e não há valor. O dono falhou ou caiu, e esperar
        mais não traz nada."""
        redis = self.l2
        if redis is None:
            return {}, set(keys)
        try:
            raw = await redis.mget([*keys, *(f"{k}:lock" for k in keys)])
        except Exception as exc:  # noqa: BLE001
            self._failed("read", exc)
            return {}, set(keys)
        blobs, locks = raw[: len(keys)], raw[len(keys):]
        answered: Dict[str, Tuple[CacheState, Any]] = {}
        gone: Set[str] = set()
        for key, blob, lock in zip(keys, blobs, locks):
            state, value = self._decode(blob)
            if state is not CacheState.UNKNOWN:
                answered[key] = (state, value)
                self.l1.put(key, state, value, _L1_ECHO_TTL_S)
            elif lock is None:
                gone.add(key)
        return answered, gone

    async def aclose(self) -> None:
        close = getattr(self._redis, "aclose", None)
        if close is None:
            return
        try:
            await close()
        except Exception:  # noqa: BLE001 — melhor esforço, nunca fatal
            logger.debug("enrich cache: falha ao fechar o cliente do L2", exc_info=True)


def _count_l2_error(op: str) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_L2_ERRORS.labels(op=op).inc()
    except Exception:  # noqa: BLE001 — métrica nunca quebra a coleta
        logger.debug("enrich: falha ao emitir ENRICH_L2_ERRORS", exc_info=True)


def build_redis_client(url: Optional[str]) -> Optional[Any]:
    """Cliente do L2 a partir de uma URL EXPLÍCITA, ou ``None``.

    **Nunca** usa ``core.redis_client.get_redis()``: aquele helper cai num
    ``_InMemoryRedisFallback`` em silêncio (``redis_client.py:162-168``), e um cache
    "compartilhado" que na verdade é por-processo daria hit rate plausível e
    economia de cota nenhuma — falha invisível, que é o pior tipo aqui.
    """
    if not url:
        return None
    try:
        import redis.asyncio as redis_async
        from redis.asyncio.retry import Retry
        from redis.backoff import NoBackoff

        from ...core.config import settings

        # Sem retentativa interna: a padrão da biblioteca soma segundos de espera a
        # um lote que tem 300 ms. Quem decide tentar de novo é o lote seguinte.
        timeout = max(float(settings.ENRICH_REDIS_TIMEOUT_S), 0.01)
        return redis_async.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            retry=Retry(NoBackoff(), 0),
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "enrich: não foi possível criar o cliente do Redis de enriquecimento — "
            "o enriquecimento REMOTO fica desligado neste ciclo",
            extra={"event": "enrich.l2_unavailable"},
            exc_info=True,
        )
        return None
