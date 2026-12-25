"""What never goes to Grok (src/grok_guard.py)."""
import pytest

from src.grok_guard import REDACTED, guard, guarded, secret_path, unsafe

# Built from pieces, so no scanner takes this file for a leak
GH_TOKEN = "ghp_" + "A1b2C3d4" * 5
AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
STRIPE = "sk_" + "live_" + "4eC39HqLyjWDarjtT1zdp7dc"
GOOGLE = "AIza" + "SyA-1234567890abcdefghijklmnopqrstu"
JWT = "eyJhbGciOiJIUzI1NiJ9" + "." + "eyJzdWIiOiIxMjM0NTY3ODkwIn0" + "." + "abc123def456"
PRIVATE_KEY = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize("path", [
    ".env", "web/.env", ".env.local", "apps/api/.env.production", "prod.env", "certs/server.pem",
    ".envrc", "web/.envrc", "prod.env.local", "deploy/prod.env.production",
    "deploy/tls.key", "id_rsa", "home/.ssh/id_ed25519.pub", ".npmrc", ".pypirc", ".netrc",
    "config/credentials.json", "gcp-service-account.json", "client_secret_123.json",
    "secrets.yaml", "config/secrets.json", "secrets/db.txt", ".secrets/token", "infra/prod.tfvars",
    "terraform.tfstate", ".aws/credentials", ".docker/config.json", '"weird/.env"',
    "secrets/" + "a/" * 151 + "db.txt", "deploy/.ssh/known_hosts"])
def test_files_that_may_hold_secrets(path):
    assert secret_path(path)


@pytest.mark.parametrize("path", [
    ".env.example", "web/.env.sample", ".env.template", "src/app.py", "README.md",
    "src/grok_guard.py", "tests/test_secrets_guard.py", "docs/environment.md", "src/keys.py",
    "package.json", "src/tokenizer.ts", "prod.env.example", "src/environment.py", "src/envrc_docs.md"])
def test_ordinary_files(path):
    assert not secret_path(path)


@pytest.mark.parametrize("text", [
    f'token = "{GH_TOKEN}"', f"aws = {AWS_KEY}", f"stripe.api_key = '{STRIPE}'", f"key={GOOGLE}",
    f"Authorization: Bearer {JWT}", "postgres://apex:hunter2pass@db:5432/apex",
    'password = "correct-horse-battery"', '"client_secret": "Zm9vYmFyYmF6cXV4"',
    "API_KEY=abc123def456ghi789jkl", "export SECRET_TOKEN=Q2xhdWRlMTIzNDU2Nzg5MA",
    "xai-" + "abcdefghijklmnopqrstuvwx", "sk-ant-" + "api03-abcdefghijklmnopqrst",
    "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXX",
    "123456789:" + "AAEhBOweik9ai3A-bcdefghijklmnopqrstu",
    'password = "correct horse battery staple"', 'password = "mypass123secret"',
    'db_password = "test-but-real-0987"', "+API_KEY=abc123def456ghi789jkl",
    " export SECRET_TOKEN=Q2xhdWRlMTIzNDU2Nzg5MA",
    "+" + "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7" + "x" * 12])
def test_secrets_are_redacted(text):
    safe, hidden = guarded(text)
    assert hidden and REDACTED in safe
    for piece in (GH_TOKEN, AWS_KEY, STRIPE, GOOGLE, JWT, "hunter2pass", "correct-horse-battery",
                  "abc123def456ghi789jkl", "Q2xhdWRlMTIzNDU2Nzg5MA", "horse battery", "mypass123",
                  "test-but-real", "MIIEvQIBADAN"):
        assert piece not in safe


@pytest.mark.parametrize("text", [
    "MAX_TOKENS = 100000000", "TOKEN_TTL = timedelta(hours=1)", 'key = os.environ["API_KEY"]',
    'password: "${DB_PASSWORD}"', 'secret = "your_secret_here"', 'token = "<your token>"',
    'api_key = "{{ api_key }}"', 'password = "changeme"', '+password = "${DB_PASSWORD:-x}"',
    "SECRET_KEY = settings.secret_key", 'detail = "Only the owner may decide"',
    "def check_token(token: str) -> bool:", "API_KEY=", "x = Literal[BILLING]",
    "const apiKey = process.env.API_KEY;", "url = https://example.com/path"])
def test_ordinary_code_is_left_alone(text):
    assert guard(text) == text


def test_a_hash_is_not_a_key_line():
    sha = "+" + "0123456789abcdef" * 4  # a SHA-256 added on its own line
    assert guard(sha) == sha
    assert guard("+" + "QUJD" * 16) == "+" + REDACTED  # a full PEM line still goes


def test_a_private_key_makes_the_file_unsafe():
    assert unsafe(f"x\n{PRIVATE_KEY}\n") and not unsafe("BEGIN PUBLIC KEY")


@pytest.mark.parametrize("text", [
    "://" + "!:" * 50_000, "!" * 100_000, "a" * 100_000 + " token", "token" * 20_000 + " = '",
    "eyJ" + "A" * 100_000, "--token=" * 20_000, "x" * 50_000 + "secret" + " " * 50_000 + "=",
    "API_KEY=" + "a1" * 50_000])
def test_made_up_text_cannot_make_it_slow(text):
    import time
    started = time.monotonic()
    guard(text)
    secret_path(text)
    assert time.monotonic() - started < 2
