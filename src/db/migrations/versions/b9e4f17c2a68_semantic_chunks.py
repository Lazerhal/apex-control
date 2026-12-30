"""semantic_chunks: the texts semantic search covers, in pieces, each with its vector (src/semantic)

The vectors are plain real[] and pgvector is not needed here: the index job adds the extension
itself once the server has it (README: Semantic search), so this runs on any Postgres.

Revision ID: b9e4f17c2a68
Revises: c9f4e1b72d35
Create Date: 2026-12-30 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b9e4f17c2a68'
down_revision: Union[str, Sequence[str], None] = 'c9f4e1b72d35'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'semantic_chunks',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('kind', sa.String(length=20), nullable=False),
        sa.Column('item_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('piece', sa.Integer(), nullable=False),
        sa.Column('project_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('title', sa.String(length=300), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('model', sa.String(length=100), nullable=False),
        sa.Column('embedding', sa.ARRAY(sa.REAL()), nullable=False),
        sa.Column('indexed_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('kind', 'item_id', 'piece', name='uq_semantic_chunks_piece'),
    )
    op.create_index('idx_semantic_chunks_project', 'semantic_chunks', ['project_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_semantic_chunks_project', table_name='semantic_chunks')
    op.drop_table('semantic_chunks')
