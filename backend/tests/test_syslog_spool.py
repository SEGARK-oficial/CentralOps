"""Receptor syslog sem perda silenciosa: teto na entrada, spool em disco,
contrapressão, id por recepção e métricas de descarte."""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from backend.app.collectors import metrics
from backend.app.collectors.classify import compile_classifier
from backend.app.collectors.dataplane import raw
from backend.app.core.config import settings
from backend.app.syslog import server as srv
from backend.app.syslog.spool import Record, Spool, adopt_orphans

PEER = "192.0.2.10"


def _receiver(spool=None, **kw):
    entry = srv._SourceEntry(
        network=ipaddress.ip_network("192.0.2.0/24"), listen_port=None, transport="any",
        match=srv.SourceMatch(source_id=5, integration_id=7, organization_id=1, platform="custom_json",
                              classifier=compile_classifier({}, default_stream="s"), name="t"),
    )
    return srv.Receiver(sources=srv.SourceTable([entry]), registry_has=lambda p, s: True,
                        batch_max=kw.pop("batch_max", 500), flush_ms=10, max_line=4096, spool=spool, **kw)


def _send(receiver, text, transport="udp"):
    return receiver.handle_line(f"<13>1 - h app - - - {text}".encode(), peer_ip=PEER, port=514, transport=transport)


class Broker:
    """Dublê do raw: ``down`` controla o ack."""

    def __init__(self):
        self.down = False
        self.msgs: list = []
        self.ids: list = []
        self.attempted: list = []

    async def __call__(self, integration_id, stream, events, ids=None, historical=False):
        self.attempted.append(list(ids))
        if self.down:
            raise ConnectionError("broker fora")
        self.msgs += [e["msg"] for e in events]
        self.ids += ids
        return len(events)


@pytest.fixture
def broker(monkeypatch):
    fake = Broker()
    monkeypatch.setattr(raw, "produce_raw_async", fake)
    return fake


def _rec(seq, payload=b'{"msg":"x"}'):
    return Record(seq, f"b-{seq}", 7, "s", "custom_json", payload)


# ── teto na entrada ────────────────────────────────────────────────────────

@pytest.mark.parametrize("caps", [{"queue_max_events": 3}, {"queue_max_bytes": 1200}])
def test_teto_vale_na_entrada_e_udp_descartado_e_contado(caps):
    r = _receiver(**caps)
    outcomes = [_send(r, f"m{i}") for i in range(20)]
    assert 0 < r.pending() < 20
    assert outcomes.count("dropped") == 20 - r.pending() == r.stats["dropped_queue_full"]
    assert r._mem_bytes <= r.queue_max_bytes


def test_tcp_nao_descarta_e_segura_a_leitura_ate_abrir_lugar(broker):
    r = _receiver(queue_max_events=2)

    async def _go():
        reader = asyncio.StreamReader()
        reader.feed_data(b"".join(b"<13>1 - h app - - - t%d\n" % i for i in range(9)))
        reader.feed_eof()

        class _Writer:
            def get_extra_info(self, name):
                return (PEER, 40000) if name == "peername" else None

            def close(self):
                pass

        task = asyncio.create_task(srv._serve_stream(reader, _Writer(), receiver=r, port=514, transport="tcp"))
        await asyncio.sleep(0.2)
        assert not task.done() and r.pending() == 2  # parou de entregar: contrapressão
        stop = asyncio.Event()
        flusher = asyncio.create_task(r.run_flusher(stop))
        await asyncio.wait_for(task, 5)
        stop.set()
        await flusher

    asyncio.run(_go())
    assert broker.msgs == [f"t{i}" for i in range(9)]
    assert not any(k.startswith("dropped") for k in r.stats)


# ── id por recepção ────────────────────────────────────────────────────────

def test_linhas_identicas_nao_colapsam_e_o_id_sobrevive_a_retentativa(broker):
    r = _receiver()
    for _ in range(5):
        _send(r, "igual")
    broker.down = True
    assert asyncio.run(r.flush()) == 0
    broker.down = False
    assert asyncio.run(r.flush()) == 5
    assert len(set(broker.ids)) == 5
    assert broker.attempted[0] == broker.attempted[1] == broker.ids


# ── spool ──────────────────────────────────────────────────────────────────

def test_broker_fora_vai_para_o_disco_e_sai_na_ordem(broker, tmp_path):
    r = _receiver(Spool(tmp_path, 1 << 20))
    broker.down = True
    _send(r, "0")
    _send(r, "1")
    assert asyncio.run(r.flush()) == 0
    assert r.pending() == 0 and r.spool.records == 2 and list(tmp_path.glob("*.seg"))
    _send(r, "2")  # broker sabidamente fora: direto para o disco
    assert r.pending() == 0 and r.spool.records == 3
    broker.down = False
    assert asyncio.run(r.flush()) == 3
    assert broker.msgs == ["0", "1", "2"] and broker.ids == sorted(broker.ids)
    assert r.spool.records == r.spool.bytes == 0 and not list(tmp_path.glob("*.seg"))


def test_memoria_cheia_transborda_para_o_disco_sem_perder_a_ordem(broker, tmp_path):
    r = _receiver(Spool(tmp_path, 1 << 20), queue_max_events=2)
    for i in range(10):
        assert _send(r, str(i)) == "accepted"
    assert r.pending() == 2 and r.spool.records == 8
    assert asyncio.run(r.flush()) == 10
    assert broker.msgs == [str(i) for i in range(10)]


def test_segmento_so_e_apagado_depois_do_ack(tmp_path):
    spool = Spool(tmp_path, 1 << 20)
    for i in range(3):
        spool.append(_rec(i))
    assert [r.seq for r in spool.peek(10)] == [0, 1, 2]
    spool.ack(2)
    assert list(tmp_path.glob("*.seg")) and [r.seq for r in spool.peek(10)] == [2]
    spool.ack(1)
    assert not list(tmp_path.glob("*.seg"))


def test_falha_num_stream_confirma_so_o_prefixo_entregue(monkeypatch, tmp_path):
    spool = Spool(tmp_path, 1 << 20)
    for i, stream in enumerate(["a", "b", "a"]):
        spool.append(Record(i, f"b-{i}", 7, stream, "custom_json", b'{"msg":"x"}'))

    async def _produce(_iid, stream, events, ids=None):
        if stream == "b":
            raise ConnectionError("só este falha")
        return len(events)

    monkeypatch.setattr(raw, "produce_raw_async", _produce)
    r = _receiver(spool)
    assert asyncio.run(r.flush()) == 0
    assert [x.seq for x in spool.peek(10)] == [1, 2]


def test_recupera_apos_kill_9_e_descarta_o_registro_cortado(tmp_path):
    code = textwrap.dedent(f"""
        import os, signal
        from pathlib import Path
        from backend.app.syslog.spool import Record, Spool
        spool = Spool(Path({str(tmp_path)!r}), 1 << 20)
        for i in range(3):
            spool.append(Record(i, f"b-{{i}}", 7, "s", "custom_json", b'{{}}'))
        os.kill(os.getpid(), signal.SIGKILL)
    """)
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[2])
    assert done.returncode == -signal.SIGKILL
    segment = next(tmp_path.glob("*.seg"))
    whole = segment.stat().st_size
    with open(segment, "ab") as fh:
        fh.write(b"\x00\x00\x01\x00meio registro")
    spool = Spool(tmp_path, 1 << 20)
    assert spool.records == 3 and spool.bytes == whole == segment.stat().st_size and spool.corrupt == 1
    assert [r.seq for r in spool.peek(10)] == [0, 1, 2]


def test_disco_cheio_udp_descarta_contando_e_tcp_para(tmp_path):
    r = _receiver(Spool(tmp_path, 2000), queue_max_events=1)
    for i in range(30):
        _send(r, str(i))
    stored = r.pending() + r.spool.records
    assert r.spool.bytes <= 2000 and r.stats["dropped_spool_full"] == 30 - stored
    assert r.full()
    assert _send(r, "tcp", transport="tcp") == "accepted"  # já lido do socket: não se perde


def test_sem_permissao_de_escrita_degrada_para_memoria(monkeypatch, tmp_path, caplog):
    blocker = tmp_path / "arquivo"
    blocker.write_text("")
    monkeypatch.setattr(settings, "SYSLOG_SPOOL_DIR", str(blocker / "spool"))
    with caplog.at_level(logging.WARNING):
        assert srv.open_spool(0, 1) is None
    assert "SÓ EM MEMÓRIA" in caplog.text


def test_diretorio_de_spool_tem_um_dono_so(tmp_path):
    first = Spool(tmp_path, 1 << 20)
    with pytest.raises(OSError):
        Spool(tmp_path, 1 << 20)
    first.close()
    Spool(tmp_path, 1 << 20).close()


def test_menos_processos_o_primeiro_herda_o_spool_dos_outros(tmp_path):
    for index in range(3):
        spool = Spool(tmp_path / f"w{index}", 1 << 20)
        spool.append(_rec(index))
        spool.close()
    adopt_orphans(tmp_path, 1)
    assert Spool(tmp_path / "w0", 1 << 20).records == 3


def test_encerramento_com_broker_fora_deixa_tudo_no_disco(broker, tmp_path):
    r = _receiver(Spool(tmp_path, 1 << 20))
    broker.down = True
    _send(r, "a")
    asyncio.run(r.drain())
    r.spool.close()
    assert r.pending() == 0 and Spool(tmp_path, 1 << 20).records == 1


def test_encerramento_que_estoura_o_prazo_deixa_o_resto_no_disco(broker, tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "_DRAIN_S", 0.0)
    r = _receiver(Spool(tmp_path, 1 << 20))
    _send(r, "a")
    asyncio.run(r.drain())
    assert broker.attempted == [] and r.pending() == 0 and r.spool.records == 1


def test_encerramento_sem_disco_e_sem_broker_conta_a_perda(broker):
    r = _receiver()
    broker.down = True
    _send(r, "a")
    asyncio.run(r.drain())
    assert r.stats["dropped_shutdown"] == 1


def test_evento_grande_demais_nao_trava_a_fila(monkeypatch):
    written = []

    async def _produce(_iid, _stream, events, ids=None):
        if any(e["msg"] == "gordo" for e in events):
            raise raw.OversizedRawEventError("grande")
        written.extend(e["msg"] for e in events)
        return len(events)

    monkeypatch.setattr(raw, "produce_raw_async", _produce)
    r = _receiver()
    for text in ("a", "gordo", "b"):
        _send(r, text)
    assert asyncio.run(r.flush()) == 2
    assert written == ["a", "b"] and r.pending() == 0 and r.stats["dropped_oversized"] == 1


# ── kernel, buffer e métricas ──────────────────────────────────────────────

def test_descarte_do_kernel_sai_de_proc_pelo_inode(tmp_path):
    proc = tmp_path / "udp"
    proc.write_text(
        "  sl  local_address rem_address st tx_queue rx_queue tr tm->when retrnsmt uid timeout inode ref pointer drops\n"
        "  1: 00000000:0202 00000000:0000 07 00000000:00000000 00:00000000 00000000 10001 0 4242 2 0000000000000000 17\n"
    )
    assert srv.kernel_udp_drops(4242, (str(proc),)) == 17
    assert srv.kernel_udp_drops(1, (str(proc), str(tmp_path / "nao-existe"))) == 0


def test_buffer_udp_abaixo_do_pedido_vira_aviso(caplog):
    with caplog.at_level(logging.INFO):
        srv.udp_socket("127.0.0.1", 0, 1 << 30).close()
    assert "efetivo" in caplog.text and "net.core.rmem_max" in caplog.text


def test_metricas_de_fila_perda_e_fonte(monkeypatch, tmp_path):
    seen: dict = {}

    class _Fake:
        def __init__(self, name):
            self.name = name

        def labels(self, **attrs):
            key = (self.name, *attrs.values())

            class _Bound:
                def inc(_self, n=1):
                    seen[key] = seen.get(key, 0) + n

                def set(_self, value):
                    seen[key] = value

            return _Bound()

        def set(self, value):
            seen[(self.name,)] = value

    for name in ("SYSLOG_DROPPED", "SYSLOG_SOURCE_EVENTS", "SYSLOG_QUEUE_EVENTS", "SYSLOG_QUEUE_BYTES",
                 "SYSLOG_SPOOL_USED_RATIO", "SYSLOG_HEARTBEAT"):
        monkeypatch.setattr(metrics, name, _Fake(name))
    r = _receiver(Spool(tmp_path, 2000), queue_max_events=1)
    for i in range(30):
        _send(r, str(i))
    r.udp_inode = 1
    totals = iter([7, 10])
    monkeypatch.setattr(srv, "kernel_udp_drops", lambda inode: next(totals))
    r.publish_gauges()
    r.publish_gauges()  # contador do kernel é acumulado: só o delta
    assert seen[("SYSLOG_DROPPED", "kernel")] == 10
    assert seen[("SYSLOG_DROPPED", "spool_full")] == r.stats["dropped_spool_full"]
    assert seen[("SYSLOG_SOURCE_EVENTS", 5)] == r.stats["accepted"]
    assert seen[("SYSLOG_QUEUE_EVENTS", "memory")] == 1
    assert seen[("SYSLOG_QUEUE_EVENTS", "spool")] == r.spool.records > 0
    assert seen[("SYSLOG_QUEUE_BYTES", "spool")] == r.spool.bytes
    assert seen[("SYSLOG_SPOOL_USED_RATIO",)] == r.spool.bytes / 2000
    assert seen[("SYSLOG_HEARTBEAT",)] > 0


# ── vários processos ───────────────────────────────────────────────────────

def test_dois_sockets_reuseport_dividem_a_porta():
    first = srv.udp_socket("127.0.0.1", 0, 0, reuse_port=True)
    second = srv.udp_socket("127.0.0.1", first.getsockname()[1], 0, reuse_port=True)
    first.close()
    second.close()


def test_um_processo_morto_derruba_o_conjunto(monkeypatch, tmp_path):
    terminated = []

    class _Process:
        def __init__(self, target, args):
            self.index = args[0]

        def start(self):
            pass

        def is_alive(self):
            return self.index == 0

        def terminate(self):
            terminated.append(self.index)

        def join(self, timeout):
            pass

        def kill(self):
            pass

    class _Ctx:
        Process = _Process

    monkeypatch.setattr(srv.multiprocessing, "get_context", lambda kind: _Ctx)
    monkeypatch.setattr(srv.signal, "signal", lambda *a: None)
    monkeypatch.setattr(srv, "_HEARTBEAT_FILE", str(tmp_path / "beat"))
    with pytest.raises(SystemExit):
        srv._supervise(2)
    assert terminated == [0]
