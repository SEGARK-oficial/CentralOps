"""Hashes de contador LIMITADOS na escrita e na leitura (observability_store).

O bug que estes testes travam: o TTL da chave é deslizante, então o hash de uma
entidade ativa nunca expirava e ganhava um campo por bucket para sempre; e toda
leitura carregava o hash inteiro (``HGETALL``) para filtrar em Python.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List
from unittest.mock import patch

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import fakeredis
import pytest

from backend.app.collectors import observability_store as obs
from backend.app.collectors.inflight import runtime as inflight_runtime

NOW = 1_700_000_000.0
MIN = int(NOW // 60) * 60
HOUR = 60 * 60
WINDOW = obs._TTL_SECONDS // obs._BUCKET_SECONDS  # 180 buckets no default


def _fake():
    return fakeredis.FakeStrictRedis(decode_responses=True)


@pytest.fixture(autouse=True)
def _fresh_prune_state():
    """O mapa de poda é estado de PROCESSO: zera entre testes para cada um
    começar como um processo recém-iniciado."""
    obs.reset()
    yield
    obs.reset()


class _SpyRedis:
    """Repassa tudo ao fakeredis, anotando os comandos chamados direto no
    cliente (as escritas vão por pipeline e não interessam aqui)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls: List[tuple] = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, args))
            return attr(*args, **kwargs)

        return _wrapped

    def names(self) -> List[str]:
        return [name for name, _ in self.calls]


class _RecordingPipeline:
    def __init__(self, inner: Any, log: List[tuple]) -> None:
        self._inner = inner
        self._log = log

    def hincrbyfloat(self, *args: Any) -> Any:
        self._log.append(("hincrbyfloat", args))
        return self._inner.hincrbyfloat(*args)

    def expire(self, *args: Any) -> Any:
        self._log.append(("expire", args))
        return self._inner.expire(*args)

    def hdel(self, *args: Any) -> Any:
        self._log.append(("hdel", args))
        return self._inner.hdel(*args)

    def execute(self) -> Any:
        return self._inner.execute()


class _RecordingRedis:
    """Cliente cujo pipeline anota os comandos enfileirados."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.log: List[tuple] = []

    def pipeline(self, *args: Any, **kwargs: Any) -> _RecordingPipeline:
        return _RecordingPipeline(self._inner.pipeline(*args, **kwargs), self.log)

    def hdels(self) -> List[tuple]:
        return [args for name, args in self.log if name == "hdel"]


def _legacy_read_series(
    r: Any,
    kind: str,
    oid: str,
    metrics: List[str],
    *,
    minutes: int,
    now: float,
    bucket_seconds: int = 60,
) -> Dict[str, List[list]]:
    """A leitura ANTIGA, reescrita aqui como referência: hash inteiro, filtro
    pelo piso em Python. A nova tem de devolver exatamente o mesmo."""
    cutoff = int(now // bucket_seconds) * bucket_seconds - minutes * 60
    raw_metrics = set(metrics)
    if "latency_avg" in raw_metrics:
        raw_metrics.update({"latency_sum", "latency_count"})
    fetched: Dict[str, Dict[int, float]] = {}
    for metric in raw_metrics:
        raw = r.hgetall(obs._key(kind, oid, metric)) or {}
        fetched[metric] = {int(k): float(v) for k, v in raw.items() if int(k) >= cutoff}
    out: Dict[str, List[list]] = {}
    for metric in metrics:
        if metric in ("latency_sum", "latency_count"):
            continue
        if metric == "latency_avg":
            sums = fetched.get("latency_sum", {})
            cnts = fetched.get("latency_count", {})
            out[metric] = [[m, sums[m] / cnts[m]] for m in sorted(sums) if cnts.get(m)]
        else:
            d = fetched.get(metric, {})
            out[metric] = [[m, d[m]] for m in sorted(d)]
    return out


# ── (1) Escrita: o hash de uma entidade ativa não cresce sem limite ───────


def test_active_hash_stays_bounded_after_many_minutes() -> None:
    """1000 minutos de escrita contínua — a entidade nunca fica ociosa, então a
    chave nunca expira. Antes: 1000 campos. Agora: a janela + o bucket atual."""
    r = _fake()
    key = obs._key("dest", "d1", "sent")
    with patch.object(obs, "_redis", return_value=r):
        for i in range(1000):
            assert obs.record_counter("dest", "d1", "sent", 1, now=NOW + i * 60) is True
            assert r.hlen(key) <= WINDOW + 1
        last = NOW + 999 * 60
        total = obs.read_window_total("dest", "d1", "sent", minutes=WINDOW, now=last)
    assert r.hlen(key) == WINDOW + 1
    # A janela inteira continua legível: a poda não comeu nada que ainda vale.
    assert total == float(WINDOW + 1)


def test_sparse_writes_stay_bounded_too() -> None:
    """Escritas espaçadas (uma a cada 7 min) deixam buracos; a poda por
    intervalo ``[prev - W, b - W)`` tem de cobrir o buraco inteiro."""
    r = _fake()
    key = obs._key("route", "r1", "matched")
    with patch.object(obs, "_redis", return_value=r):
        for i in range(0, 2000, 7):
            obs.record_counter("route", "r1", "matched", 1, now=NOW + i * 60)
    newest = max(int(f) for f in r.hkeys(key))
    assert r.hlen(key) <= WINDOW + 1
    assert all(int(f) >= newest - WINDOW * 60 for f in r.hkeys(key))


def test_latency_pair_is_bounded_through_record_counter() -> None:
    """``record_latency`` grava pelo ``record_counter`` — herda a poda."""
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        for i in range(600):
            obs.record_latency("dest", "d1", 0.25, now=NOW + i * 60)
    assert r.hlen(obs._key("dest", "d1", "latency_sum")) <= WINDOW + 1
    assert r.hlen(obs._key("dest", "d1", "latency_count")) <= WINDOW + 1


# ── (2) Primeira escrita de um processo novo ─────────────────────────────


def test_first_write_of_new_process_prunes_previous_window() -> None:
    """Processo recém-iniciado não sabe o que o anterior podou: na 1ª escrita
    apaga a janela anterior inteira ``[b - 2W, b - W)``, sem ler o hash."""
    r = _fake()
    key = obs._key("dest", "d1", "sent")
    for m in range(400):  # herança: 400 min de campos, nunca podados
        r.hset(key, str(MIN - m * 60), "1")
    with patch.object(obs, "_redis", return_value=r):
        assert obs.record_counter("dest", "d1", "sent", 1, now=NOW) is True
    fields = {int(f) for f in r.hkeys(key)}
    # Dentro da retenção [b - W, b]: intacto.
    assert all((MIN - m * 60) in fields for m in range(0, WINDOW + 1))
    # A janela anterior [b - 2W, b - W): apagada.
    assert not any((MIN - m * 60) in fields for m in range(WINDOW + 1, 2 * WINDOW + 1))
    # Além de 2W a escrita não alcança — é assunto de ``sweep_stale_buckets``.
    assert all((MIN - m * 60) in fields for m in range(2 * WINDOW + 1, 400))


def test_prune_is_only_queued_when_the_bucket_changes() -> None:
    inner = _fake()
    rec = _RecordingRedis(inner)
    key = obs._key("dest", "d1", "sent")
    with patch.object(obs, "_redis", return_value=rec):
        obs.record_counter("dest", "d1", "sent", 1, now=NOW)  # 1ª do processo
        first = rec.hdels()
        obs.record_counter("dest", "d1", "sent", 1, now=NOW + 1)  # mesmo bucket
        obs.record_counter("dest", "d1", "sent", 1, now=NOW + 2)
        same_bucket = rec.hdels()
        obs.record_counter("dest", "d1", "sent", 1, now=NOW + 60)  # bucket seguinte
        next_bucket = rec.hdels()
    # 1ª escrita: UMA janela de nomes, num comando só.
    assert len(first) == 1
    assert first[0][0] == key
    assert len(first[0]) - 1 == WINDOW
    # Mesmo bucket: nenhum comando a mais.
    assert same_bucket == first
    # Bucket seguinte: exatamente o campo que acabou de vencer.
    assert len(next_bucket) == 2
    assert next_bucket[1] == (key, str(MIN - WINDOW * 60))
    assert inner.hget(key, str(MIN)) == "3"


def test_large_prune_range_is_chunked() -> None:
    """Granularidade fina × TTL longo: 1440 nomes viram vários HDEL limitados."""
    rec = _RecordingRedis(_fake())
    with patch.object(obs, "_redis", return_value=rec):
        obs.record_counter(
            "rule", "1", "matches", 1, now=NOW, ttl_seconds=24 * HOUR, bucket_seconds=60
        )
    hdels = rec.hdels()
    assert len(hdels) == 3
    assert all(len(args) - 1 <= obs._HDEL_CHUNK for args in hdels)
    assert sum(len(args) - 1 for args in hdels) == 1440


def test_clock_going_backwards_never_prunes() -> None:
    """Escrita num bucket mais antigo que o último deste processo (relógio para
    trás, teste com ``now`` decrescente) não poda nem recua o estado."""
    rec = _RecordingRedis(_fake())
    with patch.object(obs, "_redis", return_value=rec):
        obs.record_counter("dest", "d1", "sent", 1, now=NOW)
        before = len(rec.hdels())
        obs.record_counter("dest", "d1", "sent", 1, now=NOW - 600)
    assert len(rec.hdels()) == before
    assert obs._last_bucket[obs._key("dest", "d1", "sent")] == MIN


def test_failed_write_does_not_advance_prune_state() -> None:
    """Pipeline que falha no ``execute`` não podou nada: o intervalo tem de ser
    recalculado na próxima escrita, não dado como feito."""

    class _FailingPipeline:
        def hincrbyfloat(self, *_a: object) -> None:
            return None

        def expire(self, *_a: object) -> None:
            return None

        def hdel(self, *_a: object) -> None:
            return None

        def execute(self) -> None:
            raise RuntimeError("redis down")

    class _FailingRedis:
        def pipeline(self) -> _FailingPipeline:
            return _FailingPipeline()

    with patch.object(obs, "_redis", return_value=_FailingRedis()):
        assert obs.record_counter("dest", "d1", "sent", 1, now=NOW) is False
    assert obs._key("dest", "d1", "sent") not in obs._last_bucket


def test_pipeline_without_hdel_still_writes() -> None:
    """A poda é melhor-esforço DENTRO de melhor-esforço: um pipeline que não
    sabe HDEL (duplo de teste antigo) perde a poda, nunca o incremento."""
    inner = _fake()

    class _NoHdelPipeline:
        def __init__(self) -> None:
            self._pipe = inner.pipeline()

        def hincrbyfloat(self, *args: Any) -> Any:
            return self._pipe.hincrbyfloat(*args)

        def expire(self, *args: Any) -> Any:
            return self._pipe.expire(*args)

        def execute(self) -> Any:
            return self._pipe.execute()

    class _NoHdelRedis:
        def pipeline(self) -> _NoHdelPipeline:
            return _NoHdelPipeline()

    with patch.object(obs, "_redis", return_value=_NoHdelRedis()):
        assert obs.record_counter("dest", "d1", "sent", 4, now=NOW) is True
    assert inner.hget(obs._key("dest", "d1", "sent"), str(MIN)) == "4"


def test_prune_state_map_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(obs, "_PRUNE_STATE_MAX_KEYS", 3)
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        for i in range(10):
            obs.record_counter("dest", f"d{i}", "sent", 1, now=NOW)
            assert len(obs._last_bucket) <= 3
    # Esvaziar o mapa não perde dado: todas as 10 escritas estão no Redis.
    assert all(r.hget(obs._key("dest", f"d{i}", "sent"), str(MIN)) == "1" for i in range(10))


# ── (3) Leitura: mesma resposta de antes, sem carregar o hash ────────────


def _seed_mixed_series(r: Any) -> None:
    """200 min de dado com buracos + latência, gravados em ordem crescente."""
    for i in range(200):
        t = NOW - (199 - i) * 60
        if i % 3 != 0:
            obs.record_counter("dest", "d1", "sent", float(i % 5 + 1), now=t)
        if i % 4 == 0:
            obs.record_latency("dest", "d1", 0.1 * (i % 7 + 1), now=t)
        if i % 10 == 0:
            obs.record_counter("dest", "d1", "dlq", 2, now=t)


@pytest.mark.parametrize("minutes", [0, 1, 5, 60, 179, 180])
def test_read_series_matches_legacy_whole_hash_read(minutes: int) -> None:
    r = _fake()
    metrics = ["sent", "dlq", "latency_avg", "latency_sum", "never_written"]
    with patch.object(obs, "_redis", return_value=r):
        _seed_mixed_series(r)
        new = obs.read_series("dest", "d1", metrics, minutes=minutes, now=NOW)
    old = _legacy_read_series(r, "dest", "d1", metrics, minutes=minutes, now=NOW)
    assert new == old
    # Forma: métrica sem dado vira lista vazia; interna nunca é emitida; e não
    # há ponto sintético — só bucket que EXISTE vira ponto (buracos seguem buracos).
    assert new["never_written"] == []
    assert "latency_sum" not in new
    if minutes >= 60:
        assert 0 < len(new["sent"]) < minutes + 1


def test_window_totals_match_legacy_sum() -> None:
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        _seed_mixed_series(r)
        for minutes in (1, 5, 60, 180):
            expected = float(
                sum(
                    v
                    for _, v in _legacy_read_series(
                        r, "dest", "d1", ["sent"], minutes=minutes, now=NOW
                    )["sent"]
                )
            )
            assert obs.read_window_total("dest", "d1", "sent", minutes=minutes, now=NOW) == expected
            assert (
                obs.read_window_total_strict("dest", "d1", "sent", minutes=minutes, now=NOW)
                == expected
            )
            assert obs.read_window_rate(
                "dest", "d1", "sent", minutes=minutes, now=NOW
            ) == expected / (minutes * 60)


def test_window_not_multiple_of_bucket_matches_legacy() -> None:
    """Janela de 90 min sobre buckets HORÁRIOS: o piso cai no meio de um bucket
    e a leitura começa no primeiro epoch alinhado acima dele, como antes."""
    r = _fake()
    hour = int(NOW // HOUR) * HOUR
    with patch.object(obs, "_redis", return_value=r):
        for hours_ago, value in ((0, 1), (1, 2), (2, 4), (3, 8)):
            obs.record_counter(
                "rule", "5", "matches", value,
                now=hour - hours_ago * HOUR, ttl_seconds=25 * HOUR, bucket_seconds=HOUR,
            )
        new = obs.read_series("rule", "5", ["matches"], minutes=90, now=NOW, bucket_seconds=HOUR)
    old = _legacy_read_series(r, "rule", "5", ["matches"], minutes=90, now=NOW, bucket_seconds=HOUR)
    assert new == old == {"matches": [[hour - HOUR, 2.0], [hour, 1.0]]}


def test_writer_one_bucket_ahead_of_reader_is_still_visible() -> None:
    """Escritor alguns ms adiantado grava no bucket seguinte ao "agora" do
    leitor. A leitura antiga enxergava; a nova também (``_READ_AHEAD_BUCKETS``)."""
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        obs.record_counter("dest", "d1", "sent", 7, now=NOW + 60)
        assert obs.read_window_total("dest", "d1", "sent", minutes=5, now=NOW) == 7.0
        assert obs.read_window_total_strict("dest", "d1", "sent", minutes=5, now=NOW) == 7.0


def test_counter_reads_never_load_the_whole_hash() -> None:
    """Nenhuma leitura de contador usa HGETALL — nem com o hash inflado."""
    inner = _fake()
    key = obs._key("dest", "d1", "sent")
    for m in range(5000):  # hash legado: 5000 campos
        inner.hset(key, str(MIN - m * 60), "1")
    spy = _SpyRedis(inner)
    with patch.object(obs, "_redis", return_value=spy):
        series = obs.read_series("dest", "d1", ["sent", "latency_avg"], minutes=5, now=NOW)
        total = obs.read_window_total("dest", "d1", "sent", minutes=5, now=NOW)
        strict = obs.read_window_total_strict("dest", "d1", "sent", minutes=5, now=NOW)
        rate = obs.read_window_rate("dest", "d1", "sent", minutes=5, now=NOW)
    assert "hgetall" not in spy.names()
    assert set(spy.names()) == {"hmget"}
    # Pede exatamente os campos da janela: 5 min atrás .. agora (+ folga).
    for _name, args in spy.calls:
        assert len(args[1]) == 5 + 1 + obs._READ_AHEAD_BUCKETS
    assert [p[0] for p in series["sent"]] == [MIN - m * 60 for m in range(5, -1, -1)]
    assert total == strict == 6.0
    assert rate == 6.0 / 300.0


def test_gauges_still_use_their_own_hash() -> None:
    """O hash de gauges (nome → valor) não mudou: segue lido inteiro."""
    spy = _SpyRedis(_fake())
    with patch.object(obs, "_redis", return_value=spy):
        obs.set_gauge("dest", "d1", "queue_depth", 42)
        gauges = obs.read_gauges("dest", "d1", ["queue_depth", "missing"])
    assert gauges == {"queue_depth": "42", "missing": None}
    assert ("hgetall", (obs._gauge_key("dest", "d1"),)) in spy.calls


def test_absurd_window_is_capped() -> None:
    spy = _SpyRedis(_fake())
    with patch.object(obs, "_redis", return_value=spy):
        obs.record_counter("dest", "d1", "sent", 3, now=NOW)
        total = obs.read_window_total("dest", "d1", "sent", minutes=10_000_000, now=NOW)
    assert total == 3.0
    hmgets = [args for name, args in spy.calls if name == "hmget"]
    assert len(hmgets) == 1
    assert len(hmgets[0][1]) == obs._READ_MAX_FIELDS


def test_strict_read_distinguishes_failure_from_zero() -> None:
    """Zero de verdade devolve 0.0; falha de leitura PROPAGA no strict e vira
    0.0 só no best-effort — a mesma distinção de antes, agora sobre HMGET."""

    class _Boom:
        def hmget(self, *_a: object) -> None:
            raise RuntimeError("redis down")

    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        assert obs.read_window_total_strict("rule", "404", "matches", minutes=60, now=NOW) == 0.0
    with patch.object(obs, "_redis", return_value=_Boom()):
        assert obs.read_window_total("rule", "404", "matches", minutes=60, now=NOW) == 0.0
        assert obs.read_series("rule", "404", ["matches"], minutes=60, now=NOW) == {"matches": []}
        with pytest.raises(RuntimeError, match="redis down"):
            obs.read_window_total_strict("rule", "404", "matches", minutes=60, now=NOW)


def test_window_longer_than_ttl_still_warns(caplog: pytest.LogCaptureFixture) -> None:
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        with caplog.at_level("DEBUG"):
            obs.read_window_total_strict("rule", "1", "matches", minutes=24 * 60, now=NOW)
    assert any("janela" in rec.message and "TTL" in rec.message for rec in caplog.records)


# ── (4) ttl/bucket por chamador (métricas por regra) ─────────────────────


def test_rule_metric_profile_is_respected() -> None:
    """Buckets horários com TTL de 25h: a retenção é de 25 buckets, não 180."""
    ttl = inflight_runtime.RULE_METRIC_TTL_SECONDS
    bucket = inflight_runtime.RULE_METRIC_BUCKET_SECONDS
    window = ttl // bucket  # 25
    r = _fake()
    key = obs._key("rule", "42", "matches")
    hour = int(NOW // bucket) * bucket
    with patch.object(obs, "_redis", return_value=r):
        for h in range(200):
            obs.record_counter(
                "rule", "42", "matches", 1,
                now=NOW + h * bucket, ttl_seconds=ttl, bucket_seconds=bucket,
            )
        last = NOW + 199 * bucket
        total = obs.read_window_total_strict(
            "rule", "42", "matches",
            minutes=inflight_runtime.RULE_METRIC_WINDOW_MINUTES,
            now=last, bucket_seconds=bucket, ttl_seconds=ttl,
        )
        assert r.ttl(key) == ttl
    newest = hour + 199 * bucket
    assert {int(f) for f in r.hkeys(key)} == {newest - i * bucket for i in range(window + 1)}
    # 24h de janela sobre buckets horários = 25 buckets (o atual + 24).
    assert total == 25.0


def test_profiles_do_not_leak_between_keys() -> None:
    """Uma chave horária/25h e uma por-minuto/3h lado a lado: cada uma é podada
    pela PRÓPRIA janela."""
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        for m in range(0, 30 * 60, 5):  # 30h, uma escrita a cada 5 min
            t = NOW + m * 60
            obs.record_counter("dest", "d1", "sent", 1, now=t)
            obs.record_counter(
                "rule", "9", "matches", 1, now=t, ttl_seconds=25 * HOUR, bucket_seconds=HOUR
            )
    assert r.hlen(obs._key("dest", "d1", "sent")) <= WINDOW + 1
    assert 25 <= r.hlen(obs._key("rule", "9", "matches")) <= 26


def test_inflight_rule_metric_writer_stays_bounded() -> None:
    """O escritor real das métricas por regra (``inflight/runtime.py``) passa
    os próprios ttl/bucket — o hash dele também fica na janela dele."""
    r = _fake()
    with patch.object(obs, "_redis", return_value=r):
        for h in range(120):
            with patch.object(obs, "_now", return_value=NOW + h * HOUR):
                assert inflight_runtime._record_rule_metric("matches", 7, 3) is True
    key = obs._key("rule", "7", "matches")
    window = inflight_runtime.RULE_METRIC_TTL_SECONDS // inflight_runtime.RULE_METRIC_BUCKET_SECONDS
    assert r.hlen(key) == window + 1
    assert all(int(f) % inflight_runtime.RULE_METRIC_BUCKET_SECONDS == 0 for f in r.hkeys(key))


# ── (5) Varredura de legado ──────────────────────────────────────────────


def test_sweep_max_age_covers_every_writer_ttl() -> None:
    """A varredura apaga pelo corte de idade; se ele fosse menor que o TTL de
    algum escritor, apagaria dado que ainda está na janela de leitura."""
    assert obs._SWEEP_MAX_AGE_SECONDS >= obs._TTL_SECONDS
    assert obs._SWEEP_MAX_AGE_SECONDS >= inflight_runtime.RULE_METRIC_TTL_SECONDS


def test_sweep_removes_old_fields_and_leaves_everything_else() -> None:
    r = _fake()
    cutoff = NOW - obs._SWEEP_MAX_AGE_SECONDS
    counter = obs._key("dest", "legacy", "sent")
    old = [str(int(cutoff) - 60 * (i + 1)) for i in range(500)]
    recent = [str(MIN - 60 * i) for i in range(10)]
    for field in old + recent:
        r.hset(counter, field, "1")
    r.hset(counter, "42", "x")  # numérico pequeno: não é epoch
    r.hset(counter, "abc", "y")  # não numérico
    # Vizinhos que a varredura NÃO pode tocar:
    gauges = obs._gauge_key("dest", "legacy")
    r.hset(gauges, "queue_depth", "3")
    r.hset(gauges, old[0], "gauge-com-nome-numerico")
    r.lpush(obs._tap_key("legacy"), "{}")
    r.set("obs:alguma:string", "1")
    r.hset("inflight:seq:fora-do-namespace", old[0], "1")

    with patch.object(obs, "_redis", return_value=r):
        stats = obs.sweep_stale_buckets(now=NOW)

    assert stats["fields_deleted"] == 500
    assert stats["completed"] == 1
    assert set(r.hkeys(counter)) == set(recent) | {"42", "abc"}
    assert r.hgetall(gauges) == {"queue_depth": "3", old[0]: "gauge-com-nome-numerico"}
    assert r.lrange(obs._tap_key("legacy"), 0, -1) == ["{}"]
    assert r.get("obs:alguma:string") == "1"
    assert r.hgetall("inflight:seq:fora-do-namespace") == {old[0]: "1"}


def test_sweep_keeps_fields_inside_the_largest_writer_window() -> None:
    """Um contador por regra com 25h de dado sobrevive inteiro à varredura."""
    r = _fake()
    hour = int(NOW // HOUR) * HOUR
    with patch.object(obs, "_redis", return_value=r):
        for h in range(26):
            obs.record_counter(
                "rule", "3", "matches", 1,
                now=hour - h * HOUR, ttl_seconds=25 * HOUR, bucket_seconds=HOUR,
            )
        before = r.hgetall(obs._key("rule", "3", "matches"))
        stats = obs.sweep_stale_buckets(now=NOW)
    assert stats["fields_deleted"] == 0
    assert r.hgetall(obs._key("rule", "3", "matches")) == before


def test_sweep_is_bounded_per_run_and_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uma execução faz trabalho limitado; as seguintes continuam de onde ela
    parou (cursor no Redis) até a passada fechar."""
    monkeypatch.setattr(obs, "_SWEEP_SCAN_COUNT", 5)
    r = _fake()
    cutoff = int(NOW - obs._SWEEP_MAX_AGE_SECONDS)
    for k in range(40):
        for i in range(20):
            r.hset(obs._key("dest", f"d{k}", "sent"), str(cutoff - 60 * (i + 1)), "1")
        r.hset(obs._key("dest", f"d{k}", "sent"), str(MIN), "1")

    with patch.object(obs, "_redis", return_value=r):
        first = obs.sweep_stale_buckets(now=NOW, max_scans=1)
        assert first["scans"] == 1
        assert first["completed"] == 0
        assert 0 < first["fields_deleted"] < 40 * 20  # limitado: não fez tudo
        runs = 1
        done = False
        while runs < 200 and not done:
            done = bool(obs.sweep_stale_buckets(now=NOW, max_scans=1)["completed"])
            runs += 1
    assert done
    assert runs > 2  # precisou de várias execuções — o teto valeu
    for k in range(40):
        assert r.hkeys(obs._key("dest", f"d{k}", "sent")) == [str(MIN)]


def test_sweep_field_budget_stops_inside_a_huge_hash() -> None:
    """Um único hash gigante não é varrido de uma vez: o teto de campos
    examinados interrompe, e execuções seguintes terminam o serviço."""
    r = _fake()
    cutoff = int(NOW - obs._SWEEP_MAX_AGE_SECONDS)
    key = obs._key("dest", "enorme", "sent")
    r.hset(key, mapping={str(cutoff - 60 * (i + 1)): "1" for i in range(5000)})
    r.hset(key, str(MIN), "1")

    with patch.object(obs, "_redis", return_value=r):
        first = obs.sweep_stale_buckets(now=NOW, max_fields=1000)
        assert first["fields_examined"] <= 1000 + obs._SWEEP_HSCAN_COUNT
        assert 0 < first["fields_deleted"] < 5000
        for _ in range(100):
            if r.hlen(key) == 1:
                break
            obs.sweep_stale_buckets(now=NOW, max_fields=1000)
    assert r.hkeys(key) == [str(MIN)]


def test_sweep_never_raises() -> None:
    class _Boom:
        def get(self, *_a: object) -> None:
            raise RuntimeError("redis down")

        def scan(self, *_a: object, **_k: object) -> None:
            raise RuntimeError("redis down")

    with patch.object(obs, "_redis", return_value=_Boom()):
        stats = obs.sweep_stale_buckets(now=NOW)
    assert stats["fields_deleted"] == 0
    assert stats["completed"] == 0

    with patch.object(obs, "_redis", side_effect=RuntimeError("sem cliente")):
        assert obs.sweep_stale_buckets(now=NOW)["fields_deleted"] == 0
