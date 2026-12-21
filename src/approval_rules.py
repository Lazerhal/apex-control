"""Fixed lists and rules for approval requests: risk levels, autonomy tiers and statuses.

Anything in APEX that wants to do something Hunter should decide on files an approval request.
Its tier says how much of him it needs:

  auto     low risk: approved at once and only logged, so the Approvals page shows it happened.
           Never while APEX is paused: then it waits for Hunter like any other.
  approve  /approve in Telegram or Approve on the dashboard.
  confirm  high risk: /approve, then /confirm <code> within CONFIRM_SECONDS. A late or wrong
           code ends the confirmation and the request waits again.

The tier comes from the risk level, raised (never lowered) by the type's own minimum and by
the tier the requester asked for. Only the owner decides: a person signed in to the dashboard
as APEX_DASHBOARD_USERNAME, or Austin passing on a message from TELEGRAM_OWNER_CHAT_ID.

The database enforces the same lists with CHECK constraints.
"""

RISK_LEVELS = ("low", "medium", "high")
TIERS = ("auto", "approve", "confirm")
RISK_TIER = {"low": "auto", "medium": "approve", "high": "confirm"}

STATUSES = ("pending", "awaiting_confirm", "approved", "rejected", "expired", "cancelled")
# Waiting for Hunter
OPEN = frozenset({"pending", "awaiting_confirm"})
FINISHED = frozenset({"approved", "rejected", "expired", "cancelled"})

# How long a /confirm code works after /approve
CONFIRM_SECONDS = 60
# Digits in a confirm code
CONFIRM_CODE_DIGITS = 6

# Types whose actions are never automatic, whatever risk level the requester gave: they spend
# money, speak for Hunter outside APEX, change what is live, or act on the machine itself
NEVER_AUTO_PREFIXES = ("money.", "outreach.", "deploy.", "machine.", "secrets.", "merge.")
# Types that always need the confirm window
ALWAYS_CONFIRM_PREFIXES = ("money.", "machine.shutdown", "machine.reboot", "secrets.")

# A type is a dotted name, e.g. forge.retry or machine.shutdown
TYPE_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$"
# The reference shown in Telegram and on the dashboard, e.g. A-12
KEY_PREFIX = "A-"


def _rank(tier: str) -> int:
    return TIERS.index(tier)


def type_minimum(kind: str) -> str:
    """The lowest tier a request of this type may have."""
    if kind.startswith(ALWAYS_CONFIRM_PREFIXES):
        return "confirm"
    if kind.startswith(NEVER_AUTO_PREFIXES):
        return "approve"
    return "auto"


def tier_for(risk_level: str, kind: str, asked: str | None = None, paused: bool = False) -> str:
    """The tier a new request gets: the highest of its risk level's, its type's minimum and the
    one asked for. While APEX is paused nothing is automatic."""
    tiers = [RISK_TIER[risk_level], type_minimum(kind)]
    if asked:
        tiers.append(asked)
    tier = max(tiers, key=_rank)
    if paused and tier == "auto":
        tier = "approve"
    return tier


def key(number: int) -> str:
    return f"{KEY_PREFIX}{number}"
