"""contagem diária de eventos por integração (integration_daily_counts)

Revision ID: 0005_daily_counts
Revises: 0004_idempotency_key
Create Date: 2026-12-22

Uma linha por integração e dia UTC, somada pelo papel ``processor``. O índice por
``day`` atende o menor dia da tabela (``counted_from``) e a retenção; a PK começa
pela integração e não serve a nenhum dos dois.

Idempotente por tabela e por índice, pelo mesmo motivo da 0002: o ``create_all`` do
bootstrap roda ANTES do Alembic e pode já ter criado os dois.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0005_daily_counts"
down_revision = "0004_idempotency_key"
branch_labels = None
depends_on = None

_TABLE = "integration_daily_counts"
_INDEX = "ix_integration_daily_counts_day"


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("integrations"):
        return
    if not insp.has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column(
                "integration_id",
                sa.Integer(),
                sa.ForeignKey("integrations.id", ondelete="CASCADE"),
                primary_key=True,
                autoincrement=False,
            ),
            sa.Column("day", sa.Date(), primary_key=True),
            sa.Column("collected", sa.BigInteger(), nullable=False),
            sa.Column("normalized", sa.BigInteger(), nullable=False),
            sa.Column("quarantined", sa.BigInteger(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index(_INDEX, _TABLE, ["day"])
    elif _INDEX not in {i["name"] for i in insp.get_indexes(_TABLE)}:
        op.create_index(_INDEX, _TABLE, ["day"])


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
