"""The doc freshness monitor: says when a project's code changed and its documents didn't.

    .venv/bin/python -m src.scribe.freshness          # every active project, saves nothing
    .venv/bin/python -m src.scribe.freshness GGD      # one
    .venv/bin/python -m src.scribe.freshness --save   # what the hourly job does, now

Each document that describes the code (doc_memory.WATCHED) is compared with what the code did since
that document last changed. The code is the main branch in the project's checkout, as it was a day
ago, so that a session has the day to write its documents. It is only read, with git: nothing is
fetched, and the working folder and .env files are never opened. No model is involved, so nothing is
guessed:

- environment variables: names the code or a committed .env.example now reads and the document
  doesn't list, and listed ones the code stopped reading
- tech stack (and how to run and deploy it): dependencies that came or that went while the document
  still names them, another Node or Python, changed start scripts, changed Docker and hosting files
- integrations: a known service that came into the code, or left it
- what works: MANY_CHANGES or more on the main branch, the newest LONG_AFTER or more after the
  document's last change

Without a checkout on this PC there is only the time of the newest commit on GitHub, from the GitHub
ingestor, to set against the documents' last change.

What it finds goes three ways: the project's freshness warning (the Reports page), its documents'
warnings (GET /docs, /missing in Austin), and one doc-fix finding for the project, kept up to date
and marked quiet once the documents are changed. Marking that finding done or rejected says that the
documents are right as they are: the next check starts from the code this one saw. The documents
themselves are never changed here.
"""
import argparse
import asyncio
import json
import logging
import re
import sys
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from sqlalchemy import select, update

from src.db.models import Project, Recommendation, RepoActivity
from src.db.session import AsyncSessionLocal
from src.events import emit
from src.findings_ingest.sources import REF_PREFIX, Draft
from src.github_ingest import repo_name
from src.scribe import doc_memory
from src.scribe.handoff import GitFailed, _git, one_line
from src.scribe.schema import FILES, title_of
from src.scribe.store import Store, live_projects, zone
from src.scribe.sync import folder_of, sync_project

logger = logging.getLogger(__name__)

TECH, ENVIRONMENT, SERVICES, WORKS = doc_memory.WATCHED
GRACE = timedelta(days=1)
MANY_CHANGES = 10
LONG_AFTER = timedelta(days=14)
CLOSED = ("done", "rejected")
SOURCE = "scribe"
FAMILY = f"{SOURCE} docs "  # and the memory's round: what its finding is found by
NAMES_SHOWN = 8
MANIFESTS_READ = 40

# ── What the code says ────────────────────────────────────────────

CODE = tuple(f"*.{ending}" for ending in ("py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "vue"))
# The same names as night_batch.ENV_NAME finds, written for git grep
ENV_READ = (r"(process\.env\.|import\.meta\.env\.|os\.environ(\.get)?\(?\[?[\"']|getenv\([\"'])"
            r"[A-Z][A-Z0-9_]+")
# Committed lists of names, with no real values in them. Only "NAME=" ever leaves git
ENV_LISTS = ("*.env.example", "*.env.sample", "*.env.template")
ENV_LISTED = r"^[# ]*(export )?[A-Z][A-Z0-9_]+="
NAME = re.compile(r"[A-Z][A-Z0-9_]+")
# Set by Node, Vite, the shell or the host, not by the project
NOT_SETTINGS = frozenset(("NODE_ENV", "CI", "HOME", "PATH", "PWD", "USER", "SHELL", "LANG", "TZ",
                          "TMPDIR", "TEMP", "DEV", "PROD", "SSR", "MODE", "BASE_URL", "VITEST",
                          "XDG_CONFIG_HOME", "XDG_STATE_HOME", "PYTEST_CURRENT_TEST"))
SKIPPED = frozenset((".git", "node_modules", "vendor", "dist", "build", ".next", "coverage", "test",
                     "tests", "__tests__", "e2e", "fixtures", "testdata", "cypress"))
TEST_FILE = re.compile(r"(?:^test_.*|.*_test|.*[.-](?:test|spec|stories)|^conftest)\.\w+$")
REQUIREMENTS = re.compile(r"requirements(?:[-_.](?!dev|test|lint|doc)\w+)*\.txt")
PACKAGE = re.compile(r"(?:@[\w.-]+/)?[A-Za-z0-9][\w.-]*")
# How a project is run and hosted, at the top of the repo or one folder down
RUN_FILES = frozenset((
    "dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
    "procfile", "railway.json", "railway.toml", "render.yaml", "vercel.json", "netlify.toml",
    "fly.toml", "nixpacks.toml", ".nvmrc", ".node-version", ".python-version", "runtime.txt"))
SCRIPTS = ("start", "dev", "build")

# Services by the words that give them away in a dependency's or a variable's name
KNOWN_SERVICES = {
    "Stripe": ("stripe",), "PayPal": ("paypal",), "Gumroad": ("gumroad",), "Shopify": ("shopify",),
    "Supabase": ("supabase",), "Firebase": ("firebase",), "Clerk": ("clerk",), "Auth0": ("auth0",),
    "Sentry": ("sentry",), "PostHog": ("posthog",), "Plausible": ("plausible",),
    "Langfuse": ("langfuse",), "Resend": ("resend",), "SendGrid": ("sendgrid",),
    "Mailchimp": ("mailchimp",), "Listmonk": ("listmonk",), "Twilio": ("twilio",),
    "Telegram": ("telegram",), "Slack": ("slack",), "Discord": ("discord",),
    "Anthropic": ("anthropic", "claude"), "OpenAI": ("openai",), "OpenRouter": ("openrouter",),
    "Gemini": ("gemini", "genai", "generativeai"), "Grok": ("xai", "grok"), "NVIDIA": ("nvidia", "nvapi"),
    "Perplexity": ("perplexity",), "Ollama": ("ollama",), "LiteLLM": ("litellm",),
    "Pexels": ("pexels",), "Unsplash": ("unsplash",), "Cloudinary": ("cloudinary",),
    "Cloudflare": ("cloudflare",), "AWS": ("aws", "boto3"), "Redis": ("redis", "upstash"),
    "MongoDB": ("mongodb", "mongoose"), "Pinecone": ("pinecone",), "Metricool": ("metricool",),
}


@dataclass
class Code:
    """What a commit's files say about the things the documents describe."""
    env: set[str] = field(default_factory=set)
    dependencies: set[str] = field(default_factory=set)
    run_files: dict[str, str] = field(default_factory=dict)   # path: what is in it, as git's hash
    run_with: dict[str, str] = field(default_factory=dict)    # "Node, server/package.json": ">=20"
    scripts: dict[str, str] = field(default_factory=dict)     # "server/package.json: start"
    docs: dict[str, str] = field(default_factory=dict)        # the repo's own copies

    @property
    def services(self) -> set[str]:
        words = {word for name in self.dependencies | self.env
                 for word in re.split(r"[^a-z0-9]+", name.lower())}
        return {name for name, signs in KNOWN_SERVICES.items() if words & set(signs)}


def _ours(path: str) -> bool:
    """Whether it is the project's own code: not a test, and not something it only contains."""
    *folders, name = path.lower().split("/")
    return not SKIPPED & set(folders) and not TEST_FILE.match(name)


async def _grep(folder: Path, commit: str, pattern: str, places: tuple[str, ...]) -> set[str]:
    """The names in what the pattern finds in the commit's files."""
    found = await _git(folder, "grep", "-zoIE", "-e", pattern, commit, "--", *places) or ""
    names = set()
    for line in found.split("\n"):
        path, _, match = line.removeprefix(f"{commit}:").partition("\0")
        # The last: "process.env.X" has only one, and "export X=" too
        if match and _ours(path) and (seen := NAME.findall(match)):
            names.add(seen[-1])
    return names - NOT_SETTINGS


def _package_json(code: Code, path: str, text: str) -> None:
    try:
        said = json.loads(text)
    except ValueError:
        return
    if not isinstance(said, dict):
        return
    def part(name):
        value = said.get(name)
        return value if isinstance(value, dict) else {}
    code.dependencies |= {name for name in part("dependencies")
                          if PACKAGE.fullmatch(name) and not name.startswith("@types/")}
    if isinstance(node := part("engines").get("node"), str):
        code.run_with[f"Node, {path}"] = node
    for name in SCRIPTS:
        if isinstance(script := part("scripts").get(name), str):
            code.scripts[f"{path}: {name}"] = script


def _python_names(lines) -> set[str]:
    return {found[0].lower().replace("_", "-") for line in lines
            if isinstance(line, str) and (found := PACKAGE.match(line.strip()))}


def _pyproject(code: Code, path: str, text: str) -> None:
    try:
        project = tomllib.loads(text).get("project")
    except tomllib.TOMLDecodeError:
        return
    if not isinstance(project, dict):
        return
    if isinstance(project.get("dependencies"), list):
        code.dependencies |= _python_names(project["dependencies"])
    if isinstance(project.get("requires-python"), str):
        code.run_with[f"Python, {path}"] = project["requires-python"]


async def read_code(folder: Path, commit: str) -> Code:
    listed = await _git(folder, "ls-tree", "-r", "-z", "--full-tree", commit)
    if listed is None:
        raise GitFailed("the commit's files can't be listed")
    code, manifests = Code(), []
    for entry in listed.split("\0"):
        about, _, path = entry.partition("\t")
        parts = about.split()
        if len(parts) != 3 or not parts[0].startswith("100"):
            continue  # the end, a submodule or a link
        if path in FILES:
            code.docs[path] = parts[2]
        depth, name = path.count("/"), PurePosixPath(path).name.lower()
        if not _ours(path) or not path.isprintable():
            continue
        if name in RUN_FILES and depth <= 1:
            code.run_files[path] = parts[2]
        if depth <= 2 and (name in ("package.json", "pyproject.toml") or REQUIREMENTS.fullmatch(name)):
            manifests.append((path, name, parts[2]))
    for path, name, blob in manifests[:MANIFESTS_READ]:
        if (text := await _git(folder, "cat-file", "blob", blob)) is None:
            raise GitFailed("a file can't be read")
        if name == "package.json":
            _package_json(code, path, text)
        elif name == "pyproject.toml":
            _pyproject(code, path, text)
        else:
            code.dependencies |= _python_names(text.splitlines())
    code.env = (await _grep(folder, commit, ENV_READ, CODE)
                | await _grep(folder, commit, ENV_LISTED, ENV_LISTS))
    return code


# ── What that means for a document ────────────────────────────────

@dataclass
class Behind:
    """One document that is behind the code."""
    why: list[str] = field(default_factory=list)
    open: list[str] = field(default_factory=list)  # names it still lacks after it is changed again
    serious: bool = False  # someone who goes by the document would get it wrong


def named(names) -> str:
    names = sorted(names, key=str.lower)
    more = len(names) - NAMES_SHOWN
    return ", ".join(names[:NAMES_SHOWN]) + (f" and {more} more" if more > 0 else "")


def mentions(text: str, name: str) -> bool:
    """Whether the document's text (in small letters) names it, also as React Router for react-router
    and as Sentry for @sentry/node."""
    scope = name[1:].split("/")[0] if name.startswith("@") else None
    for wanted in (name.split("/")[-1], scope):
        if wanted:
            words = [re.escape(word) for word in re.split(r"[-_. ]+", wanted.lower()) if word]
            if re.search(rf"(?<![a-z0-9]){'[-_. ]?'.join(words)}(?![a-z0-9])", text):
                return True
    return False


def _environment(said: dict, was: Code, now: Code, still_open: set[str]) -> Behind:
    rows = (said.get("environment-variables") or {}).get("variables") or []
    # A row may be about several: "SMTP_HOST, SMTP_PORT"
    listed = {name for row in rows if isinstance(row, dict)
              for name in NAME.findall(str(row.get("name") or ""))}
    found = Behind(open=sorted(((now.env - was.env) | (still_open & now.env)) - listed))
    if found.open:
        found.why.append(f"the code reads {named(found.open)}, not listed here")
    if gone := (listed & was.env) - now.env:
        found.why.append(f"the code no longer reads {named(gone)}, still listed here")
    found.serious = bool(found.why)
    return found


def _services(said: str, was: Code, now: Code, still_open: set[str]) -> Behind:
    def known(service):
        return any(mentions(said, sign) for sign in (service, *KNOWN_SERVICES[service]))
    came = (now.services - was.services) | (still_open & now.services)
    found = Behind(open=sorted(service for service in came if not known(service)))
    if found.open:
        found.why.append(f"{named(found.open)} came into the code, not named here")
    if gone := {service for service in was.services - now.services if known(service)}:
        found.why.append(f"{named(gone)} went out of the code, still named here")
    found.serious = bool(found.why)
    return found


def _tech_stack(said: str, was: Code, now: Code) -> Behind:
    found = Behind()
    if came := {name for name in now.dependencies - was.dependencies if not mentions(said, name)}:
        found.why.append(f"new dependencies: {named(came)}")
    if gone := {name for name in was.dependencies - now.dependencies if mentions(said, name)}:
        found.why.append(f"no longer a dependency, still named here: {named(gone)}")
        found.serious = True
    for what, version in now.run_with.items():
        if what in was.run_with and was.run_with[what] != version:
            found.why.append(f"{what} now asks for {one_line(version, 40)}, "
                             f"before {one_line(was.run_with[what], 40)}")
    if scripts := [name for name, script in now.scripts.items()
                   if name in was.scripts and was.scripts[name] != script]:
        found.why.append(f"changed scripts: {named(scripts)}")
    paths = was.run_files.keys() | now.run_files.keys()
    if files := [path for path in paths if was.run_files.get(path) != now.run_files.get(path)]:
        found.why.append(f"changed files on how it runs or is hosted: {named(files)}")
    return found


# ── One project ───────────────────────────────────────────────────

@dataclass
class Checked:
    commit: str | None = None       # the code it looked at. None: only GitHub's word for it
    day: str | None = None
    branch: str | None = None
    behind: dict[str, Behind] = field(default_factory=dict)
    in_repo: list[str] = field(default_factory=list)  # behind here, and changed in the repo itself
    lagging: bool = False           # GitHub has a commit this PC's checkout doesn't
    refused: str | None = None      # why nothing can be said


async def _tip(folder: Path, branch: str) -> str | None:
    """The main branch as the checkout last got it from GitHub, or else its own."""
    for ref in (f"refs/remotes/origin/{branch}", f"refs/heads/{branch}"):
        if commit := await _git(folder, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"):
            return commit.strip()
    return None


async def _as_of(folder: Path, tip: str, when: datetime) -> str:
    """The commit the main branch was at then. Before its first one: that first one."""
    found = await _git(folder, "rev-list", "-1", "--first-parent", f"--before={when.isoformat()}",
                       tip, "--")
    if not (found or "").strip():
        found = await _git(folder, "rev-list", "--first-parent", "--max-parents=0", tip, "--")
    if not (found or "").strip():
        raise GitFailed("the history can't be read")
    return found.split()[-1]


async def _has(folder: Path, commit: str | None) -> bool:
    return bool(commit) and await _git(folder, "cat-file", "-e", f"{commit}^{{commit}}") is not None


def _title(path: str) -> str:
    return title_of(PurePosixPath(path).stem)


async def look(project: Project, data: dict[str, dict], memory: dict, activity: RepoActivity | None,
               now: datetime) -> Checked:
    """Compares the documents with the code. Only reads."""
    docs = memory.get("docs") or {}
    folder = Path(project.local_path).expanduser() if project.local_path else None
    tip = (await _tip(folder, project.primary_branch or "main")
           if folder and (folder / ".git").exists() else None)
    if tip is None:
        return _by_github_alone(docs, activity)
    commit = await _as_of(folder, tip, now - GRACE)
    day = (await _git(folder, "log", "-1", "--no-show-signature", "--format=%cI", commit, "--") or "").strip()
    checked = Checked(commit, day[:10] or None, project.primary_branch or "main")
    checked.lagging = activity is not None and bool(activity.last_commit_sha) and not await _has(
        folder, activity.last_commit_sha)
    codes: dict[str, Code] = {}

    async def code(at: str) -> Code:
        if at not in codes:
            codes[at] = await read_code(folder, at)
        return codes[at]
    for path, doc in docs.items():
        since = datetime.fromisoformat(doc["at"])
        base = (doc["commit"] if await _has(folder, doc.get("commit"))
                else await _as_of(folder, tip, since))
        said = doc_memory.contents(data, path)
        text = json.dumps(said, default=str, ensure_ascii=False).lower()
        still_open = set(((memory.get("stale") or {}).get(path) or {}).get("open") or ())
        # A document changed within the last day may be newer than the code that is looked at
        ahead = base != commit and await _git(
            folder, "merge-base", "--is-ancestor", commit, base) is not None
        was = await code(commit if ahead else base)
        if path == WORKS:
            found = await _works(folder, commit, base, since, day)
        elif path == ENVIRONMENT:
            found = _environment(said, was, await code(commit), still_open)
        elif path == SERVICES:
            found = _services(text, was, await code(commit), still_open)
        else:
            found = _tech_stack(text, was, await code(commit))
        if found.why:
            checked.behind[path] = found
            own = (await code(tip)).docs.get(path)
            if own and own != (await code(base)).docs.get(path):
                checked.in_repo.append(path)
    return checked


async def _works(folder: Path, commit: str, base: str, since: datetime, day: str) -> Behind:
    counted = await _git(folder, "rev-list", "--count", "--first-parent", f"{base}..{commit}", "--")
    if not (counted or "").strip().isdigit():
        raise GitFailed("the commits can't be counted")
    many = int(counted)
    if many < MANY_CHANGES or not day or datetime.fromisoformat(day) - since < LONG_AFTER:
        return Behind()
    return Behind([f"{many} changes were merged or committed since, the newest on {day[:10]}"])


def _by_github_alone(docs: dict, activity: RepoActivity | None) -> Checked:
    if activity is None or activity.last_commit_at is None:
        return Checked(refused="its main branch isn't on this PC, and no commit was read from GitHub")
    checked = Checked(day=activity.last_commit_at.date().isoformat())
    last = max((datetime.fromisoformat(doc["at"]) for doc in docs.values()), default=None)
    if last and activity.last_commit_at - last >= LONG_AFTER:
        # Which one is behind can't be said, so it is the one that lists what the project does
        path = WORKS if WORKS in docs else next(iter(docs))
        checked.behind[path] = Behind([
            f"the newest commit on GitHub is of {checked.day}, and no document about the code has "
            "changed since (its main branch isn't on this PC to compare more)"])
    return checked


# ── Saving it ─────────────────────────────────────────────────────

@dataclass
class Result:
    project: str                    # its key, or its APEX ID
    checked: Checked
    memory: dict
    key: str | None = None
    draft: Draft | None = None

    @property
    def lines(self) -> list[str]:
        """What it found, in words for the owner."""
        c = self.checked
        if c.refused:
            return [f"{self.project}: not checked, {c.refused}"]
        code = f"{c.branch} at {c.commit[:7]} of {c.day}" if c.commit else f"GitHub, {c.day}"
        if not self.memory.get("docs"):
            return [f"{self.project}: none of the documents about the code is filled in ({code})"]
        if not c.behind:
            return [f"{self.project}: the documents are up to date with the code ({code})"]
        lines = [f"{self.project}: {len(c.behind)} behind the code ({code})"]
        for path, found in c.behind.items():
            lines.append(f"  - {_title(path)} (last changed {self.memory['docs'][path]['at'][:10]}): "
                         + "; ".join(found.why))
            if len(found.open) > NAMES_SHOWN:  # a finding has no room for them
                lines.append(f"    All {len(found.open)} to add: {', '.join(found.open)}")
        return lines


def _draft(project: Project, checked: Checked, memory: dict) -> Draft | None:
    if not checked.behind or not project.key:
        return None
    docs = memory["docs"]
    signals = [f"{_title(path)}, last changed {docs[path]['at'][:10]}: " + "; ".join(found.why)
               for path, found in checked.behind.items()]
    if checked.commit:
        signals.append(f"Compared with {checked.branch} as of {checked.day} ({checked.commit[:7]})")
    if checked.lagging:
        signals.append("The checkout on this PC is behind GitHub: newer changes are not in this")
    files = ", ".join(checked.behind)
    action = f"Bring {files} up to date in {folder_of(project)}: the next sync reads the change in."
    if any(len(found.open) > NAMES_SHOWN for found in checked.behind.values()):
        action += f" python -m src.scribe.freshness {project.key} lists every name."
    if checked.in_repo:
        action += (f" The repo's own {', '.join(checked.in_repo)} changed since, so look there first: "
                   f"python -m src.scribe.repo_docs diff {project.key} {project.local_path}")
    return Draft(
        source=SOURCE, project_key=project.key, ref=f"{FAMILY}{memory.get('round', 0)}",
        family=FAMILY, type="doc-fix",
        severity="medium" if any(found.serious for found in checked.behind.values()) else "low",
        title="Docs are behind the code: " + ", ".join(_title(p).lower() for p in checked.behind),
        rationale="The code changed and these documents did not. " + ". ".join(signals[:len(checked.behind)])
                  + ".",
        signals=signals,
        suggested_action=action + " If they are right as they are, mark this finding done: the check "
                         "then starts again from the code it saw.",
        expected_benefit="A session that starts from the documents sees the project as it is")


async def _closed(session, project: Project, memory: dict) -> bool:
    """Whether the finding of this round was marked done or rejected."""
    ref = f"{REF_PREFIX}{FAMILY}{memory.get('round', 0)}"
    status = await session.scalar(
        select(Recommendation.status)
        .where(Recommendation.project_id == project.id, Recommendation.supporting_signals.any(ref))
        .order_by(Recommendation.created_at.desc(), Recommendation.id).limit(1))
    return status in CLOSED


async def check(project_id: uuid.UUID, save: bool = False, now: datetime | None = None) -> Result | None:
    """None if there is no such project."""
    now = now or datetime.now(zone())
    async with AsyncSessionLocal() as session:
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
        if project is None:
            return None
        store = await Store(session, project).load()
        memory = await doc_memory.remember(session, project, store.data, now)
        closed = await _closed(session, project, memory)
        if closed:
            memory = doc_memory.reviewed(memory)
        activity = await session.scalar(
            select(RepoActivity).where(RepoActivity.project_id == project_id))
        if activity and activity.repo.lower() != (repo_name(project.github_repo) or "").lower():
            activity = None  # of the repo it had before
        checked = await look(project, store.data, memory, activity, now)
        result = Result(project.key or project.apex_id, checked, memory, project.key,
                        _draft(project, checked, memory))
    if save and (closed or not checked.refused):
        await _save(project_id, result, closed, now)
    return result


async def _save(project_id: uuid.UUID, result: Result, closed: bool, now: datetime) -> None:
    checked = result.checked
    async with AsyncSessionLocal() as session:
        # Locked as a sync locks it: both write the memory
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
            .with_for_update(key_share=True))
        if project is None:
            return
        stored = doc_memory.of(project)
        # A sync may have noted a change meanwhile. That one counts
        memory = stored if "docs" in stored else {**result.memory, "stale": {}, "round": 0}
        if closed and memory.get("round", 0) < result.memory["round"]:
            memory = doc_memory.reviewed(memory)
        before = set(doc_memory.behind(stored, project.stage))
        if not checked.refused:
            memory = {**memory, "seen": {"commit": checked.commit, "at": now.isoformat()}, "stale": {
                path: {"digest": result.memory["docs"][path]["digest"], "why": found.why,
                       "open": found.open} for path, found in checked.behind.items()}}
        after = set(doc_memory.behind(memory, project.stage))
        if memory != stored:
            await session.execute(
                update(Project).where(Project.id == project_id)
                # Not a change to the project, so its updated_at stays
                .values(metadata_={**(project.metadata_ or {}), doc_memory.KEY: memory},
                        updated_at=Project.updated_at)
                .execution_options(synchronize_session=False))
            await session.commit()
    if new := sorted(after - before):
        await emit("docs.stale", "scribe", module="scribe", project_id=project_id,
                   payload={"files": new})
    if after != before:
        await sync_project(project_id)  # for the project's freshness warning


async def check_all(save: bool = False, key: str | None = None) -> tuple[list[Result], list[str]]:
    """(what was found, the projects that could not be checked), for the projects that are being
    worked on or live, or for one."""
    async with AsyncSessionLocal() as session:
        ids = await live_projects(session, doc_memory.STAGES)
        if key:
            one = await session.scalar(select(Project.id).where(
                Project.key == key.upper(), Project.deleted_at.is_(None)))
            ids = [project_id for project_id in ids if project_id == one]
    results, failed = [], []
    for project_id in ids:
        try:
            if result := await check(project_id, save):
                results.append(result)
        except GitFailed as e:
            logger.warning("The documents of project %s could not be checked: %s", project_id, e)
            failed.append(f"{project_id}: {e}")
        except Exception as e:
            logger.exception("The documents of project %s could not be checked", project_id)
            failed.append(f"{project_id}: {type(e).__name__}")
    if save and results:
        from src.findings_ingest.store import save as save_findings
        async with AsyncSessionLocal() as session:
            await save_findings(session, [r.draft for r in results if r.draft], covered=[
                (r.key, FAMILY) for r in results if r.key and not r.checked.refused])
    return results, failed


async def run_job() -> None:
    """The scheduled job. One project that fails doesn't keep the others from their turn."""
    results, failed = await check_all(save=True)
    if failed:
        raise RuntimeError(f"{len(failed)} of {len(results) + len(failed)} projects' documents could "
                           "not be checked")


async def _main(key: str | None, save: bool) -> int:
    results, failed = await check_all(save, key)
    for result in results:
        print("\n".join(result.lines))
    for line in failed:
        print(f"Not checked, {line}")
    if not results and not failed:
        print(f"There is no active project {key.upper()}" if key else "There are no active projects")
        return 1
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.scribe.freshness",
                                     description="Which documents are behind their project's code.")
    parser.add_argument("key", nargs="?", help="a project's key, such as GGD. None: every active one")
    parser.add_argument("--save", action="store_true",
                        help="also mark the projects and make their findings, as the job does")
    args = parser.parse_args(argv)
    return asyncio.run(_main(args.key, args.save))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
