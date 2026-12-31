"""Semantic search by hand, in ~/repos/apex-control:

    .venv/bin/python -m src.semantic check             # what is set up and what is missing
    .venv/bin/python -m src.semantic index             # what the hourly job does, now
    .venv/bin/python -m src.semantic search "words" [--kind finding] [--project GGD] [--limit 5]

check asks the model for one vector and changes nothing.
"""
import argparse
import asyncio

from sqlalchemy import select

from src.config import get_settings
from src.db.models import Project
from src.db.session import AsyncSessionLocal
from src.llm import ProviderError
from src.semantic.embedder import Embedder
from src.semantic.index import SemanticError, index_state, require_pgvector, update_index
from src.semantic.search import LIMIT, closest
from src.semantic.sources import KINDS


async def check(settings) -> int:
    embedder, missing = Embedder.for_search(settings), 0
    print("SEMANTIC_SEARCH: " + ("on" if settings.semantic_search else "false, so nothing runs"))
    try:
        await embedder.question("test")
        print(f"Model ({embedder.model}): ok")
    except ProviderError as e:
        missing += 1
        print(f"Model ({embedder.model}): {e}")
    async with AsyncSessionLocal() as db:
        try:
            await require_pgvector(db)
            print("pgvector: ok")
        except SemanticError as e:
            missing += 1
            print(f"pgvector: {e}")
        count, newest = await index_state(db, embedder.model)
    print(f"Indexed: {count} item(s)" + (f", the newest at {newest:%Y-%m-%d %H:%M} UTC"
                                         if newest else ""))
    return int(missing > 0)


async def index(settings) -> int:
    done = await update_index(Embedder.for_index(settings))
    print(f"{done.items} item(s): {done.indexed} indexed, {done.removed} removed, "
          f"{done.failed} failed, {done.left} left for the next run"
          + (f" ({done.stopped})" if done.stopped else ""))
    if done.failed:
        print(f"Failed: {done.error}")
    return int(done.failed > 0)


async def search(settings, args) -> int:
    embedder = Embedder.for_search(settings)
    async with AsyncSessionLocal() as db:
        project_id = None
        if args.project:
            project_id = await db.scalar(select(Project.id).where(
                Project.key == args.project.upper(), Project.deleted_at.is_(None)))
            if project_id is None:
                print(f"No project with key {args.project.upper()}")
                return 1
        await require_pgvector(db)
        hits = await closest(db, await embedder.question(args.words), embedder.model,
                             kinds=args.kind, project_id=project_id, limit=args.limit)
        keys = dict((await db.execute(select(Project.id, Project.key))).tuples().all())
    for hit in hits:
        print(f"{hit.score:.2f}  {hit.kind:<8}  {keys.get(hit.project_id) or '-':<5}  {hit.title}")
    if not hits:
        print("Nothing is indexed that fits.")
    return 0


async def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.semantic",
                                     description="Search what APEX holds by meaning.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="what is set up and what is missing")
    commands.add_parser("index", help="index what is new or changed")
    find = commands.add_parser("search", help="find the closest items")
    find.add_argument("words")
    find.add_argument("--kind", action="append", choices=KINDS, help="may be given more than once")
    find.add_argument("--project", help="a project key, such as APX")
    find.add_argument("--limit", type=int, default=LIMIT, choices=range(1, 51), metavar="1-50")
    args = parser.parse_args(argv)
    settings = get_settings()
    if args.command == "check":
        return await check(settings)
    if not settings.semantic_search:
        print("SEMANTIC_SEARCH is false.")
        return 1
    try:
        return await (index(settings) if args.command == "index" else search(settings, args))
    except (SemanticError, ProviderError) as e:
        print(f"Failed: {e}")
        return 1


def main() -> None:
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
