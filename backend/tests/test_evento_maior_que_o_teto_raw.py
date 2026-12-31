"""Evento que não cabe num registro do tópico raw não pode parar a coleta.

Produção, dez/2026: uma detecção de 1,1 MB passava do teto de 1 MiB, o ciclo
inteiro falhava, o cursor voltava ao início e o ciclo seguinte relia o mesmo
evento — centenas de vezes por dia, até alguém zerar o coletor.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import zlib

import pytest

from backend.app.collectors import delivery, pipeline
from backend.app.collectors.dataplane import kafka_transport as kt
from backend.app.collectors.dataplane import raw as raw_mod
from backend.app.core.config import settings

_LIMIT = 4096


class _Config:
    collector_batch_size = 500
    collector_batch_flush_seconds = 60


def _compressible(tag: str) -> dict:
    return {"id": tag, "raw": "linha repetida " * 2000}


def _incompressible(tag: str) -> dict:
    return {"id": tag, "raw": base64.b64encode(os.urandom(4 * _LIMIT)).decode()}


@pytest.fixture
def broker(monkeypatch):
    """Produtor falso que, como o aiokafka, recusa registro acima do teto."""
    produced: list = []

    def _produce(dest, value, key, topic, spread=None):
        assert len(value) + len(key) <= _LIMIT, "o broker recusaria este registro"
        produced.append(value)

    monkeypatch.setattr(raw_mod, "_ensure_raw_topic", lambda: None)
    monkeypatch.setattr(settings, "KAFKA_MAX_REQUEST_BYTES", _LIMIT)
    monkeypatch.setattr(kt._producer_thread, "_produce_value", _produce, raising=False)
    return produced


@pytest.fixture
def dlq(monkeypatch):
    rows: list = []

    def _persist(batch, **kw):
        rows.append((batch, kw))
        return True

    monkeypatch.setattr(delivery, "persist_batch_dlq", _persist)
    return rows


def _events(produced: list) -> dict:
    docs = [raw_mod.decode_raw(v) for v in produced]
    return {i: e for d in docs for i, e in zip(d["ids"], d["events"])}


def _collect(*events: dict) -> pipeline.RawProducer:
    producer = pipeline.RawProducer(7, "detections", _Config(), organization_id=3)

    async def _go() -> None:
        for ev in events:
            await producer.process(ev, ev["id"])
        await producer.flush()

    asyncio.run(_go())
    return producer


def test_evento_grande_viaja_comprimido_e_chega_igual(broker, dlq) -> None:
    big = _compressible("grande")
    _collect({"id": "a"}, big, {"id": "b"})
    assert _events(broker) == {"a": {"id": "a"}, "grande": big, "b": {"id": "b"}}
    assert dlq == []


def test_registro_que_cabe_continua_no_formato_da_versao_anterior(broker, dlq) -> None:
    _collect({"id": "a"})
    (value,) = broker
    doc = json.loads(value)
    assert doc["v"] == 1 and doc["events"] == [{"id": "a"}]


def test_evento_que_nem_comprimido_cabe_vai_a_dlq_e_os_vizinhos_seguem(broker, dlq) -> None:
    bad = _incompressible("ruim")
    producer = _collect({"id": "a"}, bad, {"id": "b"})
    assert set(_events(broker)) == {"a", "b"}
    ((batch, kw),) = dlq
    assert batch == [bad]
    assert kw["destination_id"] == "__raw__" and kw["error_kind"] == "size"
    assert kw["organization_id"] == 3
    assert producer._pending == [] and producer._ids == []


def test_dlq_fora_nao_deixa_o_ciclo_avancar(broker, monkeypatch) -> None:
    """Sem o tópico e sem a DLQ, só falhar o ciclo evita perder o evento."""
    monkeypatch.setattr(delivery, "persist_batch_dlq", lambda *a, **k: False)
    with pytest.raises(raw_mod.OversizedRawEventError):
        _collect({"id": "a"}, _incompressible("ruim"))
    assert broker == [], "nada do lote pode ter sido gravado"


def test_evento_acima_do_teto_descomprimido_e_recusado_nos_dois_lados(broker, monkeypatch) -> None:
    value = raw_mod.encode_raw(7, "s", [_compressible("x")], ids=["x"])
    packed = raw_mod._compress_record(value)
    assert packed is not None and raw_mod.decode_raw(packed)["ids"] == ["x"]
    monkeypatch.setattr(raw_mod, "_MAX_INFLATED_BYTES", 1000)
    assert raw_mod._compress_record(value) is None
    with pytest.raises(ValueError):
        raw_mod.decode_raw(packed)


@pytest.mark.parametrize(
    "packed",
    [None, "não é base64", base64.b64encode(b"nao e zlib").decode(),
     base64.b64encode(zlib.compress(b"[1,2,3]")[:-3]).decode()],
)
def test_registro_comprimido_corrompido_e_valueerror(packed) -> None:
    """O processor só trata ``ValueError`` como registro malformado; outra exceção
    derrubaria o consumidor num laço."""
    doc = {"v": 2, "integration_id": 7, "stream": "s", "events_z": packed}
    with pytest.raises(ValueError):
        raw_mod.decode_raw(json.dumps(doc).encode())
