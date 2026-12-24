"""Okta System Log e Windows Security: a classe OCSF sai do TIPO do evento.

Os dois mappings gravavam todo evento como Authentication/Logon: criar um usuário,
limpar o log de auditoria ou abrir um processo chegava ao destino como "login". O
validador não acusava, porque 3002/Logon é uma identidade coerente. Aqui cada tipo
de evento tem a identidade esperada escrita à mão.
"""
from __future__ import annotations

import pytest

from backend.app.collectors.normalize.defaults import load_default_rules
from backend.app.collectors.normalize.engine import apply_compiled, compile_rules
from backend.app.collectors.normalize.ocsf.validator import validate_normalized

OKTA = compile_rules(load_default_rules("okta", "okta.system_log"))
WIN = compile_rules(load_default_rules("windows_event_log", "windows_event_log.security"))


def _run(rules, raw):
    out = apply_compiled(rules, raw, ingest_time_epoch=1_780_000_000).output["normalized"]
    verdict = validate_normalized(out)
    assert verdict.valid, (verdict.reason, out)
    return out, verdict


def _ident(out):
    assert out["type_uid"] == out["class_uid"] * 100 + out["activity_id"]
    assert out["category_uid"] == out["class_uid"] // 1000
    return out["class_uid"], out["activity_id"]


def _okta(event_type, target=None, **extra):
    return {
        "uuid": "e-1", "published": "2026-06-20T18:00:00.000Z", "eventType": event_type,
        "severity": "INFO", "displayMessage": "x",
        "actor": {"id": "00u1", "type": "User", "alternateId": "ana.silva@example.com", "displayName": "Ana Silva"},
        "client": {"ipAddress": "203.0.113.7", "userAgent": {"rawUserAgent": "UA"}},
        "outcome": {"result": "SUCCESS"}, "target": target or [], **extra,
    }


ALVO = {"id": "00u2", "type": "User", "alternateId": "bruno.lima@example.com", "displayName": "Bruno Lima"}
GRUPO = {"id": "00g1", "type": "UserGroup", "displayName": "Financeiro"}


@pytest.mark.parametrize(
    "event_type,expected",
    [
        ("user.session.start", (3002, 1)),
        ("user.authentication.auth_via_mfa", (3002, 1)),
        ("user.session.end", (3002, 2)),
        ("user.session.impersonation.initiate", (3002, 7)),
        ("policy.evaluate_sign_on", (3002, 99)),
        ("user.lifecycle.create", (3001, 1)),
        ("user.lifecycle.activate", (3001, 2)),
        ("user.account.update_password", (3001, 3)),
        ("user.account.reset_password", (3001, 4)),
        ("user.lifecycle.suspend", (3001, 5)),
        ("user.lifecycle.delete.completed", (3001, 6)),
        ("user.account.privilege.grant", (3001, 7)),
        ("user.account.privilege.revoke", (3001, 8)),
        ("user.account.lock", (3001, 9)),
        ("user.mfa.factor.activate", (3001, 10)),
        ("user.mfa.factor.reset_all", (3001, 11)),
        ("user.account.unlock", (3001, 12)),
        ("group.privilege.grant", (3006, 1)),
        ("group.user_membership.add", (3006, 3)),
        ("group.user_membership.remove", (3006, 4)),
        ("group.lifecycle.delete", (3006, 5)),
        ("group.lifecycle.create", (3006, 6)),
        ("application.lifecycle.create", (6003, 1)),
        ("policy.rule.update", (6003, 3)),
        ("system.api_token.revoke", (6003, 4)),
        ("evento.que.a.okta.ainda.vai.criar", (6003, 99)),
    ],
)
def test_okta_identity_by_event_type(event_type, expected):
    out, _ = _run(OKTA, _okta(event_type, [ALVO, GRUPO]))
    assert _ident(out) == expected
    assert out["metadata"]["event_code"] == event_type
    assert out["actor"]["user"]["name"] == "ana.silva@example.com"


def test_okta_user_is_the_one_affected():
    logon, v = _run(OKTA, _okta("user.session.start"))
    assert logon["user"]["name"] == "ana.silva@example.com" and v.missing_required == ()
    created, v = _run(OKTA, _okta("user.lifecycle.create", [ALVO]))
    assert created["user"]["name"] == "bruno.lima@example.com" and v.missing_required == ()
    # Troca da própria senha: sem alvo, a conta alterada é a do ator.
    own, _ = _run(OKTA, _okta("user.account.update_password"))
    assert own["user"]["name"] == "ana.silva@example.com"
    group, v = _run(OKTA, _okta("group.user_membership.add", [ALVO, GRUPO]))
    assert group["user"]["name"] == "bruno.lima@example.com"
    assert group["group"] == {"name": "Financeiro", "uid": "00g1"} and v.missing_required == ()
    api, v = _run(OKTA, _okta("policy.rule.update"))
    assert "user" not in api and api["api"]["operation"] == "policy.rule.update"
    assert v.missing_required == ()


def _win(event_id, flat=False, **data):
    base = {"TimeCreated": "2026-06-20T18:00:00.000Z", "Computer": "dc01.corpnet.example", "EventID": event_id}
    return {**base, **data} if flat else {**base, "EventData": data}


SUBJ = {"SubjectUserName": "ana.silva", "SubjectDomainName": "CORPNET", "SubjectUserSid": "S-1-5-21-1"}
TARGET = {"TargetUserName": "bruno.lima", "TargetDomainName": "CORPNET", "TargetUserSid": "S-1-5-21-2"}


@pytest.mark.parametrize("flat", [False, True])
@pytest.mark.parametrize("as_type", [int, str])
@pytest.mark.parametrize(
    "event_id,expected,status",
    [
        (4624, (3002, 1), 1), (4625, (3002, 1), 2), (4634, (3002, 2), 1), (4648, (3002, 1), 1),
        (4768, (3002, 3), 1), (4769, (3002, 4), 1), (4770, (3002, 5), 1), (4771, (3002, 6), 2),
        (4720, (3001, 1), 1), (4722, (3001, 2), 1), (4723, (3001, 3), 1), (4724, (3001, 4), 1),
        (4725, (3001, 5), 1), (4726, (3001, 6), 1), (4738, (3001, 99), 1), (4740, (3001, 9), 1),
        (4767, (3001, 12), 1), (4728, (3006, 3), 1), (4733, (3006, 4), 1), (4758, (3006, 5), 1),
        (4731, (3006, 6), 1), (4688, (1007, 1), 1), (4689, (1007, 2), 1), (4698, (1006, 1), 1),
        (4699, (1006, 3), 1), (4700, (1006, 4), 1), (4701, (1006, 5), 1), (4702, (1006, 2), 1),
        (1102, (1008, 1), 1), (5156, (0, 99), 0),
    ],
)
def test_windows_identity_by_event_id(event_id, expected, status, as_type, flat):
    out, _ = _run(WIN, _win(as_type(event_id), flat, **SUBJ, **TARGET))
    assert _ident(out) == expected
    assert out["status_id"] == status


def test_windows_failure_codes():
    ok, _ = _run(WIN, _win(4768, **TARGET, Status="0x0"))
    bad, _ = _run(WIN, _win(4768, **TARGET, Status="0x18"))
    assert (ok["status_id"], bad["status_id"]) == (1, 2)
    assert bad["status"] == "Failure" and bad["status_code"] == "0x18"
    ntlm, _ = _run(WIN, _win(4776, **TARGET, Status="0xc000006a"))
    assert ntlm["status_id"] == 2


def test_windows_account_and_group_roles():
    logon, v = _run(WIN, _win(4624, SubjectUserName="DC01$", **TARGET, LogonType="10", IpAddress="203.0.113.7"))
    # O ator do logon segue sendo a conta que entra: regras existentes usam o campo.
    assert logon["user"]["name"] == logon["actor"]["user"]["name"] == "bruno.lima"
    assert logon["logon_type_id"] == 10 and v.missing_required == ()

    created, v = _run(WIN, _win(4720, **SUBJ, **TARGET))
    assert created["user"]["name"] == "bruno.lima" and created["actor"]["user"]["name"] == "ana.silva"
    assert v.missing_required == ()

    added, v = _run(WIN, _win(4732, **SUBJ, TargetUserName="Administrators", TargetSid="S-1-5-32-544",
                              MemberName="-", MemberSid="S-1-5-21-2"))
    assert added["group"]["name"] == "Administrators" and added["user"]["uid"] == "S-1-5-21-2"
    assert added["actor"]["user"]["name"] == "ana.silva" and v.missing_required == ()

    cleared, _ = _run(WIN, _win(1102, **SUBJ))
    assert cleared["severity_id"] == 4 and cleared["actor"]["user"]["name"] == "ana.silva"


def test_windows_process_creation():
    out, v = _run(WIN, _win(4688, **SUBJ, NewProcessId="0x1a2c", NewProcessName="C:\\Windows\\cmd.exe",
                            CommandLine="cmd /c whoami", ProcessId="0x4", ParentProcessName="C:\\a.exe"))
    proc = out["process"]
    assert proc["pid"] == 0x1A2C and proc["file"]["path"] == "C:\\Windows\\cmd.exe"
    assert proc["cmd_line"] == "cmd /c whoami" and proc["parent_process"]["pid"] == 4
    assert v.missing_required == ()
    # PID ilegível não derruba o evento.
    broken, _ = _run(WIN, _win(4688, **SUBJ, NewProcessId="lixo"))
    assert broken["process"]["pid"] is None


def test_value_map_index_keeps_the_matching_semantics():
    """Índice de ``value_map``: sem caixa, 1ª chave vence, default só no MISS."""
    rules = compile_rules({"preprocess": [], "rules": [
        {"target": "normalized.a", "source": "a", "value_map": {"High": 4, "HIGH": 9, "x": None}, "default": 0},
        {"target": "normalized.b", "source": "a", "value_map": {"high": 1}},
    ]})

    def _ab(value):
        out = apply_compiled(rules, {"a": value}, ingest_time_epoch=1).output["normalized"]
        return out["a"], out["b"]

    assert _ab("hIgH") == (4, 1)
    assert _ab("x") == (None, "x")
    assert _ab("outro") == (0, "outro")


def test_repeated_when_runs_once_per_event_and_never_leaks_between_events():
    rules = compile_rules({"preprocess": [], "rules": [
        {"target": f"normalized.f{i}", "const": i, "when": {"equals": {"source": "a || b", "value": "x"}}}
        for i in range(3)
    ]})
    calls = []
    source = rules.rules[0].when_predicate.compiled_source

    class _Spy:
        def search(self, data):
            calls.append(1)
            return source.search(data)

    for rule in rules.rules:
        object.__setattr__(rule.when_predicate, "compiled_source", _Spy())
    hit = apply_compiled(rules, {"a": "x"}, ingest_time_epoch=1).output
    assert hit == {"normalized": {"f0": 0, "f1": 1, "f2": 2}} and len(calls) == 1
    assert apply_compiled(rules, {"a": "y"}, ingest_time_epoch=1).output == {} and len(calls) == 2
