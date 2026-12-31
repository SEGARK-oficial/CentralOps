"""Spool em disco do receptor syslog: onde o evento espera quando o broker não aceita.

Segmentos append-only (``<seq do 1º registro>.seg``), consumidos na ordem do
nome e apagados só depois do ack de TODOS os registros. Registro =
``tamanho | crc32 | corpo``; um ``kill -9`` no meio de um ``write`` deixa no
máximo um registro cortado no fim, descartado na recuperação.

A posição de leitura fica só em memória: depois de uma queda o segmento da
cabeça é reenviado inteiro, com os MESMOS ids, e a janela de dedupe do
``processor`` absorve.

Sem ``fsync``: o que se cobre é a morte do processo (o page cache sobrevive a
ela), não a queda de energia do host.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_HEADER = struct.Struct(">II")  # tamanho do corpo, crc32 do corpo
_SUFFIX = ".seg"


@dataclass(frozen=True)
class Record:
    """Um evento já pronto para o raw. ``payload`` é o JSON compacto do evento."""

    seq: int
    rid: str
    integration_id: int
    stream: str
    platform: str
    payload: bytes


def _encode(rec: Record) -> bytes:
    meta = json.dumps([rec.seq, rec.rid, rec.integration_id, rec.stream, rec.platform]).encode("ascii")
    body = meta + b"\n" + rec.payload
    return _HEADER.pack(len(body), zlib.crc32(body)) + body


def _decode_at(data: bytes, offset: int) -> Optional[Tuple[Record, int]]:
    """``None`` = registro cortado ou corrompido a partir daqui."""
    start = offset + _HEADER.size
    if start > len(data):
        return None
    size, crc = _HEADER.unpack_from(data, offset)
    body = data[start: start + size]
    if len(body) != size or not size or zlib.crc32(body) != crc:
        return None
    meta, _, payload = body.partition(b"\n")
    seq, rid, integration_id, stream, platform = json.loads(meta)
    return Record(seq, rid, integration_id, stream, platform, payload), start + size


@dataclass
class _Segment:
    path: Path
    size: int
    count: int
    offset: int = 0  # até onde já houve ack
    acked: int = 0


class Spool:
    """Um diretório por processo. NÃO é thread-safe: só o laço de eventos usa."""

    def __init__(self, directory: Path, max_bytes: int, segment_bytes: int = 4 * 1024 * 1024) -> None:
        """Levanta ``OSError`` se o diretório não puder ser criado, escrito ou já
        estiver em uso por outro processo — o chamador segue só em memória."""
        self.directory = directory
        self.max_bytes = max_bytes
        self.segment_bytes = max(1, min(segment_bytes, max_bytes // 4 or 1))
        #: A última escrita não coube (teto ou disco cheio).
        self.full = False
        self.corrupt = 0
        directory.mkdir(parents=True, exist_ok=True)
        self._lock_fd = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            raise
        self._segments: Dict[int, _Segment] = {}
        self._active: Optional[Tuple[int, int]] = None  # (chave do segmento, fd)
        self._peeked: Tuple[int, List[int]] = (0, [])  # (segmento, fim de cada registro lido)
        self._log_at = 0.0
        self.bytes = 0
        self.records = 0
        self._recover()

    def _recover(self) -> None:
        for path in sorted(self.directory.glob(f"*{_SUFFIX}")):
            try:
                key = int(path.stem)
            except ValueError:
                continue
            data = path.read_bytes()
            offset = count = 0
            while offset < len(data):
                found = _decode_at(data, offset)
                if found is None:
                    break
                offset, count = found[1], count + 1
            if offset < len(data):
                self.corrupt += 1
                logger.warning("syslog: spool %s com registro incompleto no fim; %d byte(s) descartados",
                               path.name, len(data) - offset)
                os.truncate(path, offset)
            if not count:
                path.unlink()
                continue
            self._segments[key] = _Segment(path, offset, count)
            self.bytes += offset
            self.records += count

    @property
    def head_seq(self) -> Optional[int]:
        return min(self._segments) if self._segments else None

    def append(self, rec: Record) -> bool:
        """Grava no segmento ativo. ``False`` = não coube; nada foi gravado."""
        data = _encode(rec)
        if self.bytes + len(data) > self.max_bytes:
            self.full = True
            return False
        try:
            if self._active is None:
                self._active = self._open(rec.seq)
            key, fd = self._active
            segment = self._segments[key]
            try:
                if os.write(fd, data) != len(data):
                    raise OSError("escrita parcial")
            except OSError:
                os.ftruncate(fd, segment.size)  # sem meio registro no meio do segmento
                raise
        except OSError as exc:
            self.full = True
            if time.monotonic() - self._log_at >= 60:
                self._log_at = time.monotonic()
                logger.warning("syslog: falha ao gravar no spool %s (%s)", self.directory, exc)
            return False
        segment.size += len(data)
        segment.count += 1
        self.bytes += len(data)
        self.records += 1
        self.full = False
        if segment.size >= self.segment_bytes:
            self._seal()
        return True

    def write_older(self, records: Sequence[Record]) -> int:
        """Grava registros mais ANTIGOS que os do disco em segmentos próprios: o
        nome (seq do primeiro) os põe na frente. Devolve quantos couberam."""
        self._seal()
        written = 0
        for rec in records:
            if not self.append(rec):
                break
            written += 1
        self._seal()
        return written

    def peek(self, limit: int) -> List[Record]:
        """Até ``limit`` registros do segmento mais antigo, sem consumir."""
        while self._segments:
            key = min(self._segments)
            if self._active is not None and self._active[0] == key:
                self._seal()
            segment = self._segments[key]
            with open(segment.path, "rb") as fh:
                fh.seek(segment.offset)
                data = fh.read(segment.size - segment.offset)
            out: List[Record] = []
            ends: List[int] = []
            offset = 0
            while offset < len(data) and len(out) < limit:
                found = _decode_at(data, offset)
                if found is None:
                    break
                rec, offset = found
                out.append(rec)
                ends.append(segment.offset + offset)
            if out:
                self._peeked = (key, ends)
                return out
            self.corrupt += 1
            logger.error("syslog: spool %s corrompido; %d evento(s) perdidos",
                         segment.path.name, segment.count - segment.acked)
            self._drop(key)
        return []

    def ack(self, n: int) -> None:
        """Os ``n`` primeiros do último ``peek`` estão no broker."""
        key, ends = self._peeked
        segment = self._segments.get(key)
        if segment is None or not n:
            return
        segment.offset = ends[n - 1]
        segment.acked += n
        self.records -= n
        self._peeked = (key, ends[n:])
        if segment.offset >= segment.size:
            self._drop(key)

    def close(self) -> None:
        self._seal()
        os.close(self._lock_fd)

    def _open(self, seq: int) -> Tuple[int, int]:
        key = seq
        while key in self._segments:
            key += 1
        path = self.directory / f"{key:020d}{_SUFFIX}"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self._segments[key] = _Segment(path, 0, 0)
        return key, fd

    def _seal(self) -> None:
        if self._active is None:
            return
        key, fd = self._active
        self._active = None
        os.close(fd)
        if not self._segments[key].count:
            self._drop(key)

    def _drop(self, key: int) -> None:
        segment = self._segments.pop(key)
        self.bytes -= segment.size
        self.records -= segment.count - segment.acked
        self.full = False
        try:
            segment.path.unlink()
        except OSError:
            logger.warning("syslog: não consegui apagar %s do spool", segment.path.name, exc_info=True)


def adopt_orphans(base: Path, workers: int) -> None:
    """Menos processos que antes: o processo 0 herda o spool dos que sumiram."""
    mine = base / "w0"
    for other in sorted(base.glob("w*")):
        index = other.name[1:]
        if not index.isdigit() or int(index) < workers:
            continue
        segments = list(other.glob(f"*{_SUFFIX}"))
        if not segments:
            continue
        mine.mkdir(parents=True, exist_ok=True)
        for path in segments:
            target = mine / path.name
            if not target.exists():
                path.rename(target)
        logger.info("syslog: %d segmento(s) de %s adotados", len(segments), other.name)
