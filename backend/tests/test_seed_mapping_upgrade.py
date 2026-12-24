"""Correção de mapping de fábrica em instalação existente: só chega a quem não mexeu."""
from __future__ import annotations

import os

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")

import json
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.collectors.normalize.defaults import load_default_rules
from backend.app.collectors.normalize.engine import compile_rules
from backend.app.db import database, models

OLD = {"preprocess": [], "rules": [{"target": "normalized.class_uid", "const": 3002}]}
OKTA = ("okta", "okta.system_log")


@pytest.fixture()
def env(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/seed.db")
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as s:
        s.add(models.MappingDefinition(id="d", vendor=OKTA[0], event_type=OKTA[1], ocsf_class_uid=3002))
        s.commit()
    _version(Session, 1, OLD, "Initial seed")
    yield engine, Session
    engine.dispose()


def _version(Session, n, rules, message, current=True):
    with Session() as s:
        s.add(models.MappingVersion(
            id=f"v{n}", definition_id="d", version_number=n, rules=json.dumps(rules), commit_message=message,
        ))
        s.flush()
        if current:
            s.get(models.MappingDefinition, "d").current_version_id = f"v{n}"
        s.commit()


def _upgrade(engine, Session) -> bool:
    with Session() as s:
        current = s.get(models.MappingDefinition, "d").current_version_id
    with engine.begin() as conn:
        return database._upgrade_untouched_seed(conn, "d", current, *OKTA, datetime(2026, 12, 24))


def test_untouched_seed_gets_a_new_version_once(env):
    engine, Session = env
    assert _upgrade(engine, Session) is True
    with Session() as s:
        current = s.get(models.MappingVersion, s.get(models.MappingDefinition, "d").current_version_id)
        assert current.version_number == 2 and current.author_user_id is None
        shipped = load_default_rules(*OKTA)
        stored = json.loads(current.rules)
        assert stored["rules"] == shipped["rules"] and stored["raw_reduction"] == shipped["raw_reduction"]
        compile_rules(stored)
        assert json.loads(s.get(models.MappingVersion, "v1").rules) == OLD  # rollback possível
        audit = s.query(models.MappingAuditLog).one()
        assert (audit.action, audit.username) == ("create_version", "system")
        assert audit.mapping_version_id == current.id
    assert _upgrade(engine, Session) is False  # próximo boot não republica


def test_edited_mapping_is_never_touched(env):
    engine, Session = env
    # Autor pode virar NULL quando o usuário é apagado: a mensagem ainda diz que é edição.
    _version(Session, 2, OLD, "ajuste do time")
    assert _upgrade(engine, Session) is False


def test_rollback_is_respected(env):
    engine, Session = env
    assert _upgrade(engine, Session)
    with Session() as s:
        s.get(models.MappingDefinition, "d").current_version_id = "v1"
        s.commit()
    assert _upgrade(engine, Session) is False
    with Session() as s:
        assert s.get(models.MappingDefinition, "d").current_version_id == "v1"
