"""The doc freshness monitor: says when a project's code changed and its documents didn't.

    .venv/bin/python -m src.scribe.freshness          # every active project, saves nothing
    .venv/bin/python -m src.scribe.freshness GGD      # one
    .venv/bin/python -m src.scribe.freshness --save   # what the hourly job does, now

Each document that describes the code (doc_memory.WATCHED) is compared with the code. That is the main
branch in the project's checkout, as it was a day ago, so that a session has the day to write its
documents. It is only read, with git: nothing is fetched, and the working folder and .env files are
never opened. No model is involved, so nothing is guessed.

What came into the code, or went out of it, since a check last found the document in line with it (at
first: since APEX began to watch the document) is held against what the document says now, however
often it was changed in between:

- environment variables: names the code or a committed .env.example reads and the document doesn't
  list, and listed ones that are nowhere in the code any more
- tech stack (and how to run and deploy it): dependencies it doesn't name, or still names; another
  Node or Python than it gives; a package script it tells to run that is gone
- integrations: a known service it doesn't name, or still names

What the document can't be read for is held against the time it last changed:

- tech stack: changed Docker and hosting files, more than WRITTEN_AHEAD after it
- what works: MANY_CHANGES or more on the main branch, the newest LONG_AFTER or more after it

Without a checkout on this PC there is only the time of the newest commit on GitHub, from the GitHub
ingestor, to set against the documents' last change.

What it finds goes three ways: the project's freshness warning (the Reports page), its documents'
warnings (GET /docs, /missing in Austin), and one doc-fix finding for the project, kept up to date
and marked quiet once the documents are changed. Marking that finding done or rejected says that the
documents it names are right as they are: the code it was made from counts as known from then on. The
documents themselves are never changed here.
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
from datetime import datetime, timedelta, timezone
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
# A document is often written with the PR, and the PR merged later: what is merged this soon after
# the document changed was most likely in it
WRITTEN_AHEAD = timedelta(days=2)
MANY_CHANGES = 10
LONG_AFTER = timedelta(days=14)
CLOSED = ("done", "rejected")
SOURCE = "scribe"
FAMILY = f"{SOURCE} docs "  # and the memory's round: what its finding is found by
COMPARED = "Compared with "
NAMES_SHOWN = 8
MANIFESTS_READ = 60

# ── What the code says ────────────────────────────────────────────

CODE = tuple(f"*.{ending}" for ending in ("py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "mts", "vue"))
# The names night_batch.ENV_NAME finds and a few more forms, written for git grep
ENV_READ = (r"(process\.env\??\.|process\.env\[[\"']|import\.meta\.env\.|os\.environ(\.get)?\(?\[?[\"']"
            r"|getenv\([\"'])[A-Z][A-Z0-9_]+")
ENV_WHOLE = r"(process|import\.meta)\.env([^].[?A-Za-z0-9_]|$)"   # as in const { A, B: b } = process.env
UNPACKED = re.compile(r"\{([^{}]*)\}\s*=\s*(?:process|import\.meta)\.env\b")
COMMENT = re.compile(r"/\*.*?\*/|(?:^|(?<=[\s,]))//[^\n]*", re.S | re.M)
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
NOT_TO_RUN = ("dev", "test", "lint", "doc")  # requirements-dev.txt and the like: tools, not the code's
PACKAGE = re.compile(r"(?:@[\w.-]+/)?[A-Za-z0-9][\w.-]*")
# How a project is run and hosted, at the top of the repo or one folder down
RUN_FILES = frozenset((
    "dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml",
    "procfile", "railway.json", "railway.toml", "render.yaml", "vercel.json", "netlify.toml",
    "fly.toml", "nixpacks.toml", ".nvmrc", ".node-version", ".python-version", "runtime.txt"))
# Not the code: documents, which may well name what is gone, and what a lock file brings along
# What someone committed of their own settings isn't code either, and is never read
NOT_CODE = (":(exclude)*.md", ":(exclude)*.lock", ":(exclude)*package-lock.json",
            ":(exclude)*pnpm-lock.yaml", ":(exclude)*.env", ":(exclude)*.env.local",
            ":(exclude)*.env.*.local", ":(exclude)*.env.development", ":(exclude)*.env.staging",
            ":(exclude)*.env.production", ":(exclude)*.env.test")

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
    dependencies: set[str] = field(default_factory=set)       # what it runs with
    declared: set[str] = field(default_factory=set)           # those, and for tests, tools and extras
    unread: bool = False                                      # not all: one makes no sense, or too many
    run_files: dict[str, str] = field(default_factory=dict)   # path: what is in it, as git's hash
    run_with: dict[str, str] = field(default_factory=dict)    # "Node, server/package.json": ">=20"
    scripts: set[str] = field(default_factory=set)            # what "npm run" takes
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


async def _grep(folder: Path, commit: str, options: str, patterns, places) -> list[str]:
    """What git finds in the commit's files, the project's own only."""
    asked = [part for pattern in patterns for part in ("-e", pattern)]
    # Whatever the user's own git settings say
    found = await _git(folder, "grep", "--no-line-number", "--no-column", "--no-color",
                       f"-zoI{options}", *asked, commit, "--", *places) or ""
    matches = []
    for line in found.split("\n"):
        path, _, match = line.removeprefix(f"{commit}:").partition("\0")
        if match and _ours(path):
            matches.append(match)
    return matches


async def _env_names(folder: Path, commit: str) -> set[str]:
    names = set()
    for match in (await _grep(folder, commit, "E", [ENV_READ], CODE)
                  + await _grep(folder, commit, "E", [ENV_LISTED], ENV_LISTS)):
        names.add(NAME.findall(match)[-1])
    # These can go over several lines, which git grep doesn't
    unpacking = await _git(folder, "grep", "--no-color", "-zlIE", "-e", ENV_WHOLE, commit, "--", *CODE) or ""
    for found in filter(None, unpacking.split("\0")):
        path = found.removeprefix(f"{commit}:")
        if not _ours(path):
            continue
        if (text := await _git(folder, "cat-file", "blob", f"{commit}:{path}")) is None:
            raise GitFailed("a file can't be read")
        for match in UNPACKED.finditer(text):
            for part in COMMENT.sub("", match[1]).split(","):
                if name := NAME.match(part.strip()):  # not what it is called here, or its default
                    names.add(name[0])
    return names - NOT_SETTINGS


async def still_there(folder: Path, commit: str, words: set[str], whole: bool = True) -> set[str]:
    """Those of the words that are anywhere in the commit's code, in any case: a name can be read in
    ways that no pattern knows, such as a field of a settings class. whole=False: also as the start of
    a longer name (stripeClient, loadStripe, but not the aws in "draws")."""
    if not words:
        return set()
    places = (".", *NOT_CODE)
    if whole:
        found = await _grep(folder, commit, "wiF", sorted(words), places)
    else:
        found = await _grep(folder, commit, "iE", [f"(^|[^a-z]){word}" for word in sorted(words)], places)
        found += await _grep(folder, commit, "E", [  # loadStripe, usePostHog
            f"[a-z0-9]{word[0].upper()}" + "".join(f"[{c}{c.upper()}]" for c in word[1:])
            for word in sorted(words)], places)
    found = {match.lower() for match in found}
    return {word for word in words if any(
        match == word.lower() or not whole and match.endswith(word.lower()) for match in found)}


def _package_json(code: Code, path: str, text: str) -> None:
    try:
        said = json.loads(text)
    except ValueError:
        said = None
    if not isinstance(said, dict):
        code.unread = True
        return
    def part(name):
        value = said.get(name, {})
        if isinstance(value, dict):
            return value
        # What is written in a way that npm doesn't take says nothing, and not that there is none.
        # Old packages have their engines in a list
        code.unread = code.unread or name != "engines"
        return {}

    def packages(name):
        return {n for n in part(name) if PACKAGE.fullmatch(n) and not n.startswith("@types/")}
    code.dependencies |= packages("dependencies")
    code.declared |= (packages("dependencies") | packages("devDependencies")
                      | packages("peerDependencies") | packages("optionalDependencies"))
    if isinstance(node := part("engines").get("node"), str):
        code.run_with[f"Node, {path}"] = node
    code.scripts |= {name for name in part("scripts") if re.fullmatch(r"[\w:.-]+", name)}


def _python_names(lines) -> set[str]:
    """The packages in lines such as "flask[async]>=2" or "tool @ https://...". An address alone has
    no name to go by."""
    return {found[0].lower().replace("_", "-") for line in lines if isinstance(line, str)
            and (found := PACKAGE.match(line.strip()))
            and not re.match(r"\+|://", line.strip()[found.end():])}


def _pyproject(code: Code, path: str, text: str) -> None:
    try:
        said = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        code.unread = True
        return

    def right(value, kind):
        """Or an empty one: what is there but written wrong says nothing."""
        if isinstance(value, kind):
            return value
        code.unread = True
        return kind()

    def table(inside, *names) -> dict:
        for name in names:
            inside = right(inside.get(name, {}), dict)
        return inside
    project, poetry = table(said, "project"), table(said, "tool", "poetry")
    runs_with = (_python_names(right(project.get("dependencies", []), list))
                 | _python_names(table(poetry, "dependencies"))) - {"python"}
    code.dependencies |= runs_with
    code.declared |= runs_with | _python_names(table(poetry, "dev-dependencies"))
    for extra in (*table(project, "optional-dependencies").values(),
                  *table(said, "dependency-groups").values()):
        code.declared |= _python_names(right(extra, list))
    for group in table(poetry, "group"):
        code.declared |= _python_names(table(poetry, "group", group, "dependencies"))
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
        if depth <= 2 and (name in ("package.json", "pyproject.toml")
                           or name.startswith("requirements") and name.endswith(".txt")):
            manifests.append((path, name, parts[2]))
    code.unread = len(manifests) > MANIFESTS_READ
    for path, name, blob in manifests[:MANIFESTS_READ]:
        if (text := await _git(folder, "cat-file", "blob", blob)) is None:
            raise GitFailed("a file can't be read")
        if "\0" in text:
            code.unread = True  # UTF-16, as PowerShell's "pip freeze >" writes it
        elif name == "package.json":
            _package_json(code, path, text)
        elif name == "pyproject.toml":
            _pyproject(code, path, text)
        else:
            names = _python_names(text.splitlines())
            code.declared |= names
            if not any(word.startswith(NOT_TO_RUN) for word in re.split(r"[-_.]", name)):
                code.dependencies |= names
    code.env = await _env_names(folder, commit)
    return code


# ── What that means for a document ────────────────────────────────

RUN_FILES_CHANGED, ASKS_FOR = "changed files on how it runs or is hosted", " now asks for "
KINDS = ("new dependencies", "no longer a dependency", "this script is gone",
         "came into the code", "went out of the code")
NUMBER = r"\d{1,6}(?:\.\d{1,6})*"
COMPARED_WITH = re.compile(rf"(>=|<=|==|!=|~=|~>|[<>^~=]|)\s*v?({NUMBER})")
PRE_RELEASE = re.compile(r"(?<=\d)[.-]?(?:alpha|beta|canary|dev|next|nightly|pre|rc|a|b)[\d.]*")
# "node >=22", "node.js version 20 or 22": the version a text gives for it, not any number near it
GIVEN = {runtime: re.compile(
    rf"(?<![a-z0-9@/_-]){runtime}(?:\.?js)?(?![a-z])(?:[^a-z0-9\n]|version|runtime|lts|is|v){{0,12}}"
    rf"({NUMBER}(?:(?:\.x)?(?:, ?(?:and |or )?|/| or | and | to | ?- ?)v?{NUMBER}){{0,5}})")
    for runtime in ("node", "python")}

@dataclass
class Behind:
    """One document that is behind the code."""
    why: list[str] = field(default_factory=list)
    lacks: list[str] = field(default_factory=list)  # the names to add, all of them
    serious: bool = False  # someone who goes by the document would get it wrong
    # What it names that the code uses no more, but still has somewhere. Kept, to be looked at again
    leaving: list[str] = field(default_factory=list)


def named(names) -> str:
    names = sorted(names, key=str.lower)
    more = len(names) - NAMES_SHOWN
    return ", ".join(names[:NAMES_SHOWN]) + (f" and {more} more" if more > 0 else "")


def text_of(said) -> str:
    """The words of a document, in small letters: what is written in it, without its columns' names."""
    if isinstance(said, dict):
        return "\n".join(f"{str(key).lower()} {text_of(value)}" for key, value in said.items())
    if isinstance(said, list):
        return "\n".join(text_of(list(entry.values()) if isinstance(entry, dict) else entry)
                         for entry in said)
    return str(said).lower()


def _said(contents: dict) -> str:
    return "\n".join(text_of(value) for fields in contents.values() for value in fields.values())


def mentions(text: str, name: str, family: bool = True) -> bool:
    """Whether the document's text (in small letters) names it, also as React Router for react-router.
    family: naming only Sentry is enough for @sentry/node."""
    name = name.lower()
    if name.startswith("@"):
        if name in text:
            return True
        if not family:
            return False
        name = name[1:].split("/")[0]
    return bool(re.search(_written(name), text))


def _written(name: str) -> str:
    """A pattern for a name in small letters, however its words are held together."""
    if name.startswith("@"):
        return re.escape(name)
    words = [re.escape(word) for word in re.split(r"[-_. ]+", name) if word]
    return rf"(?<![a-z0-9]){'[-_. ]?'.join(words)}(?![a-z0-9])"


# Each of these holds what changed between the two commits against what the document says now. left:
# what was already leaving at the first one

async def _environment(said: dict, was: Code, now: Code, left: set[str], still) -> Behind:
    rows = (said.get("environment-variables") or {}).get("variables") or []
    # A row may be about several: "SMTP_HOST, SMTP_PORT"
    listed = {name for row in rows if isinstance(row, dict)
              for name in NAME.findall(str(row.get("name") or ""))}
    found = Behind(lacks=sorted(now.env - was.env - listed))
    if found.lacks:
        found.why.append(f"the code reads {named(found.lacks)}, not listed here")
    gone = (listed & (was.env | left)) - now.env
    found.leaving = sorted(await still(gone))
    if gone := gone - set(found.leaving):
        found.why.append(f"the code no longer reads {named(gone)}, still listed here")
    found.serious = bool(found.why)
    return found


async def _services(said: str, was: Code, now: Code, left: set[str], still) -> Behind:
    def known(service):
        return any(mentions(said, sign) for sign in (service, *KNOWN_SERVICES[service]))
    # Next to a commit that couldn't be read whole, what was there all along would seem new
    found = Behind(lacks=[] if was.unread else sorted(
        s for s in now.services - was.services if not known(s)))
    if found.lacks:
        found.why.append(f"{named(found.lacks)} came into the code, not named here")
    gone = [] if now.unread else [
        s for s in (was.services | left & KNOWN_SERVICES.keys()) - now.services if known(s)]
    there = await still({sign for service in gone for sign in KNOWN_SERVICES[service]}, whole=False)
    found.leaving = sorted(service for service in gone if there & set(KNOWN_SERVICES[service]))
    if gone := set(gone) - set(found.leaving):
        found.why.append(f"{named(gone)} went out of the code, still named here")
    found.serious = bool(found.why)
    return found


def _still_named(said: str, left: set[str], there: set[str]) -> set[str]:
    """Those that left which the text still names. The longest names first, each taken out of the
    text: "psycopg2-binary" doesn't name the psycopg2 that it replaced, and React Router isn't
    React."""
    families, found = {name.split("/")[0] for name in there if name.startswith("@")}, set()
    for name in sorted(left | there, key=lambda name: (-len(name), name)):
        if name in left and mentions(said, name, family=False):
            found.add(name)
        said = re.sub(_written(name.lower()), " ", said)
    return found | {name for name in left if name.startswith("@")
                    and name.split("/")[0] not in families and mentions(said, name)}


def _tech_stack(said: str, was: Code, now: Code, left: set[str]) -> Behind:
    found = Behind(lacks=[] if was.unread else sorted(
        name for name in now.dependencies - was.dependencies if not mentions(said, name)))
    if found.lacks:
        found.why.append(f"new dependencies: {named(found.lacks)}")
    left = was.dependencies | left
    found.leaving = sorted(name for name in (left & now.declared) - now.dependencies
                           if mentions(said, name))  # only for tests or tools now
    if gone := set() if now.unread else _still_named(said, left - now.declared, now.declared):
        found.why.append(f"no longer a dependency, still named here: {named(gone)}")
    for what, version in now.run_with.items():
        if was.run_with.get(what, version) != version and not _fits(said, what.split(",")[0], version):
            found.why.append(f"{what}{ASKS_FOR}{one_line(version, 40)}, "
                             f"before {one_line(was.run_with[what], 40)}")
    if scripts := set() if now.unread else {name for name in was.scripts - now.scripts if re.search(
            rf"\b(?:npm|pnpm|yarn|bun)(?: run)? {re.escape(name.lower())}(?![\w:.-])", said)}:
        found.why.append(f"this script is gone, and the steps here run it: {named(scripts)}")
    found.serious = bool(gone or scripts)
    return found


def _numbers(version: str) -> list[int]:
    return [int(part) for part in version.split(".")]


def _fits(said: str, runtime: str, asked: str) -> bool:
    """Whether a version that the text (in small letters) gives for Node or Python is one that is
    asked for, such as ">=22 <25", "20 - 22" or "^20.1 || 22.x"."""
    asked = PRE_RELEASE.sub("", asked)
    asked = re.sub(rf"({NUMBER})\s+-\s+v?({NUMBER})", r">=\1 <=\2", asked)
    options = [COMPARED_WITH.findall(option) for option in asked.split("||")]
    if not all(options):
        return True  # "lts/*" asks for no number
    given = [_numbers(number) for found in GIVEN[runtime.lower()].finditer(said)
             for number in re.findall(NUMBER, found[1])]
    if runtime == "Python" and any(len(version) > 1 for version in given):
        given = [version for version in given if len(version) > 1]  # not the 3 of "python3 -m venv"
    return any(all(_holds(version, sign, _numbers(number)) for sign, number in option)
               for version in given for option in options)


def _holds(given: list[int], sign: str, asked: list[int]) -> bool:
    """As far as both say: 22 is in ">=22.4", and also in "<22.9"."""
    both = min(len(given), len(asked))
    ours, theirs = given[:both], asked[:both]
    if sign == ">=":
        return ours >= theirs
    if sign == ">":
        return ours > theirs or ours == theirs and len(given) < len(asked)
    if sign == "<=":
        return ours <= theirs
    if sign == "<":
        return ours < theirs or ours == theirs and any(asked[both:])
    if sign == "!=":
        return ours != theirs or len(given) < len(asked)
    if sign == "^":
        return ours >= theirs and ours[0] == theirs[0]
    if sign.startswith("~"):
        alike = max(1, len(asked) - 1)
        return ours >= theirs and ours[:alike] == theirs[:alike]
    return ours == theirs


def _run_files(was: Code, now: Code) -> list[str]:
    paths = was.run_files.keys() | now.run_files.keys()
    files = [path for path in paths if was.run_files.get(path) != now.run_files.get(path)]
    return [f"{RUN_FILES_CHANGED}: {named(files)}"] if files else []


def _kind(why: str) -> str:
    """What such a sentence is about, whichever names are in it."""
    if ASKS_FOR in why:
        return why.split(ASKS_FOR)[0]
    return next((kind for kind in (RUN_FILES_CHANGED, *KINDS) if kind in why), why)


# ── One project ───────────────────────────────────────────────────

@dataclass
class Checked:
    commit: str | None = None       # the code it looked at. None: only GitHub's word for it
    day: str | None = None
    branch: str | None = None
    behind: dict[str, Behind] = field(default_factory=dict)
    in_repo: list[str] = field(default_factory=list)  # behind here, and changed in the repo itself
    unsure: set[str] = field(default_factory=set)     # not all of the code could be read for these
    leaving: dict[str, list[str]] = field(default_factory=dict)  # see Behind
    # The code that what is behind here is from: {line, commit, at}. Older than commit while
    # something from an earlier check stands
    shown: dict = field(default_factory=dict)
    lagging: bool = False           # GitHub has a commit this PC's checkout doesn't
    refused: str | None = None      # why nothing can be said

    def stands(self, before: dict) -> None:
        """Something that an earlier check found is in this one."""
        shown = before.get("shown")
        # A commit says more than GitHub's day
        if shown and (shown["commit"] is None, shown["at"]) < (self.shown["commit"] is None, self.shown["at"]):
            self.shown = shown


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
    if found is not None and not found.strip():
        found = await _git(folder, "rev-list", "--first-parent", "--max-parents=0", tip, "--")
    if not (found or "").strip():
        raise GitFailed("the history can't be read")
    return found.split()[-1]


async def _has(folder: Path, commit: str | None) -> bool:
    return bool(commit) and await _git(folder, "cat-file", "-e", f"{commit}^{{commit}}") is not None


def _title(path: str) -> str:
    return title_of(PurePosixPath(path).stem)


def _changed(doc: dict) -> datetime:
    """When the document last changed, or was last said to be right."""
    return max(datetime.fromisoformat(doc["at"]), datetime.fromisoformat(doc["from"]))


def _before(memory: dict, path: str, doc: dict) -> dict | None:
    """What the last check found behind in the document, if it is still the same document."""
    found = (memory.get("stale") or {}).get(path)
    return found if found and found["digest"] == doc["digest"] else None


async def look(project: Project, data: dict[str, dict], memory: dict, activity: RepoActivity | None,
               now: datetime) -> Checked:
    """Compares the documents with the code. Only reads."""
    docs, code_at = doc_memory.filled_in(memory), now - GRACE
    folder = Path(project.local_path).expanduser() if project.local_path else None
    tip = (await _tip(folder, project.primary_branch or "main")
           if folder and (folder / ".git").exists() else None)
    if tip is None:
        checked = _by_github_alone(docs, activity)
        # A checkout that is gone, or on a disk that isn't there now, puts nothing right
        for path, doc in docs.items():
            if not checked.refused and path not in checked.behind and (
                    before := _before(memory, path, doc)):
                checked.behind[path] = Behind(before["why"], serious=before.get("serious") is True)
                checked.stands(before)
        return checked
    commit = await _as_of(folder, tip, code_at)
    day = (await _git(folder, "log", "-1", "--no-show-signature", "--format=%cI", commit, "--") or "").strip()
    if not day:
        raise GitFailed("the date of its newest commit can't be read")
    checked = Checked(commit, day[:10], project.primary_branch or "main")
    checked.shown = {"line": f"{COMPARED}{checked.branch} as of {checked.day} ({commit[:12]})",
                     "commit": commit, "at": datetime.fromisoformat(day).astimezone(timezone.utc).isoformat()}
    checked.lagging = activity is not None and bool(activity.last_commit_sha) and not await _has(
        folder, activity.last_commit_sha)
    codes: dict[str, Code] = {}

    async def code(at: str) -> Code:
        if at not in codes:
            codes[at] = await read_code(folder, at)
        return codes[at]

    async def still(words: set[str], whole: bool = True) -> set[str]:
        return await still_there(folder, commit, words, whole)
    for path, doc in docs.items():
        since, start = _changed(doc), datetime.fromisoformat(doc["from"])
        # The code when the document last changed or was said to be right, and the last code that it
        # was in line with. Never newer than the code that is looked at
        base = (doc["commit"] if since == start and await _has(folder, doc.get("commit"))
                else await _as_of(folder, tip, min(since, code_at)))
        known = (doc["known"] if await _has(folder, doc.get("known"))
                 else await _as_of(folder, tip, min(start, code_at)))
        said, left = doc_memory.contents(data, path), set(doc.get("leaving") or ())
        if path == WORKS:
            found = await _works(folder, commit, base, since, day)
        elif path == ENVIRONMENT:
            found = await _environment(said, await code(known), await code(commit), left, still)
        elif path == SERVICES:
            found = await _services(_said(said), await code(known), await code(commit), left, still)
        else:
            found = _tech_stack(_said(said), await code(known), await code(commit), left)
            # Someone who says that it is right says so of that code, and not of what comes after
            written = base if start > datetime.fromisoformat(doc["at"]) else await _as_of(
                folder, tip, min(since + WRITTEN_AHEAD, code_at))
            found.why += _run_files(await code(written), await code(commit))
        if path in (TECH, SERVICES) and (await code(commit)).unread:
            checked.unsure.add(path)
            # What the last check said stands until the code can be read whole again, or the document
            # is changed. Which files it is run with is always known
            if before := _before(memory, path, doc):
                kept = [why for why in before["why"] if _kind(why) != RUN_FILES_CHANGED]
                kinds = {_kind(why) for why in kept}
                found.why = kept + [why for why in found.why if _kind(why) not in kinds]
                found.serious = found.serious or before.get("serious") is True
                if kept:
                    checked.stands(before)
        checked.leaving[path] = found.leaving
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
    if many < MANY_CHANGES or datetime.fromisoformat(day) - since < LONG_AFTER:
        return Behind()
    return Behind([f"{many} changes were merged or committed since, the newest on {day[:10]}"])


def _by_github_alone(docs: dict, activity: RepoActivity | None) -> Checked:
    if activity is None or activity.last_commit_at is None:
        return Checked(refused="its main branch isn't on this PC, and no commit was read from GitHub")
    checked = Checked(day=activity.last_commit_at.date().isoformat())
    checked.shown = {"line": f"{COMPARED}GitHub as of {checked.day}", "commit": None,
                     "at": activity.last_commit_at.astimezone(timezone.utc).isoformat()}
    last = max((_changed(doc) for doc in docs.values()), default=None)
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
        if not doc_memory.filled_in(self.memory):
            return [f"{self.project}: none of the documents about the code is filled in ({code})"]
        if not c.behind:
            return [f"{self.project}: the documents are up to date with the code ({code})"]
        lines = [f"{self.project}: {len(c.behind)} behind the code ({code})"]
        for path, found in c.behind.items():
            lines.append(f"  - {_title(path)} (last changed {self.memory['docs'][path]['at'][:10]}): "
                         + "; ".join(found.why))
            if len(found.lacks) > NAMES_SHOWN:  # a finding has no room for them
                lines.append(f"    All {len(found.lacks)} to add: {', '.join(found.lacks)}")
        return lines


def _draft(project: Project, checked: Checked, memory: dict) -> Draft | None:
    if not checked.behind or not project.key:
        return None
    docs = memory["docs"]
    signals = [f"{_title(path)}, last changed {docs[path]['at'][:10]}: " + "; ".join(found.why)
               for path, found in checked.behind.items()]
    # Closing the finding goes by this line (_closed): it says what whoever closes it was shown
    signals.append(checked.shown["line"])
    if checked.lagging:
        signals.append("The checkout on this PC is behind GitHub: newer changes are not in this")
    files = ", ".join(checked.behind)
    action = f"Bring {files} up to date in {folder_of(project)}: the next sync reads the change in."
    if any(len(found.lacks) > NAMES_SHOWN for found in checked.behind.values()):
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
        suggested_action=action + " If they are right as they are, mark this finding done: what is "
                         "named here then counts as known.",
        expected_benefit="A session that starts from the documents sees the project as it is")


async def _closed(session, project: Project, memory: dict) -> str | None:
    """What this round's finding compared the documents with, if it was marked done or rejected. In
    the finding's own words: a check may have seen newer code since, and whoever closed it didn't."""
    ref = f"{REF_PREFIX}{FAMILY}{memory.get('round', 0)}"
    row = (await session.execute(
        select(Recommendation.status, Recommendation.supporting_signals)
        .where(Recommendation.project_id == project.id, Recommendation.supporting_signals.any(ref))
        .order_by(Recommendation.created_at.desc(), Recommendation.id).limit(1))).first()
    if row is None or row[0] not in CLOSED:
        return None
    return next((signal for signal in row[1] if signal.startswith(COMPARED)), "")


async def _shown(project: Project, memory: dict, compared: str,
                 now: datetime) -> tuple[str | None, datetime]:
    """The commit in such a line and the time of that code, from the memory or else the checkout."""
    for found in (memory.get("stale") or {}).values():
        if (shown := found.get("shown")) and shown["line"] == compared:
            return shown["commit"], datetime.fromisoformat(shown["at"])
    if (found := re.search(r"\(([0-9a-f]{7,64})\)$", compared)) and project.local_path:
        folder = Path(project.local_path).expanduser()
        shown = await _git(folder, "log", "-1", "--no-show-signature", "--format=%H %cI", found[1], "--")
        if (folder / ".git").exists() and shown and len(parts := shown.split()) == 2:
            return parts[0], datetime.fromisoformat(parts[1])
    if day := re.search(r" as of (\d{4}-\d\d-\d\d)", compared):
        return None, datetime.fromisoformat(day[1]).replace(tzinfo=zone())
    return None, now - GRACE


async def check(project_id: uuid.UUID, save: bool = False, now: datetime | None = None) -> Result | None:
    """None if there is no such project."""
    now = now or datetime.now(zone())
    async with AsyncSessionLocal() as session:
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None)))
        if project is None:
            return None
        with session.no_autoflush:  # only looking: nothing here is stored
            store = await Store(session, project).load()
            seen = doc_memory.of(project)
            memory = await doc_memory.remember(session, project, store.data, now)
            closed = await _closed(session, project, memory)
            activity = await session.scalar(
                select(RepoActivity).where(RepoActivity.project_id == project_id))
    # Git may take a while, and what was read needs no connection any more
    shown = None if closed is None else await _shown(project, memory, closed, now)
    if shown:
        memory = doc_memory.reviewed(memory, *shown)
    if activity and activity.repo.lower() != (repo_name(project.github_repo) or "").lower():
        activity = None  # of the repo it had before
    checked = await look(project, store.data, memory, activity, now)
    result = Result(project.key or project.apex_id, checked, memory, project.key,
                    _draft(project, checked, memory))
    if save and (shown or not checked.refused) and not await _save(project_id, result, seen, shown):
        checked.refused = "its finding was closed while this check ran: the next one looks again"
        result.draft = None
    return result


async def _save(project_id: uuid.UUID, result: Result, seen: dict, shown: tuple | None) -> bool:
    """seen: the memory as the check read it. False if a newer check already took in that the finding
    was closed: what this one found is from before that."""
    checked = result.checked
    async with AsyncSessionLocal() as session:
        # Locked as a sync locks it: both write the memory. This is FOR NO KEY UPDATE, which one
        # holder at a time can have, not FOR KEY SHARE
        project = await session.scalar(
            select(Project).where(Project.id == project_id, Project.deleted_at.is_(None))
            .with_for_update(key_share=True))
        if project is None:
            return True
        stored = doc_memory.of(project)
        if stored.get("round", 0) > result.memory.get("round", 0):
            return False
        # A sync may have noted a change meanwhile. That one counts. If none did, what this check
        # read of the documents is the newest there is, also when no sync has seen it yet
        memory = result.memory if stored == seen else stored if "docs" in stored else {
            **result.memory, "stale": {}, "round": 0}
        if shown and memory.get("round", 0) < result.memory["round"]:
            memory = doc_memory.reviewed(memory, *shown)
        before = set(doc_memory.behind(stored, project.stage))
        if not checked.refused:
            memory = {**memory, "stale": {
                path: {"digest": result.memory["docs"][path]["digest"], "why": found.why,
                       "serious": found.serious, "shown": checked.shown}
                for path, found in checked.behind.items()}}
        if checked.commit:
            memory = doc_memory.agreed(memory, result.memory["docs"],
                                       checked.unsure | checked.behind.keys(), checked.commit,
                                       checked.leaving)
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
    return True


async def check_all(save: bool = False, key: str | None = None) -> tuple[list[Result], list[str]]:
    """(what was found, the projects that could not be checked), for the projects that are being
    worked on or live, or for one."""
    async with AsyncSessionLocal() as session:
        ids = await live_projects(session, doc_memory.STAGES)
        if key:
            one = await session.scalar(select(Project.id).where(
                Project.key == key.upper(), Project.deleted_at.is_(None)))
            ids = [project_id for project_id in ids if project_id == one]
        # Not checked, so an open finding of theirs says nothing any more
        resting = [] if key else list(await session.scalars(select(Project.key).where(
            Project.key.is_not(None), Project.deleted_at.is_(None),
            Project.stage.not_in(doc_memory.STAGES))))
    results, failed = [], []
    if save and resting:
        try:
            await _save_findings([], resting)
        except Exception as e:
            logger.exception("The findings of the projects at rest could not be marked quiet")
            failed.append(f"the projects at rest: {type(e).__name__}")
    for project_id in ids:
        try:
            if (result := await check(project_id, save)) is None:
                continue
            results.append(result)
            # One by one: a job that runs out of time keeps what it found until then
            if save and result.key and not result.checked.refused:
                await _save_findings([result.draft] if result.draft else [], [result.key])
        except GitFailed as e:
            logger.warning("The documents of project %s could not be checked: %s", project_id, e)
            failed.append(f"{project_id}: {e}")
        except Exception as e:
            logger.exception("The documents of project %s could not be checked", project_id)
            failed.append(f"{project_id}: {type(e).__name__}")
    return results, failed


async def _save_findings(drafts: list[Draft], covered: list[str]) -> None:
    """An open finding of a covered project that has no draft any more is marked quiet."""
    from src.findings_ingest.store import save as save_findings
    async with AsyncSessionLocal() as session:
        await save_findings(session, drafts, covered=[(key, FAMILY) for key in covered])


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
