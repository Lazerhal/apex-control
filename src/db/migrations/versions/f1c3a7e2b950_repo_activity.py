"""repo_activity: what Sentinel's GitHub ingestor last read of each project's repo

Revision ID: f1c3a7e2b950
Revises: e8b4a2c6d913
Create Date: 2026-12-23 08:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f1c3a7e2b950'
down_revision: Union[str, Sequence[str], None] = 'e8b4a2c6d913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('repo_activity',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('repo', sa.String(length=200), nullable=False),
    sa.Column('default_branch', sa.String(length=255), nullable=True),
    sa.Column('visibility', sa.String(length=20), nullable=True),
    sa.Column('pushed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_commit_sha', sa.String(length=40), nullable=True),
    sa.Column('last_commit_message', sa.String(length=300), nullable=True),
    sa.Column('last_commit_author', sa.String(length=100), nullable=True),
    sa.Column('last_commit_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('commits_7d', sa.Integer(), nullable=True),
    sa.Column('ci_state', sa.String(length=10), nullable=True),
    sa.Column('open_pr_count', sa.Integer(), nullable=True),
    sa.Column('open_prs_capped', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('open_prs', postgresql.JSONB(astext_type=sa.Text()),
              server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ok_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=True),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('project_id'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('repo_activity')
