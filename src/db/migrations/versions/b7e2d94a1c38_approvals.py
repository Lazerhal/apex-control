"""approvals: tiers, short numbers, the confirm window, and the pause switch

Revision ID: b7e2d94a1c38
Revises: c92b5e7f4a16
Create Date: 2026-12-21 14:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7e2d94a1c38'
down_revision: Union[str, Sequence[str], None] = 'c92b5e7f4a16'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
STATUSES = "('pending', 'awaiting_confirm', 'approved', 'rejected', 'expired', 'cancelled')"
RISKS = "('low', 'medium', 'high')"
TIERS = "('auto', 'approve', 'confirm')"


def upgrade() -> None:
    """Upgrade schema."""
    # Nothing has filed requests yet, but any row from before keeps its meaning safely: an
    # unknown risk counts as high, and an unknown status as still waiting
    op.execute(f"UPDATE approval_requests SET risk_level = 'high' WHERE risk_level NOT IN {RISKS}")
    op.execute(f"UPDATE approval_requests SET status = 'pending' "
               f"WHERE status IS NULL OR status NOT IN {STATUSES}")
    op.alter_column('approval_requests', 'status', nullable=False, server_default='pending')
    # Identity numbers any existing rows too
    op.add_column('approval_requests', sa.Column('number', sa.Integer(), sa.Identity(),
                                                 nullable=False))
    op.create_unique_constraint('uq_approval_requests_number', 'approval_requests', ['number'])
    op.add_column('approval_requests', sa.Column('tier', sa.String(length=10),
                                                 server_default='approve', nullable=False))
    op.execute("UPDATE approval_requests SET tier = 'confirm' WHERE risk_level = 'high'")
    op.add_column('approval_requests', sa.Column('decided_by', sa.String(length=100), nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_code_hash', sa.String(length=64),
                                                 nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_channel', sa.String(length=20),
                                                 nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_expires_at', sa.DateTime(timezone=True),
                                                 nullable=True))
    op.create_check_constraint('ck_approval_requests_status', 'approval_requests',
                               f"status IN {STATUSES}")
    op.create_check_constraint('ck_approval_requests_risk', 'approval_requests',
                               f"risk_level IN {RISKS}")
    op.create_check_constraint('ck_approval_requests_tier', 'approval_requests',
                               f"tier IN {TIERS}")
    op.create_index('idx_approval_requests_status_created', 'approval_requests',
                    ['status', 'created_at'], unique=False)

    op.create_table(
        'control_state',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('paused', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('changed_by', sa.String(length=100), nullable=True),
        sa.Column('changed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint('id = 1', name='ck_control_state_one_row'),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('control_state')
    op.drop_index('idx_approval_requests_status_created', table_name='approval_requests')
    for name in ('ck_approval_requests_tier', 'ck_approval_requests_risk',
                 'ck_approval_requests_status'):
        op.drop_constraint(name, 'approval_requests', type_='check')
    op.drop_constraint('uq_approval_requests_number', 'approval_requests', type_='unique')
    for column in ('confirm_expires_at', 'confirm_channel', 'confirm_code_hash', 'decided_by',
                   'tier', 'number'):
        op.drop_column('approval_requests', column)
    op.alter_column('approval_requests', 'status', nullable=True, server_default=None)
