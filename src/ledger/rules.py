"""Fixed lists for Ledger's income (src/ledger), kept apart so the database models can use them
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

# Gumroad's currency_symbol for a sale that has no currency field, by currency. Only "$" alone
# is taken as US dollars: other dollar signs (CA$, A$) are other currencies
GUMROAD_SYMBOLS = {"$": "usd"}

# Currencies amounts are given in whole units of (no cents): Stripe's zero-decimal currencies.
# Ledger only adds up USD, but keeps the others' amounts readable
ZERO_DECIMAL = frozenset({
    "bif", "clp", "djf", "gnf", "jpy", "kmf", "krw", "mga", "pyg", "rwf", "ugx", "vnd", "vuv",
    "xaf", "xof", "xpf"})
