"""Tópico ``raw`` — o buffer durável da ingestão push (ADR-0018 Onda 2).

Antes, ``POST /api/ingest`` e o receptor syslog gravavam numa lista Redis que um
coletor drenava a cada 20 s. O Redis era o único lugar onde o evento push existia
entre o 200 e o processamento — sem réplica, com teto de memória e dividindo o
``volatile-lru`` com o dedupe. Agora o evento vai para ``<prefix>.raw`` com
``acks=all`` ANTES da resposta: um 200 quer dizer "está no log", e o papel
``processor`` (``dataplane/processor.py``) consome e roda o pipeline.

Registro = um lote de eventos de UM (integração, stream), enquadrado por tamanho
como o tópico de entrega. Desde a Onda 3 os coletores PULL também gravam aqui
("coleta só coleta", ``pipeline._run_collection_once``) e mandam junto, em ``ids``, o
id de dedupe que o coletor calculou — o processor não instancia coletor. Registro
sem ``ids`` (push) tem o id derivado no processamento. Chave = ``<integração>:<stream>:<shard>``: o shard
espalha um stream grande por várias partições (e processadores), já que eventos
push não têm ordem a preservar.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import zlib
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ...core.config import settings

logger = logging.getLogger(__name__)

_RAW_VERSION = 1
#: Registro com os eventos comprimidos (``events_z``), usado só quando um evento
#: sozinho não cabe no teto. Versão própria para o registro comum continuar legível
#: por um processor da versão anterior durante a troca.
_RAW_VERSION_COMPRESSED = 2
#: Teto do evento descomprimido. Vale dos dois lados: quem grava recusa acima
#: dele, e quem lê para de inflar nele.
_MAX_INFLATED_BYTES = 32 * 1024 * 1024


class OversizedRawEventError(ValueError):
    """Um ÚNICO evento não cabe num registro do tópico raw (teto do broker), nem
    comprimido. ``event`` é o culpado, para o chamador tirá-lo do lote."""

    def __init__(self, message: str, event: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.event = event


def raw_topic() -> str:
    return f"{settings.KAFKA_TOPIC_PREFIX}.{settings.KAFKA_RAW_TOPIC}"


def id_shard(msg_id: str) -> int:
    """Shard estável para um id de dedupe: o mesmo evento re-buscado em outro
    ciclo cai na MESMA partição, onde mora a janela de dedupe (Onda 3c)."""
    shards = max(1, int(settings.KAFKA_RAW_SHARDS_PER_STREAM or 1))
    return zlib.crc32(str(msg_id).encode("utf-8")) % shards


def stream_base(integration_id: int, stream: str) -> int:
    """Partição-base estável do stream; o shard soma a ela (``kafka_transport``
    escolhe ``(base + shard) % partições``). Espalha streams diferentes pelo
    tópico e mantém os shards de um MESMO stream em partições distintas."""
    return zlib.crc32(f"{integration_id}:{stream}".encode("utf-8"))


def raw_key(integration_id: int, stream: str, shard: Optional[int] = None) -> bytes:
    shards = max(1, int(settings.KAFKA_RAW_SHARDS_PER_STREAM or 1))
    if shard is None:
        shard = random.randrange(shards)
    return f"{integration_id}:{stream}:{shard % shards}".encode("utf-8")


def encode_raw(
    integration_id: int,
    stream: str,
    events: List[Mapping[str, Any]],
    *,
    received_at: Optional[float] = None,
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> bytes:
    doc: Dict[str, Any] = {
        "v": _RAW_VERSION,
        "integration_id": int(integration_id),
        "stream": stream,
        "received_at": received_at if received_at is not None else time.time(),
        "events": list(events),
    }
    if ids is not None:
        doc["ids"] = [str(i) for i in ids]
    if historical:
        # Lote de backfill (ADR-0018 Onda 3d): o processor não grava o batimento
        # da ausência com ele — o evento é passado, não a fonte viva agora.
        doc["historical"] = True
    return _dumps(doc)


def _dumps(doc: Any) -> bytes:
    return json.dumps(
        doc,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
    ).encode("utf-8")


def _compress_record(value: bytes) -> Optional[bytes]:
    """O mesmo registro com ``events`` comprimido em ``events_z``.

    Existe porque a compressão do produtor não ajuda aqui: o aiokafka mede o
    registro ANTES de comprimir. ``None`` quando o evento passa do teto
    descomprimido.
    """
    doc = json.loads(value)
    raw = _dumps(doc.pop("events"))
    if len(raw) > _MAX_INFLATED_BYTES:
        return None
    doc["v"] = _RAW_VERSION_COMPRESSED
    doc["events_z"] = base64.b64encode(zlib.compress(raw)).decode("ascii")
    return _dumps(doc)


def _inflate_events(packed: Any) -> Any:
    if not isinstance(packed, str):
        raise ValueError("registro raw comprimido sem events_z")
    inflater = zlib.decompressobj()
    try:
        # +1: no teto exato o zlib devolveria tudo sem marcar o fim do fluxo.
        raw = inflater.decompress(
            base64.b64decode(packed, validate=True), _MAX_INFLATED_BYTES + 1
        )
    except zlib.error as exc:
        raise ValueError("registro raw comprimido ilegível") from exc
    if not inflater.eof:
        raise ValueError("registro raw comprimido truncado ou acima do teto")
    return json.loads(raw)


def decode_raw(value: bytes) -> Dict[str, Any]:
    """Valida o essencial; levanta ``ValueError`` em registro malformado."""
    doc = json.loads(value)
    if not isinstance(doc, dict):
        raise ValueError("registro raw não é um objeto")
    if doc.get("v") == _RAW_VERSION_COMPRESSED:
        doc["events"] = _inflate_events(doc.pop("events_z", None))
    iid = doc.get("integration_id")
    stream = doc.get("stream")
    events = doc.get("events")
    if not isinstance(iid, int) or not isinstance(stream, str) or not stream:
        raise ValueError("registro raw sem integration_id/stream")
    if not isinstance(events, list):
        raise ValueError("registro raw sem lista de eventos")
    ids = doc.get("ids")
    if ids is not None and (not isinstance(ids, list) or len(ids) != len(events)):
        raise ValueError("registro raw com ids que não casam com os eventos")
    return doc


def _raw_frames(
    integration_id: int,
    stream: str,
    events: List[Mapping[str, Any]],
    limit: int,
    received_at: float,
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> Iterator[Tuple[List[Mapping[str, Any]], bytes]]:
    """Divide por bisseção até cada registro caber em ``limit`` bytes (os ``ids``
    acompanham os eventos na mesma posição)."""
    if not events:
        return
    value = encode_raw(
        integration_id, stream, events, received_at=received_at, ids=ids,
        historical=historical,
    )
    if len(value) <= limit or len(events) == 1:
        yield events, value
        return
    mid = len(events) // 2
    left = ids[:mid] if ids is not None else None
    right = ids[mid:] if ids is not None else None
    yield from _raw_frames(
        integration_id, stream, events[:mid], limit, received_at, left, historical
    )
    yield from _raw_frames(
        integration_id, stream, events[mid:], limit, received_at, right, historical
    )


_raw_topic_ready = False


def _ensure_raw_topic() -> None:
    """Cria o tópico raw uma vez por processo (idempotente)."""
    global _raw_topic_ready
    if _raw_topic_ready:
        return
    from .kafka_transport import _ensure_topic, _producer_thread, topic_size_configs

    configs = {"retention.ms": str(int(settings.KAFKA_RAW_RETENTION_MS))}
    configs.update(topic_size_configs("raw"))
    rf = int(settings.KAFKA_DELIVER_REPLICATION or 1)
    mir = settings.KAFKA_DELIVER_MIN_INSYNC_REPLICAS
    if mir is None:
        mir = 2 if rf >= 3 else (1 if rf == 2 else None)
    if mir:
        configs["min.insync.replicas"] = str(min(int(mir), rf))
    _producer_thread.run_in_loop(
        _ensure_topic(raw_topic(), int(settings.KAFKA_RAW_PARTITIONS), rf, configs),
        timeout=30,
    )
    _raw_topic_ready = True


def produce_raw(
    integration_id: int,
    stream: str,
    events: List[Mapping[str, Any]],
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> int:
    """Grava ``events`` no tópico raw e BLOQUEIA até o ack (``acks=all``).

    Devolve quantos eventos foram gravados. Levanta em falha do broker — o
    chamador responde 503 e a borda re-tenta; nada foi confirmado. Um evento
    sozinho maior que o teto vai comprimido; se nem assim couber, levanta
    :class:`OversizedRawEventError` ANTES de gravar qualquer coisa do lote.
    ``ids`` (opcional) são os ids de dedupe, um por evento. ``historical`` marca
    o lote de um backfill.
    """
    if not events:
        return 0
    if ids is not None and len(ids) != len(events):
        raise ValueError("ids e events com tamanhos diferentes")
    from .kafka_transport import _exceeds_request_limit

    _ensure_raw_topic()
    limit = max(1, int(settings.KAFKA_MAX_REQUEST_BYTES * 0.9))
    received_at = time.time()
    # Com ids (coletor pull), cada evento vai ao shard do SEU id: a janela de
    # dedupe é por partição, e a borda re-buscada no ciclo seguinte precisa cair
    # onde a primeira cópia foi vista. Sem ids (push), um shard sorteado por lote.
    if ids is not None:
        by_shard: Dict[int, Tuple[List[Mapping[str, Any]], List[str]]] = {}
        for ev, msg_id in zip(events, ids):
            evs, sids = by_shard.setdefault(id_shard(msg_id), ([], []))
            evs.append(ev)
            sids.append(str(msg_id))
        parts = [(sh, evs, sids) for sh, (evs, sids) in by_shard.items()]
    else:
        shards = max(1, int(settings.KAFKA_RAW_SHARDS_PER_STREAM or 1))
        parts = [(random.randrange(shards), list(events), None)]
    base = stream_base(integration_id, stream)
    planned = []
    for shard, evs, sids in parts:
        key = raw_key(integration_id, stream, shard)
        for sub, value in _raw_frames(
            integration_id, stream, evs, limit, received_at, sids, historical
        ):
            if len(sub) == 1 and _exceeds_request_limit(value, key):
                size = len(value)
                packed = _compress_record(value)
                if packed is None or _exceeds_request_limit(packed, key):
                    raise OversizedRawEventError(
                        f"evento de {size} bytes excede KAFKA_MAX_REQUEST_BYTES mesmo "
                        f"comprimido (integration={integration_id} stream={stream})",
                        event=sub[0],
                    )
                value = packed
            planned.append((key, value, shard))
    _produce_shards(planned, base)
    return len(events)


#: Shards gravados ao mesmo tempo por lote.
_SHARD_WRITERS = 16


def _produce_shards(planned: List[Tuple[bytes, bytes, int]], base: int) -> None:
    """Grava os registros, um shard por thread; dentro do shard, em ordem.

    Um lote com ids vira até ``KAFKA_RAW_SHARDS_PER_STREAM`` registros, e cada
    gravação espera o ack: em série, 16 shards a ~8 ms seguravam a requisição (ou o
    flush do syslog) por mais de 100 ms. Só volta quando TODAS terminaram; se uma
    falhou, levanta, e o reenvio do lote é absorvido pelo dedupe.
    """
    from .kafka_transport import _producer_thread

    topic = raw_topic()
    by_shard: Dict[int, List[Tuple[bytes, bytes]]] = {}
    for key, value, shard in planned:
        by_shard.setdefault(shard, []).append((key, value))

    def _write(shard: int) -> None:
        for key, value in by_shard[shard]:
            _producer_thread._produce_value("__raw__", value, key, topic, spread=(base, shard))

    if len(by_shard) == 1:
        _write(next(iter(by_shard)))
        return
    with ThreadPoolExecutor(
        max_workers=min(_SHARD_WRITERS, len(by_shard)), thread_name_prefix="raw-produce"
    ) as pool:
        for done in [pool.submit(_write, shard) for shard in by_shard]:
            done.result()


async def produce_raw_async(
    integration_id: int,
    stream: str,
    events: List[Mapping[str, Any]],
    ids: Optional[List[str]] = None,
    historical: bool = False,
) -> int:
    """:func:`produce_raw` fora do event loop (o produce bloqueia até o ack)."""
    return await asyncio.to_thread(
        produce_raw, integration_id, stream, events, ids, historical
    )
