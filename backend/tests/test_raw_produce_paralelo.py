"""Gravação no tópico raw: shards em paralelo e producer que se recupera."""

from __future__ import annotations

import threading

import pytest

from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import raw as raw_mod
from backend.app.core.config import settings


@pytest.fixture(autouse=True)
def _sem_broker(monkeypatch):
    monkeypatch.setattr(raw_mod, "_ensure_raw_topic", lambda: None)
    monkeypatch.setattr(settings, "KAFKA_RAW_SHARDS_PER_STREAM", 8)


def _ids(n: int) -> list:
    return [f"id-{i}" for i in range(n)]


def test_shards_do_lote_sao_gravados_ao_mesmo_tempo(monkeypatch) -> None:
    """A barreira só abre se os 8 shards estiverem em voo juntos: em série, a
    primeira gravação esperaria para sempre (aqui, estoura o prazo)."""
    barrier = threading.Barrier(8)
    monkeypatch.setattr(
        kt._producer_thread, "_produce_value",
        lambda *a, **k: barrier.wait(timeout=5), raising=False,
    )
    ids = _ids(200)
    assert raw_mod.produce_raw(1, "s", [{"i": i} for i in ids], ids=ids) == 200


def test_registros_do_mesmo_shard_saem_em_ordem(monkeypatch) -> None:
    seen: dict = {}
    monkeypatch.setattr(settings, "KAFKA_MAX_REQUEST_BYTES", 4096)
    monkeypatch.setattr(
        kt._producer_thread, "_produce_value",
        lambda dest, value, key, topic, spread=None: seen.setdefault(key, []).extend(
            raw_mod.decode_raw(value)["ids"]
        ),
        raising=False,
    )
    ids = _ids(400)
    raw_mod.produce_raw(1, "s", [{"i": i, "p": "x" * 200} for i in ids], ids=ids)
    for shard_ids in seen.values():
        assert shard_ids == [i for i in ids if i in set(shard_ids)]
    assert sorted(i for s in seen.values() for i in s) == sorted(ids)


def test_falha_de_um_shard_derruba_o_lote(monkeypatch) -> None:
    """2xx só com tudo gravado: um shard sem ack faz o remetente reenviar."""

    def _produce(dest, value, key, topic, spread=None):
        if spread[1] == 3:
            raise RuntimeError("sem ack")

    monkeypatch.setattr(kt._producer_thread, "_produce_value", _produce, raising=False)
    ids = _ids(200)
    with pytest.raises(RuntimeError):
        raw_mod.produce_raw(1, "s", [{"i": i} for i in ids], ids=ids)


def test_producer_descartado_por_erro_fatal_e_recriado_no_envio_seguinte(monkeypatch) -> None:
    producer = kt._ProducerThread()
    started: list = []

    class _Fake:
        async def partitions_for(self, topic):
            return {0}

        async def send_and_wait(self, *a, **k):
            return None

        async def stop(self):
            return None

    async def _start():
        started.append(1)
        return _Fake()

    monkeypatch.setattr(producer, "_start_producer", _start)
    try:
        producer._ensure_started()
        producer._recreate_producer()
        producer._produce_value("__raw__", b"v", b"k", "t", spread=(0, 0))
        assert len(started) == 2
    finally:
        producer.shutdown()
