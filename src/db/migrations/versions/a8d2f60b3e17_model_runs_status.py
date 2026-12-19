"""model runs: whether the call worked, and why not

Revision ID: a8d2f60b3e17
Revises: f4a91c6e7d32
Create Date: 2026-12-19 06:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a8d2f60b3e17'
down_revision: Union[str, Sequence[str], None] = 'f4a91c6e7d32'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('model_runs', sa.Column('status', sa.String(length=10), server_default='ok',
                                          nullable=False))
    op.add_column('model_runs', sa.Column('error', sa.String(length=200), nullable=True))
    op.create_check_constraint('ck_model_runs_status', 'model_runs', "status IN ('ok', 'failed')")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_model_runs_status', 'model_runs', type_='check')
    op.drop_column('model_runs', 'error')
    op.drop_column('model_runs', 'status')
