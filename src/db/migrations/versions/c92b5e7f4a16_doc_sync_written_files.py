"""doc sync: the files as APEX last wrote them

Revision ID: c92b5e7f4a16
Revises: a8d2f60b3e17
Create Date: 2026-12-20 06:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c92b5e7f4a16'
down_revision: Union[str, Sequence[str], None] = 'a8d2f60b3e17'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('doc_sync_states',
                  sa.Column('written_files', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('doc_sync_states', 'written_files')
