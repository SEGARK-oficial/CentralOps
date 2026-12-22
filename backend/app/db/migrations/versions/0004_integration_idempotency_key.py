"""chave de idempotência do cadastro (integrations.idempotency_key)

Revision ID: 0004_idempotency_key
Revises: 0003_network_scope
Create Date: 2026-12-22

``Idempotency-Key`` do ``POST /integrations/``, única por organização. O índice é o
que garante uma só integração quando duas requisições iguais correm juntas. Linha
sem chave fica NULL, e NULL não colide em índice único (Postgres e SQLite).

Idempotente por coluna e por índice, pelo mesmo motivo da 0002: o ``create_all`` do
bootstrap roda ANTES do Alembic e pode já ter criado os dois.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0004_idempotency_key"
down_revision = "0003_network_scope"
branch_labels = None
depends_on = None

_TABLE = "integrations"
_COLUMN = "idempotency_key"
_INDEX = "uq_integrations_org_idempotency_key"


def _existing() -> tuple[bool, bool, bool]:
    """(tabela, coluna, índice) já existem?"""
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return False, False, False
    return (
        True,
        _COLUMN in {c["name"] for c in insp.get_columns(_TABLE)},
        _INDEX in {i["name"] for i in insp.get_indexes(_TABLE)},
    )


def upgrade() -> None:
    table, column, index = _existing()
    if not table:
        return
    if not column:
        with op.batch_alter_table(_TABLE) as batch:
            batch.add_column(sa.Column(_COLUMN, sa.String(255), nullable=True))
    if not index:
        op.create_index(_INDEX, _TABLE, ["organization_id", _COLUMN], unique=True)


def downgrade() -> None:
    _, column, index = _existing()
    if index:
        op.drop_index(_INDEX, table_name=_TABLE)
    if column:
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
