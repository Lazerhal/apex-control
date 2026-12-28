"""claude_log_files, claude_log_messages and claude_otel_points: Claude Code's token use, from its
session logs and its OpenTelemetry metrics (src/ledger/claude_tokens.py)

Revision ID: d4a7c2e9f813
Revises: c5e2a8f41d97
Create Date: 2026-12-28 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'd4a7c2e9f813'
down_revision: Union[str, Sequence[str], None] = 'c5e2a8f41d97'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
ORIGINS = ("worker", "forge", "other")
KINDS = ("input", "output", "cache_read", "cache_creation")


def _in(names) -> str:
    return "(" + ", ".join(f"'{name}'" for name in names) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'claude_log_files',
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('inode', sa.BigInteger(), nullable=False),
        sa.Column('read_to', sa.BigInteger(), nullable=False),
        sa.Column('head', sa.String(length=64), nullable=True),
        sa.Column('scanned_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.PrimaryKeyConstraint('path'),
    )
    op.create_table(
        'claude_log_messages',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('key', sa.String(length=250), nullable=False),
        sa.Column('session_id', sa.String(length=100), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('origin', sa.String(length=10), nullable=False),
        sa.Column('entrypoint', sa.String(length=20), nullable=True),
        sa.Column('model', sa.String(length=100), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('input_tokens', sa.BigInteger(), server_default='0', nullable=False),
        sa.Column('output_tokens', sa.BigInteger(), server_default='0', nullable=False),
        sa.Column('cache_read_tokens', sa.BigInteger(), server_default='0', nullable=False),
        sa.Column('cache_creation_tokens', sa.BigInteger(), server_default='0', nullable=False),
        sa.CheckConstraint(f"origin IN {_in(ORIGINS)}", name='ck_claude_log_messages_origin'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key'),
    )
    op.create_index('idx_claude_log_messages_at', 'claude_log_messages', ['at'])
    op.create_index('idx_claude_log_messages_session', 'claude_log_messages', ['session_id'])
    op.create_table(
        'claude_otel_points',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('session_id', sa.String(length=100), nullable=False),
        sa.Column('model', sa.String(length=100), nullable=False),
        sa.Column('kind', sa.String(length=15), nullable=False),
        sa.Column('origin', sa.String(length=20), nullable=True),
        sa.Column('project_key', sa.String(length=5), nullable=True),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('start_ns', sa.BigInteger(), nullable=False),
        sa.Column('time_ns', sa.BigInteger(), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('tokens', sa.BigInteger(), nullable=False),
        sa.Column('total', sa.BigInteger(), nullable=True),
        sa.Column('received_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint(f"kind IN {_in(KINDS)}", name='ck_claude_otel_points_kind'),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('session_id', 'model', 'kind', 'start_ns', 'time_ns',
                            name='uq_claude_otel_points_point'),
    )
    op.create_index('idx_claude_otel_points_at', 'claude_otel_points', ['at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('claude_otel_points')
    op.drop_table('claude_log_messages')
    op.drop_table('claude_log_files')
