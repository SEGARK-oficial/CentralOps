"""O alerta da Microsoft que chega pela Sophos leva a conta e o IP para o OCSF.

A Sophos entrega o alerta do Graph (``alerts_v2``) inteiro, como texto, em ``rawData.raw``. Valores inventados."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ..normalize import defaults
from ..normalize.defaults import load_default_rules
from ..normalize.engine import apply_compiled, compile_rules
from ..normalize.ocsf.validator import get_registry, structural_gate

RULES = compile_rules(load_default_rules("sophos", "sophos.detection"))


def _user(name, **given):
    account = {"accountName": name, "domainName": None, "userSid": None, "azureAdUserId": None,
               "userPrincipalName": f"{name}@corp.example", **given}
    return {"@odata.type": "#microsoft.graph.security.userEvidence", "roles": [], "userAccount": account}


def _ip(address):
    return {"@odata.type": "#microsoft.graph.security.ipEvidence", "roles": [], "ipAddress": address}


def _norm(evidence, **extra):
    raw = {"id": "d-1", "time": "2026-12-30T12:00:00Z", "sensorGeneratedAt": "2026-12-30T11:59:00Z", "severity": 7,
           "detectionRule": "XDR-microsoft-security-alerts-v2-example", "ruleDescription": "Example",
           "sensor": {"id": "s-1", "type": "cloud", "source": "Microsoft"},
           "rawData": {"raw": json.dumps({"title": "Example", "evidence": evidence}), **extra}}
    return apply_compiled(RULES, raw).output["normalized"]


def _values(norm, name):
    return [o["value"] for o in norm["observables"] if o["name"] == name]


def test_one_account_and_one_address():
    norm = _norm([_user("ana", domainName="corp.example", userSid="S-1-5-21-1-2-3-1001"), _ip("203.0.113.9")])
    assert norm["user"] == {"name": "ana", "domain": "corp.example", "uid": "S-1-5-21-1-2-3-1001",
                            "email_addr": "ana@corp.example"}
    assert _values(norm, "user.name") == ["ana"] and _values(norm, "user.email_addr") == ["ana@corp.example"]
    assert _values(norm, "ip_address") == ["203.0.113.9"]
    assert structural_gate(norm, get_registry()).valid


def test_the_side_of_the_account_and_of_the_address_is_not_invented():
    norm = _norm([_user("ana"), _ip("203.0.113.9")])
    assert (norm.get("actor") or {}).get("user", {}).get("name") is None
    assert (norm.get("src_endpoint") or {}).get("ip") is None


def test_with_several_accounts_none_is_chosen_and_all_are_observables():
    norm = _norm([_user("ana"), _user("rui"), _ip("203.0.113.9"), _ip("198.51.100.7")])
    assert "user" not in norm
    assert _values(norm, "user.name") == ["ana", "rui"]
    assert _values(norm, "ip_address") == ["203.0.113.9", "198.51.100.7"]


def test_a_huge_alert_has_a_ceiling():
    norm = _norm([_user(f"u{n}") for n in range(300)] + [_ip(f"10.0.{n // 250}.{n % 250}") for n in range(300)])
    assert len(_values(norm, "user.name")) == 25 and len(_values(norm, "ip_address")) == 50


def test_the_values_of_the_sophos_event_stay_next_to_those_of_microsoft():
    norm = _norm([_ip("203.0.113.9")], meta_hostname="ws-207", sha256="ab" * 32)
    assert _values(norm, "device.hostname") == ["ws-207"] and _values(norm, "process.file.hash.sha256") == ["ab" * 32]
    assert _values(norm, "ip_address") == ["203.0.113.9"]


def test_a_very_long_command_line_is_not_repeated_as_an_observable():
    """Repetida, ela levava o evento para além dos 64 KB que o Wazuh aceita numa mensagem."""
    norm = _norm([], cmdline="a" * 4096, parent_cmdline="b" * 4097)
    assert _values(norm, "process.cmd_line") == ["a" * 4096] and not _values(norm, "process.parent_process.cmd_line")
    assert norm["process"]["parent_process"]["cmd_line"] == "b" * 4097


@pytest.mark.parametrize("evidence", [None, [], [{}], [{"userAccount": None}], [{"userAccount": {}}],
                                      [{"userAccount": {"accountName": "ana"}}], [{"ipAddress": None}]])
def test_a_poor_evidence_never_drops_the_event(evidence):
    assert _norm(evidence)["finding_info"]["uid"] == "d-1"


@pytest.mark.parametrize("file", sorted(Path(defaults.__file__).parent.glob("*.json")), ids=lambda f: f.stem)
def test_no_default_builds_the_same_list_twice(file):
    """A segunda regra de lista sobre o mesmo alvo apaga a primeira: o motor grava, não soma."""
    given = json.loads(file.read_text(encoding="utf-8"))
    rules = given["rules"] if isinstance(given, dict) else given
    targets = [r["target"] for r in rules if r.get("kind") == "array_builder"]
    assert len(targets) == len(set(targets))
