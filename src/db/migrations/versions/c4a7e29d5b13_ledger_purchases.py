"""ledger_purchases: things bought once, for a project or for no project (src/ledger/purchases.py)

Revision ID: c4a7e29d5b13
Revises: b9e4f17c2a68
Create Date: 2026-12-31 05:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c4a7e29d5b13'
down_revision: Union[str, Sequence[str], None] = 'b9e4f17c2a68'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'ledger_purchases',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('bought_on', sa.Date(), nullable=False),
        sa.Column('shop', sa.String(length=100), nullable=False),
        sa.Column('amount_usd', sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column('tax_usd', sa.Numeric(precision=10, scale=2), nullable=True),
        sa.Column('note', sa.String(length=500), nullable=True),
        # Written out rather than imported, so this migration never changes when the app's list does
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint('amount_usd > 0', name='ck_ledger_purchases_amount'),
        sa.CheckConstraint('tax_usd IS NULL OR (tax_usd >= 0 AND tax_usd <= amount_usd)',
                           name='ck_ledger_purchases_tax'),
        sa.CheckConstraint("source IN ('telegram', 'dashboard')", name='ck_ledger_purchases_source'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_ledger_purchases_bought_on', 'ledger_purchases', ['bought_on'])
    op.create_index('idx_ledger_purchases_project', 'ledger_purchases', ['project_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_ledger_purchases_project', table_name='ledger_purchases')
    op.drop_index('idx_ledger_purchases_bought_on', table_name='ledger_purchases')
    op.drop_table('ledger_purchases')
