"""What never goes to Grok: files that may hold secrets, and anything shaped like a key or token.

Grok now reviews private repos too (Hunter, Dec 24, 2026), so every text it gets passes through
here first, whichever repo it comes from: the diff, the whole changed files, the code the check
step shows it, and what the learning step sends (src/grok_lessons.py).

- secret_path(): a file such as .env, a private key or a credentials file. Its part of the diff is
  left out, it is never sent whole, and the check step never shows it.
- guard(): a text with anything that looks like a key or token replaced by [redacted]. A private
  key block makes the whole file count as unsafe (unsafe()): it is left out, not redacted.

Only known shapes are caught. That is a second line of defence: secrets belong in .env and
Bitwarden, never in a repo.
"""
import re

from src.log_safety import redact_tokens

REDACTED = "[redacted]"

# Examples and templates hold placeholders, not secrets: they go, with any value still redacted
_EXAMPLE = r"(?:\.(?:example|sample|template|dist|defaults?))"
SECRET_PATH = re.compile(
    r"(?:^|/)(?:"
    rf"\.env(?!{_EXAMPLE}$)(?:\.[^/]*)?"  # .env, .env.local, .env.production (not .env.example)
    rf"|[^/]*\.env(?!{_EXAMPLE}$)"  # prod.env
    r"|[^/]*\.(?:pem|key|p12|pfx|jks|keystore|ppk|asc|gpg|kdbx|tfvars|tfstate(?:\.backup)?)"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)(?:\.pub)?"
    r"|\.(?:npmrc|pypirc|netrc|git-credentials|htpasswd|dockercfg|pgpass|s3cfg)"
    r"|\.docker/config\.json|\.aws/credentials|\.kube/config|\.ssh/[^/]+"
    r"|[^/]*credentials?[^/]*\.(?:json|ya?ml|toml|ini|txt|csv)"
    r"|[^/]*service[-_]?account[^/]*\.json"
    r"|[^/]*client[-_]?secret[^/]*\.json"
    r"|secrets?(?:\.[^/]+)?"  # secrets.json, secret.yaml, secrets (a file)
    r"|\.?secrets?/.*"  # anything in a secrets/ folder
    r")$",
    re.IGNORECASE)

PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")

# Known shapes, each long enough not to catch ordinary code
SECRET_SHAPES = re.compile(
    r"(?<![\w-])(?:"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[\w-]{16,}"
    r"|xox[abposr]-[\w-]{10,}|xapp-[\w-]{10,}"
    r"|xai-[\w-]{16,}|sk-(?:ant-|proj-|live-)?[\w-]{16,}"
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,}"
    r"|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r"|ya29\.[\w-]{20,}"
    r"|npm_[A-Za-z0-9]{30,}|pypi-[\w-]{30,}|hf_[A-Za-z0-9]{30,}"
    r"|SG\.[\w-]{16,}\.[\w-]{16,}"
    r"|sntrys_[\w=+/-]{20,}|sntryu_[0-9a-f]{40,}"
    r"|dop_v1_[0-9a-f]{40,}"
    r")"
    # A URL with a password in it: keep the scheme and the host
    r"|(?<=://)[^\s/@:]+:[^\s/@]+(?=@)"
    r"|https://hooks\.slack\.com/services/[\w/]+"
    r"|https://discord(?:app)?\.com/api/webhooks/[\w/-]+")

# name = "value" for a name that says it is secret, with a value that is not obviously a
# placeholder or read from the environment
SECRET_NAME = (r"[\w.-]*(?:api[_-]?key|apikey|secret|token|passw(?:or)?d|pwd|private[_-]?key"
               r"|access[_-]?key|auth[_-]?key|client[_-]?secret|credentials?|dsn)[\w.-]*")
ASSIGNED = re.compile(
    # quoted, anywhere: password = "..." or "api_key": "..."
    rf"(\b{SECRET_NAME}[\"']?\s*(?::|=|=>|:=)\s*)([\"'`])([^\"'`\s]{{8,}})\2"
    # unquoted, a whole line as in an env file: API_KEY=abc123..., letters and digits only
    rf"|(^[ \t]*(?:export[ \t]+)?{SECRET_NAME}[ \t]*=[ \t]*)"
    r"((?=[A-Za-z0-9_+/=-]*[0-9])(?=[A-Za-z0-9_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{16,})[ \t]*$",
    re.IGNORECASE | re.MULTILINE)
PLACEHOLDER = re.compile(
    r"(?i)^(?:\$\{?|%\(|\{\{|<|process\.env|os\.environ|env\(|getenv|import\.meta)"
    r"|^(?:your|my|example|sample|dummy|fake|test|changeme|change[_-]?me|placeholder|replace|xxx+|\*+|\.\.\.)"
    r"|(?:here|_here|example|placeholder)$")


def secret_path(path: str) -> bool:
    """A file that may hold secrets by its name alone: never sent to Grok in any form."""
    return bool(SECRET_PATH.search(path.strip().strip('"')))


def unsafe(text: str) -> bool:
    """Holds a private key: left out whole, not redacted."""
    return bool(PRIVATE_KEY.search(text))


def _assigned(match: re.Match) -> str:
    if match[1] is not None:
        value = match[3]
        return match[0] if PLACEHOLDER.search(value) else f"{match[1]}{match[2]}{REDACTED}{match[2]}"
    value = match[5]
    return match[0] if PLACEHOLDER.search(value) else f"{match[4]}{REDACTED}"


def guard(text: str) -> str:
    """The text with anything shaped like a key or token replaced by [redacted]."""
    text = redact_tokens(text)
    text = SECRET_SHAPES.sub(REDACTED, text)
    return ASSIGNED.sub(_assigned, text)


def guarded(text: str) -> tuple[str, bool]:
    """guard(text), and whether anything was hidden."""
    safe = guard(text)
    return safe, safe != text
