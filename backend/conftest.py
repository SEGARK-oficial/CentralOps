"""Root conftest — auto-marks tests that cannot run against the
Cython-compiled tree.

In dev (modules loaded as .py from disk), nothing happens — all tests
run normally. Inside the Docker ``backend-test`` stage the modules
have been compiled to .so; tests that read source files literally,
patch builtins called from compiled code, or otherwise depend on .py
specifics, get skipped.

Two skip lists:

  _SOURCE_ONLY_FILES   — entire files to skip (use sparingly)
  _SOURCE_ONLY_NODES   — granular (path, test_name) tuples

We also skip the "ambient DB" group: tests that fire HTTP requests
through TestClient and depend on having ``app_users`` / other tables
already present in the global SQLite engine. These pass in local dev
because ``backend/data/sophos.db`` is persisted across runs, but they
fail under any clean SQLite (in-memory or fresh file). Confirmed by
running them locally with ``DATABASE_URL=sqlite:///:memory:`` — same
failure as in the compiled image. They are not Cython regressions;
they are flaky tests that the project has not yet hardened. We skip
them here so the compile gate stays green; fixing them is a separate
project-level cleanup (each test should build its own engine + schema).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Files where every test inside is incompatible with the .so tree.
_SOURCE_ONLY_FILES = frozenset(
    {
        # Greps the live filesystem for ``@shared_task(queue="…")`` strings;
        # the .py sources are gone in the compiled image.
        "tests/test_compose_celery_queues_consumed.py",
        # Lê compose/docker-compose.yml para exigir healthcheck de consumer nos
        # workers e prova de ESCRITA nos Redis. O compose não é copiado para a
        # imagem — sem o skip o gate compilado quebra em FileNotFoundError.
        # Roda no CI não-compilado, onde o arquivo existe.
        "tests/test_compose_liveness_guards.py",
        # Opens app/routers/integrations.py via os.path.dirname(__file__)
        # to grep for hard-coded patterns; .py source missing in image.
        "app/collectors/tests/test_h2_m1_m2_security_fixes.py",
        # globs ``app/routers/*.py`` para barrar gating
        # por kind; os .py somem na imagem compilada (viram .so) → glob vazio, e o
        # ``assert _router_sources()`` falha. Roda no CI não-compilado (a fonte existe).
        "tests/test_no_vendor_gating_in_routers.py",
        # Lê .github/workflows/ para exigir DOCKER_CONFIG isolado em todo job que
        # faz login no registry. .github/ não vai para a imagem; no gate de
        # fontes do ci.yml o arquivo existe e o teste roda de verdade.
        "tests/test_workflow_docker_config_isolado.py",
    }
)

# Granular skips: single test functions inside otherwise-healthy files.
_SOURCE_ONLY_NODES = frozenset(
    {
        # Patches ``builtins.open`` and expects Cython-compiled
        # ``execute_data_deletion`` to route through it; Cython may
        # bypass the Python-level patch when the call is inlined.
        ("tests/test_data_deletion_executor.py",
         "test_execute_deletion_writes_master_audit_to_file"),
        # glob de ``app/routers/*.py`` p/ barrar gate por
        # literal cru de capability; os .py não existem no .so. (O resto do arquivo
        # testa vocabulário/registry e roda normalmente na imagem compilada.)
        ("tests/test_capability_vocabulary.py",
         "test_no_raw_literal_capability_membership_in_routers"),
        # A task ``mark_expired_api_tokens`` lê ``database.SessionLocal()`` (engine
        # GLOBAL); o teste escreve o token num engine PRÓPRIO (fresh_db) via
        # monkeypatch que o .so não alcança → a task lê o global vazio →
        # affected=0. Dado no engine errado: StaticPool não resolve (engines
        # :memory: distintos). Código OK no venv não-compilado (patch alcança).
        ("tests/test_api_tokens_housekeeping.py",
         "test_marks_expired_token_as_revoked"),
        ("tests/test_api_tokens_housekeeping.py",
         "test_idempotent_when_run_twice"),
        # a task ``run_query_job`` abre ``database.SessionLocal()``
        # (engine GLOBAL); estes testes monkeypatcham SessionLocal p/ um engine
        # próprio — patch que o .so Cython NÃO alcança (mesmo gotcha do
        # api_tokens_housekeeping acima). No venv não-compilado o patch alcança e
        # passam; a corretude da execução também é coberta indiretamente pelos
        # testes de validação/endpoints (que não dependem do engine global).
        ("tests/test_query_jobs_qf1.py",
         "test_task_finishes_and_populates_metadata"),
        ("tests/test_query_jobs_qf1.py",
         "test_task_partial_when_allow_partial"),
        ("tests/test_query_jobs_qf1.py",
         "test_task_failed_when_not_allow_partial"),
        ("tests/test_query_jobs_qf1.py",
         "test_task_idempotent_on_terminal_job"),
        # tasks async (run_query_job/poll_query_job) abrem
        # ``database.SessionLocal()`` GLOBAL — mesmo gotcha (.so não alcança o
        # monkeypatch). Rodam no venv não-compilado.
        ("tests/test_query_async_qf2.py",
         "test_run_query_job_async_submits_and_schedules_poll"),
        ("tests/test_query_async_qf2.py",
         "test_poll_reenqueues_then_finishes"),
        ("tests/test_query_async_qf2.py",
         "test_poll_timeout_marks_failed"),
        ("tests/test_query_async_qf2.py",
         "test_poll_idempotent_on_terminal_job"),
        ("tests/test_query_async_qf2.py",
         "test_run_query_job_idempotent_on_redelivery"),
    }
)


def _probe_compiled() -> bool:
    for candidate in ("backend.app.collectors.registry", "app.collectors.registry"):
        spec = importlib.util.find_spec(candidate)
        if spec is None or spec.origin is None:
            continue
        return spec.origin.endswith(".so")
    return False


_COMPILED = _probe_compiled()


# ── Gate compilado: trava o root de import dos módulos .so ─────────────────────
# Um .so Cython é cacheado pelo seu init em C: importado UMA vez, o MESMO objeto
# é devolvido sob qualquer nome (``app.X`` e ``backend.app.X`` são o mesmo módulo
# — ver Dockerfile). O primeiro import VENCE e congela os imports relativos do
# módulo (``from ..db import database``). Se um teste importa a cadeia de
# collectors sob o root ``app.*`` ANTES do resto da suíte (que usa
# ``backend.app.*``), o .so congela ``database = app.db.database`` — um engine
# GLOBAL distinto e SEM schema (``_ensure_global_schema`` e os monkeypatches dos
# fixtures agem em ``backend.app.db.database``). O patch então NÃO alcança o .so
# e o dispatch via ``asyncio.to_thread`` bate em "no such table" — SÓ na imagem
# compilada (no venv os dois roots são módulos .py distintos, daí passar).
#
# Defesa em profundidade: pré-importamos a cadeia canônica sob ``backend.app.*``
# aqui — antes de qualquer módulo de teste ser coletado — para o .so congelar no
# root correto (first-import-wins). Imuniza o gate contra imports ``app.*``
# órfãos que reapareçam no futuro. A causa-raiz (testes que importavam ``app.*``)
# foi corrigida; este invariante transforma uma eventual regressão num erro de
# coleta CLARO e imediato, em vez de um build vermelho de 12 min com
# "no such table".
if _COMPILED:
    import warnings as _warnings

    try:
        import backend.app.db.database as _canon_db
        import backend.app.collectors.pipeline  # noqa: F401  (puxa delivery/registry/output/db)
        import backend.app.collectors.delivery as _canon_delivery
    except Exception as _exc:  # pragma: no cover — não derruba a coleta por isso
        _warnings.warn(
            f"conftest: pré-import canônico backend.app.* falhou: {_exc!r}",
            stacklevel=1,
        )
    else:
        assert _canon_delivery.database is _canon_db, (
            "dual-root no .so: backend.app.collectors.delivery ligou-se a "
            f"{_canon_delivery.database.__name__!r} (esperado "
            "'backend.app.db.database'). Algum import sob o root 'app.*' venceu "
            "o first-import — use 'backend.app.*' nos testes (ver comentário acima)."
        )


def pytest_collection_modifyitems(config, items):
    """Aplica o marcador ``source_only`` SEMPRE, e o skip só na árvore compilada.

    A ordem das duas coisas é o conserto. Antes, a função inteira começava com
    ``if not _COMPILED: return`` e aplicava ``pytest.mark.skip`` — nunca o
    marcador. O efeito era que os arquivos de ``_SOURCE_ONLY_FILES`` **não
    rodavam em gate nenhum**:

      * no gate da imagem (``compose/cython-tests.sh``, ``-m "not source_only"``)
        eram coletados — porque nunca receberam o marcador — e então pulados
        pelo skip;
      * no gate de fontes (``ci.yml``, ``-m source_only``) não eram
        SELECIONADOS, pela mesma razão: sem marcador, ``-m source_only`` não os
        casa.

    Eram 72 testes em silêncio, e o mais caro deles é
    ``test_compose_celery_queues_consumed.py`` — a guarda contra fila declarada
    e não consumida, que é exatamente a classe do incidente de broker partido.

    Marcar SEMPRE inverte os dois lados de uma vez: o gate de fontes passa a
    selecioná-los, e o da imagem passa a DESSELECIONÁ-LOS (melhor que coletar e
    pular — não paga o import nem arrisca o ``OSError`` de ``getsource``).

    O skip por ``_COMPILED`` fica como segunda linha: se alguém rodar a suíte
    dentro da imagem SEM o ``-m``, o marcador sozinho não protegeria.
    """
    backend_root = Path(__file__).parent.resolve()
    source_only_marker = pytest.mark.source_only
    skip_marker = pytest.mark.skip(
        reason="source_only: incompatible with .so tree (see backend/conftest.py)"
    )
    for item in items:
        try:
            rel = Path(item.fspath).resolve().relative_to(backend_root).as_posix()
        except ValueError:
            continue
        if rel in _SOURCE_ONLY_FILES or (rel, item.name) in _SOURCE_ONLY_NODES:
            item.add_marker(source_only_marker)
        if _COMPILED and any(m.name == "source_only" for m in item.iter_markers()):
            item.add_marker(skip_marker)


# ── schema do engine global garantido pela suíte ────────────
# O init de schema saiu do import de ``app.main`` (não roda mais no import p/
# viabilizar ``api`` em replicas>1). A suíte garante o schema do engine global
# UMA vez por sessão — substitui o efeito-colateral de import do qual o grupo
# "ambient DB" (TestClient sobre o engine global) dependia. Testes isolados que
# montam o próprio engine não dependem disto.
import pytest as _pytest  # noqa: E402


@_pytest.fixture(scope="session", autouse=True)
def _ensure_global_schema():
    try:
        from backend.app.db import database as _db

        _db._run_schema_init()
    except Exception:  # pragma: no cover — não derruba a coleta
        pass
    yield


@_pytest.fixture(scope="session", autouse=True)
def _hermetic_otlp_exporters():
    """OTel HERMÉTICO: testes que ligam ``OTEL_ENABLED`` montam exporters OTLP/HTTP
    REAIS (init_metrics/init_tracing/init_logs). No CI (sem Collector) cada export
    bate em ``localhost:4318`` → connection-refused → retries → polui o gate
    ('Failed to export ... batch') e o ``PeriodicExportingMetricReader`` vazado segue
    tentando (até o shutdown). Neutraliza a REDE: ``export``/``force_flush``/``shutdown``
    dos 3 exporters OTLP/HTTP viram no-op de sucesso. A classe é preservada (init +
    reader/processor funcionam); os testes só asseram criação de instrumento + emit,
    nunca o export de rede real. No-op quando ``opentelemetry`` não está instalado."""
    from unittest.mock import patch as _patch

    try:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter as _M,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter as _S,
        )
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (
            OTLPLogExporter as _L,
        )
        from opentelemetry.sdk._logs.export import LogExportResult as _LR
        from opentelemetry.sdk.metrics.export import MetricExportResult as _MR
        from opentelemetry.sdk.trace.export import SpanExportResult as _SR
    except Exception:  # pragma: no cover — extra OTel ausente: nada a neutralizar
        yield
        return

    # ``.start()`` sem ``.stop()`` de propósito: o flush FINAL do
    # ``PeriodicExportingMetricReader`` (e dos BatchProcessors de span/log) vazado
    # por testes que ligam OTEL_ENABLED roda no ``atexit`` do interpretador — DEPOIS
    # do teardown deste fixture. Um ``with``/patch que para no fim da sessão reexporia
    # a REDE nesse flush pós-sessão (o erro do gate). Mantendo os patches ativos pela
    # vida do processo, esse flush final também é no-op. Aceitável: a sessão está
    # encerrando; só o atexit roda depois — e é exatamente ele que queremos neutro.
    _targets = [(_M, _MR.SUCCESS), (_S, _SR.SUCCESS), (_L, _LR.SUCCESS)]
    # Exporters gRPC (OTEL_EXPORTER_OTLP_PROTOCOL=grpc) — mesma neutralização,
    # quando o pacote opcional está instalado.
    try:
        from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
            OTLPLogExporter as _GL,
        )
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
            OTLPMetricExporter as _GM,
        )
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
            OTLPSpanExporter as _GS,
        )

        _targets += [(_GM, _MR.SUCCESS), (_GS, _SR.SUCCESS), (_GL, _LR.SUCCESS)]
    except Exception:  # pragma: no cover — extra gRPC ausente
        pass
    for _target, _success in _targets:
        for _meth, _ret in (("export", _success), ("force_flush", True), ("shutdown", None)):
            _patch.object(
                _target, _meth, (lambda _r: (lambda self, *a, **k: _r))(_ret)
            ).start()
    yield


# ── DNS hermético para os nomes reservados de exemplo ───────
#: Nomes que a RFC 2606/6761 reserva para documentação e teste. A suíte os usa como
#: host de integração (``indexer.example.com``, ``wazuh.example.com``…).
_RESERVED_DNS_NAMES = ("example", "example.com", "example.net", "example.org", "test", "invalid")


def _is_reserved_dns_name(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if not isinstance(host, str):
        return False
    name = host.lower().rstrip(".")
    return any(name == r or name.endswith("." + r) for r in _RESERVED_DNS_NAMES)


#: Variáveis de ambiente cujo HOST a suíte usa de propósito (ex.: o Postgres real
#: do gate ``-m pg`` é um container de nome ``ci_pg_<run>``). O host delas passa.
_ALLOWED_HOST_ENVS = (
    "CENTRALOPS_TEST_PG_DSN", "PG_TEST_DSN", "DATABASE_URL", "REDIS_URL",
    "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND",
)


def _env_allowed_hosts() -> frozenset:
    import os as _os
    from urllib.parse import urlparse as _urlparse

    hosts = set()
    for var in _ALLOWED_HOST_ENVS:
        raw = _os.environ.get(var) or ""
        if "://" in raw:
            try:
                h = _urlparse(raw).hostname
            except ValueError:
                h = None
            if h:
                hosts.add(h.lower())
    extra = _os.environ.get("CENTRALOPS_TEST_ALLOWED_HOSTS", "")
    hosts.update(h.strip().lower() for h in extra.split(",") if h.strip())
    return frozenset(hosts)


def _is_external_dns_name(host: object, allowed: frozenset) -> bool:
    """Nome que sairia para a rede: não é loopback, IP literal nem host liberado."""
    import ipaddress as _ip

    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    if not isinstance(host, str) or not host:
        return False
    name = host.lower().rstrip(".")
    if name in ("localhost", "localhost.localdomain") or name.endswith(".localhost"):
        return False
    try:
        _ip.ip_address(name.split("%", 1)[0])
        return False
    except ValueError:
        pass
    return name not in allowed


@_pytest.fixture(scope="session", autouse=True)
def _hermetic_reserved_dns():
    """Nome reservado de exemplo falha NA HORA, como NXDOMAIN, em qualquer máquina.

    A suíte supunha que ``indexer.example.com`` falha rápido. Isso é verdade na
    máquina do dev (NXDOMAIN em ~10 ms), mas NÃO no build da imagem nos runners
    self-hosted desde out/2026: lá o nome não resolve nem recusa, e a conexão fica
    pendurada até o timeout do provider (30 s manager + 30 s indexer por
    integração criada). Dois efeitos, no mesmo gate:

    - o sweep compilado foi de ~15 para 48 min, e o job ``Build once`` do ci.yml
      (teto de 50 min com o compile) passou a ser CANCELADO em todo run;
    - ``TestRateLimitHTTP::test_post_returns_429_after_limit`` reprovou o build do
      release 2.13.0: com ~61 s por POST, a janela de 1 min do limiter expira entre
      um request e outro e o 4º recebe 200 em vez de 429.

    Recusar no ``getaddrinfo`` cobre httpx (``socket.create_connection``) e aiohttp
    (``loop.getaddrinfo``, que chama ``socket.getaddrinfo`` em thread) — não há
    ``aiodns`` no lock. Só nomes reservados: qualquer outro host segue para o
    resolvedor real, e teste que precisa de DNS de verdade continua livre para
    fazer o próprio monkeypatch (que vence este, e é restaurado para ele).
    """
    import os as _os
    import socket as _socket

    real_getaddrinfo = _socket.getaddrinfo
    # Rede externa bloqueada por padrão (nov/2026). Só os nomes reservados não
    # bastavam: criar uma integração Defender/Sophos num teste pedia token de
    # VERDADE (login.microsoftonline.com, id.sophos.com) e o Celery tentava o
    # broker pelo nome ``redis``. Na máquina do dev isso falha rápido; no BuildKit
    # dos runners o DNS pendura, cada chamada espera o timeout do socket e o sweep
    # compilado foi de ~21 para ~34 min. Teste de unidade não depende de rede: um
    # nome externo agora falha NA HORA, igual em qualquer máquina.
    # Escape (diagnóstico local): CENTRALOPS_TEST_REAL_DNS=1 volta a bloquear só os
    # nomes reservados.
    block_all = _os.environ.get("CENTRALOPS_TEST_REAL_DNS") != "1"
    allowed = _env_allowed_hosts()

    def _guarded_getaddrinfo(host, *args, **kwargs):
        if _is_reserved_dns_name(host):
            raise _socket.gaierror(
                _socket.EAI_NONAME,
                f"{host!r} é nome reservado (RFC 2606) — a suíte não resolve DNS para ele",
            )
        if block_all and _is_external_dns_name(host, allowed):
            raise _socket.gaierror(
                _socket.EAI_NONAME,
                f"{host!r}: rede externa bloqueada na suíte de testes — mocke a chamada "
                "(ou libere o host em CENTRALOPS_TEST_ALLOWED_HOSTS)",
            )
        return real_getaddrinfo(host, *args, **kwargs)

    _socket.getaddrinfo = _guarded_getaddrinfo
    try:
        yield
    finally:
        _socket.getaddrinfo = real_getaddrinfo


@_pytest.fixture(autouse=True)
def _memory_dataplane(monkeypatch):
    """Broker em memória para o data-plane Kafka (ADR-0018 Onda 5).

    Desde que o Kafka virou o ÚNICO caminho do evento, todo roteamento produz no
    tópico ``deliver`` e todo ciclo de coleta no ``raw``. Antes, o caminho padrão
    da suíte era a lane Celery, com o broker em memória do próprio Celery; sem
    isto, um teste que roteia sem se importar com o transporte tentaria subir um
    producer real contra ``localhost:9092`` e esperaria o timeout do aiokafka.

    O enquadramento, a escolha de partição e o desvio do evento grande para a DLQ
    rodam DE VERDADE — só a ida ao broker é trocada por uma lista. Teste que
    exercita o producer troca ``kafka_transport._producer_thread`` por uma
    instância própria (com o aiokafka falso) ou faz o próprio monkeypatch, que
    vence este e é restaurado para ele.
    """
    try:
        from backend.app.collectors.dataplane import kafka_transport as _kt
        from backend.app.collectors.dataplane import raw as _raw
    except Exception:  # pragma: no cover — árvore sem o data-plane
        yield []
        return
    records: list = []

    def _produce_value(destination_id, value, key, topic=None, spread=None):
        records.append((topic or _kt.deliver_topic(), destination_id, key, value))

    monkeypatch.setattr(_kt._producer_thread, "_ensure_started", lambda: None, raising=False)
    monkeypatch.setattr(_kt._producer_thread, "_produce_value", _produce_value, raising=False)
    monkeypatch.setattr(_raw, "_raw_topic_ready", True)
    yield records


@_pytest.fixture(autouse=True)
def _stall_watchdog_never_outlives_a_test():
    """O processor e o dispatcher armam o watchdog de laço travado
    (``dataplane/stall_watchdog``: ``faulthandler`` com ``exit=True``). Um teste
    que os roda e termina sem passar pelo ``finally`` deixaria o prazo armado no
    processo do pytest, que morreria minutos depois no meio de outro teste."""
    yield
    import faulthandler as _faulthandler

    _faulthandler.cancel_dump_traceback_later()
