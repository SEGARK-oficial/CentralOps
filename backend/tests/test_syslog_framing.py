"""Separação de mensagens syslog em fluxo: quebra de linha interna, tetos e cortes."""
from __future__ import annotations

import random

import pytest

from backend.app.syslog.framing import CONTINUATION_WAIT_S, PARTIAL_WAIT_S, Framer

KSC = b'<12>1 2026-12-24T12:00:00Z srv01 KES|12.0 - GNRL_EV_VIRUS_FOUND [event@23668 et="X"] Objeto detectado\r\nUsuario: ana.silva\r\n\r\nCaminho: C:\\tmp\\x'
NEXT = b"<14>1 2026-12-24T12:00:01Z srv01 KES|12.0 - OUTRO - ok"


def _all(data: bytes, max_message: int = 4096):
    f = Framer(max_message)
    return f.feed(data) + f.flush()


@pytest.mark.parametrize("data", [
    KSC + b"\n" + NEXT + b"\n",
    KSC + b"\r\n" + NEXT,
    KSC + b"\0" + NEXT + b"\0",
    KSC + b"\n\0" + NEXT + b"\n\0",
    b"%d %s%d %s" % (len(KSC), KSC, len(NEXT), NEXT),
    b"%d %s" % (len(KSC), KSC) + NEXT + b"\n",
])
def test_message_with_line_breaks_stays_whole(data):
    assert _all(data) == [KSC, NEXT]


def test_sender_without_pri_keeps_one_message_per_line():
    assert _all(b"linha um\nlinha dois\n12\n200 OK\n\n") == [b"linha um", b"linha dois", b"12", b"200 OK"]


def test_pri_inside_the_text_does_not_forge_a_message():
    data = b"<13>1 - h a - - - arquivo <12>1 2026-01-01T00:00:00Z falso"
    assert _all(data + b"\n") == [data]


@pytest.mark.parametrize("inner", [b"3 <malware> removidos", b"500 <14>1 - falso", b"999999999 <14>x", b"12"])
def test_text_that_looks_like_a_length_does_not_swallow_the_next_events(inner):
    first = b"<14>1 - deteccao\nObjetos:\n" + inner
    assert _all(first + b"\nfim\n" + NEXT + b"\n") == [first + b"\nfim", NEXT]


def test_result_does_not_depend_on_how_tcp_cuts_the_bytes():
    parts = [b"%d %s" % (len(KSC), KSC), KSC + b"\n", NEXT + b"\n", b"<13>" + b"z" * 900 + b"\n", b"%d %s" % (len(NEXT), NEXT),
             b"<13>fim\0", b"crua\n", b"900 <13>" + b"y" * 896]
    data = b"".join(parts)
    whole = Framer(300)
    expected = whole.feed(data) + whole.flush()
    assert len(expected) == 8 and whole.truncated == 2 and max(map(len, expected)) == 300
    rng = random.Random(7)
    for _ in range(300):
        f, out, i = Framer(300), [], 0
        while i < len(data):
            n = rng.choice((1, 2, 3, 17, 200, 1500))
            out += f.feed(data[i:i + n])
            i += n
        assert out + f.flush() == expected and f.truncated == 2


def test_wait_says_when_the_message_can_be_considered_complete():
    f = Framer(100)
    assert f.wait_s is None
    assert f.feed(b"<13>a\n") == [] and f.wait_s == CONTINUATION_WAIT_S
    assert f.flush() == [b"<13>a"] and f.wait_s is None
    f.feed(b"<13>sem fim")
    assert f.wait_s == PARTIAL_WAIT_S and f.flush() == [b"<13>sem fim"]


def test_late_rest_of_a_stalled_frame_is_not_read_as_a_message():
    f = Framer(100)
    f.feed(b"20 <13>1234567")
    assert f.flush() == [b"<13>1234567"]
    assert f.feed(b"<14>56789" + b"5 <13>z") == [b"<13>z"]  # 9 octetos são do quadro parado


def test_memory_is_bounded_without_any_separator():
    f = Framer(1000)
    out = []
    for _ in range(200):
        out += f.feed(b"<13>" + b"x" * 5000)
    assert len(f._buf) <= 1000 and f.truncated == 1
    assert [len(m) for m in out + f.flush()] == [1000]
