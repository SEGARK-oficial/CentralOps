"""Orquestração async: collect → normalize → dedupe → batch → dispatch.

Este módulo é o coração do worker de coleta. Um ciclo (``run_collection_once``)
é **stateless** (RNF01): tudo que ele precisa lembrar entre invocações
vive em Redis / Postgres.

O pipeline aplica mapping versionado
e produz o envelope canônico ``{_centralops, normalized, raw}``. Eventos
que falham normalização (mapping ausente, regra ``required`` resolvendo
para None, customer_id faltando) vão para ``QuarantineEvent`` (RF2.6) em
vez de seguir para o Wazuh.

Desacoplamento de ingestão (RNF03): o buffer acumula envelopes e
publica lotes na queue ``dispatch.wazuh``; se o Wazuh estiver
indisponível, os lotes ficam enfileirados no broker e a coleta
continua avançando.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import ssl
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Dict, Optional, Tuple

import aiohttp
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..core import network_guard
from ..core.config import settings
from ..db import database, models

from . import config_snapshot, daily_counts, progress, quarantine
from .auth.oauth_cache import get_or_refresh_token, invalidate as invalidate_token
from .base import CollectorContext
# Import no TOPO, não dentro da função: ``likely_no_session`` é chamado POR EVENTO
# no caminho de supressão. A sonda em si custa ~168 ns, mas um ``from ... import``
# local dentro da função mais que dobra isso a cada evento. Sem ciclo:
# ``capture_session`` importa apenas ``audit_buffer`` e ``core.config``.
from . import capture_admission, capture_session
from .capture_session import likely_no_session
from .config_loader import get_collector_config
from .domain_limiter import DomainLimiter
from .metrics import (
    COLLECT_SKIPPED_LOCKED,
    CURSOR_LAG,
    CYCLE_SECONDS,
    CYCLES_TOTAL,
    DEDUPE_DROPS,
    EVENTS_COLLECTED,
    EVENTS_TOTAL,
    INTEGRATION_INFO,
    NORMALIZE_LATENCY,
    OCSF_INVALID,
    OCSF_VALID,
    OCSF_VALIDATE_LATENCY,
    QUARANTINE_TOTAL,
    STREAM_CADENCE,
    WATERMARK_LAG,
    WATERMARK_TIMESTAMP,
)
from . import ocsf_policy
from .normalize import drift, sample_reservoir
from .normalize.ocsf import validator as ocsf_validator
from .reduction import metering
from .normalize.engine import (
    MappingError,
    MappingRequiredFieldError,
    default_engine,
)
from .normalize.envelope import EnvelopeContext, build_envelope, has_customer_id
from .rate_limit_redis import RedisRateLimiter
from .registry import get as registry_get, has as registry_has
from .registry import is_push_platform as registry_is_push
from .state.cursor import CursorStore
from .state.dedupe import compute_message_id

logger = logging.getLogger(__name__)

# Conjunto vazio de regras em voo: valor inicial ANTES do try de
# ``_run_collection_once`` (o ``finally`` referencia o nome). Constante de módulo
# para não alocar um objeto por ciclo em orgs sem regra — o caso majoritário.
from .inflight.matcher import CompiledRuleSet as _CompiledRuleSet

_EMPTY_RULESET = _CompiledRuleSet(rules=(), share_paths=False)

# Nome do rótulo de detecção, importado da FONTE (o engine de roteamento) e
# ligado a um global de módulo. Não é micro-otimização: quem escreve e quem
# avalia a condição têm de concordar no mesmo texto, e um literal repetido aqui
# falharia CALADO — a rota compilaria, ficaria verde na UI e nunca entregaria.
# O alias local também evita um lookup de atributo por evento casado.
from .routing.engine import DETECTION_MATCHED_FIELD as _DETECTION_MATCHED_FIELD


class VendorAuthError(Exception):
    """Levantada quando o vendor responde ``401`` — sinaliza que o cache
    de token foi invalidado e que a task Celery deve fazer retry (novo
    ciclo vai pegar token fresco via ``oauth_cache``).
    """

    def __init__(self, integration_id: int, platform: str) -> None:
        self.integration_id = integration_id
        self.platform = platform
        super().__init__(
            f"vendor auth error integration={integration_id} platform={platform}"
        )


@asynccontextmanager
async def _aiohttp_session() -> AsyncIterator[aiohttp.ClientSession]:
    # RNF06: TLS 1.2+ estrito, certificação validada.
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=30)
    async with network_guard.client_session(
        connector_options={"ssl": ssl_ctx, "limit": 100, "limit_per_host": 20},
        timeout=timeout,
    ) as session:
        yield session


def _load_collection_filters(
    integration: models.Integration, registration: Any, stream: str
) -> Dict[str, Any]:
    """Filtros de coleta gravados para este (integração, stream), já validados.

    Revalida contra a declaração do plugin em vez de confiar no que está no banco.
    O motivo é concreto: um filtro gravado quando o plugin declarava ``max=16`` e
    lido depois de o plugin passar a declarar ``max=10`` viraria uma consulta que
    o fornecedor rejeita — ou, pior, que silenciosamente não casa nada e faz o
    stream inteiro parecer vazio.

    FAIL-OPEN por decisão: valor inválido no banco vira "sem filtro" com WARNING,
    nunca uma coleta abortada. Filtrar é otimização; parar de coletar por causa
    de uma configuração ruim seria trocar custo por perda de dado.
    """
    raw = getattr(integration, "collection_filters", None)
    if not raw:
        return {}
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
        by_stream = (stored or {}).get(stream) or {}
        if not by_stream:
            return {}
        return registration.coerce_filters(by_stream)
    except Exception:
        logger.warning(
            "collect: filtros de coleta inválidos (integration=%s stream=%s) — "
            "coletando SEM filtro neste ciclo",
            integration.id, stream, exc_info=True,
        )
        return {}


def _headers_for(platform: str, integration: models.Integration, access_token: str) -> Dict[str, str]:
    base = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "centralops-collector/1.0",
    }
    if platform == "sophos":
        # Bug: para Partner-managed children, ``tenant_id`` no banco às vezes
        # foi populado com o UUID do PARTNER (em vez do tenant) — o que causa
        # 403 silencioso em POST /detections (endpoint estrito) enquanto
        # GET /alerts e GET /cases tolerar o erro.  ``external_id`` é o
        # tenant UUID canônico desde Partner sync; preferir ele com
        # ``tenant_id`` como fallback (mesma heurística que o provider usa
        # em ``_effective_tenant_external_id``).
        tenant_header = (
            getattr(integration, "external_id", None) or integration.tenant_id or ""
        ).strip()
        if tenant_header:
            base["X-Tenant-ID"] = tenant_header
        if integration.region:
            base["X-Region"] = integration.region  # lido por SophosAlertsCollector
        # Fonte de verdade pro endpoint Sophos quando disponível (Partner
        # mode populou ``apiHost`` direto da resposta da Sophos). Collectors
        # preferem essa string ao invés de derivar ``f"api-{region}..."``,
        # evitando NXDOMAIN quando a Sophos retorna geo-code (``EU``) em vez
        # de slug do datacenter (``eu03``).
        if integration.api_host:
            base["X-Api-Host"] = integration.api_host
    return base


def _load_current_mapping(
    vendor: str, event_type: str
) -> Optional[Tuple[str, Any, int]]:
    """Resolve o ``MappingVersion`` ativo para um (vendor, event_type).

    Devolve ``(mapping_version_id, rules, dsl_version)`` ou ``None`` se a
    definição não existe ou não tem versão atual configurada (caso típico
    no seed inicial).

    ``dsl_version`` padrão 1 quando NULL no banco (legado).

    Síncrono — chamado uma vez por ciclo via ``asyncio.to_thread`` para
    não bloquear o event loop.
    """
    with database.SessionLocal() as db:
        defn = db.scalar(
            select(models.MappingDefinition).where(
                models.MappingDefinition.vendor == vendor,
                models.MappingDefinition.event_type == event_type,
            )
        )
        if defn is None or not defn.current_version_id:
            return None
        version = db.scalar(
            select(models.MappingVersion).where(
                models.MappingVersion.id == defn.current_version_id
            )
        )
        if version is None:
            return None
        try:
            rules = json.loads(version.rules)
        except (TypeError, ValueError):
            logger.error(
                "pipeline: rules malformadas em mapping_version_id=%s",
                version.id,
            )
            return None
        # lê dsl_version da linha; default 1 para legado (NULL).
        dsl_version: int = getattr(version, "dsl_version", 1) or 1
        return version.id, rules, dsl_version


def _capture_sync(
    batch: list,
    org_id: Optional[int],
    outcome: str,
    *,
    destination_id: Optional[str] = None,
    detail: Optional[str] = None,
    route_id: Optional[str] = None,
    sessions: Optional[list] = None,
    stage: str = capture_session.STAGE_ROUTED,
    payload_kind: str = capture_session.PAYLOAD_ENVELOPE,
    pii_redacted: bool = False,
    event_ids: Optional[list] = None,
    destination_kind: Optional[str] = None,
    dest_config_version: Optional[str] = None,
    wires: Optional[list] = None,
) -> None:
    """Registra o DESFECHO de um lote nas sessões de captura ativas (tap de ciclo de
    vida). BEST-EFFORT ABSOLUTO: engole TUDO — a captura nunca altera o resultado do
    dispatch/coleta (mesma garantia do bloco histórico em ``dispatch``).

    Fail-closed em ``org_id is None`` (nunca escreve num bucket compartilhado). Curto-
    circuita barato quando o org não tem sessão ativa (cache negativo em
    ``capture_session``), então chamar isto no hot path é seguro.

    ADMISSÃO: antes de qualquer serialização (que é justamente o custo a evitar),
    filtra o lote por ``capture_admission.admit`` — determinística por
    ``event_id``, para que TODOS os estágios do mesmo evento recebam a mesma
    decisão em processos diferentes. Sem isso o jornal deixaria de ser juntável.
    """
    if not batch or org_id is None:
        return
    # Short-circuit EM MEMÓRIA antes de qualquer I/O. Faltava aqui: só o wrapper
    # async ``_capture_outcome`` tinha a sonda, e este caminho síncrono é o que o
    # flush do buffer de coleta usa — a cada lote e no ``finally`` de cada ciclo.
    # Sem ela, um org sem sessão paga uma tentativa de conexão por flush.
    if sessions is None and likely_no_session(org_id):
        return
    try:
        metas = sessions if sessions is not None else capture_session.active_sessions_sync(org_id)
        if not metas:
            return
        # A admissão é POR SESSÃO (cada uma tem sua taxa), mas o filtro do lote é
        # o mais PERMISSIVO entre elas — ``_entries_for`` já filtra por vendor
        # depois, e recortar aqui pela sessão mais restritiva perderia eventos
        # que outra sessão queria.
        widest_pct = 0
        for m in metas:
            pct, _eps, _wire = capture_admission.session_params(m)
            widest_pct = max(widest_pct, pct)
        if widest_pct < 100:
            ids = event_ids or [capture_session._event_id_of(e) for e in batch]
            keep = [
                i for i, eid in enumerate(ids)
                if capture_admission.admit(eid, widest_pct)
            ]
            if not keep:
                return
            if len(keep) != len(batch):
                batch = [batch[i] for i in keep]
                if event_ids is not None:
                    event_ids = [event_ids[i] for i in keep]
                if wires is not None:
                    wires = [wires[i] for i in keep if i < len(wires)]

        capture_session.record_sync(
            batch,
            org_id,
            outcome=outcome,
            destination_id=destination_id,
            detail=detail,
            route_id=route_id,
            sessions=metas,
            stage=stage,
            payload_kind=payload_kind,
            pii_redacted=pii_redacted,
            event_ids=event_ids,
            destination_kind=destination_kind,
            dest_config_version=dest_config_version,
            wires=wires,
        )
    except Exception:  # noqa: BLE001 — captura nunca quebra o hot path
        logger.debug("capture: falha ao registrar outcome=%s (não-fatal)", outcome, exc_info=True)


async def _capture_outcome(
    batch: list,
    org_id: Optional[int],
    outcome: str,
    *,
    destination_id: Optional[str] = None,
    detail: Optional[str] = None,
    route_id: Optional[str] = None,
    sessions: Optional[list] = None,
    **kwargs: Any,
) -> None:
    """:func:`_capture_sync` fora do event loop (o cliente de captura é síncrono).
    Best-effort — nunca levanta.

    ``**kwargs`` repassa os campos do jornal (``stage``, ``payload_kind``,
    ``pii_redacted``, ``event_ids``, ``destination_kind``,
    ``dest_config_version``, ``wires``) sem duplicar a assinatura em três
    camadas — o contrato real é o de ``_capture_sync``.

    ``sessions`` reusa uma resolução prévia de ``active_sessions_sync``. Sem ele
    CADA chamada refaz 1 SMEMBERS + N HGETALL, e o dispatch chama duas vezes por
    lote por destino (aceitos + falhados)."""
    if not batch or org_id is None:
        return
    # Short-circuit ANTES do hop de thread-pool. Sem sessão ativa conhecida, despachar
    # para a thread custaria ~50µs/chamada só em troca de contexto (130× a chamada
    # direta) — e a SUPRESSÃO chama isto POR EVENTO dentro do laço de coleta, que é
    # justamente o caminho de alto volume. A sonda é em memória (zero I/O) e
    # conservadora: se não souber, segue o caminho normal.
    if likely_no_session(org_id):
        return
    try:
        await asyncio.to_thread(
            functools.partial(
                _capture_sync,
                batch,
                org_id,
                outcome,
                destination_id=destination_id,
                detail=detail,
                route_id=route_id,
                sessions=sessions,
                **kwargs,
            )
        )
    except Exception:  # noqa: BLE001 — captura nunca quebra o hot path
        logger.debug("capture: falha ao registrar outcome=%s (não-fatal)", outcome, exc_info=True)


#: Teto do buffer paralelo de captura no laço de coleta. O gatilho por CONTAGEM
#: é OBRIGATÓRIO e não pode ser amarrado ao flush do ``batch``: eventos
#: suprimidos, quarentenados e deduplicados fazem ``continue`` ANTES do
#: ``batch.append``. Num stream de alta supressão/dedupe o ``batch`` fica vazio o
#: ciclo inteiro, um flush amarrado a ele nunca dispararia, e o buffer acumularia
#: referências ao raw de TODO o ``async for`` — OOM do worker disparado por abrir
#: uma sessão de diagnóstico. O repo tem o caso concreto: backlog de 2,9M
#: eventos com 97,6% descartável.
CAPTURE_BUF_MAX = 100


def _redact_secrets_text(text: str) -> str:
    """Scrub de segredo sobre o TEXTO do wire, não sobre o objeto.

    Aplicar ``_redact`` no objeto antes de formatar mudaria o que o formatter
    produz e destruiria a fidelidade que o selo ``exact`` promete. Aplicar sobre
    o texto preserva o byte formatado e ainda protege o token que alguns kinds
    (webhook, HEC) carregam no próprio corpo.
    """
    try:
        from ..core.logging_config import scrub_secrets_in_value

        return scrub_secrets_in_value(text)
    except Exception:  # noqa: BLE001 — nunca quebra a entrega
        return text


def _flush_capture_buf(
    buf: list,
    org_id: Optional[int],
    vendor: Optional[str],
    integration_id: Optional[int] = None,
    stream: Optional[str] = None,
) -> None:
    """Escreve o buffer de ``received``/``deduped`` e o esvazia. Best-effort.

    Monta um pseudo-envelope ``{_centralops, raw}`` porque nestes dois estágios o
    envelope de verdade não existe (``deduped``) ou acabou de ser construído a
    partir do raw REDUZIDO (``received``) — o valor do registro é justamente o
    raw ANTES da normalização.
    """
    if not buf:
        return
    try:
        by_outcome: Dict[str, list] = {}
        for msg_id, raw, outcome in buf:
            by_outcome.setdefault(outcome, []).append((msg_id, raw))
        for outcome, items in by_outcome.items():
            envs = [
                {
                    "_centralops": {
                        "vendor": vendor,
                        "event_id": mid,
                        "organization_id": org_id,
                        "integration_id": integration_id,
                        "event_type": stream,
                    },
                    "raw": raw,
                }
                for mid, raw in items
            ]
            _capture_sync(
                envs,
                org_id,
                outcome,
                stage=capture_session.STAGE_COLLECTED,
                payload_kind=capture_session.PAYLOAD_VENDOR_RAW,
                event_ids=[mid for mid, _ in items],
            )
    except Exception:  # noqa: BLE001 — captura nunca quebra a coleta
        logger.debug("capture: falha ao gravar o buffer de coleta", exc_info=True)
    finally:
        buf.clear()


async def _capture_delivery_failed(
    batch: list,
    destination_id: Optional[str],
    detail: str,
    *,
    sessions: Optional[list] = None,
) -> None:
    """Atalho do desfecho ``delivery_failed`` (destino ausente, cross-tenant, breaker
    aberto, exceção de envio). Best-effort — nunca levanta nem mascara o erro real."""
    try:
        from .capture_session import OUTCOME_DELIVERY_FAILED

        await _capture_outcome(
            batch,
            _batch_org_id(batch),
            OUTCOME_DELIVERY_FAILED,
            destination_id=destination_id,
            detail=detail,
            sessions=sessions,
        )
    except Exception:  # noqa: BLE001 — captura nunca quebra o dispatch
        logger.debug("capture: falha ao registrar delivery_failed (não-fatal)", exc_info=True)


def _make_quarantine_budget(
    integration_id: Any, platform: Any
) -> Callable[[str, int], bool]:
    """Orçamento de ESCRITA de quarentena por razão, para UM ciclo de coleta.

    Sob uma regressão sistêmica (mapping deletado, customer_id que parou de
    resolver, vendor mudando o schema) TODO evento do ciclo vira quarentena. Sem
    teto isso amplifica a escrita no DB pelo tamanho do backlog inteiro — a mesma
    forma do poison-loop de coletor já vivido em produção (drenar o backlog inteiro
    num run → soft-timeout → rollback → não coleta).

    Teto POR RAZÃO, não orçamento compartilhado: uma enxurrada de
    ``missing_mapping`` não pode consumir o orçamento e esconder o único ``map`` do
    ciclo — cada razão mantém representação diagnóstica. O total fica limitado a
    (nº de razões × teto), que é bounded e pequeno.

    Fail-LOUD ao estourar: loga uma vez por razão por ciclo. Silêncio aqui seria o
    pior caso — o operador veria a fila de quarentena parar de crescer e concluiria
    que o problema cessou, quando na verdade escalou.

    A MÉTRICA fica FORA deste teto, no caller: ``QUARANTINE_TOTAL`` conta o que foi
    quarentenado, não o que coube no orçamento de escrita.

    Fábrica module-level (e não closure inline) para ser testável isoladamente —
    ver ``backend/tests/test_adr0015_quarantine_budget.py``.
    """
    writes: dict[str, int] = {}

    def _ok(kind: str, cap: int) -> bool:
        n = writes.get(kind, 0)
        if n >= cap:
            if n == cap:  # 1ª rejeição desta razão — loga e marca como logada
                writes[kind] = n + 1
                logger.warning(
                    "quarentena: teto de escrita atingido (kind=%s cap=%d "
                    "integration=%s vendor=%s) — eventos seguem NÃO despachados e "
                    "contados na métrica, mas as escritas subsequentes deste ciclo "
                    "são puladas. Teto sistêmico costuma indicar regressão de "
                    "mapping/config, não eventos ruins isolados.",
                    kind, cap, integration_id, platform,
                )
            return False
        writes[kind] = n + 1
        return True

    return _ok


def _account_enrichment_bytes(
    accumulator: Any, envelope: Mapping[str, Any], organization_id: Optional[int]
) -> None:
    """Contabiliza os bytes que o enriquecimento ACRESCENTOU a este evento.

    **Aproximação deliberada, e por quê.** O número exato exigiria serializar o
    envelope antes E depois (2 dumps por evento). Aqui serializa-se apenas a
    SUBÁRVORE escrita — ``_centralops.enrichment`` + ``enrichment_tags`` — o que é
    1 dump sobre alguns bytes em vez de 2 sobre o envelope inteiro. Medido em
    envelopes reais, o enriquecimento de uma regra com 3 saídas acrescenta 177 B
    num envelope de 2.289-7.674 B (2,3%-7,7%); a subárvore responde por ~162 B
    desses, e a diferença é a chave do pai mais separadores. Sub-conta ~8%, na
    direção segura, e custa uma fração do preço da medição exata.

    No-op imediato com ``COST_METERING_ENABLED=false`` (o ``add`` do acumulador
    retorna antes de qualquer alocação), então o custo com metering desligado é
    uma comparação.
    """
    if organization_id is None or not metering.enabled():
        return
    try:
        cc = envelope.get("_centralops") or {}
        enrichment = cc.get("enrichment")
        tags = cc.get("enrichment_tags")
        if enrichment is None and tags is None:
            # Evento NÃO enriquecido não acrescentou byte nenhum. Sem este corte,
            # serializar `{"enrichment":null,"enrichment_tags":null}` cobra 42 B
            # fixos de todo evento do lote — inclusive numa política 100% local,
            # porque o `finally` de `_enrich_remote_batch` chama isto para o lote
            # inteiro. O erro escalaria com o volume TOTAL, não com o enriquecido,
            # num KPI que nasce ligado (COST_METERING_ENABLED=True por default) e
            # que o dry-run, medindo por diff real, reporta como 0 no mesmo evento.
            return
        payload = {"enrichment": enrichment, "enrichment_tags": tags}
        from .output._fastjson import dumps_bytes

        accumulator.add(organization_id, "enrichment", float(len(dumps_bytes(payload))))
    except Exception:  # noqa: BLE001 — metering é best-effort; nunca quebra a coleta
        logger.debug("enrich: falha ao contabilizar bytes acrescentados", exc_info=True)


#: O que uma etapa remota deixa para cada uma das seguintes: dá para ler o cache e abrir
#: a consulta, que termina em segundo plano.
_ENRICH_STAGE_RESERVE_S = 0.05


async def _enrich_remote_batch(
    runtime: Any,
    policy: Any,
    batch: list,
    organization_id: Optional[int],
    integration_id: Optional[int],
    apply_fn: Any,
    stats: Any,
    added_accumulator: Any = None,
) -> None:
    """Seam E2 — enriquecimento REMOTO, no flush do lote (ADR-LOCAL-0002).

    Resolve em BULK as chaves DISTINTAS do lote e aplica o mesmo ``apply`` do seam
    local, só que sobre um mapa já resolvido. Um aplicador, dois seams: o que muda é
    quem preencheu a resolução, nunca como o evento é escrito.

    A economia é o dedup de chaves: 200 eventos do mesmo host colapsam em UMA
    chamada. Sem isso, "bulk" seria um laço com nome melhor.

    No-op imediato quando não há política, não há regra remota, ou o lote está
    vazio — o custo com a feature desligada é uma comparação com None.
    """
    if runtime is None or policy is None or not batch or apply_fn is None:
        return
    try:
        if policy.has_remote:
            from .enrich.contract import EnrichContext
            from .enrich.runtime import FailedResolution

            ctx = EnrichContext(
                organization_id=int(organization_id), integration_id=integration_id
            )
            # O prazo é do LOTE. Cada etapa deixa um pouco para as seguintes: uma
            # primeira sempre lenta não pode impedir que a segunda chegue a consultar.
            deadline = time.monotonic() + runtime.remote_batch_budget_s
            stages = policy.remote_stages()
            for i, rules in enumerate(stages):
                left = max(deadline - time.monotonic(), 0.0)
                after = len(stages) - i - 1
                share = left - min(_ENRICH_STAGE_RESERVE_S * after, left * after / (after + 1))
                try:
                    resolution = await runtime.resolve_remote(
                        policy, batch, ctx, rules=rules, budget_s=share
                    )
                except Exception:  # noqa: BLE001 — fail-open, mas o evento diz isso
                    logger.warning(
                        "enrich: falha na resolução remota do lote — seguindo sem ela",
                        extra={"event": "enrich.remote_batch_failed"},
                        exc_info=True,
                    )
                    resolution = FailedResolution()
                for env in batch:
                    apply_fn(env, rules, resolution, stats)
    except Exception:  # noqa: BLE001 — fail-open: o lote segue sem enriquecimento
        logger.warning(
            "enrich: falha no enriquecimento remoto do lote — seguindo sem ele",
            extra={"event": "enrich.remote_apply_failed"},
            exc_info=True,
        )
    finally:
        # Contabilidade de bytes acrescentados: UMA vez por evento, AQUI, sobre o
        # envelope final. Creditar no seam local e de novo no remoto somaria a
        # parte local duas vezes; medir só o delta do remoto exigiria um dump
        # extra por evento. Fazer no flush resolve os dois: é exato e é 1 dump.
        # No ``finally`` porque um lote que já foi enriquecido localmente tem de
        # ser contabilizado mesmo quando a resolução remota falha.
        if added_accumulator is not None:
            for env in batch:
                _account_enrichment_bytes(added_accumulator, env, organization_id)


async def _quarantine_async(
    *,
    capture_org_id: Optional[int] = None,
    capture_event_id: Optional[str] = None,
    **kwargs: Any,
) -> None:
    """Wrapper que roda o write síncrono em thread auxiliar.

    ``capture_org_id`` NÃO é repassado à quarentena — serve só para o tap de captura
    saber o tenant (vários call-sites não passam ``organization_id`` para a quarentena,
    e mudar isso alteraria as linhas gravadas na tabela). A captura roda DEPOIS do
    write e é best-effort: nunca afeta a quarentena.

    ``capture_event_id`` liga o registro à trajetória do evento. Só os call-sites
    PÓS-envelope o têm; os três PRÉ-envelope não, e forçar um id ali seria
    inventar identidade — o registro fica solto, e essa é a verdade."""
    await asyncio.to_thread(quarantine.send_to_quarantine, **kwargs)
    _org = capture_org_id if capture_org_id is not None else kwargs.get("organization_id")
    if _org is None:
        return
    # Pseudo-envelope: o evento quarentenado morreu ANTES de virar envelope roteável,
    # mas o tap precisa do vendor (filtro da sessão) e do raw ("como entrou").
    from .capture_session import OUTCOME_QUARANTINED

    _pseudo = {
        "_centralops": {
            "vendor": kwargs.get("vendor"),
            "event_type": kwargs.get("event_type"),
            "organization_id": _org,
            "integration_id": kwargs.get("integration_id"),
        },
        "raw": kwargs.get("raw"),
    }
    await _capture_outcome(
        [_pseudo],
        _org,
        OUTCOME_QUARANTINED,
        detail=f"{kwargs.get('error_kind') or 'quarantine'}: {kwargs.get('error_detail') or ''}",
        # Quarentena guarda o raw ÍNTEGRO (pré-normalização) — é por isso que o
        # estágio é ``collected`` e não ``routed``. Sem o rótulo, este registro
        # aparecia na mesma lista que um ``delivered`` pós-redação, e nada dizia
        # que eram normalizações diferentes do mesmo evento.
        stage=capture_session.STAGE_COLLECTED,
        payload_kind=capture_session.PAYLOAD_VENDOR_RAW,
        event_ids=[capture_event_id] if capture_event_id else None,
    )


def _record_source_ingested(integration_id: int, count: int) -> None:
    """Credita ``count`` eventos à série ``obs:source:{id}:ingested`` NO MINUTO
    CORRENTE — chamado a cada flush de lote, não uma vez por ciclo.

    Por que incrementalmente: ``record_counter`` bucketiza pelo relógio da
    CHAMADA. Gravar o total no fim do ciclo atribuía todos os eventos de um ciclo
    de vários minutos ao minuto de encerramento, enquanto os contadores de ROTA
    são escritos por lote, continuamente. Lidas na mesma janela de 5 min do
    /flow, as duas séries ficavam incomparáveis — a rota de drop chegou a exibir
    9.051 ev/min contra 5.999 ev/min de ingestão das fontes que a alimentam.

    Best-effort: ``record_counter`` já engole as próprias exceções; o try extra
    cobre o import. NUNCA afeta a coleta."""
    if count <= 0:
        return
    try:
        from . import observability_store as _obs_src

        _obs_src.record_counter("source", str(integration_id), "ingested", float(count))
    except Exception:  # pragma: no cover — jamais bloqueia a coleta
        pass


async def _suppression_verdicts(
    redis: Any, envelope: dict, suppress_routes: list
) -> "frozenset[str]":
    """Rotas que SUPRIMEM este evento (rate-limit por assinatura, Number-to-Allow).

    Cada ``suppress_route`` (pré-filtrada: ``suppress_key`` + ``allow>0``) cuja
    condição casa é avaliada com o PRÓPRIO contador: acima do limite na janela, o
    ``route_id`` entra no conjunto devolvido; dentro do limite, a 1ª rota que libera
    decora ``_centralops.suppress_count`` (preserva a contagem p/ detecção).

    A supressão vale SÓ para os destinos da rota que suprimiu (ADR-0018 Onda 0): o
    chamador NÃO descarta o evento, passa o conjunto adiante e ``route_batch`` tira o
    evento apenas daquela rota. Antes, a 1ª rota que casava decidia e o evento era
    descartado ANTES do fan-out — sumia de todos os destinos, inclusive do lago.

    **Fail-OPEN:** erro de Redis numa rota → aquela rota não suprime (supressão é
    otimização de custo, jamais correção)."""
    from .routing.engine import event_labels, matches
    from .state.dedupe import claim_suppress, suppress_signature

    labels = event_labels(envelope)
    suppressed: set[str] = set()
    decorated = False
    for r in suppress_routes:
        if not matches(r.condition, labels):
            continue
        try:
            sig = suppress_signature(labels, r.suppress_key)
            if sig is None:
                # Assinatura DEGENERADA (nenhum componente do suppress_key resolveu
                # neste evento): agrupar por ela descartaria 100% do tráfego da rota.
                # Não suprime — ver o fail-safe em suppress_signature.
                logger.warning(
                    "suppress: suppress_key=%r não resolveu NENHUM label na rota %s — "
                    "supressão IGNORADA para este evento (labels disponíveis: %s). "
                    "Corrija a chave da rota: só labels de _centralops são válidos.",
                    r.suppress_key, r.id, sorted(labels),
                )
                continue
            keep, count = await claim_suppress(
                redis, r.id, sig, r.suppress_allow, r.suppress_window_s
            )
        except Exception:  # noqa: BLE001 — fail-open: erro de Redis → entrega
            logger.debug("suppress: claim_suppress falhou (route=%s) — fail-open", r.id, exc_info=True)
            continue
        if not keep:
            suppressed.add(str(r.id))
        elif not decorated:
            envelope.setdefault("_centralops", {})["suppress_count"] = count
            decorated = True
    return frozenset(suppressed)


#: Trava de exclusão mútua por (integração, stream). Ver ``run_collection_once``.
_COLLECT_LOCK_KEY = "collect:lock:{integration_id}:{stream}"
#: Teto do TTL da trava. Cobre o run mais longo possível: o limite real é o
#: ``task_time_limit`` (900s, ver celery_app.py: DISPATCH_RESULT_TIMEOUT 600 <
#: soft 720 < hard 900 < visibility_timeout 3600) + 60s de margem para o worker
#: ser morto sem o ``finally`` rodar. Fica abaixo do visibility_timeout, então uma
#: redelivery legítima após crash duro não fica bloqueada para sempre.
_COLLECT_LOCK_TTL_MAX_SECONDS = 15 * 60 + 60
#: Piso do TTL. Abaixo disto a trava expiraria dentro de um ciclo curto normal e
#: a duplicação voltaria justamente onde ela é mais barata de acontecer.
_COLLECT_LOCK_TTL_MIN_SECONDS = 60


def _collect_lock_ttl_seconds(integration_id: int, stream: str) -> int:
    """TTL da trava proporcional à CADÊNCIA declarada pelo stream.

    Um TTL único penalizava os streams rápidos. Os de PUSH drenam um buffer a
    cada 20s: com TTL fixo de 960s, um worker morto por SIGKILL/OOM deixava a
    trava de pé e o dreno parado por até 16 minutos — enquanto o ciclo real
    dura segundos. Streams de coleta bulk continuam precisando do teto alto.

    Três ciclos de folga: cobre uma execução que atrase o dobro do previsto sem
    liberar a trava para um concorrente, que é exatamente o cenário de backlog.
    Erro de resolução cai no teto — errar para o lado do TTL longo só repete o
    comportamento anterior, enquanto errar para o curto reintroduz a duplicação.
    """
    try:
        from ..db import database as _db
        from ..db import models as _models
        from .registry import get as _registry_get

        with _db.SessionLocal() as _s:
            platform = _s.query(_models.Integration.platform).filter(
                _models.Integration.id == integration_id
            ).scalar()
        if not platform:
            return _COLLECT_LOCK_TTL_MAX_SECONDS
        cadence = int(_registry_get(platform, stream).schedule.total_seconds())
    except Exception:
        return _COLLECT_LOCK_TTL_MAX_SECONDS
    return max(
        _COLLECT_LOCK_TTL_MIN_SECONDS,
        min(cadence * 3, _COLLECT_LOCK_TTL_MAX_SECONDS),
    )

#: Solta a trava só se ela ainda for NOSSA. Sem o compare-and-delete, um ciclo
#: que estourou o TTL apagaria a trava de OUTRO ciclo que já começou.
_RELEASE_IF_MINE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


async def _notify_cycle_committed(
    collector: Optional[Any], integration_id: int, stream: str
) -> None:
    """``on_cycle_committed`` do coletor, sem nunca derrubar um ciclo já gravado.

    Os eventos já saíram e o cursor já está no banco: uma falha no ack só faz a
    fonte reentregar (o dedupe absorve). Propagar aqui viraria o ciclo inteiro
    em erro e o ``except`` regravaria o cursor ANTERIOR por cima do certo.
    """
    if collector is None:
        return
    try:
        await collector.on_cycle_committed()
    except Exception:  # noqa: BLE001
        logger.warning(
            "collect: confirmação de fim de ciclo falhou — a fonte vai reentregar "
            "(integration=%s stream=%s)",
            integration_id, stream, exc_info=True,
        )


async def _notify_cycle_aborted(
    collector: Optional[Any], integration_id: int, stream: str
) -> None:
    """``on_cycle_aborted`` do coletor; best-effort, nunca mascara o erro em voo."""
    if collector is None:
        return
    try:
        await collector.on_cycle_aborted()
    except Exception:  # noqa: BLE001
        logger.warning(
            "collect: devolução à fonte no ciclo com erro falhou "
            "(integration=%s stream=%s)",
            integration_id, stream, exc_info=True,
        )


async def run_collection_once(integration_id: int, stream: str) -> None:
    """Executa um ciclo completo de coleta para (integration_id, stream).

    **Exclusão mútua por (integração, stream).** O agendador dispara na cadência
    do stream sem saber se o ciclo anterior terminou. Quando o ciclo passa a
    demorar mais que a cadência — que é justamente o que acontece sob backlog —
    os runs se empilham. Medido em produção (jul/2026, coletor Wazuh):
    ``schedule=2min`` contra ciclos de ~3,7min produziam **2 a 3 workers lendo o
    MESMO cursor e buscando as MESMAS 10.000 linhas**, terminando com 34ms de
    diferença. O cursor avançava uma vez só; o resto era trabalho jogado fora
    competindo pelos mesmos shards do Indexer — o que deixava o ciclo ainda mais
    lento e realimentava o empilhamento.

    A trava é *best-effort por design*: sem Redis (dev/teste) o ciclo roda como
    antes. Perder a trava degrada para o comportamento anterior, nunca para
    perda de dado — o cursor continua sendo a fonte da verdade e a dedupe
    absorve a borda re-buscada.

    Abre o span RAIZ ``collect.cycle`` do trace distribuído; o produce no tópico
    raw roda dentro dele. No-op quando OTEL_ENABLED off.
    """
    import uuid as _uuid

    from . import tracing
    from .celery_app import get_worker_redis

    lock_key = _COLLECT_LOCK_KEY.format(integration_id=integration_id, stream=stream)
    token = _uuid.uuid4().hex
    lock_redis = None
    acquired = False
    try:
        try:
            lock_redis = get_worker_redis()
            _ttl = _collect_lock_ttl_seconds(integration_id, stream)
            acquired = bool(await lock_redis.set(lock_key, token, nx=True, ex=_ttl))
        except Exception:
            # Redis indisponível: NÃO bloqueia a coleta. Sem trava o pior caso é o
            # comportamento que já existia (trabalho duplicado), enquanto abortar
            # aqui pararia a ingestão por uma dependência de otimização.
            logger.warning(
                "collect: trava indisponível (integration=%s stream=%s) — segue sem ela",
                integration_id, stream, exc_info=True,
            )
            # A conexão pode ter ABERTO e só o SET ter falhado (réplica READONLY,
            # failover, cluster em resync). Fechar aqui é obrigatório: o ``finally``
            # pula o bloco quando ``lock_redis`` vira None, e um cliente por ciclo
            # descartado sem ``aclose()`` vaza pool a cada 2 minutos, por stream.
            if lock_redis is not None:
                try:
                    await lock_redis.aclose()
                except Exception:  # pragma: no cover — best-effort
                    pass
            acquired = True
            lock_redis = None

        if not acquired:
            # Já há um ciclo deste (integração, stream) rodando. Sair é o
            # comportamento correto: o ciclo em curso avança o cursor e o próximo
            # tick retoma de onde ele parar.
            COLLECT_SKIPPED_LOCKED.labels(
                integration_id=str(integration_id), stream=stream
            ).inc()
            logger.info(
                "collect: ciclo anterior ainda em execução — pulando "
                "(integration=%s stream=%s)",
                integration_id, stream,
            )
            return

        with tracing.span(
            "collect.cycle",
            **{
                "centralops.integration_id": integration_id,
                "centralops.stream": stream,
            },
        ):
            await _run_collection_once(integration_id, stream)
    finally:
        if lock_redis is not None:
            try:
                await lock_redis.eval(_RELEASE_IF_MINE_LUA, 1, lock_key, token)
            except Exception:  # pragma: no cover — best-effort; o TTL cobre
                logger.warning("collect: falha ao soltar a trava %s", lock_key, exc_info=True)
            try:
                await lock_redis.aclose()
            except Exception:  # pragma: no cover
                pass


@dataclass
class _CycleIntegration:
    """O que os dois estágios leem da integração, carregado 1× por ciclo/lote."""

    integration: Any  # ORM expurgado da sessão (só leitura)
    platform: str
    organization_id: Optional[int]
    organization_name: Optional[str]
    organization_slug: Optional[str]
    data_geography: Optional[str]


def _load_cycle_integration(
    integration_id: int, stream: str, *, skip_paused: bool = False
) -> Optional[_CycleIntegration]:
    """Carrega a integração ATIVA e coletável, ou None (o motivo vai ao log).

    ``skip_paused=True`` só no CICLO DE COLETA agendado: a pausa
    (``integration.pause``) interrompe a busca no fornecedor, não o
    processamento do que já foi coletado (o processor do dataplane segue
    drenando o raw) nem um backfill pedido explicitamente.

    Session efêmera, fechada antes de qualquer I/O de coleta."""
    with database.SessionLocal() as db:
        integration = db.scalar(
            select(models.Integration)
            .where(models.Integration.id == integration_id)
            .options(selectinload(models.Integration.organization))
        )
        if not integration or not integration.is_active:
            logger.warning(
                "integration inativa ou inexistente",
                extra={
                    "event": "collection.skip_inactive",
                    "integration_id": integration_id,
                },
            )
            return None
        # Coleta PAUSADA (``integration.pause``): sai aqui, antes de qualquer I/O
        # e antes de ler/gravar cursor — retomar continua exatamente do ponto. A
        # entrada do Beat continua registrada; o tick só bate e volta.
        # ``is True``: a coluna é Boolean NOT NULL; um valor truthy que não seja
        # o booleano (ex.: dublê de teste sem o atributo) não pode pausar a coleta.
        if skip_paused and getattr(integration, "collection_paused", False) is True:
            logger.info(
                "collection: integração pausada — ciclo pulado integration_id=%s stream=%s",
                integration_id,
                stream,
                extra={
                    "event": "collection.skip_paused",
                    "integration_id": integration_id,
                    "stream": stream,
                },
            )
            return None
        # Partner/Organization são agregadores — não possuem streams
        # tenant-scoped (alerts/cases/detections). Defesa-em-profundidade:
        # mesmo que um caller upstream falhe em checar kind, esta guarda
        # impede coleta acidental de dados cruzados.
        if integration.kind in ("partner", "organization"):
            logger.info(
                "collection: pulando partner/org integration_id=%s kind=%s stream=%s",
                integration_id,
                integration.kind,
                stream,
                extra={
                    "event": "collection.skip_partner_org",
                    "integration_id": integration_id,
                    "stream": stream,
                },
            )
            return None
        org = integration.organization
        view = _CycleIntegration(
            integration=integration,
            platform=integration.platform,
            organization_id=integration.organization_id,
            organization_name=org.name if org is not None else None,
            # Slug, não nome, é o que serve de RÓTULO estável no destino.
            # ``name`` é editável pelo operador e um rename mudaria o rótulo de
            # todo evento novo, partindo o histórico do lado do consumidor sem
            # aviso. O slug é único, indexado e não muda por renomeação de
            # fachada. Ver ``row_fields_from`` em ``output/payload_shape.py``.
            organization_slug=org.slug if org is not None else None,
            # data_geography da integração (Sophos dataRegion ou
            # campo manual). Propagada no envelope para enforcement de residência.
            data_geography=getattr(integration, "data_geography", None),
        )
        db.expunge(integration)
    return view


def _registration_for(platform: str, stream: str) -> Optional[Any]:
    if not registry_has(platform, stream):
        logger.error(
            "collector não registrado",
            extra={
                "event": "collection.unregistered_collector",
                "platform": platform,
                "stream": stream,
            },
        )
        return None
    return registry_get(platform, stream)


def _resolve_message_id(collector: Any, raw_event: Dict[str, Any]) -> str:
    """Id de dedupe do evento: o nativo do vendor, ou o hash do conteúdo."""
    return collector.extract_message_id(raw_event) or compute_message_id(raw_event)


async def _raise_vendor_auth_error(
    exc: "aiohttp.ClientResponseError", redis: Any, integration_id: int, stream: str, platform: str
) -> None:
    # Recovery de 401 in-flight: invalida cache OAuth e propaga
    # como ``VendorAuthError`` para o retry do Celery pegar token
    # fresco. Sem isso, um token velho fica no cache do Redis até
    # expirar o TTL (~1h) e causa 401 contínuo.
    if exc.status == 401:
        logger.warning(
            "vendor retornou 401; invalidando cache OAuth",
            extra={
                "event": "collection.vendor_auth_error",
                "integration_id": integration_id,
                "stream": stream,
            },
        )
        try:
            await invalidate_token(redis, integration_id)
        except Exception:  # pragma: no cover
            logger.exception("pipeline: falha ao invalidar cache oauth")
        raise VendorAuthError(integration_id, platform) from exc
    raise exc


async def _commit_cycle(
    cursor_store: CursorStore,
    collector_cls: Any,
    ctx: CollectorContext,
    collector: Any,
    integration_id: int,
    stream: str,
    events_count: int,
    *,
    cursor_before: Optional[Dict[str, Any]] = None,
    heals: Optional[list] = None,
) -> bool:
    """Fim de ciclo sem exceção: grava o cursor e só então confirma à fonte.

    A série obs:source:{id}:ingested é gravada INCREMENTALMENTE, junto de
    cada flush de lote, para cair no minuto em que o evento realmente fluiu —
    não há gravação de total aqui, que era o que deslocava um ciclo inteiro
    para o minuto de encerramento.

    **Sem exceção não quer dizer sem problema.** Um coletor que cura o mesmo 4xx
    a cada ciclo, ou relê a mesma janela, termina "bem" para sempre sem sair do
    lugar (``progress.py``). Quando o detector reconhece isso, o cursor que o
    coletor devolveu É gravado — ele é o certo, voltar ao ``cursor_before``
    traria de volta o token morto —, mas como FALHA: ``last_error`` preenchido e
    ``consecutive_failures`` contando, que é o que a Saúde do Pipeline lê.
    Devolve ``True`` nesse caso."""
    stall_error = await _assess_progress(
        cursor_store, collector_cls, ctx, integration_id, stream, events_count,
        cursor_before=cursor_before, heals=heals or [],
    )
    # ── 5. Persiste cursor final (RF02) ───────────────────────────
    # Atraso REAL do stream: até onde o cursor consumiu na linha do tempo do
    # FORNECEDOR. Só o coletor sabe traduzir o cursor (que é opaco ao core);
    # ``watermark_at`` devolve None quando o cursor não é temporal, e aí o
    # indicador é omitido em vez de inventado.
    _watermark = None
    try:
        _watermark = collector_cls.watermark_at(ctx.cursor)
    except Exception:  # pragma: no cover — nunca derruba o ciclo por métrica
        logger.warning(
            "collect: watermark_at falhou (integration=%s stream=%s)",
            integration_id, stream, exc_info=True,
        )
    await cursor_store.save(
        integration_id,
        stream,
        ctx.cursor or {},
        events_collected=events_count,
        error=stall_error,
        watermark_at=_watermark,
        last_run_capped=bool(ctx.hit_cycle_cap),
    )
    CURSOR_LAG.labels(
        integration_id=str(integration_id), stream=stream
    ).set(0.0)
    if _watermark is not None:
        WATERMARK_LAG.labels(
            integration_id=str(integration_id), stream=stream
        ).set(max((datetime.utcnow() - _watermark).total_seconds(), 0.0))
        # O mesmo watermark como INSTANTE: o gauge de atraso acima só é regravado
        # quando um ciclo termina, então congela justamente no caso que importa.
        WATERMARK_TIMESTAMP.labels(
            integration_id=str(integration_id), stream=stream
        ).set(_epoch_seconds(_watermark))
    if stall_error:
        logger.error(
            "collection sem progresso: %s",
            stall_error,
            extra={
                "event": "collection.stalled",
                "integration_id": integration_id,
                "stream": stream,
                "events_count": events_count,
            },
        )
    else:
        logger.info(
            "collection ok",
            extra={
                "event": "collection.complete",
                "integration_id": integration_id,
                "stream": stream,
                "events_count": events_count,
            },
        )
    # Por último: só depois do cursor gravado a fonte pode esquecer o que
    # entregou (ack). Antes disso, uma falha deixaria a fila sem o evento e o
    # cursor sem a posição. Vale também para o ciclo sem progresso: o que ele
    # emitiu foi despachado, e o cursor gravado é o curado.
    await _notify_cycle_committed(collector, integration_id, stream)
    return stall_error is not None


async def _assess_progress(
    cursor_store: CursorStore,
    collector_cls: Any,
    ctx: CollectorContext,
    integration_id: int,
    stream: str,
    events_count: int,
    *,
    cursor_before: Optional[Dict[str, Any]],
    heals: list,
) -> Optional[str]:
    """Consulta o detector de ciclo sem progresso. Nunca derruba o ciclo: na
    dúvida (Redis fora, watermark ilegível), devolve ``None`` e o ciclo segue
    como sempre foi gravado."""
    try:
        def _wm(cursor: Optional[Dict[str, Any]]) -> Optional[datetime]:
            try:
                return collector_cls.watermark_at(cursor)
            except Exception:  # noqa: BLE001 — watermark é métrica, não contrato
                return None

        state = await progress.load_state(cursor_store.redis, integration_id, stream)
        state, error = progress.assess_cycle(
            state,
            cursor_before=cursor_before,
            cursor_after=ctx.cursor,
            watermark_before=_wm(cursor_before),
            watermark_after=_wm(ctx.cursor),
            events=events_count,
            heals=heals,
            capped=bool(ctx.hit_cycle_cap),
        )
        await progress.save_state(cursor_store.redis, integration_id, stream, state)
        return error
    except Exception:  # pragma: no cover — o detector nunca derruba a coleta
        logger.warning(
            "collect: detector de progresso falhou (integration=%s stream=%s)",
            integration_id, stream, exc_info=True,
        )
        return None


def _epoch_seconds(moment: datetime) -> float:
    """Epoch de um ``datetime`` UTC (naive, como o ``watermark_at`` devolve, ou
    aware)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _record_cycle_outcome(
    view: "_CycleIntegration",
    registration: Any,
    integration_id: int,
    stream: str,
    outcome: str,
    started: float,
) -> None:
    """Métricas de fim de ciclo. Nunca derruba o ciclo: é só telemetria."""
    try:
        vendor = view.platform
        labels = {
            "vendor": vendor, "integration_id": str(integration_id), "stream": stream,
        }
        CYCLES_TOTAL.labels(outcome=outcome, **labels).inc()
        CYCLE_SECONDS.labels(**labels).inc(max(time.monotonic() - started, 0.0))
        cadence = getattr(registration, "schedule", None)
        if cadence is not None:
            STREAM_CADENCE.labels(vendor=vendor, stream=stream).set(
                cadence.total_seconds()
            )
        INTEGRATION_INFO.labels(
            integration_id=str(integration_id),
            vendor=vendor,
            integration_name=str(getattr(view.integration, "name", "") or ""),
            organization_name=str(view.organization_name or ""),
        ).set(1)
    except Exception:  # pragma: no cover — telemetria nunca derruba coleta
        logger.debug("collect: falha ao registrar métricas do ciclo", exc_info=True)


async def _fail_cycle(
    exc: BaseException,
    cursor_store: CursorStore,
    cursor_before: Optional[Dict[str, Any]],
    collector: Optional[Any],
    integration_id: int,
    stream: str,
) -> None:
    """Ciclo com erro: o cursor NÃO avança (o retry re-busca) e a fonte de fila
    é avisada para não confirmar. Best-effort: nada aqui mascara o erro original,
    que o chamador re-lança."""
    logger.exception(
        "collection falhou",
        extra={
            "event": "collection.error",
            "integration_id": integration_id,
            "stream": stream,
        },
    )
    try:
        await cursor_store.save(
            integration_id,
            stream,
            cursor_before or {},
            events_collected=0,
            error=str(exc)[:1000],
        )
    except Exception:  # pragma: no cover
        logger.exception("collection: falha ao persistir cursor de erro")
    await _notify_cycle_aborted(collector, integration_id, stream)


def _ocsf_verdicts(batch: list[Dict[str, Any]]) -> Dict[str, int]:
    """``{motivo: eventos}`` do lote, lido da etiqueta que a validação deixou no
    envelope. Vazio com a validação desligada (não há etiqueta)."""
    verdicts: Dict[str, int] = {}
    for envelope in batch:
        cc = envelope.get("_centralops") or {}
        if "ocsf_valid" in cc:
            reason = cc.get("ocsf_reason") or ocsf_validator.REASON_OK
            verdicts[reason] = verdicts.get(reason, 0) + 1
    return verdicts


class StreamProcessor:
    """Estágio de PROCESSAMENTO de um (integração, stream) — ADR-0018 Onda 3.

    Tudo o que vem depois da coleta: dedupe, normalização, validação OCSF,
    supressão, enriquecimento, classificação em voo, roteamento e hand-off ao
    data-plane. Antes vivia dentro de ``_run_collection_once``; agora o ciclo
    inline e o papel ``processor`` (tópico raw) chamam o MESMO código, sem cópia.

    Uso: ``open`` → ``load_mapping`` → ``process`` por evento → ``flush`` →
    ``close`` num ``finally`` (sempre, inclusive em erro).

    Todo estado por lote é atributo criado no ``__init__``, ANTES de qualquer I/O.
    É a mesma invariante que o ciclo mantinha inicializando os nomes antes do
    ``try``: o ``close`` os referencia mesmo quando a falha é anterior à carga
    (banco fora do ar), e um nome inexistente ali MASCARARIA o erro original
    (incidente jul/2026; ``test_early_db_failure_reraises_original_error``).
    """

    def __init__(
        self,
        integration_id: int,
        stream: str,
        redis: Any,
        dedupe: Any,
        historical: bool = False,
    ) -> None:
        self.integration_id = integration_id
        self.stream = stream
        self.redis = redis
        # Backfill (ADR-0018 Onda 3d): o lote é PASSADO. A classificação em voo
        # roda igual, mas o flush não grava o batimento da ausência — quem diz
        # "estou olhando a fonte agora" é só o processamento ao vivo.
        self._historical = historical
        # Janela de dedupe em memória da partição do raw (ADR-0018 Onda 3c):
        # claim, liquidação e devolução sem I/O. A chave Redis por evento com TTL
        # de 24 h e o conjunto de pendentes saíram na Onda 5.
        self._dedupe = dedupe
        self.events_count = 0
        # ADR-0015 Fase 2 — compensação de claim de dedupe. Guarda apenas o
        # NÃO-LIQUIDADO: cada id sai do conjunto assim que ``_enqueue_dispatch``
        # retorna (hand-off durável feito); o ``close`` devolve o resto à janela,
        # senão a reentrega do Kafka o descartaria como "duplicado" — perda
        # silenciosa. Memória limitada a ~``collector_batch_size``.
        self.unsettled_claims: set[str] = set()
        # Contagem diária do que NÃO saiu (dia UTC → [quarentena, descarte]). Só
        # vale quando o lote termina bem (``finish``): no lote que falha, o retry
        # passa de novo por estes eventos.
        self._rejected_counts: Dict[Any, list[int]] = {}
        # Vereditos OCSF dos retidos (dia UTC → {motivo: eventos}); os que saem são
        # contados no flush, pela etiqueta do próprio envelope.
        self._rejected_ocsf: Dict[Any, Dict[str, int]] = {}
        self.batch_msg_ids: list[str] = []
        # Buffer PARALELO ao ``batch``, para os desfechos de coleta (received/deduped).
        # Não pode ser o próprio ``batch``: o dedupe sai antes dele, e um evento
        # deduplicado nunca chega lá.
        self.capture_buf: list = []
        # Contexto do flush, resolvido só depois de carregar a integração.
        self.capture_ctx: Dict[str, Any] = {"org_id": None, "vendor": None}
        # metering IN batched (ADR-0011): acumula (eventos, bytes) por
        # (org, integração) e faz flush a cada 500 eventos/15s — o record_in
        # por-evento fazia 4 pipelines Redis SÍNCRONOS por evento e bloqueava o
        # event loop (~0,8ms/evento). O ``close`` faz o flush FINAL best-effort
        # mesmo em exceção/soft-timeout, sem mascarar o erro original.
        self._metering_in = metering.InVolumeAccumulator()
        # ADR-0015 Fase 1 — classificação em voo.
        self._inflight_rules = _EMPTY_RULESET
        self._inflight_acc = None
        self._inflight_logged = False
        self._inflight_org_id: Optional[int] = None
        # ADR-LOCAL-0002 — enriquecimento. O guard de posição em
        # ``tests/test_adr_local_0002_enrich.py`` exige estes nomes no __init__.
        self._enrich_policy = None
        self._enrich_local_res = None
        self._enrich_stats = None
        self._enrich_runtime = None
        self._enrich_apply = None
        self._emit_enrich_stats = None
        # Contabilidade dos bytes ACRESCENTADOS (ADR-LOCAL-0002, Fase 0). Sem ela
        # o enriquecimento derruba ``reduction_pct`` sem nenhum termo que
        # explique a piora.
        self._metering_added = metering.AddedVolumeAccumulator()
        # Efeitos colaterais por evento que viraram UMA gravação por lote
        # (ADR-0018 Onda 3c): bytes evitados pelo trim, amostras do reservoir
        # e amostras de drift.
        self._metering_saved = metering.SavedVolumeAccumulator()
        self._samples: list[Dict[str, Any]] = []
        self._drift_buf: list[Dict[str, Any]] = []
        self.organization_id: Optional[int] = None
        self.platform: Optional[str] = None
        self.integration: Optional[Any] = None
        self.registration: Optional[Any] = None
        self.collector_cls: Optional[Any] = None
        self.event_type: Optional[str] = None
        self.config: Optional[Any] = None
        self.mapping_current: Optional[Any] = None
        # ── Lote em montagem ──────────────────────────────────────────
        self.batch: list[Dict[str, Any]] = []
        # Veredito de supressão POR ROTA do lote corrente: event_id → rotas que
        # o suprimiram. Viaja até o route_batch (ADR-0018 Onda 0).
        self.batch_suppressed: Dict[str, "frozenset[str]"] = {}
        self.last_flush = time.monotonic()

    async def open(self) -> bool:
        """Carrega a integração e as regras do lote (rotas, OCSF, supressão,
        classificação em voo, enriquecimento). False = nada a processar:
        integração inativa/agregadora ou coletor não registrado."""
        integration_id, stream, redis = self.integration_id, self.stream, self.redis
        # ── 1. Carrega Integration (session efêmera) ──────────────────
        # No processor, cada leitura de configuração deste método passa pelo
        # snapshot com last-known-good (``config_snapshot``, ADR-0018 Onda 3b):
        # servida da memória dentro do TTL e, com o banco fora, a última versão
        # boa. Sem snapshot ativo (ciclo inline) é a leitura direta de sempre.
        view = config_snapshot.read(
            "integration", (integration_id, stream),
            lambda: _load_cycle_integration(integration_id, stream),
        )
        if view is None:
            return False
        self.integration = view.integration
        platform = self.platform = view.platform
        organization_id = self.organization_id = view.organization_id
        self.capture_ctx["org_id"] = organization_id
        self.capture_ctx["vendor"] = platform
        self.organization_name = view.organization_name
        self.organization_slug = view.organization_slug
        self.integration_data_geography = view.data_geography
        # ``customer_id`` do envelope é o ``Organization.id``
        # INTERNO — a entrega de eventos NÃO depende mais da identidade do
        # IRIS. O mapeamento Organization → customer id externo (IRIS/SOAR)
        # vive em ``destination_customer_mappings`` e é resolvido só na borda
        # do connector daquele destino. Sem org → None → quarentena legítima
        # (evento sem tenant), não mais "missing IRIS id".
        self.envelope_customer_id: Optional[int] = organization_id

        # resolve as rotas UMA vez por ciclo OFF do event
        # loop (a query sync nunca bloqueia a coleta). O ciclo é mono-tenant
        # (uma integração), então ``organization_id`` é autoritativo. Roteamento
        # é o único modelo: sem rotas extras, tudo cai no destino default.
        # FAIL-CLOSED: rota quebrada ou banco fora levanta ``RoutingUnavailable``
        # AQUI, antes de reivindicar qualquer evento — o ciclo falha visível e
        # re-tenta, nada sai sem as regras (ADR-0018 Onda 0).
        dispatch_routes: list[Any] = await asyncio.to_thread(
            config_snapshot.read, "routes", organization_id,
            lambda: _load_routes_for_org(organization_id),
        )
        self.dispatch_routes = dispatch_routes

        # resolve a política de enforcement OCSF UMA vez por ciclo
        # (o ciclo é mono-tenant → org fixa; espelha _load_routes_for_org). No-op quando
        # a validação está OFF. Fail-safe interno → default global (tag_and_pass).
        self._ocsf_enforcement: Optional[str] = (
            await asyncio.to_thread(
                config_snapshot.read, "ocsf_enforcement", organization_id,
                lambda: ocsf_policy.resolve_enforcement_mode(organization_id, strict=True),
                lambda: ocsf_policy.resolve_enforcement_mode(organization_id),
            )
            if settings.OCSF_VALIDATION_ENABLED
            else None
        )
        # ── Orçamento de ESCRITA de quarentena por ciclo (ADR-0015, Fase 0) ──
        #
        # Sob uma regressão sistêmica (mapping deletado, customer_id que parou de
        # resolver, vendor mudando o schema) TODO evento do ciclo vira quarentena.
        # Sem teto isso amplifica a escrita no DB pelo tamanho do backlog inteiro —
        # a mesma forma do poison-loop de coletor já vivido em produção (drenar o
        # backlog inteiro num run → soft-timeout → rollback → não coleta).
        # Antes desta ADR só o caminho de validate-OCSF tinha teto; os quatro
        # restantes (missing-mapping, map ×2, missing-customer-id) não tinham.
        #
        # Teto POR RAZÃO, não orçamento compartilhado: uma enxurrada de
        # ``missing_mapping`` não pode consumir o orçamento e esconder o único
        # ``map`` do ciclo — cada razão mantém representação diagnóstica. O total
        # fica limitado a (nº de razões × teto), que é bounded e pequeno.
        self._quarantine_budget_ok = _make_quarantine_budget(integration_id, platform)

        # pré-filtra as rotas com supressão CONFIGURADA (uma vez por
        # ciclo). Gated pelas flags: sem elas, lista vazia → o check por-evento é pulado
        # (hot path byte-idêntico). Só reduz se também estiver medindo (COST_METERING).
        #
        # FAIL-SAFE DE DETECÇÃO: rota com ``protect_detection=True`` (o default) é
        # EXCLUÍDA da supressão, exatamente como já acontece no sampling
        # (``_should_sample_out``, routing/engine.py) e no descarte do raw
        # (``drop_raw``). A supressão era a ÚNICA alavanca de redução que ignorava a
        # proteção: uma rota marcada como "alimenta detecção" seguia descartando
        # evento em silêncio. A UI desabilita os campos quando a proteção está ligada,
        # o que dava falsa segurança — qualquer rota com ``suppress_allow`` já gravado
        # e protegida depois (ou editada via API/MCP/seed) continuava suprimindo.
        self._suppress_routes = (
            [
                r for r in dispatch_routes
                if getattr(r, "suppress_key", None)
                and int(getattr(r, "suppress_allow", 0) or 0) > 0
                and not getattr(r, "protect_detection", True)
            ]
            if (settings.REDUCTION_SUPPRESS_ENABLED and settings.COST_METERING_ENABLED)
            else []
        )

        # ── Classificação em voo (ADR-0015 Fase 1) ───────────────────────
        # Carga e compilação 1x por ciclo, OFF-LOOP (não há sessão de DB aberta
        # no laço de eventos). Fail-safe para ruleset vazio — um problema aqui
        # nunca pode impedir a COLETA, que é o produto que se vende.
        #
        # NB: estes imports são de função, mas NÃO são condicionais — o módulo é
        # resolvido em todo ciclo, com ou sem regras. O custo é um lookup em
        # ``sys.modules``; o que a ausência de regras economiza é a avaliação por
        # evento, não o import.
        from .inflight import runtime as _inflight_runtime
        from .inflight.matcher import evaluate_ruleset
        from .inflight.runtime import InflightAccumulator

        self._evaluate_ruleset = evaluate_ruleset
        self._inflight_org_id = organization_id
        self._inflight_rules = await asyncio.to_thread(
            config_snapshot.read, "inflight_rules", organization_id,
            lambda: _inflight_runtime.load_inflight_rules_for_org(organization_id, strict=True),
            lambda: _inflight_runtime.load_inflight_rules_for_org(organization_id),
        )
        # Instanciado SÓ quando há regra: com a tupla vazia o hot path fica
        # byte-idêntico ao anterior (R2) e o flush é curto-circuitado.
        self._inflight_acc = InflightAccumulator() if self._inflight_rules.rules else None
        if self._inflight_acc is not None and self._historical:
            self._inflight_acc.heartbeat = False
        # Ausência (ADR-0016): o flush precisa saber quais regras de ausência
        # foram CARREGADAS, e não só quais casaram — o batimento do observador
        # (``meta.last_cycle``) sai mesmo num ciclo com zero matches.
        if self._inflight_acc is not None:
            self._inflight_acc.note_rules(self._inflight_rules.rules)

        # ── Enriquecimento em stream (ADR-LOCAL-0002) ───────────────────────
        # Mesma disciplina dos três irmãos acima: carga 1x por ciclo, OFF do
        # event loop, fail-safe para None.
        #
        # CUSTO COM A FEATURE DESLIGADA. O LAÇO POR EVENTO fica byte-idêntico:
        # nenhum objeto instanciado, nenhuma chamada nova, e os call-sites seguem
        # guardados por ``is not None``. Nenhuma sessão de banco é aberta com a
        # flag off — a resolução do snapshot é um lookup em dicionário enquanto o
        # memo do processo está quente (5 s) e um GET no Redis quando não está.
        #
        # Os nomes já foram inicializados no ``__init__``: o ``close`` e os
        # flushes os referenciam, e uma falha antes daqui os deixaria ausentes.
        _enrich_tables: dict = {}
        # A flag e os tetos vêm do snapshot (``enrichment_config``, editável no
        # console), com o ``.env`` como seed e fallback.
        # Import tardio, como todo o resto do enriquecimento neste arquivo: com o
        # módulo já carregado é um lookup em ``sys.modules``, e mantém o pacote
        # fora do import-time do pipeline.
        from .enrich.config_loader import get_enrichment_config

        _enrich_cfg = await get_enrichment_config(redis)
        if _enrich_cfg.enabled and organization_id is not None:
            from .enrich import enrichers as _enrich_plugins  # noqa: F401 (registro)
            from .enrich.applier import ApplyStats as _ApplyStats
            from .enrich.applier import apply as _enrich_apply
            from .enrich.contract import EnrichContext as _EnrichContext
            from .enrich.shared import ACTIVE as _enrich_shared
            from .enrich.runtime import (
                EnrichRuntime as _EnrichRuntime,
                TableResolution as _TableResolution,
                emit_apply_stats as _emit_enrich_stats,
                load_policy_for_org as _load_enrich_policy,
            )

            self._enrich_apply = _enrich_apply
            self._emit_enrich_stats = _emit_enrich_stats
            self._enrich_policy = await asyncio.to_thread(
                config_snapshot.read, "enrichment_policy", organization_id,
                lambda: _load_enrich_policy(organization_id, enabled=True, strict=True),
                lambda: _load_enrich_policy(organization_id, enabled=True),
            )
            if self._enrich_policy is not None and self._enrich_policy.rules:
                self._enrich_runtime = _EnrichRuntime(
                    max_table_bytes=_enrich_cfg.max_table_bytes,
                    lru_bytes=_enrich_cfg.lru_bytes,
                    config=_enrich_cfg,
                    shared=_enrich_shared.get(),
                )
                # Mecaniza a invariante mono-tenant — toda a conta de memória do
                # enriquecimento local depende dela.
                self._enrich_runtime.begin_cycle(organization_id)
                _enrich_ctx = _EnrichContext(
                    organization_id=organization_id,
                    integration_id=integration_id,
                )
                _enrich_tables = await self._enrich_runtime.load_tables(
                    self._enrich_policy, _enrich_ctx
                )
                self._enrich_local_res = _TableResolution(
                    _enrich_tables,
                    failed_rules=[
                        r.rule_id
                        for r in self._enrich_policy.local_rules()
                        if r.rule_id not in _enrich_tables
                    ],
                )
                self._enrich_stats = _ApplyStats()
            else:
                self._enrich_policy = None

        registration = _registration_for(platform, stream)
        if registration is None:
            return False
        self.registration = registration
        self.collector_cls = registration.collector_cls
        self.event_type = self.collector_cls.event_type
        return True

    async def load_mapping(self) -> None:
        """── 3. Carrega config + mapping atual ──"""
        self.config = await get_collector_config(self.redis)
        platform, event_type = self.platform, self.event_type
        self.mapping_current = await asyncio.to_thread(
            config_snapshot.read, "mapping", (platform, event_type),
            lambda: _load_current_mapping(platform, event_type),
        )

    async def process(self, raw_event: Dict[str, Any], msg_id: str) -> None:
        """Um evento: dedupe → normalização → OCSF → supressão → enriquecimento →
        classificação → lote. Lote cheio (tamanho ou tempo) sai no ``flush``."""
        # Nomes locais, iguais aos do ciclo de onde este corpo veio: o texto por
        # evento fica idêntico e o custo é uma leitura de atributo por nome.
        redis = self.redis
        integration_id = self.integration_id
        stream = self.stream
        platform = self.platform
        organization_id = self.organization_id
        organization_name = self.organization_name
        organization_slug = self.organization_slug
        integration_data_geography = self.integration_data_geography
        envelope_customer_id = self.envelope_customer_id
        event_type = self.event_type
        config = self.config
        mapping_current = self.mapping_current
        capture_buf = self.capture_buf
        unsettled_claims = self.unsettled_claims
        _quarantine_budget_ok = self._quarantine_budget_ok
        _ocsf_enforcement = self._ocsf_enforcement
        _suppress_routes = self._suppress_routes
        batch_suppressed = self.batch_suppressed
        _metering_in = self._metering_in
        _enrich_local_res = self._enrich_local_res
        _enrich_apply = self._enrich_apply
        _enrich_policy = self._enrich_policy
        _enrich_stats = self._enrich_stats
        _inflight_acc = self._inflight_acc
        _inflight_rules = self._inflight_rules
        evaluate_ruleset = self._evaluate_ruleset
        # RNF07 — idempotência. Aplicada SOBRE o raw, antes
        # da normalização, para evitar reprocessar evento
        # já visto mesmo que o mapping tenha mudado. Janela da partição.
        if not self._dedupe.claim(integration_id, msg_id) and not (
            self._dedupe.reclaim_rejected(integration_id, msg_id, self._rejection_rules())
        ):
            DEDUPE_DROPS.labels(vendor=platform, stream=stream).inc()
            # TAP DE DEDUPE. Antes disto o evento sumia SEM registro
            # nenhum: o ``continue`` acontece antes de qualquer tap e
            # antes do envelope existir. É a causa nº1 de "meu evento
            # não apareceu" e era estruturalmente invisível.
            if not likely_no_session(organization_id):
                capture_buf.append(
                    (msg_id, raw_event, capture_session.OUTCOME_DEDUPED)
                )
                if len(capture_buf) >= CAPTURE_BUF_MAX:
                    _flush_capture_buf(
                        capture_buf, organization_id, platform,
                        integration_id, stream,
                    )
            return
        unsettled_claims.add(msg_id)

        # RF3.7 — sample reservoir alimenta dry-run da UI. Acumulado no lote e
        # gravado num pipeline só no ``flush`` (ADR-0018 Onda 3c): antes era
        # um pipeline Redis por evento, agendado com ensure_future.
        self._samples.append(raw_event)
        if len(self._samples) > 2 * sample_reservoir.DEFAULT_CAPACITY:
            # Só os mais novos chegam ao ring buffer; o resto nem é guardado.
            del self._samples[: -sample_reservoir.DEFAULT_CAPACITY]

        # metering de volume IN (eventos/bytes que
        # entraram, pós-dedupe), BATCHED: acumula localmente e grava
        # no Redis 1×/500 eventos ou 15s (flush final no finally do
        # ciclo). No-op imediato quando COST_METERING_ENABLED off —
        # sem serialização extra; nunca dropa nem afeta a coleta.
        _metering_in.add(organization_id, integration_id, raw_event)

        # ── Normalização ──────────────────────────────────
        if mapping_current is None:
            # Mapping ainda não configurado para este event_type.
            # Vai pra quarentena com kind explícito.
            # Métrica SEMPRE (fidelidade); escrita sob orçamento.
            QUARANTINE_TOTAL.labels(
                vendor=platform,
                event_type=event_type,
                error_kind=quarantine.ERROR_KIND_MISSING_MAPPING,
            ).inc()
            self._count_rejected(quarantined=1)
            if _quarantine_budget_ok(
                quarantine.ERROR_KIND_MISSING_MAPPING,
                settings.QUARANTINE_MAX_PER_KIND_PER_RUN,
            ):
                await _quarantine_async(
                    capture_org_id=organization_id,
                    integration_id=integration_id,
                    vendor=platform,
                    event_type=event_type,
                    raw=raw_event,
                    error_kind=quarantine.ERROR_KIND_MISSING_MAPPING,
                    error_detail="no current MappingVersion configured",
                )
            return

        mapping_version_id, rules, dsl_version = mapping_current
        normalize_started = time.monotonic()
        try:
            applied = default_engine.apply(
                mapping_version_id, rules, raw_event,
                dsl_version=dsl_version,
                # timestamp_t do OCSF é em MILISSEGUNDOS.
                ingest_time_epoch=int(time.time() * 1000),
            )
        except MappingRequiredFieldError as exc:
            # Métrica SEMPRE (fidelidade); escrita sob orçamento.
            QUARANTINE_TOTAL.labels(
                vendor=platform,
                event_type=event_type,
                error_kind=quarantine.ERROR_KIND_MAP,
            ).inc()
            self._count_rejected(quarantined=1)
            if _quarantine_budget_ok(
                quarantine.ERROR_KIND_MAP,
                settings.QUARANTINE_MAX_PER_KIND_PER_RUN,
            ):
                await _quarantine_async(
                    capture_org_id=organization_id,
                    integration_id=integration_id,
                    vendor=platform,
                    event_type=event_type,
                    raw=raw_event,
                    error_kind=quarantine.ERROR_KIND_MAP,
                    error_detail=str(exc),
                    mapping_version_id=mapping_version_id,
                )
            return
        except MappingError as exc:
            logger.warning(
                "mapping error não-fatal",
                extra={
                    "event": "collection.mapping_error",
                    "vendor": platform,
                    "event_type": event_type,
                    "error_detail": str(exc),
                },
            )
            # Métrica SEMPRE (fidelidade); escrita sob orçamento.
            QUARANTINE_TOTAL.labels(
                vendor=platform,
                event_type=event_type,
                error_kind=quarantine.ERROR_KIND_MAP,
            ).inc()
            self._count_rejected(quarantined=1)
            if _quarantine_budget_ok(
                quarantine.ERROR_KIND_MAP,
                settings.QUARANTINE_MAX_PER_KIND_PER_RUN,
            ):
                await _quarantine_async(
                    capture_org_id=organization_id,
                    integration_id=integration_id,
                    vendor=platform,
                    event_type=event_type,
                    raw=raw_event,
                    error_kind=quarantine.ERROR_KIND_MAP,
                    error_detail=str(exc),
                    mapping_version_id=mapping_version_id,
                )
            return

        envelope_ctx = EnvelopeContext(
            vendor=platform,
            integration_id=integration_id,
            # = Organization.id interno (resolvido acima).
            customer_id=envelope_customer_id,
            customer_name=organization_name,
            organization_slug=organization_slug,
            stream=stream,
            event_type=event_type,
            mapping_version_id=mapping_version_id,
            # id interno do tenant para roteamento +
            # isolamento event-level (auditoria/lineage por org).
            organization_id=organization_id,
            # data_geography para enforcement de residência.
            data_geography=integration_data_geography,
        )
        # Despacha o raw reduzido (raw_reduction do mapping) quando
        # houver — cabe no limite do destino (ex.: Wazuh ~64 KiB).
        # O event_id permanece estável (vendor_msg_id no full raw).
        envelope = build_envelope(
            applied.reduced_raw or raw_event,
            applied.output,
            envelope_ctx,
            vendor_msg_id=msg_id,
        )
        # TAP `received` — o "como era ANTES da normalização". Guarda
        # a REFERÊNCIA ao raw ORIGINAL (não ``applied.reduced_raw``):
        # é o payload pré-``raw_reduction``, que é o mais próximo do
        # vendor que existe neste processo.
        #
        # ``msg_id`` é a chave de junção CORRETA: ``build_envelope``
        # acabou de recebê-lo como ``vendor_msg_id``, e
        # ``compute_event_id`` devolve esse valor quando ele é truthy
        # — logo ``envelope["_centralops"]["event_id"] == msg_id``
        # incondicionalmente aqui. NUNCA recomputar sobre o raw: com
        # ``raw_reduction`` ativo o envelope foi construído sobre o
        # raw REDUZIDO, e o id divergiria em silêncio.
        if not likely_no_session(organization_id):
            capture_buf.append(
                (msg_id, raw_event, capture_session.OUTCOME_RECEIVED)
            )
            if len(capture_buf) >= CAPTURE_BUF_MAX:
                _flush_capture_buf(
                    capture_buf, organization_id, platform,
                    integration_id, stream,
                )
        # contabiliza os bytes evitados pelo trimming
        # (raw_reduction). No-op (zero serialização) quando as flags
        # REDUCTION_TRIM_ENABLED/COST_METERING_ENABLED estão off. Acumulado e
        # gravado no flush (ADR-0018 Onda 3c), não um pipeline Redis por evento.
        self._metering_saved.add_trim(
            organization_id, raw_event, applied.reduced_raw
        )
        # Proveniência: campos preenchidos pelo fallback de ingestão
        # (timestamp aproximado) ficam marcados para o analista.
        if applied.ingest_fallback_targets:
            envelope["_centralops"]["degraded_fields"] = list(
                applied.ingest_fallback_targets
            )
        NORMALIZE_LATENCY.labels(
            vendor=platform, event_type=event_type
        ).observe(time.monotonic() - normalize_started)

        # RF3.6 — drift detection com sampling + janela de aprendizado. A
        # janela força 100% nos 1ºs eventos de uma fonte NOVA (auto-discovery
        # à la Cribl/Axoflow) p/ syslog recém-apontado aparecer no Drift
        # Explorer de imediato; depois cai na amostragem estacionária. A
        # amostra é acumulada e gravada num upsert só, no ``flush`` (ADR-0018
        # Onda 3c): antes era um upsert no Postgres por evento amostrado.
        if drift.should_capture(
            platform,
            event_type,
            organization_id,
            settings.DRIFT_SAMPLE_RATE,
            learning_events=settings.DRIFT_LEARNING_EVENTS,
        ):
            self._drift_buf.append(
                {
                    "vendor": platform,
                    "event_type": event_type,
                    "raw": raw_event,
                    "consumed_paths": applied.consumed_paths,
                    # isolamento de inferência por tenant.
                    "organization_id": organization_id,
                }
            )

        # validação OCSF (structural gate + política por-org).
        # Ligada por default; a flag OFF é o kill-switch (no-op de custo zero).
        # Com ON: valida ``normalized`` contra o manifest OCSF vendorado (~µs,
        # puro-Python), emite métricas de conformidade e ETIQUETA
        # ``_centralops.ocsf_valid``. A AÇÃO em inválido segue a política da org
        # (``_ocsf_enforcement``, resolvida 1×/ciclo): tag_and_pass só etiqueta e
        # despacha (NUNCA descarta); quarantine → ERROR_KIND_VALIDATE (não
        # despacha, recuperável); fail_closed → descarta sem quarentena.
        # out_of_scope (classe OCSF-válida não-vendorada) SEMPRE passa (graceful).
        # O counter de inválidos é SEM amostragem; só a ESCRITA de
        # quarentena tem teto por ciclo. NB: ``_centralops`` NÃO é
        # stripado no dispatch — sinks de envelope-inteiro (syslog/
        # Splunk/Elastic/...) recebem a etiqueta no wire (e alguns a
        # usam de propósito, ex. elastic indexa organization_id);
        # só os sinks normalized-only (Datadog/Chronicle/Security
        # Lake) a omitem. Auditoria jul/2026 corrigiu este comentário
        # que afirmava o strip.
        if settings.OCSF_VALIDATION_ENABLED:
            _ocsf_reg = ocsf_validator.get_registry(
                settings.OCSF_VALIDATION_VERSION
            )
            _ocsf_t0 = time.monotonic()
            _ocsf = ocsf_validator.structural_gate(
                envelope["normalized"], _ocsf_reg
            )
            OCSF_VALIDATE_LATENCY.labels(vendor=platform).observe(
                time.monotonic() - _ocsf_t0
            )
            _cc = envelope["_centralops"]
            if _ocsf.valid:
                OCSF_VALID.labels(
                    vendor=platform, event_type=event_type
                ).inc()
                _cc["ocsf_valid"] = True
            else:
                # Counter SEMPRE (fidelidade), inclusive out_of_scope.
                OCSF_INVALID.labels(
                    vendor=platform,
                    event_type=event_type,
                    reason=_ocsf.reason,
                ).inc()
                _action = ocsf_policy.decide(
                    valid=_ocsf.valid,
                    in_scope=_ocsf.in_scope,
                    mode=_ocsf_enforcement,
                )
                if _action == ocsf_policy.ACTION_QUARANTINE:
                    # Métrica SEMPRE, FORA do teto. ``config.py`` já
                    # documentava que "o counter de métrica segue SEM
                    # amostragem (fidelidade)", mas o ``.inc()`` estava
                    # DENTRO do if do teto — acima do teto a métrica
                    # parava de contar, e a enxurrada ficava invisível
                    # exatamente na situação em que se quer vê-la
                    # (ADR-0015, Fase 0: doc e código agora concordam).
                    QUARANTINE_TOTAL.labels(
                        vendor=platform,
                        event_type=event_type,
                        error_kind=quarantine.ERROR_KIND_VALIDATE,
                    ).inc()
                    self._count_rejected(quarantined=1, ocsf_reason=_ocsf.reason)
                    if _quarantine_budget_ok(
                        quarantine.ERROR_KIND_VALIDATE,
                        settings.OCSF_QUARANTINE_MAX_PER_RUN,
                    ):
                        await _quarantine_async(
                            capture_org_id=organization_id,
                            capture_event_id=msg_id,
                            integration_id=integration_id,
                            vendor=platform,
                            event_type=event_type,
                            raw=raw_event,
                            # reason é enum FECHADO → sem PII no detail.
                            error_kind=quarantine.ERROR_KIND_VALIDATE,
                            error_detail=f"ocsf invalid: {_ocsf.reason}",
                            mapping_version_id=mapping_version_id,
                            organization_id=organization_id,
                        )
                    # Acima do teto: evento segue NÃO despachado (honra o
                    # modo quarantine/fail_closed); só a escrita é pulada.
                    return
                if _action == ocsf_policy.ACTION_DROP:
                    self._count_rejected(dropped=1, ocsf_reason=_ocsf.reason)
                    return
                # ACTION_PASS (tag_and_pass ou out_of_scope): etiqueta e segue.
                _cc["ocsf_valid"] = False if _ocsf.in_scope else None
                _cc["ocsf_reason"] = _ocsf.reason

        # RF4.2 — customer_id obrigatório.
        if not has_customer_id(envelope):
            # Métrica SEMPRE (fidelidade); escrita sob orçamento.
            QUARANTINE_TOTAL.labels(
                vendor=platform,
                event_type=event_type,
                error_kind=quarantine.ERROR_KIND_MISSING_CUSTOMER_ID,
            ).inc()
            self._count_rejected(quarantined=1)
            if _quarantine_budget_ok(
                quarantine.ERROR_KIND_MISSING_CUSTOMER_ID,
                settings.QUARANTINE_MAX_PER_KIND_PER_RUN,
            ):
                await _quarantine_async(
                    capture_org_id=organization_id,
                    capture_event_id=msg_id,
                    integration_id=integration_id,
                    vendor=platform,
                    event_type=event_type,
                    raw=raw_event,
                    error_kind=quarantine.ERROR_KIND_MISSING_CUSTOMER_ID,
                    error_detail="customer_id resolved to empty",
                    mapping_version_id=mapping_version_id,
                )
            return

        # suppression por assinatura (rate-limit Number-to-Allow),
        # POR ROTA (ADR-0018 Onda 0): acima do limite na janela o evento
        # deixa de ir aos destinos DAQUELA rota e segue para as outras
        # (lago, rotas protegidas). O veredito viaja com o lote até o
        # ``route_batch``. A 1ª ocorrência sempre passa (preserva detecção).
        # Fail-OPEN em erro Redis.
        if _suppress_routes:
            _suppressed_by = await _suppression_verdicts(
                redis, envelope, _suppress_routes
            )
            if _suppressed_by:
                from .metrics import SUPPRESSED
                from . import observability_store as _obs_sup
                from .reduction import metering as _metering_sup
                from .capture_session import OUTCOME_SUPPRESSED

                for _sup_rid in sorted(_suppressed_by):
                    SUPPRESSED.labels(route_id=_sup_rid).inc()
                    _obs_sup.record_counter("route", _sup_rid, "suppressed", 1.0)
                    # volume evitado pela supressão → bytes_saved{reason=suppress}
                    # (Evitado/Redução). Best-effort; o helper é gated
                    # (REDUCTION_SUPPRESS + COST_METERING) e fail-closed em org.
                    _metering_sup.record_suppress_saving(
                        (envelope.get("_centralops") or {}).get("organization_id"),
                        envelope,
                    )
                # tap de ciclo de vida: registra QUAIS rotas suprimiram. O
                # evento continua — as outras rotas o entregam normalmente.
                await _capture_outcome(
                    [envelope],
                    organization_id,
                    OUTCOME_SUPPRESSED,
                    detail="route=" + ",".join(sorted(_suppressed_by)),
                    # Supressão é decidida ANTES do fan-out por destino,
                    # logo o envelope ainda é o roteado — sem redação
                    # de PII por rota aplicada.
                    stage=capture_session.STAGE_ROUTED,
                    pii_redacted=False,
                )
                _sup_eid = str(
                    (envelope.get("_centralops") or {}).get("event_id") or ""
                )
                if _sup_eid:
                    batch_suppressed[_sup_eid] = _suppressed_by

        # ── Enriquecimento LOCAL, por evento (ADR-LOCAL-0002) ─
        # Posição deliberada, e cada vizinho explica um porquê:
        #   • DEPOIS do dedupe (:1026) → não gasta lookup em evento
        #     duplicado;
        #   • DEPOIS da supressão → o veredito já está registrado
        #     (a supressão é por rota; o evento segue enriquecido
        #     para as rotas que não o suprimiram);
        #   • ANTES da classificação em voo (logo abaixo) → o campo
        #     enriquecido ALIMENTA a detecção. Esta é a razão de o
        #     enriquecimento local existir como estágio separado do
        #     remoto: o remoto resolve só no flush e chegaria tarde;
        #   • ANTES do fan-out (routing/engine.py) → 1 lookup por
        #     evento, não N (até 16 destinos).
        #
        # PURO por contrato: ``apply`` não faz I/O (guard de CI em
        # tests/test_adr_local_0002_enrich.py). Escreve SÓ sob
        # ``_centralops.enrichment*`` — o corpo ``normalized`` já
        # passou pelo gate OCSF em :1255 e mutá-lo faria
        # ``ocsf_valid`` descrever um payload que não é o entregue.
        #
        # Mesmo fail-open do detector: envolvido em try, sem
        # `continue`/`return`. Enriquecimento é observador, nunca
        # porteiro — um enricher quebrado custa um log, não o evento.
        if _enrich_local_res is not None:
            try:
                # A contabilidade de bytes NÃO acontece aqui: ela roda
                # no flush, sobre o envelope final, para não somar duas
                # vezes o que o seam remoto também escreve.
                _enrich_apply(
                    envelope,
                    _enrich_policy.local_rules(),
                    _enrich_local_res,
                    _enrich_stats,
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "enrich: falha aplicando regras locais",
                    extra={"event": "enrich.apply_failed"},
                    exc_info=True,
                )

        # ── Classificação em voo ─────────────────────────────
        # Posição deliberada: DEPOIS da supressão (que preserva a 1ª
        # ocorrência por assinatura — pipeline.py, comentário do
        # bloco de suppress — logo um evento suprimido é repetição
        # de um já classificado) e ANTES do roteamento, que é onde
        # vive a ação `drop`. Classificar depois do drop seria
        # falso-negativo silencioso; classificar antes da supressão
        # produziria Detection sobre evento que nunca chega ao SIEM.
        #
        # R3 — FAIL-OPEN NA ENTREGA: nada aqui tem `continue` nem
        # `return`. Uma regra que explode custa um log e o evento
        # segue no batch. O detector é observador, nunca porteiro.
        #
        # A PROMESSA SOBRE O ENVELOPE MUDOU, e é mais estreita do
        # que "não muta": este bloco ACRESCENTA um único metadado do
        # PRODUTO em `_centralops` e nada mais. Jamais dado do
        # cliente, jamais remoção, jamais `raw`/`normalized` — que
        # já passaram pelo gate OCSF (:1255) e cujo conteúdo é o que
        # o destino recebe. Guard de comportamento em
        # tests/test_deteccao_como_condicao_de_rota.py, por
        # igualdade PROFUNDA dos dois blocos antes e depois.
        #
        # POR QUE ESCREVER: sem a marca, o pipeline detecta ANTES de
        # rotear e joga o resultado fora na hora de decidir para
        # onde manda. Com ela, "casou uma regra" vira condição de
        # rota (routing.engine.DETECTION_MATCHED_FIELD) e dá para
        # detectar sobre o dado que vai ser descartado e mandar só o
        # que interessa ao SIEM caro.
        #
        # R1 — CUSTO NO CAMINHO SEM MATCH: a marca é por evento
        # CASADO, não por evento. `evaluate_ruleset` já devolve uma
        # tupla materializada, então o `if` abaixo troca o
        # GET_ITER/FOR_ITER de uma tupla vazia por um teste de
        # verdade — quem não casa não paga escrita, nem `try`, nem
        # dict store. Medido antes/depois: sem diferença fora do
        # ruído.
        if _inflight_acc is not None:
            try:
                _matched_rules = evaluate_ruleset(envelope, _inflight_rules)
                if _matched_rules:
                    # `try` PRÓPRIO, e não o de fora, por dois
                    # motivos: (a) uma falha ao marcar não pode
                    # custar a Detection — `acc.add` roda logo
                    # abaixo de qualquer jeito; (b) contá-la como
                    # `errors["matcher"]` mentiria sobre QUAL peça
                    # quebrou, e o operador debugaria a regra errada.
                    # Só pode levantar com envelope malformado
                    # (`_centralops` ausente ou não-dict), o que em
                    # produção não ocorre — `build_envelope` sempre
                    # o popula.
                    try:
                        envelope["_centralops"][
                            _DETECTION_MATCHED_FIELD
                        ] = True
                    except Exception:  # noqa: BLE001
                        _inflight_acc.errors["mark_failed"] = (
                            _inflight_acc.errors.get("mark_failed", 0)
                            + 1
                        )
                    for _rule in _matched_rules:
                        _inflight_acc.add(
                            _rule, envelope, organization_id, integration_id
                        )
            except Exception:  # noqa: BLE001
                # Rate-limit de log por ciclo: sem isso, uma regra
                # ruim trocaria degradação de detecção por
                # amplificação de escrita no log — a mesma classe de
                # dano que o teto de quarentena existe para evitar.
                if not self._inflight_logged:
                    self._inflight_logged = True
                    logger.exception(
                        "inflight: matcher falhou (o evento segue "
                        "no batch; avaliação abortada neste evento)"
                    )
                _inflight_acc.errors["matcher"] = (
                    _inflight_acc.errors.get("matcher", 0) + 1
                )

        self.batch.append(envelope)
        # Paralelo 1:1 com ``batch``: permite liquidar as claims
        # exatamente dos eventos que foram entregues, sem mutar o
        # envelope (que é serializado para o data-plane).
        self.batch_msg_ids.append(msg_id)
        self.events_count += 1

        if (
            len(self.batch) >= config.collector_batch_size
            or (time.monotonic() - self.last_flush)
            >= config.collector_batch_flush_seconds
        ):
            await self.flush()

    async def flush(self) -> None:
        """Entrega o lote corrente ao data-plane e liquida as claims dele.

        Chamado no gatilho de tamanho/tempo e, no fim, como flush TERMINAL — o
        esquecido clássico: uma página que encerra a coleta nunca atinge
        ``collector_batch_size`` nem o timeout, então um estágio ligado só no
        flush condicional deixaria de rodar justamente no último lote."""
        batch = self.batch
        if not batch:
            # Lote vazio (tudo deduplicado ou em quarentena) ainda grava as
            # amostras: mapping ausente é justamente quando o dry-run da UI
            # precisa delas.
            await self._flush_side_effects()
            return
        organization_id, integration_id = self.organization_id, self.integration_id
        platform, stream = self.platform, self.stream
        await _enrich_remote_batch(
            self._enrich_runtime, self._enrich_policy, batch,
            organization_id, integration_id,
            self._enrich_apply, self._enrich_stats, self._metering_added,
        )
        _enqueue_dispatch(
            batch, self.dispatch_routes,
            enrich_skip_reason=(
                None if self._enrich_policy is not None else "no_policy"
            ),
            suppressed=self.batch_suppressed,
        )
        _flush_capture_buf(
            self.capture_buf, organization_id, platform,
            integration_id, stream,
        )
        # Volume de source NO MINUTO EM QUE O EVENTO REALMENTE
        # FLUIU. Antes esta série era gravada UMA vez, no fim do
        # ciclo, com o total — atribuindo um ciclo de vários
        # minutos ao minuto final. Como os contadores de ROTA são
        # escritos por lote (continuamente), as duas séries ficavam
        # incomparáveis na mesma janela de 5 min: o /flow chegou a
        # mostrar a rota de drop descartando 9.051 ev/min contra
        # 5.999 ev/min de ingestão das fontes wazuh — 1,5× mais do
        # que existia.
        _record_source_ingested(integration_id, len(batch))
        EVENTS_TOTAL.labels(
            vendor=platform,
            tenant=str(organization_id),
            stream=stream,
        ).inc(len(batch))
        # LIQUIDAÇÃO — só DEPOIS do hand-off durável. Liquidar
        # antes converteria uma falha de enqueue em perda
        # silenciosa: a claim ficaria de pé e o retry
        # descartaria o evento como duplicado.
        batch_msg_ids = self.batch_msg_ids
        self.unsettled_claims.difference_update(batch_msg_ids)
        self._dedupe.settle(integration_id, batch_msg_ids)
        # Contado junto com a liquidação: estes ids voltam como duplicados se o
        # resto do lote falhar, então o retry não os conta de novo.
        if not self._historical:
            daily_counts.COUNTS.add(
                integration_id, daily_counts.utc_today(), normalized=len(batch)
            )
            daily_counts.COUNTS.add_ocsf(
                integration_id, daily_counts.utc_today(), _ocsf_verdicts(batch)
            )
        self.batch_msg_ids = []
        self.batch = []
        self.batch_suppressed = {}
        self.last_flush = time.monotonic()
        await self._flush_side_effects()

    def _rejection_rules(self) -> Tuple[Any, Any]:
        """O que decide se um evento é rejeitado: a versão do mapping e a política
        OCSF da org. Mudou uma delas, o mesmo evento merece nova tentativa."""
        mapping = self.mapping_current
        return (mapping[0] if mapping is not None else None, self._ocsf_enforcement)

    def _count_rejected(
        self, *, quarantined: int = 0, dropped: int = 0, ocsf_reason: Optional[str] = None
    ) -> None:
        day = daily_counts.utc_today()
        row = self._rejected_counts.setdefault(day, [0, 0])
        row[0] += quarantined
        row[1] += dropped
        if ocsf_reason is not None:
            verdicts = self._rejected_ocsf.setdefault(day, {})
            verdicts[ocsf_reason] = verdicts.get(ocsf_reason, 0) + 1

    def finish(self) -> None:
        """Fecha um lote que terminou SEM exceção, depois do último ``flush``.

        O que ainda está em ``unsettled_claims`` foi para a quarentena ou caiu por
        política OCSF. São desfechos finais: liquidar aqui evita que a borda do
        cursor, re-buscada no ciclo seguinte, gere outra quarentena do mesmo
        evento. Num lote que falhou isto não roda, e o ``close`` devolve tudo."""
        if self.unsettled_claims:
            self._dedupe.settle_rejected(
                self.integration_id, self.unsettled_claims, self._rejection_rules()
            )
            self.unsettled_claims.clear()
        if not self._historical:
            for day, (quarantined, dropped) in self._rejected_counts.items():
                daily_counts.COUNTS.add(
                    self.integration_id, day, quarantined=quarantined, dropped=dropped
                )
            for day, verdicts in self._rejected_ocsf.items():
                daily_counts.COUNTS.add_ocsf(self.integration_id, day, verdicts)
        self._rejected_counts = {}
        self._rejected_ocsf = {}

    async def _flush_side_effects(self) -> None:
        """Gravações best-effort do lote, UMA de cada (ADR-0018 Onda 3c). Rodam
        depois do hand-off: nenhuma delas pode atrasar nem derrubar a entrega."""
        samples, self._samples = self._samples, []
        drift_buf, self._drift_buf = self._drift_buf, []
        if samples and self.organization_id is not None:
            try:
                await sample_reservoir.push_many(
                    self.redis, self.organization_id, self.platform, self.event_type, samples
                )
            except Exception:  # noqa: BLE001 — reservoir é melhor-esforço (UI)
                logger.debug("sample_reservoir: falha no lote", exc_info=True)
        if drift_buf:
            try:
                await asyncio.to_thread(drift.record_unknown_fields_many, drift_buf)
            except Exception:  # noqa: BLE001 — drift é observação, nunca porteiro
                logger.debug("drift: falha ao registrar o lote", exc_info=True)

    async def close(self) -> None:
        """Encerramento — SEMPRE, no ``finally`` de quem chamou, com ou sem erro.

        Cada passo é best-effort e nenhum mascara a exceção em voo."""
        from .inflight.runtime import flush_inflight

        integration_id, stream, redis = self.integration_id, self.stream, self.redis
        # flush FINAL do metering IN: grava o parcial acumulado mesmo quando o
        # ciclo falhou (exceção/soft-timeout). Best-effort — flush() engole tudo
        # internamente e NUNCA mascara o erro original em voo.
        self._metering_in.flush()
        # Idem para o acréscimo do enriquecimento: um ciclo que falhou no meio já
        # entregou eventos enriquecidos, e não contabilizá-los faria a % de redução
        # subir artificialmente justo no ciclo com problema.
        self._metering_added.flush()
        self._metering_saved.flush()
        # Idem para o buffer de captura: um ciclo que termina com menos de
        # CAPTURE_BUF_MAX eventos no buffer não pode perdê-los, e um ciclo que
        # falhou é justamente quando o operador mais precisa do registro.
        _flush_capture_buf(
            self.capture_buf, self.capture_ctx["org_id"], self.capture_ctx["vendor"],
            integration_id, stream,
        )
        # Métricas do enriquecimento pelo mesmo motivo dos irmãos: um ciclo que
        # falhou é justamente quando o operador precisa saber quantos eventos
        # foram enriquecidos antes de o erro acontecer. ``end_cycle`` limpa o
        # estado por-ciclo (guard mono-tenant, enrichers desabilitados) para que
        # o próximo ciclo neste MESMO processo comece limpo — o fork atende até
        # 500 tasks (celery_app.py:239) e vê organizações sortidas.
        if self._enrich_stats is not None and self._emit_enrich_stats is not None:
            try:
                self._emit_enrich_stats(
                    self._enrich_stats, self.organization_id, policy=self._enrich_policy
                )
            except Exception:  # noqa: BLE001 — métrica nunca mascara o erro em voo
                logger.debug("enrich: falha ao emitir stats", exc_info=True)
        if self._enrich_runtime is not None:
            self._enrich_runtime.end_cycle()
            await self._enrich_runtime.aclose()
        # Flush ÚNICO da classificação em voo — cobre o caminho feliz E o de
        # exceção. Obrigatório, não zelo: sem flush aqui os matches de um ciclo
        # interrompido morreriam em memória, sem Detection, sem log e sem métrica.
        # Envolto em try/except próprio para JAMAIS mascarar a exceção original.
        try:
            await flush_inflight(self._inflight_acc, self._inflight_org_id)
        except Exception:  # noqa: BLE001
            logger.exception("inflight: flush falhou no encerramento do ciclo")
        # Devolve à janela as claims NÃO LIQUIDADAS (ADR-0015 Fase 2): num lote
        # bem-sucedido o ``finish`` já esvaziou o conjunto; num lote que falhou, os eventos
        # voltam a ser processados quando o Kafka reentregar o registro, em vez
        # de descartados como duplicados.
        self._dedupe.release(integration_id, self.unsettled_claims)
        self.unsettled_claims.clear()


class RawProducer:
    """Estágio "coleta só coleta" (ADR-0018 Onda 3): mesma interface de
    ``StreamProcessor`` (``process`` por evento, ``flush`` no fim), mas só junta
    os eventos crus e os grava no tópico raw com ``acks=all``, em lotes por
    tamanho ou tempo. Usado pelo ciclo de coleta e pelo backfill
    (``historical=True``)."""

    def __init__(
        self,
        integration_id: int,
        stream: str,
        config: Any,
        *,
        historical: bool = False,
        vendor: Optional[str] = None,
        organization_id: Optional[int] = None,
    ) -> None:
        self.integration_id = integration_id
        self.stream = stream
        self.config = config
        self.organization_id = organization_id
        self.historical = historical
        # Só o ciclo de coleta informa o vendor: é o que liga a contagem de
        # eventos coletados. O backfill não entra nessa série (é carga histórica,
        # distorceria a vazão do fluxo).
        self.vendor = vendor
        self.events_count = 0
        self._pending: list[Dict[str, Any]] = []
        self._ids: list[str] = []
        self._last_flush = time.monotonic()

    async def process(self, raw_event: Dict[str, Any], msg_id: str) -> None:
        self._pending.append(raw_event)
        # O id de dedupe sai daqui, do coletor de verdade, e viaja no registro:
        # o ``processor`` não instancia coletor.
        self._ids.append(msg_id)
        self.events_count += 1
        if (
            len(self._pending) >= self.config.collector_batch_size
            or (time.monotonic() - self._last_flush)
            >= self.config.collector_batch_flush_seconds
        ):
            await self.flush()

    async def flush(self) -> None:
        if self._pending:
            from .dataplane.raw import OversizedRawEventError, produce_raw_async

            # ``produce_raw`` recusa ANTES de gravar qualquer coisa: tirar o evento
            # culpado e repetir não duplica o resto do lote.
            while self._pending:
                try:
                    await produce_raw_async(
                        self.integration_id, self.stream, self._pending, ids=self._ids,
                        historical=self.historical,
                    )
                    break
                except OversizedRawEventError as exc:
                    await self._divert_oversized(exc)
            if self.vendor:
                # Depois do produce confirmado: conta o que de fato foi ao raw.
                EVENTS_COLLECTED.labels(
                    vendor=self.vendor,
                    integration_id=str(self.integration_id),
                    stream=self.stream,
                ).inc(len(self._pending))
            self._pending, self._ids = [], []
        self._last_flush = time.monotonic()

    async def _divert_oversized(self, exc: Any) -> None:
        """Tira do lote o evento que não cabe no tópico e o guarda na DLQ.

        Sem isto o ciclo inteiro falhava e o cursor voltava ao início: o ciclo
        seguinte relia o mesmo evento e falhava igual, para sempre (produção,
        dez/2026: um evento de 1,1 MB parou um stream até alguém intervir). Se a
        DLQ não gravar, levanta: seguir em frente perderia o evento em silêncio.
        """
        from .delivery import persist_batch_dlq
        from .dataplane.processor import RAW_DLQ_DESTINATION

        index = next((i for i, ev in enumerate(self._pending) if ev is exc.event), None)
        if index is None:
            raise exc
        logger.warning(
            "collection: evento %s não cabe no tópico raw nem comprimido — desviado "
            "p/ DLQ (error_kind=size); o ciclo segue (integration=%s stream=%s)",
            self._ids[index], self.integration_id, self.stream,
        )
        saved = await asyncio.to_thread(
            persist_batch_dlq,
            [self._pending[index]],
            destination_id=RAW_DLQ_DESTINATION,
            error_kind="size",
            organization_id=self.organization_id,
            error_detail=f"integration={self.integration_id} stream={self.stream}: {exc}",
        )
        if saved is not True:
            raise exc
        del self._pending[index], self._ids[index]


async def _run_collection_once(integration_id: int, stream: str) -> None:
    """Ciclo de coleta — "coleta só coleta" (ADR-0018): busca, grava no tópico
    raw com ``acks=all`` e só então avança o cursor. Não deduplica, não normaliza
    e não roteia — isso é do papel ``processor``. Desde a Onda 5 é o ÚNICO ciclo:
    o processamento dentro da task de coleta saiu.

    Um crash entre o produce e o cursor faz o próximo ciclo re-buscar e
    re-gravar a borda; o dedupe do ``processor`` absorve (at-least-once). Falha
    do broker derruba o ciclo ANTES do cursor: nada é confirmado à fonte."""
    from .celery_app import get_worker_redis

    redis = get_worker_redis()
    cursor_store = CursorStore(redis)
    cursor_before: Optional[Dict[str, Any]] = None
    collector: Optional[Any] = None
    events_count = 0
    # Preenchido quando há um ciclo de verdade a medir (integração ativa, stream
    # registrado, fonte pull) — skips não contam como ciclo.
    measured: Optional[Tuple[_CycleIntegration, Any]] = None
    cycle_started = time.monotonic()
    try:
        view = _load_cycle_integration(integration_id, stream, skip_paused=True)
        if view is None:
            return
        # Antes de qualquer I/O com o fornecedor (o refresh do token já é um).
        network_guard.activate(view.integration)
        platform = view.platform
        registration = _registration_for(platform, stream)
        if registration is None:
            return
        if registry_is_push(platform):
            # Fonte push não tem o que buscar: o ingest e o receptor syslog gravam
            # direto no raw. A agenda não cria entrada para ela (scheduler); isto
            # cobre uma entrada antiga ainda no RedBeat.
            logger.debug(
                "collection: stream push sem ciclo integration_id=%s stream=%s",
                integration_id, stream,
            )
            return
        measured = (view, registration)
        access_token = await get_or_refresh_token(
            redis,
            integration_id=integration_id,
            refresh_fn=registration.refresh_fn,
            vendor=platform,
        )
        headers = _headers_for(platform, view.integration, access_token)
        config = await get_collector_config(redis)
        rate_limiter = RedisRateLimiter(redis, config.rate_limits_by_vendor)
        domain_limiter = DomainLimiter(redis, config.domain_concurrency_limits)
        cursor_before = await cursor_store.load(integration_id, stream)

        producer = RawProducer(
            integration_id, stream, config,
            vendor=platform, organization_id=view.organization_id,
        )
        async with _aiohttp_session() as session:
            ctx = CollectorContext(
                integration_id=integration_id,
                organization_id=view.organization_id,
                platform=platform,
                headers=headers,
                session=session,
                cursor=cursor_before,
                domain_limiter=domain_limiter,
                rate_limiter=rate_limiter,
                redis=redis,
                filters=_load_collection_filters(view.integration, registration, stream),
            )
            collector = registration.collector_cls(ctx)
            # Curas de cursor deste ciclo (``progress.py``): quem descarta um
            # token e relê a janela anota aqui, e o commit decide se é loop.
            heals = progress.open_heal_ledger()
            try:
                async for raw_event in collector.collect():
                    await producer.process(raw_event, _resolve_message_id(collector, raw_event))
            except aiohttp.ClientResponseError as exc:
                await _raise_vendor_auth_error(exc, redis, integration_id, stream, platform)
            await producer.flush()
            events_count = producer.events_count

        stalled = await _commit_cycle(
            cursor_store, registration.collector_cls, ctx, collector,
            integration_id, stream, events_count,
            cursor_before=cursor_before, heals=heals,
        )
        _record_cycle_outcome(
            view, registration, integration_id, stream,
            "stalled" if stalled else ("capped" if ctx.hit_cycle_cap else "ok"),
            cycle_started,
        )
    except Exception as exc:
        if measured is not None:
            _record_cycle_outcome(
                measured[0], measured[1], integration_id, stream, "error", cycle_started,
            )
        await _fail_cycle(exc, cursor_store, cursor_before, collector, integration_id, stream)
        raise
    finally:
        await redis.aclose()


async def process_raw_events(
    integration_id: int,
    stream: str,
    events: list[Dict[str, Any]],
    *,
    dedupe: Any,
    ids: Optional[list[str]] = None,
    historical: bool = False,
) -> bool:
    """Processa um lote lido do tópico raw, SEM ciclo de coleta (ADR-0018 Onda 3).

    Sem token, sem cursor, sem coletor instanciado e sem sessão HTTP: só o
    ``StreamProcessor``. ``ids`` são os ids de dedupe gravados pelo coletor pull;
    ausentes (fonte push), saem do ``extract_message_id`` da classe registrada,
    que não depende de estado da instância.

    ``dedupe`` é a janela em memória da partição (Onda 3c). ``historical`` marca
    o lote de um backfill: a classificação em voo roda igual, mas o batimento da
    ausência não é gravado.

    Devolve False quando nada foi processado (integração inativa ou coletor não
    registrado) — o chamador manda o lote à DLQ em vez de commitar em silêncio.
    Levanta quando o processamento falha (o chamador re-tenta)."""
    from . import tracing
    from .celery_app import get_worker_redis

    redis = get_worker_redis()
    processor = StreamProcessor(
        integration_id, stream, redis, dedupe, historical=historical
    )
    try:
        if not await processor.open():
            return False
        await processor.load_mapping()
        # Instância SEM ``__init__`` só para ``extract_message_id`` (que nenhum
        # coletor faz depender de ``self.ctx`` — ver test_adr0018_onda3).
        id_source = object.__new__(processor.collector_cls)
        with tracing.span(
            "process.raw_batch",
            **{
                "centralops.integration_id": integration_id,
                "centralops.stream": stream,
            },
        ):
            for i, raw_event in enumerate(events):
                msg_id = ids[i] if ids is not None and i < len(ids) and ids[i] else ""
                await processor.process(
                    raw_event, msg_id or _resolve_message_id(id_source, raw_event)
                )
            await processor.flush()
            processor.finish()
        return True
    finally:
        await processor.close()
        await redis.aclose()


def _enqueue_dispatch(
    batch: list[Dict[str, Any]],
    routes: Optional[list[Any]] = None,
    *,
    enrich_skip_reason: Optional[str] = "producer_unsupported",
    suppressed: Optional[Dict[str, "frozenset[str]"]] = None,
) -> None:
    """Publica lote pelo ROTEAMENTO (modelo único).

    ``suppressed`` — veredito de supressão POR ROTA (event_id → rotas que o
    suprimiram), decidido no laço de coleta; o evento só deixa os destinos dessas
    rotas (ADR-0018 Onda 0).

    Roteamento é o único caminho de despacho (sem flag): ``_enqueue_routed``
    avalia cada evento contra as rotas (first-match, ``is_final`` stop vs
    clone+continue fan-out, ``drop``) e enfileira sub-lotes por destino. TODOS
    os destinos (incl. wazuh-default) vão pela MESMA via —
    o tópico ``deliver`` do data-plane Kafka.
    Vendor-neutro: evento sem rota casada vai ao destino ``is_default`` se houver,
    senão à DLQ (``unrouted``). Os produtores chamam este helper.

    ``routes`` é a lista compilada pré-resolvida do ciclo de coleta; ``None``
    → resolve inline (callers bulk). FAIL-CLOSED: ``_load_routes_for_org``
    levanta ``RoutingUnavailable`` e o produtor re-tenta (ADR-0018 Onda 0).
    """
    if routes is None:
        routes = _load_routes_for_org(_batch_org_id(batch))
    # Produtores SÍNCRONOS (backfill, replay de quarentena, reprocessamento,
    # scheduler) não passam pelo enriquecimento — ver ``enrich.note_unenriched``.
    # A omissão é MARCADA no envelope, nunca silenciosa: sem isso, um evento sem
    # contexto no destino é indistinguível de um que foi enriquecido e não casou.
    #
    # O motivo vem do CALLER, não de inferência sobre o envelope. Inferir por
    # ``"enrichment" in cc`` rotularia como ``producer_unsupported`` todo evento que
    # PASSOU pelo enriquecimento e não casou nenhuma regra — a chave só nasce quando
    # alguma regra ESCREVE. O resultado era um envelope autocontraditório entregue ao
    # SIEM (``enrichment_tags`` presente ao lado de ``enrichment_skipped:
    # producer_unsupported``) e, numa org com a flag ligada e sem política, o
    # rótulo errado em 100% do tráfego. O laço de coleta passa ``None`` (rodou) ou
    # ``no_policy``; só os produtores bulk ficam com o default.
    if enrich_skip_reason is not None:
        try:
            from .enrich.runtime import note_unenriched

            note_unenriched(batch, enrich_skip_reason)
        except Exception:  # noqa: BLE001 — marcação nunca bloqueia o despacho
            logger.debug("enrich: falha ao marcar lote não-enriquecido", exc_info=True)
    if settings.OCSF_VALIDATE_INTERNAL_PRODUCERS:
        batch = _gate_internal_producers(batch)
        if not batch:
            return
    _enqueue_routed(batch, routes, suppressed=suppressed)


#: ``_centralops.vendor`` de tudo que a própria CentralOps produz (1006 da
#: scheduled query, 2004 do achado e da detecção em voo). É o critério do gate
#: abaixo — evento de vendor NÃO passa por ele.
INTERNAL_PRODUCER_VENDOR = "centralops"


def _gate_internal_producers(batch: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    """Gate estrutural OCSF (GATES 1-7) para os eventos que a CentralOps monta.

    O hook de validação do laço de coleta (acima, no ``async for``) só vê o que
    um coletor normalizou; o 1006/2004 da scheduled query, o 2004 em voo,
    backfill e reprocesso entram por ``_enqueue_dispatch`` sem passar por ele.
    Um Detection Finding que a própria CentralOps montou com ``severity_id``
    fora do enum, ou ``type_uid`` que não bate com ``class_uid``, é bug do
    builder — e chegava ao SIEM do cliente como se fosse dado.

    FAIL-CLOSED e independente da política por org: o evento inválido é
    descartado, contado em ``collector_ocsf_invalid_total`` com a razão, e
    logado como ERRO com o id do evento (nunca o payload). ``out_of_scope``
    (classe OCSF-válida não vendorada) passa, como no laço. Se o VALIDADOR
    levantar, o evento passa e o erro vai ao log: uma exceção no gate não pode
    virar detecção perdida.
    """
    kept: list[Dict[str, Any]] = []
    registry = None
    for envelope in batch:
        cc = envelope.get("_centralops") if isinstance(envelope, dict) else None
        if not isinstance(cc, dict) or cc.get("vendor") != INTERNAL_PRODUCER_VENDOR:
            kept.append(envelope)
            continue
        event_type = str(cc.get("event_type") or "unknown")
        try:
            if registry is None:
                registry = ocsf_validator.get_registry(settings.OCSF_VALIDATION_VERSION)
            verdict = ocsf_validator.structural_gate(envelope.get("normalized") or {}, registry)
        except Exception:  # noqa: BLE001 — validador quebrado não cala a detecção
            logger.exception(
                "ocsf: gate de produtor interno falhou; evento %s passa sem veredito",
                cc.get("event_id"),
            )
            kept.append(envelope)
            continue
        if verdict.valid:
            OCSF_VALID.labels(vendor=INTERNAL_PRODUCER_VENDOR, event_type=event_type).inc()
            cc["ocsf_valid"] = True
            kept.append(envelope)
            continue
        OCSF_INVALID.labels(
            vendor=INTERNAL_PRODUCER_VENDOR, event_type=event_type, reason=verdict.reason
        ).inc()
        if not verdict.in_scope:
            cc["ocsf_valid"] = False
            kept.append(envelope)
            continue
        logger.error(
            "ocsf: evento INTERNO inválido descartado (event_type=%s class_uid=%s "
            "reason=%s missing=%s event_id=%s) — bug do produtor, não dado do cliente",
            event_type, verdict.class_uid, verdict.reason,
            ",".join(verdict.missing_required) or "-", cc.get("event_id"),
        )
    return kept


def _compile_route_row(row: Any) -> Any:
    """DB ``Route`` row → ``CompiledRoute`` (parses the JSON condition/dests)."""
    from .routing import CompiledRoute, compile_pii_redaction

    # compile per-route PII redaction. FAIL-CLOSED (o INVERSO do
    # raw_reduction, que é fail-open): a spec armazenada já é validada no CRUD
    # (422 no spec ruim), então uma falha de compile em runtime é corrupção — e
    # NÃO podemos entregar PII em claro. Deixamos PROPAGAR: _load_routes_for_org
    # converte em ``RoutingUnavailable`` e o lote é RETIDO (o ciclo falha e
    # re-tenta). NUNCA engolir para () (isso seria fail-open = PII em claro no
    # SIEM). Gated por PII_REDACTION_ENABLED (default OFF → byte-idêntico
    # quando NENHUMA rota tem spec de redação, mesmo com o roteamento GA ativo).
    _raw_red = getattr(row, "pii_redaction", None)
    if _raw_red:
        if not settings.PII_REDACTION_ENABLED:
            # FAIL-CLOSED: a rota TEM spec de redação mas a
            # feature está desligada. NÃO entregar cleartext ao destino externo —
            # PROPAGA → _load_routes_for_org retém o lote. (Byte-idêntico só vale
            # quando NENHUMA rota tem spec — o estado default.)
            from .routing import PiiRedactionError

            raise PiiRedactionError(
                "rota tem pii_redaction mas PII_REDACTION_ENABLED=OFF — fail-closed"
            )
        _redaction = compile_pii_redaction(json.loads(_raw_red))
    else:
        _redaction = ()

    return CompiledRoute(
        id=str(row.id),
        name=str(row.name),
        priority=int(row.priority),
        condition=json.loads(row.condition or "{}"),
        action=str(row.action),
        destination_ids=tuple(json.loads(row.destination_ids or "[]")),
        is_final=bool(row.is_final),
        enabled=bool(row.enabled),
        # Coerce only None/missing → 100; NEVER falsy-zero: a 0%
        # (paused) canary must stay 0, not invert to a 100% full rollout.
        canary_percent=int(
            _cp if (_cp := getattr(row, "canary_percent", None)) is not None else 100
        ),
        # só None/ausente vira o default seguro (True = protege). Um
        # False explícito do operador é preservado (opt-out consciente da proteção).
        protect_detection=bool(
            _pd if (_pd := getattr(row, "protect_detection", None)) is not None else True
        ),
        # só None/ausente → default 100 (sem amostragem); um 0
        # explícito (rota drena tudo por sampling) é preservado, como no canary.
        sample_percent=int(
            _sp if (_sp := getattr(row, "sample_percent", None)) is not None else 100
        ),
        # suppression por assinatura (defaults = desligado).
        suppress_key=(getattr(row, "suppress_key", None) or None),
        suppress_allow=int(
            _sa if (_sa := getattr(row, "suppress_allow", None)) is not None else 0
        ),
        suppress_window_s=int(
            _sw if (_sw := getattr(row, "suppress_window_s", None)) is not None else 30
        ),
        redaction=_redaction,
        # getattr defensivo: linha antiga (pré-migração) não tem a coluna →
        # False = byte-idêntico, mesmo padrão dos campos de redução acima.
        drop_raw=bool(getattr(row, "drop_raw", False) or False),
    )


class RoutingUnavailable(RuntimeError):
    """As rotas da org não puderam ser carregadas ou compiladas: o lote NÃO sai.

    Transitório do ponto de vista do produtor — o ciclo de coleta falha, o cursor
    volta e as claims são soltas; o próximo ciclo tenta de novo (Celery re-tenta
    as tasks síncronas). Nenhum evento é perdido e nenhum sai sem as regras."""


def _load_routes_for_org(org_id: Optional[int]) -> list[Any]:
    """Rotas habilitadas e compiladas de ``org_id`` (DB síncrono). Resolvido uma
    vez por ciclo, fora do event loop, pelo chamador.

    FAIL-CLOSED (ADR-0018 Onda 0). Qualquer falha — banco fora, rota corrompida,
    spec de PII que não compila — levanta :class:`RoutingUnavailable`, nomeando a
    rota quando é ela a culpada. Antes devolvia ``[]``: sem rotas, TODO evento ia
    ao destino ``is_default`` da org — que desde o roteamento vendor-neutro pode
    ser um destino EXTERNO. Uma rota quebrada desligava em silêncio os drops (volume
    e custo explodiam) e a redação de PII (dado em claro no SIEM). Cada rota é
    compilada isoladamente só para o erro dizer QUAL rota está quebrada; o lote
    continua retido até ela ser corrigida."""
    from ..db import repository

    try:
        with database.SessionLocal() as session:
            rows = repository.RouteRepository(session).list_enabled_for_org(org_id)
    except Exception as exc:
        logger.exception("routing: falha ao carregar rotas (org=%s) — lote retido", org_id)
        raise RoutingUnavailable(f"rotas da org {org_id} indisponíveis") from exc

    compiled: list[Any] = []
    for row in rows:
        try:
            compiled.append(_compile_route_row(row))
        except Exception as exc:
            route_id = getattr(row, "id", "?")
            logger.error(
                "routing: rota %s (org=%s) não compila — entrega da org retida até a "
                "correção (fail-closed): %s",
                route_id, org_id, exc,
                extra={
                    "event": "routing.route_invalid",
                    "organization_id": org_id,
                    "route_id": str(route_id),
                },
            )
            raise RoutingUnavailable(
                f"rota {route_id} da org {org_id} inválida: {type(exc).__name__}"
            ) from exc
    return compiled


def _load_destination_residency(
    dest_ids: "set[str]", *, strict: bool = False
) -> "dict[str, Optional[str]]":
    """Carrega o mapa {destination_id → data_residency} para o conjunto de ids.

    Best-effort: falha silenciosa → retorna {} (sem enforcement, conservador
    no sentido de nunca bloquear por erro de infraestrutura). ``strict=True``
    relança: o snapshot do processor serve o último mapa bom (ADR-0018 Onda 3b).
    """
    if not dest_ids:
        return {}
    try:
        from sqlalchemy import select as _select

        with database.SessionLocal() as _db:
            rows = _db.execute(
                _select(models.Destination.id, models.Destination.data_residency).where(
                    models.Destination.id.in_(dest_ids)
                )
            ).fetchall()
        return {str(r.id): (str(r.data_residency) if r.data_residency else None) for r in rows}
    except Exception:
        if strict:
            raise
        logger.warning("routing: falha ao carregar residency de destinos — enforcement desativado")
        return {}


_SYSLOG_DEST_KINDS = ("syslog_rfc3164", "syslog_rfc5424")


def _bare_host(value: "Optional[str]") -> "Optional[str]":
    """Hostname nu (sem scheme/credencial/porta/path), lowercased. None/'' → None."""
    if not value:
        return None
    v = str(value).strip()
    if "://" in v:
        v = v.split("://", 1)[1]
    v = v.split("/", 1)[0]
    if "@" in v:
        v = v.rsplit("@", 1)[1]
    if v.startswith("["):  # IPv6 bracketed [::1]:514
        v = v[1:].split("]", 1)[0]
    elif v.count(":") == 1:  # host:port (1 colon) — corta a porta
        v = v.rsplit(":", 1)[0]
    # 2+ colons sem bracket = IPv6 literal sem porta → mantém (não corta).
    return v.lower() or None


def _load_fallback_destination_id(org_id: Optional[int], *, strict: bool = False) -> Optional[str]:
    """Vendor-neutro: id do Destination marcado ``is_default`` (catch-all).

    Resolução: o default da PRÓPRIA org tem precedência; senão um default GLOBAL
    (org IS NULL) compartilhado; senão ``None`` (→ não-roteados vão à DLQ/quarentena).
    Substitui o ``wazuh-default`` hardcoded — qualquer destino pode ser o fallback.
    Best-effort: erro/coluna ausente → ``None`` (fail-safe, sem inventar sink)."""
    try:
        from sqlalchemy import select as _select

        with database.SessionLocal() as _db:
            # default da org (precedência) → default global → None
            for _scope in ([org_id] if org_id is not None else []) + [None]:
                row = _db.execute(
                    _select(models.Destination.id)
                    .where(
                        models.Destination.is_default.is_(True),
                        models.Destination.organization_id.is_(None)
                        if _scope is None
                        else models.Destination.organization_id == _scope,
                    )
                    .limit(1)
                ).scalar_one_or_none()
                if row:
                    return str(row)
    except Exception:  # pragma: no cover — fail-safe: sem fallback inventado
        if strict:
            raise
        logger.debug("routing: falha ao resolver destino default (org=%s)", org_id, exc_info=True)
    return None


def _load_wazuh_loop_destination_ids(
    dest_ids: "set[str]", *, strict: bool = False
) -> "frozenset[str]":
    """Ids de destinos que entregam de VOLTA ao manager Wazuh.

    Qualquer syslog dest cujo host casa (exato, normalizado) o host de uma
    integração Wazuh fecha o loop fonte↔destino — não só o sentinela
    ``wazuh-default``. Match EXATO: um host que não casa nunca é suprimido (sem
    risco de perda). Best-effort: erro → frozenset() (comportamento legado)."""
    if not dest_ids:
        return frozenset()
    try:
        from sqlalchemy import select as _select

        with database.SessionLocal() as _db:
            wz_rows = _db.execute(
                _select(
                    models.Integration.api_host,
                    models.Integration.base_url,
                    models.Integration.indexer_url,
                    # o syslog dest faz loopback para o
                    # MANAGER, não para o indexer — e na topologia canônica esses
                    # hosts DIFEREM. Sem manager_url, o match falhava no deploy padrão.
                    models.Integration.manager_url,
                ).where(models.Integration.platform == "wazuh")
            ).fetchall()
            wazuh_hosts = {
                bh
                for r in wz_rows
                for bh in (
                    _bare_host(r.api_host),
                    _bare_host(r.base_url),
                    _bare_host(r.indexer_url),
                    _bare_host(r.manager_url),
                )
                if bh
            }
            if not wazuh_hosts:
                return frozenset()
            dest_rows = _db.execute(
                _select(models.Destination.id, models.Destination.config).where(
                    models.Destination.id.in_(dest_ids),
                    models.Destination.kind.in_(_SYSLOG_DEST_KINDS),
                )
            ).fetchall()
        loopy: set[str] = set()
        for r in dest_rows:
            cfg = r.config or {}
            if isinstance(cfg, str):
                import json as _json

                try:
                    cfg = _json.loads(cfg)
                except Exception:
                    cfg = {}
            host = _bare_host((cfg or {}).get("host"))
            if host and host in wazuh_hosts:
                loopy.add(str(r.id))
        if loopy:
            logger.info("routing: %d syslog dest(s) apontam ao manager Wazuh — anti-loop", len(loopy))
        return frozenset(loopy)
    except Exception:
        if strict:
            raise
        logger.warning("routing: falha ao computar destinos-loop Wazuh — só o sentinela wazuh-default")
        return frozenset()


def _capture_outcomes(org_id: Optional[int], result: Any) -> None:
    """Escreve na captura os desfechos NÃO-entregues acumulados pelo routing engine.

    Um evento entregue a N destinos gera N registros ``delivered`` (no dispatch); aqui
    tratamos o que morreu ANTES: ``dropped`` (rota action=drop), ``unrouted`` (sem rota
    e sem default → DLQ), ``loop_blocked`` (anti-loop Wazuh), ``residency_blocked``
    (por par evento×destino) e ``sampled_out`` (redução). BEST-EFFORT integral: engole
    tudo — nem a captura nem a resolução de sessões podem afetar o enfileiramento.

    Os ``getattr`` são defensivos: os testes fazem monkeypatch de ``route_batch`` com
    resultados duck-typed que não têm os campos novos."""
    if org_id is None:
        return
    try:
        # 1 resolução por lote, reusada em todos os desfechos (evita reabrir o índice
        # do org a cada bucket). [] ⇒ nada a fazer (caso comum, curto-circuitado).
        sessions = capture_session.active_sessions_sync(org_id)
        if not sessions:
            return

        def _emit(events: list, outcome: str) -> None:
            if events:
                _capture_sync(events, org_id, outcome, sessions=sessions)

        # AGRUPAR ANTES DE ESCREVER. Cada ``_capture_sync`` abre um pipeline Redis
        # PRÓPRIO e SÍNCRONO, dentro do event loop da coleta — um por evento fazia
        # um lote de 200 eventos numa rota ``action=drop`` custar até 200
        # round-trips bloqueantes.
        #
        # A chave do agrupamento NÃO é arbitrária: ``_entries_for`` aplica
        # ``route_id``/``destination_id``/``detail`` como ESCALARES a TODAS as
        # entradas do lote. Agrupar por sessão (ou por qualquer chave mais grossa)
        # gravaria todos os eventos com o MESMO route_id, corrompendo justamente o
        # campo que responde "em qual rota bateu". Por isso a chave é exatamente a
        # tupla de escalares que cada desfecho carrega.
        def _emit_grouped(items, outcome: str, keyfn, kwargsfn) -> None:
            groups: Dict[Any, list] = {}
            for item in items or ():
                groups.setdefault(keyfn(item), []).append(item[0])
            for key, envs in groups.items():
                _capture_sync(envs, org_id, outcome, sessions=sessions, **kwargsfn(key))

        # (envelope, route_id) → a rota responsável pelo drop, ESTRUTURADA
        # (campo route_id), não texto em detail: é o que responde "por que foi
        # dropado — qual regra o descartou".
        _emit_grouped(
            getattr(result, "dropped_events", None),
            capture_session.OUTCOME_DROPPED,
            lambda it: it[1] or None,
            lambda rid: {"route_id": rid},
        )
        _emit(list(getattr(result, "unrouted_events", None) or ()), capture_session.OUTCOME_UNROUTED)
        _emit_grouped(
            getattr(result, "loop_blocked_events", None),
            capture_session.OUTCOME_LOOP_BLOCKED,
            lambda it: it[1],
            lambda reason: {"detail": reason},
        )
        _emit_grouped(
            getattr(result, "residency_blocked_events", None),
            capture_session.OUTCOME_RESIDENCY_BLOCKED,
            lambda it: it[1],
            lambda dest: {"destination_id": dest},
        )
        _emit_grouped(
            getattr(result, "sampled_events", None),
            capture_session.OUTCOME_SAMPLED_OUT,
            lambda it: (it[1], it[2] or None),
            lambda key: {"destination_id": key[0], "route_id": key[1]},
        )
    except Exception:  # noqa: BLE001 — captura nunca quebra o roteamento
        logger.debug("capture: falha ao registrar desfechos do roteamento", exc_info=True)


def _enqueue_routed(
    batch: list[Dict[str, Any]],
    routes: list[Any],
    *,
    suppressed: Optional[Dict[str, "frozenset[str]"]] = None,
) -> None:
    """Split the batch per-event via the routing engine and
    enqueue one (sub-)batch per resolved destination. ALL destinations (incl. the
    Wazuh syslog destination) go through the SAME path: the Kafka ``deliver``
    topic, consumed by the ``dispatcher`` role. There is no wazuh-default
    special-case (it is a normal syslog_rfc3164 dest)."""
    from . import tracing
    from .dataplane import produce_delivery
    from .metrics import ROUTE_EVENTS, ROUTING_DECISIONS
    from .routing import route_batch

    # traceparent corrente; VAZIO ⇒ kwargs byte-idêntico (tracing off).
    tp = tracing.carrier()

    # build residency map for all destination ids referenced in routes.
    # Loaded once per batch (not per-event) for efficiency.
    _all_dest_ids: set[str] = set()
    for r in routes:
        _all_dest_ids.update(r.destination_ids)
    # No processor estes três mapas vêm do snapshot com last-known-good
    # (ADR-0018 Onda 3b): com o banco fora, a residência de dados e o anti-loop
    # continuam valendo em vez de virarem vazio. Sem snapshot (ciclo inline), a
    # leitura é a de sempre.
    _dest_key = frozenset(_all_dest_ids)
    _destination_residency = config_snapshot.read(
        "destination_residency", _dest_key,
        lambda: _load_destination_residency(_all_dest_ids, strict=True),
        lambda: _load_destination_residency(_all_dest_ids),
    )
    # destinos syslog que voltam ao manager Wazuh.
    _wazuh_loop_ids = config_snapshot.read(
        "wazuh_loop_destinations", _dest_key,
        lambda: _load_wazuh_loop_destination_ids(_all_dest_ids, strict=True),
        lambda: _load_wazuh_loop_destination_ids(_all_dest_ids),
    )
    # vendor-neutro: fallback = Destination marcado is_default p/ a org
    # (NÃO mais o wazuh-default hardcoded). None → não-roteados vão à DLQ/quarentena.
    _org_id = _batch_org_id(batch)
    _fallback_id = config_snapshot.read(
        "fallback_destination", _org_id,
        lambda: _load_fallback_destination_id(_org_id, strict=True),
        lambda: _load_fallback_destination_id(_org_id),
    )

    # sampling de redução resolvido das flags (não se reduz sem
    # medir: exige COST_METERING_ENABLED). Default OFF ⇒ route_batch byte-idêntico.
    from .routing import SamplingConfig

    _sampling = SamplingConfig(
        enabled=bool(settings.REDUCTION_SAMPLE_ENABLED and settings.COST_METERING_ENABLED),
        protect_detection_enforced=bool(settings.REDUCTION_SAMPLE_PROTECT_DETECTION),
    )

    result = route_batch(
        batch,
        routes,
        fallback_destination_id=_fallback_id,
        destination_residency=_destination_residency,
        wazuh_loop_destination_ids=_wazuh_loop_ids,
        sampling=_sampling,
        # drop não tem flag REDUCTION_* (é config de rota, sempre ativa) — a medição
        # segue só o metering de custo. Off ⇒ nenhuma serialização no ramo de drop.
        measure_drop_bytes=bool(settings.COST_METERING_ENABLED),
        suppressed=suppressed,
    )

    # ── Tap de captura: DESFECHO de cada evento que NÃO foi entregue ────
    # O engine é puro e só ACUMULA os eventos por desfecho; a escrita é aqui. Antes,
    # o único tap ficava atrás da guarda ``accepted_total > 0`` do dispatch — ou seja,
    # drop/unrouted/loop/residency/sample eram INVISÍVEIS para quem estava "escutando".
    # Resolve as sessões UMA vez por lote (não por evento nem por desfecho).
    _capture_outcomes(_org_id, result)

    # Vendor-neutro: eventos sem rota E sem fallback configurado → DLQ/quarentena
    # (zero perda, visível, replayável) em vez de um sink hardcoded.
    if result.unrouted_events:
        from .delivery import persist_batch_dlq

        logger.warning(
            "routing: %d evento(s) sem rota e sem destino default (org=%s) — DLQ "
            "(error_kind=unrouted). Configure uma rota catch-all (condition={}) ou "
            "marque um destino como default.",
            len(result.unrouted_events), _org_id,
        )
        # A DLQ é o ÚNICO destino destes eventos: se a gravação falhar, o lote
        # inteiro falha AQUI, antes de qualquer produce — o ciclo volta o cursor e
        # solta as claims, e o próximo ciclo re-tenta. Antes a falha era engolida
        # e os eventos sumiam (ADR-0018 Onda 0).
        if persist_batch_dlq(
            result.unrouted_events,
            destination_id="__unrouted__",
            error_kind="unrouted",
            organization_id=_org_id,
        ) is not True:
            raise RuntimeError(
                f"DLQ indisponível para {len(result.unrouted_events)} evento(s) "
                f"sem rota (org={_org_id}) — lote retido"
            )

    for outcome, count in (
        ("routed", result.routed),
        ("dropped", result.dropped),
        ("fallback", result.fallback),
        ("unrouted", result.unrouted),
        ("residency_blocked", result.residency_blocked),
        # fonte wazuh suprimida do catch-all (loop).
        ("loop_blocked", result.loop_blocked),
    ):
        if count:
            ROUTING_DECISIONS.labels(outcome=outcome).inc(count)

    # per-route counters (action looked up from the compiled routes) —
    # OTel-native export (ops) + native observability store (self-sufficient UI).
    if result.per_route:
        from . import observability_store as _obs

        action_by_id = {r.id: r.action for r in routes}
        for route_id, count in result.per_route.items():
            action = action_by_id.get(route_id, "route")
            ROUTE_EVENTS.labels(route_id=route_id, action=action).inc(count)
            _obs.record_counter("route", route_id, "matched", count)
            # route|drop split: os eventos casados vão para o bucket da AÇÃO da rota
            # — a UI /flow lê ``routed_per_min`` da série ``route`` e ``drop_per_min``
            # da série ``drop``.
            _obs.record_counter("route", route_id, action, count)

    # eventos amostrados PARA FORA (redução) por rota. OTel
    # (collector_events_dropped_total{reason=sample}) + série nativa da UI. getattr
    # defensivo: resiliente a um result duck-typed (mocks de teste de route_batch).
    _sampled_per_route = getattr(result, "sampled_per_route", None)
    if _sampled_per_route:
        from .metrics import EVENTS_DROPPED
        from . import observability_store as _obs_s

        for route_id, count in _sampled_per_route.items():
            EVENTS_DROPPED.labels(route_id=route_id, reason="sample").inc(count)
            _obs_s.record_counter("route", route_id, "events_dropped", count)

    # volume evitado por AMOSTRAGEM: bytes do envelope medidos no engine (por par
    # evento×destino amostrado, MESMO serializador da entrega), agregados por org →
    # bytes_saved{reason=sample} (alimenta Evitado/Redução na /cost-summary). O engine
    # só mede quando o sampling está ativo; o helper de metering é gated
    # (REDUCTION_SAMPLE + COST_METERING) e fail-closed em org. Best-effort.
    _sampled_bytes = getattr(result, "sampled_bytes_per_org", None)
    if _sampled_bytes:
        from .reduction import metering as _metering_sample

        for _s_org, _s_bytes in _sampled_bytes.items():
            _metering_sample.record_sample_saving(_s_org, _s_bytes)

    # volume evitado por rotas ``action=drop``. Mesma base do sampling (envelope,
    # serializador da entrega), medida no engine só quando ``measure_drop_bytes``.
    # Gated APENAS por COST_METERING_ENABLED — drop é config de rota, sempre ativa,
    # não uma alavanca REDUCTION_*. Passa a EXIBIR economia que antes era invisível.
    _dropped_bytes = getattr(result, "dropped_bytes_per_org", None)
    if _dropped_bytes:
        from .reduction import metering as _metering_drop

        for _d_org, _d_bytes in _dropped_bytes.items():
            _metering_drop.record_drop_saving(_d_org, _d_bytes)

    # volume evitado pelo DESCARTE DO BLOCO raw (Route.drop_raw). Série própria
    # (reason=raw_drop) porque o raw costuma ser o maior contribuinte isolado de
    # bytes — fundi-lo em trim esconderia o que a alavanca existe para provar.
    _raw_dropped_bytes = getattr(result, "raw_dropped_bytes_per_org", None)
    if _raw_dropped_bytes:
        from .reduction import metering as _metering_raw

        for _r_org, _r_bytes in _raw_dropped_bytes.items():
            _metering_raw.record_raw_drop_saving(_r_org, _r_bytes)

    for dest_id, events in result.sub_batches.items():
        if not events:
            continue
        # Vendor-neutro: TODOS os destinos (wazuh-default incluso) seguem pela
        # MESMA via — o tópico ``deliver``, consumido pelo papel dispatcher, que
        # entrega, estaciona (destino fora) ou manda à DLQ (poison).
        produce_delivery(dest_id, events, tp or None)


def _record_dest_observability(
    destination_id: str,
    accepted: int,
    rejected_count: int,
    latency_s: float,
    batch: list,
) -> None:
    """Native time-series rollups + live data-tap for a destination
    (Redis). Best-effort — the store swallows its own errors; this never affects
    delivery."""
    from . import observability_store as obs

    if accepted:
        obs.record_counter("dest", destination_id, "sent", accepted)
        # bytes (wire-proxy) entregues → série ``bytes`` no store
        # nativo, alimenta o ``bytes_per_min`` da health (eps_last_* AxoSyslog).
        nbytes = 0
        try:
            from .output._fastjson import dumps_bytes

            nbytes = sum(len(dumps_bytes(e)) for e in batch[:accepted])
            if nbytes:
                obs.record_counter("dest", destination_id, "bytes", nbytes)
        except Exception:  # pragma: no cover — best-effort, nunca afeta entrega
            pass
        # rollup de volume OUT por ORG, REUSANDO o nbytes já somado
        # (sem re-serializar). No-op quando o flag está off. Só atribui quando o lote
        # é single-org (o caso desta pipeline per-integration); lote multi-org ou sem
        # org → skip best-effort (o série per-destino acima já foi gravado). TODO o
        # bloco é best-effort: um envelope malformado (não-dict) NUNCA pode escapar e
        # falhar o dispatch (que já entregou) — mesma garantia do bloco de bytes acima.
        try:
            if metering.enabled():
                _org_ids = {
                    (e.get("_centralops") or {}).get("organization_id")
                    for e in batch[:accepted]
                    if isinstance(e, dict)
                }
                _org_ids.discard(None)
                if len(_org_ids) == 1:
                    metering.record_out(next(iter(_org_ids)), accepted, float(nbytes))
        except Exception:  # pragma: no cover — best-effort, nunca afeta entrega
            pass
    if rejected_count:
        obs.record_counter("dest", destination_id, "rejected", rejected_count)
    obs.record_latency("dest", destination_id, latency_s)
    # Live data-tap: redacted recent envelopes flowing to THIS destination.
    obs.record_tap(destination_id, batch)


def _record_lineage_for_batch(
    batch: list[Dict[str, Any]],
    destination_id: str,
    kind: str,
) -> None:
    """Write positive delivery lineage per (event_id, destination).

    Iterates the batch and calls ``lineage.record_delivery`` for each envelope
    that has a resolvable (org_id, event_id). Best-effort: the lineage module
    is fail-open; any individual failure is swallowed there. This function
    itself must never raise.
    """
    try:
        from .output.lineage import record_delivery

        now = time.time()
        for envelope in batch:
            meta = envelope.get("_centralops") or {}
            event_id: Optional[str] = meta.get("event_id") or None
            org_id_raw = meta.get("organization_id")
            if not event_id or org_id_raw is None:
                continue
            try:
                org_id = int(org_id_raw)
            except (TypeError, ValueError):
                continue
            record_delivery(
                org_id=org_id,
                event_id=event_id,
                destination_id=destination_id,
                kind=kind,
                ts=now,
            )
    except Exception:
        logger.debug(
            "_record_lineage_for_batch: erro inesperado (dest=%s) — ignorado",
            destination_id,
            exc_info=True,
        )


def _batch_org_id(batch: list[Dict[str, Any]]) -> Optional[int]:
    """organization_id do lote. Um batch é mono-integração,
    logo o ``_centralops.organization_id`` do 1º envelope é autoritativo.
    Retorna ``None`` se ausente (envelopes legados pré-S2 / fluxos sem org).

    COERÇÃO SEGURA: o ``isinstance(org_id, int)`` puro devolvia ``None`` quando o
    envelope trazia o org como STRING (``"1"``) — o que acontece depois de um
    round-trip JSON/Kafka ou num push-ingest. E ``None`` aqui faz a CAPTURA, o
    audit-ring e a LINHAGEM serem pulados em silêncio (sem log, sem métrica).
    Agora aceitamos int, string decimal e float INTEGRAL; qualquer outra coisa
    (``"abc"``, ``1.5``, ``True``) continua ``None`` — mas com log de debug, não mudo."""
    if not batch:
        return None
    meta = batch[0].get("_centralops") or {}
    org_id = meta.get("organization_id")
    if org_id is None:
        return None
    # bool é subclasse de int — True viraria org 1. Rejeita explicitamente.
    if isinstance(org_id, bool):
        pass
    elif isinstance(org_id, int):
        return org_id
    elif isinstance(org_id, float):
        if org_id.is_integer():
            return int(org_id)
    elif isinstance(org_id, str):
        try:
            return int(org_id.strip())
        except ValueError:
            pass
    logger.debug(
        "pipeline: organization_id não-coercível no envelope (type=%s) — "
        "captura/auditoria/linhagem serão puladas para este lote",
        type(org_id).__name__,
    )
    return None


def _load_destination_config(destination_id: str):
    """Carrega a config de UM destino do DB (sync). Retorna ``None`` se
    ausente ou desabilitado. Usado pelo dispatcher multi-destino."""
    from .output.destinations.registry import DestinationConfig

    with database.SessionLocal() as session:
        row = session.get(models.Destination, destination_id)
        if row is None or not row.enabled:
            return None
        try:
            cfg = json.loads(row.config or "{}")
        except json.JSONDecodeError:
            logger.warning("destino %s: config JSON corrompido, usando {}", destination_id)
            cfg = {}
        try:
            deliv = json.loads(row.delivery or "{}")
        except json.JSONDecodeError:
            deliv = {}
        return DestinationConfig(
            destination_id=row.id,
            kind=row.kind,
            config=cfg,
            delivery=deliv,
            secret_ref=row.secret_ref,
            config_version=row.config_version,
            name=row.name,
            organization_id=row.organization_id,
        )


def _chunk_batch(
    batch: list[Dict[str, Any]], max_items: int, max_bytes: int
) -> list[list[Dict[str, Any]]]:
    """Fatia o lote em chunks, fechando por ``max_items`` OU ``max_bytes`` —
    o que vier primeiro.

    ``max_bytes <= 0`` desativa o teto de bytes (fatia só por ``max_items``). O
    tamanho de um evento é estimado pelo seu JSON serializado (orjson, wire-proxy).
    Um evento isolado maior que ``max_bytes`` vira o seu próprio chunk — não há
    como fatiar abaixo de 1 evento; o sink/poison-pill (E3) lida com o excesso
    via DLQ. Sempre retorna ao menos 1 chunk (lista vazia inclusa) para o
    dispatcher exercer breaker/observability mesmo em lote vazio.
    """
    if not batch:
        return [[]]
    from .output._fastjson import dumps_bytes

    use_bytes = max_bytes > 0
    chunks: list[list[Dict[str, Any]]] = []
    cur: list[Dict[str, Any]] = []
    cur_bytes = 0
    for ev in batch:
        ev_bytes = len(dumps_bytes(ev)) if use_bytes else 0
        if cur and (
            len(cur) >= max_items
            or (use_bytes and cur_bytes + ev_bytes > max_bytes)
        ):
            chunks.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(ev)
        cur_bytes += ev_bytes
    if cur:
        chunks.append(cur)
    return chunks or [[]]


async def _send_chunk_with_retry(
    *,
    target: Any,
    chunk: list[Dict[str, Any]],
    dcfg: Any,
    dest_config: Any,
    labels: Dict[str, str],
    redis: Any,
    circuit_breaker: Any,
    persist_rejected_to_dlq: Any,
    DELIVERY_LATENCY: Any,
    DLQ_TOTAL: Any,
    EVENTS_REJECTED: Any,
    EVENTS_SENT: Any,
    BYTES_SENT: Any,
    RETRIES: Any,
    split_on_reject: bool = False,
) -> Any:
    """Send ONE chunk with exponential-backoff retry.

    Enforces:
      - ``timeout_ms`` per attempt via ``asyncio.wait_for``.
      - ``retry.enabled`` — when False, delivers once (no backoff retries).
      - ``retry.max_retries`` — after exhaustion, raises ``TransientDeliveryError``
        for the outer Celery autoretry to handle.
      - ``retry.max_elapsed_ms`` — caps the TOTAL time spent retrying this chunk;
        once exceeded it stops retrying even if ``max_retries`` is not reached.
      - Retry only on retryable failures (5xx / 429 / timeout).
        4xx / poison-pill (``result.retryable=False``) → DLQ immediately, no retry.

    Emits ``EVENTS_SENT``/``EVENTS_REJECTED``/``BYTES_SENT``/``DELIVERY_LATENCY``
    and ``RETRIES`` (one per retry attempt). Returns the last ``DeliveryResult``.
    """
    from .circuit_breaker import BreakerOpen as _BreakerOpen
    from .delivery import BatchRejected, TransientDeliveryError
    from .output._fastjson import dumps_bytes
    from .output.delivery_config import backoff_delay_s

    timeout_s = dcfg.timeout_ms / 1000.0
    retry_cfg = dcfg.retry
    # retry.enabled=False → entrega 1x (max_retries efetivo 0).
    max_retries = retry_cfg.max_retries if retry_cfg.enabled else 0
    # teto de tempo TOTAL re-tentando este chunk (None = sem teto).
    max_elapsed_s = (
        retry_cfg.max_elapsed_ms / 1000.0 if retry_cfg.max_elapsed_ms > 0 else None
    )
    loop_start = time.monotonic()
    # Bytes do chunk (wire-proxy) para BYTES_SENT — calculado uma vez.
    chunk_nbytes = sum(len(dumps_bytes(ev)) for ev in chunk)

    for attempt in range(max_retries + 1):  # attempt 0 = initial try
        if attempt > 0:
            # teto de tempo total — para de re-tentar ao exceder.
            if (
                max_elapsed_s is not None
                and (time.monotonic() - loop_start) >= max_elapsed_s
            ):
                logger.warning(
                    "dispatch: max_elapsed_ms (%d) excedido dest=%s "
                    "no attempt=%d — interrompe retries (vai à DLQ/autoretry)",
                    retry_cfg.max_elapsed_ms,
                    dest_config.destination_id,
                    attempt,
                )
                raise TransientDeliveryError(dest_config.destination_id)
            RETRIES.labels(**labels).inc()
            delay = backoff_delay_s(retry_cfg, attempt - 1)
            logger.info(
                "dispatch: retry attempt=%d/%d dest=%s — "
                "aguardando %.3fs (exponential backoff)",
                attempt,
                max_retries,
                dest_config.destination_id,
                delay,
            )
            await asyncio.sleep(delay)

        # Check breaker before each retry (state may have changed).
        await circuit_breaker.check_for_config(redis, dest_config, send_timeout_s=timeout_s)

        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                target.send_batch(chunk),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - started
            DELIVERY_LATENCY.labels(**labels).observe(elapsed)
            await circuit_breaker.record_failure_for_config(redis, dest_config)
            logger.warning(
                "dispatch: timeout (%.0f ms) dest=%s attempt=%d/%d",
                dcfg.timeout_ms,
                dest_config.destination_id,
                attempt,
                max_retries,
            )
            if attempt >= max_retries:
                raise TransientDeliveryError(dest_config.destination_id)
            continue  # retry
        except _BreakerOpen:
            raise
        except Exception as exc:  # noqa: BLE001 — classificado abaixo, nunca engolido
            # ADR-0018 Onda 0. Um erro do sender que NÃO é timeout (conexão
            # recusada/resetada, DNS, TLS, ou uma falha não classificada ao
            # formatar) subia cru até o consumer, que o tratava como
            # "não-transitório" e COMMITAVA o offset sem DLQ: perda silenciosa
            # a cada restart do destino syslog (o default). Agora é transitório:
            # re-tenta com backoff e, esgotado, vira TransientDeliveryError (o
            # consumer manda à DLQ ``exhausted``). Só erro de rede conta no
            # breaker — um evento que quebra o formatter não deve abrir o
            # disjuntor do destino inteiro.
            elapsed = time.monotonic() - started
            DELIVERY_LATENCY.labels(**labels).observe(elapsed)
            if isinstance(exc, (OSError, aiohttp.ClientError)):
                await circuit_breaker.record_failure_for_config(redis, dest_config)
            logger.warning(
                "dispatch: falha de envio %s dest=%s attempt=%d/%d",
                type(exc).__name__,
                dest_config.destination_id,
                attempt,
                max_retries,
                exc_info=not isinstance(exc, (OSError, aiohttp.ClientError)),
            )
            if attempt >= max_retries:
                raise TransientDeliveryError(dest_config.destination_id) from exc
            continue  # retry

        elapsed = time.monotonic() - started
        DELIVERY_LATENCY.labels(**labels).observe(elapsed)

        # Recusa do chunk inteiro num lote que o chamador juntou: ele re-entrega
        # registro a registro, e só o ruim vai à DLQ (e é contado) lá.
        if split_on_reject and result.rejected and not result.retryable and not result.accepted:
            raise BatchRejected(dest_config.destination_id)

        EVENTS_SENT.labels(**labels).inc(result.accepted)
        if result.accepted > 0:
            # bytes (wire-proxy) efetivamente entregues ao destino.
            BYTES_SENT.labels(**labels).inc(chunk_nbytes)
        for rej in result.rejected:
            EVENTS_REJECTED.labels(error_kind=rej.error_kind, **labels).inc()

        # 4xx / poison-pill: DLQ immediately, never retry.
        if result.rejected and not result.retryable:
            persist_ok = await asyncio.to_thread(
                persist_rejected_to_dlq, dest_config, result.rejected, chunk
            )
            if persist_ok:
                for rej in result.rejected:
                    DLQ_TOTAL.labels(
                        destination_id=dest_config.destination_id,
                        kind=dest_config.kind,
                        error_kind=rej.error_kind,
                    ).inc()
            elif result.rejected:
                # DLQ write failed — treat as transient so acks_late catches it.
                logger.error(
                    "dispatch: DLQ persist FAILED destination_id=%s "
                    "(%d rejeitados) — re-tentando lote (E3 durability)",
                    dest_config.destination_id,
                    len(result.rejected),
                )
                raise TransientDeliveryError(dest_config.destination_id)
            # No further retry for deterministic rejects — return result.
            if result.accepted > 0 and not result.retryable:
                await circuit_breaker.record_success_for_config(redis, dest_config)
            return result

        # Transient / retryable result (5xx / 429).
        if result.retryable:
            await circuit_breaker.record_failure_for_config(redis, dest_config)

            # Guard: if the sender says retryable=True but already accepted/rejected
            # events, a whole-batch retry would DUPLICATE them.
            if result.accepted or result.rejected:
                logger.error(
                    "dispatch: sender kind=%s returned retryable=True "
                    "with accepted=%d rejected=%d — whole-batch retry would "
                    "DUPLICATE accepted events (E2). Needs per-item retry before "
                    "this sender is enabled.",
                    dest_config.kind,
                    result.accepted,
                    len(result.rejected),
                )
                raise TransientDeliveryError(dest_config.destination_id)

            if attempt >= max_retries:
                raise TransientDeliveryError(dest_config.destination_id)
            continue  # retry with backoff

        # Clean delivery — heal the breaker.
        if result.accepted > 0 and not result.rejected:
            await circuit_breaker.record_success_for_config(redis, dest_config)
        return result

    # Should not reach here (loop always returns or raises), but satisfy mypy.
    raise TransientDeliveryError(dest_config.destination_id)  # pragma: no cover


class DispatchOutcome:
    """Desfecho de :func:`dispatch_batch_to_destination` quando ela NÃO levanta.

    Existe para o span de quem chamou (task Celery ou consumer Kafka) registrar
    o que aconteceu: lote desviado para a DLQ sem exceção — destino ausente,
    destino de outro tenant, eventos recusados pelo sink — saía como SUCESSO no
    APM. Volta por valor, não pelo contexto: com o loop persistente de dispatch a
    corrotina roda em outra thread, onde o span da task não é o corrente."""

    __slots__ = ("destination_kind", "accepted", "rejected", "dlq_reason", "shadow")

    def __init__(
        self,
        destination_kind: Optional[str] = None,
        accepted: int = 0,
        rejected: int = 0,
        dlq_reason: Optional[str] = None,
        shadow: bool = False,
    ) -> None:
        self.destination_kind = destination_kind
        self.accepted = accepted
        self.rejected = rejected
        self.dlq_reason = dlq_reason
        self.shadow = shadow

    def __repr__(self) -> str:  # pragma: no cover — diagnóstico
        return (
            f"DispatchOutcome(kind={self.destination_kind!r}, accepted={self.accepted}, "
            f"rejected={self.rejected}, dlq_reason={self.dlq_reason!r}, shadow={self.shadow})"
        )


#: Cliente Redis de PROCESSO para o despacho, publicado por quem tem loop de vida
#: longa (o consumer do ``dispatcher``, ADR-0018 Onda 3f). Sem ele (tasks Celery,
#: cujo loop morre a cada task) cada lote cria e fecha o seu.
DISPATCH_REDIS: "ContextVar[Optional[Any]]" = ContextVar("dispatch_redis", default=None)


async def dispatch_batch_to_destination(
    destination_id: str, batch: list[Dict[str, Any]], *, split_on_reject: bool = False
) -> DispatchOutcome:
    """Worker de dispatch **por destino**.

    ``split_on_reject``: recusa permanente de um chunk inteiro levanta
    ``BatchRejected`` em vez de ir à DLQ (o drenador do estacionamento junta
    vários registros e precisa isolar o ruim).

    Totalmente funcional.  Resolve o destino, decifra secrets,
    verifica circuit breaker, fatia o lote em chunks
    de ``batch.max_items``, envia cada chunk com timeout e retry
    exponencial, persiste rejeições parciais na DLQ e
    propaga erros transitórios como ``TransientDeliveryError`` para o
    autoretry do Celery.

    Enforcement:
      - ``batch.max_items``  → chunk size enforced here.
      - ``timeout_ms``       → asyncio.wait_for per send.
      - ``retry``            → exponential backoff per chunk, max_retries honoured.

    Este caminho ENTREGA TODOS os destinos, INCLUSIVE o
    ``wazuh-default`` (kind syslog_rfc3164 — mesmo wire RFC3164). Não há mais lane
    dedicada Wazuh; este é o único caminho de entrega por destino.
    """
    from ..core.secrets import get_default_backend
    from . import circuit_breaker
    from .celery_app import get_worker_redis
    from .delivery import BatchRejected, TransientDeliveryError, persist_rejected_to_dlq
    from .metrics import (
        BYTES_SENT,
        DELIVERY_LATENCY,
        DLQ_TOTAL,
        EVENTS_REJECTED,
        EVENTS_SENT,
        RETRIES,
    )
    from .output.concurrency_pool import get_semaphore  # per-loop, 2nd layer
    from .output.delivery_config import parse_delivery_lenient
    from .output.destination_cache import get_destination
    from .output.destination_limiter import DestinationLimiter  # cross-process

    dest_config = await asyncio.to_thread(_load_destination_config, destination_id)
    if dest_config is None:
        # Destino deletado/desabilitado DEPOIS do enqueue. No fan-out
        # aditivo o Wazuh já tem o lote inteiro, então uma cópia perdida era
        # aceitável. Mas no roteamento AUTORITATIVO estes eventos podem
        # não ter outra cópia — descartar seria PERDA SILENCIOSA. Preservamos na
        # DLQ (recuperável) em vez de no-op, mantendo a garantia de zero perda.
        from .delivery import persist_batch_dlq
        from .metrics import DISPATCH_FAILURES

        logger.warning(
            "dispatch: destino %s ausente/desabilitado — "
            "persistindo lote na DLQ (error_kind=destination_missing, zero perda)",
            destination_id,
        )
        if not await asyncio.to_thread(
            persist_batch_dlq,
            batch,
            destination_id=destination_id,
            error_kind="destination_missing",
            organization_id=_batch_org_id(batch),
        ):
            # Sem DLQ gravada o lote não tem cópia: quem chamou não pode commitar.
            raise TransientDeliveryError(destination_id)
        DISPATCH_FAILURES.labels(
            target="destination", reason="destination_missing", destination_id=destination_id
        ).inc()
        await _capture_delivery_failed(
            batch, destination_id, "destino ausente/desabilitado (DLQ)"
        )
        return DispatchOutcome(rejected=len(batch), dlq_reason="destination_missing")

    # Tenancy invariant: cross-tenant fail-closed guard.
    # Uma rota mal-escopada/global pode nomear um Destination de OUTRO tenant; entregar
    # vazaria os eventos do tenant A para o sink do tenant B. O consumer do data-plane
    # despacha puramente por destination_id, então este é o chokepoint que torna o
    # organization_id (que já sobrevive ao hop Kafka) DECISIVO no lado de consumo.
    # Destinos globais (org=NULL) seguem permitidos (wazuh-default, sinks globais
    # compartilhados). Cobre AMBAS as lanes (consumer Kafka + worker Celery chamam aqui).
    _batch_org = _batch_org_id(batch)
    if (
        dest_config.organization_id is not None
        and _batch_org is not None
        and dest_config.organization_id != _batch_org
    ):
        from .delivery import persist_batch_dlq
        from .metrics import DISPATCH_FAILURES

        logger.error(
            "dispatch: CROSS-TENANT recusado dest=%s dest_org=%s batch_org=%s "
            "— lote p/ DLQ (error_kind=cross_tenant_destination, fail-closed)",
            destination_id, dest_config.organization_id, _batch_org,
        )
        if not await asyncio.to_thread(
            persist_batch_dlq,
            batch,
            destination_id=destination_id,
            error_kind="cross_tenant_destination",
            organization_id=_batch_org,
        ):
            # Sem DLQ gravada o lote não tem cópia: quem chamou não pode commitar.
            raise TransientDeliveryError(destination_id)
        DISPATCH_FAILURES.labels(
            target="destination", reason="cross_tenant_destination", destination_id=destination_id
        ).inc()
        await _capture_delivery_failed(
            batch, destination_id, "destino de outro tenant (fail-closed, DLQ)"
        )
        return DispatchOutcome(
            destination_kind=dest_config.kind,
            rejected=len(batch),
            dlq_reason="cross_tenant_destination",
        )

    # parse the validated delivery policy once (breaker/concurrency/
    # backpressure/shadow). Lenient — never raises on a bad row.
    dcfg = parse_delivery_lenient(dest_config.kind, dest_config.delivery)

    # Forma do payload nos registros de captura DESTE dispatch. Vira
    # ``aggregate_metric`` se o coalesce reatribuir o lote (abaixo).
    _cap_payload_kind = capture_session.PAYLOAD_ENVELOPE

    # agregação log→métrica ANTES do chunk (torna o rollup por-destino
    # real). Opt-in por-destino (aggregate.group_by não-vazio) + gated pelas flags. Fail-
    # open anti-OOM dentro de coalesce. Detecção nunca é agregada (é opt-in por-destino —
    # quem alimenta detecção não recebe aggregate). record_saving atribui os bytes evitados.
    if (
        settings.REDUCTION_AGGREGATE_ENABLED
        and settings.COST_METERING_ENABLED
        and dcfg.aggregate.group_by
    ):
        from .reduction import metering as _agg_metering
        from .reduction.aggregate import coalesce as _coalesce

        batch, _agg_bytes, _agg_events = _coalesce(
            batch, dcfg.aggregate.group_by, dcfg.aggregate.max_groups
        )
        if _agg_events:
            # A partir daqui ``batch`` NÃO são mais os eventos originais: são
            # metric-events sintéticos. O evento individual nunca sai por este
            # destino, e nenhum desenho de captura recupera isso — o rótulo é a
            # única forma honesta de a tela não prometer o que não existe.
            _cap_payload_kind = capture_session.PAYLOAD_AGGREGATE_METRIC
            _agg_metering.record_saving(
                dest_config.organization_id, destination_id, "aggregate", bytes_=float(_agg_bytes)
            )
            logger.info(
                "aggregate: dest=%s colapsou %d evento(s) (%d bytes) por %s",
                destination_id, _agg_events, _agg_bytes, dcfg.aggregate.group_by,
            )

    # resolve secret_ref via secrets backend when present.
    secrets = (
        await asyncio.to_thread(get_default_backend)
        if dest_config.secret_ref
        else None
    )
    target = await get_destination(dest_config, secrets)
    labels = {"destination_id": dest_config.destination_id, "kind": dest_config.kind}

    # Shadow mode: format + measure, DO NOT deliver. No send, no breaker, no
    # DLQ, no Redis. A destination flagged ``delivery.shadow=true`` exercises its
    # formatter against real routed traffic (canary/preview) without emitting a
    # single byte to the sink — safe SIEM-to-SIEM cutover rehearsal.
    if dcfg.shadow:
        from .metrics import SHADOW_EVENTS, SHADOW_LATENCY

        started = time.monotonic()
        formatted = 0
        for envelope in batch:
            try:
                target.format(envelope)
                formatted += 1
            except NotImplementedError:
                # kind without a decoupled formatter — count as a shadow pass.
                formatted += 1
            except Exception:
                logger.debug(
                    "shadow: falha ao formatar 1 evento dest=%s (sinal de shadow)",
                    dest_config.destination_id,
                    exc_info=True,
                )
        SHADOW_LATENCY.labels(**labels).observe(time.monotonic() - started)
        SHADOW_EVENTS.labels(**labels).inc(formatted)
        logger.info(
            "E7 shadow: dest=%s formatou %d/%d eventos (SEM entrega)",
            dest_config.destination_id, formatted, len(batch),
        )
        return DispatchOutcome(destination_kind=dest_config.kind, shadow=True)

    # circuit breaker guard + bulkhead + chunked send.
    shared_redis = DISPATCH_REDIS.get()
    redis = shared_redis if shared_redis is not None else get_worker_redis()
    try:
        # fatia o lote por max_items E max_bytes (o que fechar
        # primeiro), de modo que um sink com teto próprio de tamanho não rejeite
        # o lote inteiro nem receba um payload maior que ``batch.max_bytes``.
        chunks: list[list[Dict[str, Any]]] = _chunk_batch(
            batch, dcfg.batch.max_items, dcfg.batch.max_bytes
        )

        # Bulkhead — two layers acquired ONCE around ALL chunk sends for this
        # destination (a slow sink must not starve others, nor be hammered by
        # N workers at N×cap):
        #   1. cross-process: a global Redis lease caps concurrent send_batch for
        #      this destination across ALL prefork workers/hosts (ceiling =
        #      dcfg.concurrency). Fail-open — a Redis fault NEVER blocks delivery.
        #   2. per-loop: the asyncio.Semaphore bounds intra-process fan-out.
        dest_limiter = DestinationLimiter(redis)
        sem = get_semaphore(dest_config.destination_id, dcfg.concurrency)
        async with dest_limiter.slot(
            dest_config.destination_id, dcfg.concurrency
        ), sem:
            last_result = None
            # Acumuladores cross-chunk para observability e lineage corretos.
            # Corrige sub-report de lotes multi-chunk.
            accepted_total: int = 0
            rejected_total: int = 0
            # IDs rejeitados em qualquer chunk com 4xx (retryable=False).
            # Usado para excluir esses eventos do registro de lineage.
            rejected_event_ids: set[str] = set()
            # Tempo de ENTREGA do lote (todos os chunks + retries), para a série
            # nativa ``latency`` que a UI de /destinations lê. A latência já era
            # medida por chunk em DELIVERY_LATENCY.observe, mas só ia para o
            # OTel/Prometheus — o call-site abaixo passava 0.0 literal para o
            # store nativo, e record_counter descarta zero, então a série
            # ``latency_avg`` NUNCA teve um único ponto. O card "latência média"
            # ficava permanentemente vazio e a doc de SLO mandava olhar um número
            # que não existia.
            _delivery_started = time.monotonic()
            for chunk in chunks:
                last_result = await _send_chunk_with_retry(
                    target=target,
                    chunk=chunk,
                    dcfg=dcfg,
                    dest_config=dest_config,
                    labels=labels,
                    redis=redis,
                    circuit_breaker=circuit_breaker,
                    persist_rejected_to_dlq=persist_rejected_to_dlq,
                    DELIVERY_LATENCY=DELIVERY_LATENCY,
                    DLQ_TOTAL=DLQ_TOTAL,
                    EVENTS_REJECTED=EVENTS_REJECTED,
                    EVENTS_SENT=EVENTS_SENT,
                    BYTES_SENT=BYTES_SENT,
                    RETRIES=RETRIES,
                    split_on_reject=split_on_reject,
                )
                accepted_total += last_result.accepted
                rejected_total += len(last_result.rejected)
                # Acumula event_ids rejeitados com 4xx (não-retryable) para
                # excluir do lineage — esses eventos foram para a DLQ, não
                # devem contar como "delivered".
                if last_result.rejected and not last_result.retryable:
                    for rej in last_result.rejected:
                        rejected_event_ids.add(rej.event_id)

        # native observability rollups — best-effort, off the event loop.
        # Usa os TOTAIS acumulados cross-chunk em vez de last_result (lotes
        # multi-chunk reportavam apenas o último chunk).
        if last_result is not None:
            await asyncio.to_thread(
                _record_dest_observability,
                dest_config.destination_id,
                accepted_total,
                rejected_total,
                # Tempo de entrega REAL do lote (soma dos chunks + retries).
                # Era 0.0 literal, e como record_counter descarta zero a série
                # ``latency`` nunca recebia um ponto — ver o comentário no início
                # do laço de chunks.
                max(time.monotonic() - _delivery_started, 0.0),
                batch,
            )

        # Audit ring: record WHAT was dispatched so the /config
        # "Auditoria" panel (and the capture/listening mode) can show the wire
        # payloads for troubleshooting. The write-path was lost in the data-plane
        # split — record_batch() existed but was no longer called from
        # any dispatch path. Best-effort, gated on actual delivery, off the event
        # loop's critical section: NEVER affects the dispatch outcome.
        if redis is not None and last_result is not None and accepted_total > 0:
            from . import audit_buffer

            _audit_org = _batch_org_id(batch)
            if _audit_org is not None:
                _dkind = getattr(dest_config, "kind", None)
                _syslog_fmt = (
                    "rfc3164"
                    if _dkind == "syslog_rfc3164"
                    else "rfc5424"
                    if _dkind == "syslog_rfc5424"
                    else None
                )
                try:
                    await audit_buffer.record_batch(
                        redis, batch, _audit_org, syslog_format=_syslog_fmt
                    )
                except Exception:  # pragma: no cover — auditoria nunca quebra o dispatch
                    logger.debug(
                        "audit_buffer.record_batch falhou (não-fatal)", exc_info=True
                    )

        # Captura (/config "escuta"): DESFECHO por destino. Fora da guarda
        # ``accepted_total > 0`` de propósito — um lote 100% rejeitado/falho é
        # exatamente o que o operador precisa ver ("saiu ou morreu no sink?").
        # Auditoria e captura são INDEPENDENTEMENTE best-effort: uma falha numa não
        # impede a outra, e NENHUMA afeta o dispatch.
        # try/except PRÓPRIO (espelha o do audit_buffer acima): ``_capture_outcome`` já
        # é best-effort internamente, mas o código AQUI não era — as list-comprehensions
        # chamam ``e.get(...)`` e um envelope não-dict no lote levantaria AttributeError
        # dentro do try grande do dispatch, cujo handler RE-LEVANTA. Captura nunca pode
        # derrubar a entrega.
        try:
            _cap_org = _batch_org_id(batch)
            if _cap_org is not None and not likely_no_session(_cap_org):
                from .capture_session import OUTCOME_DELIVERED, OUTCOME_DELIVERY_FAILED

                # UMA resolução por lote, reusada nos dois desfechos. Sem isto cada
                # ``_capture_outcome`` refaz 1 SMEMBERS + N HGETALL, pagando também
                # o hop de thread-pool duas vezes por lote por destino. Simetria
                # com ``_capture_outcomes`` do roteamento, que já resolvia uma vez.
                _cap_sessions = await asyncio.to_thread(
                    capture_session.active_sessions_sync, _cap_org
                )
                _rejected_ids = rejected_event_ids if last_result is not None else set()
                if last_result is None:
                    # nenhum chunk chegou a ser enviado (lote vazio) — nada a registrar.
                    _accepted_envs, _failed_envs = [], []
                elif accepted_total <= 0:
                    _accepted_envs, _failed_envs = [], list(batch)
                elif _rejected_ids:
                    _accepted_envs = [
                        e for e in batch
                        if isinstance(e, dict)
                        and (e.get("_centralops") or {}).get("event_id") not in _rejected_ids
                    ]
                    _failed_envs = [
                        e for e in batch
                        if isinstance(e, dict)
                        and (e.get("_centralops") or {}).get("event_id") in _rejected_ids
                    ]
                else:
                    _accepted_envs, _failed_envs = list(batch), []
                # PÓS pii_redaction, PÓS drop_raw e PÓS aggregate — é o único
                # ponto onde o payload é o que de fato foi para o destino.
                # ``pii_redacted`` reflete a rota: um destino com redação ligada
                # tem o envelope já redigido AQUI, mas NÃO nos registros
                # pré-entrega (dropped/sampled_out), que trazem o dado em claro.
                # WIRE, opt-in por sessão. Este é o ÚNICO ponto onde o ``target``
                # construído e o lote PÓS-transformação coexistem — e portanto a
                # única forma de o selo ``exact`` ser verdadeiro. Renderizar a
                # partir da entrada do ring seria mentira: lá o payload já passou
                # por ``_redact``, que reescreve toda string.
                #
                # OFF por default: com ``capture_wire=0`` o dispatcher não paga
                # NADA a mais que hoje.
                _cap_wires = None
                if any(
                    capture_admission.session_params(m)[2] for m in _cap_sessions
                ):
                    try:
                        from .output import wire_preview

                        _cap_wires = [
                            wire_preview.render(target, _e) for _e in _accepted_envs
                        ]
                        # ``_redact`` sobre o TEXTO (não sobre o objeto): preserva
                        # a fidelidade do que foi formatado e ainda scrubba
                        # segredo — o wire de webhook/HEC carrega token no corpo
                        # em alguns kinds.
                        for _w in _cap_wires:
                            if isinstance(_w, dict) and isinstance(_w.get("text"), str):
                                _w["text"] = _redact_secrets_text(_w["text"])
                    except Exception:  # noqa: BLE001 — wire nunca quebra a entrega
                        _cap_wires = None
                        logger.debug("capture: falha ao materializar wire", exc_info=True)

                _cap_kw = dict(
                    destination_id=dest_config.destination_id,
                    sessions=_cap_sessions,
                    stage=capture_session.STAGE_DELIVERED,
                    payload_kind=_cap_payload_kind,
                    pii_redacted=bool(getattr(dest_config, "pii_redaction", None)),
                    destination_kind=getattr(dest_config, "kind", None),
                    dest_config_version=str(
                        getattr(dest_config, "config_version", "") or ""
                    )
                    or None,
                )
                await _capture_outcome(
                    _accepted_envs, _cap_org, OUTCOME_DELIVERED,
                    wires=_cap_wires, **_cap_kw
                )
                await _capture_outcome(
                    _failed_envs, _cap_org, OUTCOME_DELIVERY_FAILED,
                    detail="sink rejeitou/não aceitou o lote", **_cap_kw
                )
        except Exception:  # noqa: BLE001 — captura nunca quebra a entrega
            logger.debug("capture: falha ao registrar desfecho de entrega", exc_info=True)

        # lineage — record positive delivery per (event_id, dest).
        # Best-effort (fail-open), gated by LINEAGE_ENABLED.  Runs only when
        # at least one event was accepted (last_result may be None for empty
        # batches; skip in that case to avoid pointless Redis round-trips).
        #
        # Correção: passa apenas os envelopes ACEITOS (exclui os
        # event_ids presentes em rejected_event_ids de chunks 4xx). Sem
        # granularidade por item no resultado, filtramos pelo conjunto de
        # IDs rejeitados que o sender devolveu nos RejectedEvent.
        if last_result is not None and accepted_total > 0:
            if rejected_event_ids:
                accepted_envelopes = [
                    env for env in batch
                    if (env.get("_centralops") or {}).get("event_id")
                    not in rejected_event_ids
                ]
            else:
                accepted_envelopes = batch
            await asyncio.to_thread(
                _record_lineage_for_batch,
                accepted_envelopes,
                dest_config.destination_id,
                dest_config.kind,
            )

    except circuit_breaker.BreakerOpen:
        # terminal — propagate to the dispatcher, which parks the batch in
        # ``deliver.parked`` until the destination is back (ADR-0018 Onda 4a).
        # Registra o desfecho ANTES de propagar (best-effort: não mascara o erro) —
        # sem isto, "o breaker abriu" é justamente o caso invisível na escuta.
        await _capture_delivery_failed(batch, destination_id, "circuit breaker aberto")
        raise
    except BatchRejected:
        # Não é desfecho: os mesmos eventos voltam em seguida, um registro por vez.
        raise
    except Exception as _dispatch_exc:  # noqa: BLE001 — só observa e re-levanta
        await _capture_delivery_failed(
            batch, destination_id, f"falha de entrega: {type(_dispatch_exc).__name__}"
        )
        raise
    finally:
        # Best-effort close: a dead Redis client must not turn a delivered batch
        # into a task failure. O cliente de processo é de quem o publicou.
        try:
            if shared_redis is None:
                await redis.aclose()
        except Exception:  # pragma: no cover - defensive
            logger.debug(
                "dispatch: redis.aclose() falhou (ignorado)",
                exc_info=True,
            )
    # ``BYTES_SENT`` é incrementado em ``_send_chunk_with_retry`` com os
    # bytes (wire-proxy) do chunk efetivamente entregue.
    # Rejeitados que chegaram aqui (sem exceção) já foram para a DLQ.
    return DispatchOutcome(
        destination_kind=dest_config.kind,
        accepted=accepted_total,
        rejected=rejected_total,
    )
