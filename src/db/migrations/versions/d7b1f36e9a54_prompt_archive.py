"""prompt_archive: prompts that worked, what they gave and which model did it

Revision ID: d7b1f36e9a54
Revises: b9e4f17c2a68
Create Date: 2026-12-30 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'd7b1f36e9a54'
down_revision: Union[str, Sequence[str], None] = 'b9e4f17c2a68'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'prompt_archive',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('project_id', sa.UUID(), nullable=True),
        sa.Column('source', sa.String(length=10), nullable=False),
        sa.Column('source_id', sa.UUID(), nullable=True),
        sa.Column('source_ref', sa.String(length=20), nullable=True),
        sa.Column('kind', sa.String(length=10), nullable=False),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('result', sa.Text(), nullable=True),
        sa.Column('link', sa.String(length=500), nullable=True),
        sa.Column('model', sa.String(length=100), nullable=True),
        sa.Column('provider', sa.String(length=50), nullable=True),
        sa.Column('routing_class', sa.String(length=10), nullable=True),
        sa.Column('fallback_reason', sa.Text(), nullable=True),
        sa.Column('tries', sa.Integer(), nullable=True),
        sa.Column('pr_commits', sa.Integer(), nullable=True),
        sa.Column('input_tokens', sa.Integer(), nullable=True),
        sa.Column('output_tokens', sa.Integer(), nullable=True),
        sa.Column('cost_usd', sa.Numeric(precision=10, scale=6), nullable=True),
        sa.Column('duration_ms', sa.BigInteger(), nullable=True),
        sa.Column('rating', sa.Integer(), nullable=True),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('tags', postgresql.ARRAY(sa.Text()), server_default=sa.text("'{}'::text[]"),
                  nullable=False),
        sa.Column('used_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('redacted', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('result_pending', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('checked_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('result_edited', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('worked_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('dropped_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('source', 'source_id', name='uq_prompt_archive_source'),
        sa.CheckConstraint("source IN ('forge', 'scout', 'manual')", name='ck_prompt_archive_source'),
        sa.CheckConstraint("kind IN ('build', 'research', 'review', 'writing', 'planning', 'other')",
                           name='ck_prompt_archive_kind'),
        sa.CheckConstraint('rating BETWEEN 1 AND 5', name='ck_prompt_archive_rating'),
    )
    op.create_index('idx_prompt_archive_worked', 'prompt_archive', ['worked_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_prompt_archive_worked', table_name='prompt_archive')
    op.drop_table('prompt_archive')
