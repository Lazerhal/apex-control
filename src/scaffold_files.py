"""What a new project's repo starts with, worked out from an idea's approved spec: its name, key,
folder and type, and the text of every file. Nothing is read or written here; src/scaffold.py does
that.

The files, by where they come from:

- docs/ and APEX.md: the project's documents as Scribe writes them (src/scribe/markdown.py), from the
  same facts APEX registers the project with. A file of the template with one of those paths is left
  out: the ones in apex-project-templates are in an older form that APEX can't read back, and state
  facts of the projects they were written from.
- docs/spec.md: the spec, word for word as Hunter approved it.
- README.md, CLAUDE.md and .gitignore: STARTERS below, unless the template has its own.
- everything else in the template, as it is. In its Markdown files the placeholders that
  apex-project-templates uses for what APEX knows are filled in (fill()).
"""
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from itertools import combinations

from src import idea_spec
from src.forge_rules import PROJECT_KEY_PATTERN
from src.forge_worker.runner import cut_text
from src.grok_guard import ASSIGNED, PLACEHOLDER, SECRET_SHAPES, secret_path, unsafe
from src.scribe.markdown import ROOT_FILE, write
from src.scribe.schema import FILES
from src.scribe.validate import SECRETS

STAGE = "planning"
BRANCH = "main"
SPEC_FILE = "docs/spec.md"

NAME_CHARS = 60           # projects.name
FOLDER_CHARS = 40
FOLDER_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"
DESCRIPTION_CHARS = 280   # short_description in APEX_MARKDOWN_SCHEMA.md
GOAL_CHARS = 600
TITLE_CHARS = 200         # of a task, which its column would let be 300
TASKS = 10

# Words of Austin's commands that stand where a project key may (/forge hide, /recommend today), and the
# names of the other Forge builders
RESERVED_KEYS = frozenset({"HIDE", "TODAY", "GROK", "LITE"})

# What each type is, in a few words, and words in a spec that speak for it. The first that has two of
# them is the guess, in this order; none: product-tool
TYPES = {
    "governed-system": ("a system with strict rules and approval gates", (
        r"trad(?:e|es|ing)", r"risk limits?", r"paper[- ]only", r"strateg(?:y|ies)", r"governance",
        r"kill switch", r"backtest\w*", r"approval gates?")),
    "content-engine": ("a content site that publishes by itself", (
        r"blog", r"articles?", r"posts?", r"publish\w*", r"seo", r"affiliates?", r"newsletter",
        r"readers?", r"content")),
    "saas": ("an app people subscribe to", (
        r"saas", r"subscri\w+", r"sign[- ]?ups?", r"log[- ]?ins?", r"accounts?", r"billing",
        r"stripe", r"free tier", r"per month")),
    "product-tool": ("a tool or digital product", ()),
}
DEFAULT_TYPE = "product-tool"

_STOPWORDS = frozenset({"a", "an", "and", "at", "by", "for", "from", "in", "of", "on", "or", "the",
                        "to", "with"})


class NotSafe(Exception):
    """A file that may not go into the repo. The message is for Hunter, without what the file says."""


@dataclass(frozen=True)
class Template:
    type: str
    version: str              # the templates repo's commit, short
    files: dict[str, bytes] = field(default_factory=dict)
    executable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Project:
    """What the files are written from."""
    name: str
    key: str
    type: str
    folder: str               # the folder's name, and the GitHub repo's
    local_path: str
    spec: idea_spec.Version
    approved_on: date | None
    idea_ref: str
    template: Template = field(default_factory=lambda: Template(DEFAULT_TYPE, ""))


# ── Name, folder, key and type ────────────────────────────────────

def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def default_name(title: str) -> str:
    """The idea's title as a project's name: one line that fits."""
    line = " ".join("".join(c if c.isprintable() else " " for c in title).split())
    return cut_text(line, NAME_CHARS - 1)


def default_folder(name: str) -> str | None:
    """quote-tracker for "Quote tracker!". None: the name has nothing to make one from."""
    words = re.findall(r"[a-z0-9]+", re.sub(r"['’`]", "", _ascii(name).lower()))
    folder = ""
    for word in words:
        longer = f"{folder}-{word}" if folder else word[:FOLDER_CHARS]
        if len(longer) > FOLDER_CHARS:
            break
        folder = longer
    return folder or None


def default_key(name: str, taken: set[str]) -> str | None:
    """A free key that reads like the name: its initials, the start of its first word, then other
    letters of it in order."""
    words = [w for w in re.findall(r"[A-Z]+", re.sub(r"['’`]", "", _ascii(name).upper()))]
    words = [w for w in words if w.lower() not in _STOPWORDS] or words
    if not words:
        return None
    letters = "".join(words)
    tries = ["".join(w[0] for w in words)[:5]]
    if len(words) > 1:
        tries += [(words[0][:2] + words[1][0]), (words[0][0] + words[1][:2])]
    tries += [words[0][:3], words[0][0] + re.sub(r"[AEIOU]", "", letters[1:])[:2], letters[:4]]
    tries += ["".join((letters[0], *rest)) for rest in combinations(letters[1:12], 2)]
    tries += [f"{letters[0]}{a}{b}" for a in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
              for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
    return next((key for key in tries if len(key) >= 3 and re.fullmatch(PROJECT_KEY_PATTERN, key)
                 and key not in taken and key not in RESERVED_KEYS), None)


def guess_type(text: str, known: set[str]) -> str:
    """The type of project a spec describes, among those there is a template for."""
    # What is out of scope says what it is not
    said = "\n".join(body for name, body in idea_spec.sections(text).items()
                     if name != "Out of scope for now").casefold()
    for name, (_, words) in TYPES.items():
        if name in known and sum(bool(re.search(rf"\b{word}\b", said)) for word in words) >= 2:
            return name
    return DEFAULT_TYPE if DEFAULT_TYPE in known else min(known)


# ── What the spec says ────────────────────────────────────────────

def _plain(text: str) -> str:
    """A line of the spec without its Markdown marks."""
    text = re.sub(r"^\[[ xX]\]\s+", "", text.strip())
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1", r"\2", text)
    text = re.sub(r"(?<![\w*])\*(?=\S)([^*]+?)(?<=\S)\*(?![\w*])", r"\1", text)
    return " ".join(text.replace("`", "").split())


def _without_code(lines: list[str]) -> tuple[list[str], list[str]]:
    """(the lines without their code blocks, what is in the blocks). An indented block is part of the
    entry it stands in, which goes on after it; any other leaves an empty line. One that never ends is
    none: only its edge goes."""
    kept, code, at = [], [], 0
    while at < len(lines):
        line, end = lines[at], at
        if not (opened := idea_spec._FENCE.match(line)):
            kept.append(line)
        else:
            end = max(idea_spec._block_end(lines, at, opened["fence"]), at)
            code += [*lines[at + 1:end], ""]
            if end == at or not line[0].isspace():
                kept.append("")
        at = end + 1
    return kept, code


def points(body: str, prose: bool = False) -> list[str]:
    """What a section lists: the entries of its outermost list, without what is nested below them. A
    section without a list gives its paragraphs. prose: paragraphs between the lists count too. Code
    blocks are left out, unless there is nothing else."""
    lines, code = _without_code(body.splitlines())
    return _points(lines if "".join(lines).strip() else code, prose)


def _points(lines: list[str], prose: bool) -> list[str]:
    # A sub-heading or a rule is no point, and ends the one before it
    lines = ["" if re.match(r"\s*(?:#{1,6}\s|-{3,}\s*$)", line) else line for line in lines]
    marks = [re.match(r"(\s*)(?:[-*+]|\d{1,3}[.)])\s+(\S.*)", line) for line in lines]
    depth = min((len(mark[1].expandtabs(4)) for mark in marks if mark), default=None)
    prose = prose or depth is None
    entries, grows, below = [], False, False  # grows: the next line goes on with the last entry
    for line, mark in zip(lines, marks):
        if mark and len(mark[1].expandtabs(4)) == depth:
            entries.append(mark[2])
            grows, below = True, False
        elif mark:
            grows, below = False, True
        elif not line.strip():
            grows = below = False
        elif grows:
            entries[-1] += " " + line.strip()
        elif prose and not below and not line[0].isspace():
            entries.append(line)
            grows = True
    said = [_plain(entry) for entry in entries]
    return [entry for entry in said
            if re.sub(r"[\W_]", "", entry).casefold() not in ("", "none", "tbd", "todo", "na")]


def summary(text: str) -> str | None:
    """What the project is about: the start of the spec's Problem section."""
    said = " ".join(one if re.search(r"[.!?:]$", one) else f"{one}."
                    for one in points(idea_spec.sections(text).get("Problem", ""), prose=True))
    if len(said) <= DESCRIPTION_CHARS:
        return said or None
    # Whole sentences, if the first one fits
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", said) if m.end() <= DESCRIPTION_CHARS]
    return said[:ends[-1]] if ends else cut_text(said, DESCRIPTION_CHARS - 1)


def goal(text: str) -> str | None:
    features = points(idea_spec.sections(text).get("Core features for a first version", ""))
    if not features:
        return None
    listed = "; ".join(one.rstrip(".") for one in features)
    return cut_text(f"A first version that works, with: {listed}", GOAL_CHARS - 1)


@dataclass(frozen=True)
class Step:
    title: str
    description: str | None = None  # the whole of it, when the title had to be cut


def steps(text: str) -> list[Step]:
    """The spec's first steps, as the project's first tasks."""
    found = points(idea_spec.sections(text).get("First three steps", ""))[:TASKS]
    return [Step(one) if len(one) <= TITLE_CHARS else Step(cut_text(one, TITLE_CHARS - 1), one)
            for one in found]


# ── The project, as APEX registers it ─────────────────────────────

def status_note(project: Project) -> str:
    return (f"Planned: the repo has the approved spec (version {project.spec.number}) and starter files. "
            "Nothing is built yet.")


def decision(project: Project) -> dict:
    """The first line of the decision log."""
    return {"title": f"Build what version {project.spec.number} of the spec says",
            "context": f"The project comes from the idea {project.idea_ref}. Its spec is in {SPEC_FILE}.",
            "decision_made": f"Version {project.spec.number} of the spec is what the first version is "
                             "built from.",
            "rationale": "Hunter approved that version."}


def documents(project: Project, apex_id: str, day: date) -> dict:
    """The project's documents as data, as Scribe's Store.load gives them once it is registered."""
    tasks = [{"id": f"T-{n:03d}", "title": step.title, "description": step.description,
              "priority": "medium", "type": "feature", "added_date": day}
             for n, step in enumerate(steps(project.spec.text), 1)]
    data = {
        "project-identity": {
            "apex_id": apex_id, "name": project.name, "type": project.type, "stage": STAGE,
            "owner": "Hunter Lazenby", "created_date": day, "last_updated": day, "apex_version": "1.0"},
        "project-summary": {
            "short_description": summary(project.spec.text), "goal": goal(project.spec.text),
            "status_note": status_note(project)},
        "repo-access": {"visibility": "private", "primary_branch": BRANCH,
                        "local_path": project.local_path},
        # What a new project starts with in the database
        "costs": {"monthly_total_estimate_usd": Decimal("0.00"), "cost_efficiency_flag": "healthy"},
        "metrics-kpis": {"revenue_monthly_usd": Decimal("0.00")},
        "decision-log": {"decisions": [{"id": "D-001", "date": day, "made_by": "Hunter Lazenby",
                                        **decision(project)}]},
    }
    return {**data, "task-backlog": {"tasks": tasks}} if tasks else data


# ── The files ─────────────────────────────────────────────────────

GITIGNORE = """\
# Secrets stay out of git: .env.example names them, without values
.env
.env.*
!.env.example

node_modules/
.venv/
__pycache__/
dist/
build/
*.log
.DS_Store
"""


def _readme(project: Project) -> str:
    about = summary(project.spec.text)
    return "\n\n".join([
        f"# {project.name}", *([about] if about else []),
        f"Nothing is built yet: this is the approved spec and the documents APEX keeps for "
        f"{project.key}.",
        f"- [The spec]({SPEC_FILE}): what the first version is, and what it isn't\n"
        "- [First steps](docs/tasks.md)\n"
        f"- [Where it stands]({ROOT_FILE})"]) + "\n"


def _claude(project: Project) -> str:
    return f"""\
# {project.name} ({project.key})

Read `{SPEC_FILE}` first: it is the spec Hunter approved. Then `docs/tasks.md` and `docs/decisions.md`.

- Build what the spec lists for the first version. What it puts under "Out of scope for now" stays out,
  and what is under "Open questions" is Hunter's to answer: ask, don't guess.
- Work on a branch and open a pull request. Hunter merges.
- No secret goes into a file here. `docs/environment-variables.md` has the names, `.env` the values, and
  git ignores `.env`.
- The other files in `docs/` are APEX's documents: change what is in them, and leave their headings and
  table columns as they are. `{ROOT_FILE}` is written from them, so don't change it by hand.
- At the end of a session, say in `docs/handoff.md` what was done, what is left, what is blocked and what
  comes next.
"""


def _spec(project: Project) -> str:
    on = f" on {project.approved_on.isoformat()}" if project.approved_on else ""
    return (f"# {project.name}: the spec\n\nVersion {project.spec.number}, approved by Hunter{on}. "
            f"It comes from the idea {project.idea_ref} in APEX.\n\n{project.spec.text.strip()}\n")


STARTERS = {"README.md": _readme, "CLAUDE.md": _claude, ".gitignore": lambda project: GITIGNORE}


def fill(text: str, project: Project, apex_id: str) -> str:
    """A template's Markdown with the placeholders filled in for which APEX has the value. The others
    ask for something only a person knows, so they stay."""
    text = re.sub(r"\bAPEX-[A-Z]+-YYYYMM-NNN\b", apex_id, text)
    known = {"[Project Name]": project.name, "[repo]": project.folder, "[stage]": STAGE}
    return re.sub(r"\[(?:Project Name|repo|stage)\]", lambda m: known[m[0]], text)


def written_by_apex(path: str) -> bool:
    """Whether a template's file with this path is left out, because APEX writes that one."""
    return path in FILES or path in (ROOT_FILE, SPEC_FILE)


def starter_files(project: Project, apex_id: str, day: date) -> dict[str, bytes]:
    """Every file of the new repo by its path, in order. NotSafe if one of them may not be there."""
    found = {path: make(project).encode() for path, make in STARTERS.items()}
    for path, content in project.template.files.items():
        if written_by_apex(path):
            continue
        if path.lower().endswith(".md"):
            try:
                content = fill(content.decode("utf-8"), project, apex_id).encode()
            except UnicodeDecodeError:
                pass  # not text after all: as it is
        found[path] = content
    written = write(documents(project, apex_id, day), project.type, STAGE)
    found |= {path: text.encode() for path, text in {**written, SPEC_FILE: _spec(project)}.items()}
    # A README, say, is the template's own if it has one
    _check(found, written, {path for path in found if path in STARTERS and path not in project.template.files}
           | {path for path in found if written_by_apex(path)})
    return dict(sorted(found.items()))


# password = "three words or more", or two that don't start like a label, is a pass phrase if there is
# nothing but words, unless one of them is a word that a form, a hint or an error message is made of.
# passwordHint and the like are never one
_PASSWORD_NAME = re.compile(r"[\w.-]*(?:passw(?:or)?d|pwd)(?![\w.-])")
_PHRASE = re.compile(r"[\w'-]+(?:\s+[\w'-]+){2,}|[a-z][\w'-]*\s+[\w'-]+")
# mypassword, SuperSecretPassword: with letters only it could be a field's name, but not with these words
_WEAK = re.compile(r"(?:my|our|super|top|very|secret|strong|welcome|hello|qwerty|password|[-_])+", re.IGNORECASE)
_PROMPT = re.compile(r"\b(?:passwords?|enter|type|choose|use|your|must|least|characters?|please|forg[eo]t|wrong|invalid"
                     r"|incorrect|required|missing|too|the|an?|is|are|not|no|to|for|of|or|and)\b", re.IGNORECASE)


# password: My!Pass23 alone on its line as in YAML and env files, or "db_pass": "My!Pass23". Only with a
# sign, or with capitals, small letters and digits, which make it no name or number; SECRETS has most others
_BARE = re.compile(
    r"^[ \t]*(?:-[ \t]+|export[ \t]+)?[\"']?"
    r"(?:[\w.-]{0,60}(?:passw(?:or)?d|passphrase|pwd)|(?:[\w.-]{0,60}[_.-])?pass)[\"']?[ \t]*[:=][ \t]*[\"']?"
    r"(?![$/])(?=[^\s!@#%^*~+$]*[!@#%^*~+$]"
    r"|(?!argon2|base64|pbkdf2|bcrypt|sha\d)(?-i:(?=\S*[a-z])(?=\S*[A-Z])(?=\S*\d)[\w-]+(?:[\s\"']|$)))"
    r"(?!\S*://)[^\s()\[\]{}<>,;\"'`]{8,200}[\"']?,?[ \t]*(?:#.*)?$",
    re.IGNORECASE | re.MULTILINE)


def _assigned(match: re.Match) -> bool:
    """Whether name = "value" gives a secret away. grok_guard hides more than this: there a mistake costs
    nothing, and here it would keep a repo from being made. So not a sentence (but a pass phrase), a
    placeholder, a value that itself says password (a field's name, an address: no digit or sign in it),
    or a key's name without a digit in it."""
    name, value = (match[1] or match[4]).casefold(), match[3] or match[5]
    if len(value.split()) > 1:
        return bool(_PASSWORD_NAME.match(name) and _PHRASE.fullmatch(value.strip()) and not _PROMPT.search(value))
    if PLACEHOLDER.search(value) or value.casefold() == "postgres":
        return False
    if "password" in value.casefold():
        if _WEAK.fullmatch(value) and not re.fullmatch(r"[-_]*password[-_]*", value, re.IGNORECASE):
            return bool(_PASSWORD_NAME.match(name))
        if re.match(r"/|https?://", value) or not re.search(r"[\d!@#$%^*+~]", value):
            return False
    return bool(re.search(r"pass|pwd", name) or re.search(r"\d", value))


# What a value is in code that only names a secret: a call, an attribute, or words with a number
_CODE = re.compile(r"[a-z_][a-z0-9_]{0,30}(?:\.(?:[a-z_][a-z0-9_]{0,30}|[A-Za-z_]{1,40}))+|[a-z]+(?:[-_](?:[a-z]+|\d{1,3}))+")
_LOGIN = re.compile(r"(?:[a-z][a-z0-9+]*://)?([^\s:/@]*):([^\s:/@]*)@?")
_NO_PASSWORDS = ("password", "pass", "changeme", "postgres")  # what an example has in its place
_LOCAL_HOST = re.compile(r"@?(?:(?:localhost|127\.0\.0\.1|\[::1\]|host\.docker\.internal|example\.(?:com|org|net))"
                         r"(?![\w-]|\.\w)|[a-z]+(?=[:/]))")


def _harmless(match: re.Match) -> bool:
    """A match of SECRETS or SECRET_SHAPES that is no secret after all: the login of a database on the
    same PC whose password is none, or code that gets a value from somewhere."""
    found, after = match[0], match.string[match.end():match.end() + 40]
    if login := _LOGIN.fullmatch(found):
        return login[2].casefold() in (login[1].casefold(), *_NO_PASSWORDS) and bool(_LOCAL_HOST.match(after))
    name, _, value = re.sub("=", ":", found, count=1).partition(":")
    value = value.strip(" \t'\"")
    if "." not in value and after[:1] not in ("(", "[") and re.search(r"passw(?:or)?d|pwd", name.casefold()):
        return False  # blue-horse-42 names nothing when it is a password
    return bool(re.match(r"[\w-]*[ \t'\"]*[:=]", found)) and (after[:1] in ("(", "[") or bool(_CODE.fullmatch(value)))


# What a private key is without its first line: three lines or more of Base64 as wide as a PEM file's. Not
# of hashes (hex alone), nor of what is public
_KEY_BODY = re.compile(r"(?:^[ \t]*[A-Za-z0-9+/]{64}[ \t]*\r?\n){3}", re.MULTILINE)
_PUBLIC = re.compile(r"-----BEGIN ((?:TRUSTED )?CERTIFICATE|(?:RSA )?PUBLIC KEY)-----[\sA-Za-z0-9+/=]*-----END \1-----")


def _key_body(text: str) -> bool:
    return any(re.search(r"[g-zG-Z+/]", m[0]) for m in _KEY_BODY.finditer(_PUBLIC.sub("", text)))


def looks_secret(path: str, text: str) -> bool:
    return bool(secret_path(path) or unsafe(text) or _key_body(text) or _BARE.search(text)
                or any(map(_assigned, ASSIGNED.finditer(text)))
                or any(not _harmless(m) for shape in (SECRETS, SECRET_SHAPES) for m in shape.finditer(text)))


def readable(content: bytes) -> str:
    """A file's text, to look through. UTF-16 is text too, with a NUL beside each letter."""
    return content.replace(b"\x00", b"").decode("utf-8", "replace")


def pieces(text: str, size: int = 50_000, overlap: int = 9_000):
    """A long text in parts, each quick to look through; what one part cuts in two, the next has whole."""
    for start in range(0, max(len(text) - overlap, 1), size - overlap):
        yield text[start:start + size]


def _check(files: dict[str, bytes], written: dict[str, str], from_spec: set[str]) -> None:
    folders = {"/".join(path.split("/")[:n]) for path in files for n in range(1, path.count("/") + 1)}
    for path, content in files.items():
        parts = path.split("/")
        if (not path.isprintable() or "\\" in path or "\ufffd" in path
                or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)):
            raise NotSafe("the template has a file whose name isn't safe to use")
        if path in folders:
            raise NotSafe(f"the template has {path} both as a file and as a folder")
        text = readable(content)
        # Scribe has no exceptions: with one of these in a document it would stop writing it
        if (any(looks_secret(path, part) for part in pieces(text))
                or path in written and SECRETS.search(text)):
            where = "the spec or the idea's name" if path in from_spec else path
            raise NotSafe(f"{where} holds something that looks like a key, token or password")
