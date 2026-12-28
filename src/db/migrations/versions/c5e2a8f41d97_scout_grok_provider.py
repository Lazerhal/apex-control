"""scout reports answered by Grok

Revision ID: c5e2a8f41d97
Revises: b7d3e91f5a20
Create Date: 2026-12-27 06:30:00.000000

Scout's Grok tier (src/scout/grok.py) stores its answers with provider_used 'grok'.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c5e2a8f41d97'
down_revision: Union[str, Sequence[str], None] = 'b7d3e91f5a20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_scout_reports_provider', 'scout_reports', type_='check')
    op.create_check_constraint('ck_scout_reports_provider', 'scout_reports',
                               "provider_used IN ('nvidia', 'local', 'grok')")


def downgrade() -> None:
    """Downgrade schema. Grok's reports are kept, marked as from the web search's own model, so
    the old rule can come back: their model column still says grok."""
    op.execute("UPDATE scout_reports SET provider_used = 'nvidia' WHERE provider_used = 'grok'")
    op.drop_constraint('ck_scout_reports_provider', 'scout_reports', type_='check')
    op.create_check_constraint('ck_scout_reports_provider', 'scout_reports',
                               "provider_used IN ('nvidia', 'local')")
