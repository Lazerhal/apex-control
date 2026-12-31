"""Whether a sentence of the weekly review says how things stand as its facts do.

The local model writes the sentences (src/weekly_review.py) and names the facts each one is from.
What it gets wrong most is the state of a thing: CI that is failing "passes again", a spec that is 40%
complete "is complete". Code can't read a sentence, so it goes by words, and rather drops a true
sentence than keeps a false one:
- from something open: no word that says it is finished, solved or fine, unless it is repeated from
  the fact with the words in front of it, and one word that says it is open;
- from finished things only: no word for trouble, and none for how well it goes, that isn't in them.
That is a list of words, so it stops the ways a model is known to say it, not every one there is.
"""
import re

from src.scribe.diff_summary import TICKED

# What says that something happened: every word that ends in -ed but these, and a few others
_HAPPENED = (
    r"(?!(?:un(?!blocked|locked)\w+|blocked|stalled|delayed|failed|stopped|paused|queued|waited|remained"
    r"|stayed|needed|required|requested|proposed|planned|scheduled|expected|limited|related|based"
    r"|detailed|shared|hundred|need|feed|speed|seed|embed|proceed|exceed|indeed)\b)"
    r"(?:\w{2,}ed|done|complete(?!\s+(?:the|an?|its|this|that|all)\b)|built|made|sent|written|wrote|gone"
    r"|ready|unstuck|did|got(?!\s+(?:stuck|worse|blocked)\b)|ran(?!\s+(?:out|into)\b)"
    r"|runs(?!\s+(?:out|into|fail\w*)\b)|running(?!\s+(?:out|into)\b)|back(?!\s+up\b)|came\s+through"
    r"|(?:went|goes)\s+(?:in|out|through|live)|(?:is|are|now)\s+(?:live|clean|clear|over))")
# What says that something is as it should be
_WELL = (
    r"(?:pass(?:es|ing)?|works|working(?!\s+on\b)|succeeds?|success\w*|healthy|stable|green|fine|good|well"
    r"|great|ok|okay|recovers|resolves|clears|smooth\w*|solid|in\s+(?:place|order)|on\s+track"
    r"|under\s+control)")
CLAIM = re.compile(rf"\b(?:{_HAPPENED}|{_WELL})\b", re.IGNORECASE)
WELL = re.compile(rf"\b{_WELL}\b", re.IGNORECASE)

# What makes such a word something still wanted: "needs to be fixed"
NEEDED = re.compile(
    rf"\b(?:(?:needs?|has|have|ought)\s+to|must|should)\s+"
    rf"(?:(?:be|get)\s+(?:{_HAPPENED}|{_WELL})|{_WELL})\b", re.IGNORECASE)
# And in a plan: "get CI passing" and "once it is done", but not "after the deploy it was fixed".
# Up to eight words may stand in between, none that says how it is
_GAP = r"(?:(?!(?:is|are|was|were|has|have|had)\b)[^\s,;:]+\s+){0,8}?"
AIM = re.compile(
    rf"(?:(?:^|[,;:]\s*|\b(?:to|and|then|first|next|should|must)\s+)(?:get|make|have|keep|let|see)\s+{_GAP}"
    rf"(?:{_HAPPENED}|{_WELL})"
    rf"|\b(?:once|until|when|if|before|so\s+that)\s+{_GAP}"
    rf"(?:(?:is|are|gets?)\s+(?:{_HAPPENED}|{_WELL})|{_WELL}))\b", re.IGNORECASE)

_ABSENT = r"\b(?:not|\w+n['’]t|never|nothing|none|nobody|neither|cannot)\b"
ABSENT = re.compile(_ABSENT, re.IGNORECASE)
# "No longer failing" and "stopped failing" call something open solved
SOLVED = re.compile(
    rf"{_ABSENT}|\b(?:no|anymore|stop(?:s|ped)?\s+(?:fail|block|wait|break)\w*)\b", re.IGNORECASE)
TROUBLE = re.compile(
    r"\b(?:fail\w*|stuck|blocked|broken|pending|waits|waiting|unfinished|still|stalled|delayed|overdue"
    r"|missing)\b", re.IGNORECASE)
# A sentence about something open has one of these, or it reads as if it were not
SAYS_OPEN = re.compile(
    r"\b(?:fail\w*|stuck|block(?:s|ed|ing)|broken?|breaks|wait(?:s|ing)?|awaits?|open|pending|still|needs?"
    r"|to\s+do|should|must|(?:has|have)\s+(?:yet\s+)?to|next|remain\w*|left|missing|misses|lacks?|stale"
    r"|stalled|delayed|overdue|due|late|behind|held|unfinished|incomplete|unanswered|untouched|unread"
    r"|attention|critical|serious|urgent|findings?|problems?|issues?|trouble|errors?|risks?|down|red"
    r"|out\s+of\s+date|disagree|only)\b", re.IGNORECASE)
SAYS_HOW_IT_IS = re.compile(r"\b(?:is|are|was|were|has|have|had)\b", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return re.findall(r"\w[\w'%-]*", text.casefold().replace("’", "'"))


def _stand_in(texts: list[str], words: list[str]) -> bool:
    """Whether those words stand in one of the texts, one after the other."""
    return any(f" {' '.join(words)} " in f" {' '.join(_words(text))} " for text in texts)


def _repeated(sentence: str, word: re.Match, facts) -> bool:
    """Whether a word stands in a fact with those in front of it: "40% complete" is no reason to
    believe in "is complete". More of them when the fact is what somebody wants done, not how things
    are: "say when a build is done" is no reason to believe in "the build is done"."""
    said = _words(sentence[:word.end()])
    return any(len(said) >= n and _stand_in([fact.text], said[-n:])
               for fact in facts for n in [3 if fact.states else 4])


def _beside(sentence: str, word: re.Match, texts: list[str]) -> bool:
    """Whether a word stands in the facts too, with the one in front of it or the one after it."""
    said, before = _words(word[0]), _words(sentence[:word.start()])[-1:]
    after = _words(sentence[word.end():])[:1]
    return bool(before) and _stand_in(texts, before + said) or bool(after) and _stand_in(texts, said + after)


def wrong_when_open(sentence: str, waiting: list, planned: bool) -> str | None:
    """What a sentence says wrongly of the open facts it is from, or None. It may be from finished ones
    too: which half of it is about which can't be told. planned: it is about next week."""
    # `clean!` reads as the plain word it is: a name has _, a digit or a sign inside it, as in is_fixed
    rest = NEEDED.sub(" ", TICKED.sub(
        lambda code: code[0] if re.search(r"[_\d]|\w[^\w\s]+\w", code[1]) else code[1], sentence))
    if planned:
        rest = AIM.sub(" ", rest)
    names = [name.span() for name in TICKED.finditer(rest)]
    for word in CLAIM.finditer(rest):
        if not _repeated(rest, word, waiting) and not any(a <= word.start() < b for a, b in names):
            return (f'says "{word[0]}", but it is also from something still open: what is finished and '
                    "what is open belong in separate lines")
    for word in SOLVED.finditer(rest):
        if not _beside(rest, word, [fact.text for fact in waiting]):
            return f'says "{word[0]}" of something still open: say what is open about it'
    if planned and not SAYS_HOW_IT_IS.search(rest) or SAYS_OPEN.search(sentence):
        return None
    said = _words(rest)
    if any(_stand_in([fact.text], said[n:n + 3]) for fact in waiting if fact.states
           for n in range(len(said) - 2)):
        return None  # "GGD's sitemap is gone", as the finding says it
    return "is from something still open, but doesn't say that it is"


def wrong_when_done(sentence: str, texts: list[str]) -> str | None:
    """What a sentence that is only from finished things says beyond them, or None."""
    for pattern in (TROUBLE, ABSENT, WELL):
        for word in pattern.finditer(sentence):
            if not _beside(sentence, word, texts):
                return f'says "{word[0]}", which the facts it is from don\'t say'
    return None
