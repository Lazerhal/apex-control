"""forge foundation: event modules, project keys, change requests

Revision ID: 7c3e9a1d5b24
Revises: 00ee6ed71560
Create Date: 2026-12-08 02:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7c3e9a1d5b24'
down_revision: Union[str, Sequence[str], None] = '00ee6ed71560'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
MODULES = "('forge', 'sentinel', 'austin', 'scout', 'ledger', 'scribe', 'oracle', 'nexus', 'core')"
MODELS = "('claude', 'nemotron', 'local')"
STATUSES = ("('queued', 'planning', 'building', 'review', 'approved', "
            "'merged', 'rejected', 'failed', 'cancelled')")

# Project names that get each key, compared ignoring case, spaces and punctuation
KEY_NAMES = {
    "APX": ["apex", "apexcontrol"],
    "GGD": ["geargamedaily"],
    "DCL": ["diycutlist"],
    "VLF": ["voltforge"],
    "BAT": ["batch"],
}


def upgrade() -> None:
    """Upgrade schema."""
    # ── events.module ──
    # Adding a column with a constant default does not rewrite the table
    op.add_column('events', sa.Column('module', sa.String(length=20), server_default='core',
                                      nullable=False))
    op.execute("UPDATE events SET module = 'austin' WHERE source = 'bot'")
    op.create_check_constraint('ck_events_module', 'events', f"module IN {MODULES}")
    op.create_index('idx_events_module_created', 'events', ['module', 'created_at'], unique=False)

    # ── projects.key ──
    op.add_column('projects', sa.Column('key', sa.String(length=5), nullable=True))
    op.create_check_constraint('ck_projects_key_format', 'projects', "key ~ '^[A-Z]{2,5}$'")
    op.create_index('uq_projects_key_live', 'projects', ['key'], unique=True,
                    postgresql_where=sa.text('deleted_at IS NULL'))
    for key, names in KEY_NAMES.items():
        # Only when exactly one live project matches: two would break the unique index
        op.get_bind().execute(sa.text("""
            UPDATE projects SET key = :key
            WHERE id = (
                SELECT min(id::text)::uuid FROM projects
                WHERE deleted_at IS NULL
                  AND regexp_replace(lower(name), '[^a-z0-9]', '', 'g') = ANY(:names)
                HAVING count(*) = 1)
        """), {"key": key, "names": names})
    # APEX itself, if no project already has its key
    op.execute("""
        WITH apex AS (
            INSERT INTO projects (id, apex_id, key, name, type, stage, owner, github_repo,
                                  repo_visibility, primary_branch, monthly_cost_usd,
                                  monthly_revenue_usd, cost_efficiency_flag, completeness_score,
                                  metadata)
            SELECT gen_random_uuid(),
                   'APEX-INFRA-' || to_char(now(), 'YYYYMM') || '-'
                       || upper(substr(md5(random()::text), 1, 4)),
                   'APX', 'APEX', 'infrastructure', 'active-development', 'Hunter Lazenby',
                   'https://github.com/Lazerhal/apex-control', 'public', 'main', 0, 0,
                   'healthy', 0, '{}'::jsonb
            WHERE NOT EXISTS (SELECT 1 FROM projects WHERE key = 'APX' AND deleted_at IS NULL)
            RETURNING id)
        INSERT INTO doc_sync_states (id, project_id, sync_status, last_db_write)
        SELECT gen_random_uuid(), id, 'in_sync', now() FROM apex
    """)

    # ── change_requests ──
    op.create_table('change_requests',
    sa.Column('id', sa.UUID(), nullable=False),
    sa.Column('key', sa.String(length=20), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('requested_by', sa.String(length=100), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('model', sa.String(length=20), server_default='claude', nullable=False),
    sa.Column('status', sa.String(length=20), server_default='queued', nullable=False),
    sa.Column('branch', sa.String(length=200), nullable=True),
    sa.Column('worktree_path', sa.String(length=500), nullable=True),
    sa.Column('pr_url', sa.String(length=500), nullable=True),
    sa.Column('pr_number', sa.Integer(), nullable=True),
    sa.Column('turns_used', sa.Integer(), server_default='0', nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('key'),
    sa.UniqueConstraint('project_id', 'number', name='uq_change_requests_project_number'),
    sa.CheckConstraint(f"model IN {MODELS}", name='ck_change_requests_model'),
    sa.CheckConstraint(f"status IN {STATUSES}", name='ck_change_requests_status'),
    sa.CheckConstraint('turns_used >= 0', name='ck_change_requests_turns_used'),
    )
    op.create_index('idx_change_requests_status_created', 'change_requests',
                    ['status', 'created_at'], unique=False)
    op.create_index('idx_change_requests_project_created', 'change_requests',
                    ['project_id', 'created_at'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('idx_change_requests_project_created', table_name='change_requests')
    op.drop_index('idx_change_requests_status_created', table_name='change_requests')
    op.drop_table('change_requests')
    op.drop_index('uq_projects_key_live', table_name='projects')
    op.drop_constraint('ck_projects_key_format', 'projects', type_='check')
    op.drop_column('projects', 'key')
    op.drop_index('idx_events_module_created', table_name='events')
    op.drop_constraint('ck_events_module', 'events', type_='check')
    op.drop_column('events', 'module')
