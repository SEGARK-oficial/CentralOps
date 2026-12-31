"""Porta TCP/TLS do receptor com conexões reais: quem entra, de quem é e quando sai."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import ssl

import pytest

from backend.app.collectors.classify import compile_classifier
from backend.app.core.config import settings
from backend.app.syslog import framing, server as srv
from backend.tests._syslog_support import client_cert

A, B, STRANGER, SERVER = (client_cert(n) for n in ("cliente-a", "cliente-b", "estranho", "receptor"))
MSG = b"<13>1 2026-12-24T12:00:00Z h app - - - "


def _entry(integration, cert=None, cidr="127.0.0.1/32", transport="any", port=None):
    return srv._SourceEntry(
        network=ipaddress.ip_network(cidr), listen_port=port, transport=transport,
        match=srv.SourceMatch(source_id=integration, integration_id=integration, organization_id=integration,
                              platform="custom_json", classifier=compile_classifier({}, default_stream="s"), name="t"),
        client_cert_pem=cert.pem if cert else None, cert_sha256=cert.sha256 if cert else None,
    )


def _receiver(*entries):
    return srv.Receiver(sources=srv.SourceTable(list(entries)), registry_has=lambda p, s: True,
                        batch_max=500, flush_ms=50, max_line=4096)


def _got(receiver):
    out: dict = {}
    for rec in receiver._mem:
        out.setdefault(rec.integration_id, []).append(json.loads(rec.payload)["msg"])
    return out


async def _until(check, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


def _write(path, text):
    path.write_text(text)
    return str(path)


@pytest.fixture
def tls(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SYSLOG_TLS_CERT", _write(tmp_path / "s.pem", SERVER.pem))
    monkeypatch.setattr(settings, "SYSLOG_TLS_KEY", _write(tmp_path / "s.key", SERVER.key))
    monkeypatch.setattr(settings, "SYSLOG_TLS_CA", "")

    def _client(cert=None, server=SERVER):
        ctx = ssl.create_default_context(cadata=server.pem)
        if cert:
            ctx.load_cert_chain(_write(tmp_path / "c.pem", cert.pem), _write(tmp_path / "c.key", cert.key))
        return ctx

    return _client


def _run(receiver, scenario, *, transport="tcp", **limits):
    async def _go():
        listener = srv.StreamListener(receiver, 0, transport, **{"max_total": 50, "max_per_ip": 50, **limits})
        listener.start("127.0.0.1")
        try:
            await scenario(listener)
        finally:
            await listener.close()
        assert listener.open == {} and not listener._tasks

    asyncio.run(_go())


async def _send(listener, data, ctx=None):
    """Envia e espera o servidor encerrar a leitura (TLS 1.3 só recusa depois)."""
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.bound_port, ssl=ctx)
        writer.write(data)
        await writer.drain()
        if ctx is None or writer.can_write_eof():
            writer.write_eof()
            await reader.read()
        writer.close()
    except (OSError, ssl.SSLError):
        pass


def test_two_clients_behind_the_same_ip_are_told_apart_by_certificate(tls):
    r = _receiver(_entry(1, A, transport="tls"), _entry(2, B, transport="tls"))

    async def scenario(listener):
        for cert, text in ((B, b"de b"), (A, b"de a"), (STRANGER, b"x"), (None, b"y")):
            await _send(listener, MSG + text + b"\n", tls(cert))
        await _until(lambda: r.pending() == 2 and r.stats.get("tls_failed") == 2)

    _run(r, scenario, transport="tls")
    assert _got(r) == {1: ["de a"], 2: ["de b"]}


def test_certificate_of_one_client_does_not_affect_the_others(tls):
    """Outro endereço, sem certificado cadastrado, segue entrando sem apresentar nenhum."""
    r = _receiver(_entry(1), _entry(2, B, cidr="192.0.2.7/32", transport="tls"))

    async def scenario(listener):
        await _send(listener, MSG + b"ok\n", tls())
        await _until(lambda: r.pending() == 1)

    _run(r, scenario, transport="tls")
    assert _got(r) == {1: ["ok"]}


def test_missing_certificate_never_falls_into_another_clients_source():
    table = srv.SourceTable([_entry(1, A, transport="tls"), _entry(2, cidr="127.0.0.0/8")])
    assert table.resolve("127.0.0.1", 6514, "tls", A.sha256).integration_id == 1
    assert table.resolve("127.0.0.1", 6514, "tls") is None
    assert table.resolve("127.0.0.1", 514, "tcp").integration_id == 2  # a 1 só vale em TLS
    assert table.resolve("127.0.0.2", 6514, "tls").integration_id == 2
    assert table.resolve("::ffff:127.0.0.2", 6514, "tls").integration_id == 2


def test_old_ambiguous_sources_are_reported_and_deterministic():
    table = srv.SourceTable([_entry(2), _entry(1), _entry(3, A, transport="tls"), _entry(4, B, transport="tls")])
    assert table.ambiguous() == [(1, 2)]
    assert table.resolve("127.0.0.1", 514, "udp").integration_id == 1


def test_unknown_ip_is_closed_before_the_handshake(tls):
    r = _receiver(_entry(1, cidr="192.0.2.0/24"))

    async def scenario(listener):
        reader, _ = await asyncio.open_connection("127.0.0.1", listener.bound_port)  # não fala TLS
        with pytest.raises((ConnectionResetError, asyncio.IncompleteReadError)):
            async with asyncio.timeout(2):
                await reader.readexactly(1)
        assert listener.open == {}

    _run(r, scenario, transport="tls", handshake_s=60)
    assert r.stats == {"unknown_source": 1}


def test_connection_that_never_starts_tls_is_dropped(tls):
    r = _receiver(_entry(1))

    async def scenario(listener):
        reader, _ = await asyncio.open_connection("127.0.0.1", listener.bound_port)
        async with asyncio.timeout(3):
            assert await reader.read() == b""
        await _until(lambda: listener.open == {})

    _run(r, scenario, transport="tls", handshake_s=0.2)
    assert r.stats == {"tls_failed": 1}


@pytest.mark.parametrize("limits", [{"max_per_ip": 2}, {"max_total": 2}])
def test_connections_are_limited_and_the_slot_comes_back(limits):
    r = _receiver(_entry(1))

    async def scenario(listener):
        async def _open():
            return await asyncio.open_connection("127.0.0.1", listener.bound_port)

        kept = [await _open() for _ in range(2)]
        await _until(lambda: listener.open == {"127.0.0.1": 2})
        await _open()
        await _until(lambda: r.stats.get("connection_limit") == 1)
        kept[0][1].close()
        await _until(lambda: listener.open == {"127.0.0.1": 1})
        _, writer = await _open()
        writer.write(MSG + b"entrou\0")
        await _until(lambda: r.pending() == 1)

    _run(r, scenario, **limits)
    assert _got(r)[1][0] == "entrou"


def test_last_message_is_delivered_without_waiting_for_the_next(monkeypatch):
    monkeypatch.setattr(framing, "CONTINUATION_WAIT_S", 0.1)
    monkeypatch.setattr(framing, "PARTIAL_WAIT_S", 0.3)
    r = _receiver(_entry(1))

    async def scenario(listener):
        _, writer = await asyncio.open_connection("127.0.0.1", listener.bound_port)
        writer.write(MSG + b"linha 1\r\nlinha 2\n")
        await _until(lambda: r.pending() == 1)
        writer.write(MSG + b"sem separador")
        await _until(lambda: r.pending() == 2)
        assert listener.open == {"127.0.0.1": 1}  # silêncio não derruba a conexão

    _run(r, scenario)
    assert _got(r) == {1: ["linha 1\r\nlinha 2", "sem separador"]}


def test_removed_source_ends_the_open_connection():
    r = _receiver(_entry(1))

    async def scenario(listener):
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.bound_port)
        await _until(lambda: listener.open == {"127.0.0.1": 1})
        r.sources = srv.SourceTable([])
        writer.write(MSG + b"x\0")
        async with asyncio.timeout(3):
            assert await reader.read() == b""

    _run(r, scenario)
    assert r.pending() == 0 and r.stats == {"unknown_source": 1}


def test_shutdown_delivers_what_was_being_assembled():
    r = _receiver(_entry(1))

    async def scenario(listener):
        _, writer = await asyncio.open_connection("127.0.0.1", listener.bound_port)
        writer.write(MSG + b"ultima")
        await _until(lambda: listener.open == {"127.0.0.1": 1})
        await asyncio.sleep(0.1)

    _run(r, scenario)
    assert _got(r) == {1: ["ultima"]}


def test_renewed_server_certificate_is_used_without_restart(tls):
    r, renewed = _receiver(_entry(1)), client_cert("receptor-novo")

    async def scenario(listener):
        await _send(listener, MSG + b"antes\n", tls())
        for path, text in ((settings.SYSLOG_TLS_CERT, renewed.pem), (settings.SYSLOG_TLS_KEY, renewed.key)):
            with open(path, "w") as fh:
                fh.write(text)
            os.utime(path, (1, 1))
        await _send(listener, MSG + b"depois\n", tls(server=renewed))
        await _until(lambda: r.pending() == 2)

    _run(r, scenario, transport="tls")
    assert _got(r) == {1: ["antes", "depois"]}


def test_datagram_keeps_line_breaks_and_splits_packed_messages():
    r = _receiver(_entry(1))
    r.handle_datagram(MSG + b"um\ndois\n" + MSG + b"tres", peer_ip="127.0.0.1", port=514)
    assert _got(r) == {1: ["um\ndois", "tres"]}


def test_forged_udp_origins_do_not_pile_up_in_memory():
    r = _receiver()
    for i in range(5000):
        r.handle_line(b"<13>x", peer_ip=str(ipaddress.ip_address(3221225984 + i)), port=514, transport="udp")
    assert len(r._unknown_log_at) <= 1024


def test_shutdown_during_a_write_loses_nothing(monkeypatch):
    """O lote está em voo e o broker ainda não confirmou quando chega o SIGTERM."""
    from backend.app.collectors.dataplane import raw

    written, calls = [], []

    async def _go():
        gate, stop = asyncio.Event(), asyncio.Event()

        async def _slow(_integration, _stream, events, _ids=None):
            calls.append(1)
            await gate.wait()
            written.extend(e["msg"] for e in events)
            return len(events)

        monkeypatch.setattr(raw, "produce_raw_async", _slow)
        r = _receiver(_entry(1))
        r.handle_line(MSG + b"em voo", peer_ip="127.0.0.1", port=514, transport="udp")
        flusher = asyncio.create_task(r.run_flusher(stop))
        await _until(lambda: calls)
        r.handle_line(MSG + b"depois", peer_ip="127.0.0.1", port=514, transport="udp")
        stop.set()
        gate.set()
        await flusher
        assert r.pending() == 0

    asyncio.run(_go())
    assert written == ["em voo", "depois"]


def test_cancelled_flush_puts_everything_back(monkeypatch):
    from backend.app.collectors.dataplane import raw

    async def _stuck(*_a):
        await asyncio.Event().wait()

    monkeypatch.setattr(raw, "produce_raw_async", _stuck)
    r = _receiver(_entry(1), _entry(2, cidr="192.0.2.7/32"))
    for ip in ("127.0.0.1", "192.0.2.7"):
        r.handle_line(MSG + b"x", peer_ip=ip, port=514, transport="udp")

    async def _go():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(r.flush(), 0.05)

    asyncio.run(_go())
    assert _got(r) == {1: ["x"], 2: ["x"]}


def test_flood_of_refused_connections_does_not_stop_the_receiver():
    r = _receiver()

    async def scenario(listener):
        loop, ticks, refused = asyncio.get_running_loop(), 0, []
        original = listener._admit
        listener._admit = lambda ip: refused.append(ticks) or original(ip)
        socks = [socket.create_connection(("127.0.0.1", listener.bound_port)) for _ in range(60)]
        deadline = loop.time() + 5
        while len(refused) < 60 and loop.time() < deadline:
            ticks += 1
            await asyncio.sleep(0)
        for s in socks:
            s.close()
        assert len(refused) == 60 and len(set(refused)) > 30  # intercalado com o resto do laço

    _run(r, scenario)


@pytest.mark.parametrize("host_port,expected", [(None, 514), (5514, 514), (0, 0)])
def test_host_port_zero_turns_the_listener_off(monkeypatch, host_port, expected):
    monkeypatch.setattr(settings, "SYSLOG_UDP_PORT", 514)
    monkeypatch.setattr(settings, "SYSLOG_UDP_HOST_PORT", host_port)
    assert srv._port("UDP") == expected


def test_heartbeat_stops_when_an_internal_task_dies(monkeypatch, tmp_path):
    beat = tmp_path / "beat"

    async def _go():
        alive = asyncio.create_task(asyncio.Event().wait())
        dying = asyncio.create_task(asyncio.sleep(0.1))
        task = asyncio.create_task(srv._heartbeat([alive, dying], _receiver(), str(beat), 0.02))
        await _until(beat.exists)
        await asyncio.wait_for(task, 2)
        alive.cancel()

    asyncio.run(_go())
