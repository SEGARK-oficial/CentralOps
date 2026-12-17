"""Destino marcado lento: só o EXCEDENTE estaciona na busca.

Medido numa instalação de produção (10–15 eventos/s, dois destinos saudáveis,
disjuntores fechados, entrega em ~0,8 s): em 5 h o dispatcher estacionou 14.853
lotes com ``reason="slow"`` e o drenador entregou 11.746 — o estacionado só
crescia. A causa era do próprio dispatcher: uma travada local de segundos fazia
um lote esperar a vez além de ``KAFKA_DISPATCH_SLOW_PARK_SECONDS``; isso marca o
destino como lento por ``KAFKA_PARKED_HOLD_SECONDS`` e, enquanto durava a marca,
TODO lote dele estacionava já na busca — mesmo com as vagas do destino livres.
O tráfego saía de um caminho de ``KAFKA_DISPATCH_INFLIGHT_PER_DEST`` em paralelo
para o drenador, que entrega um lote por partição de cada vez.

Agora a marca só manda ao estacionamento o que não cabe nas vagas do destino:
o destino realmente lento continua sem ocupar vaga do teto global esperando (os
testes da Onda 4 seguem valendo), e o saudável que só sofreu uma travada volta
ao caminho direto assim que as vagas dele liberam.

Sem broker e sem depender de relógio: a chegada dos registros segue o estado do
teste (``_Scripted``), não um intervalo de tempo.
"""

from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import asyncio
import threading
import time
from typing import Awaitable, Callable, List, Optional, Tuple

from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import parked
from backend.app.collectors.tests.test_dataplane_consumer import (
    _FakeConsumer,
    _install as _install_consumer,
    _msg,
    _real_sleep,
)
from backend.app.collectors.tests.test_dataplane_parked_drain import _ParkedConsumer, _Redis
from backend.app.core.config import Settings, settings

_Pre = Optional[Callable[[], Awaitable[None]]]


class _Scripted(_FakeConsumer):
    """Entrega cada registro só depois da condição dele. A chegada segue o
    estado do teste, não o relógio — o resultado não muda com a CPU disputada."""

    def __init__(self, script: List[Tuple[object, _Pre]], *, timeout: float = 30.0) -> None:
        super().__init__([msg for msg, _ in script])
        self._pre: List[_Pre] = [pre for _, pre in script]
        self._deadline = time.monotonic() + timeout

    async def getone(self, *partitions):
        # A condição pode ser cancelada pelo ``wait_for`` do consumer (1 s) e
        # re-avaliada na volta: só sai da lista depois de cumprida. O prazo é do
        # roteiro inteiro — o de cada espera recomeçaria a cada cancelamento.
        if time.monotonic() > self._deadline:
            raise AssertionError("o roteiro do teste não avançou no prazo")
        if self._pre and self._pre[0] is not None:
            await self._pre[0]()
        if self._pre:
            self._pre.pop(0)
        return await super().getone(*partitions)


async def _until(cond: Callable[[], bool], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("a condição do teste não chegou no prazo")
        await _real_sleep(0.001)


async def _settle() -> None:
    """Deixa rodar os callbacks de fim de tarefa (vaga do destino liberada)."""
    for _ in range(5):
        await _real_sleep(0)


def _event(value: bytes) -> int:
    return kt.decode_delivery(value)["batch"][0]["e"]


def _stall_then_healthy(monkeypatch, total: int = 30):
    """Destino saudável com UMA travada local no começo, e o drenador de verdade
    rodando ao lado. Devolve ``(estacionados, entregues, consumer_do_estacionamento)``.

    Os lotes 0 e 1 ocupam as duas vagas do destino e ficam presos (a travada);
    2 e 3 esperam a vez além do limite, estacionam e marcam o destino como
    lento — a marca dura o teste inteiro (HOLD de 600 s). A travada acaba e os
    lotes 4… chegam um por vez, cada um com o anterior já resolvido: o destino
    tem vaga livre o tempo todo."""
    stall = asyncio.Event()
    delivered: List[int] = []
    parks: List[Tuple[int, str]] = []
    parked_consumer = _ParkedConsumer({0: []})

    async def _dispatch(dest, batch):
        e = batch[0]["e"]
        if e in (0, 1) and not stall.is_set():
            await stall.wait()
        delivered.append(e)

    def _resolved(e: int) -> bool:
        return e in delivered or any(p == e for p, _ in parks)

    async def _stall_is_over():
        await _until(lambda: len(parks) >= 2)
        stall.set()
        await _until(lambda: {0, 1} <= set(delivered))
        await _settle()

    def _after(prev: int):
        async def _pre():
            await _until(lambda: _resolved(prev))
            await _settle()

        return _pre

    script: List[Tuple[object, _Pre]] = []
    for e in range(total):
        pre: _Pre = None
        if e == 4:
            pre = _stall_is_over
        elif e > 4:
            pre = _after(e - 1)
        script.append((_msg(e, "dest", [{"e": e}]), pre))
    deliver_consumer = _Scripted(script)

    _install_consumer(monkeypatch, deliver_consumer, _dispatch)
    # O ``_install`` do consumer zera o ``asyncio.sleep``; aqui nada depende de
    # backoff, e o drenador roda melhor com o relógio de verdade.
    monkeypatch.setattr("asyncio.sleep", _real_sleep)

    import aiokafka

    monkeypatch.setattr(
        aiokafka,
        "AIOKafkaConsumer",
        lambda *a, **k: (
            parked_consumer
            if k.get("group_id") == settings.KAFKA_PARKED_GROUP
            else deliver_consumer
        ),
    )

    async def _noop():
        return None

    monkeypatch.setattr(parked, "ensure_parked_topic", _noop)
    monkeypatch.setattr("backend.app.collectors.celery_app.get_worker_redis", lambda: _Redis())

    async def _park(value, destination_id, reason):
        parks.append((_event(value), reason))
        parked_consumer.records[0].append(value)
        return True

    monkeypatch.setattr(parked, "park", _park)
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_INFLIGHT_PER_DEST", 2)
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_MAX_INFLIGHT", 32)
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_SLOW_PARK_SECONDS", 0.05)
    monkeypatch.setattr(settings, "KAFKA_PARKED_HOLD_SECONDS", 600.0)

    async def _run():
        stop = threading.Event()
        drainer = asyncio.create_task(
            parked.run_parked_consumer(stop_event=stop, hold_seconds=0.02)
        )
        try:
            await kt.run_dispatch_consumer()
            # O estacionamento esvazia: tudo entregue e o tópico commitado até o fim.
            await _until(lambda: len(delivered) >= total)
            await _until(
                lambda: bool(parked_consumer.commits)
                and parked_consumer.commits[-1] == (0, len(parked_consumer.records[0]))
            )
        finally:
            stop.set()
            await drainer

    asyncio.run(_run())
    return parks, delivered, parked_consumer


def test_slow_park_only_excess_is_on_by_default():
    assert Settings.model_fields["KAFKA_DISPATCH_SLOW_PARK_ONLY_EXCESS"].default is True


def test_healthy_destination_recovers_from_a_local_stall(monkeypatch):
    """Depois da travada, com a marca de lento AINDA valendo, o destino saudável
    volta ao caminho direto: nada mais estaciona, e o que estacionou na travada
    é drenado até zerar. Antes, os 26 lotes seguintes estacionavam na busca."""
    total = 30
    parks, delivered, parked_consumer = _stall_then_healthy(monkeypatch, total)

    # Só os dois que esperaram a vez durante a travada foram ao estacionamento.
    assert sorted(parks) == [(2, "slow"), (3, "slow")]
    # Tudo entregue uma vez só, e o estacionamento voltou a zero.
    assert sorted(delivered) == list(range(total))
    assert len(parked_consumer.records[0]) == 2
    assert parked_consumer.commits[-1] == (0, 2)
    assert parked_consumer.pos[0] == 2


def test_park_everything_while_marked_can_be_turned_back_on(monkeypatch):
    """``KAFKA_DISPATCH_SLOW_PARK_ONLY_EXCESS=false`` devolve o comportamento
    anterior: enquanto durar a marca, todo lote do destino estaciona na busca."""
    total = 12
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_SLOW_PARK_ONLY_EXCESS", False)
    parks, delivered, parked_consumer = _stall_then_healthy(monkeypatch, total)

    assert sorted(e for e, _ in parks) == list(range(2, total))
    assert {reason for _, reason in parks} == {"slow"}
    assert sorted(delivered) == list(range(total))
    assert parked_consumer.commits[-1] == (0, total - 2)


def test_marked_destination_does_not_take_the_headroom_of_the_others(monkeypatch):
    """A folga do teto global continua dos destinos saudáveis: com metade das
    vagas em voo ocupada, o lote do destino marcado estaciona na busca mesmo
    com vaga livre nele. Vários destinos lentos juntos não ocupam o dispatcher."""
    stall = asyncio.Event()
    busy = asyncio.Event()
    started: List[str] = []
    delivered: List[str] = []
    parks: List[Tuple[int, str]] = []

    async def _dispatch(dest, batch):
        e = batch[0]["e"]
        started.append(f"{dest}-{e}")
        if dest == "marked" and e in (0, 1):
            await stall.wait()
        if dest == "other":
            await busy.wait()
        delivered.append(f"{dest}-{e}")

    async def _marked_and_free():
        await _until(lambda: len(parks) >= 1)          # marked-2 estourou a espera
        stall.set()
        await _until(lambda: {"marked-0", "marked-1"} <= set(delivered))
        await _settle()

    async def _others_in_flight():
        await _until(lambda: {"other-0", "other-1"} <= set(started))

    async def _headroom_is_back():
        await _until(lambda: len(parks) >= 2)          # marked-3 estacionou na busca
        busy.set()
        await _until(lambda: {"other-0", "other-1"} <= set(delivered))
        await _settle()

    script = [
        (_msg(0, "marked", [{"e": 0}]), None),
        (_msg(1, "marked", [{"e": 1}]), None),
        (_msg(2, "marked", [{"e": 2}]), None),
        (_msg(3, "other", [{"e": 0}]), _marked_and_free),
        (_msg(4, "other", [{"e": 1}]), None),
        (_msg(5, "marked", [{"e": 3}]), _others_in_flight),
        (_msg(6, "marked", [{"e": 4}]), _headroom_is_back),
    ]
    consumer = _Scripted(script)

    async def _park(value, destination_id, reason):
        parks.append((_event(value), reason))
        return True

    _install_consumer(monkeypatch, consumer, _dispatch)
    monkeypatch.setattr("asyncio.sleep", _real_sleep)
    monkeypatch.setattr(parked, "park", _park)
    monkeypatch.setattr("backend.app.collectors.celery_app.get_worker_redis", lambda: _Redis())
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_INFLIGHT_PER_DEST", 2)
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_MAX_INFLIGHT", 4)   # folga = 2
    monkeypatch.setattr(settings, "KAFKA_DISPATCH_SLOW_PARK_SECONDS", 0.05)
    monkeypatch.setattr(settings, "KAFKA_PARKED_HOLD_SECONDS", 600.0)

    asyncio.run(kt.run_dispatch_consumer())

    # marked-2 esperou a vez e estacionou (marca); marked-3 chegou com as duas
    # vagas do destino livres, mas com a folga global tomada: estacionou na busca.
    assert parks == [(2, "slow"), (3, "slow")]
    # marked-4 chegou com a folga de volta e seguiu direto.
    assert "marked-4" in delivered and "marked-3" not in started
    assert list(consumer.commits[-1].values())[0] == 7
