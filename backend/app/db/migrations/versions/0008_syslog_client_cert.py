"""certificado de cliente por fonte syslog (syslog_sources.client_cert_pem)

Revision ID: 0008_syslog_client_cert
Revises: 0007_rest_connectors
Create Date: 2026-12-24

Coluna anulável, sem valor padrão: só catálogo no Postgres. Idempotente porque o
``create_all`` do bootstrap roda antes do Alembic e pode já ter criado a coluna.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0008_syslog_client_cert"
down_revision = "0007_rest_connectors"
branch_labels = None
depends_on = None

_TABLE = "syslog_sources"
_COLUMN = "client_cert_pem"


def _has_column() -> bool | None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return None
    return _COLUMN in {c["name"] for c in insp.get_columns(_TABLE)}


def upgrade() -> None:
    if _has_column() is False:
        with op.batch_alter_table(_TABLE) as batch:
            batch.add_column(sa.Column(_COLUMN, sa.Text(), nullable=True))


def downgrade() -> None:
    if _has_column():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
