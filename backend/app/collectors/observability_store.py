"""Native observability store — self-sufficient time-series.

The product's own dashboards read from HERE (Redis), so the UI works WITHOUT a
Prometheus/Grafana deployment (Superfície A). The same events also feed the
OTel-native instruments (``metrics.py`` → OTLP-push) for the SRE/ops surface
(Superfície B) — "one set of events, two surfaces": the native UI (this store)
and the vendor-neutral OTel export.

Model: per-minute buckets in Redis HASHes, shared across ALL worker containers
(they connect to the same state Redis → naturally aggregated).

  obs:{kind}:{id}:{metric}   HASH {bucket_epoch -> accumulated float}  (counters)
  obs:{kind}:{id}:gauges     HASH {name -> "value"}                    (latest state)

``kind`` ∈ {dest, route, source, rule, ...}. ``metric`` ∈ {sent, rejected, dlq,
shed, latency_sum, latency_count, routed, dropped, matched, ...}. Key cardinality
is bounded (1 key per active entity × metric); event_id is NEVER part of a key.

O que é GARANTIDO sobre o tamanho de cada hash de contador — e por quem:

* O TTL é da CHAVE, não do campo, e é DESLIZANTE: toda escrita o renova. Ele só
  recolhe a entidade que PAROU de receber escrita. Uma entidade ativa nunca
  expira, então o TTL sozinho não limita a quantidade de campos — medido numa
  instalação de produção: um hash com exatamente N campos N minutos depois de o
  Redis nascer, um campo novo por minuto, para sempre.
* Quem limita o hash é a ESCRITA: ``record_counter`` apaga, no mesmo pipeline do
  incremento, os campos de bucket que saíram da retenção
  (``ceil(ttl_seconds / bucket_seconds)`` buckets). Em regime, um hash ativo tem
  no máximo ``janela + 1`` campos. A poda é por NOME determinístico de campo —
  nunca lê o hash — e é melhor-esforço como o resto da escrita.
* A LEITURA pede só os campos da janela (``HMGET`` de nomes determinísticos),
  nunca o hash inteiro: o custo é proporcional à janela pedida, não ao que
  estiver armazenado.
* ``sweep_stale_buckets`` é a rede de segurança: recolhe campos antigos que a
  poda da escrita não alcança (hashes inflados por versões anteriores a esta
  garantia). Roda numa task de manutenção, com trabalho limitado por execução.

ALL writes are best-effort (never raise into the hot path). The client is a
fork-safe cached SYNC redis so producer (sync) and worker
(async, via asyncio.to_thread) and the API (async, via to_thread) share one path.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_TTL_SECONDS = 3 * 60 * 60  # 3h sliding window — DEFAULT ttl for callers that don't override
_BUCKET_SECONDS = 60  # per-minute buckets — DEFAULT granularity for callers that don't override
_TAP_MAX = 50  # live data-tap ring size per destination
_client = None
_client_pid: Optional[int] = None
_lock = threading.Lock()

# ── Poda na escrita ─────────────────────────────────────────────────────
# chave → bucket mais recente que ESTE processo gravou nela. É o que permite
# apagar os campos vencidos por nome, sem ler o hash: entre duas escritas do
# mesmo processo, o que venceu é exatamente o intervalo entre os dois buckets.
_last_bucket: Dict[str, int] = {}
# Teto do mapa acima. A cardinalidade de chaves já é limitada (entidade ×
# métrica), então isto é só o cinto de segurança: estourou, esvazia — o custo é
# cada chave refazer UMA vez a poda de "primeira escrita" (uma janela de campos).
_PRUNE_STATE_MAX_KEYS = 50_000
# Campos por comando HDEL. A poda normal apaga 1 campo; a de primeira escrita,
# uma janela (180 no default). O fatiamento só existe para a combinação
# granularidade fina × TTL longo não virar um comando gigante.
_HDEL_CHUNK = 500

# ── Leitura ─────────────────────────────────────────────────────────────
# Buckets À FRENTE do relógio do leitor que ainda entram na leitura. A escrita
# vem de outros processos/hosts; um escritor alguns ms adiantado grava no bucket
# seguinte ao que o leitor considera "agora", e a leitura antiga (hash inteiro,
# filtrado só pelo piso) enxergava esse campo.
_READ_AHEAD_BUCKETS = 1
# Teto de campos por leitura. Nenhuma série retém mais que a própria janela de
# TTL (180 campos no default, 25 nas métricas por regra); uma janela absurda
# pedida por engano não pode virar um HMGET ilimitado num endpoint de polling.
_READ_MAX_FIELDS = 10_000

# ── Varredura de legado (``sweep_stale_buckets``) ───────────────────────
# Idade a partir da qual um campo de bucket é lixo para QUALQUER chamador. Tem
# de ser >= o maior TTL em uso — hoje 25h (``RULE_METRIC_TTL_SECONDS``, métricas
# por regra); 48h deixa folga. Um teste amarra as duas constantes.
_SWEEP_MAX_AGE_SECONDS = 48 * 60 * 60
# Tetos por execução. ``_KEYS`` e ``_SCANS`` são conferidos ENTRE lotes do SCAN;
# ``_FIELDS`` (campos EXAMINADOS, apagados ou não) interrompe no meio de um lote.
_SWEEP_MAX_KEYS = 5_000
_SWEEP_MAX_FIELDS = 1_000_000
_SWEEP_MAX_SCANS = 2_000
_SWEEP_SCAN_COUNT = 500
_SWEEP_HSCAN_COUNT = 1_000
# Onde a varredura parou. Sem isto o ``SCAN`` recomeçaria sempre do zero e os
# tetos acima fariam as mesmas primeiras chaves serem as únicas visitadas (o
# keyspace é compartilhado com outras famílias de chave, não só ``obs:*``).
_SWEEP_CURSOR_KEY = "obs:sweep:cursor"
_SWEEP_CURSOR_TTL_SECONDS = 24 * 60 * 60
# Piso para um nome de campo ser tratado como epoch de bucket (2001-09-09). Um
# campo numérico pequeno é outra coisa (id, índice) e não é assunto da varredura.
_SWEEP_MIN_EPOCH = 1_000_000_000


def _now() -> float:
    return time.time()


def _bucket_epoch(now: Optional[float], bucket_seconds: int) -> int:
    """Epoch of the bucket ``now`` falls into, aligned to ``bucket_seconds``.

    Generalizes the old per-minute-only ``_minute()``: a 24h read window over
    per-minute buckets means 1440 hash fields per key (and a TTL that must
    outlive all of them); an hourly bucket for the same window is 24 fields.
    Callers pick the granularity per call via ``record_counter``/
    ``read_window_total``'s ``bucket_seconds`` kwarg — the default (60s)
    reproduces the original per-minute behaviour byte-for-byte.
    """
    return int((now if now is not None else _now()) // bucket_seconds) * bucket_seconds


def _minute(now: Optional[float]) -> int:
    return _bucket_epoch(now, _BUCKET_SECONDS)


def _redis():
    """Fork-safe cached sync client to the STATE redis (shared across containers)."""
    global _client, _client_pid
    pid = os.getpid()
    if _client is not None and _client_pid == pid:
        return _client
    with _lock:
        if _client is None or _client_pid != pid:
            import redis as redis_sync

            from ..core.config import settings

            _client = redis_sync.from_url(
                settings.REDIS_URL or "redis://localhost:6379/0", decode_responses=True
            )
            _client_pid = pid
    return _client


def _key(kind: str, oid: str, metric: str) -> str:
    return f"obs:{kind}:{oid}:{metric}"


def _gauge_key(kind: str, oid: str) -> str:
    return f"obs:{kind}:{oid}:gauges"


# ── Retenção por nome de campo ──────────────────────────────────────────


def _window_buckets(ttl_seconds: int, bucket_seconds: int) -> int:
    """Quantos buckets a retenção de ``ttl_seconds`` cobre, arredondado para
    cima (um TTL que não é múltiplo da granularidade retém o bucket parcial)."""
    return max(0, int(math.ceil(float(ttl_seconds) / float(bucket_seconds))))


def _aged_out_fields(key: str, bucket: int, ttl_seconds: int, bucket_seconds: int) -> List[str]:
    """Nomes dos campos de ``key`` que venceram com a escrita no ``bucket``.

    Não toca o Redis: os nomes são determinísticos (epochs alinhados a
    ``bucket_seconds``), então dá para apagar sem ler. Seja ``W`` a janela em
    buckets e ``b`` o bucket da escrita:

    * o processo já gravou esta chave em ``prev`` → venceu ``[prev - W, b - W)``,
      normalmente UM campo;
    * primeira escrita deste processo na chave → ``[b - 2W, b - W)``, a janela
      anterior inteira. É o que cobre o reinício: o processo novo não sabe o que
      o antigo podou, mas tudo que o antigo deixou vivo está nesse intervalo.

    O início nunca recua além de ``b - 2W``: se o processo ficou mais de uma
    janela sem gravar a chave, ou ela expirou pelo TTL (ninguém mais gravava),
    ou outro processo a manteve viva e podou o trecho dele. Isso limita o custo
    de uma escrita a ``W`` nomes, por mais tempo que o processo tenha ficado
    parado.

    Mesmo bucket (ou relógio para trás) ⇒ nada a podar — é o caso de quase toda
    chamada, e sai antes de qualquer aritmética.
    """
    prev = _last_bucket.get(key)
    if prev is not None and bucket <= prev:
        return []
    span = _window_buckets(ttl_seconds, bucket_seconds) * bucket_seconds
    end = bucket - span  # exclusivo: o primeiro bucket que FICA
    start = bucket - 2 * span
    if prev is not None:
        start = max(start, prev - span)
    return [str(epoch) for epoch in range(start, end, bucket_seconds)]


def _queue_prune(pipe: Any, key: str, bucket: int, ttl_seconds: int, bucket_seconds: int) -> None:
    """Enfileira no ``pipe`` os HDEL dos campos vencidos. Nunca levanta.

    Guardado à parte da escrita de propósito: a poda é melhor-esforço DENTRO de
    melhor-esforço. Se ela falhar ao ser montada, o incremento e o EXPIRE já
    enfileirados seguem para o ``execute`` — perder a poda de um ciclo custa um
    campo a mais no hash; perder o incremento custa dado.
    """
    try:
        stale = _aged_out_fields(key, bucket, ttl_seconds, bucket_seconds)
        for index in range(0, len(stale), _HDEL_CHUNK):
            pipe.hdel(key, *stale[index:index + _HDEL_CHUNK])
    except Exception:
        logger.debug("observability_store: poda de buckets falhou (%s)", key, exc_info=True)


def _remember_bucket(key: str, bucket: int) -> None:
    """Registra que este processo gravou ``key`` em ``bucket``. Só avança."""
    prev = _last_bucket.get(key)
    if prev is not None:
        if bucket > prev:
            _last_bucket[key] = bucket
        return
    if len(_last_bucket) >= _PRUNE_STATE_MAX_KEYS:
        _last_bucket.clear()
    _last_bucket[key] = bucket


def _window_epochs(now: Optional[float], minutes: int, bucket_seconds: int) -> List[int]:
    """Epochs de bucket que uma leitura de ``minutes`` enxerga, em ordem.

    Mesmo piso da leitura antiga (``epoch >= bucket_atual - minutes * 60``); o
    teto é o bucket atual mais ``_READ_AHEAD_BUCKETS``. O piso é alinhado PARA
    CIMA quando a janela não é múltipla da granularidade — só existem campos em
    epochs alinhados, e ``>= piso`` começa no primeiro deles.
    """
    current = _bucket_epoch(now, bucket_seconds)
    cutoff = current - minutes * 60
    start = cutoff + (-cutoff) % bucket_seconds
    last = current + _READ_AHEAD_BUCKETS * bucket_seconds
    floor = last - (_READ_MAX_FIELDS - 1) * bucket_seconds
    if start < floor:
        logger.debug(
            "observability_store: janela de %d min em buckets de %d s passa de "
            "%d campos — leitura limitada aos mais recentes",
            minutes, bucket_seconds, _READ_MAX_FIELDS,
        )
        start = floor
    return list(range(start, last + bucket_seconds, bucket_seconds))


# ── Writes (best-effort) ────────────────────────────────────────────────


def record_counter(
    kind: str,
    oid: str,
    metric: str,
    value: float = 1.0,
    *,
    now: Optional[float] = None,
    ttl_seconds: int = _TTL_SECONDS,
    bucket_seconds: int = _BUCKET_SECONDS,
) -> bool:
    """Accumulate ``value`` into the current bucket of ``metric``. Best-effort
    (never raises). ``ttl_seconds``/``bucket_seconds`` default to the original
    3h/per-minute pair — pass them explicitly for a different retention/
    granularity profile (e.g. hourly buckets with a 25h TTL for a 24h read
    window; per-minute buckets would need 1440 fields per hash for the same
    window). A caller that reads this series back MUST pass the matching
    ``bucket_seconds`` to ``read_window_total``/``read_series``, or the window
    cutoff will be computed against the wrong epoch alignment.

    Devolve ``True`` quando a gravação foi confirmada e ``False`` quando ela se
    perdeu. Engolir a exceção mantém o contrato best-effort (nenhum hot path
    cai porque o Redis caiu), mas engolir TAMBÉM o veredito deixava a perda
    invisível: a chave nunca nasce, e do lado da leitura ausência de chave é
    indistinguível de "o contador é zero mesmo" — nem ``read_window_total`` nem
    ``read_window_total_strict`` alcançam esse buraco. Quem precisa distinguir
    conta a falha no lado da ESCRITA, que é o único que sabe que ela houve.
    Chamador que não se importa segue ignorando o retorno, sem mudança.

    RETENÇÃO: quando a escrita cai num bucket novo para este processo, o mesmo
    pipeline apaga os campos que saíram da janela de ``ttl_seconds`` (ver
    ``_aged_out_fields``). É isso — e não o TTL da chave, que toda escrita
    renova — que impede o hash de uma entidade ativa de crescer um campo por
    bucket para sempre. Na escrita que repete o bucket (quase todas), nenhum
    comando a mais é enviado."""
    if value == 0:
        # Nada a gravar não é perda — ``True``. Devolver ``False`` aqui faria
        # todo chamador que conta falha reportar prejuízo onde não houve escrita
        # nenhuma pedida.
        return True
    try:
        bucket = _bucket_epoch(now, bucket_seconds)
        key = _key(kind, oid, metric)
        r = _redis()
        pipe = r.pipeline()
        pipe.hincrbyfloat(key, str(bucket), float(value))
        pipe.expire(key, ttl_seconds)
        _queue_prune(pipe, key, bucket, ttl_seconds, bucket_seconds)
        pipe.execute()
    except Exception:
        logger.debug("observability_store.record_counter falhou (%s/%s/%s)", kind, oid, metric, exc_info=True)
        return False
    # Só DEPOIS do ``execute``: se o pipeline falhou, a poda não aconteceu e o
    # intervalo tem de ser recalculado na próxima escrita, não dado como feito.
    _remember_bucket(key, bucket)
    return True


def record_latency(kind: str, oid: str, seconds: float, *, now: Optional[float] = None) -> None:
    """Accumulate latency sum + count per minute → the reader computes the avg.

    O par ``latency_sum``/``latency_count`` tem que ser gravado JUNTO ou não ser
    gravado: ``record_counter`` descarta valor zero, então um ``seconds``
    igual a 0 gravaria só o ``count`` e enviesaria a média para baixo
    (``sum/(count+1)``). Amostra não-positiva é descartada inteira — é o que
    mantém a média honesta."""
    if seconds <= 0:
        return
    record_counter(kind, oid, "latency_sum", seconds, now=now)
    record_counter(kind, oid, "latency_count", 1.0, now=now)


def set_gauge(kind: str, oid: str, name: str, value: object) -> None:
    try:
        key = _gauge_key(kind, oid)
        r = _redis()
        pipe = r.pipeline()
        pipe.hset(key, name, str(value))
        pipe.expire(key, _TTL_SECONDS)
        pipe.execute()
    except Exception:
        logger.debug("observability_store.set_gauge falhou (%s/%s/%s)", kind, oid, name, exc_info=True)


# ── Reads (best-effort → empty on error) ────────────────────────────────


def read_series(
    kind: str,
    oid: str,
    metrics: List[str],
    *,
    minutes: int = 60,
    now: Optional[float] = None,
    bucket_seconds: int = _BUCKET_SECONDS,
) -> Dict[str, List[list]]:
    """{metric: [[bucket_epoch, value], ...]} for the last ``minutes``. The
    synthetic metric ``latency_avg`` is derived from latency_sum/latency_count.
    ``bucket_seconds`` must match what ``record_counter`` used to write the
    series (default: per-minute, same as before this kwarg existed).

    Lê por ``HMGET`` dos campos da janela — nunca o hash inteiro. Só os buckets
    que EXISTEM viram ponto (sem preenchimento com zero), como sempre foi."""
    epochs = _window_epochs(now, minutes, bucket_seconds)
    fields = [str(epoch) for epoch in epochs]
    raw_metrics = set(metrics)
    if "latency_avg" in raw_metrics:
        raw_metrics.update({"latency_sum", "latency_count"})

    fetched: Dict[str, Dict[int, float]] = {}
    try:
        r = _redis()
        for metric in raw_metrics:
            try:
                values = (r.hmget(_key(kind, oid, metric), fields) if fields else None) or []
            except Exception:
                values = []
            fetched[metric] = {
                epoch: float(value)
                for epoch, value in zip(epochs, values)
                if value is not None
            }
    except Exception:
        logger.debug("observability_store.read_series falhou (%s/%s)", kind, oid, exc_info=True)

    out: Dict[str, List[list]] = {}
    for metric in metrics:
        # ``latency_sum``/``latency_count`` são accounting INTERNO (derivam o
        # latency_avg); nunca os emitimos como série, mesmo se o caller pedir
        # explicitamente (evita vazar contadores crus).
        if metric in ("latency_sum", "latency_count"):
            continue
        if metric == "latency_avg":
            sums = fetched.get("latency_sum", {})
            cnts = fetched.get("latency_count", {})
            pts = [
                [m, sums[m] / cnts[m]] for m in sorted(sums) if cnts.get(m)
            ]
        else:
            d = fetched.get(metric, {})
            pts = [[m, d[m]] for m in sorted(d)]
        out[metric] = pts
    return out


def _warn_if_window_exceeds_ttl(
    kind: str, oid: str, metric: str, *, minutes: int, ttl_seconds: int
) -> None:
    """A window longer than the TTL used to write the series will silently
    under-count (the oldest buckets are outside the retained window) — this is
    exactly the "3h TTL, 24h window" bug this module used to have. Diagnostic
    only (debug level): the caller is responsible for keeping the two in sync,
    this just makes the mismatch discoverable instead of a mystery zero."""
    if minutes * 60 > ttl_seconds:
        logger.debug(
            "observability_store: janela de %d min pedida > TTL de %d s "
            "configurado (%s/%s/%s) — buckets fora da janela retida já "
            "expiraram no Redis; a soma pode estar sub-contada",
            minutes, ttl_seconds, kind, oid, metric,
        )


def read_window_total(
    kind: str,
    oid: str,
    metric: str,
    *,
    minutes: int,
    now: Optional[float] = None,
    bucket_seconds: int = _BUCKET_SECONDS,
    ttl_seconds: int = _TTL_SECONDS,
) -> float:
    """Soma do counter ``metric`` na janela de ``minutes`` (0.0 em erro/sem dado).

    Best-effort DE PROPÓSITO — qualquer falha de leitura (Redis fora do ar,
    timeout, ...) vira ``0.0``, INDISTINGUÍVEL de "a série existe e soma zero".
    Quando essa ambiguidade importa (ex.: contador de disparos de regra, onde
    um operador vendo "0" precisa saber se a regra está muda ou se a leitura
    falhou), use ``read_window_total_strict``.

    ``bucket_seconds``/``ttl_seconds`` devem espelhar o que ``record_counter``
    usou para escrever a série (defaults = comportamento original: per-minute/
    3h)."""
    _warn_if_window_exceeds_ttl(kind, oid, metric, minutes=minutes, ttl_seconds=ttl_seconds)
    series = read_series(kind, oid, [metric], minutes=minutes, now=now, bucket_seconds=bucket_seconds)
    return float(sum(v for _, v in series.get(metric, [])))


def read_window_total_strict(
    kind: str,
    oid: str,
    metric: str,
    *,
    minutes: int,
    now: Optional[float] = None,
    bucket_seconds: int = _BUCKET_SECONDS,
    ttl_seconds: int = _TTL_SECONDS,
) -> float:
    """Como ``read_window_total``, mas PROPAGA qualquer falha de leitura (Redis
    indisponível, timeout, resposta corrompida) em vez de mascará-la como
    ``0.0``.

    ``read_window_total``/``read_series`` são best-effort de propósito (nunca
    podem derrubar um dashboard) — mas isso faz ``0.0`` ambíguo: tanto "a regra
    não disparou na janela" quanto "não consegui falar com o Redis" produzem o
    mesmo zero. Para contadores onde essa distinção importa — ex.: "disparos
    nas últimas 24h" por regra de correlação, onde "0 disparos" e "não sei"
    NUNCA podem parecer a mesma coisa para o operador — o chamador usa esta
    função, captura a exceção NO SEU nível e devolve ``None`` (nunca ``0``)
    para a UI renderizar "—" com tooltip de erro.

    Soma direta dos campos da janela de um único counter (``HMGET``) — não
    passa por ``read_series`` (que engole exceções por design) e não suporta
    métricas sintéticas como ``latency_avg``; para essas, use ``read_series``."""
    _warn_if_window_exceeds_ttl(kind, oid, metric, minutes=minutes, ttl_seconds=ttl_seconds)
    epochs = _window_epochs(now, minutes, bucket_seconds)
    r = _redis()
    if not epochs:
        return 0.0
    raw = r.hmget(_key(kind, oid, metric), [str(epoch) for epoch in epochs]) or []
    return float(sum(float(v) for v in raw if v is not None))


def read_window_rate(
    kind: str, oid: str, metric: str, *, minutes: int, now: Optional[float] = None
) -> float:
    """Taxa média (eventos/segundo) do counter ``metric`` na janela de ``minutes``
    — soma por-minuto / segundos da janela. Padrão AxoSyslog ``eps_last_*``:
    pré-computado no app, sem depender do Prometheus. 0.0 sem dado/erro."""
    if minutes <= 0:
        return 0.0
    return read_window_total(kind, oid, metric, minutes=minutes, now=now) / (minutes * 60)


def read_gauges(kind: str, oid: str, names: List[str]) -> Dict[str, Optional[str]]:
    # HGETALL aqui é deliberado e limitado: o hash de gauges é nome → último
    # valor (um campo por gauge), não cresce com o tempo.
    try:
        raw = _redis().hgetall(_gauge_key(kind, oid)) or {}
    except Exception:
        raw = {}
    return {n: raw.get(n) for n in names}


# ── Live data-tap per destination (Axoflow-style) ──────


def _tap_key(destination_id: str) -> str:
    return f"obs:tap:dest:{destination_id}"


def record_tap(destination_id: str, envelopes: List[Dict[str, Any]]) -> None:
    """Push recently-dispatched envelopes onto the destination's tap ring
    (newest first, capped). Best-effort.

    Redação: aplica ``_redact`` (mascara chaves cujo NOME é de segredo conhecido
    — token/password/secret/…). NÃO é um classificador de PII: campos PII sob
    chaves arbitrárias do evento ``raw`` do vendor passam. É redação-de-segredos,
    não PII-safe.

    LPUSH+LTRIM rodam em MULTI/EXEC (``transaction=True``) → o ring é cap-ado de
    forma ATÔMICA; um leitor concorrente nunca enxerga mais que ``_TAP_MAX``.
    """
    if not envelopes:
        return
    try:
        from .audit_buffer import _redact

        items = [
            json.dumps(_redact(e), default=str) for e in envelopes[:_TAP_MAX]
        ]
        key = _tap_key(destination_id)
        r = _redis()
        pipe = r.pipeline(transaction=True)  # MULTI/EXEC — LPUSH+LTRIM atômicos
        pipe.lpush(key, *items)
        pipe.ltrim(key, 0, _TAP_MAX - 1)
        pipe.expire(key, _TTL_SECONDS)
        pipe.execute()
    except Exception:
        logger.debug("observability_store.record_tap falhou (%s)", destination_id, exc_info=True)


def read_tap(destination_id: str, *, limit: int = _TAP_MAX) -> List[Dict[str, Any]]:
    """Most-recent dispatched envelopes for a destination (redacted)."""
    try:
        raw = _redis().lrange(_tap_key(destination_id), 0, limit - 1) or []
    except Exception:
        raw = []
    out: List[Dict[str, Any]] = []
    for item in raw:
        try:
            out.append(json.loads(item))
        except (TypeError, ValueError):
            continue
    return out


# ── Varredura de campos antigos (manutenção) ────────────────────────────


def _as_text(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return None
    return None


def _sweepable(key: Any) -> bool:
    """A chave pode ser um hash de CONTADOR? Gauges (nome → valor), o ring do
    tap (lista) e o cursor da própria varredura ficam de fora pelo nome."""
    name = _as_text(key)
    if name is None or not name.startswith("obs:"):
        return False
    if name == _SWEEP_CURSOR_KEY or name.startswith("obs:tap:"):
        return False
    return not name.endswith(":gauges")


def _is_stale_bucket_field(field: Any, cutoff: int) -> bool:
    """O campo é um epoch de bucket mais velho que ``cutoff``?

    Conservador nas duas pontas: só dígitos ASCII, e só a partir de
    ``_SWEEP_MIN_EPOCH`` — um campo que não parece epoch nunca é apagado.
    """
    name = _as_text(field)
    if name is None or not name.isascii() or not name.isdigit() or len(name) > 12:
        return False
    return _SWEEP_MIN_EPOCH <= int(name) < cutoff


def _sweep_hash(r: Any, key: Any, cutoff: int, stats: Dict[str, int], max_fields: int) -> bool:
    """Apaga de ``key`` os campos de bucket anteriores a ``cutoff``.

    Devolve ``False`` quando parou no meio do hash por causa do teto de campos
    examinados; ``True`` quando o percorreu até o fim ou a chave não é um hash
    (``WRONGTYPE`` — outra família sob ``obs:*``; ignorada, não é erro).
    Qualquer outra falha (conexão, timeout) sobe: não faz sentido insistir
    chave a chave com o Redis fora.
    """
    import redis as redis_sync

    cursor = 0
    counted = False
    while True:
        try:
            cursor, page = r.hscan(key, cursor=cursor, count=_SWEEP_HSCAN_COUNT)
        except redis_sync.exceptions.ResponseError:
            return True
        if not counted:
            stats["hashes"] += 1
            counted = True
        page = page or {}
        stats["fields_examined"] += len(page)
        stale = [field for field in page if _is_stale_bucket_field(field, cutoff)]
        for index in range(0, len(stale), _HDEL_CHUNK):
            stats["fields_deleted"] += int(r.hdel(key, *stale[index:index + _HDEL_CHUNK]) or 0)
        if int(cursor) == 0:
            return True
        if stats["fields_examined"] >= max_fields:
            return False


def sweep_stale_buckets(
    *,
    max_age_seconds: int = _SWEEP_MAX_AGE_SECONDS,
    max_keys: int = _SWEEP_MAX_KEYS,
    max_fields: int = _SWEEP_MAX_FIELDS,
    max_scans: int = _SWEEP_MAX_SCANS,
    now: Optional[float] = None,
) -> Dict[str, int]:
    """Recolhe campos de bucket antigos dos hashes de contador. Nunca levanta.

    POR QUE EXISTE: a poda de ``record_counter`` alcança no máximo duas janelas
    para trás. Um hash inflado por uma versão anterior (semanas de campos, um
    por minuto) tem campos que ela nunca vai nomear — e a chave não expira
    enquanto a entidade estiver ativa. Esta varredura é o único caminho para
    esses campos saírem; depois da primeira passada completa ela vira rede de
    segurança barata (cada hash saudável tem no máximo uma janela de campos).

    O QUE APAGA: só campos cujo NOME é um epoch (dígitos, ``>=
    _SWEEP_MIN_EPOCH``) mais velho que ``now - max_age_seconds``, em chaves
    ``obs:*`` que não sejam gauges, tap nem o próprio cursor. ``max_age_seconds``
    tem de ser >= o maior TTL que algum chamador usa na escrita; o default
    (48h) cobre o maior em uso (25h, métricas por regra) com folga.

    TRABALHO LIMITADO por execução (``max_keys``, ``max_fields``, ``max_scans``)
    e RETOMÁVEL: o cursor do ``SCAN`` fica em ``obs:sweep:cursor``, então a
    execução seguinte continua de onde esta parou em vez de revisitar sempre as
    mesmas chaves. Parou no meio de um lote por causa do teto de campos ⇒ o lote
    é refeito na próxima (o que já foi apagado não custa de novo) — exceto se
    era o primeiro lote da execução, caso em que a varredura avança mesmo assim,
    para um lote patológico não prendê-la para sempre.

    Devolve contadores da execução: ``scans``, ``keys``, ``hashes``,
    ``fields_examined``, ``fields_deleted`` e ``completed`` (1 quando o cursor
    deu a volta no keyspace nesta execução).
    """
    stats: Dict[str, int] = {
        "scans": 0,
        "keys": 0,
        "hashes": 0,
        "fields_examined": 0,
        "fields_deleted": 0,
        "completed": 0,
    }
    try:
        r = _redis()
        cutoff = int((now if now is not None else _now()) - max_age_seconds)
        try:
            cursor = max(0, int(r.get(_SWEEP_CURSOR_KEY) or 0))
        except Exception:
            cursor = 0
        resume = cursor
        batches_done = 0
        while stats["scans"] < max_scans and stats["keys"] < max_keys:
            batch_cursor = cursor
            cursor, keys = r.scan(cursor=batch_cursor, match="obs:*", count=_SWEEP_SCAN_COUNT)
            cursor = int(cursor)
            stats["scans"] += 1
            interrupted = False
            for key in keys or ():
                if not _sweepable(key):
                    continue
                if stats["fields_examined"] >= max_fields:
                    interrupted = True
                    break
                stats["keys"] += 1
                if not _sweep_hash(r, key, cutoff, stats, max_fields):
                    interrupted = True
                    break
            if interrupted:
                resume = batch_cursor if batches_done > 0 else cursor
                break
            batches_done += 1
            resume = cursor
            if cursor == 0:
                stats["completed"] = 1
                break
        try:
            r.set(_SWEEP_CURSOR_KEY, str(int(resume)), ex=_SWEEP_CURSOR_TTL_SECONDS)
        except Exception:
            logger.debug("observability_store: falha gravando o cursor da varredura", exc_info=True)
    except Exception:
        logger.debug("observability_store.sweep_stale_buckets falhou", exc_info=True)
    return stats


def reset() -> None:
    """Test seam — drop the cached client and the in-process prune state."""
    global _client, _client_pid
    _client = None
    _client_pid = None
    _last_bucket.clear()
