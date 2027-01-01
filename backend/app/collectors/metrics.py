"""Métricas do subsistema de collectors — OTel-native.

**Instrumentação 100% OpenTelemetry.** Cada nome público aqui é uma FACHADA com
a API ergonômica ``.labels(**kw).inc()/observe()/set()`` sobre um instrumento
OTel criado em :mod:`otel_metrics` (a fonte única do catálogo). Export via
**OTLP-PUSH** (Superfície B / ops) — sem ``prometheus_client``, sem
``start_http_server`` por processo, sem ``PROMETHEUS_MULTIPROC_DIR``.

Quando ``OTEL_ENABLED`` está off (default) os emits são no-op de custo
desprezível. A UI do cliente (Superfície A) NÃO depende destes instrumentos —
é servida pelo ``observability_store`` (Redis).

Um endpoint Prometheus ``/metrics`` de compatibilidade, quando desejado, é
exposto pelo **OTel Collector** (exporter ``prometheus``) a jusante — ver
``compose/otel-collector-config.yaml`` e ``docs/observability``. Os nomes de
série são mantidos idênticos aos antigos para que os dashboards/alertas
herdados sigam válidos após a conversão OTLP→Prometheus.
"""

from __future__ import annotations

import time as _time
from contextlib import contextmanager
from typing import Any, Iterator, Literal, Tuple

from . import otel_metrics


class _Timer:
    """Context manager devolvido por ``_Bound.time()`` — mede o bloco e registra
    a duração (segundos) no histograma. Espelha ``prometheus_client``'s
    ``Histogram.time()`` (usado com ``with TASK_DURATION.labels(...).time():``)."""

    __slots__ = ("_bound", "_start")

    def __init__(self, bound: "_Bound") -> None:
        self._bound = bound
        self._start = 0.0

    def __enter__(self) -> "_Timer":
        self._start = _time.perf_counter()
        return self

    def __exit__(self, *exc: Any) -> Literal[False]:
        self._bound.observe(_time.perf_counter() - self._start)
        return False  # nunca suprime exceção


class _Bound:
    """Instrumento já com labels resolvidos (saída de ``.labels(...)``).
    Empurra para o OTel; no-op quando o export está off."""

    __slots__ = ("_name", "_attrs")

    def __init__(self, name: str, attrs: dict) -> None:
        self._name = name
        self._attrs = attrs

    def inc(self, amount: float = 1) -> None:
        otel_metrics.count(self._name, amount, self._attrs)

    def observe(self, amount: float) -> None:
        otel_metrics.record(self._name, amount, self._attrs)

    def set(self, amount: float) -> None:
        otel_metrics.set_gauge(self._name, amount, self._attrs)

    def time(self) -> _Timer:
        """Cronometra o bloco e ``observe()`` a duração (compat Histogram.time)."""
        return _Timer(self)


class _Instrument:
    """Fachada de um instrumento OTel preservando a API ``.labels().inc/observe/set``
    (estilo prometheus_client) usada pelos call sites — assim a migração para
    OTel-native não tocou nenhum dos ~29 pontos de emissão."""

    __slots__ = ("_name", "_labelnames")

    def __init__(self, name: str) -> None:
        self._name = name
        self._labelnames: Tuple[str, ...] = otel_metrics.labels_for(name)

    def labels(self, *args: Any, **kwargs: Any) -> _Bound:
        if kwargs:
            attrs = {k: str(v) for k, v in kwargs.items()}
        else:
            # Fail-fast em nº errado de labels posicionais (igual ao
            # prometheus_client) — sem isso, ``zip`` truncaria silenciosamente e
            # a série OTel sairia com label faltando (ex.: destination_id ausente).
            if len(args) != len(self._labelnames):
                raise ValueError(
                    f"labels() de '{self._name}': esperados {len(self._labelnames)} "
                    f"labels {self._labelnames}, recebidos {len(args)} posicionais"
                )
            attrs = {k: str(v) for k, v in zip(self._labelnames, args)}
        return _Bound(self._name, attrs)

    # Instrumentos sem labels — mantém a API completa.
    def inc(self, amount: float = 1) -> None:
        otel_metrics.count(self._name, amount, {})

    def observe(self, amount: float) -> None:
        otel_metrics.record(self._name, amount, {})

    def set(self, amount: float) -> None:
        otel_metrics.set_gauge(self._name, amount, {})

    def time(self) -> _Timer:
        return _Timer(_Bound(self._name, {}))


def _instrument(name: str) -> _Instrument:
    return _Instrument(name)


# ─── Fachadas públicas (nome Python → série OTel) ────────────────────────────
# Catálogo autoritativo (kind/unit/labels/buckets) vive em otel_metrics._SPEC.

# coleta / normalização / vendor
EVENTS_TOTAL = _instrument("collector_events_total")
# metering de volume/custo IN (no-op quando COST_METERING_ENABLED off).
EVENTS_IN = _instrument("collector_events_in_total")
BYTES_IN = _instrument("collector_bytes_in_total")
API_LATENCY = _instrument("collector_api_latency_seconds")
OAUTH_EXPIRES = _instrument("collector_oauth_token_expires_in_seconds")
CURSOR_LAG = _instrument("collector_cursor_lag_seconds")
# Atraso REAL da coleta: ``agora − watermark``, onde watermark é até onde o cursor
# consumiu na linha do tempo do FORNECEDOR. Diferente de ``last_success_at``, que é
# reescrito a cada ciclo bem-sucedido mesmo processando o dia anterior — e por isso
# marcava 0 num coletor 15h atrasado (incidente jul/2026).
WATERMARK_LAG = _instrument("collector_watermark_lag_seconds")
# Ciclo pulado porque o anterior do MESMO (integração, stream) ainda rodava.
# Subir de forma sustentada = a cadência do stream está menor que a duração do
# ciclo, ou seja, há backlog e o coletor não está dando conta.
COLLECT_SKIPPED_LOCKED = _instrument("collector_cycles_skipped_locked_total")
# Ciclo de coleta, por fluxo: o que foi coletado, como cada ciclo terminou,
# quanto tempo levou contra a cadência, e até onde o cursor chegou. Juntas
# respondem "este fluxo está dando conta?" sem depender de o ciclo terminar.
EVENTS_COLLECTED = _instrument("collector_events_collected_total")
CYCLES_TOTAL = _instrument("collector_cycles_total")
CYCLE_SECONDS = _instrument("collector_cycle_seconds_total")
STREAM_CADENCE = _instrument("collector_stream_cadence_seconds")
WATERMARK_TIMESTAMP = _instrument("collector_watermark_timestamp_seconds")
INTEGRATION_INFO = _instrument("collector_integration_info")
TASK_DURATION = _instrument("collector_task_duration_seconds")
RATE_LIMIT_BACKOFFS = _instrument("collector_rate_limit_backoffs_total")
DEDUPE_DROPS = _instrument("collector_dedupe_drops_total")
# saúde do Redis do dedupe (evicção silenciosa / pressão de memória).
# Amostrado periodicamente por state.dedupe.sample_redis_health — NÃO no hot
# path de claim().
DEDUPE_REDIS_EVICTED_KEYS = _instrument("collector_dedupe_redis_evicted_keys")
DEDUPE_REDIS_MEMORY_USED_RATIO = _instrument("collector_dedupe_redis_memory_used_ratio")
QUARANTINE_TOTAL = _instrument("collector_quarantine_total")
# classificação em voo (ADR-0015 Fase 1). Emitidas 1x por CICLO
# (carga e flush), nunca por evento — R1.
INFLIGHT_RULES_LOADED = _instrument("collector_inflight_rules_loaded")
INFLIGHT_RULES_REJECTED = _instrument("collector_inflight_rules_rejected_total")
INFLIGHT_MATCHES = _instrument("collector_inflight_matches_total")
INFLIGHT_ERRORS = _instrument("collector_inflight_errors_total")
# Escrita do contador por regra no observability_store que se PERDEU. É a face
# de ESCRITA do zero-vs-null: a leitura já devolve `null` quando o Redis cai
# (`read_window_total_strict`), mas se o Redis cair na ESCRITA a chave nunca
# nasce e a leitura encontra a AUSÊNCIA — que soma 0.0 sem erro nenhum e vira
# "a regra não disparou". Só o lado que escreve sabe que houve perda.
INFLIGHT_METRIC_WRITE_FAILURES = _instrument(
    "collector_inflight_rule_metric_write_failures_total"
)
# A detecção em voo SAINDO como evento OCSF 2004, roteada. Emitidas 1x por
# CICLO junto do flush — nunca por evento (R1). ``emitted`` é o par POSITIVO de
# ``not_emitted``: sem ele, um "0 eventos emitidos" seria indistinguível de
# "a feature está desligada" e de "o call site sumiu".
INFLIGHT_EVENTS_EMITTED = _instrument("collector_inflight_events_emitted_total")
INFLIGHT_EVENTS_NOT_EMITTED = _instrument(
    "collector_inflight_events_not_emitted_total"
)
# Quanto tempo o flush levou GRAVANDO Detections. É o par de medição do teto
# global: o teto conta o que já se perdeu, este histograma mostra a
# aproximação. 1x por ciclo, nunca por evento (R1).
INFLIGHT_FLUSH_SECONDS = _instrument("collector_inflight_flush_seconds")
NORMALIZE_LATENCY = _instrument("collector_normalize_latency_seconds")
# conformidade OCSF (tag-and-pass). reason ∈ validator.OCSF_REASONS.
OCSF_VALID = _instrument("collector_ocsf_valid_total")
OCSF_INVALID = _instrument("collector_ocsf_invalid_total")
OCSF_VALIDATE_LATENCY = _instrument("collector_ocsf_validate_latency_seconds")

# capability invocations (observabilidade por vendor/capability)
CAPABILITY_INVOCATIONS = _instrument("collector_capability_invocations_total")
CAPABILITY_LATENCY = _instrument("collector_capability_latency_seconds")

# entrega / dispatch / roteamento (Superfície B core)
DISPATCH_FAILURES = _instrument("collector_dispatch_failures_total")
EVENTS_SENT = _instrument("collector_events_sent_total")
EVENTS_REJECTED = _instrument("collector_events_rejected_total")
BYTES_SENT = _instrument("collector_bytes_sent_total")
DELIVERY_LATENCY = _instrument("collector_delivery_latency_seconds")
RETRIES = _instrument("collector_retries_total")
DLQ_TOTAL = _instrument("collector_dlq_total")
ROUTING_DECISIONS = _instrument("collector_routing_decisions_total")
ROUTE_EVENTS = _instrument("collector_route_events_total")
# eventos reduzidos por uma alavanca (sample/suppress/drop) por rota+razão.
EVENTS_DROPPED = _instrument("collector_events_dropped_total")
# bytes lógicos evitados por uma alavanca, por destino+razão (o $ é EE).
BYTES_SAVED = _instrument("collector_bytes_saved_total")
# bytes lógicos ACRESCENTADOS por um estágio que agrega dado (enriquecimento).
# Sem esta contraparte a % de redução cai sem termo que explique (ADR-LOCAL-0002).
BYTES_ADDED = _instrument("collector_bytes_added_total")
# ── Enriquecimento em stream (ADR-LOCAL-0002) ──────────────────────────────
ENRICH_EVENTS = _instrument("collector_enrich_events_total")
ENRICH_LOOKUPS = _instrument("collector_enrich_lookups_total")
ENRICH_CACHE = _instrument("collector_enrich_cache_total")
ENRICH_RESOLVE_LATENCY = _instrument("collector_enrich_resolve_seconds")
ENRICH_ERRORS = _instrument("collector_enrich_errors_total")
ENRICH_TABLE_BYTES = _instrument("collector_enrich_table_bytes")
ENRICH_TABLE_ENTRIES = _instrument("collector_enrich_table_entries")
ENRICH_INDICATORS_SKIPPED = _instrument("collector_enrich_indicators_skipped_total")
ENRICH_BUDGET_EXHAUSTED = _instrument("collector_enrich_budget_exhausted_total")
ENRICH_TABLE_AGE = _instrument("collector_enrich_table_age_seconds")
ENRICH_L2_ERRORS = _instrument("collector_enrich_l2_errors_total")
ENRICH_LATE = _instrument("collector_enrich_late_total")
# eventos suprimidos por assinatura (rate-limit por rota).
SUPPRESSED = _instrument("collector_suppressed_total")
SHADOW_EVENTS = _instrument("collector_shadow_events_total")
SHADOW_LATENCY = _instrument("collector_shadow_format_latency_seconds")
# Captura ao vivo: breaker do tap ABRIU (Redis degradado ⇒ captura cega por uma
# janela de cooldown, coleta preservada). Incrementa 1 POR ABERTURA, não por
# falha — alertar em `increase() > 0` é o sinal de "estou perdendo captura".
CAPTURE_TAP_DISABLED = _instrument("collector_capture_tap_disabled_total")
BREAKER_STATE = _instrument("collector_destination_breaker_state")
# Ingestão push.
INGEST_ACCEPTED = _instrument("collector_ingest_accepted_total")
# Eventos rejeitados no parse (NDJSON malformado / não-objeto / acima do teto por-evento).
INGEST_MALFORMED = _instrument("collector_ingest_malformed_total")
SYSLOG_RECEIVED = _instrument("collector_syslog_received_total")
SYSLOG_DROPPED = _instrument("collector_syslog_dropped_total")
SYSLOG_SOURCE_EVENTS = _instrument("collector_syslog_source_events_total")
SYSLOG_QUEUE_EVENTS = _instrument("collector_syslog_queue_events")
SYSLOG_QUEUE_BYTES = _instrument("collector_syslog_queue_bytes")
SYSLOG_SPOOL_USED_RATIO = _instrument("collector_syslog_spool_used_ratio")
SYSLOG_HEARTBEAT = _instrument("collector_syslog_heartbeat_timestamp_seconds")
# Agente de borda.
EDGE_AGENT_EVENTS = _instrument("collector_edge_agent_events_total")
EDGE_AGENT_LAST_SEEN = _instrument("collector_edge_agent_last_seen_timestamp_seconds")
EDGE_AGENT_LAST_DROP = _instrument("collector_edge_agent_last_drop_timestamp_seconds")
EDGE_AGENT_CHECKED = _instrument("collector_edge_agent_checked_timestamp_seconds")
# Data-plane Kafka.
DATAPLANE_PRODUCED = _instrument("collector_dataplane_produced_total")
DATAPLANE_PRODUCE_LATENCY = _instrument("collector_dataplane_produce_latency_seconds")
DATAPLANE_CONSUMED = _instrument("collector_dataplane_consumed_total")
DATAPLANE_CONSUME_LATENCY = _instrument("collector_dataplane_consume_latency_seconds")
DATAPLANE_CONSUMER_LAG = _instrument("collector_dataplane_consumer_lag")
# Tópico raw (ADR-0018 Onda 2).
RAW_PROCESSED = _instrument("collector_raw_processed_total")
RAW_CONSUMER_LAG = _instrument("collector_raw_consumer_lag")
# Store-and-forward por destino (ADR-0018 Onda 4a).
PARKED = _instrument("collector_parked_total")
PARKED_DRAINED = _instrument("collector_parked_drained_total")
PARKED_LAG = _instrument("collector_parked_lag")
# Idade (s) do lote mais antigo ainda esperando, por partição do estacionamento.
PARKED_HEAD_AGE = _instrument("collector_parked_head_age_seconds")
# Snapshot de config do processor servindo a última versão boa (banco fora).
CONFIG_SNAPSHOT_STALE = _instrument("collector_config_snapshot_stale_total")

# export OTLP do próprio processo (falhas por sinal) — ver otel_common.build_exporter
OTEL_EXPORT_FAILURES = _instrument("collector_otel_export_failures_total")


@contextmanager
def observe_capability(vendor: str, capability: str) -> Iterator[None]:
    """Instrumenta uma invocação de capability.

    Emite ``collector_capability_invocations_total{vendor,capability,outcome}`` +
    ``collector_capability_latency_seconds{vendor,capability}``. ``outcome`` é
    ``"ok"`` ou ``"error"`` (a exceção é re-levantada). Uso::

        with observe_capability("sophos", "collect:alerts"):
            result = collector.collect()
    """
    started = _time.monotonic()
    outcome = "ok"
    try:
        yield
    except Exception:
        outcome = "error"
        raise
    finally:
        CAPABILITY_LATENCY.labels(vendor=vendor, capability=capability).observe(
            _time.monotonic() - started
        )
        CAPABILITY_INVOCATIONS.labels(
            vendor=vendor, capability=capability, outcome=outcome
        ).inc()


# ─── Validação import-time: bijeção fachadas ↔ otel_metrics._SPEC ────────────
# Pega typo em ``_instrument("collector_...")`` (que sairia silenciosamente como
# métrica perdida — nome fora do _SPEC ⇒ sem instrumento ⇒ emit no-op) JÁ NO
# IMPORT, não só no teste. App não sobe com fachada dessincronizada.
_facade_names = {
    _v._name for _v in list(globals().values()) if isinstance(_v, _Instrument)
}
# Instrumentos OBSERVÁVEIS (ex.: ``collector_up``) não têm fachada — são
# auto-coletados por callback, sem ``.labels().set()``. Ficam no catálogo _SPEC
# (fonte única) mas FORA da bijeção, que protege só os instrumentos síncronos.
_spec_facade_names = {
    _n for _n, _s in otel_metrics._SPEC.items() if _s["kind"] != "observable_gauge"
}
if _facade_names != _spec_facade_names:
    raise RuntimeError(
        "metrics.py dessincronizado de otel_metrics._SPEC — "
        f"fachada sem _SPEC (typo?): {sorted(_facade_names - _spec_facade_names)}; "
        f"_SPEC síncrono sem fachada: {sorted(_spec_facade_names - _facade_names)}"
    )
del _facade_names, _spec_facade_names
