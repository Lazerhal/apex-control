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


# /grok ok and /grok no, and the command line's ok and no, take this many lessons at most at once
MAX_DECIDED = 100
LESSON_REF = re.compile(r"[Ll]?-?(\d{1,10})")
LESSON_RANGE = re.compile(r"[Ll]?-?(\d{1,10})(?:-|–|\.\.)[Ll]?-?(\d{1,10})")
MAX_LESSON_ID = 2**31 - 1  # the database's integer id


class LessonRefProblem(ValueError):
    """Why the lesson numbers given cannot be read, in words for Hunter."""


def lesson_ids(words: list[str]) -> list[int]:
    """The lesson numbers in words such as L2 L-3, 4, L5-L9 or L5 to L9, in the order given and
    each once. A range is from one number to another, either way round. More than MAX_DECIDED
    in all is refused, so one typo in a range cannot decide thousands."""
    tokens = [token for word in words for token in word.replace(",", " ").split()]
    ids: list[int] = []
    seen: set[int] = set()

    def take(first: int, last: int) -> None:
        low, high = min(first, last), max(first, last)
        if high > MAX_LESSON_ID:
            raise LessonRefProblem(f"There is no lesson L{high}.")
        if high - low + 1 > MAX_DECIDED:
            raise LessonRefProblem(f"At most {MAX_DECIDED} lessons at once: L{low} to L{high} "
                                   f"is {high - low + 1}.")
        for number in range(low, high + 1):
            if number not in seen:
                if len(ids) >= MAX_DECIDED:
                    raise LessonRefProblem(f"At most {MAX_DECIDED} lessons at once.")
                seen.add(number)
                ids.append(number)

    i = 0
    while i < len(tokens):
        token = tokens[i]
        first, after = LESSON_REF.fullmatch(token), tokens[i + 2] if i + 2 < len(tokens) else ""
        if first and tokens[i + 1:i + 2] and tokens[i + 1].lower() in ("to", "-", "–", "..") \
                and (last := LESSON_REF.fullmatch(after)):
            take(int(first[1]), int(last[1]))  # L5 to L9, or L5 - L9 with spaces
            i += 3
        elif span := LESSON_RANGE.fullmatch(token):
            take(int(span[1]), int(span[2]))
            i += 1
        elif first:
            take(int(first[1]), int(first[1]))
            i += 1
        else:
            raise LessonRefProblem(f"{token[:30]!r} is not a lesson number such as L12 or L2-L9.")
    if not ids:
        raise LessonRefProblem("Name a lesson, such as L12, or several: L12 L14 L20-L25.")
    if 0 in seen:
        raise LessonRefProblem("There is no lesson L0.")
    return ids
