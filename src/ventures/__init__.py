"""Ventures, APEX's business side: roles that prepare drafts for Hunter's word.

- base.py      what a role is, and a line of its view
- roles.py     the roles there are. To add one: a module with its Role, and its name in ROLES
- ceo.py, cfo.py, coo.py   views over what Oracle, Ledger, Sentinel and Forge already store
- cmo.py       marketing, with promotion.py: what could be said about a live project, and where
- newsletter.py   the CMO's newsletter issues, from what a project published (published.py). An approved
  one goes into Listmonk as a draft campaign (listmonk.py)
- cro.py       sales for the machine shop: shop.py has its facts and what Hunter asks for, shop_words.py
               has the local model write it, and shop_checks.py marks what rests on nothing he said
- drafts.py    what a draft is, and how it is filed, changed and listed

A draft is an approval request of type outreach.<kind>, so it is at L2 for good
(src/approval_rules.py): it waits for Hunter's /approve or the page. Nothing in this package sends
or posts anything. An approved draft is ready for him to copy.
"""
