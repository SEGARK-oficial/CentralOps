"""Constantes OCSF v1.8.0 — class_uids, category_uids e enums.

Referência: https://schema.ocsf.io/1.8.0
"""

from __future__ import annotations

from typing import Mapping


# ── Categories ────────────────────────────────────────────────────────
# https://schema.ocsf.io/1.8.0/categories
CATEGORY_UID_BASE = 0  # Base Event — sem categoria específica
CATEGORY_UID_SYSTEM_ACTIVITY = 1
CATEGORY_UID_IAM = 3
CATEGORY_UID_NETWORK_ACTIVITY = 4
CATEGORY_UID_FINDINGS = 2
CATEGORY_UID_DISCOVERY = 5
CATEGORY_UID_APPLICATION_ACTIVITY = 6


# ── Class UIDs ────────────────────────────────────────────────────────
# Cada class_uid = category_uid * 1000 + class_index. Manter em sincronia
# com o schema oficial.
#
# Este conjunto DEVE conter TODA class_uid que os
# mapeamentos default (``normalize/defaults/*.json``) emitem — senão uma futura
# validação OCSF fail-closed quarentenaria 100% desses streams. O guard
# ``test_ocsf_allowed_classes_cover_defaults`` falha o CI se um mapeamento novo
# emitir uma classe ausente aqui.

# Base Event (category 0) — fallback OFICIAL do OCSF quando NÃO existe classe
# específica para o payload. Usado por transportes de log heterogêneo (ex.: AWS
# CloudWatch Logs, que carrega VPC Flow, stdout de Lambda e log de aplicação no mesmo
# stream). É mais fiel do que carimbar tudo como API Activity — o ideal (rotear por
# payload: VPC Flow→4001, CloudTrail-via-CW→6003) é evolução futura.
CLASS_UID_BASE_EVENT = 0

# System Activity (category 1)
# Telemetria de endpoint (EDR): arquivo, processo. ``actor``/``device`` são
# obrigatórios na categoria System Activity.
CLASS_UID_FILE_SYSTEM_ACTIVITY = 1001
CLASS_UID_SCHEDULED_JOB_ACTIVITY = 1006
CLASS_UID_PROCESS_ACTIVITY = 1007
# Limpeza/exportação do próprio log de auditoria (Windows 1102).
CLASS_UID_EVENT_LOG_ACTIVITY = 1008

# Findings (category 2)
# Vulnerabilidade num ativo (gestão de vulnerabilidades, ex.: Vicarius vRx):
# ``vulnerabilities[].cve`` com CVSS — não é detecção de ameaça.
CLASS_UID_VULNERABILITY_FINDING = 2002
CLASS_UID_DETECTION_FINDING = 2004
CLASS_UID_INCIDENT_FINDING = 2005

# Identity & Access Management (category 3)
CLASS_UID_ACCOUNT_CHANGE = 3001
CLASS_UID_AUTHENTICATION = 3002
CLASS_UID_GROUP_MANAGEMENT = 3006

# Network Activity (category 4)
CLASS_UID_NETWORK_ACTIVITY = 4001
# Requisição HTTP vista por WAF/CDN (Akamai): carrega ``attacks``,
# ``firewall_rule`` e ``disposition_id`` — o que o WAF decidiu sobre o pedido.
CLASS_UID_HTTP_ACTIVITY = 4002
# Consulta DNS vista no endpoint (EDR): ``query.hostname`` e o resolvedor.
CLASS_UID_DNS_ACTIVITY = 4003

# Discovery (category 5)
# Retrato de inventário de um ativo (hostname, SO, agente) — ex.: o inventário
# do Vicarius vRx. ``device`` é obrigatório.
CLASS_UID_DEVICE_INVENTORY_INFO = 5001

# Application Activity (category 6)
CLASS_UID_API_ACTIVITY = 6003
# Operação DENTRO de um banco (query, GRANT, CREATE USER) — auditoria do Cloud
# SQL MySQL. Não é API Activity: o alvo é o dado, não a API de controle.
CLASS_UID_DATASTORE_ACTIVITY = 6005


CLASS_NAMES: Mapping[int, str] = {
    CLASS_UID_BASE_EVENT: "Base Event",
    CLASS_UID_FILE_SYSTEM_ACTIVITY: "File System Activity",
    CLASS_UID_SCHEDULED_JOB_ACTIVITY: "Scheduled Job Activity",
    CLASS_UID_PROCESS_ACTIVITY: "Process Activity",
    CLASS_UID_EVENT_LOG_ACTIVITY: "Event Log Activity",
    CLASS_UID_VULNERABILITY_FINDING: "Vulnerability Finding",
    CLASS_UID_DETECTION_FINDING: "Detection Finding",
    CLASS_UID_INCIDENT_FINDING: "Incident Finding",
    CLASS_UID_ACCOUNT_CHANGE: "Account Change",
    CLASS_UID_AUTHENTICATION: "Authentication",
    CLASS_UID_GROUP_MANAGEMENT: "Group Management",
    CLASS_UID_NETWORK_ACTIVITY: "Network Activity",
    CLASS_UID_HTTP_ACTIVITY: "HTTP Activity",
    CLASS_UID_DNS_ACTIVITY: "DNS Activity",
    CLASS_UID_DEVICE_INVENTORY_INFO: "Device Inventory Info",
    CLASS_UID_API_ACTIVITY: "API Activity",
    CLASS_UID_DATASTORE_ACTIVITY: "Datastore Activity",
}

ALLOWED_CLASS_UIDS = frozenset(CLASS_NAMES.keys())


# ── Severity (universal — válido para qualquer classe OCSF) ───────────
# https://schema.ocsf.io/1.8.0/objects/severity_id
SEVERITY_ID: Mapping[str, int] = {
    "unknown": 0,
    "informational": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "critical": 5,
    "fatal": 6,
    "other": 99,
}

_SEVERITY_VALUES = frozenset(SEVERITY_ID.values())


# ── Status (Findings — Detection/Incident) ────────────────────────────
# https://schema.ocsf.io/1.8.0/classes/detection_finding (campo status_id)
STATUS_ID: Mapping[str, int] = {
    "unknown": 0,
    "new": 1,
    "in_progress": 2,
    "suppressed": 3,
    "resolved": 4,
    "other": 99,
}


# ── Activity IDs ──────────────────────────────────────────────────────
# Detection Finding (2004) — activity_id semântica de ciclo de vida.
ACTIVITY_ID_DETECTION_FINDING: Mapping[str, int] = {
    "unknown": 0,
    "create": 1,
    "update": 2,
    "close": 3,
    "other": 99,
}

# Incident Finding (2005) — mesma semântica.
ACTIVITY_ID_INCIDENT_FINDING: Mapping[str, int] = {
    "unknown": 0,
    "create": 1,
    "update": 2,
    "close": 3,
    "other": 99,
}


# ── Helpers ───────────────────────────────────────────────────────────

def class_name_for(class_uid: int) -> str:
    """Devolve o nome da classe OCSF; ``""`` se desconhecida."""
    return CLASS_NAMES.get(class_uid, "")


def is_valid_class_uid(class_uid: int) -> bool:
    return class_uid in ALLOWED_CLASS_UIDS


def is_valid_severity_id(severity_id: int) -> bool:
    return severity_id in _SEVERITY_VALUES
