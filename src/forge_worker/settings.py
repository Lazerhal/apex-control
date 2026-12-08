"""The Forge worker's own settings, separate from the app's. Never read from a .env file."""
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FORGE_", env_file=None, case_sensitive=False,
                                      hide_input_in_errors=True)  # errors must not print the URL

    database_url: str
    # Where each change request gets its worktree, e.g. ~/forge-worktrees/APX-12
    worktree_root: Path = Path.home() / "forge-worktrees"
    # Allow/deny rules Claude runs under: the same file interactive Forge sessions use
    rules_file: Path = Path.home() / "repos" / ".claude" / "settings.json"
    claude_bin: str = "claude"
    git_bin: str = "git"
    gh_bin: str = "gh"
    claude_model: str = ""  # empty: Claude Code's default
    max_turns: int = Field(40, ge=1, le=500)
    timeout_minutes: float = Field(45, gt=0)
    poll_seconds: float = Field(10, gt=0)
    command_timeout_seconds: float = Field(300, gt=0)  # each git or gh command
    # How often a build checks whether its request was cancelled meanwhile
    status_check_seconds: float = Field(15, gt=0)
