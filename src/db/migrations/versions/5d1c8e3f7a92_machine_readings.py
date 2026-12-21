"""machine readings: raw readings, hourly history and alerts for the Machine page

Revision ID: 5d1c8e3f7a92
Revises: b7e2d94a1c38
Create Date: 2026-12-21 21:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5d1c8e3f7a92'
down_revision: Union[str, Sequence[str], None] = 'b7e2d94a1c38'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's list does
SOURCES = "('nvidia', 'linux', 'windows')"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'machine_readings',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('taken_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('source', sa.String(length=20), nullable=False),
        sa.Column('sensor', sa.String(length=100), nullable=False),
        sa.Column('value', sa.Float(), nullable=False),
        sa.CheckConstraint(f"source IN {SOURCES}", name='ck_machine_readings_source'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_machine_readings_sensor_taken', 'machine_readings', ['sensor', 'taken_at'])
    op.create_index('idx_machine_readings_taken', 'machine_readings', ['taken_at'])

    op.create_table(
        'machine_readings_hourly',
        sa.Column('sensor', sa.String(length=100), nullable=False),
        sa.Column('hour', sa.DateTime(timezone=True), nullable=False),
        sa.Column('source', sa.String(length=20), nullable=False),
        sa.Column('min_value', sa.Float(), nullable=False),
        sa.Column('max_value', sa.Float(), nullable=False),
        sa.Column('avg_value', sa.Float(), nullable=False),
        sa.Column('samples', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('sensor', 'hour'),
    )

    op.create_table(
        'machine_alerts',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('rule', sa.String(length=50), nullable=False),
        sa.Column('sensor', sa.String(length=100), nullable=False),
        sa.Column('severity', sa.String(length=10), nullable=False),
        sa.Column('threshold', sa.Float(), nullable=False),
        sa.Column('value', sa.Float(), nullable=False),
        sa.Column('peak', sa.Float(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('ended_why', sa.String(length=10), nullable=True),
        sa.Column('start_request_id', sa.UUID(), nullable=True),
        sa.Column('start_told_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('end_request_id', sa.UUID(), nullable=True),
        sa.Column('end_told_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("severity IN ('warning', 'critical')", name='ck_machine_alerts_severity'),
        sa.CheckConstraint("ended_why IS NULL OR ended_why IN ('clear', 'stale')",
                           name='ck_machine_alerts_ended_why'),
        sa.ForeignKeyConstraint(['start_request_id'], ['approval_requests.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['end_request_id'], ['approval_requests.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('uq_machine_alerts_open', 'machine_alerts', ['rule', 'sensor'], unique=True,
                    postgresql_where=sa.text('ended_at IS NULL'))
    op.create_index('idx_machine_alerts_started', 'machine_alerts', ['started_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_machine_alerts_started', table_name='machine_alerts')
    op.drop_index('uq_machine_alerts_open', table_name='machine_alerts',
                  postgresql_where=sa.text('ended_at IS NULL'))
    op.drop_table('machine_alerts')
    op.drop_table('machine_readings_hourly')
    op.drop_index('idx_machine_readings_taken', table_name='machine_readings')
    op.drop_index('idx_machine_readings_sensor_taken', table_name='machine_readings')
    op.drop_table('machine_readings')
