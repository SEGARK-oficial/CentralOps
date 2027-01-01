"""Superfície B (ops): métricas OTel-native (OTLP-PUSH).

Estes testes rodam SEM exigir os pacotes ``opentelemetry-*`` instalados (extras
opcionais de deploy). Provam os invariantes da Superfície B:

1. OFF (default) ⇒ no-op total: init False, emits silenciosos, sem efeito.
2. ON sem os pacotes ⇒ degrada para no-op (init False, warning), NUNCA levanta.
3. **Fachada OTel-native**: ``metrics.<X>.labels(**kw).inc/observe/set`` empurra
   a série correta (nome + valor + atributos) p/ o instrumento OTel; no-op
   quando o export está off (sem prometheus_client — instrumentação 100% OTel).
4. Sem drift: TODA fachada em ``metrics`` corresponde a uma entrada de
   ``otel_metrics._SPEC`` e vice-versa; histogramas declaram buckets.
"""

from __future__ import annotations

import importlib.util
import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import pytest

from backend.app.collectors import metrics, otel_metrics
from backend.app.core.config import settings

# Sondar o SDK + exporter, não o namespace ``opentelemetry``: o servidor MCP
# embutido (``mcp``) traz ``opentelemetry-api`` como dependência transitiva, então
# o namespace existe em TODA imagem — mas ``init_metrics`` precisa do SDK
# (``requirements-otel.txt``, opcional). Sondar só o namespace fazia este
# arquivo esperar OTel ativo numa imagem em que ele corretamente degrada.
_HAS_OTEL = (
    importlib.util.find_spec("opentelemetry.sdk") is not None
    and importlib.util.find_spec("opentelemetry.exporter.otlp.proto.http") is not None
)

# Valor de label ``queue`` usado abaixo. Atribuído via VARIÁVEL (nunca como
# literal de task-route com chave/valor entre aspas) de propósito: o guard
# estático ``test_compose_celery_queues_consumed`` escaneia ``app/**`` — incluindo
# esta pasta de testes — por rotas de task e flagaria um valor de label de
# métrica como se fosse uma fila Celery órfã.
_QLABEL = "obs-test-q"


@pytest.fixture(autouse=True)
def _reset_otel():
    """Cada teste parte de um estado de processo limpo (init é idempotente)."""
    otel_metrics.reset_for_tests()
    yield
    otel_metrics.reset_for_tests()


# ── Fakes p/ exercitar o caminho ATIVO sem o SDK real ────────────────────


class _FakeInstrument:
    """Captura (value, attrs) de add/record/set — espelha a API OTel."""

    def __init__(self) -> None:
        self.calls: list[tuple[float, dict]] = []

    def add(self, value, attributes=None):
        self.calls.append((value, dict(attributes or {})))

    def record(self, value, attributes=None):
        self.calls.append((value, dict(attributes or {})))

    def set(self, value, attributes=None):
        self.calls.append((value, dict(attributes or {})))


def _activate_fake_otel(monkeypatch):
    """Liga ``otel_metrics`` com instrumentos fake p/ TODOS os _SPEC (sem SDK)."""
    fakes = {name: _FakeInstrument() for name in otel_metrics._SPEC}
    monkeypatch.setattr(otel_metrics, "_ENABLED", True)
    monkeypatch.setattr(otel_metrics, "_INITIALIZED", True)
    monkeypatch.setattr(otel_metrics, "_instruments", fakes)
    return fakes


# ── Invariante 1: OFF é no-op total ──────────────────────────────────────


def test_off_is_total_noop(monkeypatch):
    monkeypatch.setattr(settings, "OTEL_ENABLED", False)
    assert otel_metrics.init_metrics() is False
    assert otel_metrics.is_enabled() is False
    # Emits silenciosos mesmo sem instrumentos montados.
    otel_metrics.count("collector_events_sent_total", 5, {"destination_id": "d1"})
    otel_metrics.record("collector_delivery_latency_seconds", 0.1, {})
    otel_metrics.set_gauge(
        "collector_destination_breaker_state", 1, {"destination_id": "d1", "kind": "otlp"}
    )
    # E pela fachada também (sem levantar).
    metrics.EVENTS_SENT.labels(destination_id="d1", kind="splunk_hec").inc(3)


def test_init_is_idempotent(monkeypatch):
    monkeypatch.setattr(settings, "OTEL_ENABLED", False)
    assert otel_metrics.init_metrics() is False
    assert otel_metrics.init_metrics() is False  # 2ª não remonta
    assert otel_metrics.is_enabled() is False


# ── Invariante 2: ON sem pacotes degrada (não levanta) ───────────────────


def test_on_without_packages_degrades_gracefully(monkeypatch):
    monkeypatch.setattr(settings, "OTEL_ENABLED", True)
    result = otel_metrics.init_metrics()
    if _HAS_OTEL:
        assert result is True
        assert otel_metrics.is_enabled() is True
    else:
        assert result is False
        assert otel_metrics.is_enabled() is False
        otel_metrics.count("collector_events_sent_total", 1, {})


# ── Invariante 3: fachada OTel-native empurra a série certa ──────────────


def test_facade_emits_counter(monkeypatch):
    fakes = _activate_fake_otel(monkeypatch)
    metrics.EVENTS_SENT.labels(destination_id="d9", kind="otlp").inc(7)
    assert fakes["collector_events_sent_total"].calls == [
        (7, {"destination_id": "d9", "kind": "otlp"})
    ]


def test_facade_emits_histogram(monkeypatch):
    fakes = _activate_fake_otel(monkeypatch)
    metrics.DELIVERY_LATENCY.labels(destination_id="d9", kind="otlp").observe(1.5)
    assert fakes["collector_delivery_latency_seconds"].calls == [
        (1.5, {"destination_id": "d9", "kind": "otlp"})
    ]


def test_facade_emits_gauge(monkeypatch):
    fakes = _activate_fake_otel(monkeypatch)
    metrics.BREAKER_STATE.labels(destination_id="d9", kind="otlp").set(1)
    assert fakes["collector_destination_breaker_state"].calls == [
        (1, {"destination_id": "d9", "kind": "otlp"})
    ]


def test_facade_emits_with_mixed_kwargs(monkeypatch):
    """``EVENTS_REJECTED`` é chamado com kwarg explícito + **labels — os atributos
    OTel devem conter todos os labels (espelha o call site de _send_chunk)."""
    fakes = _activate_fake_otel(monkeypatch)
    metrics.EVENTS_REJECTED.labels(
        error_kind="poison", destination_id="d9", kind="otlp"
    ).inc()
    assert fakes["collector_events_rejected_total"].calls == [
        (1, {"error_kind": "poison", "destination_id": "d9", "kind": "otlp"})
    ]


def test_facade_positional_labels_map_to_declared_names(monkeypatch):
    """``.labels("v")`` posicional mapeia p/ o nome de label declarado no _SPEC."""
    fakes = _activate_fake_otel(monkeypatch)
    metrics.ROUTING_DECISIONS.labels("routed").inc(4)
    assert fakes["collector_routing_decisions_total"].calls == [
        (4, {"outcome": "routed"})
    ]


def test_facade_noop_when_otel_disabled(monkeypatch):
    """OTel OFF: o fake NUNCA é tocado (instrumentação 100% OTel, sem prometheus)."""
    fakes = {name: _FakeInstrument() for name in otel_metrics._SPEC}
    monkeypatch.setattr(otel_metrics, "_ENABLED", False)
    monkeypatch.setattr(otel_metrics, "_instruments", fakes)
    metrics.ROUTE_EVENTS.labels(route_id="r1", action="route").inc(4)
    assert fakes["collector_route_events_total"].calls == []


def test_facade_time_observes_duration(monkeypatch):
    """``.labels(...).time()`` cronometra o bloco e ``observe()`` a duração no
    histograma (compat com Histogram.time do prometheus, usado em TASK_DURATION)."""
    fakes = _activate_fake_otel(monkeypatch)
    with metrics.TASK_DURATION.labels(stream="s", queue=_QLABEL).time():
        pass
    calls = fakes["collector_task_duration_seconds"].calls
    assert len(calls) == 1
    duration, attrs = calls[0]
    assert duration >= 0.0
    assert attrs == {"stream": "s", "queue": _QLABEL}


def test_facade_time_records_even_on_exception(monkeypatch):
    """A duração é registrada mesmo se o bloco levantar (finally semantics) e a
    exceção re-propaga (não é suprimida)."""
    fakes = _activate_fake_otel(monkeypatch)
    with pytest.raises(ValueError):
        with metrics.TASK_DURATION.labels(stream="s", queue=_QLABEL).time():
            raise ValueError("boom")
    assert len(fakes["collector_task_duration_seconds"].calls) == 1


def test_facade_labelnames_preserved():
    """A fachada expõe ``_labelnames`` (compat com código/diagnóstico)."""
    assert metrics.EVENTS_SENT._labelnames == ("destination_id", "kind")
    assert metrics.ROUTING_DECISIONS._labelnames == ("outcome",)


# ── Invariante 4: sem drift entre _SPEC e as fachadas ────────────────────


def test_every_facade_maps_to_spec_and_vice_versa():
    """Bijeção entre as fachadas públicas de ``metrics`` e os instrumentos
    SÍNCRONOS de ``otel_metrics._SPEC`` — guarda contra adicionar uma série sem
    registrar (ou vice-versa). Observáveis (collector_up) não têm fachada e ficam
    fora da bijeção, mas seguem no catálogo _SPEC."""
    facade_names = {
        v._name
        for v in vars(metrics).values()
        if isinstance(v, metrics._Instrument)
    }
    sync_spec = {
        n for n, s in otel_metrics._SPEC.items() if s["kind"] != "observable_gauge"
    }
    assert facade_names == sync_spec
    # +2: cost/volume IN — collector_{events,bytes}_in_total. +1:
    # collector_ingest_malformed_total (robustez de ingestão push). +1:
    # collector_events_dropped_total (sampling). +1:
    # collector_bytes_saved_total (trim savings). +1:
    # collector_suppressed_total (suppression). Antes: 33 (+5 data-
    # plane Kafka, +3 ingest, base 28). +3: conformidade
    # OCSF collector_ocsf_{valid,invalid}_total + collector_ocsf_validate_latency_seconds.
    # +6 (receptor syslog): perda por motivo, eventos por fonte, fila (itens/bytes),
    # ocupação do spool e batimento.
    # 39 → 42. +2 (ADR-0015, Fase 0): saúde do Redis do dedupe —
    # collector_dedupe_redis_{evicted_keys,memory_used_ratio}. Amostradas
    # periodicamente por ``state.dedupe.sample_redis_health``, NUNCA no hot path
    # de ``claim()`` (o round-trip por evento já é o gargalo do pipeline).
    # Tornam visível a evicção silenciosa sob o ``volatile-lru`` 512mb: uma claim
    # evictada faz ``claim()`` devolver True para um evento reentregue, que é
    # indistinguível de um evento novo — só o sinal do próprio Redis expõe.
    # 42 → 44. +2: observabilidade do ATRASO REAL de coleta —
    # collector_watermark_lag_seconds (agora − watermark, ou seja, de quando é o
    # dado que acabou de entrar) e collector_cycles_skipped_locked_total (ciclo
    # pulado porque o anterior do mesmo (integração, stream) ainda rodava).
    # Existem porque as duas falhas eram INVISÍVEIS: cursor_lag deriva de
    # last_success_at, que é reescrito a cada ciclo bem-sucedido — marcava 0 num
    # coletor 15h atrasado (jul/2026). 48 → 50.
    # 50 → 51. +1: collector_capture_tap_disabled_total — o breaker do tap de
    # captura ABRIU (Redis degradado ⇒ captura cega por uma janela, coleta
    # preservada). Sem ela, "parei de ver eventos na captura" é indistinguível
    # de "não houve tráfego", que é exatamente o sintoma que o tap existe para
    # eliminar. Sem labels: o tap é estado de PROCESSO, e rotular por org daria
    # cardinalidade ilimitada.
    # 51 → 60. +9: enriquecimento em stream (ADR-LOCAL-0002).
    # ``collector_bytes_added_total`` é a contraparte que FALTAVA a
    # ``bytes_saved``: sem ela, um estágio que ACRESCENTA volume derruba
    # ``reduction_pct`` sem nenhum termo capaz de explicar de onde veio a piora —
    # o metering só sabia subtrair. As outras 8 respondem "meu enriquecimento
    # está funcionando?": eventos enriquecidos, desfecho por regra (hit/miss/
    # skipped/error — miss e skipped SEPARADOS, senão uma regra não-avaliada
    # aparece como 100% de miss num enricher que funciona), cache por camada,
    # latência da resolução, erros por causa, bytes/entradas residentes por
    # tabela (é a única visão de pressão de memória, porque o HPA escala só por
    # CPU e não gera sinal nenhum antes do cgroup-OOM) e ciclos em que o
    # orçamento remoto estourou.
    # 60 → 61. +1: collector_inflight_rule_metric_write_failures_total — a
    # escrita do contador de disparos POR REGRA no observability_store que se
    # PERDEU. É a face de ESCRITA do zero-vs-null: a leitura já sabe devolver
    # "não sei" quando o Redis cai (``read_window_total_strict``), mas se o
    # Redis cai na ESCRITA a chave nunca nasce e a leitura encontra a AUSÊNCIA,
    # que soma 0.0 sem erro nenhum e vira "a regra não disparou" na tela. Nenhuma
    # leitura separa esses dois estados — no Redis eles são o MESMO estado —, e
    # por isso a perda tem de ser contada no lado que a produz.
    # 61 → 63. +2: a detecção em voo SAINDO como evento OCSF 2004 —
    # collector_inflight_events_{emitted,not_emitted}_total. As duas andam em
    # par de propósito: sozinho, "emitted=0" é indistinguível de feature
    # desligada, de call site removido e de "nenhuma regra casou"; ``not_emitted
    # {reason}`` separa o que NÃO saiu de propósito (supressão da regra, guard
    # de laço, teto por ciclo) do que FALHOU, que é
    # collector_inflight_errors_total{reason="emit_failed"}.
    # 63 → 64. +1: collector_inflight_flush_seconds — quanto tempo o flush levou
    # GRAVANDO Detections. ``DetectionRepository.record`` commita POR CHAVE (5
    # round-trips de Postgres cada), e o pior caso estrutural são 2500 chaves em
    # SÉRIE dentro do ``finally`` do ciclo de coleta. O teto global
    # (INFLIGHT_MAX_DETECTIONS_PER_FLUSH) conta o que JÁ se perdeu; esta série é
    # o único sinal da APROXIMAÇÃO — sem ela o custo some dentro de
    # collector_task_duration_seconds, que é dominada pela coleta.
    # +1 (W4.5): collector_enrich_indicators_skipped_total — descartes na carga
    # e vencimento no HIT das tabelas de threat intel. 64 → 65.
    # +1 (W3.2): collector_syslog_received_total — cada mensagem do receptor
    # syslog por transporte e destino (accepted/unknown_source/unclassified). 65 → 66.
    # +2 (ADR-0018 Onda 2): collector_raw_processed_total (desfecho de cada lote
    # do tópico raw: ok/retry/dlq/dlq_failed/invalid/integration_unavailable) e
    # collector_raw_consumer_lag (backlog do processor por partição). Sem elas, o
    # push durável no Kafka atrasaria sem nenhum sinal. 66 → 68.
    # +1: collector_otel_export_failures_total{signal} — falhas do export OTLP do
    # próprio processo. Sem Collector no meio, é o único sinal de que a
    # telemetria está se perdendo. 68 → 69.
    # +1 (ADR-0018 Onda 3b): collector_config_snapshot_stale_total{kind} — o
    # processor seguindo com a última configuração boa porque o Postgres caiu.
    # Sem ela, a degradação seria muda até o teto de idade. 69 → 70.
    # ADR-0018 Onda 4a: estacionamento por destino (gravados, drenados, lag).
    # 70 → 73.
    # -4 (ADR-0018 Onda 5): saíram com a lane Celery e o buffer Redis do push —
    # collector_dispatch_shed_total, collector_dispatch_queue_depth,
    # collector_ingest_buffer_depth e collector_ingest_dropped_total. 73 → 69.
    # +1: collector_parked_head_age_seconds — idade do lote estacionado mais
    # antigo, base do alerta de retenção do estacionamento. 69 → 70.
    # +6: ciclo de coleta por fluxo — collector_events_collected_total,
    # collector_cycles_total, collector_cycle_seconds_total,
    # collector_stream_cadence_seconds, collector_watermark_timestamp_seconds e
    # collector_integration_info. 70 → 76.
    # +4: agente de borda — collector_edge_agent_events_total e os instantes
    # last_seen, last_drop e checked. 82 → 86.
    # 86 → 89. +3 (enriquecimento): falhas do Redis, consultas tardias e idade da
    # tabela de feed.
    assert len(facade_names) == 89
    # O catálogo tem as síncronas + ao menos o observável collector_up.
    assert "collector_up" in otel_metrics._SPEC
    assert "collector_up" not in facade_names


def test_histograms_declare_buckets():
    """Todo histograma do _SPEC declara buckets explícitos (pinados via View p/
    casar os percentis herdados do prometheus na conversão OTLP→Prometheus)."""
    for name, spec in otel_metrics._SPEC.items():
        if spec["kind"] == "histogram":
            assert spec.get("buckets"), f"{name} sem buckets"


def test_histogram_buckets_match_prometheus_legacy():
    """Os buckets OTel batem EXATAMENTE com os limites herdados do prometheus_client
    — sem isso os painéis de percentil (p50/p95/p99) divergiriam após a conversão
    OTLP→Prometheus feita pelo Collector. Trava regressão silenciosa."""
    legacy = {
        "collector_api_latency_seconds": (0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
        "collector_task_duration_seconds": (1, 5, 15, 60, 300, 900),
        "collector_normalize_latency_seconds": (0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1),
        "collector_delivery_latency_seconds": (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
        "collector_shadow_format_latency_seconds": (0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1, 2),
        # Latência de invocação de capability (vendor/capability).
        "collector_capability_latency_seconds": (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
        # Data-plane Kafka. Histogramas NOVOS (não migrados do
        # prometheus_client) — buckets escolhidos p/ a latência do produce/consume.
        "collector_dataplane_produce_latency_seconds": (0.001, 0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5),
        "collector_dataplane_consume_latency_seconds": (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
        # Custo do structural gate OCSF no hot path (caminho válido).
        # Buckets espelham collector_normalize_latency_seconds (mesma escala sub-ms→s).
        "collector_ocsf_validate_latency_seconds": (0.0005, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1),
        # Latência da RESOLUÇÃO do enriquecimento (I/O), não da aplicação — a
        # aplicação é pura e medida em benchmark, e instrumentá-la custaria mais
        # que ela própria (~4 µs/regra). Buckets espelham
        # ``collector_delivery_latency_seconds``: é a mesma escala de chamada de
        # rede a terceiro (o VirusTotal responde em dezenas a centenas de ms; a
        # carga de tabela do OpenCTI, em segundos).
        "collector_enrich_resolve_seconds": (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5),
        # Duração do FLUSH das Detections em voo — escritas SERIAIS no Postgres
        # (``record`` commita por chave), não latência de rede a terceiro. Por
        # isso a escala começa mais alta que a dos histogramas de normalização
        # e vai até 30 s: é aí que o teto global por flush passa a ser a única
        # coisa entre o subsistema e o soft-timeout do ciclo de coleta.
        "collector_inflight_flush_seconds": (0.01, 0.05, 0.1, 0.5, 1, 2, 5, 10, 30),
    }
    hist = {n for n, s in otel_metrics._SPEC.items() if s["kind"] == "histogram"}
    assert hist == set(legacy), "conjunto de histogramas divergiu do legado"
    for name, buckets in legacy.items():
        assert tuple(otel_metrics._SPEC[name]["buckets"]) == buckets, name


def test_labels_rejects_wrong_positional_count():
    """Nº errado de labels posicionais levanta (igual ao prometheus_client) — não
    trunca silenciosamente deixando a série OTel sem dimensão."""
    # DISPATCH_FAILURES declara 3 labels (target, reason, destination_id).
    with pytest.raises(ValueError, match="3 labels"):
        metrics.DISPATCH_FAILURES.labels("wazuh", "exhausted")  # falta destination_id
    # A contagem correta funciona.
    metrics.DISPATCH_FAILURES.labels("wazuh", "exhausted", "d1")


def test_spec_kinds_are_valid():
    for name, spec in otel_metrics._SPEC.items():
        assert spec["kind"] in {"counter", "histogram", "gauge", "observable_gauge"}, name
        assert spec["unit"] in {"1", "s", "By"}, name


def test_collector_up_is_observable_liveness():
    """``collector_up`` é o heartbeat de liveness: observable_gauge, unit 1, label
    ``role``, e NÃO tem fachada síncrona (é coletado por callback)."""
    spec = otel_metrics._SPEC["collector_up"]
    assert spec["kind"] == "observable_gauge"
    assert spec["unit"] == "1"
    assert spec["labels"] == ("role",)
    # Não existe fachada com esse nome em metrics.py (não se faz .set() nele).
    facade_names = {
        v._name for v in vars(metrics).values() if isinstance(v, metrics._Instrument)
    }
    assert "collector_up" not in facade_names


def test_collector_up_callback_observes_one_with_role():
    """A fábrica do callback do heartbeat observa exatamente 1 com o label
    ``role`` — sem depender de internals do SDK."""
    if not _HAS_OTEL:
        pytest.skip("opentelemetry não instalado neste ambiente")
    cb = otel_metrics._liveness_observations("worker")
    obs = list(cb(None))
    assert len(obs) == 1
    assert obs[0].value == 1
    assert obs[0].attributes == {"role": "worker"}


def test_collector_up_created_and_retained_with_real_sdk(monkeypatch):
    """Com o SDK real, ``init_metrics`` cria ``collector_up`` e o RETÉM em
    _instruments (senão o SDK para de coletar o observável)."""
    if not _HAS_OTEL:
        pytest.skip("opentelemetry não instalado neste ambiente")
    monkeypatch.setenv("SERVICE_ROLE", "dispatcher")
    monkeypatch.setattr(settings, "OTEL_ENABLED", True)
    assert otel_metrics.init_metrics() is True
    assert "collector_up" in otel_metrics._instruments
    # Todos os instrumentos do _SPEC (síncronos + observável) foram criados.
    assert set(otel_metrics._instruments) == set(otel_metrics._SPEC)


# ── Caminho ATIVO com SDK real (só quando o extra está instalado) ────────


def test_init_active_with_real_sdk(monkeypatch):
    if not _HAS_OTEL:
        pytest.skip("opentelemetry não instalado neste ambiente")
    monkeypatch.setattr(settings, "OTEL_ENABLED", True)
    assert otel_metrics.init_metrics() is True
    assert otel_metrics.is_enabled() is True
    # Todos os instrumentos do _SPEC (24: 23 sincronos + collector_up observavel) foram criados.
    assert set(otel_metrics._instruments) == set(otel_metrics._SPEC)
    # Emits reais (via fachada) não levantam.
    metrics.EVENTS_SENT.labels(destination_id="d1", kind="otlp").inc(1)
    metrics.DELIVERY_LATENCY.labels(destination_id="d1", kind="otlp").observe(0.1)
    metrics.BREAKER_STATE.labels(destination_id="d1", kind="otlp").set(0)


def test_resource_has_semantic_attrs():
    if not _HAS_OTEL:
        pytest.skip("opentelemetry não instalado neste ambiente")
    from backend.app.collectors import otel_common

    res = otel_common.build_resource()
    attrs = dict(res.attributes)
    assert attrs.get("service.name")
    assert "service.version" in attrs
    assert "service.instance.id" in attrs
    assert "deployment.environment" in attrs
