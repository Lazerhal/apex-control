"""What a site's robots.txt lets Scout read (RFC 9309).

Python's own robotparser takes the first rule that fits and knows no wildcards, so it reads many
of today's files wrong (Disallow: /*?print=). Here the longest rule that fits decides, Allow wins
a tie, and * and $ mean what they do to the search engines.
"""
import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

AGENT = "apex-scout"    # as in web.HEADERS, without its version
MAX_CHARS = 512 * 1024   # as much as RFC 9309 asks a reader to take
MAX_RULES = 2_000
MAX_LINE = 2_000


def _normal(path: str) -> str:
    """One way to write a path: plain characters as they are (%70 is p), all others as %XX in capitals.
    Those with a meaning of their own stay as the site wrote them: %2F is no slash."""
    def one(found: re.Match) -> str:
        char = unquote(found[0], "latin-1")
        return char if char.isascii() and (char.isalnum() or char in "-._~") else found[0].upper()
    return re.sub(r"%[0-9a-fA-F]{2}", one, quote(path, safe="/%?&=#:;,+@!$'()*~[]-._"))


def _fits(rule: str, path: str) -> bool:
    """Whether the rule is the start of the path. * is any text, and $ at the end the path's end.
    The pieces are looked for one after the other, never by a pattern, so no file can make it slow."""
    ends = rule.endswith("$")
    first, *rest = (rule[:-1] if ends else rule).split("*")
    if not path.startswith(first):
        return False
    at = len(first)
    if not rest:
        return not ends or at == len(path)
    for piece in rest[:-1]:
        found = path.find(piece, at)
        if found < 0:
            return False
        at = found + len(piece)
    last = rest[-1]
    if ends:
        return len(path) - len(last) >= at and path.endswith(last)
    return path.find(last, at) >= 0


@dataclass(frozen=True)
class Rules:
    """rules: (allow, path) pairs for Scout. delay: the seconds the site asks for between reads."""
    rules: tuple[tuple[bool, str], ...] = ()
    delay: float = 0

    def allow(self, url: str) -> bool:
        parts = urlsplit(url)
        path = _normal((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        if path == "/robots.txt":
            return True
        best, allowed = -1, True
        for allow, rule in self.rules:
            if len(rule) >= best and _fits(rule, path):
                allowed = allow or (allowed and len(rule) == best)
                best = len(rule)
        return allowed


NOTHING = Rules(((False, "/"),))    # not to be read at all
ANYTHING = Rules()


def parse(text: str, agent: str = AGENT) -> Rules:
    """The rules for this agent: those of every group that names it, else those for everyone. Groups for
    others are passed over, so a file that names many costs nothing."""
    groups: dict[str, list[tuple[bool, str]]] = {"*": [], agent: []}
    delays = dict.fromkeys(groups, 0.0)
    named = False           # a group for this agent alone
    current: set[str] = set()
    open_names = False      # user-agent lines that follow each other share one group
    count = 0
    for line in text[:MAX_CHARS].lstrip("\ufeff").splitlines():
        field, colon, value = line[:MAX_LINE].split("#", 1)[0].partition(":")
        field, value = field.strip().lower(), value.strip()
        if not colon:
            continue
        if field == "user-agent":
            # "APEX-Scout/1.0" in a file means the same as its name alone
            name = value.split("/", 1)[0].strip().lower()
            if not open_names:
                current = set()
            open_names = True
            if name in groups:
                current.add(name)
                named = named or name == agent
        elif field in ("allow", "disallow"):
            open_names = False
            if value and current:       # an empty rule says nothing
                count += 1
                if count > MAX_RULES:
                    return NOTHING      # more than is read here: what the rest says isn't known
                for name in current:
                    groups[name].append((field == "allow", _normal(value)))
        elif field == "crawl-delay":
            open_names = False
            if re.fullmatch(r"\d{1,6}(?:\.\d{1,3})?", value):
                for name in current:
                    delays[name] = max(delays[name], float(value))
    mine = agent if named else "*"
    return Rules(tuple(groups[mine]), delays[mine])
