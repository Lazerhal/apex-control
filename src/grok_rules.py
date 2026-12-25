"""Names shared by Grok's repo list and its lessons (src/grok_repos.py, src/grok_lessons.py), the
database's checks and the API. No imports, so the models can load it."""
import re

# owner/name, as GitHub allows them
REPO_PATTERN = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$"
# What a review starts from before Hunter adds any: public, and reviewed since PR #39
DEFAULT_REPO = "Lazerhal/apex-control"

LESSON_STATUSES = ("proposed", "approved", "rejected")
# hunter: his own words. fix: learned from a merged fix PR. coderabbit: a CodeRabbit point that
# Grok's review of the same PR missed. finding: a bug finding (Sentry) Hunter marked done
LESSON_SOURCES = ("hunter", "fix", "coderabbit", "finding")
LEARN_KINDS = ("fix", "coderabbit")
# check: something to look for. false_alarm: something Grok reported that was wrong, not to report
# again (Literal[NAMES] with a tuple of names is fine in Python, for example)
LESSON_KINDS = ("check", "false_alarm")
MAX_LESSON = 300  # characters: one check, said in a sentence or two
MAX_ABOUT = 200


def valid_repo(repo: str) -> bool:
    return bool(re.fullmatch(REPO_PATTERN, repo)) and ".." not in repo and not repo.endswith(".git")


def lesson_key(text: str) -> str:
    """The same lesson in other spacing or case is the same lesson; == and != are not."""
    text = text.lower()
    for operator, word in (("!==", " sne "), ("===", " seq "), ("!=", " ne "), ("==", " eq "),
                           ("<=", " le "), (">=", " ge "), ("<", " lt "), (">", " gt "), ("!", " not ")):
        text = text.replace(operator, word)
    return re.sub(r"[^a-z0-9]+", " ", text).strip()
