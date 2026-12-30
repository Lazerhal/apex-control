"""change_requests.hidden_at: a finished Forge request taken out of the lists and counts

Revision ID: c9f4e1b72d35
Revises: e8b3d61f0a27
Create Date: 2026-12-30 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9f4e1b72d35'
down_revision: Union[str, Sequence[str], None] = 'e8b3d61f0a27'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('change_requests',
                  sa.Column('hidden_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('change_requests', 'hidden_at')
