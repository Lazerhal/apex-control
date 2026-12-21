"""approvals: levels L1-L4, short numbers, the confirm window, outcomes, the pause switch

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
LEVELS = "('L1', 'L2', 'L3', 'L4')"
OUTCOMES = "('ok', 'failed', 'corrected')"


def upgrade() -> None:
    """Upgrade schema."""
    # Nothing has filed requests yet, but any row from before keeps its meaning safely: an
    # unknown status counts as still waiting, and every row needs Hunter (high risk: confirm)
    op.execute(f"UPDATE approval_requests SET status = 'pending' "
               f"WHERE status IS NULL OR status NOT IN {STATUSES}")
    op.alter_column('approval_requests', 'status', nullable=False, server_default='pending')
    # Identity numbers any existing rows too
    op.add_column('approval_requests', sa.Column('number', sa.Integer(), sa.Identity(),
                                                 nullable=False))
    op.create_unique_constraint('uq_approval_requests_number', 'approval_requests', ['number'])
    op.add_column('approval_requests', sa.Column('level', sa.String(length=2),
                                                 server_default='L2', nullable=False))
    # Low and medium need an OK (L2); high, or any other value, also a confirm code (L3)
    op.execute("UPDATE approval_requests SET level = 'L3' "
               "WHERE lower(risk_level) NOT IN ('low', 'medium')")
    op.drop_column('approval_requests', 'risk_level')  # the level replaces it
    op.add_column('approval_requests', sa.Column('decided_by', sa.String(length=100), nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_code_hash', sa.String(length=64),
                                                 nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_channel', sa.String(length=20),
                                                 nullable=True))
    op.add_column('approval_requests', sa.Column('confirm_expires_at', sa.DateTime(timezone=True),
                                                 nullable=True))
    op.add_column('approval_requests', sa.Column('undo', sa.Text(), nullable=True))
    op.add_column('approval_requests', sa.Column('outcome', sa.String(length=10), nullable=True))
    op.add_column('approval_requests', sa.Column('outcome_by', sa.String(length=100), nullable=True))
    op.add_column('approval_requests', sa.Column('outcome_at', sa.DateTime(timezone=True),
                                                 nullable=True))
    op.create_check_constraint('ck_approval_requests_status', 'approval_requests',
                               f"status IN {STATUSES}")
    op.create_check_constraint('ck_approval_requests_level', 'approval_requests',
                               f"level IN {LEVELS}")
    op.create_check_constraint('ck_approval_requests_outcome', 'approval_requests',
                               f"outcome IS NULL OR outcome IN {OUTCOMES}")
    op.create_index('idx_approval_requests_status_created', 'approval_requests',
                    ['status', 'created_at'], unique=False)

    op.create_table(
        'action_levels',
        sa.Column('type', sa.String(length=50), nullable=False),
        sa.Column('level', sa.String(length=2), nullable=False),
        sa.Column('clean_runs', sa.Integer(), server_default='0', nullable=False),
        sa.Column('offered_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('changed_by', sa.String(length=100), nullable=True),
        sa.Column('changed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.CheckConstraint(f"level IN {LEVELS}", name='ck_action_levels_level'),
        sa.PrimaryKeyConstraint('type'),
    )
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
    op.drop_table('action_levels')
    op.drop_index('idx_approval_requests_status_created', table_name='approval_requests')
    for name in ('ck_approval_requests_outcome', 'ck_approval_requests_level',
                 'ck_approval_requests_status'):
        op.drop_constraint(name, 'approval_requests', type_='check')
    op.drop_constraint('uq_approval_requests_number', 'approval_requests', type_='unique')
    op.add_column('approval_requests', sa.Column('risk_level', sa.String(length=10),
                                                 server_default='medium', nullable=False))
    op.execute("UPDATE approval_requests SET risk_level = 'high' WHERE level IN ('L1', 'L3')")
    op.alter_column('approval_requests', 'risk_level', server_default=None)
    for column in ('outcome_at', 'outcome_by', 'outcome', 'undo', 'confirm_expires_at',
                   'confirm_channel', 'confirm_code_hash', 'decided_by', 'level', 'number'):
        op.drop_column('approval_requests', column)
    op.alter_column('approval_requests', 'status', nullable=True, server_default=None)
