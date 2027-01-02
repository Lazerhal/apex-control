"""/build <idea> repo: a new project's repo from an idea's approved spec, after Hunter's OK.

Two steps, each a request of its own (idea.scaffold, L3 in the master plan's "Approval levels by
action type" table: /approve, then /confirm with a code). Never more automatic than that: the type
doesn't move up, whatever record it builds up (approval_rules.FIXED).

1. The repo (idea.scaffold). The request says exactly what will be made: name, project key, type,
   folder and every file. Once it is confirmed, the idea-scaffolds job makes the folder on this PC
   with the starter files (src/scaffold_files.py) in one commit, registers the project in APEX with
   the spec's first steps as its tasks, and links the idea to it (promoted). Nothing goes to GitHub.
2. GitHub (idea.scaffold.github), only when Hunter asks for it: a new private repo, and the main
   branch as it was when he read the request. It uses the gh login of the user APEX runs as.

What he read is what is made: the job works the request out again and compares it with the text he
approved, and the files with a fingerprint of theirs from then. If anything changed since (the spec,
the templates, what APEX itself writes, a key or folder taken meanwhile), it makes nothing and says so.

The first step is all or nothing. The files are written into a folder of their own beside the
others (.apex-scaffold-...), and only a finished one gets the project's name, in the same moment as
the project gets its rows. Nothing that is there already is ever written over. When it fails, what it
made is taken away again; when APEX itself stopped halfway, the next round does that first. On GitHub
APEX deletes nothing: when a push fails there, Hunter is told what was left.

While APEX is paused (/pause) nothing is made: approved requests wait for /resume.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src import approval_rules as rules
from src import approvals, idea_build, idea_spec
from src import scaffold_files as starter
from src.config import get_settings
from src.db.models import ApprovalRequest, Decision, DocSyncState, Idea, Project, Task
from src.events import emit
from src.forge_rules import PROJECT_KEY_PATTERN
from src.forge_worker.runner import run_command
from src.github_ingest import GitHubError, NotFound, gh_api
from src.idea_build import BuildRefused, ref
from src.scribe import context_pack
from src.scribe.context_pack import MAX_FILE_BYTES, PackRefused, head, tree
from src.scribe.handoff import GitFailed
from src.scribe.store import zone
from src.scribe.sync import to_the_end

logger = logging.getLogger(__name__)

KIND = "idea.scaffold"
GITHUB_KIND = "idea.scaffold.github"  # shares idea.scaffold's level and record
LEVEL = "L3"
ACTOR = "idea-scaffolds"
REQUESTED_BY = "austin"
TEMPLATES_REPO = "https://github.com/Lazerhal/apex-project-templates"

WORK = ".apex-scaffold-"       # the start of a folder that isn't finished
MARK = "apex-scaffold"         # in .git: the request the folder was made for, and its one commit
GIT_TIMEOUT = 60
NO_ID_YET = "APEX-NEW-000000-0000"  # in the files as he reads them before the project is made
PUSH_TIMEOUT = 180
SETTLE_TRIES = 10              # rounds in which to find out what became of a push
MAX_TEMPLATE_FILES = 300
MAX_CHECKED_FILES, MAX_CHECKED_BYTES = 5_000, 10_000_000  # before a push
# The commit is APEX's: no name or address of Hunter's is guessed. No hooks, signing or settings of
# his git either
GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false",
       "-c", "core.attributesFile=/dev/null", "-c", "commit.gpgSign=false", "-c", "user.name=APEX", "-c", "user.email=apex@localhost")


# ── What will be made ─────────────────────────────────────────────

@dataclass(frozen=True)
class Options:
    """What Hunter chose. None: APEX's own suggestion."""
    name: str | None = None
    key: str | None = None
    type: str | None = None
    folder: str | None = None


@dataclass(frozen=True)
class Plan:
    idea_id: uuid.UUID
    title: str
    project: starter.Project
    guessed_type: bool
    key_was: str | None = None  # the removed project that had this key

    @property
    def target(self) -> Path:
        return Path(self.project.local_path).expanduser()

    @property
    def action(self) -> dict:
        """What the request keeps, to work the same plan out again."""
        project = self.project
        return {"idea_id": str(self.idea_id), "step": "scaffold", "spec": project.spec.number,
                "name": project.name, "key": project.key, "type": project.type,
                "folder": project.folder, "guessed_type": self.guessed_type,
                "contents": self.contents}

    @cached_property
    def contents(self) -> str:
        """A fingerprint of every file's text, which the description only names. Always with the same
        stand-ins, since the project's ID and day are only known when it is made."""
        found = hashlib.sha256()
        for path, content in sorted(self.files(day=date(2000, 1, 1)).items()):
            found.update(f"{path}\0{path in self.project.template.executable}\0{len(content)}\0".encode() + content)
        return found.hexdigest()

    @cached_property
    def shown(self) -> dict[str, bytes]:
        """The files as he can read them before the project is made."""
        return self.files()

    def files(self, apex_id: str | None = None, day: date | None = None) -> dict[str, bytes]:
        """The files, each looked through for secrets, which takes a while: in a thread. Before the
        project has its ID and its day, with a stand-in for both."""
        return starter.starter_files(self.project, apex_id or NO_ID_YET,
                                     day or datetime.now(zone()).date())

    def describe(self) -> str:
        """What Hunter reads before he decides. The first lines are all a Telegram notice has room for."""
        project, files = self.project, list(self.shown)
        tasks = len(starter.steps(project.spec.text))
        about, _ = starter.TYPES.get(project.type, ("", ()))
        return "\n".join([
            f"A new repo on this PC and a new project in APEX, from version {project.spec.number} of the "
            f"spec you approved for {self.title} ({project.idea_ref}).",
            "",
            f"Name: {project.name}",
            f"Project key: {project.key} (it can't be changed later)"
            + (f". It was the key of {self.key_was}, which you removed: that one can't come back while this "
               "one has it" if self.key_was else ""),
            f"Type: {project.type}" + (f", {about}" if about else "")
            + (" (a guess from the spec)" if self.guessed_type else ""),
            f"Folder: {project.local_path} (new, branch {starter.BRANCH}, one commit)",
            "GitHub: nothing goes there",
            f"In APEX: in planning, with {_count(tasks, 'task')} from the spec's first steps",
            "",
            f"{len(files)} files: {', '.join(files)}",
            "",
            f"docs/ and APEX.md are filled in from the spec, and what it doesn't say is marked as "
            f"missing. {starter.SPEC_FILE} is the spec word for word. The template is {project.type} "
            f"in apex-project-templates at {project.template.version}. There is no code yet. "
            f"The project gets its APEX ID when it is made: until then the files show {NO_ID_YET}.",
            "",
            f"To change something: /build {project.idea_ref} repo key=ABC name=... type=... folder=...",
        ])


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def root_folder() -> Path:
    return Path(get_settings().scaffold_dir).expanduser()


async def _templates() -> tuple[Path, str, dict[str, list]]:
    """(the templates' checkout, its commit, {type: its files}), as the checkout last got them from
    GitHub. Its working folder isn't read, and nothing is fetched."""
    shown = get_settings().scaffold_templates_dir
    folder = Path(shown).expanduser()
    if not (folder / ".git").exists():
        raise BuildRefused(409, f"The templates aren't on this PC. Get them with: git clone "
                                f"{TEMPLATES_REPO} {shown}")
    try:
        commit = await head(folder, "main")
        found: dict[str, list] = {}
        for blob in await tree(folder, commit.sha):
            top, _, rest = blob.path.partition("/")
            kind, _, path = rest.partition("/")
            if top == "templates" and path:
                found.setdefault(kind, []).append((path, blob))
    except (PackRefused, GitFailed) as e:
        raise BuildRefused(409, f"The templates in {shown} can't be read ({e})") from None
    known = {kind: files for kind, files in found.items() if kind in starter.TYPES}
    if not known:
        raise BuildRefused(409, f"{shown} has no templates/<type> folder for a type APEX knows")
    return folder, commit.sha, known


async def known_types() -> list[str]:
    return sorted((await _templates())[2])


async def _template(folder: Path, commit: str, kind: str, files: list) -> starter.Template:
    wanted = [(path, blob) for path, blob in files if not starter.written_by_apex(path)]
    if len(wanted) > MAX_TEMPLATE_FILES or any(blob.size > MAX_FILE_BYTES for _, blob in wanted):
        raise BuildRefused(409, f"The template {kind} has too many files, or one that is too large")
    read = {}
    for path, blob in wanted:
        if not blob.regular:
            raise BuildRefused(409, f"The template {kind} has a link, {path}, and APEX copies files only")
        content = await context_pack._git(folder, "cat-file", "blob", blob.sha)
        if content is None:
            raise BuildRefused(409, f"The template {kind} can't be read")
        read[path] = content
    return starter.Template(kind, commit[:7], read, frozenset(path for path, blob in wanted if blob.executable))


def _name(given: str | None, idea: Idea) -> str:
    if given is None:
        return starter.default_name(idea.title)
    given = re.sub(" +", " ", given.strip(" "))
    if not given.isprintable() or not 1 <= len(given) <= starter.NAME_CHARS:
        raise BuildRefused(422, f"A project's name is one line of at most {starter.NAME_CHARS} characters")
    return given


async def _key(db: AsyncSession, given: str | None, name: str) -> str:
    """The key he chose, or a free one from the name (from "New project" if it has no letters for one)."""
    keys = (await db.execute(select(Project.key, Project.deleted_at).where(Project.key.is_not(None)))).all()
    if given is None:
        # Not the key of a deleted project either: its old change requests and documents carry it
        taken = {key for key, _ in keys}
        found = starter.default_key(name, taken) or starter.default_key("New project", taken)
        if found is None:
            raise BuildRefused(422, "No project key can be made from the name. Choose one: key=ABC")
        return found
    if not re.fullmatch(PROJECT_KEY_PATTERN, given):
        raise BuildRefused(422, "A project key is two to five letters, such as DCL")
    if given in starter.RESERVED_KEYS:
        raise BuildRefused(422, f"{given} can't be a project key: it is a word in Austin's commands")
    if any(key == given and gone is None for key, gone in keys):
        raise BuildRefused(409, f"The project key {given} is taken. Choose another: key=ABC")
    return given


async def _folder(db: AsyncSession, given: str | None, name: str, idea_ref: str) -> str:
    """The folder he chose, or the first free one of the name: quote-tracker, quote-tracker-2."""
    if given is not None:
        return await _free_folder(db, given)
    folder = starter.default_folder(name) or f"project-{idea_ref}"
    for number in range(1, 10):
        end = f"-{number}" if number > 1 else ""
        try:
            return await _free_folder(db, folder[:starter.FOLDER_CHARS - len(end)].rstrip("-") + end)
        except Taken as e:
            taken = e
    raise taken


class Taken(BuildRefused):
    """Another folder or project is there already."""


async def _free_folder(db: AsyncSession, folder: str) -> str:
    if not re.fullmatch(starter.FOLDER_PATTERN, folder) or len(folder) > starter.FOLDER_CHARS:
        raise BuildRefused(422, "A folder is lower-case letters, digits and single dashes, at most "
                                f"{starter.FOLDER_CHARS} characters, such as quote-tracker")
    root, shown = root_folder(), get_settings().scaffold_dir
    if not root.is_dir():
        raise BuildRefused(409, f"{shown} isn't a folder on this PC (SCAFFOLD_DIR)")
    target = root / folder
    if os.path.lexists(target):
        raise Taken(409, f"There is already something at {shown}/{folder}, and it stays as it is. "
                                "Choose another folder: folder=...")
    if await _is_a_projects(db, target):
        raise Taken(409, f"{shown}/{folder} is another project's folder in APEX")
    return folder


async def _is_a_projects(db: AsyncSession, target: Path) -> bool:
    """Also one whose folder was moved or isn't there now: it still means that place."""
    return any(os.path.normpath(os.path.expanduser(path)) == os.path.normpath(target)
               for path in await db.scalars(select(Project.local_path).where(
                   Project.local_path.is_not(None), Project.deleted_at.is_(None))))


async def make_plan(db: AsyncSession, idea: Idea, options: Options, guessed_type: bool | None = None) -> Plan:
    """What would be made. BuildRefused if it can't be, with why. Changes nothing."""
    name_ref = ref(idea.id)
    if idea.promoted_to_project_id is not None:
        raise BuildRefused(409, f"{name_ref} is a project already")
    spec, given = idea_spec.approved(idea), idea_spec.approval(idea)
    if spec is None:
        raise BuildRefused(409, f"{name_ref} has no approved spec yet. /build {name_ref} shows where it stands")
    folder, commit, types = await _templates()
    kind = options.type or starter.guess_type(spec.text, set(types))
    if kind not in types:
        raise BuildRefused(422, f"There is no template for that type. There is: {', '.join(sorted(types))}")
    name = _name(options.name, idea)
    where = await _folder(db, options.folder, name, name_ref)
    approved_at = given.get("at") if given else None
    key = await _key(db, options.key, name)
    plan = Plan(
        idea_id=idea.id, title=starter.default_name(idea.title),
        key_was=await db.scalar(select(Project.name).where(Project.key == key, Project.deleted_at.is_not(None))
                                .order_by(Project.deleted_at.desc()).limit(1)),
        guessed_type=options.type is None if guessed_type is None else guessed_type,
        project=starter.Project(
            name=name, key=key, type=kind, folder=where,
            local_path=f"{get_settings().scaffold_dir.rstrip('/')}/{where}", spec=spec,
            approved_on=datetime.fromisoformat(approved_at).astimezone(zone()).date() if approved_at else None,
            idea_ref=name_ref, template=await _template(folder, commit, kind, types[kind])))
    try:
        await asyncio.to_thread(lambda: (plan.shown, plan.contents))  # worked out once, and kept
    except starter.NotSafe as e:
        raise BuildRefused(409, f"No repo for {name_ref}: {e}") from None
    return plan


# ── GitHub ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GitHubPlan:
    idea_id: uuid.UUID
    idea_ref: str
    project_id: uuid.UUID
    key: str
    name: str
    local_path: str
    repo: str       # owner/name
    commit: str
    commits: int
    files: int

    @property
    def folder(self) -> Path:
        return Path(self.local_path).expanduser()

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}"

    @property
    def action(self) -> dict:
        return {"idea_id": str(self.idea_id), "step": "github", "project_id": str(self.project_id),
                "repo": self.repo, "commit": self.commit}

    def describe(self) -> str:
        return "\n".join([
            f"Puts {self.name} ({self.key}) on GitHub, in a new repo.",
            "",
            f"Repo: {self.repo}, private",
            f"What goes up: the branch {starter.BRANCH} of {self.local_path}, up to {self.commit[:7]} "
            f"({_count(self.commits, 'commit')}, {_count(self.files, 'file')}). It becomes the new repo's "
            f"{starter.BRANCH}. What isn't committed stays on this PC.",
            "In APEX: the project gets the repo's address, so its commits, pull requests and checks show.",
        ])


def _gh_config() -> Path | None:
    config = os.environ.get("GH_CONFIG_DIR")
    return Path(config) if config else None


async def _git(folder: Path, *arguments: str, timeout: float = GIT_TIMEOUT, login: bool = False) -> str:
    """login: with gh's login for GitHub, whatever git itself is set up with."""
    helper = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential") if login else ()
    result = await run_command([*GIT, *helper, *arguments], str(folder), timeout, gh_config=_gh_config())
    if not result.ok:
        # Its own words can name files: they go to the log
        logger.warning("git %s failed: %s", arguments[0], result.message())
        raise GitFailed(f"git {arguments[0]} failed")
    return result.out


async def _check_history(folder: Path, commit: str) -> int:
    """How many files the commit has. BuildRefused if anything that goes up with it looks like a secret:
    every version of every file in its history, under every name it had, and the commits' messages."""
    again = ("Taking it out in a new commit isn't enough, since the earlier ones go up too: make those commits "
             "again without it")
    # With either of these git shows another history here than the one it sends
    if (await _git(folder, "for-each-ref", "--count=1", "refs/replace")).strip() or (
            folder / ".git" / "info" / "grafts").exists():
        raise BuildRefused(409, "Its history has replacements in it (git replace), so APEX can't look through "
                                "what would go up, and putting it on GitHub is yours to do")
    # Every name: a file that was renamed is one object, listed under one name only
    for path in set((await _git(folder, "log", "--format=", "--name-only", "-z", "--no-renames", "-m", "--root",
                                commit)).split("\0")):
        if starter.looks_secret(path.strip("\n"), ""):
            raise BuildRefused(409, f"{path} is or was in the repo, and a file of that name holds secrets. {again}")
    listed = (line.partition(" ") for line in
              (await _git(folder, "rev-list", "--objects", commit)).splitlines())
    names = {sha: path for sha, _, path in listed if path}
    shown = await context_pack._git(folder, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                                    stdin="".join(f"{sha}\n" for sha in names).encode()) if names else b""
    if shown is None:
        raise GitFailed("git cat-file failed")
    sizes = {sha: int(size) for sha, kind, size in (line.split() for line in shown.decode().splitlines())
             if kind == "blob"}
    if len(sizes) > MAX_CHECKED_FILES or sum(sizes.values()) > MAX_CHECKED_BYTES:
        raise BuildRefused(409, "It is too large for APEX to look through for keys and passwords first, so "
                                "putting it on GitHub is yours to do")
    answer = await context_pack._git(folder, "cat-file", "--batch",
                                     stdin="".join(f"{sha}\n" for sha in sizes).encode()) if sizes else b""
    at = 0
    for sha, size in sizes.items():
        at = (answer or b"").find(b"\n", at) + 1  # after the line that names it
        content = (answer or b"")[at:at + size]
        if not at or len(content) != size:
            raise GitFailed("git cat-file failed")
        at += size + 1
        for part in starter.pieces(starter.readable(content)):
            if await asyncio.to_thread(starter.looks_secret, "", part):
                raise BuildRefused(409, f"{names[sha]} looks like it holds a key, token or password. {again}")
    if starter.looks_secret("", await _git(folder, "log", "--format=%B", commit)):
        raise BuildRefused(409, f"A commit's message looks like it holds a key, token or password. {again}")
    return len(await tree(folder, commit))


async def make_github_plan(db: AsyncSession, idea: Idea) -> GitHubPlan:
    """What would go to GitHub. BuildRefused if it can't, with why. Only reads."""
    name_ref = ref(idea.id)
    project = idea.promoted_to_project_id and await db.scalar(select(Project).where(
        Project.id == idea.promoted_to_project_id, Project.deleted_at.is_(None)))
    if not project or not project.key:
        raise BuildRefused(409, f"{name_ref} has no repo yet: /build {name_ref} repo")
    if project.github_repo:
        raise BuildRefused(409, f"{project.key} is on GitHub already: {project.github_repo}")
    folder = Path(project.local_path).expanduser() if project.local_path else None
    if folder is None or not (folder / ".git").is_dir():
        raise BuildRefused(409, f"{project.key} has no git repo at {project.local_path or 'any folder'} on this PC")
    if not re.fullmatch(starter.FOLDER_PATTERN, folder.name):
        raise BuildRefused(409, f"{folder.name} can't be a repo's name here")
    owner = get_settings().github_username
    repo = f"{owner}/{folder.name}"
    try:
        if (await _git(folder, "remote")).split() not in ([], ["origin"] if await _has_remote(folder, repo) else []):
            raise BuildRefused(409, f"{project.local_path} has a git remote already, so APEX leaves it to you")
        commit = (await _git(folder, "rev-parse", "--verify", f"refs/heads/{starter.BRANCH}^{{commit}}")).strip()
        commits = int(await _git(folder, "rev-list", "--count", commit))
        files = await _check_history(folder, commit)
    except GitFailed as e:
        raise BuildRefused(409, f"{project.local_path} can't be read: {e}") from None
    try:
        login = (await gh_api("user")).get("login")
        if str(login).casefold() != owner.casefold():
            raise BuildRefused(409, f"gh on this PC is logged in as {login}, not {owner}")
        try:
            await gh_api(f"repos/{repo}")
        except NotFound:
            pass
        else:
            raise BuildRefused(409, f"There is already a repo {repo} on GitHub, and it stays as it is")
    except GitHubError as e:
        raise BuildRefused(409, f"GitHub can't be asked: {e}") from None
    return GitHubPlan(idea.id, name_ref, project.id, project.key, project.name, project.local_path, repo,
                      commit, commits, files)


# ── The requests ──────────────────────────────────────────────────

async def open_request(db: AsyncSession, idea_id: uuid.UUID) -> ApprovalRequest | None:
    """The idea's request that waits for Hunter, or is approved and not done."""
    return (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type.in_((KIND, GITHUB_KIND)), ApprovalRequest.level != "L1",
               ApprovalRequest.status.in_(tuple(rules.OPEN))
               | ((ApprovalRequest.status == "approved") & ApprovalRequest.outcome.is_(None)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea_id))
        .order_by(ApprovalRequest.created_at.desc()).limit(1))).scalar_one_or_none()


async def request(db: AsyncSession, idea: Idea, plan: Plan | GitHubPlan, *, requested_by: str) -> ApprovalRequest:
    """Files the request for a plan. One for the idea that still waits for Hunter gives way to it, but not
    to a mere suggestion (L1, after a failure): the one that waits can still be carried out. idea must be
    locked."""
    # Held, in create()'s order, so that the level can't drop between here and the filing
    await approvals.control_state(db, share=True)
    suggestion = (await approvals.type_level(db, KIND, share=True)).level == "L1"
    # Locked before anything is decided: a /confirm at the same moment is over by now, or waits
    waiting = (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type.in_((KIND, GITHUB_KIND)), ApprovalRequest.status.in_(tuple(rules.OPEN)),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea.id),
               *([ApprovalRequest.level == "L1"] if suggestion else []))
        .with_for_update())).scalars().all()
    under_way = await open_request(db, idea.id)
    if under_way is not None and under_way.status == "approved":
        raise BuildRefused(409, f"{rules.key(under_way.number)} is approved and starts within a minute "
                                "(not while APEX is paused)")
    for old in waiting:
        old.status, old.decided_by, old.responded_at = "cancelled", REQUESTED_BY, approvals.now()
        old.confirm_code_hash = old.confirm_channel = old.confirm_expires_at = None
    on_github = isinstance(plan, GitHubPlan)
    req = await approvals.create(
        db, kind=GITHUB_KIND if on_github else KIND, max_level=LEVEL,
        title=(f"Put {plan.key} on GitHub as the private repo {plan.repo}" if on_github
               else f"Make the repo and project {plan.project.key}: {plan.project.name}")[:200],
        description=plan.describe(), requested_by=requested_by, proposed_action=plan.action)
    for old in waiting:
        await approvals.approval_event("approval.cancelled", old, REQUESTED_BY, to="cancelled")
    return req


async def last_failure(db: AsyncSession, idea_id: uuid.UUID) -> ApprovalRequest | None:
    """The idea's newest request that was carried out, if that failed: _end() keeps why in "said"."""
    last = (await db.execute(
        select(ApprovalRequest)
        .where(ApprovalRequest.type.in_((KIND, GITHUB_KIND)), ApprovalRequest.outcome.is_not(None),
               ApprovalRequest.proposed_action["idea_id"].astext == str(idea_id))
        .order_by(ApprovalRequest.outcome_at.desc()).limit(1))).scalar_one_or_none()
    return last if last is not None and last.outcome == "failed" else None


# ── The idea-scaffolds job ────────────────────────────────────────

async def _locked(db: AsyncSession, request_id: uuid.UUID) -> ApprovalRequest | None:
    """The request, locked, if it is still to be carried out."""
    req = (await db.execute(select(ApprovalRequest).where(ApprovalRequest.id == request_id)
                            .with_for_update())).scalar_one_or_none()
    return req if req and req.status == "approved" and req.outcome is None else None


async def _end(session_factory, request_id: uuid.UUID, outcome: str, text: str, counts: bool = True) -> None:
    async with session_factory() as db:
        if (req := await _locked(db, request_id)) is not None:
            if isinstance(req.proposed_action, dict):
                req.proposed_action = {**req.proposed_action, "said": text}  # for the Ideas page
            await approvals.record_outcome(db, req, outcome, ACTOR, counts=counts)
            await idea_build._tell(f"{rules.key(req.number)}: {text}")


async def _idea(db: AsyncSession, action: dict, lock: bool = False) -> Idea:
    idea = await idea_build._idea(db, action.get("idea_id"), lock=lock)
    if idea is None or idea.deleted_at is not None:
        raise BuildRefused(409, "the idea was deleted")
    return idea


CHANGED = ("something changed since you read the request: the spec, the templates, or what is on this PC. "
           "Ask again to see it as it is now")


# The folder

async def _make_folder(work: Path, files: dict[str, bytes], executable: frozenset[str],
                       request_id: uuid.UUID, message: str) -> None:
    """The repo, finished, in a folder that nothing knows of yet."""
    def write() -> None:
        work.mkdir()  # never one that is there
        for path, content in files.items():
            file = work / path
            file.parent.mkdir(parents=True, exist_ok=True)
            with open(file, "xb") as out:
                out.write(content)
            if path in executable:
                file.chmod(file.stat().st_mode | 0o111)
    await to_the_end(write)
    await _git(work, "init", "--quiet", "--template=", f"--initial-branch={starter.BRANCH}")
    # --force: a personal ignore list may name CLAUDE.md or docs
    await _git(work, "add", "--all", "--force")
    await _git(work, "commit", "--quiet", "--no-verify", "-m", message)
    await _check_commit(work, files)
    commit = (await _git(work, "rev-parse", "HEAD")).strip()
    await to_the_end((work / ".git" / MARK).write_text, f"{request_id} {commit}")


async def _check_commit(work: Path, files: dict[str, bytes]) -> None:
    """The commit has the very bytes: a filter that git is set up with, or a template's .gitattributes, would
    change them on the way in, and git status says nothing of it."""
    kept = {}
    for line in (await _git(work, "ls-tree", "-r", "-z", "HEAD")).split("\0"):
        if line:
            about, _, path = line.partition("\t")
            kept[path] = about.split()[2]
    for path, content in files.items():
        name = kept.get(path, "")
        made = hashlib.new("sha256" if len(name) == 64 else "sha1", b"blob %d\0" % len(content) + content)
        if made.hexdigest() != name:
            raise BuildRefused(409, f"git on this PC keeps {path} with other contents than you read (a filter, or "
                                    "line endings in .gitattributes)")


def _place(work: Path, target: Path) -> None:
    """Gives the finished folder its name. FileExistsError if there is anything of that name."""
    target.mkdir()  # says so if there is; and only an empty folder can be replaced by a rename
    try:
        os.rename(work, target)
    except BaseException:
        target.rmdir()
        raise


async def _untouched(folder: Path, request_id: uuid.UUID) -> bool | None:
    """Whether the folder is the one made for this request, as it was made. None: it isn't that one."""
    try:
        made_for, _, commit = (folder / ".git" / MARK).read_text(encoding="utf-8").strip().partition(" ")
    except (OSError, UnicodeDecodeError):
        return None
    if made_for != str(request_id):
        return None
    changed = await _git(folder, "status", "--porcelain", "--ignored")
    # A letter other than H: git was told to look away from that file (assume-unchanged, skip-worktree)
    flags = {line[:1] for line in (await _git(folder, "ls-files", "-v")).splitlines()}
    # The very commit: one that was amended is still the only one
    return not changed.strip() and flags <= {"H"} and (await _git(folder, "rev-list", "--all")).split() == [commit]


async def _take_away(folder: Path, root: Path, number: int) -> None:
    aside = root / f"{WORK}{number}-{secrets.token_hex(4)}"
    await to_the_end(os.rename, folder, aside)  # at once under a name that says what it is
    await to_the_end(shutil.rmtree, aside)


async def _clear(session_factory, request_id: uuid.UUID, number: int, folder: str,
                 cut_off: bool = False) -> None:
    """Takes away what a try left behind that didn't finish. The folder with the project's name goes only
    when the database has no project for it, and nobody has changed anything in it. cut_off: at the start of
    a round, when a folder of this request still being there means that APEX was stopped."""
    root = root_folder()
    left = list(root.glob(f"{WORK}{number}-*"))
    for folder_left in left:
        await to_the_end(shutil.rmtree, folder_left)
    async with session_factory() as db:
        # Locked: a commit whose answer was lost is over by then
        unfinished = await _locked(db, request_id) is not None
    target = root / folder
    if cut_off and unfinished and left and target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
        target.rmdir()  # APEX stopped between the two steps of _place()
    elif unfinished and (as_made := await _untouched(target, request_id)) is not None:
        if not as_made:
            raise BuildRefused(409, f"an earlier try stopped halfway and left {target}, and something in it "
                                    "changed since. Move it away, then ask again")
        await _take_away(target, root, number)


# The project

async def _free_apex_id(kind: str, session_factory) -> str:
    """An ID for the project, which its files name before it has a row. Its random part is short, so one
    that is taken isn't rare enough to fail on."""
    from src.api.routers.projects import APEX_ID_TRIES, generate_apex_id  # late: it imports this module
    async with session_factory() as db:
        for _ in range(APEX_ID_TRIES):
            apex_id = generate_apex_id(kind)
            if await db.scalar(select(Project.id).where(Project.apex_id == apex_id)) is None:
                return apex_id
    raise RuntimeError("no free APEX ID")


def _rows(db: AsyncSession, plan: Plan, apex_id: str, day: date) -> Project:
    """The project as APEX has it: the same facts as in the files (scaffold_files.documents)."""
    made, spec = plan.project, plan.project.spec
    project = Project(
        id=uuid.uuid4(), apex_id=apex_id, key=made.key, name=made.name, type=made.type, stage=starter.STAGE,
        short_description=starter.summary(spec.text), goal=starter.goal(spec.text),
        status_note=starter.status_note(made), repo_visibility="private", primary_branch=starter.BRANCH,
        local_path=made.local_path)
    db.add(project)
    now = datetime.now(zone())
    db.add(DocSyncState(project_id=project.id, sync_status="in_sync", last_db_write=now))
    db.add(Decision(project_id=project.id, apex_decision_id="D-001", date=day, **starter.decision(made)))
    for number, step in enumerate(starter.steps(spec.text), 1):
        db.add(Task(project_id=project.id, apex_task_id=f"T-{number:03d}", title=step.title,
                    description=step.description))
    return project


async def release_idea(db: AsyncSession, project_id: uuid.UUID) -> list[uuid.UUID]:
    """The project is being removed: the idea it came from can become one again. Its folder and its repo on
    GitHub stay. Returns which idea it was. The caller commits."""
    released = []
    for idea in await db.scalars(select(Idea).where(Idea.promoted_to_project_id == project_id,
                                                    Idea.status == "promoted").with_for_update()):
        idea.status, idea.promoted_to_project_id = idea_spec.SPEC_APPROVED, None
        released.append(idea.id)
    return released


async def _scaffold(request_id: uuid.UUID, number: int, action: dict, description: str,
                    session_factory) -> str:
    values = [action.get(name) for name in ("name", "key", "type", "folder")]
    if (not all(isinstance(value, str) for value in values) or type(action.get("spec")) is not int
            or not re.fullmatch(starter.FOLDER_PATTERN, action["folder"])):
        raise BuildRefused(409, "it isn't a request as APEX writes them")
    await _clear(session_factory, request_id, number, action["folder"], cut_off=True)
    async with session_factory() as db:
        plan = await make_plan(db, await _idea(db, action), Options(*values),
                               guessed_type=action.get("guessed_type") is True)
    if (plan.project.spec.number != action["spec"] or plan.describe() != description
            or plan.contents != action.get("contents")):
        raise BuildRefused(409, CHANGED)
    apex_id, day = await _free_apex_id(plan.project.type, session_factory), datetime.now(zone()).date()
    files = await asyncio.to_thread(plan.files, apex_id, day)
    work = root_folder() / f"{WORK}{number}-{secrets.token_hex(4)}"
    await _make_folder(work, files, plan.project.template.executable, request_id,
                       f"Start {plan.project.name} from its approved spec")
    async with session_factory() as db:
        req = await _locked(db, request_id)
        # Held until this transaction ends, so a /pause at the same moment waits for it
        if req is None or (await approvals.control_state(db, share=True)).paused:
            await db.rollback()
            await to_the_end(shutil.rmtree, work)
            return "done meanwhile" if req is None else "paused"
        idea = await _idea(db, action, lock=True)
        spec = idea_spec.approved(idea)
        if spec is None or spec != plan.project.spec or idea.promoted_to_project_id is not None:
            raise BuildRefused(409, CHANGED)
        if await _is_a_projects(db, plan.target):
            raise BuildRefused(409, f"{plan.project.local_path} became another project's folder in APEX meanwhile")
        project = _rows(db, plan, apex_id, day)
        try:
            await db.flush()
        except IntegrityError as e:
            if "uq_projects_key_live" in str(e.orig):
                raise BuildRefused(409, f"the project key {plan.project.key} was taken meanwhile") from None
            raise
        idea.status, idea.promoted_to_project_id = "promoted", project.id
        try:
            await to_the_end(_place, work, plan.target)
        except FileExistsError:
            raise BuildRefused(409, f"{plan.project.local_path} was taken meanwhile") from None
        project_id, name = project.id, rules.key(req.number)
        # Commits the project, the idea and the outcome together
        await approvals.record_outcome(db, req, "ok", ACTOR)
    made = plan.project
    await idea_build._tell(
        f"{name}: {made.name} is a project now ({made.key}), in planning.\n"
        f"Repo: {made.local_path}, {len(files)} files in one commit. Start with {starter.SPEC_FILE} and "
        "docs/tasks.md.\n"
        f"It is only on this PC. Next: /build {made.idea_ref} repo github asks to put it on GitHub, private. "
        "Forge needs it there to build.")
    await _event("project.created", project_id, {"apex_id": apex_id, "name": made.name})
    await _event("idea.scaffolded", project_id, {"idea_id": str(plan.idea_id), "approval": name})
    return "made"


async def _event(kind: str, project_id: uuid.UUID, payload: dict) -> None:
    try:
        await emit(kind, "api", module="core", project_id=project_id, payload=payload)
    except Exception:
        logger.exception("%s was not recorded: what it reports is done", kind)


# GitHub

class NotMade(GitHubError):
    """GitHub said no, so a repo of that name isn't one that APEX made."""


async def _create_private(repo: str) -> None:
    """The new repo, empty. GitHubError if it isn't there, private and under this name afterwards."""
    try:
        result = await run_command(
            ["gh", "api", "-X", "POST", "-H", "Accept: application/vnd.github+json", "user/repos",
             "-f", f"name={repo.split('/')[1]}", "-F", "private=true", "-F", "auto_init=false"],
            cwd=tempfile.gettempdir(), timeout=GIT_TIMEOUT, gh_config=_gh_config())
    except OSError as e:
        raise NotMade(f"gh could not be started ({e.strerror})") from None
    if not result.ok:
        said = result.message()
        if "HTTP 403" in said or "HTTP 404" in said:
            raise NotMade("the gh login on this PC may not make repos")
        if re.search(r"HTTP 4\d\d", said):
            raise NotMade("GitHub has a repo of that name already" if "already exists" in said
                          else f"GitHub didn't make the repo ({said[-200:]})")
        raise GitHubError(f"GitHub didn't make the repo ({said[-200:]})")
    try:
        made = json.loads(result.out)
    except ValueError:
        made = {}
    if made.get("private") is not True or str(made.get("full_name")).casefold() != repo.casefold():
        raise GitHubError("GitHub's answer isn't the private repo that was asked for, so nothing was pushed")


LOOK = ("Look on GitHub whether the repo is there. If it isn't, ask again. If it is, look inside first. Empty, or "
        "with just this project in it, it can be left from this try: push to it yourself, or delete it and ask "
        "again. With anything else in it, it isn't: leave it as it is. APEX deletes nothing on GitHub.")
UNTOUCHED = "APEX made nothing there, so a repo of that name isn't from this try: leave it as it is."


async def _has_remote(folder: Path, repo: str) -> bool:
    """Whether the folder's remote is the one APEX set for this repo."""
    if "origin" not in (await _git(folder, "remote")).split():
        return False
    return (await _git(folder, "config", "--get", "remote.origin.url")).strip() == f"https://github.com/{repo}.git"


async def _arrived(folder: Path, repo: str, commit: str) -> bool:
    """Whether the private repo has the commit as its main. GitFailed or GitHubError when it can't be told."""
    there = (await _git(folder, "ls-remote", "origin", f"refs/heads/{starter.BRANCH}", login=True)).split()
    return there[:1] == [commit] and (await gh_api(f"repos/{repo}")).get("private") is True


async def _publish(request_id: uuid.UUID, action: dict, description: str, session_factory) -> str:
    async with session_factory() as db:
        if action.get("started"):
            return await _settle(db, request_id, action, session_factory)
        plan = await make_github_plan(db, await _idea(db, action))
    if plan.describe() != description:
        raise BuildRefused(409, CHANGED)
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None or (await approvals.control_state(db, share=True)).paused:
            await db.rollback()
            return "done meanwhile" if req is None else "paused"
        req.proposed_action = {**action, "started": approvals.now().isoformat(timespec="seconds")}
        await db.commit()
    try:
        await _create_private(plan.repo)
        if await _has_remote(plan.folder, plan.repo):  # from a try nobody could tell the end of
            await _git(plan.folder, "remote", "remove", "origin")
        await _git(plan.folder, "remote", "add", "origin", f"{plan.url}.git")
        # The very commit he read about, and nothing that his git's settings would send along: tags and
        # other repos inside this one weren't looked through
        await _git(plan.folder, "push", "--quiet", "--no-verify", "--no-follow-tags", "--recurse-submodules=no", "origin",
                   f"{plan.commit}:refs/heads/{starter.BRANCH}", timeout=PUSH_TIMEOUT, login=True)
    except (GitHubError, GitFailed) as e:
        logger.warning("%s could not be put on GitHub: %s", plan.key, e)
        # Only the answer may have been lost. When GitHub can't be asked either, the next round finds out
        if await _has_remote(plan.folder, plan.repo):
            if await _arrived(plan.folder, plan.repo, plan.commit):
                return await _published(request_id, plan.project_id, plan.repo, plan.folder, session_factory)
            await _git(plan.folder, "remote", "remove", "origin")
        await _end(session_factory, request_id, "failed",
                   f"{plan.key} isn't on GitHub ({plan.url}): {e}. "
                   f"{UNTOUCHED if isinstance(e, NotMade) else LOOK} The project on this PC is as it was.")
        return "failed"
    return await _published(request_id, plan.project_id, plan.repo, plan.folder, session_factory)


async def _published(request_id: uuid.UUID, project_id: uuid.UUID, repo: str, folder: Path,
                     session_factory) -> str:
    """The branch is there: APEX's side of it."""
    from src.first_build import OVER  # first_build comes after this step
    url = f"https://github.com/{repo}"
    async with session_factory() as db:
        idea_id = await db.scalar(select(Idea.id).where(
            Idea.promoted_to_project_id == project_id, Idea.deleted_at.is_(None)).limit(1))
        req = await _locked(db, request_id)
        project = await db.scalar(select(Project).where(Project.id == project_id).with_for_update())
        if project is not None:
            project.github_repo, project.repo_visibility = url, "private"
        goes_on = idea_id is not None and project is not None and project.stage not in OVER
        if req is None:
            await db.commit()
        else:
            await approvals.record_outcome(db, req, "ok", ACTOR)
    try:
        # So that git status and git pull know where main goes
        await _git(folder, "branch", "--quiet", f"--set-upstream-to=origin/{starter.BRANCH}", starter.BRANCH)
    except GitFailed:
        logger.warning("%s: main doesn't follow origin yet", repo)
    await idea_build._tell(f"{repo} is on GitHub, private: {url}" + (
        f"\nNext: /build {ref(idea_id)} start shows what Forge would build first, and asks for your OK."
        if goes_on else ""))
    await _event("project.published", project_id, {"repo": repo, "private": True})
    return "published"


async def _settle(db: AsyncSession, request_id: uuid.UUID, action: dict, session_factory) -> str:
    """APEX stopped after it had begun, or couldn't tell how it went. If the very commit arrived in a private
    repo, the rest is done now. If not, nothing is tried again: the remote APEX set goes, and Hunter is told
    to look. When GitHub can't be asked, a later round tries again (SETTLE_TRIES)."""
    project_id, repo = uuid.UUID(str(action.get("project_id"))), str(action.get("repo"))
    path = await db.scalar(select(Project.local_path).where(Project.id == project_id))
    await db.rollback()  # nothing is held while git and GitHub work
    folder = Path(path).expanduser() if path else None  # never the folder APEX itself runs in
    if folder is not None and await _has_remote(folder, repo):
        if await _arrived(folder, repo, str(action.get("commit"))):
            return await _published(request_id, project_id, repo, folder, session_factory)
        await _git(folder, "remote", "remove", "origin")
    await _end(session_factory, request_id, "failed", (
        f"APEX stopped while it was putting {repo} on GitHub, so it may be half done. {LOOK}"), counts=False)
    return "cut off"


async def carry_out(request_id: uuid.UUID, session_factory) -> str:
    """Carries out one approved request. Returns what happened, for the log."""
    async with session_factory() as db:
        req = await _locked(db, request_id)
        if req is None:
            return "already done"
        if await approvals.is_paused(db):
            await db.rollback()
            return "paused"
        kind, level, number, description = req.type, req.level, req.number, req.description
        action = req.proposed_action if isinstance(req.proposed_action, dict) else {}
        await db.rollback()  # nothing is held while git and GitHub work
    folder = action.get("folder")
    try:
        if level != LEVEL:
            raise BuildRefused(409, f"it was approved as {level}, and this takes {LEVEL}: an OK and a code")
        if kind == GITHUB_KIND:
            return await _publish(request_id, action, description, session_factory)
        return await _scaffold(request_id, number, action, description, session_factory)
    except BuildRefused as e:
        # Not the action's failure: it never got to act, or not on what he approved
        why, counts, result = f"nothing was made: {e.detail}.", False, "refused"
    except Exception as e:  # not a CancelledError (APEX stops): the next round clears up and starts again
        logger.exception("%s could not be carried out", rules.key(number))
        async with session_factory() as db:
            req = await _locked(db, request_id)
            kept = req.proposed_action if req is not None and isinstance(req.proposed_action, dict) else {}
            if kept.get("started") and (tries := kept.get("tries", 0) + 1) < SETTLE_TRIES:
                # It had begun on GitHub: the next round finds out how far it got
                req.proposed_action = {**kept, "tries": tries}
                await db.commit()
                return "later"
        why, counts, result = f"it failed ({type(e).__name__}). APEX's log says more.", True, "failed"
        why += (" Nothing was left behind." if kind == KIND else f" {LOOK}" if kept.get("started")
                else " Nothing was sent to GitHub.")
    if kind == KIND and isinstance(folder, str) and re.fullmatch(starter.FOLDER_PATTERN, folder):
        try:
            await _clear(session_factory, request_id, number, folder)
        except (BuildRefused, OSError, GitFailed) as e:
            logger.exception("%s left something behind", rules.key(number))
            why += f" But something may be left in {root_folder()}: {e}."
    await _end(session_factory, request_id, "failed", why, counts=counts)
    return result


async def run_job(session_factory=None) -> None:
    """The idea-scaffolds job: carries out the approved requests, oldest first."""
    if session_factory is None:
        from src.db.session import AsyncSessionLocal as session_factory
    async with session_factory() as db:
        if await approvals.is_paused(db):
            return
        due = list(await db.scalars(
            select(ApprovalRequest.id)
            .where(ApprovalRequest.type.in_((KIND, GITHUB_KIND)), ApprovalRequest.status == "approved",
                   ApprovalRequest.level != "L1", ApprovalRequest.outcome.is_(None))
            .order_by(ApprovalRequest.responded_at, ApprovalRequest.number)))
    for request_id in due:
        logger.info("Scaffold %s: %s", request_id, await carry_out(request_id, session_factory))
