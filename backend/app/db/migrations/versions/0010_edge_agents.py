"""agentes de borda (edge_agents) e fonte syslog por agente (syslog_sources.agent_id)

Revision ID: 0010_edge_agents
Revises: 0009_syslog_source_timezone
Create Date: 2026-12-31

Tabela nova e coluna anulável, sem reescrever linha existente. Idempotente por
tabela, coluna e índice: o ``create_all`` do bootstrap roda antes do Alembic e cria a
tabela, mas não a coluna de uma tabela que já existia.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0010_edge_agents"
down_revision = "0009_syslog_source_timezone"
branch_labels = None
depends_on = None

_AGENTS = "edge_agents"
_AGENTS_INDEX = "ix_edge_agents_organization_id"
_SOURCES = "syslog_sources"
_COLUMN = "agent_id"
_SOURCES_INDEX = "ix_syslog_sources_agent"
#: O nome que o Postgres daria; o batch do SQLite exige um.
_FK = "syslog_sources_agent_id_fkey"


def _inspector() -> sa.Inspector:
    return sa.inspect(op.get_bind())


def _has_column() -> bool | None:
    insp = _inspector()
    if not insp.has_table(_SOURCES):
        return None
    return _COLUMN in {c["name"] for c in insp.get_columns(_SOURCES)}


def _ensure_index(name: str, table: str, column: str) -> None:
    if name not in {i["name"] for i in _inspector().get_indexes(table)}:
        op.create_index(name, table, [column])


def upgrade() -> None:
    insp = _inspector()
    if not (insp.has_table("organizations") and insp.has_table("integrations")):
        return
    if not insp.has_table(_AGENTS):
        op.create_table(
            _AGENTS,
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column(
                "organization_id", sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False,
            ),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column(
                "default_integration_id", sa.Integer(),
                sa.ForeignKey("integrations.id", ondelete="SET NULL"), nullable=True,
            ),
            sa.Column("default_stream", sa.String(63), nullable=True),
            sa.Column("enroll_code_hash", sa.String(64), nullable=True),
            sa.Column("enroll_expires_at", sa.DateTime(), nullable=True),
            sa.Column("token_hash", sa.String(64), nullable=True),
            sa.Column("enrolled_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("last_seen_at", sa.DateTime(), nullable=True),
            sa.Column("last_event_at", sa.DateTime(), nullable=True),
            sa.Column("remote_ip", sa.String(64), nullable=True),
            sa.Column("version", sa.String(255), nullable=True),
            sa.Column("hostname", sa.String(255), nullable=True),
            sa.Column("os", sa.String(255), nullable=True),
            sa.Column("os_name", sa.String(255), nullable=True),
            sa.Column("arch", sa.String(255), nullable=True),
            sa.Column("started_at", sa.DateTime(), nullable=True),
            sa.Column("counters_at", sa.DateTime(), nullable=True),
            sa.Column("received_events", sa.BigInteger(), nullable=True),
            sa.Column("kernel_drops", sa.BigInteger(), nullable=True),
            sa.Column("lost_events", sa.BigInteger(), nullable=True),
            sa.Column("queue_bytes", sa.BigInteger(), nullable=True),
            sa.Column("queue_capacity_bytes", sa.BigInteger(), nullable=True),
            sa.Column("oldest_batch_age_s", sa.BigInteger(), nullable=True),
            sa.Column("events_per_min", sa.BigInteger(), nullable=True),
            sa.Column("last_drop_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    _ensure_index(_AGENTS_INDEX, _AGENTS, "organization_id")

    if _has_column() is False:
        with op.batch_alter_table(_SOURCES) as batch:
            batch.add_column(sa.Column(_COLUMN, sa.Integer(), nullable=True))
            batch.create_foreign_key(_FK, _AGENTS, [_COLUMN], ["id"], ondelete="CASCADE")
    if _has_column():
        _ensure_index(_SOURCES_INDEX, _SOURCES, _COLUMN)


def downgrade() -> None:
    if _has_column():
        # Sem a coluna, o receptor da versão anterior leria a fonte do agente como
        # sua e entregaria a um cliente o tráfego de quem usasse a mesma rede.
        op.execute(sa.text(f"UPDATE {_SOURCES} SET enabled = false WHERE {_COLUMN} IS NOT NULL"))
        if _SOURCES_INDEX in {i["name"] for i in _inspector().get_indexes(_SOURCES)}:
            op.drop_index(_SOURCES_INDEX, table_name=_SOURCES)
        with op.batch_alter_table(_SOURCES) as batch:
            batch.drop_column(_COLUMN)
    if _inspector().has_table(_AGENTS):
        op.drop_table(_AGENTS)
