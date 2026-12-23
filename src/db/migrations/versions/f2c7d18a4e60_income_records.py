"""income_records and income_sources: Ledger's income from Stripe and Gumroad (src/ledger)

Revision ID: f2c7d18a4e60
Revises: f1c3a7e2b950
Create Date: 2026-12-23 08:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f2c7d18a4e60'
down_revision: Union[str, Sequence[str], None] = 'f1c3a7e2b950'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
SOURCES = ("stripe", "gumroad")
KINDS = ("sale", "refund", "dispute")


def _in(names) -> str:
    return "(" + ", ".join(f"'{name}'" for name in names) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'income_records',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('account', sa.String(length=20), nullable=False),
        sa.Column('external_id', sa.String(length=120), nullable=False),
        sa.Column('parent_id', sa.String(length=100), nullable=True),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('product', sa.String(length=100), nullable=True),
        sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('fee_minor', sa.BigInteger(), server_default='0', nullable=False),
        sa.Column('net_minor', sa.BigInteger(), nullable=False),
        sa.Column('partly_refunded', sa.Boolean(), server_default=sa.text('false'),
                  nullable=False),
        sa.Column('synced_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint(f"source IN {_in(SOURCES)}", name='ck_income_records_source'),
        sa.CheckConstraint(f"kind IN {_in(KINDS)}", name='ck_income_records_kind'),
        sa.CheckConstraint("currency ~ '^[a-z]{3}$'", name='ck_income_records_currency'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('source', 'external_id', name='uq_income_records_source_external'),
    )
    op.create_index('idx_income_records_occurred', 'income_records', ['occurred_at'])
    op.create_index('idx_income_records_project', 'income_records', ['project_id', 'occurred_at'])
    op.create_table(
        'income_sources',
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('account', sa.String(length=20), nullable=False),
        sa.Column('last_run_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_ok_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.String(length=300), nullable=True),
        sa.Column('last_read', sa.Integer(), nullable=True),
        sa.Column('backfilled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('backfill_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('backfill_resume', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('read_through', sa.DateTime(timezone=True), nullable=True),
        sa.Column('recent_resume', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint(f"source IN {_in(SOURCES)}", name='ck_income_sources_source'),
        sa.PrimaryKeyConstraint('source', 'account'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('income_sources')
    op.drop_index('idx_income_records_project', table_name='income_records')
    op.drop_index('idx_income_records_occurred', table_name='income_records')
    op.drop_table('income_records')
