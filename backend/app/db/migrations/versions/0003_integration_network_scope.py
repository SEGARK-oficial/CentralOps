"""alcance de rede por integração (integrations.network_scope)

Revision ID: 0003_network_scope
Revises: 0002_pause_flags
Create Date: 2026-12-22

``any`` (toda integração existente e o padrão) ou ``public_only`` (só conecta em
endereço da internet pública). Ver ``app/core/network_guard.py``.

Idempotente por coluna, pelo mesmo motivo da 0002: o ``create_all`` do bootstrap
roda ANTES do Alembic e pode já ter criado a coluna. Default CONSTANTE ⇒ no
Postgres ≥ 11 o ADD COLUMN não reescreve a tabela, e quem insere sem conhecer a
coluna continua funcionando.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0003_network_scope"
down_revision = "0002_pause_flags"
branch_labels = None
depends_on = None

_TABLE = "integrations"
_COLUMN = "network_scope"


def _has_column() -> bool:
    insp = sa.inspect(op.get_bind())
    return insp.has_table(_TABLE) and _COLUMN in {c["name"] for c in insp.get_columns(_TABLE)}


def upgrade() -> None:
    if _has_column():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.add_column(sa.Column(_COLUMN, sa.String(), nullable=False, server_default="any"))


def downgrade() -> None:
    if not _has_column():
        return
    with op.batch_alter_table(_TABLE) as batch:
        batch.drop_column(_COLUMN)
