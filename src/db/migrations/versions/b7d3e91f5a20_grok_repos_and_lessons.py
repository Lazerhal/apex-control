"""grok_repos, grok_lessons and grok_learn_marks: the repos Grok may review, and what it learns
to check for (src/grok_repos.py, src/grok_lessons.py)

Revision ID: b7d3e91f5a20
Revises: a6d2e9c4b183
Create Date: 2026-12-25 01:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7d3e91f5a20'
down_revision: Union[str, Sequence[str], None] = 'a6d2e9c4b183'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Written out rather than imported, so this migration never changes when the app's lists do
REPO_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$"
KEY_PATTERN = r"^[A-Z]{2,5}$"
STATUSES = ("proposed", "approved", "rejected")
SOURCES = ("hunter", "fix", "coderabbit", "finding")
KINDS = ("fix", "coderabbit")
LESSON_KINDS = ("check", "false_alarm")
# apex-control was reviewed alone until now. Hunter added the three private repos on Dec 24, 2026
# ("Yes I want to use grok as a code review for those")
REPOS = (
    ("Lazerhal/apex-control", "APX", "a Python (FastAPI, SQLAlchemy, Telegram bot) and Next.js project"),
    ("Lazerhal/voltforge", "VLF", None),
    ("Lazerhal/huntfishdaily", "GGD", None),
    ("Lazerhal/project-planner", "DCL", None),
)


def _in(names) -> str:
    return "(" + ", ".join(f"'{name}'" for name in names) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    repos = op.create_table(
        'grok_repos',
        sa.Column('repo', sa.String(length=140), nullable=False),
        sa.Column('project_key', sa.String(length=5), nullable=True),
        sa.Column('about', sa.String(length=200), nullable=True),
        sa.Column('enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('added_by', sa.String(length=100), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint(f"repo ~ '{REPO_PATTERN}'", name='ck_grok_repos_repo'),
        sa.CheckConstraint(f"project_key IS NULL OR project_key ~ '{KEY_PATTERN}'",
                           name='ck_grok_repos_project_key'),
        sa.PrimaryKeyConstraint('repo'),
    )
    op.create_table(
        'grok_lessons',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('repo', sa.String(length=140), nullable=True),
        sa.Column('text', sa.String(length=300), nullable=False),
        sa.Column('kind', sa.String(length=12), server_default='check', nullable=False),
        sa.Column('source', sa.String(length=12), nullable=False),
        sa.Column('source_url', sa.String(length=300), nullable=True),
        sa.Column('status', sa.String(length=10), server_default='proposed', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('decided_by', sa.String(length=100), nullable=True),
        sa.CheckConstraint(f"status IN {_in(STATUSES)}", name='ck_grok_lessons_status'),
        sa.CheckConstraint(f"source IN {_in(SOURCES)}", name='ck_grok_lessons_source'),
        sa.CheckConstraint(f"kind IN {_in(LESSON_KINDS)}", name='ck_grok_lessons_kind'),
        sa.CheckConstraint(f"repo IS NULL OR repo ~ '{REPO_PATTERN}'", name='ck_grok_lessons_repo'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('idx_grok_lessons_repo_status', 'grok_lessons', ['repo', 'status'])
    op.create_table(
        'grok_learn_marks',
        sa.Column('repo', sa.String(length=140), nullable=False),
        sa.Column('pr_number', sa.Integer(), nullable=False),
        sa.Column('kind', sa.String(length=12), nullable=False),
        sa.Column('lessons', sa.Integer(), server_default='0', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
                  nullable=False),
        sa.CheckConstraint(f"kind IN {_in(KINDS)}", name='ck_grok_learn_marks_kind'),
        sa.PrimaryKeyConstraint('repo', 'pr_number', 'kind'),
    )
    op.bulk_insert(repos, [{"repo": repo, "project_key": key, "about": about, "enabled": True,
                            "added_by": "migration b7d3e91f5a20"} for repo, key, about in REPOS])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('grok_learn_marks')
    op.drop_index('idx_grok_lessons_repo_status', table_name='grok_lessons')
    op.drop_table('grok_lessons')
    op.drop_table('grok_repos')
