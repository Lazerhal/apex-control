"""Ledger: income from Stripe and Gumroad, read only, and the register of every project's
costs, dependencies and status.

rules.py holds the fixed lists (the database models use them), stripe.py and gumroad.py read
each source, sync.py saves what they read, register.py works out the register's figures,
seed.py adds the vendors APEX already knows, and `python -m src.ledger` checks, syncs or seeds
by hand.
"""
