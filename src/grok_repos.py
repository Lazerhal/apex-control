"""The repos whose PRs Grok may review: the grok_repos table, the one place the list is kept.

    .venv/bin/python -m src.grok_repos                                   # the list
    .venv/bin/python -m src.grok_repos add Lazerhal/newrepo --project NEW --about "a Next.js site"
    .venv/bin/python -m src.grok_repos remove Lazerhal/newrepo           # stops its reviews

Austin does the same with /grok repos, /grok add and /grok remove (only Hunter's own key may add or
remove one: a repo on the list sends its code to xAI). A repo is added only if GitHub shows it to
APEX's gh login. Removing a repo only turns it off, so its lessons stay for when it comes back.

A review, by hand or automatic, refuses any repo that is not on the list and enabled
(src/grok_review.py). If the list cannot be read, only DEFAULT_REPO (public) is reviewed.
"""
import argparse
import asyncio
import json
import re
import sys

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models import GrokRepo
from src.forge_rules import PROJECT_KEY_PATTERN
from src.grok_rules import DEFAULT_REPO, MAX_ABOUT, valid_repo


class RepoProblem(Exception):
    """Why a repo was not added or removed, in words for Hunter."""


def check_name(repo: str) -> str:
    repo = repo.strip().removeprefix("https://github.com/").removesuffix("/")
    if not valid_repo(repo):
        raise RepoProblem(f"{repo[:150]!r} is not a GitHub repo name: give it as owner/name, "
                          f"such as {DEFAULT_REPO}.")
    return repo


async def list_repos(session: AsyncSession) -> list[GrokRepo]:
    return list((await session.scalars(select(GrokRepo).order_by(GrokRepo.repo))).all())


async def enabled_repos(session: AsyncSession) -> dict[str, GrokRepo]:
    """By lower-case name: GitHub's names are not case-sensitive."""
    rows = await session.scalars(select(GrokRepo).where(GrokRepo.enabled.is_(True)))
    return {row.repo.lower(): row for row in rows}


async def find(session: AsyncSession, repo: str) -> GrokRepo | None:
    return await session.scalar(select(GrokRepo).where(func.lower(GrokRepo.repo) == repo.lower()))


async def github_name(repo: str) -> str:
    """The repo's name as GitHub has it, if APEX's gh login can see it."""
    from src.grok_review import ReviewError, gh
    try:
        found = json.loads(await gh("api", f"repos/{repo}"))
    except (ReviewError, ValueError):
        raise RepoProblem(f"GitHub does not show {repo} to APEX's gh login, so Grok could not "
                          "read its PRs. Check the name, or give that login access.") from None
    name = found.get("full_name") if isinstance(found, dict) else None
    if not isinstance(name, str) or not valid_repo(name):
        raise RepoProblem(f"GitHub's answer for {repo} has no usable name.")
    return name


async def add_repo(session: AsyncSession, repo: str, by: str, project_key: str | None = None,
                   about: str | None = None, look_up: bool = True) -> GrokRepo:
    """Adds the repo, or turns it on again. project_key and about replace the old ones only
    when given. look_up: first check that GitHub shows it to the gh login, and take its name
    as GitHub has it."""
    repo = check_name(repo)
    if project_key is not None:
        project_key = project_key.strip().upper() or None
        if project_key and not re.fullmatch(PROJECT_KEY_PATTERN, project_key):
            raise RepoProblem(f"{project_key[:20]} is not a project key (2 to 5 capital letters).")
    if about is not None:
        about = " ".join(about.split())[:MAX_ABOUT] or None
    if look_up:
        repo = await github_name(repo)
    row = await find(session, repo)
    if row is None:
        row = GrokRepo(repo=repo, added_by=by[:100], enabled=True)
        session.add(row)
    row.enabled = True
    if project_key is not None:
        row.project_key = project_key
    if about is not None:
        row.about = about
    await session.commit()
    await session.refresh(row)
    return row


async def remove_repo(session: AsyncSession, repo: str) -> GrokRepo:
    row = await find(session, check_name(repo))
    if row is None or not row.enabled:
        raise RepoProblem(f"{repo} is not on Grok's list.")
    row.enabled = False
    await session.commit()
    await session.refresh(row)
    return row


def describe(row: GrokRepo) -> str:
    parts = [row.repo]
    if row.project_key:
        parts.append(f"({row.project_key})")
    if not row.enabled:
        parts.append("off")
    return " ".join(parts)


async def _main(args) -> int:
    from src.grok_review import one_session
    async with one_session() as session:
        try:
            if args.action == "add":
                row = await add_repo(session, args.repo, "cli", args.project, args.about)
                print(f"Grok now reviews {describe(row)}.")
            elif args.action == "remove":
                row = await remove_repo(session, args.repo)
                print(f"Grok no longer reviews {row.repo}.")
            else:
                rows = await list_repos(session)
                print("\n".join(describe(row) for row in rows) or "No repos: Grok reviews none.")
        except RepoProblem as e:
            print(e, file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="grok_repos", description="The repos Grok reviews.")
    sub = parser.add_subparsers(dest="action")
    add = sub.add_parser("add", help="add a repo, or turn it on again")
    add.add_argument("repo", help="owner/name")
    add.add_argument("--project", help="the project key its reviews are logged for")
    add.add_argument("--about", help='what the code is, in a few words ("a Next.js site")')
    remove = sub.add_parser("remove", help="stop reviewing a repo")
    remove.add_argument("repo", help="owner/name")
    sub.add_parser("list", help="the repos (the default)")
    return asyncio.run(_main(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
