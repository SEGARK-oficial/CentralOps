"""conectores REST declarativos (rest_connectors)

Revision ID: 0007_rest_connectors
Revises: 0006_ocsf_daily_counts
Create Date: 2026-12-24

Idempotente, pelo mesmo motivo da 0002: o ``create_all`` do bootstrap roda ANTES do
Alembic e pode já ter criado a tabela.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0007_rest_connectors"
down_revision = "0006_ocsf_daily_counts"
branch_labels = None
depends_on = None

_TABLE = "rest_connectors"


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table(_TABLE) or not insp.has_table("app_users"):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(48), nullable=False, unique=True),
        sa.Column("display_name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("docs_url", sa.String(500), nullable=True),
        sa.Column("spec", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey("app_users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
