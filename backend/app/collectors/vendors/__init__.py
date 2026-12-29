"""Collectors assíncronos por vendor.

Cada módulo se auto-registra no ``collectors.registry`` via um ``_register()``
executado no import. Para adicionar um vendor novo:

1. Crie ``vendors/<vendor>.py`` com a classe ``<Vendor>Collector(BaseCollector)``.
2. Implemente o refresher async em ``auth/refreshers.py`` (ou inline).
3. Chame ``register(CollectorRegistration(...))`` no final do módulo.
4. Importe o módulo aqui (``from . import <vendor>``).

Zero mudanças em ``pipeline``, ``beat_schedule`` ou roteamento Celery.
"""

from __future__ import annotations

# Ordem não importa — cada módulo é idempotente.
from . import wazuh  # noqa: F401           — wazuh (catálogo + provider)
from . import sophos  # noqa: F401          — sophos/alerts
from . import sophos_cases  # noqa: F401    — sophos/cases
from . import defender  # noqa: F401        — microsoft_defender/incidents
from . import defender_alerts  # noqa: F401 — microsoft_defender/alerts (v2)
from . import ninjaone  # noqa: F401        — ninjaone/activities
from . import sophos_detections  # noqa: F401 — sophos/detections (XDR async runs)
from . import sophos_siem  # noqa: F401      — sophos/siem_events (SIEM v1, retenção ~24h)
from . import wazuh_detections  # noqa: F401  — wazuh/detections (pull do Indexer)
from . import crowdstrike  # noqa: F401      — crowdstrike/detections (Alerts API v2)
from . import entra_id  # noqa: F401         — entra_id/signins+audit (Graph)
from . import okta  # noqa: F401             — okta/system_log (SSWS)
from . import aws_cloudtrail  # noqa: F401    — aws_cloudtrail/events (S3 poll)
from . import aws_cloudtrail_lookup  # noqa: F401 — aws_cloudtrail_lookup/events (Event history, LookupEvents, sem bucket)
from . import aws_cloudwatch  # noqa: F401    — aws_cloudwatch/events (Logs FilterLogEvents)
from . import aws_waf  # noqa: F401           — aws_waf/events (logs da web ACL: S3 ou CloudWatch)
from . import aws_firehose  # noqa: F401      — aws_firehose (PUSH: WAF/CloudTrail/GuardDuty/Security Hub/CloudWatch via Firehose)
from . import aws_securityhub  # noqa: F401   — aws_securityhub/findings (ASFF, GetFindings)
from . import aws_guardduty  # noqa: F401    — aws_guardduty/findings (ListFindings + GetFindings)
from . import aws_organization  # noqa: F401 — pais de AWS Organization (filhas por conta: EE)
from . import gcp_pubsub  # noqa: F401        — gcp_pubsub/audit+gke_audit+cloudsql_mysql (Pub/Sub pull)
from . import azure  # noqa: F401             — azure/activity (ARM) + entra+resource (Event Hubs/Kafka)
from . import akamai  # noqa: F401            — akamai/siem (SIEM Integration API, EdgeGrid)
from . import cloudflare  # noqa: F401           — cloudflare/security_events (GraphQL Analytics, firewallEventsAdaptive)
from . import segark_edr  # noqa: F401        — segark_edr/alerts+process_events+file_events+network_connections+dns_events (API de coleta para SIEM)
from . import kaspersky_xdr  # noqa: F401     — kaspersky_xdr/alerts+incidents (REST API do Kaspersky Next XDR Expert)
from . import kaspersky_ksc  # noqa: F401     — kaspersky_ksc/events+incidents (KSC Open API, sessão KLOAPI)
from . import vicarius_vrx  # noqa: F401      — vicarius_vrx/events+activity+assets (External Data API, chave de API)
from . import google_workspace  # noqa: F401  — google_workspace/activity+alerts (Reports API + Alert Center)
from . import microsoft_365  # noqa: F401     — microsoft_365/audit_*+dlp (Management Activity API)
from . import veeam  # noqa: F401             — veeam/sessions (VBR REST, OAuth2 password)
from . import lake  # noqa: F401             — lake (search-in-place no S3)
from . import push_ingest  # noqa: F401      — fortigate/windows_event_log (PUSH/ingest)
from . import custom_json  # noqa: F401      — custom_json/<stream dinâmico> (PUSH/ingest genérico)
from . import rest_declarative  # noqa: F401 — rest_<slug>/<stream> (PULL descrito no banco)
