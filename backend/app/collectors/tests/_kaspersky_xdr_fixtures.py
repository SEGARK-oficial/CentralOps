"""Respostas SINTÉTICAS da REST API do Kaspersky Next XDR Expert (``/xdr/api/v1``).

Forma copiada da documentação do XDR 1.1.9 (``GET /alerts`` → ``{"Total", "Alerts"}``,
``GET /incidents`` → ``{"Total", "Incidents"}``, ``GET /tenants`` → lista; erros
``{"message", "details"}``; instantes RFC 3339 com ``Z``) e dos modelos de dados de
alerta e incidente. Ids, nomes, hosts e hashes são inventados; o domínio é
``example.com`` e os IPs vêm das faixas de documentação (RFC 5737). O token é uma
string de teste que NÃO é credencial de ninguém. Nada aqui vem de ambiente real.

``FakeXdr`` é um servidor em memória que aplica a semântica documentada dos
filtros (tenantID/id em OU, ``timestampField`` + ``from``/``to``, status, ordem
DECRESCENTE, 100 por página, ``Total``) — é com ele que os testes provam que a
coleta não perde nem repete item quando o dado muda entre uma leitura e outra.
"""

from __future__ import annotations

import copy
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

BASE_URL = "https://api.xdr.example.com"
TOKEN = "xdr-test-token-" + "T" * 40
TENANT = "6f1c2a8e-0b7d-4e44-9a51-3c2d7e9f0a11"
TENANT_B = "1b2c3d4e-5f60-4718-8a9b-0c1d2e3f4a5b"
SHA = "ab" * 32


def iso(moment: datetime) -> str:
    """RFC 3339 com nanossegundos, como um servidor Go devolve."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def ago(**delta: float) -> datetime:
    return now() - timedelta(**delta)


def uid(n: int) -> str:
    return str(uuid.UUID(int=0x5EC0000000000000 + n))


def host_asset() -> Dict[str, Any]:
    return {
        "ID": "a1b2c3d4-0000-4000-8000-000000000001",
        "Name": "srv-01",
        "Type": "host",
        "IsAttacker": False,
        "IsVictim": True,
        "KSCServer": "ksc.example.com",
        "HostInfo": {
            "ID": "a1b2c3d4-0000-4000-8000-000000000001",
            "TenantID": TENANT,
            "DisplayName": "srv-01",
            "OS": "Microsoft Windows Server 2022",
            "OSVersion": "10.0.20348",
            "IpAddress": ["192.0.2.10"],
            "Fqdn": ["srv-01.example.com"],
            "MacAddress": ["00:00:5e:00:53:01"],
            "Sources": ["ksc"],
            "KSC": {"GroupID": 7, "GroupName": "Servidores"},
        },
    }


def user_asset() -> Dict[str, Any]:
    return {"ID": "u-0001", "Name": "EXAMPLE\\jdoe", "Type": "user", "IsAttacker": True, "IsVictim": False}


def alert(n: int, updated: datetime, *, created: Optional[datetime] = None, status: str = "new",
          last_seen: Optional[datetime] = None, tenant: str = TENANT, **extra: Any) -> Dict[str, Any]:
    created = created or updated
    item = {
        "ID": 1000 + n,
        "InternalID": uid(n),
        "TenantID": tenant,
        "CreatedAt": iso(created),
        "UpdatedAt": iso(updated),
        "FirstEventTime": iso((last_seen or created) - timedelta(minutes=5)),
        "LastEventTime": iso(last_seen or created),
        "Severity": "high",
        "Status": status,
        "DetectSource": "KEA",
        "DetectionTechnologies": ["IOA"],
        "MITRETactics": [{"ID": "TA0002", "Name": "Execution"}],
        "MITRETechniques": [{"ID": "T1059.001", "Name": "PowerShell"}],
        "Rules": [{"ID": "r-ps-enc", "Name": "Encoded PowerShell", "Severity": "high",
                   "Confidence": "high", "Custom": False}],
        "Observables": [
            {"Type": "ip", "Value": "198.51.100.7", "Details": "C2"},
            {"Type": "sha256", "Value": SHA},
            {"Type": "hostName", "Value": "srv-01.example.com"},
        ],
        "Assets": [host_asset(), user_asset()],
        "Assignee": {"ID": "op-1", "Name": "analista"},
        "OriginalEvents": [{"Name": "process start", "DeviceProduct": "KEA"}],
    }
    item.update(extra)
    return item


def incident(n: int, updated: datetime, *, created: Optional[datetime] = None, status: str = "open",
             tenant: str = TENANT, **extra: Any) -> Dict[str, Any]:
    created = created or updated
    item = {
        "ID": 50 + n,
        "InternalID": uid(10_000 + n),
        "TenantID": tenant,
        "Name": f"Ataque por PowerShell #{n}",
        "Description": "Execução de PowerShell codificado seguida de conexão com C2",
        "CreatedAt": iso(created),
        "UpdatedAt": iso(updated),
        "FirstEventTime": iso(created - timedelta(minutes=10)),
        "LastEventTime": iso(created),
        "Severity": "critical",
        "Priority": "high",
        "Status": status,
        "CreationType": "auto",
        "AlertIDs": [uid(n), uid(n + 1)],
        "Assignee": {"ID": "op-1", "Name": "analista"},
        "Assets": [host_asset()],
        "Observables": [{"Type": "ip", "Value": "198.51.100.7"}],
        "MITRETechniques": [{"ID": "T1059.001", "Name": "PowerShell"}],
    }
    item.update(extra)
    return item


# ── Servidor falso ─────────────────────────────────────────────────────


def _parse(value: str) -> datetime:
    text = value.rstrip("Z")
    if "." in text:
        head, frac = text.split(".")
        text = f"{head}.{frac[:6].ljust(6, '0')}"
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%f")
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S")


_FIELDS = {
    "updatedAt": "UpdatedAt", "createdAt": "CreatedAt", "statusChangedAt": "StatusChangedAt",
    "lastSeen": "LastEventTime", "firstSeen": "FirstEventTime",
}


class FakeXdr:
    """Servidor em memória com a semântica documentada da listagem."""

    def __init__(self, path: str, items: Sequence[Dict[str, Any]] = (), *,
                 accepted_fields: Sequence[str] = ("updatedAt", "lastSeen", "firstSeen", "createdAt"),
                 fractions: bool = True) -> None:
        self.path = path
        self.list_key = "Alerts" if path == "alerts" else "Incidents"
        self.items: Dict[str, Dict[str, Any]] = {i["InternalID"]: copy.deepcopy(i) for i in items}
        self.accepted_fields = set(accepted_fields)
        self.fractions = fractions
        self.calls: List[List[Tuple[str, str]]] = []
        #: Chamado ANTES de responder cada pedido (muta ``items`` entre leituras).
        self.before: Optional[Callable[["FakeXdr", int], None]] = None
        self.responses: List[Any] = []  # respostas forçadas (status, body) em ordem
        self.tenants = [{"ID": TENANT, "Name": "Cliente A", "IsRoot": False}]

    def put(self, item: Dict[str, Any]) -> None:
        self.items[item["InternalID"]] = copy.deepcopy(item)

    def handle(self, path: str, params: Sequence[Tuple[str, str]]) -> Tuple[int, Any]:
        self.calls.append(list(params))
        if self.before:
            self.before(self, len(self.calls))
        if self.responses:
            return self.responses.pop(0)
        if path == "tenants":
            return 200, self.tenants
        assert path == self.path, path
        q: Dict[str, List[str]] = {}
        for k, v in params:
            q.setdefault(k, []).append(v)
        tenants = set(q.get("tenantID", []))
        if not tenants:
            return 400, {"message": "tenantID is required"}
        field = q.get("timestampField", ["lastSeen" if self.path == "alerts" else "createdAt"])[0]
        if field not in self.accepted_fields:
            return 400, {"message": "invalid timestamp field"}
        for key in ("from", "to"):
            if key in q and ("." in q[key][0]) and not self.fractions:
                return 400, {"message": f"cannot parse {key}"}
        attr = _FIELDS[field]
        out = [i for i in self.items.values() if i["TenantID"] in tenants]
        if "id" in q:
            ids = set(q["id"])
            out = [i for i in out if i["InternalID"] in ids]
        if "status" in q:
            out = [i for i in out if i["Status"] in set(q["status"])]
        if "from" in q:
            lo = _parse(q["from"][0])
            out = [i for i in out if _parse(i[attr]) >= lo]
        if "to" in q:
            hi = _parse(q["to"][0])
            out = [i for i in out if _parse(i[attr]) <= hi]
        out.sort(key=lambda i: (i[attr], i["InternalID"]), reverse=True)
        page = int(q.get("page", ["1"])[0])
        chunk = out[(page - 1) * 100: page * 100]
        return 200, {"Total": len(out), self.list_key: copy.deepcopy(chunk)}
