"""change requests built by Grok

Revision ID: a6f4c81e2d95
Revises: b9e4f17c2a68
Create Date: 2026-12-30 15:00:00.000000

Forge's Grok lane (src/forge_worker/grok.py) builds requests with the model 'grok'.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a6f4c81e2d95'
down_revision: Union[str, Sequence[str], None] = 'b9e4f17c2a68'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_change_requests_model', 'change_requests', type_='check')
    op.create_check_constraint('ck_change_requests_model', 'change_requests',
                               "model IN ('claude', 'nemotron', 'local', 'grok')")


def downgrade() -> None:
    """Downgrade schema. Grok's requests are kept, marked as for the other outside model, so the
    old rule can come back: their PRs and events still say Grok. One not built yet is cancelled,
    or Forge Lite could build it."""
    op.execute("UPDATE change_requests SET status = 'cancelled', finished_at = now(), "
               "error = 'the Grok lane was removed' WHERE model = 'grok' "
               "AND status IN ('queued', 'planning', 'building')")
    op.execute("UPDATE change_requests SET model = 'nemotron' WHERE model = 'grok'")
    op.drop_constraint('ck_change_requests_model', 'change_requests', type_='check')
    op.create_check_constraint('ck_change_requests_model', 'change_requests',
                               "model IN ('claude', 'nemotron', 'local')")
