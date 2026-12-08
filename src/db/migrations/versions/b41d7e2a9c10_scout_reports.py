"""scout reports

Revision ID: b41d7e2a9c10
Revises: 7c3e9a1d5b24
Create Date: 2026-12-08 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b41d7e2a9c10'
down_revision: Union[str, Sequence[str], None] = '7c3e9a1d5b24'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('scout_reports',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('question', sa.Text(), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=True),
    sa.Column('sensitive', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('provider_used', sa.String(length=20), nullable=False),
    sa.Column('model', sa.String(length=100), nullable=False),
    sa.Column('answer', sa.Text(), nullable=False),
    sa.Column('sources', postgresql.JSONB(astext_type=sa.Text()),
              server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('fallback_reason', sa.Text(), nullable=True),
    sa.Column('requested_by', sa.String(length=100), nullable=False),
    sa.Column('latency_ms', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.CheckConstraint("provider_used IN ('nvidia', 'local')", name='ck_scout_reports_provider'),
    )
    op.create_index('idx_scout_reports_created', 'scout_reports', ['created_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_scout_reports_created', table_name='scout_reports')
    op.drop_table('scout_reports')
