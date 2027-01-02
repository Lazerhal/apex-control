"""The Ventures roles, in the order the page shows them. To add one, write a module with its Role
and name it here."""
from src.ventures.base import Role
from src.ventures.ceo import CEO
from src.ventures.cfo import CFO
from src.ventures.cmo import CMO
from src.ventures.coo import COO
from src.ventures.cro import CRO

ROLES: tuple[Role, ...] = (CEO, CFO, COO, CMO, CRO)
BY_ID = {role.id: role for role in ROLES}
