"""events seq: a tiebreaker for events with the same created_at

created_at is the start of the transaction, so events written in one transaction share it, and
their order was left to chance. seq counts up with every insert, so (created_at, seq) is the
order they were written in. The id cannot do this: it is a random UUID. Events already in the
table that share a created_at stay in no particular order (their real order is lost); they get
seq by (created_at, id).

The upgrade rewrites the events table under a lock, so run it with the API, bot and worker
stopped, or accept that events emitted meanwhile are dropped (emit gives up after 5 seconds).
The new index (created_at, seq) replaces idx_events_created_at, which it makes redundant.

Revision ID: d3f6a82c9e15
Revises: b41d7e2a9c10
Create Date: 2026-12-09 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd3f6a82c9e15'
down_revision: Union[str, Sequence[str], None] = 'b41d7e2a9c10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("ALTER TABLE events ADD COLUMN seq bigint")
    # Events already there are numbered oldest first
    op.execute("""
        UPDATE events SET seq = numbered.n
        FROM (SELECT id, row_number() OVER (ORDER BY created_at, id) AS n FROM events) AS numbered
        WHERE events.id = numbered.id
    """)
    op.execute("CREATE SEQUENCE events_seq_seq OWNED BY events.seq")
    op.execute("SELECT setval('events_seq_seq', COALESCE((SELECT max(seq) FROM events), 0) + 1, false)")
    op.execute("ALTER TABLE events ALTER COLUMN seq SET DEFAULT nextval('events_seq_seq')")
    op.execute("ALTER TABLE events ALTER COLUMN seq SET NOT NULL")
    op.create_index('idx_events_created_seq', 'events', ['created_at', 'seq'], unique=False)
    op.drop_index('idx_events_created_at', table_name='events')


def downgrade() -> None:
    """Downgrade schema."""
    op.create_index('idx_events_created_at', 'events', ['created_at'], unique=False)
    op.drop_index('idx_events_created_seq', table_name='events')
    op.execute("ALTER TABLE events DROP COLUMN seq")  # the owned sequence goes with it
