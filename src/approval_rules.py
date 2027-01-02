"""Fixed lists and rules for approval requests: approval levels, action types and statuses.

Anything in APEX that wants to act on something Hunter should know about files an approval
request. Its type (a dotted name, e.g. scribe.doc_fix) sets its level, from the master plan's
"Approval levels by action type" table (Hunter, Dec 21, 2026):

  L1 Suggest             APEX recommends; Hunter acts. Approving only says he has seen it:
                         APEX never carries it out (apex_may_act stays false).
  L2 Draft -> approve    APEX prepares it and waits for /approve or Approve on the dashboard.
  L3 Confirm -> execute  /approve, then /confirm <code> within CONFIRM_SECONDS. A late or wrong
                         code ends the confirmation and the request waits again.
  L4 Automatic           approved at once, logged, and listed in the next morning brief, with
                         how to undo it where it can be. Never while APEX is paused: then it
                         waits for /approve like an L2.

Some actions are never done at any level (NEVER): filing one is refused.

A type's level moves: every outcome the requester reports counts. After PROMOTE_AFTER clean runs
in a row Austin offers to move it up one level, which only Hunter can do (/promote). A failure,
or Hunter correcting the result, drops it back one level at once, and Austin says so. Types in
FIXED never move up, except that those in BACK_FROM_L1, dropped to L1, may be brought back to
the master plan's level by Hunter (/promote), and never higher.

Only the owner decides: a person signed in to the dashboard as APEX_DASHBOARD_USERNAME, or Austin
passing on a message from TELEGRAM_OWNER_CHAT_ID. The database enforces the lists with CHECK
constraints.
"""

# Least to most automatic: "up" means towards L4
LEVELS = ("L1", "L2", "L3", "L4")
LEVEL_NAMES = {"L1": "Suggest", "L2": "Draft, then approve", "L3": "Confirm, then execute",
               "L4": "Automatic"}

# The master plan's table. A type matches its own entry, else the nearest entry above it
# (forge.code_change.docs is forge.code_change), else DEFAULT_LEVEL.
ACTION_LEVELS = {
    # Scribe
    "scribe.doc_fix": "L4",          # format/validation fixes to APEX docs
    "scribe.handoff": "L4",          # regenerating handoffs and changelogs
    "scribe.scope_change": "L2",     # a project's spec, decisions or scope
    # Hermes
    "hermes.summary": "L4",          # summaries, digests, tagging, voice memo transcription
    "hermes.memo_to_item": "L4",     # a voice memo into an idea, note or task (with undo)
    # Oracle
    "oracle.finding": "L1",          # findings, recommendations, reuse suggestions, kill scores
    "oracle.park_project": "L3",     # parking or killing a project
    # Idea pipeline
    "idea.score": "L4",
    "idea.to_spec": "L2",
    "idea.scaffold": "L3",           # spec -> scaffolded repo
    # Forge
    "forge.code_change": "L2",       # any code change: a PR
    "deploy.apx": "L3",              # "deploy APX"
    # Sentinel
    "sentinel.monitor": "L4",        # monitoring, alerts, data ingest
    "sentinel.restart": "L4",        # a stuck APEX service; live only after a failure test
    # Morpheus
    "machine.scheduled_mode": "L4",  # scheduled mode changes Hunter set up
    "machine.gpu_pause": "L4",       # pausing GPU jobs while Hunter is gaming
    "machine.shutdown": "L3",        # on request
    "machine.reboot": "L3",
    "machine.ups_shutdown": "L4",    # the one automatic shutdown: Austin alerts first, with time to cancel
    # Ledger
    "ledger.track": "L4",            # tracking costs, usage and income
    "money": "L1",                   # spending money, changing or cancelling a subscription
    # Ventures
    "outreach": "L2",                # posts, emails, outreach, replies to leads
    # Core
    "core.backup": "L4",
    "core.restore": "L3",            # restoring from a backup
    "core.delete_data": "L3",
    "core.db_change": "L2",          # a PR; its deploy is deploy.apx
    "secrets": "L1",                 # Hunter adds them
    # python -m src.approvals demo: requests that do nothing when decided
    "test.demo": "L2",
    "test.demo_confirm": "L3",
}
# A type the table does not know waits for Hunter's OK
DEFAULT_LEVEL = "L2"

# Never done at any level: filing one of these types is refused. Merging is Hunter's alone.
NEVER = {
    "money.trade": "live trading or moving real money (BATCH stays paper-only)",
    "git.push_main": "pushing to main",
    "forge.merge": "merging: Hunter merges every PR himself",
    "outside_model.private": "sending private code or business data to outside models",
    "secrets.use_missing": "acting on something that needs a secret APEX does not have",
}

# Never moved up, however clean their record
FIXED = ("money", "secrets", "deploy", "outreach",
         # The UPS power-loss shutdown is the one automatic shutdown
         "machine.shutdown", "machine.reboot",
         # A new repo always asks for his OK and a code (his word, Dec 31). Moved up, a failure would
         # no longer drop it: its requests are filed at L3, and only one at the type's level counts
         "idea.scaffold")

# Fixed types that, dropped to L1 by a failure, Hunter may bring back to the master plan's
# level with /promote (L3, with its confirm code), and never higher (his word, Dec 23
# and, for idea.scaffold, Dec 31)
BACK_FROM_L1 = ("machine.shutdown", "machine.reboot", "idea.scaffold")

# Clean runs in a row before Austin offers to move a type up a level
PROMOTE_AFTER = 20

STATUSES = ("pending", "awaiting_confirm", "approved", "rejected", "expired", "cancelled")
# Waiting for Hunter
OPEN = frozenset({"pending", "awaiting_confirm"})
FINISHED = frozenset({"approved", "rejected", "expired", "cancelled"})

# What the requester reports after acting, or Hunter after checking: ok counts towards moving
# up, failed and corrected drop the type back one level
OUTCOMES = ("ok", "failed", "corrected")

# How long a /confirm code works after /approve
CONFIRM_SECONDS = 60
# Digits in a confirm code
CONFIRM_CODE_DIGITS = 6

# A type is a dotted name, e.g. scribe.doc_fix or machine.shutdown
TYPE_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$"
# The reference shown in Telegram and on the dashboard, e.g. A-12
KEY_PREFIX = "A-"


def _rank(level: str) -> int:
    return LEVELS.index(level)


def _entry(kind: str, table) -> str | None:
    """The nearest entry for a type: its own, else its parent's (a.b.c, then a.b, then a)."""
    parts = kind.split(".")
    for end in range(len(parts), 0, -1):
        name = ".".join(parts[:end])
        if name in table:
            return name
    return None


def never_reason(kind: str) -> str | None:
    """Why a type may never be filed, or None."""
    name = _entry(kind, NEVER)
    return NEVER[name] if name else None


def table_level(kind: str) -> str:
    """The level the master plan gives a type."""
    name = _entry(kind, ACTION_LEVELS)
    return ACTION_LEVELS[name] if name else DEFAULT_LEVEL


def is_fixed(kind: str) -> bool:
    return _entry(kind, {name: True for name in FIXED}) is not None


def back_from_l1(kind: str) -> bool:
    """A fixed type Hunter may bring back from L1 to its table level, and no higher."""
    return _entry(kind, {name: True for name in BACK_FROM_L1}) is not None


# How much each level asks of Hunter, least first: nothing, an OK, an OK and a confirm code,
# doing it himself. Not the L-number order: an L2 asks less of him than an L3
DEMANDS = ("L4", "L2", "L3", "L1")


def _demands(level: str) -> int:
    return DEMANDS.index(level)


def in_table(kind: str) -> bool:
    """Whether the master plan's table names the type, or a parent of it."""
    return _entry(kind, ACTION_LEVELS) is not None


def level_for(base: str, asked: str | None = None, paused: bool = False) -> str:
    """A new request's level: its type's current level, or the one asked for if that asks more
    of Hunter (a requester may ask for more of him, never less: an L3 type asked for at L2 stays
    L3, with its confirm code). While APEX is paused nothing is automatic: an L4 waits for an
    OK like an L2."""
    level = max([base] + ([asked] if asked else []), key=_demands)
    if paused and level == "L4":
        level = "L2"
    return level


def down(level: str) -> str:
    """One level back after a failure or a correction: L4 to L3, L2 to L1, and L3 to L1, never
    L2, which would take away the confirm code."""
    return {"L4": "L3", "L3": "L1", "L2": "L1", "L1": "L1"}[level]


def up(level: str, kind: str | None = None) -> str:
    """One level up. From L1, a type the master plan puts at L3 or L4 goes back to L3, never
    to L2, which would skip the confirm code it had."""
    if level == "L1" and kind and table_level(kind) in ("L3", "L4"):
        return "L3"
    return LEVELS[min(_rank(level) + 1, len(LEVELS) - 1)]


def key(number: int) -> str:
    return f"{KEY_PREFIX}{number}"
