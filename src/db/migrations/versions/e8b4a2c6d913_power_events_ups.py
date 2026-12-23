"""power_events and power_state: the UPS watch and its safe-shutdown flow; a "ups" GPU hold

power_events was in the first schema but nothing ever wrote to it, so it is made again in the
shape the UPS watch uses (src/machine/power.py). The downgrade puts the old, empty table back.

Revision ID: e8b4a2c6d913
Revises: 5d1c8e3f7a92
Create Date: 2026-12-22 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e8b4a2c6d913'
down_revision: Union[str, Sequence[str], None] = '5d1c8e3f7a92'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
KINDS = ("signal_found", "signal_lost", "on_battery", "battery_low", "on_mains",
         "shutdown_scheduled", "shutdown_cancelled", "shutdown_filed", "shutdown_started",
         "step_ok", "step_failed", "shutdown_done", "shutdown_failed", "containers_started")
EVENT_SOURCES = ("morpheus", "nut", "apcupsd", "drill", "apex")
STATE_SOURCES = ("morpheus", "nut", "apcupsd", "drill")
STAGES = ("filed", "running", "done", "failed", "cancelled")


def _in(names) -> str:
    return "(" + ", ".join(f"'{name}'" for name in names) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_table('power_events')
    op.create_table(
        'power_events',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('kind', sa.String(length=30), nullable=False),
        sa.Column('source', sa.String(length=20), nullable=False),
        sa.Column('on_battery', sa.Boolean(), nullable=True),
        sa.Column('charge_pct', sa.Float(), nullable=True),
        sa.Column('runtime_min', sa.Float(), nullable=True),
        sa.Column('detail', sa.Text(), nullable=True),
        sa.Column('drill', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.CheckConstraint(f"kind IN {_in(KINDS)}", name='ck_power_events_kind'),
        sa.CheckConstraint(f"source IN {_in(EVENT_SOURCES)}", name='ck_power_events_source'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_power_events_at', 'power_events', ['at'])
    op.create_table(
        'power_state',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(length=20), nullable=True),
        sa.Column('on_battery', sa.Boolean(), nullable=True),
        sa.Column('charge_pct', sa.Float(), nullable=True),
        sa.Column('runtime_min', sa.Float(), nullable=True),
        sa.Column('low_battery', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('signal', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('outage_started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('cancelled_by', sa.String(length=100), nullable=True),
        sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('low_told', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('request_id', sa.UUID(), nullable=True),
        sa.Column('stage', sa.String(length=20), nullable=True),
        sa.Column('stage_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('drill', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.CheckConstraint('id = 1', name='ck_power_state_one_row'),
        sa.CheckConstraint(f"source IS NULL OR source IN {_in(STATE_SOURCES)}",
                           name='ck_power_state_source'),
        sa.CheckConstraint(f"stage IS NULL OR stage IN {_in(STAGES)}",
                           name='ck_power_state_stage'),
        sa.ForeignKeyConstraint(['request_id'], ['approval_requests.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.drop_constraint('ck_gpu_presence_source', 'gpu_presence', type_='check')
    op.create_check_constraint('ck_gpu_presence_source', 'gpu_presence',
                               "source IN ('manual', 'morpheus', 'ups')")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM gpu_presence WHERE source = 'ups'")
    op.drop_constraint('ck_gpu_presence_source', 'gpu_presence', type_='check')
    op.create_check_constraint('ck_gpu_presence_source', 'gpu_presence',
                               "source IN ('manual', 'morpheus')")
    op.drop_table('power_state')
    op.drop_index('idx_power_events_at', table_name='power_events')
    op.drop_table('power_events')
    op.create_table(
        'power_events',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('event_type', sa.String(length=30), nullable=False),
        sa.Column('ups_battery_pct_at_event', sa.Integer(), nullable=True),
        sa.Column('ups_runtime_minutes_at_event', sa.Integer(), nullable=True),
        sa.Column('action_taken', sa.Text(), nullable=True),
        sa.Column('telegram_notified', sa.Boolean(), nullable=True),
        sa.Column('jobs_paused', sa.Boolean(), nullable=True),
        sa.Column('shutdown_initiated', sa.Boolean(), nullable=True),
        sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
