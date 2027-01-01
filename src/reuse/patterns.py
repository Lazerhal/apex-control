"""The known cross-project patterns: what most projects end up needing, and how to recognize it in
their code.

This repo is public, so only general things are written here: common libraries, file names and
words, and APEX's own files. What a private project has is found on this PC and stays in the
database (check.py).

A file is a place where a project has the pattern when it has at least ENOUGH points: 2 when its
path has one of `names` in it, 1 for each of `signs` that is in its text. So a file that is named
for it counts, and so does one that is full of it, but not one that only mentions it. `files` are
files that are it by their path alone, whatever is in them.
"""
import hashlib
import re
import uuid
from dataclasses import dataclass

ENOUGH = 2
FOR_ITS_NAME = 2

# The ids of the entries made from patterns: always the same for a pattern, whatever it is renamed to
NAMESPACE = uuid.UUID("5f0c2f0e-6a3b-4d0c-9a53-8f6f0b1f7c21")


def _any(*patterns: str) -> re.Pattern:
    return re.compile("|".join(patterns), re.IGNORECASE)


# "Logging in fails" is about signing in, and "Add logging in production" is about a log: only with one
# of these after it, or nothing, is it the first
_LOG_IN = (r"(?:logging|logged|log) (?:in|out)(?= (?:$|(?:pages?|buttons?|forms?|screens?|links?|fails?|failed"
           r"|does|doesn|is|takes|loops?|breaks?|again|twice|with|to|users?|on|after) ))")


@dataclass(frozen=True)
class Pattern:
    slug: str         # keep it: the registry entry hangs on it
    name: str
    type: str         # one of REUSE_TYPES (src/api/schemas.py)
    description: str
    tags: tuple[str, ...]
    source: tuple[str, str] | None = None   # (project key, path): a version that is known to be good
    names: str | None = None                # words of a path (see words_of), as a pattern
    signs: tuple[re.Pattern, ...] = ()
    files: re.Pattern | None = None         # a whole path, in small letters
    by_folder: bool = False                 # it is a folder of files: name the folder, not each file
    # What the title of a task or a problem that is about it says (see spaced), as a pattern. Rather too
    # little than too much: not a word that is used for other things too, such as "prompt" for a
    # question to a user, "checkout" for a repo's, or "logging in". For suggest.py
    asks: str | None = None

    @property
    def id(self) -> uuid.UUID:
        return uuid.uuid5(NAMESPACE, self.slug)


PATTERNS = (
    Pattern(
        slug="auth", name="Sign-in and sessions", type="code", tags=("auth", "login", "security"),
        # Not a command line's own login, nor signing up for a newsletter
        asks=r"auth|authentication|(?<! gh )(?<! grok )(?<! claude )(?<! docker )(?<! npm )(?<! ssh )logins?"
             r"|sign ?ins?|(?<! newsletter )(?<! email )(?<! list )sign ?ups?|o ?auth|password resets?|jwt"
             r"|(?:session|login) cookies?|(?:two|2) factor|2 ?fa|(?:signing|signed) (?:in|out)"
             rf"|{_LOG_IN}",
        description="Signing in, tokens or cookies that keep someone signed in, and the check that "
                    "guards a page or an API route. APEX's version signs JWTs, takes them from a "
                    "header or a cookie, and also lets its own bot in with a key.",
        source=("APX", "src/auth.py"),
        names="auth|log ?in|sign ?in|o ?auth",
        signs=(_any(r"\bjwt\.(?:sign|verify|encode|decode)\b", r"\bjsonwebtoken\b", r"\bjose\b"),
               _any(r"\bbcrypt", r"\bargon2", r"\bscrypt\b"),
               _any(r"\bsupabase\.auth\b", r"\bnext-auth\b", r"@clerk/", r"\bauth0\b", r"\bpassport\b"),
               _any(r"\bhttponly\b", r"\bset[-_]cookie\b", r"\bres\.cookie\("))),
    Pattern(
        slug="billing", name="Billing and subscriptions", type="code",
        tags=("billing", "payments", "subscriptions"),
        asks=r"billing"
             r"|(?<=^ )checkouts?(?! (?:of|the|a|steps?|actions?|jobs?|branch(?:es)?|folders?|director(?:y|ies)"
             r"|paths?|code|main) )"
             r"|check ?out (?:pages?|flows?|forms?|buttons?|sessions?|screens?|links?|totals?)"
             r"|(?:stripe|pay ?pal|cart|guest|shop|order|payment|mobile) check ?outs?"
             r"|(?<! newsletter )(?<! email )(?<! event )(?<! push )(?<! activity )subscriptions?"
             r"|pay ?walls?|payments?|stripe|pay ?pal|refunds?",
        description="Taking payment: checkout, plans, the webhook that says someone paid, and the "
                    "limits of a free plan. The parts worth sharing are checking the webhook's "
                    "signature, handling the same event twice, and one place that says what a plan "
                    "allows.",
        names="billing|check ?out|subscriptions?|pay ?wall|payments?|pay ?pal",
        signs=(_any(r"\bcheckout\.sessions?\b", r"\bbilling_?portal\b", r"\bpaypal\b"),
               _any(r"\bconstruct_?event\b", r"\bstripe-signature\b"),
               _any(r"\bsubscriptions?\.(?:create|update|cancel|retrieve|deleted)\b"),
               _any(r"\b(?:stripe_)?price_?id\b", r"\bfree_?(?:tier|limit|plan)\b"))),
    Pattern(
        slug="analytics", name="Analytics and error tracking", type="code",
        tags=("analytics", "monitoring", "metrics"),
        asks=r"analytics|ga4|plausible (?:script|goals?|events?|stats|site)|(?:in|to|from|with) plausible"
             r"|post ?hog|sentry|search console|(?:error|event|visitor) tracking|error monitoring",
        description="Sending or reading visits, events and errors: Google Analytics, Plausible, "
                    "PostHog, Sentry. APEX's version reads Sentry, Plausible and PostHog and turns "
                    "what stands out into findings; src/service_ingest reads Google Analytics and "
                    "Search Console.",
        source=("APX", "src/findings_ingest"),
        names="analytics|ga4|gtag|plausible|post ?hog|sentry|search console",
        signs=(_any(r"\bgtag\(", r"googletagmanager\.com", r"\banalyticsdata\b"),
               _any(r"\bposthog\b"),
               _any(r"\bplausible\b"),
               _any(r"@sentry/", r"\bsentry_sdk\b", r"\bsentry\.init\b"))),
    Pattern(
        slug="telegram", name="Telegram bot handlers", type="code", tags=("telegram", "bot"),
        asks=r"telegram",
        description="A Telegram bot's commands and messages: only the owner may use it, long answers "
                    "are split, and a command that changes something asks first. APEX's version is "
                    "Austin.",
        source=("APX", "src/telegram_bot"),
        names="telegram",
        signs=(_any(r"\btelegram\.ext\b", r"\bpython-telegram-bot\b", r"\btelegraf\b", r"\bgrammy\b"),
               _any(r"api\.telegram\.org"),
               _any(r"\bCommandHandler\b", r"\bsetWebhook\b", r"\bset_webhook\b"),
               _any(r"\bsend_?message\("))),
    Pattern(
        slug="markdown", name="Markdown readers and validators", type="code",
        tags=("markdown", "docs", "validation"),
        asks=r"markdown|front ?matter|mdx",
        description="Reading structured markdown, checking that nothing required is missing, and "
                    "writing it back without losing anything. APEX's version is Scribe: a schema, a "
                    "parser and writer, a validator and a score.",
        source=("APX", "src/scribe"),
        names="markdown|front ?matter|mdx",
        signs=(_any(r"\bfront_?-?matter\b", r"\bgray-matter\b"),
               _any(r"\bremark(?:-[a-z]+)?\b", r"\bmarkdown-it\b", r"\bmarked\b", r"\bmistune\b",
                    r"\breact-markdown\b"),
               _any(r"\byaml\.safe_load\b", r"\brequired_?sections?\b"))),
    Pattern(
        slug="prompts", name="Prompts for AI models", type="prompt", tags=("ai", "prompts", "llm"),
        asks=r"(?:system|ai|llm|model) prompts?|prompt (?:injections?|templates?)|llm (?:calls?|answers?)",
        description="Prompts with a fixed frame around text that isn't trusted, the answer asked for "
                    "in a form that code can check, and what happens when it isn't. APEX's review "
                    "prompts fence the text with a random marker; src/llm.py sends each job to a "
                    "model and falls back to another.",
        source=("APX", "src/grok_review.py"),
        names="prompts?",
        # Kept as text of their own, which is not read
        files=_any(r"(?:^|/)prompts?/(?:.+/)?[^/]+\.(?:md|mdx|txt|j2|jinja2?)$",
                   r"(?:^|[/._-])prompts?\.(?:md|mdx|txt|j2|jinja2?)$", r"\.prompt(?:y|\.ya?ml)?$"),
        signs=(_any(r"\brole[\"']?\s?[:=]\s?[\"']system[\"']", r"\bsystem_?prompt\b"),
               _any(r"\byou are (?:an? |the |reviewing |[a-z]+, an? )"),
               _any(r"prompt\s?=\s?f?[\"'`]"),
               _any(r"\bmessages\.create\b", r"\bchat[./]completions\b", r"\bgenerate_?content\b"),
               _any(r"\bmax_(?:output_)?tokens\b"))),
    Pattern(
        slug="deploy", name="Deploy and service setup", type="config",
        tags=("deploy", "docker", "hosting"),
        asks=r"(?<! after )(?<! after the )(?:deploys?|deployments?)|docker|dockerfiles?|systemd",
        description="How a project is put live and kept running: Docker and Compose files, the "
                    "host's settings, systemd units and deploy scripts. APEX's version keeps each "
                    "service in its own folder with pinned images, closed networks and a README.",
        source=("APX", "infra"),
        files=_any(r"(?:^|/)(?:[\w-]+\.)?dockerfile(?:\.[\w-]+)?$", r"(?:^|/)(?:docker-)?compose(?:[.-][\w.-]+)?\.ya?ml$",
                   r"(?:^|/)(?:procfile|render\.yaml|railway\.(?:json|toml)|vercel\.json|netlify\.toml"
                   r"|fly\.toml|nixpacks\.toml)$",
                   r"\.(?:service|timer)$", r"(?:^|/)deploy(?:[_.-][\w.-]+)?\.(?:sh|ps1|ya?ml)$",
                   # Code by that name is a page or a route as often as a script: only where scripts are
                   r"(?:^|(?:^|/)(?:scripts?|bin|tools|ops|infra|deploy)/)"
                   r"deploy(?:[_.-][\w.-]+)?\.(?:py|[cm]?js|ts)$")),
    Pattern(
        slug="affiliate", name="Affiliate links", type="code", tags=("affiliate", "links", "revenue"),
        asks=r"affiliates?|sponsored links?",
        description="Turning a product link into one that earns: adding the tag in one place, "
                    "marking the link as sponsored, telling readers about it, and counting clicks.",
        names="affiliates?",
        signs=(_any(r"\bamzn\.to\b", r"\bassociate[-_ ]?(?:tag|id)\b", r"[?&]tag="),
               _any(r"\baffiliate_?-?(?:id|tag|link|url|program|disclosure)s?\b"),
               _any(r"\brel=.{0,30}\bsponsored\b", r"\bnofollow sponsored\b"))),
    Pattern(
        slug="components", name="Interface components", type="component",
        tags=("ui", "react", "dashboard"),
        asks=r"(?:ui|interface|shared|react) components?|design system|side ?bar|stat tiles?",
        description="The pieces pages are made of: lists with filters, stat tiles, forms, badges, a "
                    "sidebar, a live feed. APEX's version keeps what a page works out apart from how "
                    "it looks (src/dashboard/lib), so that part has tests.",
        source=("APX", "src/dashboard"),
        files=_any(r"(?:^|/)components?/(?:.+/)?[^/]+\.(?:tsx|jsx|vue|svelte)$"), by_folder=True),
    Pattern(
        slug="logging", name="Logging that keeps secrets out", type="code",
        tags=("logging", "security"),
        asks=rf"(?!{_LOG_IN})logging|logger|log files?|redact(?:s|ed|ing|ion)?"
             r"|(?:secrets?|keys?|tokens?) in (?:the )?logs?",
        description="One place that sets up the log, and a filter that takes keys and tokens out of "
                    "every line. APEX's version does so for every logger, tracebacks included.",
        source=("APX", "src/log_safety.py"),
        names="log|logs|logger|logging",
        signs=(_any(r"\blogging\.(?:Filter|basicConfig)\b", r"\bdictConfig\b", r"\bRotatingFileHandler\b"),
               _any(r"\bwinston\b", r"\bpino\b", r"\bstructlog\b", r"\bloguru\b", r"\bmorgan\b"),
               _any(r"\bredact"))),
)
BY_ID = {pattern.id: pattern for pattern in PATTERNS}

# Raise it when the code below, or which files check.look_for goes through, changes
SEARCH = 1
# Another one when what counts as a place changed: then every project is looked through again, also
# those whose code didn't change
RULES = hashlib.sha256(repr([
    (p.slug, p.names, [s.pattern for s in p.signs], p.files and p.files.pattern, p.by_folder)
    for p in PATTERNS] + [ENOUGH, FOR_ITS_NAME, SEARCH]).encode()).hexdigest()[:12]


def spaced(text: str) -> str:
    """The words of a text in small letters, each between spaces. A name with a capital inside is
    two words (PostHog, SignIn), so `names` and `asks` have those with " ?" in it."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    return f" {' '.join(re.findall(r'[a-z0-9]+', text.lower()))} "


def words_of(path: str) -> str:
    """The words of a path without its ending: "src/AuthContext.tsx" is " src auth context "."""
    return spaced(re.sub(r"\.\w+$", "", path))


_NAMES = {p.slug: re.compile(rf" (?:{p.names}) ") for p in PATTERNS if p.names}
_ASKS = {p.slug: re.compile(rf" (?:{p.asks}) ") for p in PATTERNS if p.asks}


def asks_for(pattern: Pattern, text: str) -> bool:
    """Whether the title of a task, a problem or the like is about the pattern."""
    return pattern.slug in _ASKS and _ASKS[pattern.slug].search(spaced(text)) is not None


def points(pattern: Pattern, path: str, text: str) -> int:
    """How much says that this file is a place of the pattern: ENOUGH or more, and it is one."""
    named = _NAMES.get(pattern.slug)
    return ((FOR_ITS_NAME if named and named.search(words_of(path)) else 0)
            + sum(1 for sign in pattern.signs if sign.search(text)))
