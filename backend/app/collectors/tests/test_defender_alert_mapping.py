"""O alerta do Defender leva para o OCSF quem, onde e o quê: host, conta, processo, pai, arquivo, hash, IP e URL.

Tudo isso vem na lista ``evidence``. O mapping padrão a ignorava e ainda punha no ator o analista a quem o alerta foi
atribuído (``assignedTo``)."""

from __future__ import annotations

import pytest

from ..normalize.defaults import load_default_rules
from ..normalize.engine import apply_compiled, compile_rules
from ..normalize.ocsf.validator import get_registry, structural_gate
from ._defender_fixtures import alert, evidence

RULES = compile_rules(load_default_rules("microsoft_defender", "defender.alert"))
BAD_SHA = "8963a19fb992ad9a76576c5638fd68292cffb9aaac29eb8285f9abf6196a7dec"


def _norm(raw):
    return apply_compiled(RULES, raw).output["normalized"]


def _values(norm, name):
    return [o["value"] for o in norm["observables"] if o["name"] == name]


def test_the_device_of_the_alert():
    device = _norm(alert())["device"]
    assert device["hostname"] == "ws-207.corp.example"
    assert device["uid"] == "73e7e2de709dff64ef64b1d0c30e67fab63279db"
    assert device["ip"] == "10.0.4.207", "nem loopback nem link-local"
    assert device["os"]["name"] == "Windows11"


def test_a_device_without_a_dns_name_goes_by_its_short_one():
    [device] = evidence("device")
    norm = _norm(alert(evidence=[{**device, "deviceDnsName": None}]))
    assert norm["device"]["hostname"] == "ws-207"


def test_the_process_is_the_one_the_defender_found_malicious():
    norm = _norm(alert())
    process = norm["process"]
    assert (process["name"], process["pid"]) == ("MsSense.exe", 4781)
    assert process["cmd_line"].endswith("-enc AAAA")
    assert process["file"]["path"] == "C:\\Users\\maria\\AppData\\Local\\Temp\\MsSense.exe", "pasta e nome"
    assert [(h["algorithm"], h["value"][:8]) for h in process["file"]["hashes"]] == [
        ("SHA-256", BAD_SHA[:8]), ("SHA-1", "5f1e8ace")], "sem o MD5, que veio vazio"
    assert process["created_time"] == 1798462627732
    parent = process["parent_process"]
    assert (parent["pid"], parent["name"], parent["file"]["path"]) == (4780, "explorer.exe", "C:\\Windows\\explorer.exe")


def test_without_a_verdict_it_is_the_first_process():
    first, second = evidence("process")
    norm = _norm(alert(evidence=[first, {**second, "verdict": "unknown"}]))
    assert norm["process"]["name"] == "explorer.exe" and norm["actor"]["user"]["name"] == "SYSTEM"


def test_the_actor_is_the_account_of_the_process_and_never_the_analyst():
    norm = _norm(alert())
    assert norm["actor"]["user"] == {"name": "maria", "domain": "CORP", "uid": "S-1-5-21-1-2-3-1001"}
    assert norm["assignee"]["name"] == "analyst@soc.example"
    assert "user" not in _norm(alert(evidence=[])).get("actor", {})


def test_an_alert_with_only_an_account_has_an_actor():
    account = {"accountName": None, "domainName": None, "userSid": None, "userPrincipalName": "ana@corp.example"}
    norm = _norm(alert(evidence=[{"@odata.type": "#microsoft.graph.security.userEvidence", "userAccount": account}]))
    assert norm["actor"]["user"] == {"name": "ana@corp.example"} and "process" not in norm


def test_the_file_and_its_hashes():
    file = _norm(alert())["file"]
    assert file["path"] == "C:\\Users\\maria\\AppData\\Local\\Temp\\MsSense.exe", "o nome não entra duas vezes"
    assert [h["algorithm_id"] for h in file["hashes"]] == [3, 2, 1]


def test_a_path_of_linux_keeps_its_separator():
    [file] = evidence("file")
    file["fileDetails"].update(fileName="x", filePath="/tmp")
    assert _norm(alert(evidence=[file]))["file"]["path"] == "/tmp/x"


def test_an_address_only_has_a_side_when_the_defender_says_it():
    norm = _norm(alert())
    assert norm["dst_endpoint"]["ip"] == "198.51.100.23" and "src_endpoint" not in norm
    assert _values(norm, "ip_address") == ["198.51.100.23", "10.0.4.9"]
    c2, unknown = evidence("ip")
    norm = _norm(alert(evidence=[{**unknown, "roles": None}, {**c2, "roles": ["attacker"]}]))
    assert norm["src_endpoint"]["ip"] == "198.51.100.23" and "dst_endpoint" not in norm


def test_the_observables_have_every_hash_of_the_alert():
    norm = _norm(alert())
    assert BAD_SHA in _values(norm, "process.file.hash.sha256") and len(_values(norm, "process.file.hash.sha256")) == 2
    assert _values(norm, "url.url_string") == ["https://evil.example/a.exe"]


def test_what_the_product_did_and_the_threat():
    norm = _norm(alert())
    assert norm["malware"][0]["name"] == "Trojan:Win32/Example.A"
    assert norm["unmapped"]["defender"]["detection_status"] == "prevented"
    assert norm["finding_info"]["attacks"][0]["sub_technique"]["uid"] == "T1564.001"
    assert norm["metadata"]["correlation_uid"] == "28282"


@pytest.mark.parametrize("given", [None, [], [{}], [{"@odata.type": "#microsoft.graph.security.mailboxEvidence"}],
                                   [{"imageFile": {}, "userAccount": None}], [{"fileDetails": {"fileName": "a.exe"}}],
                                   [{"ipAddress": "10.0.0.1"}], [{"deviceDnsName": "a", "ipInterfaces": None}]])
def test_an_evidence_that_is_missing_or_poor_never_drops_the_alert(given):
    raw = alert(evidence=given)
    if given is None:
        del raw["evidence"]
    norm = _norm(raw)
    assert norm["finding_info"]["uid"] == raw["id"] and structural_gate(norm, get_registry()).valid


def test_the_whole_alert_is_valid_ocsf():
    assert structural_gate(_norm(alert()), get_registry()).valid
