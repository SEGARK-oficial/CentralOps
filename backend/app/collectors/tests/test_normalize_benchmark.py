"""Benchmark do pipeline de normalização.

Mede latência média de ``compile + apply + build_envelope`` sobre os
5 mappings default. Não é teste de regressão estrita (CI não bloqueia
por número absoluto), mas grava baseline para comparação futura.

Alvo: p50 < 60s, p95 < 5min — esses são *end-to-end* (vendor
→ Wazuh), incluindo HTTP. A normalização local deve ficar bem abaixo
disso. Baseline esperado no laptop dev: < 200µs/evento.

O test só falha se a média ultrapassar um teto absurdo (50ms/event)
— protege contra regressão catastrófica (ex: alguém remove o cache).
"""

from __future__ import annotations

import time
from statistics import mean

import pytest

from backend.app.collectors.tests import _azure_fixtures as _azure
from backend.app.collectors.tests import _akamai_fixtures as _akamai
from backend.app.collectors.tests import _cloudflare_fixtures as _cloudflare
from backend.app.collectors.tests import _segark_edr_fixtures as _segark_edr
from backend.app.collectors.tests import _kaspersky_xdr_fixtures as _kaspersky_xdr
from backend.app.collectors.tests import _kaspersky_ksc_fixtures as _kaspersky_ksc
from backend.app.collectors.tests import _vicarius_vrx_fixtures as _vicarius
from backend.app.collectors.tests import _google_workspace_fixtures as _gws
from backend.app.collectors.tests import _microsoft_365_fixtures as _m365
from backend.app.collectors.tests import _gcp_fixtures as _gcp
from backend.app.collectors.normalize.defaults import (
    DEFAULT_MAPPING_FILES,
    load_default_rules,
)
from backend.app.collectors.normalize.engine import (
    apply_compiled,
    compile_rules,
)
from backend.app.collectors.normalize.envelope import (
    EnvelopeContext,
    build_envelope,
)


# Fixtures sintéticas reaproveitadas do contract test — mantemos um
# pequeno conjunto representativo aqui para o benchmark ser self-contained.
_FIXTURES = {
    ("sophos", "sophos.alert"): {
        "id": "alert-uuid-001",
        "createdAt": "2026-04-23T14:22:10Z",
        "severity": "critical",
        # status obrigatório na prática (sync lab jul/2026): o mapping v2
        # tem status_id default 1 + pre_cast lowercase — sem status o
        # default int estoura no lowercase.
        "status": "open",
        "type": "malware",
        "description": "Trojan.GenericKD detected",
        "managedAgent": {"id": "a1", "name": "WIN-01", "type": "computer"},
        "person": {"id": "u1", "name": "alice"},
        "product": "Endpoint",
    },
    ("sophos", "sophos.siem_event"): {
        # /siem/v1/events — feed heterogêneo de telemetria de endpoint. O
        # exemplo é um WebControlViolation, que é justamente o tipo que NÃO
        # cabe em Detection Finding e motivou o mapping para Base Event.
        "id": "siem-evt-001",
        "customer_id": "cust-001",
        # enum oficial: NONE|LOW|MEDIUM|HIGH|CRITICAL (o mapping faz lowercase)
        "severity": "MEDIUM",
        "group": "WEB",
        "type": "Event::Endpoint::WebControlViolation",
        "name": "'https://example.invalid' blocked due to category 'Personals'",
        "when": "2026-07-30T12:00:00.123456Z",
        "created_at": "2026-07-30T12:00:05Z",
        "endpoint_id": "endpoint-001",
        "endpoint_type": "computer",
        "location": "HOST-01",
        "source": "user.one",
        "user_id": "user-001",
        "source_info": {"ip": "10.0.0.5"},
        "origin": "web_control",
        "appSha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    },
    ("sophos", "sophos.case"): {
        "id": "case-001",
        "createdAt": "2026-04-23T10:00:00Z",
        "updatedAt": "2026-04-23T11:00:00Z",
        "name": "Investigation",
        "description": "Multiple failed logons",
        "severity": "high",
        "status": "investigating",
        # initialDetection presente como nos payloads reais (sync lab
        # jul/2026): o mapping v2 exige sensor.type e detectionRule.
        "initialDetection": {
            "id": "det-bench-777",
            "severity": 7,
            "detectionRule": "WIN-LAT-Suspicious-Logon-1",
            "sensor": {"type": "endpoint", "source": "Sophos"},
        },
    },
    ("microsoft_defender", "defender.alert"): {
        "id": "da-001",
        "createdDateTime": "2026-04-23T09:00:00Z",
        "lastUpdateDateTime": "2026-04-23T09:30:00Z",
        "title": "Suspicious sign-in",
        "severity": "high",
        "status": "new",
        "category": "Initial Access",
    },
    ("microsoft_defender", "defender.incident"): {
        "id": "inc-1",
        "createdDateTime": "2026-04-23T08:00:00Z",
        "lastUpdateDateTime": "2026-04-23T08:30:00Z",
        "displayName": "Multi-stage incident",
        "severity": "high",
        "status": "active",
    },
    ("ninjaone", "ninjaone.activity"): {
        "id": 100001,
        "activityTime": 1776940800,
        "activityType": "DEVICE_ALERT",
        "subject": "Device offline",
        "severity": "info",
        "user": {"id": 5, "name": "tech-1"},
        "device": {"id": 22, "systemName": "WIN-FIN", "dnsName": "fin.local"},
    },
    ("sophos", "sophos.detection"): {
        "id": "det-bench-001",
        "detectionRule": "WIN-MITRE-Behavioral-TA0011-T1105",
        "severity": 5,
        "type": "Threat",
        "time": "2026-04-23T14:22:10Z",
        "device": {"id": "dev-1", "type": "computer", "entity": "WIN-DESKTOP-01"},
        "sensor": {"id": "SophosSensorID", "type": "cloud", "source": "Sophos", "version": "1.18.1"},
        # Shape real Sophos (tactic é dict) — exigido pelo cast
        # mitre_tactic_to_ocsf do mapping v2 (sync lab jul/2026).
        "mitreAttacks": [
            {"tactic": {"id": "TA0011", "name": "Command and Control", "techniques": [{"id": "T1105", "name": "Ingress Tool Transfer"}]}}
        ],
    },
    # Shapes idênticos aos que os collectors entregam (validados
    # nos testes de cada vendor: test_crowdstrike/test_entra_id/test_okta/
    # test_aws_cloudtrail/test_wazuh_detections).
    ("crowdstrike", "crowdstrike.detection"): {
        "composite_id": "cid-bench-1",
        "created_timestamp": "2026-06-21T14:22:10Z",
        "severity": 70,
        "severity_name": "High",
        "display_name": "SuspiciousActivity",
        "description": "masquerading behavior",
        "status": "new",
        "tactic": "Defense Evasion",
        "user_name": "jdoe",
        "device": {"device_id": "9f8a", "hostname": "WS-1", "local_ip": "10.0.0.9"},
    },
    ("entra_id", "entra_id.signin"): {
        "id": "s-bench-1",
        "createdDateTime": "2026-06-20T10:00:00Z",
        "userPrincipalName": "a@x.com",
        "ipAddress": "1.1.1.1",
        "status": {"errorCode": 0},
    },
    ("entra_id", "entra_id.audit"): {
        "id": "a-bench-1",
        "activityDateTime": "2026-06-20T10:01:19Z",
        "activityDisplayName": "Add member to group",
        "category": "GroupManagement",
        "result": "success",
        "initiatedBy": {"user": {"userPrincipalName": "bob@x.com", "id": "u-1", "ipAddress": "3.3.3.3"}},
        "targetResources": [{"displayName": "Group A", "userPrincipalName": "carol@x.com"}],
    },
    ("okta", "okta.system_log"): {
        "uuid": "okta-bench-1",
        "published": "2026-06-20T21:05:32.000Z",
        "eventType": "user.session.start",
        "severity": "INFO",
        "displayMessage": "User login to Okta",
        "outcome": {"result": "SUCCESS"},
        "actor": {"id": "00u", "type": "User", "alternateId": "admin@okta.com", "displayName": "Admin"},
        "client": {"ipAddress": "142.126.158.61"},
    },
    ("aws_cloudtrail", "aws_cloudtrail.event"): {
        "eventID": "ct-bench-1",
        "eventTime": "2026-06-21T10:00:00Z",
        "eventName": "CreateUser",
        "eventSource": "iam.amazonaws.com",
        "awsRegion": "us-east-1",
        "sourceIPAddress": "192.0.2.0",
        "userAgent": "aws-cli/2.13.5",
        "userIdentity": {
            "type": "IAMUser", "principalId": "AIDA", "arn": "arn:aws:iam::888:user/Mary",
            "accountId": "888", "userName": "Mary",
        },
        "recipientAccountId": "888",
        "readOnly": False,
    },
    # CloudWatch Logs: shape do FilteredLogEvent JÁ enriquecido pelo collector
    # (logGroupName/awsRegion/awsAccountId/eventTime) — é o que chega ao engine.
    ("aws_cloudwatch", "aws_cloudwatch.event"): {
        "eventId": "31132629274945519779805322857203735586714454643391594505",
        "timestamp": 1782036000000,
        "ingestionTime": 1782036000500,
        "message": (
            '{"level":"ERROR","eventName":"PutItem","user":"mary",'
            '"sourceIPAddress":"192.0.2.10","errorCode":"Throttled"}'
        ),
        "logStreamName": "2026/06/21/[$LATEST]abc123",
        "logGroupName": "/aws/lambda/minha-funcao",
        "awsRegion": "us-east-1",
        "awsAccountId": "888",
        "eventTime": "2026-06-21T10:00:00.000Z",
    },
    # AWS WAF: registro da web ACL como o coletor emite (S3 ou CloudWatch), com o
    # bloco ``centralops`` de origem.
    ("aws_waf", "aws_waf.event"): {
        "timestamp": 1782036000000,
        "formatVersion": 1,
        "webaclId": "arn:aws:wafv2:us-east-1:888:regional/webacl/site/abc",
        "terminatingRuleId": "AWS-AWSManagedRulesSQLiRuleSet",
        "terminatingRuleType": "MANAGED_RULE_GROUP",
        "action": "BLOCK",
        "terminatingRuleMatchDetails": [
            {"conditionType": "SQL_INJECTION", "location": "QUERY_STRING", "matchedData": ["1", "OR", "1"]}
        ],
        "httpSourceName": "ALB",
        "httpSourceId": "888-app/site/50dc6c495c0c9188",
        "ruleGroupList": [
            {"ruleGroupId": "AWS#AWSManagedRulesSQLiRuleSet",
             "terminatingRule": {"ruleId": "SQLi_QUERYARGUMENTS", "action": "BLOCK"}}
        ],
        "rateBasedRuleList": [],
        "nonTerminatingMatchingRules": [],
        "httpRequest": {
            "clientIp": "192.0.2.10", "country": "BR",
            "headers": [{"name": "Host", "value": "site.exemplo.com"},
                        {"name": "User-Agent", "value": "sqlmap/1.7"}],
            "uri": "/login", "args": "id=1%20OR%201=1", "httpVersion": "HTTP/1.1",
            "httpMethod": "GET", "requestId": "1-6510d2f1-3c5e2a1b4d6f7e8a9b0c1d2e",
        },
        "labels": [{"name": "awswaf:managed:aws:sql-database:SQLi_QueryArguments"}],
        "ja4Fingerprint": "t13d1516h2_8daaf6152771_02713d6af862",
        "centralops": {"source": "s3", "region": "us-east-1", "accountId": "888"},
    },
    # Achados AWS (Security Hub em ASFF; GuardDuty nativo) — como o coletor emite.
    ("aws_securityhub", "aws_securityhub.finding"): {'SchemaVersion': '2018-10-08', 'Id': 'arn:aws:guardduty:us-east-1:111122223333:detector/abc/finding/def', 'ProductArn': 'arn:aws:securityhub:us-east-1::product/aws/guardduty', 'ProductName': 'GuardDuty', 'CompanyName': 'Amazon', 'Region': 'us-east-1', 'GeneratorId': 'arn:aws:guardduty:us-east-1:111122223333:detector/abc', 'AwsAccountId': '111122223333', 'Types': ['TTPs/Initial Access/UnauthorizedAccess:EC2-SSHBruteForce'], 'FirstObservedAt': '2026-11-09T09:00:00.000Z', 'LastObservedAt': '2026-11-09T10:00:00.000Z', 'CreatedAt': '2026-11-09T09:05:00.000Z', 'UpdatedAt': '2026-11-09T10:05:00.000Z', 'Severity': {'Label': 'HIGH', 'Normalized': 70}, 'Title': 'SSH brute force contra i-0abc', 'Description': '198.51.100.7 tenta SSH em i-0abc.', 'Resources': [{'Type': 'AwsEc2Instance', 'Id': 'arn:aws:ec2:us-east-1:111122223333:instance/i-0abc', 'Region': 'us-east-1'}], 'Workflow': {'Status': 'NEW'}, 'RecordState': 'ACTIVE', 'Remediation': {'Recommendation': {'Text': 'Restrinja a porta 22.', 'Url': 'https://docs.aws.amazon.com/guardduty/'}}},
    ("aws_guardduty", "aws_guardduty.finding"): {'AccountId': '111122223333', 'Arn': 'arn:aws:guardduty:us-east-1:111122223333:detector/abc/finding/def', 'CreatedAt': '2026-11-09T09:05:00.000Z', 'Description': 'A API ListBuckets foi chamada de um IP de saída Tor.', 'Id': 'def', 'Partition': 'aws', 'Region': 'us-east-1', 'Resource': {'ResourceType': 'AccessKey', 'AccessKeyDetails': {'AccessKeyId': 'ASIAEXAMPLE', 'PrincipalId': 'AROAEXAMPLE', 'UserName': 'deploy-bot', 'UserType': 'AssumedRole'}}, 'SchemaVersion': '2.0', 'Service': {'Action': {'ActionType': 'AWS_API_CALL', 'AwsApiCallAction': {'Api': 'ListBuckets', 'ServiceName': 's3.amazonaws.com', 'CallerType': 'Remote IP', 'RemoteIpDetails': {'IpAddressV4': '198.51.100.7', 'Country': {'CountryCode': 'NL'}}}}, 'Archived': False, 'Count': 3, 'DetectorId': 'abc', 'EventFirstSeen': '2026-11-09T09:00:00.000Z', 'EventLastSeen': '2026-11-09T10:00:00.000Z', 'ServiceName': 'guardduty'}, 'Severity': 8, 'Title': 'Chamada de API a partir de nó Tor', 'Type': 'UnauthorizedAccess:IAMUser/TorIPCaller', 'UpdatedAt': '2026-11-09T10:05:00.000Z'},
    # Google Cloud via Pub/Sub — o LogEntry já decodificado (é o que o coletor emite).
    ("gcp_pubsub", "gcp.audit"): _gcp.SET_IAM_POLICY,
    ("gcp_pubsub", "gcp.gke_audit"): _gcp.GKE_EXEC,
    ("gcp_pubsub", "gcp.cloudsql_mysql"): _gcp.MYSQL_GRANT,
    # Azure — o objeto que o coletor emite (EventData do ARM / registro do Event Hub).
    ("azure", "azure.activity"): _azure.ROLE_ASSIGNMENT,
    ("azure", "azure.entra"): _azure.SIGNIN_FAILED_RISKY,
    ("azure", "azure.resource"): _azure.KEYVAULT_SECRET_GET,
    # SaaS — o objeto que cada coletor emite (Akamai já com attackData decodificado,
    # Workspace com events[] explodido, M365 com ClientIPNormalized).
    ("akamai", "akamai.siem"): _akamai.XSS_DENY,
    # Cloudflare — a linha de firewallEventsAdaptive que o coletor emite (com zoneTag).
    ("cloudflare", "cloudflare.security_events"): _cloudflare.BLOCK_EVENT,
    # SEGARK EDR — o item da API de coleta para SIEM, como o coletor emite.
    ("segark_edr", "segark_edr.alert"): _segark_edr.ALERT,
    ("segark_edr", "segark_edr.process_event"): _segark_edr.process_event(),
    ("segark_edr", "segark_edr.file_event"): _segark_edr.file_event(),
    ("segark_edr", "segark_edr.network_connection"): _segark_edr.network_event(),
    ("segark_edr", "segark_edr.dns_event"): _segark_edr.dns_event(),
    # Kaspersky XDR — alerta e incidente como a REST API do XDR devolve (withAffected).
    ("kaspersky_xdr", "kaspersky_xdr.alert"): _kaspersky_xdr.alert(1, _kaspersky_xdr.now()),
    ("kaspersky_xdr", "kaspersky_xdr.incident"): _kaspersky_xdr.incident(1, _kaspersky_xdr.now()),
    # Kaspersky Security Center — registro da Open API já desembrulhado, como o coletor emite.
    ("kaspersky_ksc", "kaspersky_ksc.event"): _kaspersky_ksc.virus_event(1, _kaspersky_ksc.now()),
    ("kaspersky_ksc", "kaspersky_ksc.incident"): _kaspersky_ksc.incident(1, _kaspersky_ksc.now()),
    # Vicarius vRx — registros como o coletor emite (já com vrxId/vrxTime/vrxEventKind).
    ("vicarius_vrx", "vicarius_vrx.event"): _vicarius.emitted_event(_vicarius.cve_event(1, _vicarius.now())),
    ("vicarius_vrx", "vicarius_vrx.activity"): _vicarius.emitted_activity(_vicarius.task_event(1, _vicarius.now())),
    ("vicarius_vrx", "vicarius_vrx.asset"): _vicarius.emitted_asset(_vicarius.asset(1)),
    ("google_workspace", "google_workspace.activity"): _gws.LOGIN_FAILURE,
    ("google_workspace", "google_workspace.alert"): _gws.SUSPICIOUS_LOGIN_ALERT,
    ("microsoft_365", "microsoft_365.audit"): _m365.USER_LOGGED_IN,
    ("microsoft_365", "microsoft_365.dlp"): _m365.DLP_RULE_MATCH,
    ("wazuh", "wazuh.detection"): {
        "timestamp": "2026-06-21T10:00:00Z",
        "id": "1700000000.123",
        "rule": {"level": 7, "description": "Multiple failed logins", "groups": ["authentication_failed"]},
        "agent": {"id": "001", "name": "host-a", "ip": "10.0.0.5"},
        "data": {"srcip": "1.2.3.4", "srcuser": "root"},
        "location": "/var/log/auth.log",
    },
    # Fontes push/ingest — amostras sintéticas para o benchmark.
    ("fortinet_fortigate", "fortinet_fortigate.traffic"): {
        "timestamp": "2026-06-21T10:00:00Z",
        "devname": "FGT-EDGE-01",
        "logid": "0000000013",
        "type": "traffic",
        "subtype": "forward",
        "level": "notice",
        "srcip": "10.0.0.5",
        "srcport": 51514,
        "dstip": "8.8.8.8",
        "dstport": 443,
        "proto": 6,
        "action": "accept",
        "service": "HTTPS",
        "app": "HTTPS.BROWSER",
        "sentbyte": 1024,
        "rcvdbyte": 4096,
        "srcintf": "lan",
        "dstintf": "wan1",
        "user": "alice",
    },
    ("windows_event_log", "windows_event_log.security"): {
        "TimeCreated": "2026-06-21T10:00:00Z",
        "EventID": 4624,
        "Channel": "Security",
        "Provider": "Microsoft-Windows-Security-Auditing",
        "Level": "Information",
        "Computer": "WIN-DC-01",
        "Message": "An account was successfully logged on.",
        "TargetUserName": "alice",
        "TargetDomainName": "ACME",
        "IpAddress": "10.0.0.5",
        "IpPort": "51514",
        "LogonType": "3",
    },
    # Veeam B&R: sessão de job do ``GET /api/v1/sessions`` (envelope data[]).
    ("veeam", "veeam.session"): {
        "id": "sess-bench-1",
        "name": "Daily Backup - SQL",
        "jobId": "9c1f0f2e-0000-4000-8000-000000000001",
        "sessionType": "BackupJob",
        "state": "Stopped",
        "creationTime": "2026-07-18T02:00:00.000Z",
        "endTime": "2026-07-18T02:14:31.000Z",
        "progressPercent": 100,
        "usn": 4711,
        "resourceId": "1c0e0000-0000-4000-8000-00000000000a",
        "resourceReference": "/api/v1/jobs/9c1f0f2e-0000-4000-8000-000000000001",
        "result": {"result": "Success", "message": "", "isCanceled": False},
    },
}


# AWS via Firehose: o decodificador do recebimento entrega o MESMO registro da
# integração de pull, então a amostra é a mesma.
for _firehose_type, _pull_key in {
    "aws_firehose.waf": ("aws_waf", "aws_waf.event"),
    "aws_firehose.cloudtrail": ("aws_cloudtrail", "aws_cloudtrail.event"),
    "aws_firehose.guardduty": ("aws_guardduty", "aws_guardduty.finding"),
    "aws_firehose.securityhub": ("aws_securityhub", "aws_securityhub.finding"),
    "aws_firehose.cloudwatch_logs": ("aws_cloudwatch", "aws_cloudwatch.event"),
}.items():
    _FIXTURES[("aws_firehose", _firehose_type)] = _FIXTURES[_pull_key]

# CloudTrail pelo Event history: o mesmo registro do bucket.
_FIXTURES[("aws_cloudtrail_lookup", "aws_cloudtrail_lookup.event")] = _FIXTURES[
    ("aws_cloudtrail", "aws_cloudtrail.event")
]

_ITERATIONS = 1000  # eventos por benchmark
_REGRESSION_CEILING_US = 50_000  # 50ms/evento — sinal de bug grave


@pytest.mark.parametrize("vendor,event_type", list(DEFAULT_MAPPING_FILES.keys()))
def test_normalize_throughput_baseline(vendor, event_type, capsys) -> None:
    raw = _FIXTURES[(vendor, event_type)]
    rules = load_default_rules(vendor, event_type)
    compiled = compile_rules(rules)
    ctx = EnvelopeContext(
        vendor=vendor,
        integration_id=1,
        customer_id=42,
        stream=event_type.split(".", 1)[1],
        event_type=event_type,
        mapping_version_id="bench",
    )

    # Warmup — primeira chamada inclui caches misses e JIT-y stuff.
    for _ in range(50):
        applied = apply_compiled(compiled, raw)
        build_envelope(raw, applied.output, ctx)

    durations: list[float] = []
    for _ in range(_ITERATIONS):
        start = time.perf_counter()
        applied = apply_compiled(compiled, raw)
        build_envelope(raw, applied.output, ctx)
        durations.append(time.perf_counter() - start)

    avg_us = mean(durations) * 1_000_000
    # Print no stdout pra registrar baseline em CI logs.
    with capsys.disabled():
        print(
            f"\n[bench] {vendor}/{event_type}: "
            f"avg={avg_us:.1f}µs/evt over {_ITERATIONS} iters"
        )

    # Hard ceiling — só dispara em regressão patológica.
    assert avg_us < _REGRESSION_CEILING_US, (
        f"normalize regrediu para {avg_us:.0f}µs/evt — "
        f"investigar antes de fazer merge"
    )
