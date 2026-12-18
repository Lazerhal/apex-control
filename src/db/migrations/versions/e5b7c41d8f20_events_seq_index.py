"""events seq index: events are now listed by seq alone

created_at comes from the clock, which can step backwards (WSL does, by up to a second), so an
event could be listed before one written earlier. seq counts up with every insert.

Revision ID: e5b7c41d8f20
Revises: d3f6a82c9e15
Create Date: 2026-12-18 05:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e5b7c41d8f20'
down_revision: Union[str, Sequence[str], None] = 'd3f6a82c9e15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_index('idx_events_seq', 'events', ['seq'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_events_seq', table_name='events')
