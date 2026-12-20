"""The overnight batch: work for the local model while nobody waits on it, kept for review.

Runs once a night, on the "local" model in LiteLLM only (qwen3:14b on this PC), so private repos
never leave the PC. Nothing it makes is used without a person:

1. Local reviews: every open PR of apex-control by the owner or the worker that has none for its
   latest commit gets one, as an advisory comment (src/local_review.py).
2. Document drafts: for each project, each document Scribe shows as missing something is drafted
   from the project's repo into night_drafts_dir/<KEY>/, never into Scribe's own folder. A draft
   is kept only if Scribe can read it back without a problem. Copying it in is a person's choice.

At the end Austin tells the owner what was done. Turned on with NIGHT_BATCH_ENABLED=true.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import select

from src import llm, local_review
from src.config import get_settings
from src.db.models import Project
from src.db.session import AsyncSessionLocal
from src.grok_review import REPO, ReviewError, check_pr, gh
from src.scribe.markdown import parse
from src.scribe.schema import FILES, load
from src.scribe.validate import validate
from src.supervisor import send

logger = logging.getLogger(__name__)

# What can be drafted from a repo. Costs, metrics, risks, decisions and handoffs need a person
DRAFTED = ("docs/project-overview.md", "docs/repo-access.md", "docs/tech-stack.md",
           "docs/environment-variables.md", "docs/integrations.md", "docs/what-works.md")
MISSING = "*Missing*"
FACTS = 24_000  # characters of repo facts: with the file and the answer, inside 16,384 tokens
ANSWER_TOKENS = 4096
MODEL_ERRORS = 3  # in a row, before the drafts stop
PR_LIMIT = 200
SKIP_DIRS = {".git", "node_modules", ".next", "dist", "build", ".venv", "venv", "__pycache__",
             "coverage", ".turbo", ".cache"}
CODE = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py"}
ENV_NAME = re.compile(r"(?:process\.env\.|import\.meta\.env\.|os\.environ(?:\.get)?\(?\[?[\"']"
                      r"|getenv\([\"'])([A-Z][A-Z0-9_]{2,})")
ABOUT = ("README.md", "package.json", "requirements.txt", "pyproject.toml", "railway.json",
         "render.yaml", "vercel.json", "netlify.toml", "Dockerfile")

SYSTEM = """You fill in a project's documentation file. You get the file as it is now, with *Missing* where
a value is missing, how each field is written, and facts from the project's repository.
Rules:
- Answer with the whole file and nothing else: same front matter, same headings, same table columns.
- Replace *Missing* only where the facts support a value. Where they do not, leave *Missing*.
- Never change a value that is already there.
- Never write a secret value. Environment variables: names only, and Sensitive is yes for keys, tokens,
  passwords, secrets and database URLs.
- Be specific and short. Do not invent services, features or versions the facts do not show."""


@dataclass
class Report:
    reviewed: list[int] = field(default_factory=list)
    drafted: dict[str, list[str]] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)

    def message(self) -> str:
        lines = ["🌙 Overnight batch"]
        if self.reviewed:
            lines.append("Local reviews: " + ", ".join(f"#{n}" for n in self.reviewed))
        for key, names in self.drafted.items():
            lines.append(f"{key} drafts: " + ", ".join(Path(n).stem for n in names))
        if self.drafted:
            lines.append(f"Drafts are in {get_settings().night_drafts_dir}, to check before copying in.")
        if self.failed:
            lines.append("Not done: " + "; ".join(self.failed))
        return "\n".join(lines)


async def review_open_prs(report: Report) -> None:
    prs = json.loads(await gh("pr", "list", "-R", REPO, "--state", "open", "--limit", str(PR_LIMIT), "--json",
                              "number,headRefOid,author,isCrossRepository,state"))
    for pr in prs:
        try:
            check_pr(pr, "PUBLIC")  # the code stays on this PC; the other checks are the same
        except ReviewError:
            continue
        number = pr["number"]
        comments = json.loads(await gh("pr", "view", str(number), "-R", REPO, "--json", "comments"))
        heading = f"### Local review of {pr['headRefOid'][:7]}"
        if any(heading in (c.get("body") or "") for c in comments.get("comments", [])):
            continue
        try:
            await local_review.review(number)
            report.reviewed.append(number)
        except ReviewError as e:
            report.failed.append(f"review of #{number}: {e}")


def formats(name: str) -> str:
    """How each field of the file is written, from the schema: the model invents columns otherwise."""
    lines, schema = [], load()
    for section_name in FILES[name]:
        for spec in schema[section_name].fields.values():
            if spec.type == "enum":
                lines.append(f'{spec.title} is one of: {", ".join(spec.values)}')
            if spec.item == "row":
                header = " | ".join(c.title for c in spec.columns)
                lines.append(f'"### {spec.title}" is a table with exactly these columns: | {header} |')
                lines += [f'  Its column {c.title} is one of: {", ".join(c.values)}'
                          for c in spec.columns if c.type == "enum"]
            elif spec.type == "dict":
                lines.append(f'"### {spec.title}" is lines like "- Python: 3.12" (name, colon, value)')
            elif spec.type == "list":
                lines.append(f'"### {spec.title}" is lines starting with "- "')
    return "\n".join(lines)


def _files(repo: Path):
    for path in sorted(repo.rglob("*")):
        rel = path.relative_to(repo)
        # Never a .env file, nor anything in a folder that is not the project's own code
        if any(part in SKIP_DIRS for part in rel.parts) or path.name.startswith(".env") \
                or path.is_symlink():
            continue
        yield path, rel


def facts(repo: Path) -> str:
    """What the repo says about itself: its files, its own description, the names (never values)
    of the environment variables its code reads, and its recent commits."""
    parts = ["Files (two levels):\n" + "\n".join(str(rel) for _, rel in _files(repo)
                                                if len(rel.parts) <= 2)[:6000]]
    for name in ABOUT:
        path = repo / name
        if path.is_file() and not path.is_symlink():
            text = path.read_text(errors="replace")
            if name == "package.json":
                try:
                    data = json.loads(text)
                    text = json.dumps({k: data.get(k) for k in ("name", "engines", "scripts",
                                                                 "dependencies", "devDependencies")})
                except ValueError:
                    pass
            parts.append(f"{name}:\n{text[:5000]}")
    names = set()
    for path, _ in _files(repo):
        if path.suffix in CODE and path.is_file() and path.stat().st_size < 500_000:
            names.update(ENV_NAME.findall(path.read_text(errors="replace")))
    parts.append("Environment variable names used in the code: " + ", ".join(sorted(names)))
    log = subprocess.run(["git", "-C", str(repo), "log", "-25", "--format=%as %s"],
                         capture_output=True, text=True, timeout=30).stdout
    parts.append("Recent commits:\n" + log)
    return "\n\n".join(parts)[:FACTS]


def _clean(answer: str) -> str:
    return re.sub(r"^```[a-z]*\n|\n```\s*$", "", answer.strip()) + "\n"


def problems_in(name: str, text: str, identity: dict) -> list[str]:
    """What Scribe would find wrong in this file: how it is written, and its values."""
    parsed = parse({name: text})
    if parsed.problems:
        return list(parsed.problems)
    report = validate(parsed.data, identity.get("type") or "", identity.get("stage") or "",
                      date.today())
    return [str(p) for p in report.problems if p.section in FILES[name] and p.severity != "warning"]


async def draft_file(model, name: str, current: str, overview: str, repo_facts: str) -> str | None:
    """A draft of one file that Scribe reads and accepts without a problem, or None. Two tries."""
    identity = parse({"docs/project-overview.md": overview}).data["project-identity"]
    problems: list[str] = []
    for _ in range(2):
        ask = (f"Project overview, for context:\n{overview}\n\nRepository facts:\n{repo_facts}\n\n"
               f"How the fields are written:\n{formats(name)}\n\nThe file to fill in ({name}):\n{current}")
        if problems:
            ask += "\n\nYour last answer had these problems, fix them:\n" + "\n".join(problems[:10])
        answer = _clean(await model.complete(SYSTEM, ask, task_type="night.doc_draft", sensitive=True))
        problems = problems_in(name, answer, identity)
        if not problems:
            return answer if answer != current else None
    return None


async def projects() -> list[tuple[str | None, str | None]]:
    """Each project's key and local repo folder."""
    async with AsyncSessionLocal() as session:
        return list((await session.execute(
            select(Project.key, Project.local_path).where(Project.deleted_at.is_(None))
            .order_by(Project.created_at))).all())


class ModelDown(Exception):
    """The model failed several times in a row: the rest would fail the same way."""


def _save(target: Path, text: str) -> None:
    """Whole or not at all, so a draft cut off by a crash is never taken for a finished one."""
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = target.with_name(target.name + ".part")
    temporary.write_text(text)
    temporary.chmod(0o600)
    os.replace(temporary, target)


async def draft_project(report: Report, model, key: str, repo: Path, folder: Path, drafts: Path,
                        errors_in_a_row: list[int]) -> None:
    overview_file = folder / "docs/project-overview.md"
    overview = overview_file.read_text() if overview_file.exists() else ""
    identity = parse({"docs/project-overview.md": overview}).data.get("project-identity", {})
    if not identity.get("type") or not identity.get("stage"):
        report.failed.append(f"{key}: its project overview gives no type and stage")
        return
    repo_facts = None
    for name in DRAFTED:
        live, target = folder / name, drafts / key / name
        if not live.exists() or MISSING not in (current := live.read_text()):
            continue
        if target.exists() and target.stat().st_mtime >= live.stat().st_mtime:
            continue  # drafted since the file last changed
        # Reading a repo takes a while: not on the API's event loop
        repo_facts = repo_facts or await asyncio.to_thread(facts, repo)
        try:
            draft = await draft_file(model, name, current, overview, repo_facts)
            errors_in_a_row[0] = 0
        except llm.ProviderError as e:
            report.failed.append(f"{key} {Path(name).stem}: {e}")
            errors_in_a_row[0] += 1
            if errors_in_a_row[0] >= MODEL_ERRORS:
                raise ModelDown from None
            continue
        if draft:
            _save(target, draft)
            report.drafted.setdefault(key, []).append(name)


async def draft_documents(report: Report, model, projects: list[tuple[str | None, str | None]]) -> None:
    settings = get_settings()
    docs, drafts = Path(settings.scribe_docs_dir).expanduser(), Path(settings.night_drafts_dir).expanduser()
    errors_in_a_row = [0]
    for key, local_path in projects:
        repo = Path(local_path).expanduser() if local_path else None
        folder = docs / (key or "")
        if not key or not repo or not (repo / ".git").exists() or not folder.is_dir():
            continue
        try:
            await draft_project(report, model, key, repo, folder, drafts, errors_in_a_row)
        except ModelDown:
            report.failed.append(f"drafts stopped after {MODEL_ERRORS} model errors in a row")
            return
        except Exception as e:  # one project's trouble must not cost the others their drafts
            logger.exception("The drafts of %s failed", key)
            report.failed.append(f"{key} drafts: {type(e).__name__}")


async def run_night_batch() -> None:
    """The scheduled job."""
    settings = get_settings()
    if not settings.night_batch_enabled:
        return
    report = Report()
    try:
        try:
            await review_open_prs(report)
        except Exception as e:
            logger.exception("The local reviews failed")
            report.failed.append(f"reviews: {e if isinstance(e, ReviewError) else type(e).__name__}")
        model = llm.RoutedModel("local", settings.litellm_apex_key, max_tokens=ANSWER_TOKENS)
        await draft_documents(report, model, await projects())
    finally:  # what was done is told even if something above failed
        if (report.reviewed or report.drafted or report.failed) and settings.telegram_bot_token:
            await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, report.message())
    if report.failed:
        raise RuntimeError(f"{len(report.failed)} parts of the overnight batch failed")
