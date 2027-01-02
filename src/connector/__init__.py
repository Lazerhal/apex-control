"""The APEX connector: Claude sessions read APEX and propose changes, over MCP (the Model Context
Protocol). README: "Claude connector".

- src/api/routers/connector.py: the address, the two keys, the limits and the log of calls
- web.py: the door for Claude on the web, which has the reading tools only and takes no key
- reading.py: the tools the read key opens. An allowlist: what a tool gives is named field by field,
  so a new column or document section stays inside until someone adds it here
- proposals.py: the tools the propose key opens. Each files an approval request and changes nothing
  else; the connector-proposals job does what Hunter approved

No tool approves, confirms, rejects, deploys, merges, changes a setting or touches the PC.
"""
from typing import Any, Awaitable, Callable, NamedTuple

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import get_settings
from src.db.models import Project


class ToolProblem(Exception):
    """Why a call gave nothing, in words for the session that made it."""


class Tool(NamedTuple):
    name: str
    title: str
    description: str
    arguments: type[BaseModel]
    run: Callable[[AsyncSession, Any], Awaitable[dict]]


def label(project: Project) -> str:
    return project.key or project.apex_id


def not_left_out():
    """For a query's where(): without the projects in APEX_CONNECTOR_LEAVE_OUT."""
    return func.coalesce(Project.key, "").not_in(get_settings().connector_left_out)


def in_reach():
    """For a query's where(): the projects a session may know of."""
    return Project.deleted_at.is_(None) & not_left_out()


async def find_project(db: AsyncSession, ref: str) -> Project:
    """By its key (APX) or, for one without a key, its APEX ID. One that is left out is answered
    like one that doesn't exist."""
    ref = ref.strip().upper()
    found = await db.scalar(select(Project).where(
        in_reach(), (Project.key == ref) | (Project.apex_id == ref)).limit(1))
    if found is None:
        raise ToolProblem("There is no project with that key. list_projects gives the keys.")
    return found
