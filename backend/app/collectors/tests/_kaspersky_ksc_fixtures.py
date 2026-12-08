"""Respostas SINTÉTICAS da KSC Open API (KLOAPI) do Kaspersky Security Center.

Forma copiada da referência da Open API do KSC 15/16 (``POST /api/v1.0/Classe.Método``;
sessão por ``Session.StartSession`` + ``X-KSC-Session``; erro como HTTP 200 com
``PxgError``; valores dentro de containers embrulhados em ``{"type", "value"}``;
``SrvView`` sobre ``EventsSrvViewName``; ``HostGroup.FindIncidents`` +
``ChunkAccessor``) e de uma resposta real publicada no fórum da Kaspersky (forma
dos campos ``event_db_id``/``rise_time``). Hosts, usuários, hashes e nomes são
inventados; o domínio é ``example.com``. Usuário e senha são strings de teste.

``FakeKsc`` é um servidor em memória: valida a sessão, aplica o subconjunto da
sintaxe de filtro que o coletor usa (``(&…)``, ``(|…)``, ``= > <``, ``T"…"``) e
reproduz a armadilha do ``EVP_MAX_EVENTS_SRCH_AREA`` (sem ``0``, só procura nos
últimos N eventos).
"""

from __future__ import annotations

import base64
import copy
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

BASE_URL = "https://ksc.example.com:13299"
USER = "svc-centralops"
PASSWORD = "s3nha-de-teste-KSC"
SHA = "cd" * 32


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


AUTH = f'KSCBasic user="{b64(USER)}", pass="{b64(PASSWORD)}", internal="1"'


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def ago(**delta: float) -> datetime:
    return now() - timedelta(**delta)


# ── Registros (forma "crua", antes de embrulhar) ───────────────────────


def virus_event(eid: int, at: datetime, **extra: Any) -> Dict[str, Any]:
    ev = {
        "event_db_id": eid,
        "event_type": "GNRL_EV_VIRUS_FOUND",
        "event_type_id": 1234,
        "event_type_display_name": "Objeto malicioso detectado",
        "GNRL_EA_SEVERITY": 4,
        "GNRL_EA_DESCRIPTION": "Detectado: Trojan.Win32.Agent.xyz em C:\\Users\\jdoe\\Downloads\\fatura.exe",
        "rise_time": iso(at - timedelta(seconds=30)),
        "registration_time": iso(at),
        "task_display_name": "Proteção contra ameaças de arquivo",
        "product_name": "KES",
        "product_displ_version": "12.5.0.538",
        "host_id": 77,
        "hostname": "8a1b2c3d-4e5f-4a6b-9c8d-7e6f5a4b3c2d",
        "hostdn": "WKS-042",
        "group_id": 3,
        "group_name": "Estações",
        "domain_name": "EXAMPLE",
        "KLEVP_EVENT_HOST_IP_ADDRESS": 0x0A0200C0,  # 192.0.2.10 em little-endian
        "KLVSRV_ID": 0,
        "GNRL_EA_PARAM_1": SHA,
        "GNRL_EA_PARAM_2": "C:\\Users\\jdoe\\Downloads\\fatura.exe",
        "GNRL_EA_PARAM_5": "Trojan.Win32.Agent.xyz",
        "GNRL_EA_PARAM_6": "uid-123",
        "GNRL_EA_PARAM_7": "EXAMPLE\\jdoe",
        "GNRL_EA_PARAM_8": "61",
        "GNRL_EA_PARAM_9": '{"engine":1,"method":2}',
    }
    ev.update(extra)
    return ev


def task_event(eid: int, at: datetime, **extra: Any) -> Dict[str, Any]:
    ev = {
        "event_db_id": eid,
        "event_type": "KLPRCI_TaskState",
        "event_type_display_name": "Tarefa concluída",
        "GNRL_EA_SEVERITY": 1,
        "GNRL_EA_DESCRIPTION": "Atualização de bancos concluída",
        "rise_time": iso(at),
        "registration_time": iso(at),
        "product_name": "KES",
        "hostname": "8a1b2c3d-4e5f-4a6b-9c8d-7e6f5a4b3c2d",
        "hostdn": "WKS-042",
    }
    ev.update(extra)
    return ev


def attack_event(eid: int, at: datetime) -> Dict[str, Any]:
    return {
        "event_db_id": eid,
        "event_type": "GNRL_EV_ATTACK_DETECTED",
        "event_type_display_name": "Ataque de rede detectado",
        "GNRL_EA_SEVERITY": 4,
        "GNRL_EA_DESCRIPTION": "Ataque Intrusion.Win.MS17-010 bloqueado",
        "rise_time": iso(at),
        "registration_time": iso(at),
        "hostdn": "SRV-01",
        "GNRL_EA_PARAM_1": "Intrusion.Win.MS17-010.o",
        "GNRL_EA_PARAM_2": "TCP",
        "GNRL_EA_PARAM_3": "3325256817",
        "GNRL_EA_PARAM_4": "445",
    }


def incident(iid: int, added: datetime, *, handled: bool = False, **extra: Any) -> Dict[str, Any]:
    inc = {
        "KLINCDT_ID": iid,
        "KLINCDT_SEVERITY": 3,
        "KLINCDT_ADDED": iso(added),
        "KLINCDT_BODY": "Vários objetos maliciosos detectados no host",
        "KLINCDT_IS_HANDLED": handled,
        "KLINCDT_TYPE": "KLSRV_INC_VIRUS_OUTBREAK",
        "KLINCDT_TYPE_DISPLAY_NAME": "Epidemia de vírus",
        "KLHST_WKS_HOSTNAME": "8a1b2c3d-4e5f-4a6b-9c8d-7e6f5a4b3c2d",
        "KLHST_WKS_DN": "WKS-042",
        "KLHSTUSER_ID": 15,
        "KLHSTUSER_SAMNAME": "jdoe",
    }
    inc.update(extra)
    return inc


# ── Embrulho KLOAPI ────────────────────────────────────────────────────

_LONGS = {"event_db_id", "host_id", "KLEVP_EVENT_HOST_IP_ADDRESS", "KLHST_WKS_LID"}
_DATES = {"rise_time", "registration_time", "KLINCDT_ADDED"}


def wrap_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in rec.items():
        if v is None:
            continue  # NULL não vem
        if k in _LONGS:
            out[k] = {"type": "long", "value": v}
        elif k in _DATES:
            out[k] = {"type": "datetime", "value": v}
        elif isinstance(v, dict):
            out[k] = {"type": "params", "value": v}
        else:
            out[k] = v
    return {"type": "params", "value": out}


# ── Filtro ─────────────────────────────────────────────────────────────

_COND = re.compile(r'\((\w+)\s*(<>|[=<>])\s*(T"[^"]+"|-?\d+)\)')


def _parse_value(text: str) -> Any:
    if text.startswith('T"'):
        return datetime.strptime(text[2:-1], "%Y-%m-%d %H:%M:%S")
    return int(text)


def _field_value(rec: Dict[str, Any], name: str) -> Any:
    v = rec.get(name)
    if name in _DATES and isinstance(v, str):
        return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ")
    if isinstance(v, bool):
        return int(v)
    return v


def matches(flt: str, rec: Dict[str, Any]) -> bool:
    flt = (flt or "").strip()
    if not flt:
        return True
    conds = [(n, op, _parse_value(v)) for n, op, v in _COND.findall(flt)]
    assert conds, f"filtro não entendido pelo dublê: {flt}"

    def ok(cond: Tuple[str, str, Any]) -> bool:
        name, op, val = cond
        got = _field_value(rec, name)
        if got is None:
            return False
        return {"=": got == val, ">": got > val, "<": got < val, "<>": got != val}[op]

    if flt.startswith("(|"):
        return any(ok(c) for c in conds)
    return all(ok(c) for c in conds)


# ── Servidor falso ─────────────────────────────────────────────────────


class FakeKsc:
    def __init__(self, events: List[Dict[str, Any]] = (), incidents: List[Dict[str, Any]] = (), *,
                 srch_area_default: int = 100) -> None:
        self.events = [copy.deepcopy(e) for e in events]
        self.incidents = [copy.deepcopy(i) for i in incidents]
        self.srch_area_default = srch_area_default
        self.sessions: List[str] = []
        self.ended: List[str] = []
        self.calls: List[Tuple[str, Dict[str, Any], Dict[str, str]]] = []
        self.iterators: Dict[str, List[Dict[str, Any]]] = {}
        self.released: List[str] = []
        #: Respostas forçadas por método: lista de (status, body[, headers]).
        self.forced: Dict[str, List[Tuple[Any, ...]]] = {}
        self.expire_session_on: Optional[str] = None

    def add_event(self, ev: Dict[str, Any]) -> None:
        self.events.append(copy.deepcopy(ev))

    def handle(self, method: str, body: Dict[str, Any], headers: Dict[str, str]) -> Tuple[Any, ...]:
        self.calls.append((method, copy.deepcopy(body), dict(headers)))
        if self.forced.get(method):
            return self.forced[method].pop(0)
        if method == "Session.StartSession":
            if headers.get("Authorization") != AUTH:
                return 200, {"PxgError": {"code": 2011, "module": "KLSPL", "message": "Invalid user name or password"}}
            sid = f"sess-{len(self.sessions) + 1}"
            self.sessions.append(sid)
            return 200, {"PxgRetVal": sid}
        sid = headers.get("X-KSC-Session")
        live = [s for s in self.sessions if s not in self.ended]
        if sid not in live:
            return 403, None
        if self.expire_session_on and method == self.expire_session_on:
            self.expire_session_on = None
            self.ended.append(sid)
            return 403, None
        if method == "Session.EndSession":
            self.ended.append(sid)
            return 200, {}
        if method == "SrvView.ResetIterator":
            assert body["wstrViewName"] == "EventsSrvViewName"
            rows = sorted(self.events, key=lambda e: e["event_db_id"])
            area = (body.get("pParams") or {}).get("EVP_MAX_EVENTS_SRCH_AREA", self.srch_area_default)
            if area:
                rows = rows[-area:]  # a armadilha: só os últimos N eventos
            rows = [r for r in rows if matches(body["wstrFilter"], r)]
            order = body.get("vecFieldsToOrder") or []
            if not order:
                rows = list(reversed(rows))  # sem ordem explícita o KSC devolveu decrescente
            fields = set(body.get("vecFieldsToReturn") or [])
            rows = [{k: v for k, v in r.items() if k in fields} for r in rows]
            it = f"it-{len(self.iterators) + 1}"
            self.iterators[it] = rows
            return 200, {"wstrIteratorId": it}
        if method == "SrvView.GetRecordCount":
            return 200, {"PxgRetVal": len(self.iterators[body["wstrIteratorId"]])}
        if method == "SrvView.GetRecordRange":
            rows = self.iterators[body["wstrIteratorId"]]
            chunk = rows[body["nStart"]: body["nEnd"] + 1]  # nEnd inclusivo (a forma que o KlAkOAPI sugere)
            return 200, {"pRecords": {"KLCSP_ITERATOR_ARRAY": [wrap_record(r) for r in chunk]}}
        if method in ("SrvView.ReleaseIterator", "ChunkAccessor.Release"):
            self.released.append(body.get("wstrIteratorId") or body.get("strAccessor"))
            return 200, {}
        if method == "HostGroup.FindIncidents":
            rows = sorted((i for i in self.incidents if matches(body["strFilter"], i)), key=lambda i: i["KLINCDT_ID"])
            acc = f"acc-{len(self.iterators) + 1}"
            self.iterators[acc] = rows
            return 200, {"PxgRetVal": len(rows), "strAccessor": acc}
        if method == "ChunkAccessor.GetItemsCount":
            return 200, {"PxgRetVal": len(self.iterators[body["strAccessor"]])}
        if method == "ChunkAccessor.GetItemsChunk":
            rows = self.iterators[body["strAccessor"]]
            chunk = rows[body["nStart"]: body["nStart"] + body["nCount"]]
            return 200, {"pChunk": {"KLCSP_ITERATOR_ARRAY": [wrap_record(r) for r in chunk]},
                         "PxgRetVal": len(chunk)}
        raise AssertionError(f"método não simulado: {method}")
