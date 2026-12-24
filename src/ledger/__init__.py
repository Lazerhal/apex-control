"""Ledger: income from Stripe and Gumroad, read only, next to what APEX knows about costs.

rules.py holds the fixed lists (the database models use them), stripe.py and gumroad.py read
each source, sync.py saves what they read, and `python -m src.ledger` checks or syncs by hand.
"""
