"""Fixed lists for Ledger (src/ledger): its income, and its register of costs, dependencies and
statuses. Kept apart so the database models can use them
without loading the readers.

The database enforces them with CHECK constraints: a new name needs a migration too.
"""

# Where income comes from
SOURCES = ("stripe", "gumroad")

# What one income record is. sale: money in (a Stripe charge or payment, a Gumroad sale).
# refund: money given back. dispute: a chargeback taken (negative) or won back (positive).
KINDS = ("sale", "refund", "dispute")

# Stripe balance transactions Ledger counts, by their reporting_category, with the kind each one
# is. Every other category (payouts, transfers, top-ups, Stripe's own billing fees, ...) moves
# money that was already counted, or is not income, and is skipped.
STRIPE_CATEGORIES = {
    "charge": "sale",
    "refund": "refund",
    "refund_failure": "refund",            # a refund that failed: the money came back (positive)
    "partial_capture_reversal": "refund",  # the part of a charge that was never captured
    "dispute": "dispute",
    "dispute_reversal": "dispute",
}

# For a transaction with no reporting_category (an older API version), its type instead. Every
# other type (payout, transfer, stripe_fee, ...) is not income and is skipped, except the
# unclear ones below
STRIPE_TYPES = {
    "charge": "sale",
    "payment": "sale",
    "refund": "refund",
    "payment_refund": "refund",
    "payment_failure_refund": "refund",
}
# Types that may or may not be income (an adjustment can be a dispute): with no category such a
# row is counted as not readable, never guessed
STRIPE_UNCLEAR_TYPES = frozenset({"adjustment"})

# Gumroad's currency_symbol for a sale that has no currency field, by currency. Only "$" alone
# is taken as US dollars: other dollar signs (CA$, A$) are other currencies
GUMROAD_SYMBOLS = {"$": "usd"}

# Currencies amounts are given in whole units of (no cents): Stripe's zero-decimal currencies.
# Ledger only adds up USD, but keeps the others' amounts readable
ZERO_DECIMAL = frozenset({
    "bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "ugx", "vnd", "vuv",
    "xaf", "xof", "xpf"})


# ── Costs, dependencies and statuses (the register: src/ledger/register.py) ──
# The database enforces these with CHECK constraints too: a new name needs a migration.

# What a vendor does for the projects that use it
VENDOR_CATEGORIES = (
    "hosting", "database", "payments", "email", "analytics", "monitoring", "ai", "code",
    "domain", "network", "messaging", "security", "marketing", "self-hosted", "other",
)

# How a vendor bills: the same words as a cost item's type in the projects' docs. per-use:
# amount_usd is a typical month. one-time: amount_usd was paid once and is no monthly cost
BILLING = ("fixed-monthly", "fixed-annual", "per-use", "free", "one-time")

# Where a vendor stands. Only active and cancelling ones are billed now (a cancelling plan runs
# to the end of what was paid); trial, planned, paused and cancelled ones cost nothing this month
VENDOR_STATUSES = ("active", "trial", "planned", "paused", "cancelling", "cancelled")
BILLED_STATUSES = frozenset({"active", "cancelling"})

# How a project uses a vendor: in-use takes a share of its cost, planned does not yet
DEPENDENCY_STATUSES = ("in-use", "planned")

# How much a project needs a vendor: the same words as the docs' services
CRITICALITY = ("critical", "important", "optional")

# Who wrote a vendor's row: Hunter (the Costs page or the API), or `python -m src.ledger seed`
VENDOR_SOURCES = ("hunter", "seed")

# Where a thing bought once (src/ledger/purchases.py) was booked: Austin's /bought or the Costs page
PURCHASE_SOURCES = ("telegram", "dashboard")

# Claude Code's token use (src/ledger/claude_tokens.py). Which run a session log belongs to, by
# its folder: the Forge worker's worktrees, interactive Forge worktrees, or anything else
# (Hunter's own sessions, Remote Control and Duet; their entrypoint tells those apart)
CLAUDE_ORIGINS = ("worker", "forge", "other")
# The kinds of tokens, as both sources count them: input is what was not read from the cache
CLAUDE_TOKEN_KINDS = ("input", "output", "cache_read", "cache_creation")
