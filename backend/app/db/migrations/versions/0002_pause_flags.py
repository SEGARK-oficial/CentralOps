"""pausa de coleta (integrations) e de agendamento (scheduled_queries)

Revision ID: 0002_pause_flags
Revises: 0001_baseline
Create Date: 2026-12-09

Primeira revisão Alembic depois da âncora de adoção. Acrescenta:

- ``integrations.collection_paused`` (bool, NOT NULL, default false) e
  ``integrations.collection_paused_at`` — pausa de COLETA, distinta do
  soft-delete ``is_active=False``;
- ``scheduled_queries.paused`` (bool, NOT NULL, default false) e
  ``scheduled_queries.paused_at`` — o tick do agendador ignora o pausado sem
  avançar ``next_run``.

**Idempotente por coluna, de propósito.** O bootstrap roda ``create_all`` ANTES
do Alembic (ver ``database._sync_alembic_version``): num banco legado
pré-Alembic as tabelas já podem ter nascido com estas colunas (o model é a fonte
de verdade do ``create_all``) e só então recebem ``stamp baseline`` +
``upgrade head``. Sem a checagem, essa adoção quebraria com "duplicate column".

Default CONSTANTE (``false``) ⇒ no Postgres ≥ 11 o ADD COLUMN não reescreve a
tabela: é só catálogo, sem lock longo em ``integrations``.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "0002_pause_flags"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def _columns() -> tuple[tuple[str, sa.Column], ...]:
    # Fábrica (e não constante de módulo): um ``sa.Column`` só pode pertencer a
    # UMA tabela; reusar a mesma instância entre upgrade/downgrade/testes falha.
    return (
        (
            "integrations",
            sa.Column(
                "collection_paused",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        ),
        ("integrations", sa.Column("collection_paused_at", sa.DateTime(), nullable=True)),
        (
            "scheduled_queries",
            sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        ),
        ("scheduled_queries", sa.Column("paused_at", sa.DateTime(), nullable=True)),
    )


def _existing_columns(table: str) -> set[str]:
    # ``inspect(op.get_bind())`` usa a MESMA conexão da migração — nunca abrir
    # uma segunda (foi o par de conexões que pendurou o boot da 2.3.0).
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    for table, column in _columns():
        if column.name in _existing_columns(table):
            continue
        with op.batch_alter_table(table) as batch:
            batch.add_column(column)


def downgrade() -> None:
    for table, column in reversed(_columns()):
        if column.name not in _existing_columns(table):
            continue
        with op.batch_alter_table(table) as batch:
            batch.drop_column(column.name)
