"""api_spend_days: what a project paid a model provider each day, from the provider's own cost
report (src/service_ingest/anthropic_cost.py)

Revision ID: e8b3d61f0a27
Revises: d4a7c2e9f813
Create Date: 2026-12-29 18:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'e8b3d61f0a27'
down_revision: Union[str, Sequence[str], None] = 'd4a7c2e9f813'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'api_spend_days',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('source', sa.String(length=20), nullable=False),
        sa.Column('target', sa.String(length=300), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('model', sa.String(length=100), server_default='', nullable=False),
        sa.Column('amount_usd', sa.Numeric(precision=12, scale=6), nullable=False),
        sa.Column('requests', sa.Integer(), nullable=True),
        sa.Column('read_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('amount_usd >= 0', name='ck_api_spend_days_amount'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('project_id', 'source', 'target', 'day', 'model',
                            name='uq_api_spend_days_row'),
    )
    op.create_index('idx_api_spend_days_project_day', 'api_spend_days', ['project_id', 'day'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_api_spend_days_project_day', table_name='api_spend_days')
    op.drop_table('api_spend_days')
