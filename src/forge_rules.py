"""Fixed lists and rules for event modules and Forge change requests.

The database enforces the same lists with CHECK constraints; the transition rules live only here.
"""

# Which part of APEX an event belongs to
MODULES = ("forge", "sentinel", "austin", "scout", "ledger", "scribe", "oracle", "nexus", "core")
DEFAULT_MODULE = "core"

CR_MODELS = ("claude", "nemotron", "local", "grok")
CR_STATUSES = ("queued", "planning", "building", "review", "approved",
               "merged", "rejected", "failed", "cancelled")

# Allowed status changes. merged, rejected and cancelled are final; failed may be queued again.
TRANSITIONS: dict[str, frozenset[str]] = {
    # Only the Forge worker moves a request to building, and only from queued. A planned
    # request goes back to queued for the worker. review -> building (a rebuild) waits until
    # the worker supports rebuilds.
    "queued": frozenset({"planning", "building", "rejected", "failed", "cancelled"}),
    "planning": frozenset({"queued", "rejected", "failed", "cancelled"}),
    "building": frozenset({"review", "failed", "cancelled"}),
    "review": frozenset({"approved", "rejected", "failed", "cancelled"}),
    "approved": frozenset({"merged", "failed", "cancelled"}),
    "failed": frozenset({"queued"}),
    "merged": frozenset(),
    "rejected": frozenset(),
    "cancelled": frozenset(),
}
FINISHED = frozenset({"merged", "rejected", "failed", "cancelled"})
# What /forge cancel may cancel from Telegram: a request waiting for the worker, or being
# built. Others (review: a PR is waiting for a person) are cancelled from the dashboard.
CANCELLABLE_FROM_TELEGRAM = ("queued", "building")

# The projects whose repos are public: the only ones an outside model (nemotron, grok) may work on.
# The worker also checks that the checkout's origin is this repo, and that GitHub says it is
# public. Grok may review PRs of private repos (src/grok_repos.py), but not build in them
PUBLIC_REPOS = {"APX": "https://github.com/Lazerhal/apex-control"}
PUBLIC_REPO_KEYS = frozenset(PUBLIC_REPOS)
OUTSIDE_MODELS = frozenset({"nemotron", "grok"})

PROJECT_KEY_PATTERN = r"^[A-Z]{2,5}$"
# Words of Austin's commands that stand where a project key may, so a project with one as its key could
# not be named there: /forge GROK Add a page would be Grok's job for a project ADD
RESERVED_KEYS = frozenset({"GROK", "LITE", "HIDE", "TODAY"})


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


def key_refusal(key: str) -> str | None:
    """Why no project may get this key, or None. Its form is PROJECT_KEY_PATTERN's to check."""
    if key in RESERVED_KEYS:
        return f"{key} can't be a project key: it is a word in Austin's commands"
    return None


def model_refusal(model: str, project_key: str) -> str | None:
    """Why this model may not work on this project, or None if it may."""
    if model in OUTSIDE_MODELS and project_key not in PUBLIC_REPO_KEYS:
        allowed = ", ".join(sorted(PUBLIC_REPO_KEYS))
        return (f"model '{model}' may only be used on public repos ({allowed}); "
                f"{project_key} is not one of them")
    return None


def sql_list(values) -> str:
    """values as a SQL list of string literals, for CHECK constraints."""
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"
