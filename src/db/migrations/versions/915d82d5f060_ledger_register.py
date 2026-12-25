"""ledger_vendors and ledger_dependencies: Ledger's register of every project's costs,
dependencies and statuses (src/ledger/register.py)

Revision ID: 915d82d5f060
Revises: f2c7d18a4e60
Create Date: 2026-12-24 19:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '915d82d5f060'
down_revision: Union[str, Sequence[str], None] = 'f2c7d18a4e60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
CATEGORIES = ("hosting", "database", "payments", "email", "analytics", "monitoring", "ai", "code",
              "domain", "network", "messaging", "security", "marketing", "self-hosted", "other")
BILLING = ("fixed-monthly", "fixed-annual", "per-use", "free", "one-time")
STATUSES = ("active", "trial", "planned", "paused", "cancelling", "cancelled")
DEPENDENCY_STATUSES = ("in-use", "planned")
CRITICALITY = ("critical", "important", "optional")
SOURCES = ("hunter", "seed")


def _in(names) -> str:
    return "(" + ", ".join(f"'{name}'" for name in names) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'ledger_vendors',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('name', sa.String(length=100), nullable=False),
        sa.Column('category', sa.String(length=20), server_default='other', nullable=False),
        sa.Column('plan', sa.String(length=100), nullable=True),
        sa.Column('billing', sa.String(length=20), nullable=True),
        sa.Column('amount_usd', sa.Numeric(10, 2), nullable=True),
        sa.Column('renews_on', sa.Date(), nullable=True),
        sa.Column('status', sa.String(length=20), server_default='active', nullable=False),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('source', sa.String(length=10), server_default='hunter', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.CheckConstraint(f"category IN {_in(CATEGORIES)}", name='ck_ledger_vendors_category'),
        sa.CheckConstraint(f"billing IS NULL OR billing IN {_in(BILLING)}",
                           name='ck_ledger_vendors_billing'),
        sa.CheckConstraint(f"status IN {_in(STATUSES)}", name='ck_ledger_vendors_status'),
        sa.CheckConstraint(f"source IN {_in(SOURCES)}", name='ck_ledger_vendors_source'),
        sa.CheckConstraint("amount_usd IS NULL OR amount_usd >= 0", name='ck_ledger_vendors_amount'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('uq_ledger_vendors_name', 'ledger_vendors', [sa.text('lower(name)')],
                    unique=True)
    op.create_table(
        'ledger_dependencies',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('vendor_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('purpose', sa.Text(), nullable=True),
        sa.Column('criticality', sa.String(length=20), server_default='important',
                  nullable=False),
        sa.Column('status', sa.String(length=20), server_default='in-use', nullable=False),
        sa.Column('share_pct', sa.Numeric(5, 2), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.CheckConstraint(f"criticality IN {_in(CRITICALITY)}",
                           name='ck_ledger_dependencies_criticality'),
        sa.CheckConstraint(f"status IN {_in(DEPENDENCY_STATUSES)}",
                           name='ck_ledger_dependencies_status'),
        sa.CheckConstraint("share_pct IS NULL OR (share_pct >= 0 AND share_pct <= 100)",
                           name='ck_ledger_dependencies_share'),
        sa.ForeignKeyConstraint(['vendor_id'], ['ledger_vendors.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('vendor_id', 'project_id', name='uq_ledger_dependencies_vendor_project'),
    )
    op.create_index('idx_ledger_dependencies_project', 'ledger_dependencies', ['project_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('ledger_dependencies')
    op.drop_table('ledger_vendors')
