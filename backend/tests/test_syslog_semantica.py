"""Syslog direto do equipamento vira evento útil, com a hora certa.

FortiGate em ``chave=valor`` cru pelo receptor nativo, o mesmo log já parseado
por um coletor de borda, fuso por fonte e os cabeçalhos Cisco ASA/IOS.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from backend.app.collectors import classify
from backend.app.collectors.normalize.defaults import load_default_rules
from backend.app.collectors.normalize.drift import compute_unknown_paths
from backend.app.collectors.normalize.engine import apply_compiled, compile_rules
from backend.app.collectors.normalize.exceptions import MappingError
from backend.app.collectors.normalize.preprocess import fortios_time, kv_parse
from backend.app.collectors.normalize.registry import OperatorError, OperatorSizeError
from backend.app.syslog.parser import parse_syslog_line

NOW = datetime(2026, 12, 31, 18, 0, 0, tzinfo=timezone.utc)
TZ = "America/Sao_Paulo"  # UTC-3, sem horário de verão em 2026

BODY = (
    'date=2026-12-31 time=11:22:33 devname="FGT EDGE" devid="FG100FTK00000000" logid="0000000013" '
    'type="traffic" subtype="forward" level="notice" srcip=192.0.2.5 srcport=51514 srcintf="lan" '
    'dstip=203.0.113.9 dstport=443 dstintf="wan1" proto=6 action="deny" service="HTTPS" sentbyte=10 '
    'rcvdbyte=20 msg="bloqueado pela regra \\"saida\\""'
)
EVENT_MS = int(datetime(2026, 12, 31, 14, 22, 33, tzinfo=timezone.utc).timestamp() * 1000)
EPOCH_NS = f"{EVENT_MS}000000"

_RULES = compile_rules(load_default_rules("fortinet_fortigate", "fortinet_fortigate.traffic"))


def _apply(raw):
    return apply_compiled(_RULES, raw)


def _norm(raw):
    return _apply(raw).output["normalized"]


def _syslog(body, **kw):
    ev = parse_syslog_line(f"<189>{body}", now=NOW, **kw)
    ev["_ingest"] = {"id": "x", "received_at": "2026-12-31T18:00:00Z"}
    return ev


def _edge(**fields):
    """O que um coletor de borda entrega: os pares já no topo."""
    return {**kv_parse(BODY), "timestamp": "2026-12-31T17:59:00Z", **fields}


# ── kv_parse ───────────────────────────────────────────────────────────────

def test_kv_aspas_espacos_e_escapes():
    out = kv_parse(r'a=1 b="com espaço = e sinal" c="diz \"oi\" \\ fim" d="C:\temp" e= f="" solto g=x=y')
    assert out == {
        "a": "1", "b": "com espaço = e sinal", "c": 'diz "oi" \\ fim', "d": r"C:\temp",
        "e": "", "f": "", "g": "x=y",
    }


@pytest.mark.parametrize("text,value", [('a="sem fim k=2', "sem fim k=2"), ('a="barra no fim\\', "barra no fim")])
def test_kv_aspas_sem_fechamento_vao_ate_o_fim(text, value):
    assert kv_parse(text) == {"a": value}


def test_kv_chave_repetida_vale_a_primeira_e_prefixo_underscore_cai():
    out = kv_parse("srcip=192.0.2.1 _ingest=x _centralops=y _syslog=z srcip=203.0.113.1")
    assert out == {"srcip": "192.0.2.1"}


def test_kv_tipos():
    assert kv_parse(None) is None
    obj = {"srcip": "192.0.2.1"}
    assert kv_parse(obj) is obj
    assert kv_parse(5, tolerant=True) is None
    with pytest.raises(OperatorError):
        kv_parse(5)


@pytest.mark.parametrize("text", ["k=" + "a" * 1_048_576, " ".join(f"k{i}=1" for i in range(513))])
def test_kv_tetos_valem_mesmo_tolerante(text):
    with pytest.raises(OperatorSizeError):
        kv_parse(text, tolerant=True)
    with pytest.raises(MappingError):
        _apply(_syslog(text))


@pytest.mark.parametrize("text", ["a" * 500_000, "a=" * 500, 'a="' + "\\" * 500_000, '="' * 200_000])
def test_kv_entrada_hostil_termina_rapido(text):
    start = time.perf_counter()
    try:
        kv_parse(text)
    except OperatorSizeError:
        pass
    assert time.perf_counter() - start < 2.0


# ── FortiGate: as duas entradas ────────────────────────────────────────────

@pytest.mark.parametrize("raw", [_syslog(BODY, tz=TZ), _edge(tz="-0300")], ids=["syslog_cru", "json_da_borda"])
def test_fortigate_normaliza_das_duas_entradas(raw):
    n = _norm(raw)
    assert n["src_endpoint"] == {"ip": "192.0.2.5", "port": 51514, "interface_name": "lan"}
    assert n["dst_endpoint"] == {"ip": "203.0.113.9", "port": 443, "interface_name": "wan1"}
    assert (n["action"], n["status"], n["severity"]) == ("deny", "deny", "notice")
    assert n["message"] == 'bloqueado pela regra "saida"'
    assert n["connection_info"]["protocol_num"] == 6
    assert n["traffic"] == {"bytes_out": 10, "bytes_in": 20}
    assert (n["app_name"], n["metadata"]["event_code"], n["cloud"]["region"]) == ("HTTPS", "forward", "FGT EDGE")
    assert [o["value"] for o in n["observables"]] == ["192.0.2.5", "203.0.113.9"]
    assert n["time"] == EVENT_MS


def test_fortigate_nao_numerico_nao_quarentena():
    assert _norm(_edge(srcport="abc"))["src_endpoint"]["port"] is None


def test_drift_nao_acusa_campo_consumido_da_entrada_ja_parseada():
    raw = _edge(campo_novo="x")
    unknown = {p for p, _ in compute_unknown_paths(raw, _apply(raw).consumed_paths)}
    assert "campo_novo" in unknown
    assert not unknown & {"srcip", "dstip", "action", "level", "msg", "srcport"}


@pytest.mark.parametrize("extra,expected", [
    (f"eventtime={EPOCH_NS}", EVENT_MS),                       # ns
    (f"eventtime={EVENT_MS // 1000}", EVENT_MS),               # s (firmware antigo)
    (f"eventtime={EVENT_MS}", EVENT_MS),                       # ms
    (f"eventtime={EVENT_MS}000", EVENT_MS),                    # us
])
def test_eventtime_vence_tudo(extra, expected):
    body = f'{extra} date=2020-01-01 time=00:00:00 tz="+0000" srcip=192.0.2.5'
    assert _norm(_syslog(body))["time"] == expected
    assert _norm(_edge(eventtime=extra.split("=")[1]))["time"] == expected


@pytest.mark.parametrize("tz", ["-0300", "-03:00"])
def test_date_time_tz_vencem_o_cabecalho(tz):
    raw = parse_syslog_line(f'<189>Jan  1 00:00:00 fgt date=2026-12-31 time=11:22:33 tz="{tz}"', now=NOW)
    assert _norm(raw)["time"] == EVENT_MS


def test_sem_tz_vale_o_fuso_da_fonte():
    body = "date=2026-12-31 time=11:22:33"
    assert _norm(_syslog(body, tz=TZ))["time"] == EVENT_MS
    assert _norm(_syslog(body))["time"] == EVENT_MS - 3 * 3600 * 1000  # nulo = UTC
    header = parse_syslog_line(f"<189>Dec 31 11:22:33 fgt {body}", now=NOW, tz=TZ)
    assert _norm(header)["time"] == EVENT_MS


def test_json_sem_tz_mantem_o_horario_calculado_pela_borda():
    assert _norm(_edge())["time"] == int(datetime(2026, 12, 31, 17, 59, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.parametrize("fields", [
    {"eventtime": "abc"}, {"eventtime": "0"}, {"eventtime": "9" * 40},
    {"date": "2026-13-40", "time": "99:99:99"}, {"date": "2026-12-31"}, {},
])
def test_relogio_ilegivel_cai_no_cabecalho(fields):
    assert fortios_time({"timestamp": "2026-12-31T00:00:00Z", **fields}) is None


def test_fortigate_recebe_o_stream_pelo_detector_de_fabrica():
    clf = classify.compile_classifier({"rules": [{"when": "@fortigate", "stream": "traffic"}]}, default_stream="outro")
    for line in (f"<189>{BODY}", f"<189>Dec 31 11:22:33 fgt {BODY}"):
        assert clf.classify(parse_syslog_line(line, now=NOW)) == "traffic"


# ── fuso por fonte ─────────────────────────────────────────────────────────

def test_rfc3164_usa_o_fuso_da_fonte_e_nulo_e_utc():
    line = "<34>Dec 31 11:22:33 fw app: x"
    assert parse_syslog_line(line, now=NOW, tz=TZ)["timestamp"] == "2026-12-31T14:22:33.000Z"
    assert parse_syslog_line(line, now=NOW)["timestamp"] == "2026-12-31T11:22:33.000Z"
    assert "source_tz" not in parse_syslog_line(line, now=NOW)


def test_timestamp_com_fuso_ignora_o_da_fonte():
    e = parse_syslog_line("<13>1 2026-12-31T11:22:33+01:00 h a - - - m", tz=TZ)
    assert e["timestamp"] == "2026-12-31T10:22:33.000Z"
    e = parse_syslog_line("<13>1 2026-12-31T11:22:33 h a - - - m", tz=TZ)
    assert e["timestamp"] == "2026-12-31T14:22:33.000Z"


@pytest.mark.parametrize("line,now,expected", [
    # 31/12 23h local (01/01 02h UTC): sem olhar o fuso o ano sairia errado.
    ("Dec 31 23:00:00", datetime(2027, 1, 1, 2, 30, tzinfo=timezone.utc), "2027-01-01T02:00:00.000Z"),
    # relógio do equipamento já virou o ano, o receptor ainda não.
    ("Jan  1 00:00:05", datetime(2027, 1, 1, 2, 59, 59, tzinfo=timezone.utc), "2027-01-01T03:00:05.000Z"),
    ("Dec 30 10:00:00", datetime(2027, 1, 2, tzinfo=timezone.utc), "2026-12-30T13:00:00.000Z"),
    ("Feb 29 10:00:00", datetime(2028, 3, 1, tzinfo=timezone.utc), "2028-02-29T13:00:00.000Z"),
])
def test_virada_de_ano_no_fuso_da_fonte(line, now, expected):
    assert parse_syslog_line(f"<34>{line} fw app: x", now=now, tz=TZ)["timestamp"] == expected


@pytest.mark.parametrize("stamp,expected", [
    ("Nov  1 01:30:00", "2026-11-01T05:30:00.000Z"),  # hora repetida: a primeira
    ("Mar  8 02:30:00", "2026-03-08T07:30:00.000Z"),  # hora que não existe
])
def test_horario_de_verao_nao_levanta(stamp, expected):
    now = datetime(2026, 11, 2, tzinfo=timezone.utc)
    assert parse_syslog_line(f"<34>{stamp} fw a: x", now=now, tz="America/New_York")["timestamp"] == expected


def test_fuso_desconhecido_cai_em_utc_sem_perder_a_linha():
    e = parse_syslog_line("<34>Dec 31 11:22:33 fw a: x", now=NOW, tz="Nao/Existe")
    assert e["timestamp"] == "2026-12-31T11:22:33.000Z"


# ── Cisco ASA e IOS ────────────────────────────────────────────────────────

@pytest.mark.parametrize("line,host,ts,inferred", [
    ("<166>Dec 31 2026 11:22:33 asa-01 : %ASA-6-302013: Built", "asa-01", "2026-12-31T14:22:33.000Z", False),
    ("<166>Dec 31 2026 11:22:33 ASA : %ASA-6-302013: Built", "ASA", "2026-12-31T14:22:33.000Z", False),
    ("<166>Dec 31 2026 11:22:33: %ASA-6-302013: Built", None, "2026-12-31T14:22:33.000Z", False),
    ("<166>Dec 31 2026 11:22:33 192.0.2.1 : %FTD-6-302013: Built", "192.0.2.1", "2026-12-31T14:22:33.000Z", False),
    ("<189>4512: *Dec 31 11:22:33.123: %SYS-5-CONFIG_I: Configured", None, "2026-12-31T14:22:33.123Z", True),
    ("<189>4512: .Dec 31 11:22:33: %SYS-5-CONFIG_I: Configured", None, "2026-12-31T14:22:33.000Z", True),
    ("<189>4512: rt-01: *Dec 31 11:22:33.123: %SYS-5-CONFIG_I: Configured", "rt-01", "2026-12-31T14:22:33.123Z", True),
    ("<189>Dec 31 2026 11:22:33.123 UTC: %LINEPROTO-5-UPDOWN: Line", None, "2026-12-31T11:22:33.123Z", False),
    ("<189>Dec 31 11:22:33 UTC: %SYS-5-CONFIG_I: Configured", None, "2026-12-31T11:22:33.000Z", True),
])
def test_cabecalhos_cisco(line, host, ts, inferred):
    e = parse_syslog_line(line, now=NOW, tz=TZ)
    assert (e["format"], e["host"], e["timestamp"], e["ts_inferred"]) == ("rfc3164", host, ts, inferred)
    assert e["msg"].startswith("%") and e["facility"] is not None
