"""Structural OCSF validator (tier-1 gate).

Covers: manifest↔classes.py consistency (single source of truth), the full
gate matrix (one case per closed-enum reason), identity arithmetic, the
out_of_scope vs unknown_class distinction, advisory required-coverage, and the
critical invariant that NO default mapping is flagged invalid.

Imports use ``backend.app.*`` (compiled .so dual-root gotcha).
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

import pytest

from backend.app.collectors.normalize.defaults import (
    DEFAULT_MAPPING_FILES,
    load_default_rules,
)
from backend.app.collectors.normalize.ocsf import (
    ALLOWED_CLASS_UIDS,
    SEVERITY_ID,
)
from backend.app.collectors.normalize.ocsf.classes import CLASS_NAMES
from backend.app.collectors.normalize.ocsf import validator as V


# ── source of truth: manifest ↔ classes.py ────────────────────────────────────

def test_manifest_matches_classes_py() -> None:
    """The vendored manifest and the hand-written ocsf/classes.py must agree, so
    the two sources of truth cannot silently drift."""
    reg = V.get_registry("1.8.0")
    assert reg.class_uids == ALLOWED_CLASS_UIDS
    for uid in reg.class_uids:
        assert reg.spec_for(uid).name == CLASS_NAMES[uid], uid
        # class_uid == category_uid * 1000 + index  (identity invariant)
        assert reg.spec_for(uid).category_uid == uid // 1000, uid


def test_validator_severity_enum_matches_ocsf() -> None:
    assert V._SEVERITY_IDS == set(SEVERITY_ID.values())


def test_registry_is_immutable_and_cached() -> None:
    assert V.get_registry("1.8.0") is V.get_registry("1.8.0")  # lru_cache
    reg = V.get_registry("1.8.0")
    assert not hasattr(reg, "__dict__")  # __slots__ → no attribute injection


# ── identity arithmetic ───────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "class_uid,activity_id,expected",
    [(2004, 1, 200401), (3002, 1, 300201), (4001, 6, 400106), (6003, 2, 600302)],
)
def test_derive_type_uid(class_uid: int, activity_id: int, expected: int) -> None:
    assert V.derive_type_uid(class_uid, activity_id) == expected


# ── gate matrix: one case per closed-enum reason ──────────────────────────────

def _valid_authn() -> dict:
    # Authentication (3002) / Logon (1) / type 300201 / medium severity
    return {
        "class_uid": 3002, "category_uid": 3, "activity_id": 1,
        "type_uid": 300201, "severity_id": 3, "time": 1_782_079_200_000,
        "user": {"name": "alice"},
    }


def test_gate_valid_event() -> None:
    r = V.validate_normalized(_valid_authn())
    assert r.valid and r.in_scope and r.reason == V.REASON_OK
    assert r.type_uid == 300201 and r.class_name == "Authentication"
    assert r.missing_required == ()


def test_gate_unknown_class_when_missing() -> None:
    # ``{"class_uid": 0}`` NÃO entra aqui: 0 é o Base Event do OCSF (classe legítima,
    # vendorizada no manifesto). O guard de "mapping esqueceu o class_uid" continua
    # intacto — ausente/None/str/bool são pegos por ``_is_ocsf_int`` e negativos por
    # ``class_uid < 0``. Ver test_gate_base_event_is_a_valid_vendored_class abaixo.
    for bad in ({}, {"class_uid": None}, {"class_uid": -5}, {"class_uid": "3002"}, {"class_uid": True}):
        r = V.validate_normalized(bad)
        assert not r.valid and r.in_scope and r.reason == V.REASON_UNKNOWN_CLASS, bad


def test_gate_base_event_is_a_valid_vendored_class() -> None:
    """class_uid 0 (Base Event) é o fallback OFICIAL do OCSF quando não há classe
    específica para o payload (ex.: transporte de log heterogêneo do CloudWatch).
    Regressão: o gate rejeitava 0 por truthiness (``class_uid <= 0``), o que tornava
    impossível emitir Base Event de forma conforme."""
    r = V.validate_normalized({
        "class_uid": 0, "category_uid": 0, "activity_id": 0, "type_uid": 0,
        "severity_id": 1, "time": 1782079200000, "metadata": {"version": "1.8.0"},
    })
    assert r.valid and r.in_scope, r


def test_gate_out_of_scope_for_unvendored_class() -> None:
    # 1004 (Memory Activity) is a real OCSF class we do not vendor → graceful.
    r = V.validate_normalized({"class_uid": 1004, "category_uid": 1, "activity_id": 1, "type_uid": 100401, "severity_id": 1})
    assert not r.in_scope and r.reason == V.REASON_OUT_OF_SCOPE and not r.valid


def test_gate_category_mismatch() -> None:
    ev = _valid_authn() | {"category_uid": 9}
    r = V.validate_normalized(ev)
    assert not r.valid and r.reason == V.REASON_CATEGORY_MISMATCH


def test_gate_bad_severity() -> None:
    for bad in (7, -1, None, 100):
        r = V.validate_normalized(_valid_authn() | {"severity_id": bad})
        assert not r.valid and r.reason == V.REASON_BAD_SEVERITY_ID, bad


def test_gate_bad_activity_id() -> None:
    r = V.validate_normalized(_valid_authn() | {"activity_id": 50, "type_uid": 300250})
    assert not r.valid and r.reason == V.REASON_BAD_ACTIVITY_ID


def test_gate_type_uid_mismatch() -> None:
    r = V.validate_normalized(_valid_authn() | {"type_uid": 999999})
    assert not r.valid and r.reason == V.REASON_TYPE_UID_MISMATCH


def test_gate_status_id_conditional() -> None:
    # absent status_id is fine
    assert V.validate_normalized(_valid_authn()).valid
    # present-and-valid (Success=1) is fine
    assert V.validate_normalized(_valid_authn() | {"status_id": 1}).valid
    # present-and-invalid fails
    r = V.validate_normalized(_valid_authn() | {"status_id": 88})
    assert not r.valid and r.reason == V.REASON_BAD_STATUS_ID


def test_gate_required_coverage_is_advisory_not_fatal() -> None:
    # 3002 requires 'user' (content). Missing it must NOT flip valid,
    # only surface in missing_required.
    ev = _valid_authn()
    del ev["user"]
    r = V.validate_normalized(ev)
    assert r.valid, "missing content-required must not fail the event"
    assert "user" in r.missing_required


@pytest.mark.parametrize(
    "field,badvalue,reason",
    [
        ("class_uid", [1], V.REASON_UNKNOWN_CLASS),
        ("severity_id", {}, V.REASON_BAD_SEVERITY_ID),
        ("severity_id", "high", V.REASON_BAD_SEVERITY_ID),
        ("activity_id", [1], V.REASON_BAD_ACTIVITY_ID),
        ("status_id", [1], V.REASON_BAD_STATUS_ID),
    ],
)
def test_gate_is_type_safe_never_crashes(field, badvalue, reason) -> None:
    """A malformed mapping output where an enum field is a non-int / unhashable
    value must be flagged INVALID, never crash (``x in frozenset`` raises TypeError
    on an unhashable value — and this gate runs on the hot path). Regression: an
    E2E mapping save 500'd on exactly this."""
    ev = {"class_uid": 2004, "category_uid": 2, "activity_id": 1, "type_uid": 200401,
          "severity_id": 3, "status_id": 1, field: badvalue}
    r = V.validate_normalized(ev)
    assert not r.valid and r.reason == reason


@pytest.mark.parametrize(
    "bad",
    [None, True, "ontem", "1782079200000", 1_782_079_200.5,
     1_782_079_200,              # segundos
     1_782_079_200_000_000,      # microssegundos
     1_782_079_200_000_000_000,  # nanossegundos
     0, -1, [1], {}],
)
def test_gate_time_must_be_epoch_millis(bad) -> None:
    r = V.validate_normalized(_valid_authn() | {"time": bad})
    assert not r.valid and r.in_scope and r.reason == V.REASON_BAD_TIME


def test_gate_time_is_mandatory() -> None:
    ev = _valid_authn()
    del ev["time"]
    assert V.validate_normalized(ev).reason == V.REASON_BAD_TIME


@pytest.mark.parametrize(
    "field,bad",
    [("src_endpoint", "203.0.113.7"), ("user", 123), ("actor", ["x"]), ("metadata", "1.8.0"),
     ("process", True), ("observables", {"name": "x"}), ("observables", "x"),
     ("vulnerabilities", {}), ("message", {"a": 1}), ("status", 1)],
)
def test_gate_basic_types(field, bad) -> None:
    r = V.validate_normalized(_valid_authn() | {field: bad})
    assert not r.valid and r.reason == V.REASON_BAD_TYPE
    # O engine CML grava null em campo opcional: ausente, não erro de tipo.
    if field != "user":
        assert V.validate_normalized(_valid_authn() | {field: None}).valid


def test_bool_is_not_a_valid_ocsf_int() -> None:
    # bool is an int subclass; True must NOT satisfy severity_id==1 silently.
    r = V.validate_normalized(
        {"class_uid": 3002, "category_uid": 3, "activity_id": 1, "type_uid": 300201, "severity_id": True}
    )
    assert not r.valid and r.reason == V.REASON_BAD_SEVERITY_ID


def test_all_reasons_are_in_the_closed_enum() -> None:
    samples = [{}, {"class_uid": 1001}, _valid_authn() | {"category_uid": 9},
               _valid_authn() | {"severity_id": 7}, _valid_authn() | {"type_uid": 1}, _valid_authn()]
    for ev in samples:
        assert V.validate_normalized(ev).reason in V.OCSF_REASONS


def test_reason_constants_never_carry_a_value() -> None:
    """reason is a metric label + wire tag → must be a static token, never an
    interpolated event value (anti-PII, bounded cardinality)."""
    for reason in V.OCSF_REASONS:
        assert re.fullmatch(r"[a-z_]+", reason), reason


# ── the guarantee: no default mapping is structurally invalid ──────────

#: Campos que compõem a identidade estrutural OCSF do evento.
_IDENTIDADE = ("class_uid", "category_uid", "type_uid", "activity_id", "severity_id")


def _identidades_alcancaveis(dsl: object) -> dict[str, dict]:
    """Uma identidade POR RAMO que o mapping consegue emitir, não só a constante.

    A versão anterior lia apenas ``const``. Um mapping que decide a classe por
    evento (``source`` + ``value_map``) não tem ``const`` nenhum, então a
    identidade saía vazia, o validador respondia ``unknown_class`` e o teste
    reprovava — sem que houvesse nada de errado com o mapping. O incentivo era
    contornar o guard, e quem contornasse levaria junto a única checagem de que
    ligar a validação OCSF não quarentena o stream inteiro.

    Agora cada chave do ``value_map`` vira um ramo próprio, mais o ramo do miss
    (``default``). Um mapping com 7 grupos é validado 8 vezes, e a divergência
    entre mapas paralelos — ``class_uid`` conhece um grupo que ``type_uid`` não
    conhece — aparece como identidade inválida naquele ramo específico.
    """
    rules = dsl.get("rules") if isinstance(dsl, dict) else dsl
    consts: dict = {}
    mapeadas: dict[str, dict] = {}
    defaults: dict = {}

    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        tgt = rule.get("target", "")
        if not tgt.startswith("normalized."):
            continue
        campo = tgt[len("normalized."):]
        if "const" in rule:
            consts[campo] = rule["const"]
            continue
        if campo not in _IDENTIDADE:
            continue
        if rule.get("value_map"):
            mapeadas[campo] = dict(rule["value_map"])
        if rule.get("default") is not None:
            defaults[campo] = rule["default"]

    if not mapeadas:
        return {"const": consts}

    ramos: dict[str, dict] = {}
    for chave in sorted({k for m in mapeadas.values() for k in m}):
        ident = dict(consts)
        for campo, mapa in mapeadas.items():
            # Chave ausente NESTE mapa cai no default dele — é exatamente o que
            # o motor faz em runtime, e é assim que a divergência vira erro.
            valor = mapa.get(chave, defaults.get(campo))
            if valor is not None:
                ident[campo] = valor
        ramos[chave] = ident
    ramos["<miss>"] = {**consts, **defaults}
    return ramos


@pytest.mark.parametrize("vendor,event_type", sorted(DEFAULT_MAPPING_FILES))
def test_no_default_mapping_is_structurally_invalid(vendor: str, event_type: str) -> None:
    """Every seeded default mapping's emitted OCSF identity must pass the structural
    gate — i.e. turning validation ON would quarantine ZERO defaults.

    Checks EVERY reachable branch, not just the constant one: a mapping that
    routes class per event is valid on one branch and can be broken on another.
    """
    ramos = _identidades_alcancaveis(load_default_rules(vendor, event_type))
    assert ramos, f"{vendor}/{event_type}: mapping sem identidade alcançável"
    for nome, ident in ramos.items():
        # severity_id is 'src'-mapped on some vendors (resolved at runtime); inject a
        # valid runtime value so the test isolates the IDENTITY invariants.
        ident.setdefault("severity_id", 1)
        ident.setdefault("time", 1_782_079_200_000)  # idem: vem do evento
        r = V.validate_normalized(ident)
        assert r.valid, f"{vendor}/{event_type} ramo {nome} → {r.reason} (identity {ident})"


# ── manifest hygiene ──────────────────────────────────────────────────────────

def test_pipeline_hook_delegates_the_drop_decision_to_policy() -> None:
    """The hot-path drop/keep decision must go through ``ocsf_policy.decide`` (which
    is exhaustively unit-tested) rather than ad-hoc branching, so the tag_and_pass=
    never-drop invariant lives in one tested place. Guards against a future edit
    re-inlining the decision with a wrong ``continue``.

    Source-level guard: it inspects ``pipeline.py``. In the Cython-compiled image the
    module ships as a ``.so`` with no ``.py`` source, so there is nothing to inspect —
    skip there (the guard still runs on every non-compiled dev/CI sweep)."""
    src_path = Path(__file__).resolve().parents[2] / "collectors" / "pipeline.py"
    if not src_path.exists():
        pytest.skip("pipeline.py source absent (compiled .so image) — nothing to inspect")
    src = src_path.read_text("utf-8")
    marker = "validação OCSF (structural gate"
    assert marker in src, "OCSF hook missing from pipeline.py"
    start = src.index(marker)
    end = src.index("customer_id obrigatório", start)
    block = src[start:end]
    assert "settings.OCSF_VALIDATION_ENABLED" in block, "hook must be flag-guarded"
    assert "ocsf_policy.decide(" in block, "hook must delegate the action to decide()"


def test_manifest_activity_and_type_uid_identity_hold() -> None:
    """For every class, 0/99 are present and type_uid==class*100+activity is derivable."""
    # Anchor via o pacote do próprio validator (root-agnóstico — ver validator.load).
    raw = json.loads(
        resources.files(V.__package__)
        .joinpath("schemas", "1.8.0", "manifest.json")
        .read_text("utf-8")
    )
    for uid_str, entry in raw["classes"].items():
        acts = {int(k) for k in entry["activity_ids"]}
        assert 0 in acts and 99 in acts, uid_str  # Unknown + Other always present
        assert int(uid_str) // 1000 == entry["category_uid"], uid_str
