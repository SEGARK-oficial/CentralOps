"""Tamanho dos tópicos do data-plane e reconciliação de tópico existente.

Numa instalação de produção nenhum tópico tinha ``retention.bytes``, o
``segment.bytes`` era o default do broker (128 MiB — com pouco volume o segmento
ativo leva dias para fechar, e a retenção só apaga segmento fechado) e o tópico
de entrega herdava a retenção do broker (7 d). E o que o ensure-topic passa na
criação nunca chegava a um tópico que já existia.

Agora ``topic_size_configs`` monta ``retention.ms``/``retention.bytes``/
``segment.bytes`` de cada tópico a partir do ``config``; o ensure cria com eles
e, se o tópico já existe, aplica SÓ essas chaves com IncrementalAlterConfigs —
best-effort, sem tocar partições, e desligável.

Sem broker: o admin é um dublê que guarda o que recebeu.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio
import types
from typing import List, Optional

import pytest

from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import parked
from backend.app.collectors.dataplane import raw
from backend.app.core.config import Settings, settings

MIB = 1024 * 1024


class _Admin:
    """O que o ensure-topic usa do ``AIOKafkaAdminClient``."""

    def __init__(
        self,
        *,
        create_code: int = 0,
        create_raises: Optional[BaseException] = None,
        has_incremental_api: bool = True,
        send_raises: Optional[BaseException] = None,
        alter_code: int = 0,
    ) -> None:
        self.create_code = create_code
        self.create_raises = create_raises
        self.has_incremental_api = has_incremental_api
        self.send_raises = send_raises
        self.alter_code = alter_code
        self.created: list = []
        self.requests: list = []
        self.api_checks: List[int] = []
        self.partition_calls: list = []
        self.started = self.closed = False

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    async def create_topics(self, new_topics, **kwargs):
        self.created.extend(new_topics)
        if self.create_raises is not None:
            raise self.create_raises
        # Como o aiokafka: tópico que já existe NÃO levanta, vem no corpo.
        return types.SimpleNamespace(
            topic_errors=[(t.name, self.create_code, None) for t in new_topics]
        )

    async def create_partitions(self, *args, **kwargs):
        self.partition_calls.append((args, kwargs))

    def _matching_api_version(self, operation):
        self.api_checks.append(operation[0].API_KEY)
        if not self.has_incremental_api:
            from aiokafka.errors import IncompatibleBrokerVersion

            raise IncompatibleBrokerVersion("broker sem IncrementalAlterConfigs")
        return 0

    async def _send_request(self, request, node_id=None):
        if self.send_raises is not None:
            raise self.send_raises
        self.requests.append(request)
        return types.SimpleNamespace(
            responses=[
                (self.alter_code, "recusado" if self.alter_code else None, r[0], r[1])
                for r in request.resources
            ]
        )


def _use(monkeypatch, admin: _Admin) -> _Admin:
    monkeypatch.setattr("aiokafka.admin.AIOKafkaAdminClient", lambda **kwargs: admin)
    return admin


@pytest.fixture()
def sizes(monkeypatch):
    """Valores explícitos: o teste não depende do ``.env`` de quem roda."""
    values = {
        "KAFKA_MAX_REQUEST_BYTES": MIB,
        "KAFKA_DELIVER_REPLICATION": 1,
        "KAFKA_DELIVER_MIN_INSYNC_REPLICAS": None,
        "KAFKA_TOPIC_CONFIG_RECONCILE": True,
        "KAFKA_RAW_RETENTION_MS": 24 * 3600 * 1000,
        "KAFKA_RAW_RETENTION_BYTES": 0,
        "KAFKA_RAW_SEGMENT_BYTES": 32 * MIB,
        "KAFKA_DELIVER_RETENTION_MS": 48 * 3600 * 1000,
        "KAFKA_DELIVER_RETENTION_BYTES": 0,
        "KAFKA_DELIVER_SEGMENT_BYTES": 32 * MIB,
        "KAFKA_PARKED_RETENTION_MS": 7 * 24 * 3600 * 1000,
        "KAFKA_PARKED_RETENTION_BYTES": 0,
        "KAFKA_PARKED_SEGMENT_BYTES": 32 * MIB,
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    return values


# ── Defaults e montagem das configs ──────────────────────────────────────────


def test_defaults_keep_the_promised_time_windows():
    """Segmento de 32 MiB nos três tópicos e 48 h no tópico de entrega; teto por
    TAMANHO desligado por padrão — as janelas prometidas (24 h no raw, 7 d no
    estacionamento) são por tempo, e um teto por tamanho apagaria registro não
    consumido quando o volume passasse dele."""
    default = lambda name: Settings.model_fields[name].default  # noqa: E731
    for topic in ("RAW", "DELIVER", "PARKED"):
        assert default(f"KAFKA_{topic}_SEGMENT_BYTES") == 32 * MIB
        assert default(f"KAFKA_{topic}_RETENTION_BYTES") == 0
    assert default("KAFKA_DELIVER_RETENTION_MS") == 48 * 3600 * 1000
    # O tópico de entrega nunca guarda menos que o raw.
    assert default("KAFKA_DELIVER_RETENTION_MS") >= default("KAFKA_RAW_RETENTION_MS")
    assert default("KAFKA_TOPIC_CONFIG_RECONCILE") is True


def test_topic_size_configs_come_from_settings(monkeypatch, sizes):
    assert kt.topic_size_configs("raw") == {
        "retention.ms": "86400000",
        "segment.bytes": str(32 * MIB),
    }
    assert kt.topic_size_configs("deliver") == {
        "retention.ms": "172800000",
        "segment.bytes": str(32 * MIB),
    }
    assert kt.topic_size_configs("parked") == {
        "retention.ms": "604800000",
        "segment.bytes": str(32 * MIB),
    }
    # Teto por tamanho ligado: entra, por partição.
    monkeypatch.setattr(settings, "KAFKA_PARKED_RETENTION_BYTES", 128 * MIB)
    assert kt.topic_size_configs("parked")["retention.bytes"] == str(128 * MIB)
    # 0 = não define: o tópico fica com o default do broker.
    monkeypatch.setattr(settings, "KAFKA_DELIVER_RETENTION_MS", 0)
    monkeypatch.setattr(settings, "KAFKA_DELIVER_SEGMENT_BYTES", 0)
    assert kt.topic_size_configs("deliver") == {}


def test_topic_size_configs_never_emit_a_bound_that_cannot_hold(monkeypatch, sizes):
    """Segmento menor que o maior registro, ou retenção menor que um segmento,
    são erros de configuração que o broker aceitaria: sobem para o piso."""
    monkeypatch.setattr(settings, "KAFKA_MAX_REQUEST_BYTES", 4 * MIB)
    monkeypatch.setattr(settings, "KAFKA_RAW_SEGMENT_BYTES", 1000)
    monkeypatch.setattr(settings, "KAFKA_RAW_RETENTION_BYTES", 1)
    configs = kt.topic_size_configs("raw")
    assert configs["segment.bytes"] == str(4 * MIB)
    assert configs["retention.bytes"] == str(4 * MIB)


# ── Criação ──────────────────────────────────────────────────────────────────


def test_new_deliver_topic_is_created_with_the_size_bounds(monkeypatch, sizes):
    admin = _use(monkeypatch, _Admin(create_code=0))
    asyncio.run(kt._ensure_deliver_topic())

    (topic,) = admin.created
    assert topic.name == kt.deliver_topic()
    assert topic.num_partitions == settings.KAFKA_DELIVER_PARTITIONS
    assert topic.topic_configs == {
        "retention.ms": "172800000",
        "segment.bytes": str(32 * MIB),
    }
    # Tópico novo já nasce certo: nada a reconciliar.
    assert admin.requests == [] and admin.closed is True


def test_raw_and_parked_topics_get_their_own_bounds(monkeypatch, sizes):
    seen: dict = {}

    async def _capture(name, partitions, replication, configs):
        seen[name] = (partitions, dict(configs))

    monkeypatch.setattr(kt, "_ensure_topic", _capture)
    monkeypatch.setattr(settings, "KAFKA_PARKED_RETENTION_BYTES", 128 * MIB)
    monkeypatch.setattr(settings, "KAFKA_RAW_SEGMENT_BYTES", 16 * MIB)

    asyncio.run(parked.ensure_parked_topic())
    monkeypatch.setattr(raw, "_raw_topic_ready", False)
    monkeypatch.setattr(
        kt._producer_thread, "run_in_loop", lambda coro, timeout: asyncio.run(coro),
        raising=False,
    )
    raw._ensure_raw_topic()

    partitions, configs = seen[parked.parked_topic()]
    assert partitions == settings.KAFKA_PARKED_PARTITIONS
    assert configs == {
        "retention.ms": "604800000",
        "retention.bytes": str(128 * MIB),
        "segment.bytes": str(32 * MIB),
    }
    partitions, configs = seen[raw.raw_topic()]
    assert partitions == settings.KAFKA_RAW_PARTITIONS
    assert configs == {"retention.ms": "86400000", "segment.bytes": str(16 * MIB)}


# ── Reconciliação de tópico existente ────────────────────────────────────────


@pytest.mark.parametrize("signal", ["error_code_in_response", "exception"])
def test_existing_topic_is_reconciled_with_incremental_alter(monkeypatch, sizes, signal):
    """Tópico que já existe recebe retenção e tamanho de segmento do ambiente,
    e SÓ isso: ``min.insync.replicas`` continua valendo só na criação e as
    partições nunca são tocadas. O aiokafka avisa "já existe" no corpo da
    resposta (código 36); o ramo da exceção cobre cliente que levanta."""
    from aiokafka.errors import TopicAlreadyExistsError

    monkeypatch.setattr(settings, "KAFKA_DELIVER_REPLICATION", 3)   # ⇒ min.insync=2
    monkeypatch.setattr(settings, "KAFKA_DELIVER_RETENTION_BYTES", 256 * MIB)
    admin = _use(
        monkeypatch,
        _Admin(create_code=36)
        if signal == "error_code_in_response"
        else _Admin(create_raises=TopicAlreadyExistsError()),
    )
    asyncio.run(kt._ensure_deliver_topic())

    (topic,) = admin.created
    assert topic.topic_configs["min.insync.replicas"] == "2"
    (request,) = admin.requests
    assert request.API_KEY == 44 and request.API_VERSION == 0
    assert request.validate_only is False
    # Recurso TOPIC (2), operação SET (0), uma entrada por chave reconciliada.
    assert request.resources == [
        (
            2,
            kt.deliver_topic(),
            [
                ("retention.bytes", 0, str(256 * MIB)),
                ("retention.ms", 0, "172800000"),
                ("segment.bytes", 0, str(32 * MIB)),
            ],
        )
    ]
    assert admin.partition_calls == [] and admin.closed is True


@pytest.mark.parametrize(
    "admin",
    [
        _Admin(create_code=36, send_raises=ConnectionError("broker fora")),
        _Admin(create_code=36, has_incremental_api=False),
        _Admin(create_code=36, alter_code=40),   # INVALID_CONFIG
    ],
    ids=["broker_down", "api_not_supported", "config_refused"],
)
def test_reconcile_failure_never_blocks_the_boot(monkeypatch, sizes, admin):
    _use(monkeypatch, admin)
    asyncio.run(kt._ensure_deliver_topic())   # não levanta
    assert admin.api_checks == [44] and admin.closed is True


def test_reconcile_can_be_turned_off(monkeypatch, sizes):
    monkeypatch.setattr(settings, "KAFKA_TOPIC_CONFIG_RECONCILE", False)
    admin = _use(monkeypatch, _Admin(create_code=36))
    asyncio.run(kt._ensure_deliver_topic())
    assert admin.created and admin.api_checks == [] and admin.requests == []


def test_refused_creation_is_not_reconciled(monkeypatch, sizes):
    """Criação recusada por outro motivo (p.ex. RF maior que o cluster) não é
    "já existe": nada a reconciliar, e o boot segue."""
    admin = _use(monkeypatch, _Admin(create_code=38))   # INVALID_REPLICATION_FACTOR
    asyncio.run(kt._ensure_deliver_topic())
    assert admin.requests == [] and admin.api_checks == []


# ── Formato de fio do IncrementalAlterConfigs v0 ─────────────────────────────


def test_incremental_alter_configs_wire_format():
    """O aiokafka não traz esta API; a requisição é montada aqui. Bytes
    conferidos contra a definição do protocolo Kafka (IncrementalAlterConfigs
    v0, KIP-339): [recursos] e ``validate_only``."""
    request_cls = kt._incremental_alter_configs_request()
    assert request_cls.API_KEY == 44 and request_cls.API_VERSION == 0
    request = request_cls(
        resources=[(2, "t", [("segment.bytes", 0, "1")])], validate_only=False
    )
    assert request.encode() == (
        b"\x00\x00\x00\x01"          # 1 recurso
        b"\x02"                      # resource_type = TOPIC
        b"\x00\x01t"                 # resource_name
        b"\x00\x00\x00\x01"          # 1 config
        b"\x00\x0dsegment.bytes"     # name
        b"\x00"                      # config_operation = SET
        b"\x00\x011"                 # value
        b"\x00"                      # validate_only = false
    )
    response = request_cls.RESPONSE_TYPE.decode(
        b"\x00\x00\x00\x00"          # throttle_time_ms
        b"\x00\x00\x00\x01"          # 1 resposta
        b"\x00\x00"                  # error_code = 0
        b"\xff\xff"                  # error_message = null
        b"\x02"                      # resource_type = TOPIC
        b"\x00\x01t"                 # resource_name
    )
    assert [tuple(r) for r in response.responses] == [(0, None, 2, "t")]
    # A mesma classe a cada chamada (o cliente a usa como chave de versão).
    assert kt._incremental_alter_configs_request() is request_cls
