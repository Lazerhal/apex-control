"""What never goes to Grok: files that may hold secrets, and anything shaped like a key or token.

Grok now reviews private repos too (Hunter, Dec 24, 2026), so every text it gets passes through
here first, whichever repo it comes from: the diff, the whole changed files, the code the check
step shows it, and what the learning step sends (src/grok_lessons.py).

- secret_path(): a file such as .env, a private key or a credentials file. Its part of the diff is
  left out, it is never sent whole, and the check step never shows it.
- guard(): a text with anything that looks like a key or token replaced by [redacted]. A private
  key block makes the whole file count as unsafe (unsafe()): it is left out, not redacted.

Only known shapes are caught. That is a second line of defence: secrets belong in .env and
Bitwarden, never in a repo. Every pattern has bounded repeats, so no text, however it is made, can
make one slow (the diff, a lesson typed in the API and Grok's answers all come from outside).
"""
import re

REDACTED = "[redacted]"

# Examples and templates hold placeholders, not secrets: they go, with any value still redacted
_EXAMPLE = r"(?:\.(?:example|sample|template|dist|defaults?))"
EXAMPLE_ENDS = {"example", "sample", "template", "dist", "default", "defaults"}
SECRET_PATH = re.compile(
    r"(?:^|/)(?:"
    rf"\.env(?!{_EXAMPLE}$)(?:\.[^/]*)?"  # .env, .env.local, .env.production (not .env.example)
    rf"|[^/]*\.env(?!{_EXAMPLE}$)"  # prod.env (prod.env.local and .envrc: secret_path)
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
    r"|phx_[A-Za-z0-9]{30,}"
    r"|dop_v1_[0-9a-f]{40,}"
    r")"
    # A URL with a password in it: keep the scheme and the host
    r"|(?<=://)[^\s/@:]{1,128}:[^\s/@:]{1,256}(?=@)"
    r"|https://hooks\.slack\.com/services/[\w/]{1,200}"
    r"|https://discord(?:app)?\.com/api/webhooks/[\w/-]{1,200}"
    # As src/log_safety.py hides them in logs, with bounds: a Telegram bot token after its bot id,
    # a JWT, a Cloudflare tunnel token (base64 of {"a":...})
    r"|(?<![\d:])\d{6,12}:[A-Za-z0-9_-]{30,64}"
    r"|(?<![A-Za-z0-9+_-])eyJ(?:[A-Za-z0-9_-]{4,4096}\.[A-Za-z0-9_-]{4,8192}(?:\.[A-Za-z0-9_-]{0,4096})?"
    r"|[A-Za-z0-9+/_-]{30,8192}={0,2})")

# name = "value" for a name that says it is secret, with a value that is not obviously a
# placeholder or read from the environment
SECRET_NAME = (r"[\w.-]{0,40}(?:api[_-]?key|apikey|secret|token|passw(?:or)?d|pwd|private[_-]?key"
               r"|access[_-]?key|auth[_-]?key|client[_-]?secret|credentials?|dsn)[\w.-]{0,40}")
ASSIGNED = re.compile(
    # quoted, anywhere: password = "..." or "api_key": "...", spaces in it too (a pass phrase),
    # never across a line, so line numbers stay
    rf"(\b{SECRET_NAME}[\"']?[ \t]{{0,20}}(?::|=|=>|:=)[ \t]{{0,20}})([\"'`])([^\"'`\r\n]{{8,1024}})\2"
    # unquoted, a whole line as in an env file: API_KEY=abc123..., letters and digits only. In a
    # diff the line starts with +, - or a space, which stays
    rf"|(^[+ -]?[ \t]{{0,40}}(?:export[ \t]{{1,10}})?{SECRET_NAME}[ \t]{{0,20}}=[ \t]{{0,20}})"
    r"((?=[A-Za-z0-9_+/=-]{0,1024}[0-9])(?=[A-Za-z0-9_+/=-]{0,1024}[A-Za-z])[A-Za-z0-9_+/=-]{16,1024})[ \t]{0,20}$",
    re.IGNORECASE | re.MULTILINE)
# Only whole placeholders count, never a prefix: "mypass123" is a password, "${DB_PASSWORD}" is not
PLACEHOLDER = re.compile(
    r"(?i)^(?:"
    r"\$\{?[A-Za-z_][\w.:-]{0,100}\}?"  # $NAME, ${NAME}, ${NAME:-x}
    r"|\{\{[^{}]{1,200}\}\}|<[^<>]{1,200}>|%\([\w]{1,100}\)s"  # {{ x }}, <your token>, %(x)s
    r"|(?:process\.env|os\.environ|import\.meta\.env)[\w.\[\]'\"]{0,200}"
    r"|(?:your|my)[_ -][\w -]{0,80}(?:here|key|token|secret|password)"  # your_secret_here
    r"|(?:example|sample|dummy|fake|changeme|change[_-]me|placeholder|redacted|none|null|todo)"
    r"|x{3,}|\*{3,}|\.{3}"
    r")$")


SECRET_FOLDERS = frozenset({"secret", "secrets", ".secret", ".secrets", ".ssh"})
# A Base64 line as wide as a PEM block's: the body of a private key whose BEGIN line is not in
# sight (a diff of only its middle lines)
PEM_LINE = re.compile(r"(?m)^([+ -]?)(?![0-9a-fA-F]{64}$)[A-Za-z0-9+/]{64}$")  # hex alone: a hash


def secret_path(path: str) -> bool:
    """A file that may hold secrets by its name alone: never sent to Grok in any form."""
    path = path.strip().strip('"')
    if any(part.lower() in SECRET_FOLDERS for part in path.split("/")[:-1]):
        return True
    # An env file by any name: prod.env.local, staging.env.production, direnv's .envrc. Checked
    # without a pattern, which would be slow on a made-up name with many ".env" in it
    parts = path.rsplit("/", 1)[-1].lower().split(".")
    if ("env" in parts[1:] or "envrc" in parts[1:2]) and parts[-1] not in EXAMPLE_ENDS:
        return True
    # The name's end decides the rest, and a cut keeps the patterns quick on a made-up long name
    return bool(SECRET_PATH.search(path[-300:]))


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
    text = SECRET_SHAPES.sub(REDACTED, text)
    text = PEM_LINE.sub(lambda m: m[1] + REDACTED, text)
    return ASSIGNED.sub(_assigned, text)


def guarded(text: str) -> tuple[str, bool]:
    """guard(text), and whether anything was hidden."""
    safe = guard(text)
    return safe, safe != text
