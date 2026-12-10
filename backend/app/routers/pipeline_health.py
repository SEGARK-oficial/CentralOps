"""Router para saúde do pipeline de normalização por integration.

Endpoint novo — completamente separado de
``routers/integrations.py`` para não inflar aquele módulo.
NÃO executa chamadas live ao vendor; agrega métricas persistidas
em CollectionState, UnknownField, QuarantineEvent e MappingDefinition.

Endpoints expostos:
- ``GET /api/integrations/{integration_id}/pipeline-health``
- ``GET /api/integrations/pipeline-health``  (bulk, todos acessíveis ao user)
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import List, Literal, Optional

import redis.asyncio as redis_async
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..core import auth as app_auth
from ..core import tenant
from ..core.config import settings
from ..core.datetime_utils import UtcDateTime
from ..core.errors import ApiError
from ..db import database, models

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/integrations", tags=["pipeline-health"])

# TTL do cache em segundos
_CACHE_TTL = 60
# Janela do snapshot para cálculo de events_per_minute
_SNAPSHOT_TTL = 300  # 5 minutos

# Atraso de watermark a partir do qual um ciclo que bateu o teto de páginas passa
# a contar como BACKLOG (e não como pico absorvido).
#
# 30 min = 6x a cadência do stream mais lento declarado por um plugin (5 min) e
# 15x a do mais rápido em uso (2 min, wazuh detections) — ou seja, ~10 ciclos
# capados seguidos sem recuperar terreno. Um pico que o teto drena em um ou dois
# ciclos NÃO acende nada; o coletor do incidente que originou isto estava 15h
# atrás, 30x o limiar. Abaixo de ~10 min o indicador dispararia em rajada normal
# e o operador aprenderia a ignorá-lo — que é exatamente como se perde um alarme.
#
# Fica aqui e não em ``core/config.py`` de propósito: o número é derivado da
# cadência de coleta, que é declarada em CÓDIGO por cada plugin
# (``CollectorRegistration.schedule``). Um env que afrouxa o limiar sem mexer na
# cadência só serve para silenciar o sinal.
_BACKLOG_LAG_THRESHOLD_SECONDS = 30 * 60

#: Quantas CADÊNCIAS um stream pode perder antes de ser considerado PARADO.
#: Três ciclos não é jitter de scheduler nem um ciclo que atrasou — é falha.
_STALE_STREAM_CADENCE_FACTOR = 3

#: Piso absoluto do limiar acima. Sem ele, um stream de cadência curta (push
#: drena buffer a cada 20s) dispararia com 1 min de atraso e o indicador
#: queimaria na primeira semana.
_STALE_STREAM_MIN_SECONDS = 300


# ── Schemas ───────────────────────────────────────────────────────────

#: ``paused`` = coleta pausada pelo operador (``integration.pause``). Tem
#: precedência sobre os demais: o atraso de uma integração pausada é ESPERADO e
#: pintá-la de "unhealthy" mandaria o plantão atrás de um problema que não existe.
HealthStatus = Literal["healthy", "degraded", "unhealthy", "unknown", "paused"]


class IntegrationPipelineHealth(BaseModel):
    """Saúde do pipeline de normalização de uma integration.

    Todos os campos exceto ``integration_id``, ``status``,
    ``drift_count_24h``, ``quarantine_count_24h`` e ``cached_at``
    podem ser ``None`` quando dados insuficientes estão disponíveis.

    ``events_per_minute`` é aproximado — baseado em deltas de contadores
    cumulativos (``CollectionState.events_collected_total``) comparados
    com snapshot Redis 5 min atrás. Não representa eventos/min exatos
    em cenários de restart do worker ou reset de contador.

    **Agregação de N streams em um número (watermark_lag_seconds /
    backlog_detected): pelo PIOR stream** — o maior atraso e o OU dos tetos
    atingidos. Não é soma (atraso de streams paralelos não se acumula: dois
    streams 1h atrás não são 2h de atraso) nem média (que faz um stream 15h atrás
    sumir atrás de três em dia — a forma EXATA do incidente que motivou o campo).
    O card responde "o pipeline desta integração está em dia?", e a resposta é
    não se qualquer stream não estiver.

    Note a divergência deliberada de ``lag_seconds``, que agrega por
    ``max(last_success_at)`` — o stream que coletou MAIS recentemente, portanto o
    mais otimista. São perguntas diferentes: ``lag_seconds`` responde "alguma
    coleta terminou agora?", ``watermark_lag_seconds`` responde "até onde na linha
    do tempo do fornecedor nós chegamos?". Foi por só existir a primeira que um
    coletor 15h atrasado reportou ``lag_seconds: 0`` e ``healthy`` por semanas.

    ``stale_stream`` é a terceira pergunta, e agrega pelo PIOR: "algum stream
    parou de rodar?". As outras duas não a respondem. ``lag_seconds`` é cego
    porque os streams vivos reescrevem o máximo a cada ciclo; e
    ``watermark_lag_seconds`` também é, porque um stream parado mantém o watermark
    parado, que é indistinguível de uma fonte sem eventos no período. Só a
    comparação de CADA stream com a PRÓPRIA cadência separa "não veio nada" de
    "não rodou" — um limiar único não serve, porque a frota vai de 20s (push) a
    horas (bulk).
    """

    integration_id: int
    status: HealthStatus
    events_per_minute: Optional[float]
    lag_seconds: Optional[int]
    #: ``agora − min(CollectionState.watermark_at)`` — o atraso REAL do pior
    #: stream. ``None`` é resposta legítima e significa "não medível": cursor não
    #: temporal (o coletor não implementa ``watermark_at``) ou nenhum ciclo ainda
    #: gravou watermark. NÃO confundir com 0, que afirmaria "em dia".
    #:
    #: Sem default de propósito: uma entrada de cache escrita pela versão
    #: ANTERIOR (TTL 60s, sobrevive ao deploy) falha a validação e é recomputada,
    #: em vez de responder "sem backlog" por um minuto.
    watermark_lag_seconds: Optional[int]
    #: Algum stream terminou o último ciclo no teto de páginas ⇒ sobrou trabalho.
    #: Sozinho não caracteriza problema (um teto que absorve o pico é o teto
    #: funcionando); é o par com ``watermark_lag_seconds`` que caracteriza.
    backlog_detected: bool
    last_error: Optional[str]
    last_success_at: Optional[UtcDateTime]
    #: Nome do stream PARADO — o que mais perdeu ciclos em relação à PRÓPRIA
    #: cadência. ``None`` = nenhum stream desta integração está parado.
    #:
    #: Existe porque ``lag_seconds`` agrega por ``max(last_success_at)`` e
    #: portanto é cego para o caso em que UM stream morre enquanto os irmãos
    #: seguem coletando: os vivos reescrevem o máximo a cada ciclo e o card
    #: responde ``healthy``. Incidente ago/2026 — integração com 4 streams,
    #: um deles parado há 364 min, ``status: healthy, lag_seconds: 18``.
    #:
    #: Sem default de propósito (mesmo motivo de ``watermark_lag_seconds``):
    #: entrada de cache da versão anterior falha a validação e é recomputada.
    stale_stream: Optional[str]
    #: ``agora − last_success_at`` do stream nomeado em ``stale_stream``.
    stale_stream_lag_seconds: Optional[int]
    mapped_field_ratio: Optional[float]
    drift_count_24h: int
    quarantine_count_24h: int
    cached_at: UtcDateTime
    #: Desde quando a coleta está pausada (só com ``status == "paused"``).
    paused_at: Optional[UtcDateTime] = None


class BulkPipelineHealthResponse(BaseModel):
    """Resposta do endpoint bulk de pipeline-health."""

    items: List[IntegrationPipelineHealth]
    total: int
    cached_at: UtcDateTime


# ── Lógica pura (sem cache — testável isolada) ────────────────────────


def _worst_stale_stream(
    db: Session,
    integration_id: int,
    platform: Optional[str],
    now: datetime,
) -> "tuple[Optional[str], Optional[int]]":
    """O stream que mais perdeu ciclos em relação à PRÓPRIA cadência.

    Retorna ``(stream, lag_seconds)`` ou ``(None, None)`` quando nenhum stream
    passou do limiar. O limiar é por stream —
    ``max(_STALE_STREAM_MIN_SECONDS, cadência × _STALE_STREAM_CADENCE_FACTOR)`` —
    porque a frota vai de 20s a horas: um valor único ou não pega o stream de
    cadência longa, ou pinta de vermelho todo stream de cadência curta.

    Ordena por RAZÃO (atraso ÷ limiar), não por segundos absolutos. Um stream de
    1 min parado há 10 (10× a própria cadência, quebrado) importa mais que um de
    1h parado há 70 (1,2×, provavelmente só jitter) — mesmo o segundo tendo o
    número maior. O campo devolvido continua em segundos, que é o que o operador
    lê.

    Fail-open em duas frentes, ambas deliberadas: stream que o registry não
    resolve é PULADO (sem cadência não há limiar, e inventar um alarmaria por
    ruído), e ``last_success_at IS NULL`` também (nunca coletou não tem baseline
    de onde medir — esse caso já é ``unknown`` no nível da integração).
    """
    if not platform:
        return (None, None)

    try:  # lazy: routers não importa collectors no topo (peso de import + ciclo)
        from ..collectors.registry import get as _registry_get
    except Exception:  # pragma: no cover — sem registry não há cadência a comparar
        return (None, None)

    rows = db.execute(
        select(
            models.CollectionState.stream,
            models.CollectionState.last_success_at,
        ).where(
            models.CollectionState.integration_id == integration_id,
            models.CollectionState.last_success_at.isnot(None),
        )
    ).all()

    worst_stream: Optional[str] = None
    worst_lag: Optional[int] = None
    worst_ratio = 1.0  # só entra quem PASSOU do próprio limiar (razão > 1)

    for row in rows:
        try:
            cadence = int(_registry_get(platform, row.stream).schedule.total_seconds())
        except Exception:  # noqa: BLE001 — stream fora do registry: sem limiar
            continue
        if cadence <= 0:
            continue
        threshold = max(
            _STALE_STREAM_MIN_SECONDS, cadence * _STALE_STREAM_CADENCE_FACTOR
        )
        lag = max(0, int((now - row.last_success_at).total_seconds()))
        ratio = lag / threshold
        if ratio > worst_ratio:
            worst_ratio = ratio
            worst_stream = row.stream
            worst_lag = lag

    return (worst_stream, worst_lag)


def _determine_status(
    last_success_at: Optional[datetime],
    lag_seconds: Optional[int],
    consecutive_failures_max: int,
    last_error: Optional[str],
    backlog_detected: bool = False,
    backlog_lag_seconds: Optional[int] = None,
    stale_stream: Optional[str] = None,
) -> HealthStatus:
    """Determina status de saúde a partir dos indicadores do pipeline.

    Regras (em ordem de prioridade):
    1. ``unknown`` — nunca coletou (last_success_at IS NULL).
    2. ``unhealthy`` — lag > 300s OU consecutive_failures >= 3 OU algum stream
       parado (``stale_stream``).
    3. ``degraded`` — backlog confirmado OU last_error presente.
    4. ``healthy`` — caso contrário.

    **Stream parado é ``unhealthy``, e não ``degraded``.** A régua da regra 2 é
    "parou de coletar", e é exatamente isso que aconteceu — só que num stream, e
    não na integração inteira. Rebaixar para ``degraded`` porque os irmãos ainda
    coletam é a mesma anistia que ``max(last_success_at)`` já dava, com outro
    nome. Repare que ``lag_seconds`` sozinho NUNCA pega este caso: ele é o
    máximo, e os streams vivos o reescrevem a cada ciclo.

    **Backlog confirmado exige as DUAS condições**: o último ciclo parou no teto
    de páginas (``backlog_detected``) E o watermark está mais de
    ``_BACKLOG_LAG_THRESHOLD_SECONDS`` atrás. Nenhuma das duas serve sozinha:

    - watermark atrasado SEM teto = stream sem eventos no período, watermark
      legitimamente parado. Escalar aqui pintaria de amarelo metade da frota
      (todo stream silencioso) e queimaria o indicador na primeira semana.
    - teto SEM watermark atrasado = pico absorvido dentro da janela, ou seja, o
      teto por ciclo fazendo exatamente o que existe para fazer.

    ``backlog_lag_seconds`` é o atraso do stream QUE BATEU O TETO — o par vem do
    mesmo stream, senão um stream capado porém em dia mais outro parado porém
    silencioso se somariam num backlog que não existe. ``None`` significa cursor
    não temporal: sem watermark não há como PROVAR atraso, e ausência de prova
    não escala.

    **Backlog é ``degraded``, não ``unhealthy``**, e a diferença é operacional:
    hoje ``unhealthy`` quer dizer "parou de coletar" e a reação é credencial,
    rede, token. Backlog quer dizer "coleta, mas atrasada" e a reação é outra —
    afrouxar o teto por ciclo, apertar o filtro de coleta, dar mais worker.
    Colapsar os dois no mesmo rótulo devolveria ao operador a ambiguidade que
    este campo existe para desfazer, e ainda faria a fila de plantão tratar uma
    rajada absorvível como queda. Um stream que está PARADO *e* atrasado já cai
    na regra 2 (falhas/lag) antes de chegar aqui.
    """
    if last_success_at is None:
        return "unknown"
    if lag_seconds is not None and lag_seconds > 300:
        return "unhealthy"
    if consecutive_failures_max >= 3:
        return "unhealthy"
    if stale_stream is not None:
        return "unhealthy"
    if (
        backlog_detected
        and backlog_lag_seconds is not None
        and backlog_lag_seconds > _BACKLOG_LAG_THRESHOLD_SECONDS
    ):
        return "degraded"
    if last_error:
        return "degraded"
    return "healthy"


def compute_pipeline_health(
    db: Session,
    integration_id: int,
    *,
    events_per_minute: Optional[float] = None,
    cached_at: Optional[datetime] = None,
) -> IntegrationPipelineHealth:
    """Computa métricas de saúde do pipeline a partir do banco.

    Realiza até 4 queries SQL separadas. Simplificação:
    4 queries sequenciais é aceitável para <= 50 integrations.

    ``events_per_minute`` é injetado externamente porque exige estado
    Redis (snapshot 5 min) — mantém a função testável sem mock Redis.

    ``cached_at`` é o timestamp de quando este resultado foi produzido.
    Quando ``None``, usa ``datetime.utcnow()``.
    """
    now = datetime.utcnow()
    ts_cached_at = cached_at or now

    # ── Query 1: CollectionState ─────────────────────────────────────
    # Agrega todos os streams da integration de uma só vez.
    #
    # Os três agregados de watermark/backlog são o PIOR stream (ver o docstring
    # do schema). ``min_capped_watermark`` existe separado de ``min_watermark``
    # porque o par (teto, atraso) do status precisa vir do MESMO stream: um
    # ``max(atraso) AND any(teto)`` cruzaria um stream capado porém em dia com um
    # stream silencioso porém parado e inventaria backlog. O ``CASE`` sem
    # ``else_`` vira NULL, que ``min()`` ignora — sobra o pior stream capado.
    _capped = models.CollectionState.last_run_capped.is_(True)
    states = (
        db.execute(
            select(
                func.max(models.CollectionState.last_success_at).label("max_success"),
                func.max(models.CollectionState.last_attempt_at).label("max_attempt"),
                func.max(models.CollectionState.consecutive_failures).label("max_failures"),
                func.min(models.CollectionState.watermark_at).label("min_watermark"),
                # sum(CASE) e não max(bool): Postgres não tem max() de boolean.
                func.sum(case((_capped, 1), else_=0)).label("capped_streams"),
                func.min(
                    case((_capped, models.CollectionState.watermark_at))
                ).label("min_capped_watermark"),
            ).where(models.CollectionState.integration_id == integration_id)
        ).one()
    )

    # Stream com last_attempt_at mais recente para capturar o último erro.
    last_error_row = db.execute(
        select(models.CollectionState.last_error).where(
            models.CollectionState.integration_id == integration_id,
            models.CollectionState.last_attempt_at.isnot(None),
        ).order_by(models.CollectionState.last_attempt_at.desc()).limit(1)
    ).scalar_one_or_none()

    max_success: Optional[datetime] = states.max_success
    max_failures: int = states.max_failures or 0

    # Lag em segundos: now - max(last_success_at)
    lag_seconds: Optional[int] = None
    if max_success is not None:
        delta = now - max_success
        lag_seconds = max(0, int(delta.total_seconds()))

    # Atraso REAL: quanto do passado do fornecedor ainda não foi consumido.
    # ``last_success_at`` acima é reescrito a cada ciclo que termina sem erro —
    # inclusive quando o ciclo processou o dia ANTERIOR — então ele NÃO mede isto.
    def _lag_from(watermark: Optional[datetime]) -> Optional[int]:
        if watermark is None:
            return None
        return max(0, int((now - watermark).total_seconds()))

    watermark_lag_seconds: Optional[int] = _lag_from(states.min_watermark)
    backlog_detected: bool = bool(states.capped_streams or 0)
    # Atraso do pior stream QUE BATEU O TETO — o único par (teto, atraso) que
    # pertence ao mesmo stream e portanto o único que prova backlog.
    backlog_lag_seconds: Optional[int] = _lag_from(states.min_capped_watermark)

    # Trunca erro em 500 chars
    last_error: Optional[str] = None
    if last_error_row:
        last_error = str(last_error_row)[:500]

    # ── Query 2: Mappings da integration — mapped_field_ratio ─────────
    # Busca (vendor, event_type) dos mappings que pertencem à integration.
    # A FK integration→mapping não existe diretamente; a relação é via
    # CollectionState.stream que mapeia para (vendor, event_type) do
    # MappingDefinition. Aproximação via vendor da
    # integration (platform) — todas as MappingDefinitions cujo vendor
    # bate com a platform da integration são candidatas.
    #
    # Abordagem mais precisa exigiria tabela de associação integration↔mapping.
    # Aqui usamos todos os MappingDefinitions com current_version
    # para calcular total_known_paths.
    #
    # TODO: criar tabela integration_mapping_bindings para
    # associar explicitamente uma integration aos seus (vendor, event_type).

    integration = db.get(models.Integration, integration_id)
    if integration is None:
        # Não deve ocorrer — caller já validou, mas defensivo
        raise ApiError(
            "integration.not_found",
            404,
            messages={
                "pt": "Integração não encontrada.",
                "en": "Integration not found.",
                "es": "Integración no encontrada.",
            },
        )

    vendor = integration.platform  # "sophos" | "wazuh" | "microsoft_defender" etc.

    # Busca MappingDefinitions com current_version para o vendor
    mapping_rows = db.execute(
        select(
            models.MappingDefinition.id,
            models.MappingDefinition.current_version_id,
        ).where(
            models.MappingDefinition.vendor == vendor,
            models.MappingDefinition.current_version_id.isnot(None),
        )
    ).all()

    mapping_ids = [row.id for row in mapping_rows]
    version_ids = [row.current_version_id for row in mapping_rows]

    total_known_paths: int = 0
    if version_ids:
        # Conta total de regras nas versões correntes
        version_rows = db.execute(
            select(models.MappingVersion.rules).where(
                models.MappingVersion.id.in_(version_ids)
            )
        ).scalars().all()
        for rules_json in version_rows:
            try:
                rules = json.loads(rules_json)
            except (ValueError, TypeError):
                continue
            # A DSL tem duas formas (engine.compile_rules): v1 = lista de regras;
            # v2 = dict {"preprocess": [...], "rules": [...]}. Antes só a v1 (list)
            # era contada → toda versão v2 (o default do editor, dsl_version=2)
            # somava 0 e mapped_field_ratio virava None permanentemente. Conta as
            # regras nas DUAS formas (v2 = payload["rules"], igual a _compile_v2).
            if isinstance(rules, list):
                total_known_paths += len(rules)
            elif isinstance(rules, dict):
                rule_list = rules.get("rules")
                if isinstance(rule_list, list):
                    total_known_paths += len(rule_list)

    mapped_field_ratio: Optional[float] = None
    drift_count_24h: int = 0

    if mapping_ids:
        cutoff_24h = now - timedelta(hours=24)

        # ── Query 3: UnknownField (drift_count_24h) ──────────────────
        # Usa índice idx_unknown_fields_lookup (vendor, event_type, last_seen).
        # Filtra por (vendor, event_type) dos mappings da integration.
        vendor_event_pairs = db.execute(
            select(
                models.MappingDefinition.vendor,
                models.MappingDefinition.event_type,
            ).where(models.MappingDefinition.id.in_(mapping_ids))
        ).all()

        if vendor_event_pairs:
            drift_count_24h = 0
            for row in vendor_event_pairs:
                count = db.execute(
                    select(func.count(models.UnknownField.id)).where(
                        models.UnknownField.vendor == row.vendor,
                        models.UnknownField.event_type == row.event_type,
                        # Escopa o count à org da integração —
                        # senão soma drift de TODOS os tenants do mesmo vendor
                        # (side-channel de contagem cross-tenant).
                        models.UnknownField.organization_id == integration.organization_id,
                        models.UnknownField.last_seen > cutoff_24h,
                        models.UnknownField.status == "new",
                    )
                ).scalar_one()
                drift_count_24h += count

        # mapped_field_ratio = conhecidos / (conhecidos + desconhecidos).
        #
        # A forma anterior era `1 - desconhecidos/conhecidos`, que não é uma
        # proporção: o quociente passa de 1 assim que há mais paths novos do que
        # regras, e o clamp então PRENDE o indicador em 0 — a partir daí ele para
        # de distinguir "10 campos novos" de "500". Como proporção real, o valor
        # cai suavemente e nunca precisa de clamp.
        #
        # Isto também absorve o degrau esperado da correção do detector de drift:
        # o diff passou a ser por PATH em vez de por chave de topo, então
        # drift_count_24h sobe de uma ordem de grandeza sem que nada tenha
        # piorado no pipeline. Na forma antiga esse degrau zerava o KPI aqui, o
        # "Mapping coverage" do dashboard (routers/dashboard.py) e o mesmo campo
        # exposto pelo servidor MCP.
        denominator = total_known_paths + drift_count_24h
        if denominator > 0:
            mapped_field_ratio = total_known_paths / denominator
        # Se não há regra nem drift: nenhum mapping configurado → None

    # ── Query 4: QuarantineEvent (quarantine_count_24h) ───────────────
    cutoff_24h = now - timedelta(hours=24)
    quarantine_count_24h: int = db.execute(
        select(func.count(models.QuarantineEvent.id)).where(
            models.QuarantineEvent.integration_id == integration_id,
            models.QuarantineEvent.created_at > cutoff_24h,
        )
    ).scalar_one()

    # ── Stream parado ─────────────────────────────────────────────────
    # Depois de ``vendor`` estar resolvido: o limiar sai da cadência declarada
    # pelo registry, que é indexada por (platform, stream).
    stale_stream, stale_stream_lag_seconds = _worst_stale_stream(
        db, integration_id, vendor, now
    )

    # ── Determina status ──────────────────────────────────────────────
    health_status = _determine_status(
        last_success_at=max_success,
        lag_seconds=lag_seconds,
        consecutive_failures_max=max_failures,
        last_error=last_error,
        backlog_detected=backlog_detected,
        backlog_lag_seconds=backlog_lag_seconds,
        stale_stream=stale_stream,
    )
    # A pausa NÃO entra aqui de propósito: esta função é a régua de saúde que
    # também alimenta ``auth_status`` da integração só-coleta, o funil do
    # dashboard e o grafo de fluxo. ``paused`` é sobreposto só nas respostas da
    # Saúde do pipeline (``_with_pause_state``).

    return IntegrationPipelineHealth(
        integration_id=integration_id,
        status=health_status,
        events_per_minute=events_per_minute,
        lag_seconds=lag_seconds,
        watermark_lag_seconds=watermark_lag_seconds,
        backlog_detected=backlog_detected,
        last_error=last_error,
        last_success_at=max_success,
        stale_stream=stale_stream,
        stale_stream_lag_seconds=stale_stream_lag_seconds,
        mapped_field_ratio=mapped_field_ratio,
        drift_count_24h=drift_count_24h,
        quarantine_count_24h=quarantine_count_24h,
        cached_at=ts_cached_at,
    )


def _paused_map(db: Session, integration_ids: "list[int]") -> "dict[int, Optional[datetime]]":
    """``{integration_id: paused_at}`` das integrações com coleta pausada AGORA."""
    ids = list({int(i) for i in integration_ids})
    if not ids:
        return {}
    rows = db.execute(
        select(models.Integration.id, models.Integration.collection_paused_at).where(
            models.Integration.id.in_(ids),
            models.Integration.collection_paused.is_(True),
        )
    ).all()
    return {int(i): at for i, at in rows}


def _with_pause_state(
    db: Session, items: "List[IntegrationPipelineHealth]"
) -> "List[IntegrationPipelineHealth]":
    """Aplica o estado de pausa ATUAL sobre itens possivelmente vindos do cache.

    O cache tem TTL de 60 s; sem isto, pausar/retomar levaria até um minuto para
    aparecer. Pausada → ``paused``. Retomada com status em cache ``paused`` →
    recomputa (o status real não está no cache)."""
    paused = _paused_map(db, [i.integration_id for i in items])
    out: List[IntegrationPipelineHealth] = []
    for item in items:
        if item.integration_id in paused:
            if item.status != "paused":
                item = item.model_copy(
                    update={"status": "paused", "paused_at": paused[item.integration_id]}
                )
        elif item.status == "paused":
            try:
                item = compute_pipeline_health(
                    db,
                    item.integration_id,
                    events_per_minute=item.events_per_minute,
                    cached_at=item.cached_at,
                )
            except (HTTPException, ApiError):
                pass
        out.append(item)
    return out


# ── Cache Redis ───────────────────────────────────────────────────────


def _cache_key(integration_id: int) -> str:
    return f"pipeline_health:{integration_id}"


def _snapshot_key(integration_id: int) -> str:
    return f"pipeline_events_snapshot:{integration_id}"


def _bulk_cache_key(user_id: int) -> str:
    return f"pipeline_health_bulk:{user_id}"


def _parse_snapshot(raw: Optional[str]) -> Optional[tuple[int, float]]:
    """``(total, ts)`` do snapshot serializado; ``None`` se ausente/corrompido."""
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return int(data["total"]), float(data["ts"])
    except (ValueError, KeyError, TypeError):
        return None


def _epm_from_delta(
    current_total: int, prev_total: int, prev_ts: float, now_ts: float
) -> Optional[float]:
    """Taxa em eventos/min entre dois snapshots.

    ``None`` quando o par não é confiável: contador reiniciado pelo worker
    (delta negativo — não soma lixo), clock inconsistente, ou janela curta
    demais (< 10s) para uma média estável.
    """
    delta_events = current_total - prev_total
    delta_seconds = now_ts - prev_ts
    if delta_events < 0 or delta_seconds <= 0:
        return None
    if delta_seconds < 10:
        return None
    return round((delta_events / delta_seconds) * 60, 2)


async def _get_events_per_minute(
    redis: redis_async.Redis,
    db: Session,
    integration_id: int,
) -> Optional[float]:
    """Calcula events_per_minute usando snapshot Redis de 5 min atrás.

    Aproximação baseada em deltas de ``CollectionState.events_collected_total``.
    Se snapshot não existe (primeira chamada), salva snapshot e retorna None.

    Para MUITAS integrações de uma vez use ``get_events_per_minute_batch``:
    esta variante faz 1 query + round-trips Redis POR integração, com a sessão
    presa durante a I/O de rede.
    """
    snapshot_key = _snapshot_key(integration_id)
    now_ts = datetime.utcnow().timestamp()

    # Busca total atual de eventos coletados
    current_total: int = db.execute(
        select(func.sum(models.CollectionState.events_collected_total)).where(
            models.CollectionState.integration_id == integration_id
        )
    ).scalar_one() or 0

    raw = await redis.get(snapshot_key)
    if raw is None:
        # Primeira chamada — salva snapshot e retorna None
        snapshot = json.dumps({"total": current_total, "ts": now_ts})
        await redis.set(snapshot_key, snapshot, ex=_SNAPSHOT_TTL + 30)
        return None

    parsed = _parse_snapshot(raw)
    if parsed is None:
        # Snapshot corrompido — descarta e recomeça
        await redis.delete(snapshot_key)
        return None

    prev_total, prev_ts = parsed
    return _epm_from_delta(current_total, prev_total, prev_ts, now_ts)


async def get_events_per_minute_batch(
    redis: redis_async.Redis,
    db: Session,
    integration_ids: "list[int]",
) -> "dict[int, Optional[float]]":
    """``_get_events_per_minute`` para várias integrações, a CUSTO FIXO.

    A variante single custa 1 query + 2 round-trips Redis por integração, e
    mantém a sessão de banco aberta durante a I/O do Redis. Chamada em fan-out
    isso faz o consumo de conexões escalar com o tamanho do deployment — foi o
    que esgotou o pool e derrubou a API inteira a partir da tela /flow.

    Aqui o custo não depende de quantas integrações existem: UMA query agregada
    (``GROUP BY integration_id``), UM ``MGET`` e UM pipeline de escrita. A
    sessão é usada só na query inicial e está livre antes de qualquer await de
    rede — o chamador pode reusar a sessão da request, sem abrir efêmeras.

    Falha de Redis degrada para ``None`` em todas as integrações (mesma
    semântica da variante single), nunca levanta.
    """
    ids = list(dict.fromkeys(int(i) for i in integration_ids))
    if not ids:
        return {}

    now_ts = datetime.utcnow().timestamp()

    # Uma query pra todas. Depois desta linha o ``db`` não é mais tocado —
    # nenhuma conexão fica presa durante os round-trips de Redis abaixo.
    totals: dict[int, int] = {
        int(row.integration_id): int(row.total or 0)
        for row in db.execute(
            select(
                models.CollectionState.integration_id.label("integration_id"),
                func.sum(models.CollectionState.events_collected_total).label("total"),
            )
            .where(models.CollectionState.integration_id.in_(ids))
            .group_by(models.CollectionState.integration_id)
        ).all()
    }

    keys = [_snapshot_key(i) for i in ids]
    try:
        raws = await redis.mget(keys)
    except Exception:
        logger.debug("epm_batch: MGET falhou — degradando para None", exc_info=True)
        return {i: None for i in ids}

    result: dict[int, Optional[float]] = {}
    to_write: dict[str, str] = {}
    to_delete: list[str] = []

    for integ_id, key, raw in zip(ids, keys, raws):
        current_total = totals.get(integ_id, 0)
        parsed = _parse_snapshot(raw)
        if parsed is None:
            # Ausente (primeira chamada) → grava baseline. Corrompido → apaga.
            if raw is None:
                to_write[key] = json.dumps({"total": current_total, "ts": now_ts})
            else:
                to_delete.append(key)
            result[integ_id] = None
            continue
        prev_total, prev_ts = parsed
        result[integ_id] = _epm_from_delta(
            current_total, prev_total, prev_ts, now_ts
        )

    if to_write or to_delete:
        # Best-effort: o snapshot é uma otimização, não estado de negócio. Se a
        # escrita falhar a próxima chamada simplesmente refaz o baseline.
        try:
            pipe = redis.pipeline()
            for key, value in to_write.items():
                pipe.set(key, value, ex=_SNAPSHOT_TTL + 30)
            if to_delete:
                pipe.delete(*to_delete)
            await pipe.execute()
        except Exception:
            logger.debug("epm_batch: escrita de snapshot falhou", exc_info=True)

    return result


async def get_cached_pipeline_health(
    db: Session,
    integration_id: int,
    redis: redis_async.Redis,
) -> IntegrationPipelineHealth:
    """Retorna saúde do pipeline com cache Redis de 60s.

    Cache miss → computa via ``compute_pipeline_health``, persiste no
    Redis com TTL 60s, retorna. ``cached_at`` indica quando foi computado.
    """
    cache_key = _cache_key(integration_id)
    raw = await redis.get(cache_key)

    if raw is not None:
        try:
            data = json.loads(raw)
            return IntegrationPipelineHealth(**data)
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning(
                "pipeline_health cache inválido integration=%s: %s",
                integration_id,
                exc,
            )

    # Cache miss — calcula events_per_minute antes de compute (requer Redis)
    epm = await _get_events_per_minute(redis, db, integration_id)

    cached_at = datetime.utcnow()
    result = compute_pipeline_health(
        db,
        integration_id,
        events_per_minute=epm,
        cached_at=cached_at,
    )

    logger.info(
        "pipeline_health computed integration=%s status=%s lag_s=%s wm_lag_s=%s "
        "backlog=%s drift_24h=%s quarantine_24h=%s",
        integration_id,
        result.status,
        result.lag_seconds,
        result.watermark_lag_seconds,
        result.backlog_detected,
        result.drift_count_24h,
        result.quarantine_count_24h,
    )

    # Persiste no cache
    try:
        payload = result.model_dump(mode="json")
        # datetime → ISO string para serialização
        for key in ("last_success_at", "cached_at"):
            if isinstance(payload.get(key), datetime):
                payload[key] = payload[key].isoformat()
        await redis.set(cache_key, json.dumps(payload), ex=_CACHE_TTL)
    except Exception as exc:  # noqa: BLE001 — falha de cache nunca bloqueia resposta
        logger.warning("pipeline_health falha ao escrever cache integration=%s: %s", integration_id, exc)

    return result


def _get_redis() -> redis_async.Redis:
    """Dependency FastAPI: cria cliente Redis."""
    return redis_async.from_url(
        settings.REDIS_URL or "redis://localhost:6379/0",
        decode_responses=True,
    )


# ── Endpoints ─────────────────────────────────────────────────────────


@router.get(
    "/pipeline-health",
    response_model=BulkPipelineHealthResponse,
    summary="Saúde do pipeline de normalização — todas as integrations acessíveis",
)
async def get_bulk_pipeline_health(
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(
        app_auth.require_permission(app_auth.Permission.INTEGRATION_READ)
    ),
) -> BulkPipelineHealthResponse:
    """Lista saúde do pipeline de todas as integrations que o user tem acesso.

    Admin vê todas; non-admin vê apenas as da própria org.
    Cache 60s por user (chave ``pipeline_health_bulk:{user_id}``).
    """
    redis = _get_redis()
    try:
        # Cache bulk por user
        bulk_key = _bulk_cache_key(int(current_user.id))
        raw = await redis.get(bulk_key)
        if raw is not None:
            try:
                data = json.loads(raw)
                cached = BulkPipelineHealthResponse(**data)
                return cached.model_copy(
                    update={"items": _with_pause_state(db, cached.items)}
                )
            except (ValueError, KeyError, TypeError) as exc:
                logger.warning("pipeline_health bulk cache inválido user=%s: %s", current_user.id, exc)

        # Busca integrations acessíveis ao user
        query = select(models.Integration.id)
        org_ids = tenant.accessible_org_ids(current_user, db)
        if org_ids is not None:
            query = query.where(models.Integration.organization_id.in_(org_ids))

        integration_ids = db.execute(query).scalars().all()

        # Simplificação: serial para <= 50 integrations
        items: List[IntegrationPipelineHealth] = []
        for iid in integration_ids:
            try:
                health = await get_cached_pipeline_health(db, iid, redis)
                items.append(health)
            except (HTTPException, ApiError):
                pass  # Integration não encontrada ou sem acesso — pula silenciosamente

        items = _with_pause_state(db, items)
        cached_at = datetime.utcnow()
        response = BulkPipelineHealthResponse(
            items=items,
            total=len(items),
            cached_at=cached_at,
        )

        # Persiste cache bulk
        try:
            payload = response.model_dump(mode="json")
            await redis.set(bulk_key, json.dumps(payload), ex=_CACHE_TTL)
        except Exception as exc:  # noqa: BLE001
            logger.warning("pipeline_health bulk falha cache user=%s: %s", current_user.id, exc)

        return response
    finally:
        await redis.aclose()


@router.get(
    "/{integration_id}/pipeline-health",
    response_model=IntegrationPipelineHealth,
    summary="Saúde do pipeline de normalização de uma integration",
)
async def get_pipeline_health(
    integration_id: int,
    db: Session = Depends(database.get_session),
    current_user: models.AppUser = Depends(
        app_auth.require_permission(app_auth.Permission.INTEGRATION_READ)
    ),
) -> IntegrationPipelineHealth:
    """Agrega métricas do pipeline de normalização sem chamadas live ao vendor.

    Cache Redis de 60s. ``cached_at`` indica quando foi computado.
    Admin vê qualquer integration; non-admin só da própria org (403 caso contrário).
    """
    # Valida existência e acesso antes de tocar Redis
    integration = db.get(models.Integration, integration_id)
    if integration is None:
        raise ApiError(
            "integration.not_found",
            status.HTTP_404_NOT_FOUND,
            messages={
                "pt": "Integração não encontrada.",
                "en": "Integration not found.",
                "es": "Integración no encontrada.",
            },
        )

    # Verifica scope de org (admin passa direto; non-admin verifica org_id)
    tenant.require_subtree_access(current_user, int(integration.organization_id))

    redis = _get_redis()
    try:
        health = await get_cached_pipeline_health(db, integration_id, redis)
        return _with_pause_state(db, [health])[0]
    finally:
        await redis.aclose()
