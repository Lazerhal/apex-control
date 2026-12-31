"""The Forge worker's own settings, separate from the app's. Never read from a .env file."""
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FORGE_", env_file=None, case_sensitive=False,
                                      hide_input_in_errors=True)  # errors must not print the URL

    database_url: str
    # Where each change request gets its worktree, e.g. ~/forge-worktrees/worker/APX-12.
    # Only the worker uses this folder: interactive Forge worktrees live one level up.
    worktree_root: Path = Field(Path.home() / "forge-worktrees" / "worker", validate_default=True)
    # Allow/deny rules Claude runs under: the same file interactive Forge sessions use
    rules_file: Path = Path.home() / "repos" / ".claude" / "settings.json"
    claude_bin: str = "claude"
    git_bin: str = "git"
    gh_bin: str = "gh"
    # A gh config folder with the worker's own GitHub login (see the README). With it, only the
    # worker's own GitHub calls are logged in, and gh is logged out by default for Claude and npm.
    # Empty: everything uses the gh login of the user the worker runs as
    gh_config_dir: Path | None = None
    # For npm ci before Claude starts. Give an absolute path if npm is not on the service's PATH
    npm_bin: str = "npm"
    npm_timeout_seconds: float = Field(600, gt=0)  # each npm ci
    claude_model: str = ""  # empty: Claude Code's default
    max_turns: int = Field(40, ge=1, le=500)
    timeout_minutes: float = Field(45, gt=0)
    # Forge Lite (requests for the model nemotron): OpenCode in a bubblewrap sandbox
    lite_bin: str = "opencode"
    bwrap_bin: str = "bwrap"
    lite_model: str = "nvidia/nemotron-3-ultra-550b-a55b"  # as NVIDIA's API names it
    # Holds only the NVIDIA key, mode 600. Its own key, not Scout's
    lite_key_file: Path = Path.home() / ".config" / "apex" / "forge-lite-nvidia.key"
    # The Grok lane (requests for the model grok): Grok Build in the same sandbox. A trial: its one
    # switch, off unless FORGE_GROK=true
    grok: bool = False
    grok_bin: str = "grok"
    grok_model: str = ""  # empty: Grok's default
    grok_effort: str = "medium"  # Grok's --reasoning-effort
    # Kept for Grok's reviews: no job starts once 100 minus this percent of the plan's allowance for
    # the period is used, nor once this many ran in the last 7 days
    grok_reserve_percent: int = Field(50, ge=0, le=100)
    grok_jobs_per_week: int = Field(10, ge=0)
    # Pictures of the pages a request changes (pages.py). Empty: none are taken. With it, the pictures
    # wait in worktree_root/PICTURES_DIR for the API's forge-look job, which reads them
    look_browser: str = ""
    poll_seconds: float = Field(10, gt=0)
    # How long a worktree or branch that could not be cleaned up is left before the next try
    cleanup_retry_seconds: float = Field(600, ge=0)
    command_timeout_seconds: float = Field(300, gt=0)  # each git or gh command
    # How often a build checks whether its request was cancelled meanwhile
    status_check_seconds: float = Field(15, gt=0)

    @field_validator("gh_config_dir", mode="before")
    @classmethod
    def absolute_gh_config_dir(cls, value):
        # An empty path would mean the current folder
        return Path(value).expanduser().resolve() if value and str(value).strip() else None

    @field_validator("lite_key_file")
    @classmethod
    def expand_lite_key_file(cls, value: Path) -> Path:
        return value.expanduser()  # systemd leaves a ~ in an EnvironmentFile as it is

    @field_validator("worktree_root")
    @classmethod
    def absolute_worktree_root(cls, value: Path) -> Path:
        # git runs in the project's checkout and Claude in the worktree: a relative root would
        # mean a different folder to each
        return value.expanduser().resolve()
