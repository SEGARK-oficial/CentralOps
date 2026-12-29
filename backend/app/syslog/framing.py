"""Separa mensagens syslog de um fluxo TCP/TLS. Puro: bytes entram, mensagens saem.

Dois enquadramentos da RFC 6587:

* **octet-counting** (``<tamanho> <PRI>…``): lê exatamente o tamanho declarado;
* **não-transparente**: a mensagem vai até o LF ou o NUL.

No segundo, nada na RFC diz o que fazer com quebra de linha DENTRO da mensagem, e
descrição de evento (Kaspersky, Windows, stack trace) tem quebra de linha. Regra: se
a mensagem começou com ``<PRI>``, a linha seguinte sem ``<PRI>`` é continuação dela.
Fonte que não manda ``<PRI>`` continua com uma mensagem por linha.

Conexão que começa com ``<PRI>`` sem tamanho fica no segundo até fechar. Senão, uma
linha interna "500 <14>…" (nome de arquivo escolhido por um atacante, por exemplo)
seria lida como cabeçalho e engoliria os eventos seguintes.

O preço é só saber que a mensagem acabou quando a próxima começa. Por isso quem lê o
socket chama ``flush`` depois de ``wait_s`` sem dados.

Mensagens coladas sem separador NÃO são divididas: procurar ``<PRI>`` no meio do texto
deixaria quem controla um nome de arquivo forjar um evento.
"""

from __future__ import annotations

import re
from typing import List, Optional

_PRI_RE = re.compile(rb"<\d{1,3}>")
_OCTET_RE = re.compile(rb"([1-9]\d{0,8}) (?=<\d{1,3}>)")
#: Começo que ainda pode virar um cabeçalho de octet-counting quando chegar mais.
_OCTET_PREFIX_RE = re.compile(rb"[1-9]\d{0,8}( (<\d{0,3})?)?\Z")
_BLANK_RE = re.compile(rb"[\r\n\t \0]+")
_DELIM_RE = re.compile(rb"[\n\0]")

#: Silêncio depois do qual uma mensagem terminada por LF é dada como completa.
CONTINUATION_WAIT_S = 1.0
#: Silêncio tolerado no meio de uma mensagem sem terminador.
PARTIAL_WAIT_S = 30.0


class Framer:
    """Estado de UMA conexão. A memória fica limitada a ``max_message`` por mensagem
    em montagem, mais o que veio no último ``feed``."""

    def __init__(self, max_message: int) -> None:
        self.max_message = max_message
        #: Mensagens cortadas no teto.
        self.truncated = 0
        self._buf = bytearray()
        self._octets: Optional[bool] = None  # a conexão usa octet-counting? None = não se sabe
        self._scan = 0  # até onde já se procurou separador
        self._pending: Optional[bytearray] = None  # começou com <PRI>, terminou em LF
        self._pending_cut = False
        self._need = 0  # octetos do quadro atual que ainda interessam
        self._excess = 0  # octetos do quadro atual acima do teto
        self._skip = 0  # octetos a descartar antes do próximo quadro
        self._drop_line = False  # descartando o resto de uma linha acima do teto

    @property
    def wait_s(self) -> Optional[float]:
        """Quanto silêncio esperar antes de ``flush``. ``None`` = nada em montagem."""
        if self._buf or self._need:
            return PARTIAL_WAIT_S
        return CONTINUATION_WAIT_S if self._pending is not None else None

    def feed(self, data: bytes) -> List[bytes]:
        self._buf += data
        out: List[bytes] = []
        while self._buf and self._step(out):
            pass
        return out

    def flush(self) -> List[bytes]:
        """Entrega o que está em montagem: silêncio na conexão ou fim dela."""
        out: List[bytes] = []
        if self._need:
            # O que faltou do quadro, se ainda vier, não é começo de mensagem.
            self._skip = self._need - len(self._buf) + self._excess
            self._need = self._excess = 0
            self._emit(out, self._buf)
        elif self._buf:
            self._line(out, bytes(self._buf), ends=True)
        self._buf.clear()
        self._scan = 0
        self._emit_pending(out)
        return out

    def _step(self, out: List[bytes]) -> bool:
        """Consome um pedaço do buffer. ``False`` = precisa de mais bytes."""
        buf = self._buf
        if self._skip:
            n = min(self._skip, len(buf))
            del buf[:n]
            self._skip -= n
            return True
        if self._need:
            if len(buf) < self._need:
                return False
            self._emit(out, buf[: self._need])
            del buf[: self._need]
            self._skip, self._need, self._excess = self._excess, 0, 0
            return True
        if not self._scan and not self._drop_line:
            blank = _BLANK_RE.match(buf) if self._pending is None else None
            if blank:
                del buf[: blank.end()]
                return True
            head = _OCTET_RE.match(buf) if self._octets is not False else None
            if head:
                self._octets = True
                self._emit_pending(out)
                size = int(head.group(1))
                del buf[: head.end()]
                self._need = min(size, self.max_message)
                self._excess = size - self._need
                self.truncated += self._excess > 0
                return True
            if self._octets is not False and _OCTET_PREFIX_RE.match(buf):
                return False
        end = _DELIM_RE.search(buf, self._scan)
        if end is None:
            if self._drop_line:
                buf.clear()
            elif len(buf) > self.max_message:
                self._line(out, bytes(buf), ends=False)
                self._drop_line = True
                buf.clear()
            self._scan = len(buf)
            return False
        line, ends = bytes(buf[: end.start()]), buf[end.start()] == 0
        del buf[: end.end()]
        self._scan = 0
        if not self._drop_line:
            self._line(out, line, ends=ends)
        elif ends:
            self._emit_pending(out)
        self._drop_line = False
        return True

    def _line(self, out: List[bytes], line: bytes, *, ends: bool) -> None:
        if _PRI_RE.match(line):
            self._octets = bool(self._octets)
            self._emit_pending(out)
            self._pending = bytearray()
        elif self._pending is None:
            self.truncated += len(line) > self.max_message
            self._emit(out, line[: self.max_message])
            return
        else:
            line = b"\n" + line
        room = self.max_message - len(self._pending)
        self._pending += line[:room]
        if len(line) > room and not self._pending_cut:
            self._pending_cut = True
            self.truncated += 1
        if ends:
            self._emit_pending(out)

    def _emit_pending(self, out: List[bytes]) -> None:
        if self._pending is not None:
            self._emit(out, self._pending)
            self._pending, self._pending_cut = None, False

    @staticmethod
    def _emit(out: List[bytes], message: bytes) -> None:
        body = bytes(message).rstrip(b"\r\n\0")
        if body.strip():
            out.append(body)
