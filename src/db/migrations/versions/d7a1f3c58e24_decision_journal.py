"""decisions: which later decision took one's place; the context may be left out

Revision ID: d7a1f3c58e24
Revises: c9f4e1b72d35
Create Date: 2026-12-30 20:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7a1f3c58e24'
down_revision: Union[str, Sequence[str], None] = 'c9f4e1b72d35'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('decisions', sa.Column('replaced_by', sa.String(length=10), nullable=True))
    op.alter_column('decisions', 'context', existing_type=sa.Text(), nullable=True)


def downgrade() -> None:
    """Downgrade schema. A decision logged without a context gets an empty one."""
    op.execute("update decisions set context = '' where context is null")
    op.alter_column('decisions', 'context', existing_type=sa.Text(), nullable=False)
    op.drop_column('decisions', 'replaced_by')
