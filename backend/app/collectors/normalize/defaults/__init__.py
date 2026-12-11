"""Mappings default seedados na primeira subida.

Cada arquivo ``<vendor>_<event_kind>.json`` é uma lista de regras DSL
pronta para alimentar :class:`MappingVersion.rules`. Os mappings são
**conservadores** — só marcam ``required`` os campos OCSF críticos
(class_uid, category_uid, severity_id, finding_info.uid, time).
Campos ausentes no payload do vendor caem em ``default: null``, sem
quarentena.

Esses defaults são uma **base mínima** para que o pipeline funcione
end-to-end. Engenheiros podem refiná-los via UI de mapping editor;
as melhorias geram MappingVersion v2, v3, ... no banco — os arquivos
aqui ficam como referência histórica.

A função :func:`load_default_rules` é usada pela seed em
``database._run_lightweight_migrations``.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any, List


# Mapeamento (vendor, event_type) → arquivo no recurso.
DEFAULT_MAPPING_FILES = {
    ("sophos", "sophos.alert"): "sophos_alert.json",
    ("sophos", "sophos.case"): "sophos_case.json",
    ("sophos", "sophos.detection"): "sophos_detection.json",
    ("sophos", "sophos.siem_event"): "sophos_siem_event.json",
    ("microsoft_defender", "defender.alert"): "defender_alert.json",
    ("microsoft_defender", "defender.incident"): "defender_incident.json",
    ("ninjaone", "ninjaone.activity"): "ninjaone_activity.json",
    # Wazuh como FONTE — detecções do Indexer → OCSF Detection Finding.
    ("wazuh", "wazuh.detection"): "wazuh_detection.json",
    # CrowdStrike Falcon — Alerts API v2 → OCSF Detection Finding.
    ("crowdstrike", "crowdstrike.detection"): "crowdstrike_detection.json",
    # Microsoft Entra ID — sign-in + directory audit (Graph).
    ("entra_id", "entra_id.signin"): "entra_signin.json",
    ("entra_id", "entra_id.audit"): "entra_audit.json",
    # Okta System Log → OCSF Authentication.
    ("okta", "okta.system_log"): "okta_system_log.json",
    # AWS CloudTrail → OCSF API Activity.
    ("aws_cloudtrail", "aws_cloudtrail.event"): "aws_cloudtrail_event.json",
    # CloudTrail pelo Event history (LookupEvents): o item traz o MESMO registro do
    # bucket em ``CloudTrailEvent``, então o mapping é o mesmo.
    ("aws_cloudtrail_lookup", "aws_cloudtrail_lookup.event"): "aws_cloudtrail_event.json",
    # Veeam Backup & Replication — sessões de job → OCSF API Activity.
    ("veeam", "veeam.session"): "veeam_session.json",
    # AWS CloudWatch Logs → OCSF API Activity (log events de um log group).
    ("aws_cloudwatch", "aws_cloudwatch.event"): "aws_cloudwatch_event.json",
    # AWS WAF (web ACL, S3 ou CloudWatch) → OCSF HTTP Activity (ação, regra, cliente).
    ("aws_waf", "aws_waf.event"): "aws_waf_event.json",
    # AWS Security Hub (ASFF) e GuardDuty → OCSF Detection Finding.
    ("aws_securityhub", "aws_securityhub.finding"): "aws_securityhub_finding.json",
    ("aws_guardduty", "aws_guardduty.finding"): "aws_guardduty_finding.json",
    # AWS via Firehose (push): o mesmo registro das integrações de pull, então o
    # mesmo mapping. A decodificação (base64, gzip, envelopes do CloudWatch e do
    # EventBridge, camelCase do GuardDuty) acontece no recebimento.
    ("aws_firehose", "aws_firehose.waf"): "aws_waf_event.json",
    ("aws_firehose", "aws_firehose.cloudtrail"): "aws_cloudtrail_event.json",
    ("aws_firehose", "aws_firehose.guardduty"): "aws_guardduty_finding.json",
    ("aws_firehose", "aws_firehose.securityhub"): "aws_securityhub_finding.json",
    ("aws_firehose", "aws_firehose.cloudwatch_logs"): "aws_cloudwatch_event.json",
    # Google Cloud via Pub/Sub: Audit Logs → API Activity (login → Authentication);
    # GKE → API Activity; Cloud SQL MySQL → Authentication/Datastore Activity.
    ("gcp_pubsub", "gcp.audit"): "gcp_audit.json",
    ("gcp_pubsub", "gcp.gke_audit"): "gcp_gke_audit.json",
    ("gcp_pubsub", "gcp.cloudsql_mysql"): "gcp_cloudsql_mysql.json",
    # Microsoft Azure: Activity Log (ARM) → API Activity; Entra ID via Event Hub →
    # Authentication/Account Change/API Activity; resource logs via Event Hub →
    # API Activity/Datastore Activity/Authentication, resto → Base Event.
    ("azure", "azure.activity"): "azure_activity.json",
    ("azure", "azure.entra"): "azure_entra.json",
    ("azure", "azure.resource"): "azure_resource.json",
    # Akamai App & API Protector/Kona — eventos de segurança do WAF pela SIEM API
    # → HTTP Activity (regra, ação aplicada, ataque).
    ("akamai", "akamai.siem"): "akamai_siem.json",
    # Cloudflare — eventos de segurança (firewallEventsAdaptive: WAF, regras, rate
    # limiting, bots) → HTTP Activity (ação, regra, IP real do cliente).
    ("cloudflare", "cloudflare.security_events"): "cloudflare_security_events.json",
    # SEGARK EDR — API de coleta para SIEM: detecções → Detection Finding; telemetria
    # de endpoint por feed → Process/File System/Network/DNS Activity.
    ("segark_edr", "segark_edr.alert"): "segark_edr_alert.json",
    ("segark_edr", "segark_edr.process_event"): "segark_edr_process_event.json",
    ("segark_edr", "segark_edr.file_event"): "segark_edr_file_event.json",
    ("segark_edr", "segark_edr.network_connection"): "segark_edr_network_connection.json",
    ("segark_edr", "segark_edr.dns_event"): "segark_edr_dns_event.json",
    # Kaspersky Next XDR Expert — REST API do XDR: alertas → Detection Finding;
    # incidentes (casos) → Incident Finding. Uma emissão por versão (UpdatedAt).
    ("kaspersky_xdr", "kaspersky_xdr.alert"): "kaspersky_xdr_alert.json",
    ("kaspersky_xdr", "kaspersky_xdr.incident"): "kaspersky_xdr_incident.json",
    # Kaspersky Security Center — Open API: eventos (detecção → Detection Finding,
    # demais → Base Event, decidido por evento) e incidentes do KSC → Incident Finding.
    ("kaspersky_ksc", "kaspersky_ksc.event"): "kaspersky_ksc_event.json",
    ("kaspersky_ksc", "kaspersky_ksc.incident"): "kaspersky_ksc_incident.json",
    # Vicarius vRx — External Data API: log de eventos (CVE → Vulnerability
    # Finding; abuso de memória → Detection Finding; demais → Base Event),
    # resultado das tarefas por ativo → Scheduled Job Activity e retrato do
    # inventário → Device Inventory Info.
    ("vicarius_vrx", "vicarius_vrx.event"): "vicarius_vrx_event.json",
    ("vicarius_vrx", "vicarius_vrx.activity"): "vicarius_vrx_activity.json",
    ("vicarius_vrx", "vicarius_vrx.asset"): "vicarius_vrx_asset.json",
    # Google Workspace: Reports API (login → Authentication; admin/contas →
    # Account Change; resto → API Activity) e Alert Center → Detection Finding.
    ("google_workspace", "google_workspace.activity"): "google_workspace_activity.json",
    ("google_workspace", "google_workspace.alert"): "google_workspace_alert.json",
    # Microsoft 365: Management Activity API (Entra/Exchange/SharePoint/General
    # → Authentication/Account Change/API Activity) e DLP.All → Detection Finding.
    ("microsoft_365", "microsoft_365.audit"): "microsoft_365_audit.json",
    ("microsoft_365", "microsoft_365.dlp"): "microsoft_365_dlp.json",
    # push/ingest: FortiGate syslog → OCSF Network Activity.
    ("fortinet_fortigate", "fortinet_fortigate.traffic"): "fortinet_fortigate_traffic.json",
    # push/ingest: Windows Event Log/WEC (Security) → OCSF Authentication.
    ("windows_event_log", "windows_event_log.security"): "windows_event_log_security.json",
}


def load_default_rules(vendor: str, event_type: str) -> List[dict[str, Any]]:
    """Carrega regras default para (vendor, event_type).

    Levanta ``FileNotFoundError`` se o par não tiver arquivo registrado
    em :data:`DEFAULT_MAPPING_FILES`.
    """
    filename = DEFAULT_MAPPING_FILES.get((vendor, event_type))
    if filename is None:
        raise FileNotFoundError(
            f"sem mapping default para {vendor!r}/{event_type!r}"
        )
    text = resources.files(__name__).joinpath(filename).read_text(encoding="utf-8")
    return json.loads(text)
