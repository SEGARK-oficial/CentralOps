"""Fixtures do Vicarius vRx: registros da External Data API e um servidor falso.

Os nomes de campo seguem o que a Vicarius publica (artigos do customer-portal:
listagem de eventos e de eventos de CVE, ativos, tarefas por status; o schema do
webhook de tarefa no modelo Logic Apps). A Vicarius NÃO publica o JSON completo de
um ``incidentEvent`` nem o enum de ``incidentEventIncidentEventType`` — os tipos
além de ``DetectedVulnerability`` usados aqui (``MitigatedVulnerability``,
``ProcessMemoryAbuseProtected``, ``NewAsset``) são SINTÉTICOS, escolhidos para
exercitar a decisão do coletor por presença do objeto de vulnerabilidade e por
palavras do nome. Nomes de host/organização são fictícios.

O servidor falso interpreta o que o coletor manda: ``from``/``size`` (``from`` >
10 000 é erro, como na API), ``sort=±campo`` e o ``q`` com ``;`` (E), ``==``,
``>`` e ``<`` — os operadores que a doc mostra.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

BASE_URL = "https://corpnet.vicarius.cloud"
TOKEN = "vrx-test-key-0123456789abcdef0123"
API_PREFIX = "/vicarius-external-data-api"


def now() -> datetime:
    """Agora (naive UTC) arredondado ao ms."""
    n = datetime.now(timezone.utc).replace(tzinfo=None)
    return n.replace(microsecond=(n.microsecond // 1000) * 1000)


def ns(at: datetime) -> int:
    aware = at.replace(tzinfo=timezone.utc)
    return (int(aware.timestamp()) * 1_000_000 + aware.microsecond) * 1000


def ms(at: datetime) -> int:
    return ns(at) // 1_000_000


def _endpoint(i: int, *, host: Optional[str] = None, os_name: str = "Windows Server 2022 Standard") -> Dict[str, Any]:
    return {
        "endpointId": 525000 + i,
        "endpointName": host or f"SRV-APP{i:02d}",
        "endpointHash": f"9f3c{i:04d}e1b2a7d4c6f80{i:04d}",
        "endpointOrganization": {"organizationName": "corpnet"},
        "endpointOperatingSystem": {"operatingSystemName": os_name},
    }


def cve_event(
    i: int,
    at: datetime,
    *,
    kind: str = "DetectedVulnerability",
    cve: str = "CVE-2024-3400",
    sensitivity: str = "Critical",
    score: Optional[float] = 10.0,
    nano: Optional[int] = None,
) -> Dict[str, Any]:
    """Evento de CVE como a consulta de eventos devolve (campos do artigo de CVE events)."""
    created = nano if nano is not None else ns(at)
    vuln: Dict[str, Any] = {
        "vulnerabilityId": 880000 + i,
        "vulnerabilitySummary": "OS command injection in the GlobalProtect feature allows remote code execution",
        "vulnerabilityV3ExploitabilityLevel": 3.9,
        "vulnerabilitySensitivityLevel": {"sensitivityLevelName": sensitivity},
        "vulnerabilityExternalReference": {"externalReferenceExternalId": cve},
    }
    if score is not None:
        vuln["vulnerabilityV3BaseScore"] = score
    return {
        "_id": f"ie-{i:08d}",
        "incidentEventIncidentEventType": kind,
        "analyticsEventCreatedAtNano": created,
        "analyticsEventCreatedAt": created // 1_000_000,
        "analyticsEventUpdatedAt": created // 1_000_000,
        "incidentEventEndpoint": _endpoint(i),
        "incidentEventVulnerability": vuln,
        "incidentEventOrganizationPublisherProducts": {
            "organizationPublisherProductsProduct": {"productName": "GlobalProtect"},
            "organizationPublisherProductsPublisher": {"publisherName": "Palo Alto Networks"},
        },
    }


def memory_event(i: int, at: datetime, *, protected: bool = True) -> Dict[str, Any]:
    created = ns(at)
    return {
        "_id": f"ie-{i:08d}",
        "incidentEventIncidentEventType": "ProcessMemoryAbuseProtected" if protected else "ProcessMemoryAbuseMonitored",
        "analyticsEventCreatedAtNano": created,
        "analyticsEventCreatedAt": created // 1_000_000,
        "incidentEventEndpoint": _endpoint(i, host="WS-FIN-07", os_name="Windows 11 Pro"),
    }


def new_asset_event(i: int, at: datetime) -> Dict[str, Any]:
    created = ns(at)
    return {
        "_id": f"ie-{i:08d}",
        "incidentEventIncidentEventType": "NewAsset",
        "analyticsEventCreatedAtNano": created,
        "analyticsEventCreatedAt": created // 1_000_000,
        "incidentEventEndpoint": _endpoint(i, host="LNX-WEB03", os_name="Ubuntu 22.04.4 LTS"),
    }


def task_event(i: int, at: datetime, *, status: str = "Failed") -> Dict[str, Any]:
    """Resultado de tarefa por ativo (schema do webhook de tarefa da Vicarius)."""
    created = ms(at)
    return {
        "_id": f"te-{i:08d}",
        "actionStatusId": {"Succeeded": 1, "Failed": 2, "Notice": 3}.get(status, 0),
        "analyticsEventCreatedAt": created,
        "analyticsEventUpdatedAt": created,
        "analyticsEventAnalyticsEventPair": {
            "analyticsEventPairAnalyticsEventAction": "TaskEndpointsEvent",
            "analyticsEventPairMessage": "Patch deployment",
        },
        "taskEndpointsEventActionStatus": {"actionStatusName": status},
        "taskEndpointsEventEndpoint": _endpoint(i, host="WS-FIN-07", os_name="Windows 11 Pro"),
        "taskEndpointsEventOrganizationEndpointPatchPatchPackages": {
            "organizationEndpointPatchPatchPackagesActionStatus": {"actionStatusName": status},
            "organizationEndpointPatchPatchPackagesStatusMessage": (
                "Installation failed with error 0x80070643" if status == "Failed" else "Completed"
            ),
            "organizationEndpointPatchPatchPackagesPatch": {
                "patchName": "2026-11 Cumulative Update for Windows 11 Version 24H2",
                "patchDescription": "Security update for Windows 11",
                "patchSensitivityLevel": {"sensitivityLevelName": "High"},
            },
        },
    }


def asset(i: int, *, os_name: str = "Ubuntu 22.04.4 LTS", family: str = "Linux", os_type: str = "Server") -> Dict[str, Any]:
    """Ativo como ``/endpoint/search`` devolve (campos do objeto endpoint do schema de tarefa)."""
    base = datetime(2026, 3, 2, 14, 30)
    return {
        "endpointId": 525000 + i,
        "endpointHash": f"9f3c{i:04d}e1b2a7d4c6f80{i:04d}",
        "endpointName": f"SRV-DB{i:02d}",
        "endpointAlive": True,
        "endpointCreatedAt": ms(base),
        "endpointUpdatedAt": ms(base + timedelta(days=200)),
        "organizationId": 12,
        "endpointOperatingSystem": {
            "operatingSystemName": os_name,
            "operatingSystemOperatingSystemFamily": {"operatingSystemFamilyName": family},
            "operatingSystemOperatingSystemType": {"operatingSystemTypeName": os_type},
        },
        "endpointVersion": {"versionName": "4.2.1"},
        "endpointEndpointStatus": {"endpointStatusName": "Connected"},
        "endpointEndpointScores": {
            "endpointScoresScore": 712,
            "endpointScoresSensitivityLevel": {"sensitivityLevelName": "High"},
        },
    }


# ── Servidor falso ───────────────────────────────────────────────────────

_COND = re.compile(r"^([A-Za-z_][\w.]*)(==|>|<)(-?\d+)$")


def _field(record: Dict[str, Any], path: str) -> Any:
    cur: Any = record
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _match(record: Dict[str, Any], query: str) -> bool:
    for cond in [c for c in query.split(";") if c]:
        m = _COND.match(cond)
        if not m:
            raise ValueError(f"q não suportado pelo servidor falso: {cond!r}")
        field, op, raw = m.groups()
        value, bound = _field(record, field), int(raw)
        if not isinstance(value, int):
            return False
        if op == "==" and value != bound:
            return False
        if op == ">" and not value > bound:
            return False
        if op == "<" and not value < bound:
            return False
    return True


def envelope(items: Sequence[Dict[str, Any]], total: Optional[int] = None) -> Dict[str, Any]:
    return {
        "serverResponseResult": {"serverResponseResultCode": "SUCCESS"},
        "serverResponseCount": len(items) if total is None else total,
        "serverResponseObject": [copy.deepcopy(i) for i in items],
    }


class FakeVrx:
    """Uma rota da External Data API sobre uma lista de registros.

    ``script``: respostas forçadas ``(status, body[, headers])`` consumidas antes da
    lógica normal (429, FAILED, 5xx...). ``accept``: esquemas de autenticação que
    o servidor aceita (``token`` = header ``vicarius-token``; ``bearer``).
    """

    def __init__(self, path: str, records: Sequence[Dict[str, Any]] = (), *, accept: Tuple[str, ...] = ("token",)) -> None:
        self.path = path
        self.records: List[Dict[str, Any]] = list(records)
        self.script: List[Tuple[Any, ...]] = []
        self.accept = accept
        self.calls: List[Dict[str, Any]] = []

    def handle(self, path: str, params: Sequence[Tuple[str, str]], headers: Dict[str, str]) -> Tuple[Any, ...]:
        q = dict(params)
        self.calls.append({"path": path, "params": list(params), "headers": dict(headers)})
        if self.script:
            return self.script.pop(0)
        if headers.get("vicarius-token") == TOKEN:
            scheme = "token"
        elif headers.get("Authorization") == f"Bearer {TOKEN}":
            scheme = "bearer"
        else:
            scheme = None
        if scheme not in self.accept:
            return (401, {"message": "Unauthorized"})
        if path != self.path:
            return (404, {"message": "Not Found"})
        frm, size = int(q.get("from", "0")), int(q.get("size", "100"))
        if frm > 10_000 or size > 500:
            return (400, {"serverResponseResult": {"serverResponseResultCode": "FAILED",
                                                   "serverResponseResultMessage": "from/size out of range"}})
        items = [r for r in self.records if _match(r, q.get("q", ""))]
        sort = q.get("sort")
        if sort:
            field, desc = sort[1:], sort[0] == "-"
            items.sort(key=lambda r: (_field(r, field) is None, _field(r, field) or 0), reverse=desc)
        return (200, envelope(items[frm:frm + size], total=len(items)))


# ── Registros como o coletor EMITE (vrxId + enriquecimento) ──────────────


def emitted_event(raw: Dict[str, Any]) -> Dict[str, Any]:
    from ..vendors import vicarius_vrx as X

    raw = copy.deepcopy(raw)
    raw["vrxId"] = raw.get("_id") or X._content_key(raw)
    return X._enrich_event(raw)


def emitted_activity(raw: Dict[str, Any]) -> Dict[str, Any]:
    from ..vendors import vicarius_vrx as X

    raw = copy.deepcopy(raw)
    raw["vrxId"] = raw.get("_id") or X._content_key(raw)
    return X._enrich_activity(raw)


def emitted_asset(raw: Dict[str, Any], run: str = "2026-12-01T09:00:00Z") -> Dict[str, Any]:
    from ..vendors import vicarius_vrx as X

    raw = copy.deepcopy(raw)
    raw["vrxId"] = str(raw.get("endpointHash") or raw.get("endpointId"))
    return X._enrich_asset(raw, run)
