"""Parser syslog → JSON. Puro, sem I/O, nunca levanta em linha ruim.

Cobre o que chega de verdade em porta 514: RFC5424 (com structured-data),
RFC3164 (BSD, sem ano), CEF e LEEF embutidos na mensagem, e o framing
octet-count do TCP. Linha que não casa NENHUM formato NÃO é descartada —
vira ``format="unknown"`` com ``msg`` e ``raw`` intactos, porque o operador
precisa VER o que chegou para escrever o mapping; descartar aqui seria o
"tabela vazia silenciosa" do syslog.

Saída (estável, é o que o mapping ``custom_json.<stream>`` enxerga)::

    {
      "format": "rfc5424" | "rfc3164" | "unknown",   # ASA/IOS entram como rfc3164
      "pri": 134, "facility": 16, "facility_name": "local0",
      "severity": 6, "severity_name": "informational",
      "version": 1,                      # 0 no RFC3164
      "timestamp": "2026-09-06T01:02:03.000Z" | None,
      "ts_inferred": False,              # True quando o ano foi assumido (3164)
      "host": "fw01", "app": "sshd", "procid": "1234", "msgid": "ID47",
      "sd": {"exampleSDID@32473": {"iut": "3", "eventSource": "App"}},
      "msg": "texto livre",
      "cef": {...} | "leef": {...}       # quando o msg carrega um deles
      "raw": "<134>1 ...",              # a linha como chegou (sem framing)
      "source_tz": "America/Sao_Paulo"  # só quando a fonte declara fuso
    }
"""

from __future__ import annotations

import re
from datetime import datetime, timezone, tzinfo
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

FACILITY_NAMES = (
    "kern", "user", "mail", "daemon", "auth", "syslog", "lpr", "news", "uucp", "cron",
    "authpriv", "ftp", "ntp", "audit", "alert", "clock", "local0", "local1", "local2",
    "local3", "local4", "local5", "local6", "local7",
)
SEVERITY_NAMES = ("emergency", "alert", "critical", "error", "warning", "notice", "informational", "debug")

_PRI_RE = re.compile(r"^<(\d{1,3})>")
_RFC5424_RE = re.compile(
    r"^<(?P<pri>\d{1,3})>(?P<version>\d{1,2})\s+"
    r"(?P<ts>\S+)\s+(?P<host>\S+)\s+(?P<app>\S+)\s+(?P<procid>\S+)\s+(?P<msgid>\S+)\s+"
    r"(?P<rest>.*)$",
    re.S,
)
_RFC3164_RE = re.compile(
    r"^(?:<(?P<pri>\d{1,3})>)?"
    r"(?P<ts>[A-Z][a-z]{2}\s{1,2}\d{1,2}\s\d{2}:\d{2}:\d{2})\s+"
    r"(?P<host>\S+)\s+"
    r"(?P<rest>.*)$",
    re.S,
)
# Cisco ASA (ano no timestamp, ``host :``) e IOS (número de sequência, ``*``/``.``
# antes da data, milissegundos). Só vale com a etiqueta ``%FAC-n-NOME``.
_CISCO_RE = re.compile(
    r"^(?:<(?P<pri>\d{1,3})>)?"
    r"(?:\d{1,12}:\s+)?"
    r"(?:(?P<origin>(?![A-Z][a-z]{2}\s)[^\s:*%]{1,255}):\s+)?"
    r"[*.]?"
    r"(?P<ts>[A-Z][a-z]{2}\s{1,2}\d{1,2}(?:\s\d{4})?\s\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)"
    r"(?:\s(?P<zone>[A-Z]{2,5})(?=:))?"
    r"(?::\s*|\s+)"
    r"(?:(?P<host>[^\s:%]{1,255})\s*:?\s*|:\s*)?"
    r"(?P<rest>%[A-Z0-9_]+(?:-[A-Z0-9_]+)*-\d-[A-Z0-9_]+.*)$",
    re.S,
)
_TAG_RE = re.compile(r"^(?P<app>[A-Za-z0-9_./-]+)(?:\[(?P<pid>[^\]]+)\])?:\s?(?P<msg>.*)$", re.S)
_OCTET_RE = re.compile(r"^(\d{1,7})\s")
_MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}


def strip_octet_count(line: bytes) -> Tuple[bytes, Optional[int]]:
    """Framing ``<len> <msg>`` (RFC6587). Devolve (mensagem, len declarado)."""
    m = _OCTET_RE.match(line.decode("ascii", "replace")[:9])
    if not m:
        return line, None
    n = int(m.group(1))
    body = line[m.end():]
    return body[:n] if len(body) >= n else body, n


def _pri_fields(pri: Optional[int]) -> Dict[str, Any]:
    if pri is None or pri < 0 or pri > 191:
        return {"pri": None, "facility": None, "facility_name": None, "severity": None, "severity_name": None}
    fac, sev = divmod(pri, 8)
    return {
        "pri": pri, "facility": fac,
        "facility_name": FACILITY_NAMES[fac] if fac < len(FACILITY_NAMES) else str(fac),
        "severity": sev, "severity_name": SEVERITY_NAMES[sev],
    }


def _zone(name: Optional[str]) -> tzinfo:
    """Fuso IANA da fonte; vazio ou desconhecido = UTC. A API já valida na escrita:
    aqui o nome ruim não pode derrubar a linha."""
    if name:
        try:
            return ZoneInfo(name)
        except (KeyError, ValueError, OSError):
            pass
    return timezone.utc


def local_to_utc(dt: datetime, tz_name: Optional[str]) -> datetime:
    """Horário sem fuso → UTC, no fuso da fonte. Nunca levanta na virada do horário
    de verão: hora repetida vale a primeira, hora pulada usa o offset anterior."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_zone(tz_name))
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime, tz_name: Optional[str] = None) -> str:
    return local_to_utc(dt, tz_name).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_5424_ts(ts: str, tz_name: Optional[str] = None) -> Optional[str]:
    if ts == "-":
        return None
    try:
        return _iso(datetime.fromisoformat(ts.replace("Z", "+00:00")), tz_name)
    except (ValueError, OverflowError):
        return None


def _parse_3164_ts(ts: str, *, now: Optional[datetime] = None, tz_name: Optional[str] = None) -> Optional[str]:
    """``Sep  6 01:02:03`` (BSD) ou ``Sep  6 2026 01:02:03.123`` (Cisco), sem fuso:
    vale o fuso da fonte. Sem ano, fica o mais recente que não esteja no futuro
    (virada de ano, nos dois sentidos)."""
    try:
        mon, day, *year, hms = ts.split()
        hms, _, frac = hms.partition(".")
        h, mi, s = (int(x) for x in hms.split(":"))
        month, day_n, micro = _MONTHS[mon], int(day), int(frac.ljust(6, "0")) if frac else 0
        now = now or datetime.now(timezone.utc)
        local_year = now.astimezone(_zone(tz_name)).year
    except (ValueError, KeyError):
        return None
    for y in [int(year[0])] if year else [local_year + 1, local_year, local_year - 1]:
        try:
            dt = local_to_utc(datetime(y, month, day_n, h, mi, s, micro), tz_name)
        except (ValueError, OverflowError):  # 29/02 fora de ano bissexto
            continue
        if year or (dt - now).days <= 1:
            return _iso(dt)
    return None


def parse_structured_data(rest: str) -> Tuple[Dict[str, Dict[str, str]], str]:
    """``[id k="v" k2="v2"][id2 ...] msg`` → (sd, msg). Honra os escapes do RFC
    (``\\"``, ``\\]``, ``\\\\``). ``-`` = sem SD."""
    if rest.startswith("-"):
        return {}, rest[1:].lstrip()
    sd: Dict[str, Dict[str, str]] = {}
    i = 0
    n = len(rest)
    while i < n and rest[i] == "[":
        j = i + 1
        # id
        k = j
        while k < n and rest[k] not in " ]":
            k += 1
        sd_id = rest[j:k]
        params: Dict[str, str] = {}
        i = k
        while i < n and rest[i] != "]":
            while i < n and rest[i] == " ":
                i += 1
            if i < n and rest[i] == "]":
                break
            eq = rest.find("=", i)
            if eq < 0:
                return sd, rest[i:]
            name = rest[i:eq]
            if eq + 1 >= n or rest[eq + 1] != '"':
                return sd, rest[i:]
            v = []
            p = eq + 2
            while p < n:
                ch = rest[p]
                if ch == "\\" and p + 1 < n and rest[p + 1] in '"]\\':
                    v.append(rest[p + 1]); p += 2; continue
                if ch == '"':
                    break
                v.append(ch); p += 1
            params[name] = "".join(v)
            i = p + 1
        sd[sd_id] = params
        i += 1  # ']'
    return sd, rest[i:].lstrip()


def _split_ext(ext: str, delim: str = " ") -> Dict[str, str]:
    """``k=v k2=v2`` do CEF/LEEF, tolerando espaços no valor: um novo par começa
    onde aparece ``<space>token=``."""
    out: Dict[str, str] = {}
    if not ext:
        return out
    if delim != " ":
        for part in ext.split(delim):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v
        return out
    pairs = re.split(r"\s+(?=[A-Za-z0-9_.]+=)", ext.strip())
    for part in pairs:
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v.replace("\\=", "=").replace("\\\\", "\\")
    return out


def _cef_split(header: str, n: int) -> list:
    """Divide por ``|`` honrando ``\\|``; para após ``n`` campos (o resto é ext)."""
    fields, cur, i = [], [], 0
    while i < len(header) and len(fields) < n:
        ch = header[i]
        if ch == "\\" and i + 1 < len(header):
            cur.append(header[i + 1]); i += 2; continue
        if ch == "|":
            fields.append("".join(cur)); cur = []; i += 1; continue
        cur.append(ch); i += 1
    return fields + [header[i:]]


def parse_cef(msg: str) -> Optional[Dict[str, Any]]:
    idx = msg.find("CEF:")
    if idx < 0:
        return None
    parts = _cef_split(msg[idx + 4:], 7)
    if len(parts) < 8:
        return None
    version, vendor, product, pversion, sig, name, sev, ext = parts[:8]
    return {
        "version": version.strip(), "vendor": vendor, "product": product, "product_version": pversion,
        "signature_id": sig, "name": name, "severity": sev, "ext": _split_ext(ext),
    }


def _leef_delimiter(field: str) -> str:
    """``xHH`` vira o caractere; vazio vale TAB, o padrão do LEEF; o resto é literal.
    Nunca levanta: a linha vem de fora, e um erro aqui derrubaria a conexão TCP com tudo
    que o equipamento já tinha mandado."""
    code = re.fullmatch(r"0?x([0-9A-Fa-f]{1,4})", field)
    return chr(int(code.group(1), 16)) if code else field or "\t"


def parse_leef(msg: str) -> Optional[Dict[str, Any]]:
    idx = msg.find("LEEF:")
    if idx < 0:
        return None
    body = msg[idx + 5:]
    parts = body.split("|", 5)
    if len(parts) < 5:
        return None
    version, vendor, product, pversion, event_id = parts[:5]
    rest = parts[5] if len(parts) > 5 else ""
    delim = "\t"
    if version.strip().startswith("2"):
        # LEEF 2.0: o 6º campo é o delimitador (1 char ou xHH) seguido de |
        d, sep, attrs = rest.partition("|")
        if sep:
            delim = _leef_delimiter(d)
            rest = attrs
    return {
        "version": version.strip(), "vendor": vendor, "product": product, "product_version": pversion,
        "event_id": event_id, "ext": _split_ext(rest, delim),
    }


def parse_syslog_line(raw: Any, *, now: Optional[datetime] = None, tz: Optional[str] = None) -> Dict[str, Any]:
    """Uma linha (bytes ou str, sem framing) → dict. Nunca levanta.

    ``tz`` é o fuso IANA da fonte; só vale para timestamp que não traz o seu."""
    if isinstance(raw, (bytes, bytearray)):
        line = bytes(raw).decode("utf-8", "replace")
    else:
        line = str(raw)
    line = line.rstrip("\r\n")
    out: Dict[str, Any] = {"format": "unknown", "raw": line, "version": 0, "timestamp": None, "ts_inferred": False,
                           "host": None, "app": None, "procid": None, "msgid": None, "sd": {}, "msg": line}
    out.update(_pri_fields(None))
    if tz:
        # Segue no evento: o mapping precisa dele para relógios dentro da mensagem.
        out["source_tz"] = tz

    m = _RFC5424_RE.match(line)
    if m and m.group("version") in ("1",):
        out.update(_pri_fields(int(m.group("pri"))))
        out["format"] = "rfc5424"
        out["version"] = 1
        out["timestamp"] = _parse_5424_ts(m.group("ts"), tz)
        out["host"] = None if m.group("host") == "-" else m.group("host")
        out["app"] = None if m.group("app") == "-" else m.group("app")
        out["procid"] = None if m.group("procid") == "-" else m.group("procid")
        out["msgid"] = None if m.group("msgid") == "-" else m.group("msgid")
        sd, msg = parse_structured_data(m.group("rest"))
        out["sd"] = sd
        # BOM opcional do RFC
        out["msg"] = msg[1:] if msg.startswith("﻿") else msg
    else:
        m = _RFC3164_RE.match(line)
        # ``host`` terminado em ":" é a zona do IOS (``UTC:``), não um nome.
        cisco = _CISCO_RE.match(line) if not m or m.group("host").endswith(":") else None
        if cisco:
            out.update(_pri_fields(int(cisco.group("pri")) if cisco.group("pri") else None))
            out["format"] = "rfc3164"
            host, zone = cisco.group("host"), cisco.group("zone")
            if zone and cisco.group("rest").startswith(("%ASA-", "%FTD-")):
                host, zone = zone, None  # nome curto em maiúsculas, não zona
            # Só UTC/GMT são inequívocas; as demais abreviações ficam com o fuso da fonte.
            ts_tz = "UTC" if zone in ("UTC", "GMT") else tz
            out["timestamp"] = _parse_3164_ts(cisco.group("ts"), now=now, tz_name=ts_tz)
            out["ts_inferred"] = out["timestamp"] is not None and len(cisco.group("ts").split()) == 3
            out["host"] = host or cisco.group("origin")
            out["msg"] = cisco.group("rest")
        elif m:
            pri = int(m.group("pri")) if m.group("pri") else None
            out.update(_pri_fields(pri))
            out["format"] = "rfc3164"
            out["timestamp"] = _parse_3164_ts(m.group("ts"), now=now, tz_name=tz)
            out["ts_inferred"] = out["timestamp"] is not None
            out["host"] = m.group("host")
            rest = m.group("rest")
            t = _TAG_RE.match(rest)
            # ``CEF:0|...`` / ``LEEF:2.0|...`` no lugar do TAG: o "app" seria "CEF".
            # Mantém o corpo inteiro como msg para o parser de CEF/LEEF ver o cabeçalho.
            if t and t.group("app") not in ("CEF", "LEEF"):
                out["app"], out["procid"], out["msg"] = t.group("app"), t.group("pid"), t.group("msg")
            else:
                out["msg"] = rest
        else:
            pm = _PRI_RE.match(line)
            if pm:
                out.update(_pri_fields(int(pm.group(1))))
                out["msg"] = line[pm.end():]

    msg = out["msg"] or ""
    cef = parse_cef(msg)
    if cef:
        out["cef"] = cef
    else:
        leef = parse_leef(msg)
        if leef:
            out["leef"] = leef
    return out
