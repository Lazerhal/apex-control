"""What a scan keeps, and the plain rules that decide it (src/scout/scans.py runs it).

The models only point at things on a page. Everything kept as a fact is a quote, and it is kept only
if it stands on the page it is said to be from, near the name it is about: so each claim has its page
and the day it was read, and nothing in it is a model's own. What changed since the last scan is found
by comparing what the same pages say, never by asking a model.
"""
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from datetime import date
from hashlib import sha1
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel

from src.findings_ingest.sources import Draft
from src.grok_guard import guard

GROWTH, COMPETITORS = KINDS = ("growth", "competitors")
Kind = Literal["growth", "competitors"]
Promotion = Literal["allowed", "limited", "forbidden", "unknown"]
PLACE_KINDS = ("directory", "community", "newsletter", "other")
SOURCE = "scout"            # the first word of its findings' refs

MOST_PLACES, MOST_RIVALS = 5, 6     # looked at closely
ENOUGH = 3                          # fewer of them than this is a thin result
MOST_OFFERS = 4
MOST_ALSO = 10
MOST_KNOWN = 300                    # names that count as seen before
MOST_MISSES = 3                     # scans in a row that a competitor's site could not be read
QUOTE_CHARS, NAME_CHARS, ABOUT_CHARS = 240, 60, 400
NEAR = 600                          # characters between a name and what is said about it
MOST_PRICES = 20


# ── What is kept ──────────────────────────────────────────────────

class Claim(BaseModel):
    """What a page says, word for word, with the page and the day it was read."""
    quote: str
    url: str
    page: str                           # its title
    read_on: date
    published_on: date | None = None    # when the page is from, where the search engine says so
    whole: bool                         # False: from the search engine's summary of the page


class Place(BaseModel):
    """Somewhere the project's audience is."""
    name: str
    kind: Literal["directory", "community", "newsletter", "other"]
    url: str | None             # its own address. None: only what others say of it was found
    named_by: int               # how many sites name it
    what: Claim
    fit: str | None             # why it fits, in the model's words: a reading, not a fact
    rules: Claim | None         # what it says about promotion
    promotion: Promotion


class RivalPage(BaseModel):
    """A page of a competitor's own that was read whole, and every price on it that day."""
    url: str
    prices: list[str]
    read_on: date
    misses: int = 0             # scans in a row it could not be read since


class Rival(BaseModel):
    name: str
    url: str | None
    named_by: int
    named: Claim                # where it is called an alternative
    what: Claim | None = None
    price: Claim | None = None
    offers: list[Claim] = []
    pages: list[RivalPage] = []
    misses: int = 0             # scans in a row that none of its pages could be read: its claims keep their dates


class Named(BaseModel):
    """A competitor that was named, but not looked at."""
    name: str
    named_by: int = 1
    claim: Claim


class Change(BaseModel):
    """What is different from the last scan, on the same page."""
    rival: str
    kind: Literal["new", "price", "offer"]
    text: str
    url: str
    before: str | None = None   # what it was, and since (the day that was read)
    now: str | None = None
    since: date


class Scan(BaseModel):
    kind: Kind
    project: str                # its key
    name: str
    on: date
    result: Literal["good", "thin", "nothing"]
    notes: list[str]            # what is thin or missing, in words
    about: str                  # all that was said about the project outside this PC
    searches: list[str]         # as they were sent
    pages_read: int
    places: list[Place] = []
    rivals: list[Rival] = []
    also_named: list[Named] = []
    changes: list[Change] = []
    known: list[str] = []       # every competitor named in this scan or an earlier one (same_as)
    compared_with: date | None = None   # the day of the scan that changes counts from
    private: bool               # only the models on this PC read for it
    models: list[str]


# ── What may be said about a project ──────────────────────────────

SENTENCE = re.compile(r"(?<=[.!?])\s+|[\r\n]+")
# A sentence with a number, or about what isn't there yet or how it is built, stays on this PC
NOT_PUBLIC = re.compile(
    r"\d|[$€£%]|\b(?:revenue|income|profits?|losses|costs?|budget|mrr|arr|traffic|subscribers|conversions?|"
    r"internal(?:ly)?|private|confidential|secrets?|unannounced|unreleased|stealth|roadmap|plans? to|planned|"
    r"going to|will|soon|upcoming|later|eventually|not yet|todo|goals?|targets?|kpis?|acquisition|investors?|"
    r"repo(?:sitory)?|github|codebase|source code|api keys?|database|backend|postgres\w*|supabase|railway|"
    r"vercel|hosted on|built (?:with|on|in)|deployed)\b", re.IGNORECASE)


def public_about(name: str, description: str | None) -> tuple[str, list[str]]:
    """What is said about the project outside this PC, and the sentences that are left out of it. Only
    its name and short description are ever looked at."""
    kept, left_out = [], []
    for sentence in SENTENCE.split(" ".join((description or "").split(" ")).strip()):
        sentence = " ".join(sentence.split())
        if not sentence:
            continue
        if NOT_PUBLIC.search(sentence) or guard(sentence) != sentence \
                or len(" ".join([*kept, sentence])) > ABOUT_CHARS:
            left_out.append(sentence)
        else:
            kept.append(sentence)
    return (f"{' '.join(name.split())}: {' '.join(kept)}" if kept else ""), left_out


SEARCH_WORDS = re.compile(r"[a-z][a-z'&/ -]{2,49}", re.IGNORECASE)


def search_words(value) -> str | None:
    """A few plain words of the model's for a search, or None if they are anything else."""
    words = " ".join(value.split()).strip(" .\"'") if isinstance(value, str) else ""
    return words if SEARCH_WORDS.fullmatch(words) and len(words.split()) <= 6 else None


def names_it(words: str, name: str, key: str) -> bool:
    """Whether search words give a project away: its name, however it is spaced, or its key."""
    squashed = re.sub(r"[^a-z0-9]", "", words.lower())
    return same_as(name) in squashed or key.lower() in re.findall(r"[a-z0-9]+", words.lower())


# ── What a page says ──────────────────────────────────────────────

_SAME = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "‑": "-", "\u00a0": " "})
LINK = re.compile(r"https?:|\bwww\.|\S@\S+\.\w", re.IGNORECASE)
# 1,299.00 and 9.99, and as much of Europe writes them, 1.299,00 and 9,99
_AMOUNT = r"(?:\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d{1,6}(?:[.,]\d{1,2})?)(?!\d)"
PRICE = re.compile(
    rf"(?:(?:US|CA|AU)?[$€£]\s?(?:{_AMOUNT})|(?<![\w.,])(?:{_AMOUNT})\s?(?:€|£|(?:USD|EUR|GBP)\b))"
    r"(?:\s?(?:/|per\b|a\b)\s?(?:mo(?:nth)?|yr|year|user|seat|member|week|day)\b)?", re.IGNORECASE)
FREE = re.compile(r"\bfree\b", re.IGNORECASE)
FORBIDS = re.compile(
    r"\b(?:no|not|never|don't|do not|without|zero)\b[^.!?]{0,60}\b(?:promot\w*|advertis\w*|ads?|solicit\w*|"
    r"market(?:ing)?|self[- ]?promo\w*)|\b(?:prohibited|forbidden|banned|not (?:be )?(?:allowed|permitted)|"
    r"will be (?:removed|deleted))\b", re.IGNORECASE)
# Said of a rule that forbids, but for something
BUT_FOR = re.compile(r"\b(?:outside|except|unless|only|without (?:\w+ ){0,2}(?:permission|approval|asking)|other than)\b",
                     re.IGNORECASE)
RULES_WORDS = re.compile(
    r"promot|advertis|sponsor|submit|submission|list your|add your|rules|guidelines|spam|solicit", re.IGNORECASE)


def flat(text: str) -> str:
    return " ".join(text.split())


def _fold(text: str) -> str:
    """For comparing: as long as the text, so that a place in one is the same place in the other."""
    return "".join(low if len(low := char.lower()) == 1 else char for char in text.translate(_SAME))


def quoted(quote, text: str) -> tuple[str, int] | None:
    """The quote in the page's own words and where it is in flat(text), or None if it isn't there.
    Words that were cut at an end are made whole."""
    wanted = _fold(flat(quote)).strip(" \"'.,;:-") if isinstance(quote, str) else ""
    page = flat(text)
    if PRICE.fullmatch(wanted):     # a price alone, and not the start of a larger one
        found = re.search(re.escape(wanted) + r"(?![.,]?\d)", _fold(page))
        at = found.start() if found else -1
    elif len(wanted) < 4 or (" " not in wanted and not PRICE.search(wanted)) or LINK.search(wanted):
        return None
    else:
        at = _fold(page).find(wanted)
    if at < 0:
        return None
    end = at + len(wanted)
    while at > 0 and page[at - 1].isalnum() and page[at].isalnum():
        at -= 1
    while end < len(page) and page[end].isalnum() and page[end - 1].isalnum():
        end += 1
    said = page[at:end]
    if len(said) > QUOTE_CHARS:
        said = said[:QUOTE_CHARS - 1].rsplit(" ", 1)[0] + "…"
    return (said, at) if guard(said) == said else None


def stands(claim: Claim, text: str) -> bool:
    return quoted(claim.quote.removesuffix("…"), text) is not None


def near(name: str, at: int, text: str) -> bool:
    """Whether the name stands close to that place in the page."""
    page, wanted = _fold(flat(text)), _fold(flat(name))
    return wanted in page[max(0, at - NEAR):at + QUOTE_CHARS + NEAR]


def prices(text: str) -> list[str]:
    """Every price on a page, each once, in order."""
    found = (flat(m[0]).replace(" /", "/").replace("/ ", "/") for m in PRICE.finditer(flat(text)))
    return list(dict.fromkeys(found))[:MOST_PRICES]


def excerpt(text: str, limit: int, about: re.Pattern | None = None) -> str:
    """The start of a page, and what is around the words looked for further on."""
    if len(text) <= limit:
        return text
    if about is None:
        return text[:limit]
    start = limit // 3
    parts, used, last = [text[:start]], start, start
    for found in about.finditer(text, start):
        if found.start() < last:
            continue
        begin, end = max(last, found.start() - 200), min(len(text), found.end() + 400)
        end = min(end, begin + limit - used)
        if end <= begin:
            break
        parts.append(text[begin:end])
        used, last = used + end - begin, end
    return "\n[...]\n".join(parts)


# ── Names ─────────────────────────────────────────────────────────

# Endings where each customer has a name of its own in front
HOSTED = ("substack.com", "beehiiv.com", "ghost.io", "github.io", "wordpress.com", "blogspot.com", "tumblr.com",
          "discourse.group", "webflow.io", "wixsite.com", "myshopify.com", "vercel.app", "netlify.app")
SECOND = ("co", "com", "net", "org", "ac", "edu", "gov")     # as in example.co.uk
# Hosts where many places live, each under a path of its own
SHARED = ("reddit.com", "facebook.com", "discord.com", "discord.gg", "linkedin.com", "groups.google.com", "github.com",
          "medium.com", "apps.apple.com", "play.google.com", "chromewebstore.google.com", "producthunt.com",
          "x.com", "twitter.com", "youtube.com", "instagram.com", "g2.com", "capterra.com")
COMMON = frozenset("the a an and of for forum forums newsletter directory community group online app software tool "
                   "official weekly daily io com net org co inc llc".split())


def slug(name: str) -> str:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", plain)
    return "-".join(words)[:50] or sha1(name.encode()).hexdigest()[:12]


def same_as(name: str) -> str:
    """What two ways to write one name have in common: DIY Cut List, DIYCutlist and diycutlist.com."""
    words = slug(name).split("-")
    return "".join(w for w in words if w not in COMMON) or "".join(words)


def name_on(name, text: str) -> str | None:
    """The name, tidied, if it is one and the page has it."""
    name = flat(name).strip(" \"'.,;:-") if isinstance(name, str) else ""
    if not 2 <= len(name) <= NAME_CHARS or LINK.search(name) or not re.search(r"[^\W\d_]", name) \
            or guard(name) != name:
        return None
    return name if re.search(rf"(?<!\w){re.escape(_fold(name))}(?!\w)", _fold(flat(text))) else None


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def on_its_site(name: str, url: str) -> bool:
    """Whether the address is the named place's own, by its name: lawnstarter.com is LawnStarter's, and
    reddit.com/r/lawncare is r/lawncare's."""
    letters, where = same_as(name), host(url)
    shared = next((h for h in SHARED if where == h or where.endswith(f".{h}")), None)
    if shared and same_as(shared.split(".")[-2]) != letters:
        pieces = [re.sub(r"[^a-z0-9]", "", piece) for piece in urlsplit(url).path.lower().split("/")]
        if name.lower().startswith("r/"):
            return "r" in pieces[:-1] and slug(name[2:]).replace("-", "") in pieces
        return len(letters) >= 4 and letters in pieces
    labels = where.split(".")
    # The one name someone registered: of app.example.com and example.co.uk it is example. What stands in
    # front of it is his to choose, so example.reviews.com is the reviews' page on Example, not Example's
    ending = 2 if any(where.endswith(f".{h}") for h in HOSTED) \
        or len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in SECOND else 1
    label = re.sub(r"[^a-z0-9]", "", labels[-ending - 1]) if len(labels) > ending else ""
    return label in (letters, slug(name).replace("-", "")) or (len(letters) >= 5 and label.startswith(letters))


def its_address(name: str, urls: Iterable[str]) -> str | None:
    """Of its own pages, the one nearest to its front page."""
    own = [url for url in urls if on_its_site(name, url)]
    return min(own, key=lambda url: (len(urlsplit(url).path.rstrip("/")) + 200 * bool(urlsplit(url).query),
                                     len(url)), default=None)


def promotion_of(said, rules: Claim | None) -> Promotion:
    """What the model made of a place's rules, held against the words it quotes: words that forbid it win,
    so that no one is sent where he isn't wanted."""
    if rules is None:
        return "unknown"
    if FORBIDS.search(rules.quote) and said != "forbidden":
        return "limited" if BUT_FOR.search(rules.quote) else "forbidden"
    return said if said in ("allowed", "limited", "forbidden") else "unknown"


# ── What changed ──────────────────────────────────────────────────

def _listed(amounts: list[str]) -> str:
    return ", ".join(amounts[:8]) + (f" and {len(amounts) - 8} more" if len(amounts) > 8 else "") \
        if amounts else "no price"


def changed(old: Rival, new: Rival, texts: dict[str, str]) -> list[Change]:
    """What the same pages of a competitor say otherwise than in the last scan. texts: its pages that were
    read whole now. A page that wasn't read both times says nothing about a change."""
    found, now = [], {page.url: page.prices for page in new.pages if page.url in texts}
    for page in old.pages:
        if page.url in now and set(page.prices) != set(now[page.url]):
            found.append(Change(
                rival=new.name, kind="price", url=page.url, since=page.read_on,
                text=f"The prices on its page were {_listed(page.prices)} and are now {_listed(now[page.url])}.",
                before=_listed(page.prices), now=_listed(now[page.url])))
    for claim in [c for c in (old.what, *old.offers) if c is not None]:
        if claim.whole and claim.url in texts and not stands(claim, texts[claim.url]):
            found.append(Change(rival=new.name, kind="offer", url=claim.url, since=claim.read_on,
                                text=f'Its page no longer says "{claim.quote}"', before=claim.quote))
    return found[:4]


def newcomers(before: Scan, named: list[Named]) -> list[Change]:
    """Of all that is named now, looked at or not, what no scan had found."""
    known = {*before.known, *(same_as(r.name) for r in (*before.rivals, *before.also_named))}
    return [Change(rival=n.name, kind="new", url=n.claim.url, since=before.on,
                   text=f"Not seen before: {n.named_by} site{'s' if n.named_by != 1 else ''} "
                        f"name{'s' if n.named_by == 1 else ''} it now.", now=n.claim.quote)
            for n in named if n.named_by and same_as(n.name) not in known][:MOST_RIVALS]


# ── How good the result is ────────────────────────────────────────

def names(items: list[str], most: int = 4) -> str:
    shown = items[:most]
    rest = f" and {len(items) - most} more" if len(items) > most else ""
    return (", ".join(shown) + rest) if rest or len(shown) < 2 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def judged(kind: Kind, places: list[Place], rivals: list[Rival], tried: int, whole: int, forbidden: int,
           failed: int, stopped: bool) -> tuple[str, list[str]]:
    """good, thin or nothing, and in words what is thin. tried: pages it wanted to read. failed: searches
    or looks that gave nothing because something broke."""
    notes = []
    count = len(places) if kind == GROWTH else sum(r.misses == 0 and bool(r.what or r.price or r.offers)
                                                   for r in rivals)
    thing = "place" if kind == GROWTH else "competitor"
    if count < ENOUGH:
        notes.append(f"Only {count} {thing}{'' if count == 1 else 's'} found with something on a page to go by."
                     if count else f"No {thing} found with something on a page to go by.")
    unread = tried - whole
    if unread * 2 > tried:
        why = f", {forbidden} because the site's robots.txt says so" if forbidden else ""
        notes.append(f"{unread} of {tried} pages could not be read{why}.")
    thin = bool(notes) or stopped or failed > 1
    if failed:
        notes.append(f"{failed} of its searches or readings failed.")
    if stopped:
        notes.append("It ran out of time and stopped early.")
    if kind == GROWTH:
        if unknown := [p.name for p in places if p.promotion == "unknown"]:
            notes.append(f"No clear rules on promotion found for {names(unknown)}: read them there first.")
    else:
        if unknown := [r.name for r in rivals if r.misses == 0 and r.price is None]:
            notes.append(f"No price found for {names(unknown)}.")
        if missed := [r.name for r in rivals if r.misses]:
            notes.append(f"The site of {names(missed)} could not be read this time: what is shown is from "
                         "the last scan that could.")
    return ("nothing" if not (places or rivals) else "thin" if thin else "good"), notes


# ── Findings ──────────────────────────────────────────────────────

MOST_NEW = 2        # new findings of one scan
MOST_WAITING = 4    # of Scout's that wait for an answer, for all projects
MOST_EACH = 2       # and for one project


def day(at: date) -> str:
    return f"{at:%b} {at.day}, {at.year}"


def proof(claim: Claim) -> str:
    how = "read" if claim.whole else "as the search engine shows it,"
    return f'"{claim.quote}" ({claim.url}, {how} {day(claim.read_on)})'


def drafts(scan: Scan) -> list[Draft]:
    """What of a scan is worth a finding, the best first. Each is a suggestion (L1): Scout lists, posts and
    asks nothing."""
    common = {"source": SOURCE, "project_key": scan.project, "severity": "low", "estimated_effort": "small"}
    if scan.kind == GROWTH:
        fits = [p for p in scan.places if p.url and p.promotion in ("allowed", "limited")]
        fits.sort(key=lambda p: (p.promotion != "allowed", -p.named_by))
        return [Draft(
            **common, ref=f"{SOURCE} growth {slug(p.name)}", type="traffic-opportunity",
            title=f"{p.name} may be a place for {scan.name}"[:200],
            rationale=" ".join(filter(None, [
                f"A {p.kind if p.kind != 'other' else 'place'} its audience uses.",
                p.fit and f"{p.fit} (Scout's reading.)",
                "Scout reads its words on promotion as allowing it." if p.promotion == "allowed"
                else "Scout reads limits in its words on promotion."])),
            signals=[proof(p.what), f"On promotion: {proof(p.rules)}"],
            suggested_action=f"Open {p.url}, read its rules, and decide whether to list or mention "
                             f"{scan.name} there yourself. Scout contacts nobody.",
            expected_benefit="People it is made for may find it") for p in fits]
    found = []
    dearer = defaultdict(list)
    for c in scan.changes:
        if c.kind == "price":
            dearer[c.rival].append(c)
    for name, changes in dearer.items():    # one for each competitor, however many of its pages changed
        family = f"{SOURCE} price {slug(name)} "
        now = " ".join(f"{c.url} {c.now}" for c in changes)
        found.append(Draft(
            **common, family=family, ref=family + sha1(now.encode()).hexdigest()[:12],
            type="monetisation", title=f"{name} changed the prices on its page"[:200],
            rationale=f"{' '.join(c.text for c in changes)} {name} is a competitor of {scan.name}.",
            signals=[line for c in changes for line in (
                f"Before: {c.before} ({c.url}, read {day(c.since)})",
                f"Now: {c.now} ({c.url}, read {day(scan.on)})")],
            suggested_action=f"Look at {changes[0].url} and see whether it changes anything for {scan.name}.",
            expected_benefit="A price set with the market in view"))
    rivals = {r.name: r for r in scan.rivals}
    for c in scan.changes:
        if c.kind != "new":
            continue
        rival = rivals.get(c.rival)
        named_by, claims, url = (rival.named_by, (rival.named, rival.what, rival.price), rival.url) if rival else \
            next(((n.named_by, (n.claim,), None) for n in scan.also_named if n.name == c.rival), (0, (), None))
        if named_by > 1:
            found.append(Draft(
                **common, ref=f"{SOURCE} rival {slug(c.rival)}", type="monetisation",
                title=f"{c.rival} is a competitor Scout had not seen before"[:200],
                rationale=f"{named_by} sites name it beside products like {scan.name}, and no scan up to "
                          f"{day(c.since)} had found it.",
                signals=[proof(claim) for claim in claims if claim],
                suggested_action=f"Look at {url or c.url} and see what it does that {scan.name} doesn't.",
                expected_benefit="No surprise from a competitor"))
    return found
