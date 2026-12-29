"""What the service ingestors read, from the settings: KEY=value pairs, comma separated.

Kept apart from the readers (and from src.config, which uses check_pairs to check them) so the
settings can be loaded without them. The error messages name the setting and the project key,
never a token.
"""
import re

from src.forge_rules import PROJECT_KEY_PATTERN

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
# A Railway project token. Older ones are UUIDs (36 characters); the ones Railway makes now are
# longer (50). Either way: 32 to 200 visible ASCII characters, with no space, quote, backtick,
# backslash or comma (a comma would split the pairs), so it can only ever be one header value.
# No $ either: the .env loader expands ${NAME}, so a token holding one would reach Railway changed
_RAILWAY_TOKEN = r"[A-Za-z0-9!#%&()*+./:;<=>?@\[\]^_{|}~-]{32,200}"
# A Search Console property: a domain property, or a URL-prefix one (http(s), a host, a path)
_SITE = (r"sc-domain:(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
         r"|https?://[A-Za-z0-9.-]{1,253}(?::\d{1,5})?/[A-Za-z0-9._~/-]{0,200}")

# Per setting: what one value is, how Hunter reads it in a message, and whether the same key may
# come more than once (one project with two Render services)
FORMATS = {
    "railway_services": (rf"{_UUID}/{_UUID}/{_UUID}", "projectId/environmentId/serviceId", True),
    "railway_tokens": (_RAILWAY_TOKEN, "a Railway project token: 32 to 200 characters with "
                       "no spaces, quotes, backslashes, commas or $", False),
    "render_services": (r"srv-[a-z0-9]{10,40}", "a Render service id (srv-...)", True),
    "supabase_projects": (r"[a-z]{20}", "a Supabase project ref (20 letters)", True),
    "search_console_sites": (_SITE, "sc-domain:example.com or https://example.com/", True),
    "ga4_properties": (r"[0-9]{5,15}", "a GA4 property ID: the number in GA4's Admin, Property "
                       "details (not the G-... measurement ID)", True),
    "anthropic_cost_targets": (r"(?:apikey|wrkspc)_[A-Za-z0-9]{10,80}",
                               "an API key ID (apikey_...) or a workspace ID (wrkspc_...) from "
                               "the Claude Console, never the key itself", True),
}
SECRET = {"railway_tokens"}


def same_key(field: str, item: str) -> str:
    """What makes two values the same target. Ids and domain properties ignore case; a URL-prefix
    property ignores it only in its scheme and host, since Search Console tells /Shop/ from
    /shop/."""
    if field == "search_console_sites" and "://" in item:
        scheme, _, rest = item.partition("://")
        host, slash, path = rest.partition("/")
        return f"{scheme.lower()}://{host.lower()}{slash}{path}"
    return item.lower()


def pairs(value: str | None) -> list[tuple[str, str]]:
    """(key, value) of every pair, as written, in order. Splits at the first "="."""
    found = []
    for pair in (value or "").split(","):
        if pair.strip():
            key, _, item = pair.partition("=")
            found.append((key.strip(), item.strip()))
    return found


def check_pairs(field: str, value: str) -> str:
    """The setting as given (stripped), or ValueError saying what is wrong with it."""
    value = (value or "").strip()
    pattern, shape, repeat = FORMATS[field]
    name = field.upper()
    keys, items = set(), {}
    for pair in filter(None, (p.strip() for p in value.split(","))):
        key, sep, item = (part.strip() for part in pair.partition("="))
        if not sep or not re.fullmatch(PROJECT_KEY_PATTERN, key):
            raise ValueError(f"{name} must be KEY=value pairs, comma separated, with each KEY a "
                             "project key such as GGD")
        # service_reads.target holds 300 characters
        if len(item) > 300 or not re.fullmatch(pattern, item):
            what = "token" if field in SECRET else "value"
            raise ValueError(f"{name}: {key}'s {what} must be {shape}")
        if key in keys and not repeat:
            raise ValueError(f"{name} has {key} twice")
        # The same service under two projects would show twice and count twice
        same = same_key(field, item)
        if same in items and field not in SECRET:  # one token may serve two keys' services
            if items[same] == key:
                raise ValueError(f"{name} has {key}'s {item} twice")
            raise ValueError(f"{name}: {key} has the same value as {items[same]} ({item}); "
                             "each belongs to one project")
        keys.add(key)
        items[same] = key
    return value
