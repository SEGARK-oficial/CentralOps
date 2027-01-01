"""Runtime do enriquecimento — tudo que toca o mundo (ADR-LOCAL-0002).

Contraparte de ``applier``: aqui mora carga de tabela, resolução em bulk, cache,
orçamento, guards de runtime e métricas. Nada disto roda por evento.

**Tabela inteira em memória.** O aplicador consulta um ``dict``, então "não achei" não
é uma ida ao Redis. No ``processor`` as tabelas vivem entre lotes (:mod:`.tables`), num
LRU por BYTES do processo; num ciclo isolado, vivem com ele.

**O ciclo é mono-tenant** (:func:`assert_mono_tenant`): a tabela, a credencial e a chave
de cache são de UMA organização por vez. A invariante é verificada, não assumida.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, replace
from typing import (
    Any,
    Awaitable,
    Container,
    Dict,
    Iterable,
    List,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Tuple,
)

from sqlalchemy import case

from .. import config_snapshot
from ..normalize.dotpath import compile_source  # noqa: F401  (reexport p/ testes)
from .applier import ApplyStats, apply, evaluate_when, extract_key
from .cache import (
    CacheState,
    EnrichCache,
    L1Cache,
    build_redis_client,
    cache_key,
    value_version,
)
from .contract import NOT_APPLICABLE, EnrichContext, EnricherRegistration, LookupTable
from .dsl import CompiledEnrichRule, CompiledPolicy, compile_policy
from .errors import error_reason, error_text
from .radix import embedded_ipv4
from .remote import is_public_ip
from .shared import SharedState
from .sizing import measure_table_bytes
from .tables import Served, TableRequest
from . import registry

logger = logging.getLogger(__name__)

#: Espera pela carga de uma tabela. A que vem do banco ou do disco é curta e vale
#: esperar; a de um feed depende de servidor alheio, e segurar o lote por ela atrasa as
#: outras organizações do processo.
_LOCAL_LOAD_WAIT_S = 5.0
_FEED_LOAD_WAIT_S = 1.0
#: Primeira pausa depois de uma carga que falhou; dobra a cada nova falha.
_LOCAL_RETRY_S = 5.0
_FEED_RETRY_S = 30.0
#: Piso da validade de um feed: ``ttl_s: 0`` numa regra o baixaria a cada lote.
_MIN_FEED_TTL_S = 60.0
#: De quanto em quanto uma tabela que só continua em uso volta ao log de atividade:
#: sem isso, a tela não distingue "carregada ontem e em uso" de "parou".
_TABLE_NEWS_EVERY_S = 3600.0

__all__ = [
    "BulkResolution",
    "ChainResolution",
    "DictLookupTable",
    "EnrichRuntime",
    "FailedResolution",
    "TableResolution",
    "assert_mono_tenant",
    "estimate_bytes",
    "load_policy_for_org",
    "measure_table_bytes",
    "note_unenriched",
    "SKIP_REASONS",
]


class MonoTenantViolation(RuntimeError):
    """Um ciclo tocou mais de uma organização.

    Não é defensivo por precaução: TODA a conta de memória do enriquecimento local
    depende de a tabela residente ser a de UMA org. Se esta exceção aparecer, o
    modelo caiu e o enriquecimento local precisa ser desligado até o redesenho —
    falhar aqui é preferível a servir a tabela da Org A para a Org B.
    """


def assert_mono_tenant(seen_org_id: Optional[int], ctx_org_id: int) -> None:
    """Mecaniza a invariante de ``pipeline.py:885``."""
    if seen_org_id is not None and seen_org_id != ctx_org_id:
        raise MonoTenantViolation(
            f"ciclo tocou org {ctx_org_id} depois de org {seen_org_id}. "
            "O enriquecimento local pressupõe ciclo mono-tenant (pipeline.py:885); "
            "sem isso a tabela residente e a chave de cache vazam entre tenants."
        )


def estimate_bytes(entries: Mapping[str, Any]) -> int:
    """:func:`measure_table_bytes` de uma tabela de chave exata."""
    return measure_table_bytes(entries)


class DictLookupTable:
    """:class:`~.contract.LookupTable` sobre um dict simples. Pura por construção."""

    __slots__ = ("_rows", "_bytes")

    def __init__(self, rows: Mapping[str, Any], *, approx_bytes: Optional[int] = None) -> None:
        self._rows = dict(rows)
        self._bytes = estimate_bytes(self._rows) if approx_bytes is None else int(approx_bytes)

    def lookup(self, key: str) -> Optional[Mapping[str, Any]]:
        return self._rows.get(key)

    @property
    def entry_count(self) -> int:
        return len(self._rows)

    @property
    def approx_bytes(self) -> int:
        return self._bytes


class ExpiringLookupTable(DictLookupTable):
    """Tabela de indicadores que honra ``valid_until`` NO HIT (W4.5).

    A carga já descarta o vencido; mas a tabela vive no cache por horas, e um
    indicador com ``valid_until`` daqui a 20 minutos continuaria sendo HIT até a
    próxima carga. Aqui o vencimento é checado no lookup, contra um epoch
    pré-parseado (comparação de float, nada de ``fromisoformat`` por evento), e
    contado em ``collector_enrich_indicators_skipped_total{reason="expired_at_lookup"}``.

    ``load_stats`` carrega o que a carga descartou, por motivo; o runtime emite
    isso na métrica e no log de atividade UMA vez por carga.
    """

    __slots__ = ("_expires", "_enricher", "load_stats")

    def __init__(
        self,
        rows: Mapping[str, Any],
        *,
        enricher: str,
        load_stats: Optional[Mapping[str, int]] = None,
    ) -> None:
        super().__init__(rows)
        from .stix import valid_until_epoch

        self._enricher = enricher
        self.load_stats: Dict[str, int] = dict(load_stats or {})
        expires: Dict[str, float] = {}
        for key, row in self._rows.items():
            if isinstance(row, Mapping):
                ep = valid_until_epoch(row.get("valid_until"))
                if ep is not None:
                    expires[key] = ep
        self._expires = expires
        # O índice de validade: um float e uma posição de dict por linha com prazo.
        self._bytes += 80 * len(expires)

    def lookup(self, key: str) -> Optional[Mapping[str, Any]]:
        row = self._rows.get(key)
        if row is None:
            return None
        exp = self._expires.get(key)
        if exp is not None and exp < time.time():
            _count_skipped(self._enricher, "expired_at_lookup")
            return None
        return row


def _count_skipped(enricher: str, reason: str, n: int = 1) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_INDICATORS_SKIPPED.labels(enricher=enricher, reason=reason).inc(n)
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao contar indicador descartado", exc_info=True)


def _load_stats_of(table: Any) -> Dict[str, int]:
    stats = getattr(table, "load_stats", None)
    if not isinstance(stats, Mapping):
        return {}
    return {str(k): int(v) for k, v in stats.items() if isinstance(v, int) and v > 0}


class TableResolution:
    """:class:`~.contract.Resolution` do seam LOCAL — lê tabelas residentes."""

    __slots__ = ("_tables", "_failed_rules")

    def __init__(
        self, tables: Mapping[str, LookupTable], *, failed_rules: Iterable[str] = ()
    ) -> None:
        #: rule_id → tabela. Só as regras locais estão aqui.
        self._tables = tables
        #: Regras locais cuja tabela não está disponível neste ciclo.
        self._failed_rules = frozenset(failed_rules)

    def failed(self, rule_id: str, key: str) -> bool:
        return rule_id in self._failed_rules

    def get(self, rule_id: str, key: str) -> Tuple[bool, Optional[Mapping[str, Any]]]:
        table = self._tables.get(rule_id)
        if table is None:
            return False, None  # regra remota vista pelo seam local — não é miss
        value = table.lookup(key)
        if value is None:
            # Equipamento de pilha dupla registra o IPv4 como IPv6. Só depois da forma
            # literal: uma linha escrita assim na tabela é escolha de quem a escreveu.
            ipv4 = embedded_ipv4(key)
            if ipv4 is not None:
                value = table.lookup(ipv4)
        return True, value


class BulkResolution:
    """:class:`~.contract.Resolution` do seam REMOTO — lê um mapa já resolvido."""

    __slots__ = ("_rows", "_failed")

    def __init__(
        self,
        rows: Mapping[Tuple[str, str], Optional[Mapping[str, Any]]],
        *,
        failed: Container[Tuple[str, str]] = (),
    ) -> None:
        #: (rule_id, key) → valor. A ausência da CHAVE significa "não resolvida
        #: neste lote" (prazo, erro) e é distinta de valor None, que é miss
        #: confirmado.
        self._rows = rows
        #: (rule_id, key) que a regra pediu e ninguém respondeu: é o que degrada o
        #: evento. Chave ausente daqui e de ``rows`` só não se aplica.
        self._failed = failed

    def failed(self, rule_id: str, key: str) -> bool:
        return (rule_id, key) in self._failed

    def get(self, rule_id: str, key: str) -> Tuple[bool, Optional[Mapping[str, Any]]]:
        probe = (rule_id, key)
        if probe not in self._rows:
            return False, None
        return True, self._rows[probe]


class ChainResolution:
    """Tenta várias resoluções em ordem; a primeira que responde vence."""

    __slots__ = ("_chain",)

    def __init__(self, *resolutions: Any) -> None:
        self._chain = resolutions

    def get(self, rule_id: str, key: str) -> Tuple[bool, Optional[Mapping[str, Any]]]:
        for res in self._chain:
            answered, value = res.get(rule_id, key)
            if answered:
                return True, value
        return False, None

    def failed(self, rule_id: str, key: str) -> bool:
        return any(
            res.failed(rule_id, key) for res in self._chain if hasattr(res, "failed")
        )


class FailedResolution:
    """Ninguém respondeu: o estágio quebrou, e todo evento que a regra alcança diz isso."""

    def get(self, rule_id: str, key: str) -> Tuple[bool, Optional[Mapping[str, Any]]]:
        return False, None

    def failed(self, rule_id: str, key: str) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class _Source:
    """Uma ``EnrichmentSource`` já lida do banco. ``secret_ref`` é ciphertext."""

    id: str
    enricher: str
    config: Mapping[str, Any]
    secret_ref: Optional[str]


#: (estado, valor, razão). ``UNKNOWN`` sem razão = a chave não se aplica ao provedor.
_Answer = Tuple[CacheState, Optional[Mapping[str, Any]], Optional[str]]


class _Answers:
    """O que se sabe, até agora, das chaves pedidas pelas regras remotas de um lote."""

    def __init__(self) -> None:
        self._rows: Dict[Tuple[str, str], Optional[Mapping[str, Any]]] = {}
        self._failed: Dict[Tuple[str, str], str] = {}
        self._not_applicable: set = set()
        #: Regras que chegaram a esperar resposta. As outras pararam antes, e isso
        #: precisa aparecer no log de atividade com o motivo próprio.
        self.consulted: set = set()

    def take(
        self,
        rule: CompiledEnrichRule,
        key: str,
        state: CacheState,
        value: Optional[Mapping[str, Any]],
        reason: Optional[str] = None,
    ) -> None:
        slot = (rule.rule_id, key)
        if state is not CacheState.UNKNOWN:
            self._rows[slot] = value if state is CacheState.HIT else None
        elif reason is None:
            self._not_applicable.add(slot)
        else:
            self._failed[slot] = reason

    def fail(self, rule: CompiledEnrichRule, keys: Iterable[str], reason: str) -> int:
        """Marca as que ninguém respondeu. Devolve quantas eram."""
        missing = [
            slot
            for slot in ((rule.rule_id, k) for k in keys)
            if slot not in self._rows
            and slot not in self._failed
            and slot not in self._not_applicable
        ]
        self._failed.update(dict.fromkeys(missing, reason))
        return len(missing)

    def resolution(self) -> BulkResolution:
        return BulkResolution(self._rows, failed=self._failed)


#: De quanto em quanto uma consulta em andamento grava no L2 o que já chegou. Menor que
#: o prazo do lote: outro worker pode estar esperando por essas chaves.
_SAVE_EVERY_S = 0.05


class _RemoteCall:
    """Uma consulta ao provedor, que pode terminar depois do lote que a abriu.

    O lote espera até o prazo dele; a consulta vai até o dela
    (``ENRICH_REMOTE_LATE_TIMEOUT_S``) e deixa a resposta no cache. Sem isso, um
    provedor de 0,35 s por chave nunca enriquece nada com um prazo de 0,3 s: cada
    lote paga a cota e joga a resposta fora.

    Passar do prazo do LOTE não é falha do provedor. Falhar ou passar do prazo da
    CONSULTA é, e conta no disjuntor.
    """

    def __init__(
        self,
        runtime: "EnrichRuntime",
        reg: EnricherRegistration,
        rule: CompiledEnrichRule,
        ctx: EnrichContext,
        cache: EnrichCache,
        keys: Mapping[str, str],
        batch_deadline: float,
    ) -> None:
        self._runtime = runtime
        self._inflight = runtime._shared.inflight  # noqa: SLF001
        self._reg = reg
        self._rule = rule
        self._ctx = ctx
        self._cache = cache
        #: chave do indicador → chave do cache.
        self._keys = dict(keys)
        self._batch_deadline = batch_deadline
        self._ttl_s = rule.ttl_s if rule.ttl_s is not None else reg.caps.suggested_ttl_s
        self._negative_ttl_s = (
            rule.negative_ttl_s
            if rule.negative_ttl_s is not None
            else reg.caps.suggested_negative_ttl_s
        )
        self._started = time.monotonic()
        self._answers: Dict[str, "asyncio.Future[_Answer]"] = {}
        self._unsaved: Dict[str, Optional[Mapping[str, Any]]] = {}
        self._asking = False
        #: O provedor respondeu alguma chave: lento não é o mesmo que fora do ar.
        self._replied = False

    def register(self) -> Dict[str, "asyncio.Future[_Answer]"]:
        """Anuncia as chaves no processo: outro lote que as queira espera por esta."""
        loop = asyncio.get_running_loop()
        for key, ck in self._keys.items():
            self._answers[key] = self._inflight[ck] = loop.create_future()
        return dict(self._answers)

    async def run(self) -> None:
        try:
            mine, answered = await self._cache.claim(list(self._keys.values()))
            for key, ck in self._keys.items():
                if ck in answered:
                    self._settle(key, *answered[ck])
            own = [k for k, ck in self._keys.items() if ck in mine]
            others = [
                k for k, ck in self._keys.items() if ck not in mine and ck not in answered
            ]
            self._asking = bool(own)
            await asyncio.gather(self._ask(own), self._follow_peers(others))
        finally:
            for key, ck in self._keys.items():
                self._settle(key, CacheState.UNKNOWN, None, "aborted")
                self._inflight.pop(ck, None)
            await self._save()
            await self._cache.release(list(self._keys.values()))

    def _settle(
        self,
        key: str,
        state: CacheState,
        value: Optional[Mapping[str, Any]] = None,
        reason: Optional[str] = None,
    ) -> None:
        future = self._answers.get(key)
        if future is not None and not future.done():
            future.set_result((state, value, reason))

    def _publish(self, key: str, value: Any) -> None:
        """Uma resposta do provedor, na hora em que chega."""
        future = self._answers.get(key)
        if future is None or future.done():
            return
        if value is NOT_APPLICABLE:
            self._settle(key, CacheState.UNKNOWN)
            return
        self._replied = True
        self._unsaved[self._keys[key]] = value
        self._cache.put_local(
            self._keys[key], value, ttl_s=self._ttl_s, negative_ttl_s=self._negative_ttl_s
        )
        self._settle(key, CacheState.MISS if value is None else CacheState.HIT, value)

    async def _save(self) -> None:
        unsaved, self._unsaved = self._unsaved, {}
        if unsaved:
            await self._cache.put_many(
                unsaved, ttl_s=self._ttl_s, negative_ttl_s=self._negative_ttl_s
            )

    async def _follow_peers(self, keys: Sequence[str]) -> None:
        """Espera quem travou a chave primeiro, com uma leitura por volta para todas."""
        pending = {self._keys[k]: k for k in keys}
        patience = min(self._started + self._cache.peer_wait_s, self._batch_deadline)
        pause = 0.005
        while pending:
            # Com a própria consulta no ar, esperar o par não atrasa o lote.
            left = (self._batch_deadline if self._asking else patience) - time.monotonic()
            if left <= 0:
                break
            await asyncio.sleep(min(pause, left))
            pause = min(pause * 2, 0.04)
            answered, gone = await self._cache.poll_peers(list(pending))
            for ck, (state, value) in answered.items():
                self._settle(pending.pop(ck), state, value)
            for ck in gone:
                self._settle(pending.pop(ck), CacheState.UNKNOWN, None, "peer_failed")
        for key in pending.values():
            self._settle(key, CacheState.UNKNOWN, None, "peer_pending")

    async def _ask(self, keys: Sequence[str]) -> None:
        if not keys:
            return
        rt, rule, cache = self._runtime, self._rule, self._cache
        org_id = self._ctx.organization_id
        breaker_id = rt._breaker_id(self._ctx, rule)  # noqa: SLF001
        # ANTES de instanciar: um provedor em quarentena não paga nem a decifragem da
        # credencial. Compartilhado no L2, então o 2º worker também não bate.
        open_for = await rt._breaker_is_open(cache, breaker_id)  # noqa: SLF001
        if open_for is not None:
            _count_error(rule.enricher, "breaker_open")
            self._fail(keys, "breaker_open")
            self._asking = False
            await rt._note(  # noqa: SLF001
                self._ctx, rule, "breaker_open", keys=len(keys),
                detail=(
                    f"fonte em quarentena após falhas consecutivas; próxima tentativa "
                    f"em ~{open_for}s (circuit breaker)"
                ),
            )
            return

        from ...core.config import settings

        started = time.monotonic()
        error: Optional[Exception] = None
        resolved: Mapping[str, Optional[Mapping[str, Any]]] = {}
        try:
            instance = self._reg.factory(dict(self._ctx.config or {}))
            async with asyncio.timeout(float(settings.ENRICH_REMOTE_LATE_TIMEOUT_S)):
                resolved = await self._drive(
                    instance.resolve(keys, replace(self._ctx, on_result=self._publish))
                )
        except Exception as exc:  # noqa: BLE001 — provedor fora do ar é normal
            error = exc
        finally:
            self._asking = False
            _observe_resolve(rule.enricher, time.monotonic() - started)

        for key in keys:
            if key in resolved:
                self._publish(key, resolved[key])
        late = time.monotonic() > self._batch_deadline
        if error is not None:
            await self._failed(keys, error, breaker_id, started, late)
            return

        failed = getattr(resolved, "failed", {})
        skipped = getattr(resolved, "not_applicable", ())
        unanswered: "Counter[str]" = Counter()
        for key in keys:
            if self._answers[key].done():
                continue
            # Omitida pelo provedor é UNKNOWN, nunca miss: gravá-la como ``None``
            # fabricaria um veredito limpo com proveniência falsa.
            reason = None if key in skipped else failed.get(key, "unanswered")
            if reason is not None:
                unanswered[reason] += 1
            self._settle(key, CacheState.UNKNOWN, None, reason)
        for reason, n in unanswered.items():
            _count_error(rule.enricher, reason, n)
        entries = sum(1 for k in keys if k in resolved)
        if entries:
            # Só resposta de verdade fecha o disjuntor: lote inteiro adiado pela cota
            # local não diz nada sobre o provedor.
            await rt._breaker_success(cache, breaker_id, rule.enricher)  # noqa: SLF001
        if late:
            _count_late(rule.enricher, "ok")
        await _activity(
            org_id, "remote_batch", ok=bool(entries) or not unanswered,
            rule_id=rule.rule_id, enricher=rule.enricher, source=rule.source,
            # ``entries`` conta o que o provedor DE FATO respondeu, não o que foi
            # perguntado: 0 de 40 é sintoma de filtro errado, e precisa aparecer.
            keys=len(keys), entries=entries,
            reason=unanswered.most_common(1)[0][0] if unanswered and not entries else None,
            latency_ms=(time.monotonic() - started) * 1000.0,
            detail=_call_detail(unanswered, late),
        )

    async def _drive(self, coro: Awaitable[Any]) -> Any:
        """Espera o provedor, gravando no L2 o que já chegou: uma chave lenta não pode
        deixar as outras 24 só na memória deste worker."""
        task = asyncio.ensure_future(coro)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=_SAVE_EVERY_S)
                await self._save()
            return task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def _fail(self, keys: Iterable[str], reason: str) -> None:
        for key in keys:
            self._settle(key, CacheState.UNKNOWN, None, reason)

    async def _failed(
        self, keys: Sequence[str], exc: Exception, breaker_id: str, started: float, late: bool
    ) -> None:
        rule = self._rule
        reason = _error_reason(exc)
        _count_error(rule.enricher, reason)
        self._fail(keys, reason)
        if late:
            _count_late(rule.enricher, "timeout" if reason == "timeout" else "error")
        if reason == "timeout" and self._replied:
            # Não deu tempo de tudo, mas ele responde: pausá-lo jogaria fora as
            # respostas dos próximos lotes.
            await self._runtime._breaker_success(  # noqa: SLF001
                self._cache, breaker_id, rule.enricher
            )
        else:
            # Cota (429 com Retry-After) abre na primeira: o provedor mandou esperar e
            # insistir só antecipa o próximo 429. Erro comum conta para o limiar.
            retry_after = getattr(exc, "retry_after_s", None)
            await self._runtime._breaker_failure(  # noqa: SLF001
                self._cache, breaker_id, rule.enricher,
                open_now=retry_after is not None,
                min_cooldown_s=float(retry_after) if retry_after is not None else 0.0,
            )
        logger.warning(
            "enricher remoto %r falhou: %s", rule.enricher, error_text(exc),
            extra={"event": "enrich.remote_failed", "enricher": rule.enricher},
            exc_info=logger.isEnabledFor(logging.DEBUG),
        )
        # É AQUI que 401 de token errado e DNS quebrado ficam visíveis para quem
        # cadastrou a fonte. Sem isto, só no log do worker.
        await _activity(
            self._ctx.organization_id, "remote_batch", ok=False,
            rule_id=rule.rule_id, enricher=rule.enricher, source=rule.source,
            reason=reason, detail=error_text(exc), keys=len(keys),
            latency_ms=(time.monotonic() - started) * 1000.0,
        )


class EnrichRuntime:
    """Estado de UM ciclo de uma organização: fontes, orçamento e o que foi desligado.

    O que custa caro refazer fica em :class:`~.shared.SharedState`.
    """

    def __init__(
        self,
        *,
        max_table_bytes: int,
        lru_bytes: int,
        config: Optional[Any] = None,
        shared: Optional[SharedState] = None,
    ) -> None:
        #: O que sobrevive ao ciclo (L1, cliente do L2, consultas no ar). Sem quem o
        #: forneça, é só deste runtime e fecha em ``aclose``.
        self._shared = shared if shared is not None else SharedState(private=True)
        #: Snapshot de ``enrich.config_loader``, resolvido 1×/ciclo por quem
        #: constrói o runtime. ``None`` ⇒ todo parâmetro cai em ``settings``,
        #: que é o comportamento anterior a esta configuração viver no banco
        #: (e o que os testes que instanciam o runtime direto continuam vendo).
        self._config = config
        self._max_table_bytes = int(max_table_bytes)
        self._lru_bytes = int(lru_bytes)
        self._disabled_this_cycle: set = set()
        self._seen_org_id: Optional[int] = None
        #: nome da fonte → linha resolvida, 1×/ciclo. Zerado em
        #: ``begin_cycle``/``end_cycle`` — credencial nunca atravessa ciclo.
        self._sources_this_cycle: Dict[str, _Source] = {}
        #: regra → o que a última ``_load_one`` dela serviu. Só para ``load_tables``
        #: saber se há notícia a registrar.
        self._served: Dict[str, Served] = {}
        #: Tempo de parede que o estágio remoto já custou neste ciclo.
        self._remote_spent_s = 0.0

    @property
    def _cache(self) -> "OrderedDict[Any, Any]":
        """LRU de TABELAS residentes, do processo inteiro quando o estado é dele."""
        return self._shared.tables.entries

    @property
    def remote_batch_budget_s(self) -> float:
        """Orçamento do lote, do snapshot do ciclo ou de ``settings``.

        Exposto como propriedade porque quem chama ``resolve_remote`` é o
        pipeline, que não deve reabrir a config para descobrir um número que
        este objeto já tem.
        """
        if self._config is not None:
            return float(self._config.remote_batch_budget_s)
        from ...core.config import settings as _s

        return float(getattr(_s, "ENRICH_REMOTE_BATCH_BUDGET_S", 0.3) or 0.3)

    @property
    def cycle_budget_s(self) -> float:
        """Teto da SOMA do tempo remoto de um ciclo, sobre todos os lotes dele."""
        if self._config is not None:
            return float(self._config.cycle_budget_s)
        return float(_settings().ENRICH_CYCLE_BUDGET_S)

    # ── ciclo ────────────────────────────────────────────────────────────────
    def begin_cycle(self, organization_id: int) -> None:
        """Marca o início de um ciclo e valida a invariante mono-tenant."""
        assert_mono_tenant(self._seen_org_id, organization_id)
        self._seen_org_id = organization_id
        self._disabled_this_cycle = set()
        self._remote_spent_s = 0.0
        # Fontes configuradas são por ORG e por CICLO. Zerar aqui (e não só em
        # ``end_cycle``) garante que um ciclo novo nunca enxergue a credencial
        # resolvida do ciclo anterior, mesmo que ``end_cycle`` não tenha rodado
        # por causa de uma exceção no meio da coleta.
        self._sources_this_cycle = {}

    def end_cycle(self) -> None:
        self._seen_org_id = None
        self._disabled_this_cycle = set()
        self._sources_this_cycle = {}

    async def aclose(self) -> None:
        """Fecha o que é só deste runtime. O estado do processo, quem criou fecha."""
        if self._shared.private:
            await self._shared.aclose()

    # ── fontes configuradas (instâncias de enricher escopadas à org) ─────────
    def _resolve_source(
        self, organization_id: int, source_name: str
    ) -> Tuple[Mapping[str, Any], Optional[str]]:
        """``(config, secret_ref)`` da ``EnrichmentSource`` DESTA org.

        **O filtro por ``organization_id`` é a propriedade de segurança**, não uma
        conveniência de query. ``secret_ref`` é o próprio ciphertext e o cofre
        (``core.secrets``) não conhece organização: resolver a fonte por nome
        global entregaria a credencial do vizinho a quem escrevesse o nome certo.
        Aqui o nome só é procurado dentro da org do ciclo — e o ciclo é
        mono-tenant por invariante (``assert_mono_tenant``).

        Cacheado por ciclo e, no processor, pelo snapshot de configuração: a edição
        da fonte vale em até ``CONFIG_SNAPSHOT_TTL_SECONDS``, como a da política.
        """
        found = self._sources_this_cycle.get(source_name)
        if found is None:
            # Pelo snapshot do processor: sem ele, cada lote pagaria um SELECT por
            # fonte só para montar a chave do cache.
            found = config_snapshot.read(
                "enrichment_source",
                (organization_id, source_name),
                lambda: _load_source(organization_id, source_name),
            )
            self._sources_this_cycle[source_name] = found
        return found.config, found.secret_ref

    def _ctx_for_rule(
        self, ctx: EnrichContext, rule: CompiledEnrichRule
    ) -> EnrichContext:
        """Contexto da regra: tabela, config e credencial da fonte citada.

        A config e a credencial vêm da LINHA escopada à org, nunca do JSON da
        regra — ver ``models.EnrichmentSource``.
        """
        if not rule.source:
            return replace(ctx, table=rule.table)
        config, secret_ref = self._resolve_source(ctx.organization_id, rule.source)
        source = self._sources_this_cycle.get(rule.source)
        if source is not None and source.enricher != rule.enricher:
            # Mandar a credencial de um provedor para outro, ou ler a config de um
            # com o schema do outro, é pior do que não enriquecer.
            raise LookupError(
                f"a fonte {rule.source!r} é do enricher {source.enricher!r}, mas a "
                f"regra {rule.rule_id!r} usa {rule.enricher!r}"
            )
        return replace(ctx, table=rule.table, config=config, secret_ref=secret_ref)

    def _source_fingerprint(self, rule: CompiledEnrichRule, rule_ctx: EnrichContext) -> str:
        """Identidade estável da fonte: id da linha + hash da config.

        A credencial fica de fora: o ciphertext muda a cada gravação (o Fernet usa
        nonce), e trocar a chave de API não muda a resposta do provedor."""
        source = self._sources_this_cycle.get(rule.source or "")
        raw = json.dumps(dict(rule_ctx.config or {}), sort_keys=True, default=str)
        return f"{source.id if source is not None else rule.source or '-'}.{_digest(raw)}"

    # ── carga de tabela ──────────────────────────────────────────────────────
    async def load_tables(
        self, policy: CompiledPolicy, ctx: EnrichContext
    ) -> Dict[str, LookupTable]:
        """Tabelas das regras LOCAIS, 1×/ciclo, fora do laço de eventos.

        Falha de carga NUNCA propaga: a regra não entra no mapa, e o aplicador marca o
        evento como degradado (``failed_rules``), não como miss. Um feed de threat
        intel fora do ar não pode parar a coleta.
        """
        rules = list(policy.local_rules())
        loaded = await asyncio.gather(*(self._table_for(rule, ctx) for rule in rules))
        return {
            rule.rule_id: table for rule, table in zip(rules, loaded) if table is not None
        }

    async def _table_for(
        self, rule: CompiledEnrichRule, ctx: EnrichContext
    ) -> Optional[LookupTable]:
        reg = registry.get(rule.enricher)
        if reg is None:
            logger.warning(
                "enricher %r da regra %r não está registrado — regra ignorada",
                rule.enricher, rule.rule_id,
                extra={"event": "enrich.unknown_enricher", "enricher": rule.enricher},
            )
            return None
        started = time.monotonic()
        table: Optional[LookupTable] = None
        error: Optional[Exception] = None
        self._served.pop(rule.rule_id, None)
        try:
            table = await self._load_one(reg, rule, ctx)
        except Exception as exc:  # noqa: BLE001 — carga é best-effort
            error = exc
        served = self._served.pop(rule.rule_id, None)
        load_s = served.load_s if served is not None else time.monotonic() - started
        if served is not None:
            error = served.error
        reason = _error_reason(error) if error is not None else None
        # A mesma carga, boa ou não, é vista a cada lote: registrar só quando ela muda.
        token = (served.attempt if served is not None else None, reason)
        if not self._shared.is_news(
            (ctx.organization_id, rule.rule_id, "table"), token, every_s=_TABLE_NEWS_EVERY_S
        ):
            return table

        if error is not None and reason is not None:
            _count_error(rule.enricher, reason)
            detail = error_text(error)
            if served is not None and served.table is not None:
                detail = (
                    f"a renovação falhou e a tabela de {served.age_s / 60:.0f} min atrás "
                    f"continua em uso. {detail}"
                )
            logger.warning(
                "falha ao carregar tabela do enricher %r (regra %r): %s",
                rule.enricher, rule.rule_id, detail,
                extra={"event": "enrich.load_failed", "enricher": rule.enricher},
            )
            # O motivo REAL do provedor (401, DNS, schema) vai para o log de
            # atividade. Sem isto ele só existe aqui, no log do worker, longe
            # de quem cadastrou a fonte.
            await _activity(
                ctx.organization_id, "table_load", ok=False,
                rule_id=rule.rule_id, enricher=rule.enricher, source=rule.source,
                reason=reason, detail=detail, latency_ms=load_s * 1000.0,
            )
        elif table is not None:
            skipped = _load_stats_of(table)
            await _activity(
                ctx.organization_id, "table_load", ok=True,
                rule_id=rule.rule_id, enricher=rule.enricher, source=rule.source,
                entries=_table_len(table), latency_ms=load_s * 1000.0,
                # "carregou 1.200" esconde "descartou 4.800 vencidos": o
                # motivo do descarte é o que explica uma tabela pequena.
                detail=(
                    "descartados na carga: "
                    + ", ".join(f"{k}={v}" for k, v in sorted(skipped.items()))
                ) if skipped else None,
            )
        return table

    async def _load_one(
        self, reg: EnricherRegistration, rule: CompiledEnrichRule, ctx: EnrichContext
    ) -> LookupTable:
        """A tabela da regra, da memória do processo quando ainda vale.

        A tabela vem da REGRA; a config e a credencial, da FONTE configurada desta org.
        A mesma instância de ``table_cidr`` serve N tabelas numa política, e o mesmo
        ``opencti`` serve N instâncias distintas.
        """
        if rule.source:
            rule_ctx = await asyncio.to_thread(self._ctx_for_rule, ctx, rule)
        else:
            rule_ctx = self._ctx_for_rule(ctx, rule)
        version = None
        if reg.table_version is not None:
            version = await asyncio.to_thread(reg.table_version, rule_ctx)
        org_id = ctx.organization_id

        async def _load() -> LookupTable:
            started = time.monotonic()
            table = await reg.factory(dict(rule_ctx.config or {})).load(rule_ctx)
            _observe_resolve(rule.enricher, time.monotonic() - started)
            _set_table_gauges(rule.enricher, org_id, table)
            for reason, n in _load_stats_of(table).items():
                _count_skipped(rule.enricher, reason, n)
            return table

        feed = reg.table_version is None
        ttl_s = getattr(rule, "ttl_s", None)
        wait_s = _FEED_LOAD_WAIT_S if feed else _LOCAL_LOAD_WAIT_S
        served = await self._shared.tables.get(
            TableRequest(
                # A FONTE entra na chave: duas do mesmo enricher na mesma org
                # (GeoLite2-City e GeoLite2-ASN, ou dois servidores TAXII) são tabelas
                # diferentes. Reprocessamento (``as_of``) também: a tabela de maio não
                # pode tomar o lugar da vigente.
                key=(org_id, rule.enricher, rule.table, rule.source,
                     version if ctx.as_of is not None else None),
                identity=(self._source_fingerprint(rule, rule_ctx), _digest(rule_ctx.secret_ref or "")),
                version=version,
                ttl_s=max(
                    float(ttl_s if ttl_s is not None else reg.caps.suggested_ttl_s),
                    _MIN_FEED_TTL_S,
                ),
                max_stale_s=float(_settings().ENRICH_TABLE_MAX_STALE_S),
                # Estado só deste runtime: não há próximo lote para aproveitar a carga.
                wait_s=None if self._shared.private else wait_s,
                retry_s=_FEED_RETRY_S if feed else _LOCAL_RETRY_S,
                load=_load,
            ),
            max_table_bytes=self._max_table_bytes, lru_bytes=self._lru_bytes,
        )
        self._served[rule.rule_id] = served
        if served.table is None:
            raise served.error or LookupError(f"tabela da regra {rule.rule_id!r} indisponível")
        if feed:
            _set_table_age(rule.enricher, org_id, served.age_s)
        return served.table

    # ── resolução remota ─────────────────────────────────────────────────────
    async def resolve_remote(
        self,
        policy: CompiledPolicy,
        batch: Sequence[Mapping[str, Any]],
        ctx: EnrichContext,
        *,
        budget_s: float,
        rules: Optional[Sequence[CompiledEnrichRule]] = None,
    ) -> BulkResolution:
        """Resolve, em BULK, as chaves distintas do lote para as regras remotas.

        **Um prazo só.** ``budget_s`` cobre tudo o que o lote espera: banco, L2, trava,
        par, disjuntor e provedor. Chave respondida dentro dele enriquece o evento; a
        consulta que não terminou segue em segundo plano (:class:`_RemoteCall`), grava
        no cache e serve os próximos.

        Lote respondido pela metade não torna o roteamento arbitrário: o evento sem
        resposta é marcado (``on_error``), e quem roteia por tag separa "não
        consultado" de "consultado e limpo".

        ``rules`` restringe a uma etapa de ``policy.remote_stages()``.
        """
        answers = _Answers()
        asked = [
            (rule, keys)
            for rule in (policy.remote_rules() if rules is None else rules)
            if (keys := _askable(rule, _distinct_keys(batch, rule)))
        ]
        if not asked:
            return answers.resolution()

        # FAIL-CLOSED: sem cache L2 dedicado, o enriquecimento REMOTO não roda.
        # Sem cache compartilhado, cada worker repaga cada chave — a 4 req/min do
        # free tier do VirusTotal isso queima a cota do dia em minutos, e o
        # operador descobre pelo 429, não por aqui.
        if self._cache_for(ctx) is None:
            for rule, keys in asked:
                answers.fail(rule, keys, "no_l2_cache")
                await self._note(
                    ctx, rule, "no_l2_cache", keys=len(keys),
                    detail=(
                        "ENRICH_REDIS_URL não configurada: o enriquecimento remoto "
                        "fica desligado (o local segue). Aponte para uma instância "
                        "Redis dedicada."
                    ),
                )
            return answers.resolution()

        budget_s = min(budget_s, self.cycle_budget_s - self._remote_spent_s)
        if budget_s <= 0:
            _count_budget_exhausted(ctx.organization_id)
            for rule, keys in asked:
                answers.fail(rule, keys, "budget_exhausted")
                await self._note(
                    ctx, rule, "budget_exhausted", keys=len(keys),
                    detail=(
                        "tempo de consulta do lote ou do ciclo esgotado antes desta "
                        "regra; os eventos seguem sem ela. Ajuste "
                        "ENRICH_REMOTE_BATCH_BUDGET_S ou ENRICH_CYCLE_BUDGET_S."
                    ),
                )
            return answers.resolution()

        started = time.monotonic()
        tasks = [
            asyncio.ensure_future(
                self._resolve_rule(policy, rule, keys, ctx, started + budget_s, answers)
            )
            for rule, keys in asked
        ]
        try:
            await asyncio.wait(tasks, timeout=budget_s)
        finally:
            for task in tasks:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            self._remote_spent_s += time.monotonic() - started

        timed_out = False
        for (rule, keys), result in zip(asked, results):
            if isinstance(result, Exception):
                logger.error(
                    "enrich: falha inesperada na regra remota %r", rule.rule_id,
                    exc_info=result,
                    extra={"event": "enrich.remote_rule_failed", "rule_id": rule.rule_id},
                )
                answers.fail(rule, keys, "unknown")
            waiting = answers.fail(rule, keys, "deadline")
            timed_out = timed_out or waiting > 0
            if waiting and rule.rule_id not in answers.consulted:
                _count_error(rule.enricher, "timeout")
                await self._note(
                    ctx, rule, "timeout", keys=waiting,
                    detail="o prazo do lote acabou antes da consulta: cache L2 ou banco lento",
                )
        if timed_out:
            _count_budget_exhausted(ctx.organization_id)
        return answers.resolution()

    async def _resolve_rule(
        self,
        policy: CompiledPolicy,
        rule: CompiledEnrichRule,
        keys: Sequence[str],
        ctx: EnrichContext,
        deadline: float,
        answers: "_Answers",
    ) -> None:
        """Uma regra remota: cache, o que já está a caminho e, se sobrar, o provedor.

        É cancelada no fim do prazo do lote; a consulta aberta aqui, não."""
        reg = registry.get(rule.enricher)
        scope = (rule.enricher, rule.source)
        if reg is None or scope in self._disabled_this_cycle:
            answers.fail(rule, keys, "config")
            return
        try:
            rule_ctx = await asyncio.to_thread(self._ctx_for_rule, ctx, rule)
        except Exception as exc:  # noqa: BLE001 — o lote segue sem esta regra
            reason = _error_reason(exc)
            if reason == "config":
                self._disabled_this_cycle.add(scope)
            _count_error(rule.enricher, reason)
            logger.warning(
                "enrich: regra %r sem fonte utilizável neste ciclo: %s",
                rule.rule_id, error_text(exc),
                extra={"event": "enrich.source_unresolved"},
            )
            answers.fail(rule, keys, reason)
            await self._note(ctx, rule, reason, keys=len(keys), detail=error_text(exc))
            return

        cache = self._cache_for(ctx)
        if cache is None:  # a configuração mudou no meio do lote
            return
        version = value_version(
            self._source_fingerprint(rule, rule_ctx),
            policy.version_id or str(policy.version),
        )
        by_cache_key = {
            cache_key(ctx.organization_id, rule.enricher, version, k): k for k in keys
        }
        values, states, missing = await cache.get_many(list(by_cache_key))
        for ck, state in states.items():
            answers.take(rule, by_cache_key[ck], state, values.get(ck))
        _count_cache(rule.enricher, "l1_l2", "hit", len(states))
        _count_cache(rule.enricher, "l1_l2", "miss", len(missing))

        waiting: Dict[str, "asyncio.Future[_Answer]"] = {}
        fresh: Dict[str, str] = {}
        for ck in missing:
            coming = self._shared.inflight.get(ck)
            if coming is not None:
                waiting[by_cache_key[ck]] = coming
            else:
                fresh[by_cache_key[ck]] = ck

        task = None
        if fresh:
            call = _RemoteCall(self, reg, rule, rule_ctx, cache, fresh, deadline)
            task = self._shared.start(self._breaker_id(ctx, rule), call.run())
            if task is None:
                _count_error(rule.enricher, "busy")
                answers.fail(rule, list(fresh), "busy")
                await self._note(
                    ctx, rule, "busy", keys=len(fresh),
                    detail=(
                        "consultas anteriores desta fonte ainda não terminaram: o "
                        "provedor está mais lento que a chegada de eventos"
                    ),
                )
            else:
                waiting.update(call.register())
        answers.consulted.add(rule.rule_id)
        pending: set = set(waiting.values())
        if task is not None and self._shared.private:
            # Estado só deste runtime: o laço pode acabar logo depois do lote, e o que
            # a consulta grava no L2 e no disjuntor se perderia.
            pending.add(task)
        try:
            if pending:
                await asyncio.wait(pending)
        finally:
            for key, future in waiting.items():
                if future.done() and not future.cancelled():
                    answers.take(rule, key, *future.result())

    async def _note(
        self, ctx: EnrichContext, rule: CompiledEnrichRule, reason: str, *, keys: int, detail: str
    ) -> None:
        """Log de atividade para estado que se repete a cada lote: no máximo 1×/min."""
        if self._shared.is_news((ctx.organization_id, rule.rule_id, reason), every_s=60.0):
            await _activity(
                ctx.organization_id, "remote_batch", ok=False,
                rule_id=rule.rule_id, enricher=rule.enricher, source=rule.source,
                reason=reason, keys=keys, detail=detail,
            )

    def _cache_for(self, ctx: EnrichContext):
        """Cache do ciclo, ou ``None`` quando o L2 não está configurado.

        **Fail-closed é o default.** Sem ``ENRICH_REDIS_URL`` explícita não há cache
        e — por decisão de ``resolve_remote`` — não há enriquecimento remoto. Cair no
        ``REDIS_URL`` principal seria colocar chaves com TTL na instância que roda
        ``volatile-lru`` junto do dedupe, cuja evicção é silenciosa e volta como
        reentrega no SIEM.
        """
        shared = self._shared
        version = self._config.config_version if self._config is not None else None
        if shared.cache is not None:
            # A versão muda com host novo ou senha ROTACIONADA. Sem comparar, o
            # processo seguiria autenticado com a credencial revogada até reiniciar.
            if shared.cache_version == version:
                return shared.cache
            logger.info(
                "enrich: configuração do cache L2 mudou — reconstruindo o cliente",
                extra={"event": "enrich.l2_client_rebuilt"},
            )
            antigo, shared.cache = shared.cache, None
            try:
                shared.start("l2-close", antigo.aclose())
            except RuntimeError:  # sem laço rodando: o coletor de lixo fecha
                pass

        from ...core.config import settings as _s

        if self._config is not None:
            url = self._config.redis_url() or ""
            l1_max = int(self._config.l1_max_entries)
            wait_ms = int(self._config.singleflight_wait_ms)
        else:
            # Sem snapshot injetado (testes que instanciam o runtime direto, e
            # qualquer chamador anterior a esta feature): comportamento antigo.
            url = getattr(_s, "ENRICH_REDIS_URL", "") or ""
            l1_max = int(getattr(_s, "ENRICH_L1_MAX_ENTRIES", 10_000))
            wait_ms = int(getattr(_s, "ENRICH_SINGLEFLIGHT_WAIT_MS", 300))

        if not url:
            return None
        client = build_redis_client(url)
        if client is None:
            return None
        shared.cache = EnrichCache(
            client,
            l1=L1Cache(l1_max),
            singleflight_wait_ms=wait_ms,
            # A trava precisa durar mais que a consulta mais longa; se o dono cair,
            # é ela que libera a chave para outro worker.
            lock_ttl_ms=int((float(_s.ENRICH_REMOTE_LATE_TIMEOUT_S) + 5.0) * 1000),
        )
        shared.cache_version = version
        return shared.cache

    # ── circuit breaker por fonte (W4.1) ─────────────────────────────────────
    #
    # Reusa ``collectors.circuit_breaker`` — o mesmo que protege destinos e o
    # dispatcher Kafka — em vez de um segundo breaker: mesma semântica
    # (fechado → aberto → meio-aberto com UMA sonda por cooldown), mesma
    # métrica (``kind="enrich"``), mesmo fail-open quando o Redis some. O que
    # é próprio daqui: a chave inclui a ORG (a fonte é por org, e o breaker
    # da org A não pode calar a fonte homônima da org B) e o cooldown DOBRA a
    # cada reabertura, porque provedor de threat intel fora do ar costuma
    # ficar fora por horas, não por 30 s.

    @staticmethod
    def _breaker_id(ctx: EnrichContext, rule: CompiledEnrichRule) -> str:
        return f"enrich:{ctx.organization_id}:{rule.source or rule.enricher}"

    def _breaker_settings(self) -> Tuple[int, int, int, int]:
        # Instância, não ``staticmethod``: precisa enxergar o snapshot do ciclo.
        # Os call-sites já chamavam por ``self.``, então a troca é transparente.
        if self._config is not None:
            return (
                int(self._config.breaker_failure_threshold),
                int(self._config.breaker_window_s),
                int(self._config.breaker_cooldown_s),
                int(self._config.breaker_max_cooldown_s),
            )
        from ...core.config import settings as _s

        return (
            int(getattr(_s, "ENRICH_BREAKER_FAILURE_THRESHOLD", 3)),
            int(getattr(_s, "ENRICH_BREAKER_WINDOW_S", 600)),
            int(getattr(_s, "ENRICH_BREAKER_COOLDOWN_S", 120)),
            int(getattr(_s, "ENRICH_BREAKER_MAX_COOLDOWN_S", 1920)),
        )

    async def _breaker_is_open(self, cache: Any, breaker_id: str) -> Optional[int]:
        """``None`` = pode chamar (fechado, ou meio-aberto e ESTA é a sonda);
        inteiro = segundos até a próxima sonda. Sem L2 não há breaker."""
        redis = cache.l2 if cache is not None else None
        if redis is None:
            return None
        from .. import circuit_breaker as cb

        _, _, base_cd, _ = self._breaker_settings()
        # A sonda meio-aberta vale pelo cooldown VIGENTE (o TTL da chave aberta),
        # não por um número fixo: é o que garante UMA tentativa por cooldown.
        try:
            ttl = int(await redis.ttl(cb._key_open(breaker_id)))  # noqa: SLF001
        except Exception:  # noqa: BLE001 — só informativo
            ttl = -1
        probe_ttl = ttl if ttl > 0 else base_cd
        try:
            await cb.check(redis, breaker_id, kind="enrich", probe_ttl_s=probe_ttl)
            return None
        except cb.BreakerOpen:
            return max(ttl, 0)

    async def _breaker_failure(
        self,
        cache: Any,
        breaker_id: str,
        enricher: str,
        *,
        open_now: bool = False,
        min_cooldown_s: float = 0.0,
    ) -> None:
        """Conta a falha; abre se atingiu o limiar (ou já, com ``open_now``).

        O cooldown é ``base × 2^(reaberturas)`` até o teto — ``breaker:{id}:trips``
        guarda quantas vezes já abriu, com TTL de 2× o teto para que um
        provedor que se recuperou de vez volte ao cooldown base.
        """
        redis = cache.l2 if cache is not None else None
        if redis is None:
            return
        from .. import circuit_breaker as cb

        threshold, window_s, base_cd, max_cd = self._breaker_settings()
        trips_key = f"{cb._key_open(breaker_id)}:trips"  # noqa: SLF001
        try:
            raw_trips = await redis.get(trips_key)
            trips = int(raw_trips) if raw_trips else 0
        except Exception:  # noqa: BLE001 — best-effort, como o próprio breaker
            trips = 0
        cooldown = min(base_cd * (2 ** trips), max_cd)
        cooldown = int(max(cooldown, min_cooldown_s))
        was_open = False
        try:
            was_open = bool(await redis.exists(cb._key_open(breaker_id)))  # noqa: SLF001
        except Exception:  # noqa: BLE001
            pass
        # Se JÁ estava aberto, esta chamada era a SONDA meio-aberta — e falhou.
        # Reabre já, sem esperar o contador (que pode ter expirado enquanto a
        # fonte estava em quarentena): sonda falhada que fecha o breaker seria
        # voltar à tempestade na cadência do limiar.
        await cb.record_failure(
            redis, breaker_id, kind="enrich",
            threshold=1 if (open_now or was_open) else threshold,
            cooldown_s=cooldown, window_s=window_s,
        )
        try:
            is_open = bool(await redis.exists(cb._key_open(breaker_id)))  # noqa: SLF001
            if is_open:
                # Toda abertura (a primeira ou a reabertura após sonda falhada)
                # conta uma viagem: é o expoente do próximo cooldown.
                await redis.incr(trips_key)
                await redis.expire(trips_key, max_cd * 2)
                logger.warning(
                    "enrich: fonte %s em quarentena por %ds (abertura #%d)",
                    breaker_id, cooldown, trips + 1,
                    extra={"event": "enrich.breaker_open", "enricher": enricher,
                           "cooldown_s": cooldown},
                )
        except Exception:  # noqa: BLE001
            pass

    async def _breaker_success(self, cache: Any, breaker_id: str, enricher: str) -> None:
        redis = cache.l2 if cache is not None else None
        if redis is None:
            return
        from .. import circuit_breaker as cb

        await cb.record_success(redis, breaker_id, kind="enrich")


#: Razões pelas quais um lote pode sair SEM enriquecimento. Vocabulário FECHADO
#: pelo mesmo motivo de ``SAVING_REASONS``: o valor vai para o envelope entregue e
#: string livre ali vira cardinalidade descontrolada no destino.
SKIP_REASONS: Tuple[str, ...] = ("producer_unsupported", "no_policy", "service_role")


def note_unenriched(batch: Sequence[MutableMapping[str, Any]], reason: str) -> int:
    """Marca um lote que saiu SEM passar pelo enriquecimento. Devolve quantos marcou.

    **Por que isto existe.** O enriquecimento roda no laço de coleta
    (``_run_collection_once``), mas SETE produtores publicam lotes por
    ``_enqueue_dispatch``: backfill, replay de quarentena, reprocessamento,
    scheduler. Esses caminhos são SÍNCRONOS e, no caso do replay, rodam no processo
    da API — que nem carrega tabela. Fazê-los enriquecer exigiria disparar carga
    assíncrona de dentro de função síncrona chamada tanto de dentro quanto de fora
    de um event loop, que é a receita de um incidente.

    A decisão é não enriquecer nesses caminhos — mas **nunca em silêncio**. Um evento
    que chega ao destino sem contexto, indistinguível de um que foi enriquecido e não
    casou, é o modo de falha que faz o analista desconfiar da feature inteira. O
    campo ``_centralops.enrichment_skipped`` responde "por que este evento não tem
    contexto" no lugar onde a pergunta é feita: no próprio evento, no destino.

    No-op imediato com a flag desligada — o custo é uma comparação por lote.
    """
    from ...core.config import settings as _s

    if not getattr(_s, "ENRICHMENT_ENABLED", False) or not batch:
        return 0
    if reason not in SKIP_REASONS:
        reason = "producer_unsupported"
    marked = 0
    for env in batch:
        try:
            cc = env.get("_centralops")
            if not isinstance(cc, dict):
                continue
            # Já enriquecido (veio do laço de coleta) ⇒ não marcar. É o que impede
            # o lote re-despachado de ser rotulado como não-enriquecido.
            if "enrichment" in cc or "enrichment_skipped" in cc:
                continue
            cc["enrichment_skipped"] = reason
            marked += 1
        except Exception:  # noqa: BLE001 — marcação é best-effort; nunca derruba o despacho
            continue
    return marked


def _load_source(organization_id: int, source_name: str) -> _Source:
    """Lê a fonte no banco. Síncrona. ``LookupError`` se a org não a enxerga."""
    from ...db import models
    from ...db.database import SessionLocal

    with SessionLocal() as db:
        # Join pela lista de orgs, NÃO por ``EnrichmentSource.organization_id``:
        # numa MSP a fonte pertence à matriz e atende as filhas escolhidas. A
        # dona também está na lista, então este join cobre os dois casos com
        # uma query só. O filtro por org continua sendo a propriedade de
        # segurança: sem ele, o nome da fonte viraria um espaço global e um
        # tenant usaria a credencial do vizinho.
        row = (
            db.query(models.EnrichmentSource)
            .join(
                models.EnrichmentSourceOrg,
                models.EnrichmentSourceOrg.source_id == models.EnrichmentSource.id,
            )
            .filter(
                models.EnrichmentSourceOrg.organization_id == organization_id,
                models.EnrichmentSource.name == source_name,
                models.EnrichmentSource.enabled.is_(True),
            )
            # Homônimas: a própria vence a herdada da matriz. O id desempata, para
            # dois processos nunca escolherem fontes diferentes.
            .order_by(
                case(
                    (models.EnrichmentSource.organization_id == organization_id, 0),
                    else_=1,
                ),
                models.EnrichmentSource.id,
            )
            .first()
        )
        if row is None:
            # Fail-closed e ALTO: a regra cita uma fonte que não existe nesta
            # org (apagada, renomeada, ou de outro tenant). Devolver config
            # vazia faria o enricher levantar um erro genérico bem longe daqui.
            raise LookupError(
                f"fonte de enriquecimento {source_name!r} não existe (ou está "
                f"desabilitada) na organização {organization_id}"
            )
        try:
            config = json.loads(row.config or "{}")
        except ValueError as exc:
            raise LookupError(f"config da fonte {source_name!r} não é JSON válido") from exc
        return _Source(
            id=str(row.id), enricher=str(row.enricher), config=config,
            secret_ref=row.secret_ref,
        )


def load_policy_for_org(
    organization_id: Optional[int],
    *,
    enabled: Optional[bool] = None,
    strict: bool = False,
) -> Optional[CompiledPolicy]:
    """Política ATIVA da org, compilada. **SÍNCRONA** — chamar via ``to_thread``.

    Espelha ``inflight.runtime.load_inflight_rules_for_org`` linha a linha, e pelas
    mesmas razões:

    - ``organization_id is None`` ⇒ ``None`` (**fail-CLOSED**: nunca enriquecer sem
      saber de quem é o evento — a chave de cache e a tabela são por org);
    - qualquer erro de DB ⇒ ``None``, com log. Um problema de banco não pode impedir
      a COLETA, que é o produto;
    - resolve pelo **ponteiro** ``current_version_id``, nunca por "maior
      version_number": rollback re-aponta para uma versão ANTIGA, e ordenar por
      número entregaria a versão errada em produção sem nenhum erro.

    ``enabled`` vem do snapshot que o chamador já resolveu uma vez por ciclo
    (``enrich.config_loader``). Deixá-lo como parâmetro — em vez de ler a config
    daqui — é o que preserva a propriedade que o subsistema desligado **não abre
    conexão de banco**: resolver a flag lendo a tabela abriria a sessão ANTES de
    descobrir que não havia nada a fazer, que é exatamente o custo que o gate
    existe para evitar. ``None`` cai em ``settings``, o comportamento anterior.

    ``strict=True`` deixa o erro de BANCO subir (não o de compilação): o snapshot
    do processor serve a política da última carga boa (ADR-0018 Onda 3b).
    """
    if organization_id is None:
        return None
    if enabled is None:
        enabled = bool(getattr(_settings(), "ENRICHMENT_ENABLED", False))
    if not enabled:
        return None

    import json as _json

    from ...db import database, models

    try:
        with database.SessionLocal() as db:
            policy_row = (
                db.query(models.EnrichmentPolicy)
                .filter(
                    models.EnrichmentPolicy.organization_id == organization_id,
                    models.EnrichmentPolicy.enabled.is_(True),
                )
                # Desempate por ``id``, igual a ``routers.enrichment._active_policy_id``:
                # sem ele, duas criadas no mesmo instante deixavam a UI e o
                # worker escolherem políticas diferentes.
                .order_by(
                    models.EnrichmentPolicy.created_at.asc(),
                    models.EnrichmentPolicy.id.asc(),
                )
                .first()
            )
            if policy_row is None:
                return None
            # Dado legado (anterior ao guard do enable) pode ter duas habilitadas;
            # o runtime aplica a mais antiga. Dizer isso no log é o mínimo — a UI
            # mostra ``is_active`` pela mesma ordenação.
            extra_enabled = (
                db.query(models.EnrichmentPolicy.id)
                .filter(
                    models.EnrichmentPolicy.organization_id == organization_id,
                    models.EnrichmentPolicy.enabled.is_(True),
                    models.EnrichmentPolicy.id != policy_row.id,
                )
                .count()
            )
            if extra_enabled:
                logger.warning(
                    "enrich: org %s tem %d política(s) habilitada(s) além de %r — só "
                    "esta é aplicada. Desabilite as demais.",
                    organization_id, extra_enabled, policy_row.name,
                    extra={"event": "enrich.policy_shadowed", "org_id": organization_id},
                )
            if not policy_row.current_version_id:
                # Política habilitada sem versão vigente é erro de operação, e é
                # exatamente o caso que vira ticket de suporte "liguei e não faz
                # nada". Log explícito em vez de silêncio.
                logger.warning(
                    "enrich: política %r da org %s está habilitada mas não tem "
                    "current_version_id — nada será enriquecido",
                    policy_row.name, organization_id,
                    extra={"event": "enrich.policy_without_version"},
                )
                return None
            version_row = (
                db.query(models.EnrichmentPolicyVersion)
                .filter(models.EnrichmentPolicyVersion.id == policy_row.current_version_id)
                .first()
            )
            if version_row is None:
                logger.warning(
                    "enrich: current_version_id %r da política %r não existe",
                    policy_row.current_version_id, policy_row.name,
                    extra={"event": "enrich.dangling_version"},
                )
                return None
            raw_rules = version_row.rules
    except Exception:  # noqa: BLE001 — a coleta nunca cai por causa do enriquecimento
        if strict:
            raise
        logger.exception("enrich: falha carregando política (org %s)", organization_id)
        return None

    try:
        return replace(
            compile_policy(_json.loads(raw_rules)), version_id=str(version_row.id)
        )
    except Exception:  # noqa: BLE001
        # A política foi validada no commit; chegar aqui significa que ela foi
        # gravada por um caminho que não valida, ou que o vocabulário mudou entre
        # versões do worker. Fail-safe para "sem enriquecimento", nunca meia-boca.
        logger.exception(
            "enrich: política da org %s não compila — enriquecimento DESLIGADO "
            "neste ciclo", organization_id,
            extra={"event": "enrich.policy_compile_failed"},
        )
        return None


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def _settings():
    from ...core.config import settings

    return settings


def _askable(rule: CompiledEnrichRule, keys: List[str]) -> List[str]:
    """Só o que o provedor pode conhecer. O resto não é falha nem "nada consta"."""
    reg = registry.get(rule.enricher)
    if reg is None or not reg.only_public_ips or rule.key_kind != "ip":
        return keys
    return [k for k in keys if is_public_ip(k)]


def _distinct_keys(
    batch: Sequence[Mapping[str, Any]], rule: CompiledEnrichRule
) -> List[str]:
    """Chaves DISTINTAS do lote para uma regra, JÁ FILTRADAS pelo gate ``when``.

    É a economia central do seam remoto: 200 eventos de um mesmo host colapsam em
    UMA chave, logo UMA chamada. Sem dedup aqui, "bulk" seria só um laço com nome
    melhor. Ordem estável (dict preserva inserção) para o teste ser determinístico.

    O gate roda AQUI, não só no applier: no seam remoto o `when` é o controle de
    custo e de EGRESSO (ADR-LOCAL-0002 §4.1). Avaliá-lo apenas na escrita deixaria
    a chamada externa já ter acontecido — o indicador do cliente sairia para o
    terceiro e a cota seria gasta justamente com o que a política proibia consultar,
    sem nada aparecer no payload para o operador perceber.

    A chave entra se QUALQUER evento do lote passar o gate: dedup não pode descartar
    a chave de um evento que passa por causa de outro, com a mesma chave, que não passa.
    """
    seen: Dict[str, None] = {}
    for envelope in batch:
        if rule.when is not None:
            try:
                if not evaluate_when(rule.when, envelope):
                    continue
            except Exception:  # noqa: BLE001 — predicado nunca derruba o lote
                continue
        key = extract_key(envelope, rule)
        if key is not None:
            seen.setdefault(key, None)
    return list(seen)


# ── métricas: isoladas para o applier nunca precisar conhecer OTel ───────────
def _count_cache(enricher: str, layer: str, result: str, n: int) -> None:
    if n <= 0:
        return
    try:
        from .. import metrics

        metrics.ENRICH_CACHE.labels(enricher=enricher, layer=layer, result=result).inc(n)
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir ENRICH_CACHE", exc_info=True)


def _count_error(enricher: str, reason: str, n: int = 1) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_ERRORS.labels(enricher=enricher, reason=reason).inc(n)
    except Exception:  # noqa: BLE001 — métrica nunca quebra a coleta
        logger.debug("enrich: falha ao emitir ENRICH_ERRORS", exc_info=True)


def _count_budget_exhausted(org_id: int) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_BUDGET_EXHAUSTED.labels(org_id=str(org_id)).inc()
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir ENRICH_BUDGET_EXHAUSTED", exc_info=True)


def _count_late(enricher: str, outcome: str) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_LATE.labels(enricher=enricher, outcome=outcome).inc()
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir ENRICH_LATE", exc_info=True)


def _observe_resolve(enricher: str, seconds: float) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_RESOLVE_LATENCY.labels(enricher=enricher).observe(seconds)
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir ENRICH_RESOLVE_LATENCY", exc_info=True)


def _set_table_age(enricher: str, org_id: int, age_s: float) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_TABLE_AGE.labels(enricher=enricher, org_id=str(org_id)).set(age_s)
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir ENRICH_TABLE_AGE", exc_info=True)


def _set_table_gauges(enricher: str, org_id: int, table: LookupTable) -> None:
    try:
        from .. import metrics

        metrics.ENRICH_TABLE_BYTES.labels(enricher=enricher, org_id=str(org_id)).set(
            float(table.approx_bytes)
        )
        metrics.ENRICH_TABLE_ENTRIES.labels(enricher=enricher, org_id=str(org_id)).set(
            float(table.entry_count)
        )
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir gauges de tabela", exc_info=True)


_error_reason = error_reason


async def _activity(org_id, kind, **kw) -> None:
    """Encaminha para o log de atividade sem acoplar o runtime a ele.

    ``asyncio.to_thread`` porque o cliente do ``observability_store`` é SÍNCRONO
    (``observability_store.py:64``) e os dois chamadores são corrotinas: chamada
    direta seguraria o event loop no round-trip do Redis. Mesmo padrão de
    ``destinations.py:1125``.

    Import local e try/except: observabilidade nunca derruba a coleta.
    """
    try:
        from .activity import record

        await asyncio.to_thread(lambda: record(org_id, kind, **kw))
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao registrar atividade", exc_info=True)


def _call_detail(unanswered: Mapping[str, int], late: bool) -> Optional[str]:
    """O que uma consulta com resposta ainda tem a contar: o que faltou, e se demorou."""
    parts = []
    if unanswered:
        por_razao = ", ".join(f"{k}={v}" for k, v in sorted(unanswered.items()))
        parts.append(f"{sum(unanswered.values())} chave(s) sem resposta: {por_razao}")
    if late:
        parts.append("terminou depois do prazo do lote: a resposta vale para os próximos eventos")
    return "; ".join(parts) or None


def _table_len(table) -> Optional[int]:
    """Quantas entradas a tabela carregou.

    ``entry_count`` faz parte do protocolo ``LookupTable`` (``contract.py:167``),
    mas o ``getattr`` protege implementações de terceiros: a carga não pode
    quebrar porque a contagem para o log não existe.
    """
    try:
        n = getattr(table, "entry_count", None)
        return int(n) if isinstance(n, int) else None
    except Exception:  # noqa: BLE001
        return None


def emit_apply_stats(
    stats: ApplyStats, org_id: int, *, policy: Optional[CompiledPolicy] = None
) -> None:
    """Traduz o que o aplicador acumulou em métricas. Chamado 1×/ciclo.

    ``policy`` diz qual enricher cada regra usa: é ele o rótulo da métrica, e não o id
    da regra, que cada organização inventa.

    **Dois destinos, de propósito.** OTel serve painel (Grafana), mas é NO-OP com
    ``OTEL_ENABLED`` desligado, que é o default: numa instalação típica esses
    contadores não existem em lugar nenhum. O ``observability_store`` é o que a
    própria UI lê, então é ele que responde "essa integração está funcionando?"
    sem depender de stack de observabilidade montada.

    Escrever aqui, e não no applier, é a decisão de custo: ``applier.apply`` roda
    1× por evento no seam local e mais 1× no remoto. O ``ApplyStats`` existe
    justamente para agregar em memória e gravar uma vez por ciclo.
    """
    try:
        from .. import metrics

        enricher_of = {r.rule_id: r.enricher for r in policy.rules} if policy else {}
        for rule_id, n in stats.hits.items():
            metrics.ENRICH_EVENTS.labels(org_id=str(org_id), rule_id=rule_id).inc(n)
        for bucket, outcome in (
            (stats.hits, "hit"),
            (stats.misses, "miss"),
            (stats.skipped, "skipped"),
            (stats.errors, "error"),
            (stats.degraded, "degraded"),
        ):
            for rule_id, n in bucket.items():
                metrics.ENRICH_LOOKUPS.labels(
                    enricher=enricher_of.get(rule_id, "unknown"), outcome=outcome
                ).inc(n)
    except Exception:  # noqa: BLE001
        logger.debug("enrich: falha ao emitir stats de aplicação", exc_info=True)

    try:
        from .. import observability_store as obs

        for bucket, outcome in (
            (stats.hits, "hit"),
            (stats.misses, "miss"),
            (stats.skipped, "skipped"),
            (stats.errors, "error"),
            (stats.degraded, "degraded"),
        ):
            for rule_id, n in bucket.items():
                # `oid` = org:regra. Agregar por org perderia justamente o que o
                # operador quer saber: QUAL regra parou de casar.
                obs.record_counter("enrich", f"{org_id}:{rule_id}", outcome, float(n))
    except Exception:  # noqa: BLE001 — best-effort; nunca derruba o ciclo
        logger.debug("enrich: falha ao gravar contadores de aplicação", exc_info=True)


__all__.append("apply")
