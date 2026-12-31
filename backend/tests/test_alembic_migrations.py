"""Adoção do Alembic (baseline + stamp) e guarda de drift.

initialize_database() agora: garante o schema (``_run_schema_init``, idempotente)
e concilia o ponteiro Alembic — fresh→stamp head, legado→stamp baseline, já
versionado→upgrade head. E ``test_autogenerate_is_clean`` é a GUARDA: se um
model mudar sem uma revision, ``alembic check`` falha no CI.
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("APP_MASTER_KEY", "test-master-key-for-centralops-suite-12345")
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("SESSION_SECURE_COOKIE", "false")

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from backend.app.db import database
import backend.app.db.models  # noqa: F401  (popula o metadata)


@pytest.fixture()
def temp_db(monkeypatch):
    path = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
    eng = create_engine(
        f"sqlite:///{path}", connect_args={"check_same_thread": False}
    )
    monkeypatch.setattr(database, "engine", eng)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=eng))
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite:///{path}")
    yield eng
    eng.dispose()


def _alembic_version(eng):
    with eng.connect() as conn:
        if not inspect(conn).has_table("alembic_version"):
            return None
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar()


def _head_revision() -> str:
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(database._alembic_config()).get_current_head()


#: Colunas criadas pela revisão 0002 (pausa de coleta e de agendamento).
_PAUSE_COLUMNS = {
    "integrations": ("collection_paused", "collection_paused_at"),
    "scheduled_queries": ("paused", "paused_at"),
}


def _columns(eng, table: str) -> set[str]:
    with eng.connect() as conn:
        return {c["name"] for c in inspect(conn).get_columns(table)}


def test_single_head():
    """Uma única head — duas revisões filhas da mesma mãe travariam o boot
    (``upgrade head`` ambíguo)."""
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(database._alembic_config()).get_heads()
    assert len(heads) == 1, heads


def test_fresh_db_creates_schema_and_stamps_head(temp_db):
    database.initialize_database()
    assert inspect(temp_db).has_table("app_users")
    assert inspect(temp_db).has_table("destinations")
    assert _alembic_version(temp_db) == _head_revision()


def test_legacy_db_is_adopted_via_stamp(temp_db):
    # Simula um DB legado pré-Alembic: schema presente, SEM alembic_version.
    database._run_schema_init()
    assert inspect(temp_db).has_table("app_users")
    assert _alembic_version(temp_db) is None

    # deve ADOTAR sem erro: stamp baseline + upgrade head sobre tabelas que o
    # create_all já criou com as colunas da 0002 (a revisão é idempotente).
    database.initialize_database()
    assert _alembic_version(temp_db) == _head_revision()


def test_init_is_idempotent(temp_db):
    database.initialize_database()
    database.initialize_database()  # 2ª vez não levanta nem duplica.
    assert _alembic_version(temp_db) == _head_revision()


def test_0002_adds_pause_columns_to_baseline_db_and_downgrades(temp_db):
    """Banco no baseline SEM as colunas (o caso real de um deploy anterior):
    ``upgrade head`` cria; ``downgrade`` remove; ``upgrade`` de novo recria."""
    from alembic import command

    database.initialize_database()
    cfg = database._alembic_config()
    command.downgrade(cfg, database._BASELINE_REVISION)
    for table, cols in _PAUSE_COLUMNS.items():
        assert not set(cols) & _columns(temp_db, table), table
    assert _alembic_version(temp_db) == database._BASELINE_REVISION

    # Linhas pré-existentes recebem o default constante (false).
    with temp_db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO organizations(name, slug, is_active, created_at, updated_at, auto_managed) "
                "VALUES ('Org', 'org', 1, datetime('now'), datetime('now'), 0)"
            )
        )

    database.initialize_database()  # caminho real do boot: upgrade head
    assert _alembic_version(temp_db) == _head_revision()
    for table, cols in _PAUSE_COLUMNS.items():
        assert set(cols) <= _columns(temp_db, table), table
    with temp_db.connect() as conn:
        conn.execute(
            text(
                "INSERT INTO integrations(organization_id, name, platform, is_active, kind, "
                "auth_status, auto_managed, created_at, updated_at) "
                "VALUES (1, 'i', 'sophos', 1, 'tenant', 'unknown', 0, datetime('now'), datetime('now'))"
            )
        )
        assert conn.execute(text("SELECT collection_paused FROM integrations")).scalar() in (0, False)


def test_0003_existing_integration_becomes_any(temp_db):
    """Banco na 0002 com integração gravada: a coluna nasce ``any`` nela, e quem
    insere sem conhecer a coluna também recebe ``any``."""
    from alembic import command

    database.initialize_database()
    cfg = database._alembic_config()
    command.downgrade(cfg, "0002_pause_flags")
    assert "network_scope" not in _columns(temp_db, "integrations")

    insert = text(
        "INSERT INTO integrations(organization_id, name, platform, is_active, kind, "
        "auth_status, auto_managed, created_at, updated_at) "
        "VALUES (1, 'i', 'okta', 1, 'tenant', 'unknown', 0, datetime('now'), datetime('now'))"
    )
    with temp_db.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO organizations(name, slug, is_active, created_at, updated_at, auto_managed) "
                "VALUES ('Org', 'org', 1, datetime('now'), datetime('now'), 0)"
            )
        )
        conn.execute(insert)

    database.initialize_database()
    assert _alembic_version(temp_db) == _head_revision()
    with temp_db.begin() as conn:
        conn.execute(insert)
        assert conn.execute(text("SELECT network_scope FROM integrations")).scalars().all() == ["any", "any"]


def test_0004_adds_the_unique_key_and_downgrades(temp_db):
    from alembic import command

    index = "uq_integrations_org_idempotency_key"

    def indexes() -> dict:
        with temp_db.connect() as conn:
            return {i["name"]: i for i in inspect(conn).get_indexes("integrations")}

    database.initialize_database()
    cfg = database._alembic_config()
    command.downgrade(cfg, "0003_network_scope")
    assert "idempotency_key" not in _columns(temp_db, "integrations")
    assert index not in indexes()

    database.initialize_database()
    assert _alembic_version(temp_db) == _head_revision()
    assert "idempotency_key" in _columns(temp_db, "integrations")
    assert indexes()[index]["unique"]
    assert indexes()[index]["column_names"] == ["organization_id", "idempotency_key"]


def test_0008_adds_the_syslog_client_cert_and_downgrades(temp_db):
    from alembic import command

    column = "client_cert_pem"
    database.initialize_database()
    assert column in _columns(temp_db, "syslog_sources")
    command.downgrade(database._alembic_config(), "0007_rest_connectors")
    assert column not in _columns(temp_db, "syslog_sources")
    command.upgrade(database._alembic_config(), "0008_syslog_client_cert")
    assert column in _columns(temp_db, "syslog_sources")


def test_0009_adds_the_syslog_source_timezone_and_downgrades(temp_db):
    from alembic import command

    database.initialize_database()
    assert "timezone" in _columns(temp_db, "syslog_sources")
    command.downgrade(database._alembic_config(), "0008_syslog_client_cert")
    assert "timezone" not in _columns(temp_db, "syslog_sources")
    command.upgrade(database._alembic_config(), "0009_syslog_source_timezone")
    assert "timezone" in _columns(temp_db, "syslog_sources")


def test_0010_creates_edge_agents_and_the_source_link_and_downgrades(temp_db):
    from alembic import command

    def shape():
        with temp_db.connect() as conn:
            insp = inspect(conn)
            if not insp.has_table("edge_agents"):
                assert "agent_id" not in _columns(temp_db, "syslog_sources")
                return None
            link = [fk for fk in insp.get_foreign_keys("syslog_sources") if fk["constrained_columns"] == ["agent_id"]]
            return (
                [(fk["referred_table"], fk["options"].get("ondelete")) for fk in link],
                "ix_syslog_sources_agent" in {i["name"] for i in insp.get_indexes("syslog_sources")},
                "ix_edge_agents_organization_id" in {i["name"] for i in insp.get_indexes("edge_agents")},
            )

    expected = ([("edge_agents", "CASCADE")], True, True)
    cfg = database._alembic_config()
    database.initialize_database()
    assert shape() == expected
    from backend.app.db import models

    with database.SessionLocal() as db:
        org = models.Organization(name="o", slug="o")
        db.add(org)
        db.flush()
        integ = models.Integration(organization_id=org.id, name="i", platform="fortinet_fortigate")
        agent = models.EdgeAgent(organization_id=org.id, name="a")
        db.add_all([integ, agent])
        db.flush()
        for name, agent_id in (("do agente", agent.id), ("direta", None)):
            db.add(models.SyslogSource(
                organization_id=org.id, integration_id=integ.id, agent_id=agent_id, name=name,
                source_cidr="10.0.0.0/24", default_stream="traffic",
            ))
        db.commit()

    command.downgrade(cfg, "0009_syslog_source_timezone")
    assert shape() is None
    # Sem a coluna, o receptor antigo leria a fonte do agente como dele: ela sai desligada.
    with temp_db.connect() as conn:
        enabled = dict(conn.execute(text("SELECT name, enabled FROM syslog_sources")).all())
    assert {k: bool(v) for k, v in enabled.items()} == {"do agente": False, "direta": True}

    # Só o Alembic, sem o ``create_all`` na frente; e de novo com a tabela já criada.
    command.upgrade(cfg, "head")
    assert shape() == expected
    command.downgrade(cfg, "0009_syslog_source_timezone")
    database.initialize_database()
    assert shape() == expected


def test_0005_creates_the_daily_counts_table_and_downgrades(temp_db):
    """Banco na 0004 (deploy anterior) ganha a tabela; o banco novo e o já criado
    pelo ``create_all`` são os ``test_fresh_db_*`` e ``test_legacy_db_*`` acima."""
    from alembic import command

    table, index = "integration_daily_counts", "ix_integration_daily_counts_day"

    def shape():
        with temp_db.connect() as conn:
            insp = inspect(conn)
            if not insp.has_table(table):
                return None
            (fk,) = insp.get_foreign_keys(table)
            return (
                insp.get_pk_constraint(table)["constrained_columns"],
                (fk["referred_table"], fk["options"].get("ondelete")),
                {i["name"] for i in insp.get_indexes(table)},
            )

    expected = (["integration_id", "day"], ("integrations", "CASCADE"), {index})
    database._run_schema_init()  # create_all antes do Alembic
    assert shape() == expected
    database.initialize_database()
    assert shape() == expected

    command.downgrade(database._alembic_config(), "0004_idempotency_key")
    assert shape() is None

    # Só o Alembic, sem o ``create_all`` na frente: a revisão cria o mesmo schema.
    command.upgrade(database._alembic_config(), "head")
    assert shape() == expected

    with temp_db.begin() as conn:
        conn.execute(text(f"DROP INDEX {index}"))
    command.stamp(database._alembic_config(), "0004_idempotency_key")
    command.upgrade(database._alembic_config(), "head")
    assert shape() == expected


def test_autogenerate_is_clean(temp_db):
    """GUARDA: ``Base.metadata`` (models) == schema do baseline. Se um model
    mudou sem uma revision Alembic, ``command.check`` levanta com o diff."""
    from alembic import command

    database.initialize_database()
    cfg = database._alembic_config()
    # Não levanta AutogenerateDiffsDetected ⇒ sem operações pendentes.
    command.check(cfg)
