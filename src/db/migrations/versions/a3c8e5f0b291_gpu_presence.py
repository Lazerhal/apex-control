"""gpu_presence: holds on the GPU work, one row per source (the GPU broker)

Revision ID: a3c8e5f0b291
Revises: b7e2d94a1c38
Create Date: 2026-12-21 21:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3c8e5f0b291'
down_revision: Union[str, Sequence[str], None] = 'b7e2d94a1c38'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'gpu_presence',
        sa.Column('source', sa.String(length=20), nullable=False),
        sa.Column('level', sa.String(length=10), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('until', sa.DateTime(timezone=True), nullable=False),
        sa.Column('set_by', sa.String(length=100), nullable=True),
        sa.Column('set_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        # Written out rather than imported, so this migration never changes when the app's do
        sa.CheckConstraint("source IN ('manual', 'morpheus')", name='ck_gpu_presence_source'),
        sa.CheckConstraint("level IN ('in_use', 'gaming')", name='ck_gpu_presence_level'),
        sa.PrimaryKeyConstraint('source'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('gpu_presence')
