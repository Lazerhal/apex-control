"""Plain-language requests: what Austin makes of a message (typed, or a voice memo's words) that is
not a command.

understand() reads the text with fixed rules, never a model, and says what to do with it:

- run:    a command that only reads (/today, /costs, /project APX). Austin runs it as if typed.
- ask:    a command that changes something (/task, /note, /idea, /forge, /scout, /mode, /pause,
          /shutdown...). Austin shows the command and does it only after the owner types "yes".
          The command then goes through its own checks and approvals exactly as if typed, so a
          plain-language request is never riskier than the command it maps to.
- refuse: a decision on an approval request (/approve, /reject, /confirm, /promote). Those are only
          ever typed: a misheard number would decide the wrong request.
- unclear: it reads as a request, but a part is missing (which project?). Austin asks back.
- None:   no rule matched. Austin may ask the local model (check_command() then checks its
          answer the same way), else it is a message for Hermes.

Nothing here calls anything: the bot does the rest.
"""
import re
from dataclasses import dataclass

from src.telegram_bot import intake

RUN, ASK, REFUSE, UNCLEAR = "run", "ask", "refuse", "unclear"

# Commands a plain-language request may map to, and whether they only read
READ_ONLY = frozenset({"status", "projects", "today", "inbox", "costs", "approvals", "help",
                       "brief", "weekly", "recommend"})
# Read only without an argument; with one, they change something
READ_ONLY_BARE = frozenset({"gpu", "mode", "ups", "note", "task", "decide", "friction", "bought"})
READ_ONLY_KEYED = frozenset({"project", "summary", "missing"})  # /<name> KEY
CHANGES = frozenset({"task", "note", "idea", "forge", "scout", "mode", "pause", "resume", "gpu",
                     "shutdown", "reboot", "new", "build", "decide", "friction", "bought"})
# Decisions on an approval request: only ever typed
TYPED_ONLY = frozenset({"approve", "reject", "confirm", "promote"})
# Words the rules read as part of a request, never as a project's name
RESERVED = frozenset(
    READ_ONLY | READ_ONLY_BARE | READ_ONLY_KEYED | CHANGES | TYPED_ONLY
    | {"projects", "notes", "tasks", "ideas", "costs", "calendar", "schedule", "agenda", "email",
       "emails", "mail", "spending", "income", "overview", "power", "gpu", "machine", "pc",
       "computer", "conversation", "research", "privately", "offline", "yes", "no", "please",
       "austin", "hermes", "normal", "quiet", "covert", "high", "performance", "gaming",
       "today", "tomorrow", "weekly", "review", "summary", "missing", "docs", "documents",
       "recommendations", "decision", "decisions", "decided", "status", "brief", "briefing", "inbox", "help", "change", "requests",
       # The small words the rules are made of
       "the", "for", "and", "add", "off", "turn", "make", "put", "set", "show", "list", "what",
       "how", "this", "that", "with", "into", "from", "about", "my", "new", "create", "log",
       "save", "write", "take", "jot", "record", "switch", "go", "open", "tell", "give", "send",
       "check", "any", "all", "under", "task", "idea", "note", "mode", "says", "saying",
       "restart", "reboot", "shut", "down", "power", "pause", "resume", "search", "look", "find",
       "out", "have", "ask", "get", "me", "you", "can", "could", "would", "will", "want",
       "need", "like", "let", "lets", "hey", "hi", "okay", "ok", "so", "book", "shared"})
MODES = {"normal": "normal", "quiet": "quiet", "quiet build": "quiet", "covert": "covert",
         "covert sleep": "covert", "high": "high", "high performance": "high",
         "performance": "high"}
MAX_GPU_HOURS = 24
IDEA_TITLE_CHARS = 120  # IdeaCreate.title
TYPED_ONLY_REPLY = ("Decisions on approval requests are only taken as typed commands, so a "
                    "misheard number never decides the wrong one. Send /{name} yourself.")
DECISION_WHY = ("Why? The decision journal keeps the reason too. Say it again with \"because\", e.g. "
                "log a decision for {key}: ... because ...")


@dataclass(frozen=True)
class Understood:
    kind: str           # RUN, ASK, REFUSE or UNCLEAR
    command: str = ""   # the command as it would be typed, for RUN and ASK
    reply: str = ""     # what to tell the owner, for REFUSE and UNCLEAR
    # For UNCLEAR when only the project is missing: the command with {key} where it goes, so
    # a reply that is just the key finishes it (key_answer)
    needs_key: str = ""


# ── Tidying the text ───────────────────────────────────────────────

_FILLER = re.compile(
    r"^(?:(?:hey|hi|ok(?:ay)?|so|um+|uh+|yo)\b[\s,.!]*)*(?:austin\b[\s,.:!]*)?"
    r"(?:(?:please|pls|can\s+you|could\s+you|would\s+you|will\s+you|i\s+want\s+you\s+to|"
    r"i\s+need\s+you\s+to|i'd\s+like\s+you\s+to|go\s+ahead\s+and|let's|lets|i\s+want\s+to|"
    r"i'd\s+like\s+to|i\s+need\s+to)\b[\s,]*)*",
    re.IGNORECASE)
_END = re.compile(r"[\s.!?,;:]+$")


def tidy(text: str) -> str:
    """One line, without greetings and polite openings, and without the full stop a voice memo's
    transcript ends with. The case of the rest is kept: it becomes a task's title or a note."""
    text = " ".join(text.split())
    text = _FILLER.sub("", text, count=1)
    text = _END.sub("", text)
    return re.sub(r"\s+please$", "", text, flags=re.IGNORECASE)


def _key_in(word: str, keys: frozenset[str]) -> str | None:
    key = word.strip(" ,.:;!?'\"").upper()
    return key if key in keys else None


# ── The rules ──────────────────────────────────────────────────────
# Each pattern is matched against the whole tidied text, ignoring case. A pattern's named group
# "key" must be a project key that exists; "rest" is what goes after the command

_KEY = r"(?:the\s+)?(?:project\s+)?(?P<key>[A-Za-z][A-Za-z0-9]{1,9})(?:\s+project)?"
_SEP = r"\s*(?:[:,\-–—]\s*|\s+that\s+says\s+|\s+saying\s+|\s+that\s+|\s+to\s+|\s+)"
_ADD = r"(?:add|create|make|put|log|save|write|take|jot(?:\s+down)?|new|record|set\s+up|open)"
# For a decision only the words for writing one down: "make a decision for me" is for Hermes
_LOG = r"(?:(?:log|record|add|save|note|write(?:\s+down)?|jot(?:\s+down)?)\s+(?:a\s+)?(?:new\s+)?|new\s+)decision"

_READS = [
    (r"(?:what(?:'s| is)\s+the\s+|show\s+(?:me\s+)?(?:the\s+)?|give\s+me\s+(?:the\s+)?)?"
     r"(?:portfolio\s+)?(?:status|overview)(?:\s+of\s+(?:everything|all|the\s+portfolio))?", "status"),
    (r"how(?:'s| is| are)\s+(?:everything|things|it\s+all)(?:\s+going|\s+looking)?", "status"),
    (r"(?:list|show)\s+(?:me\s+)?(?:my\s+|the\s+|all\s+(?:the\s+|my\s+)?)?projects"
     r"|(?:what|which)\s+projects\s+(?:do\s+i\s+have|are\s+there)|(?:my\s+)?projects", "projects"),
    (r"(?:what(?:'s| is)\s+(?:on\s+)?(?:my\s+)?(?:calendar|schedule|agenda)(?:\s+(?:for\s+)?today)?"
     r"|(?:show\s+(?:me\s+)?|check\s+)?(?:my\s+|the\s+)?(?:calendar|schedule|agenda)(?:\s+(?:for\s+)?today)?"
     r"|today'?s\s+(?:calendar|schedule|agenda|events)"
     r"|what\s+do\s+i\s+have\s+(?:on\s+)?today|what(?:'s| is)\s+(?:on\s+)?today"
     r"|what(?:'s| is)\s+on\s+(?:for\s+)?tomorrow|(?:my\s+)?(?:calendar|schedule)\s+(?:for\s+)?tomorrow)",
     "today"),
    (r"(?:check|show|read)\s+(?:me\s+)?(?:my\s+|the\s+)?(?:e-?mails?|inbox|mail)"
     r"|(?:any|do\s+i\s+have\s+(?:any\s+)?)\s*new\s+(?:e-?mails?|mail)|(?:my\s+)?inbox"
     r"|what(?:'s| is)\s+in\s+my\s+(?:inbox|e-?mail)", "inbox"),
    (r"(?:show\s+(?:me\s+)?|what\s+are\s+)?(?:my\s+|the\s+)?(?:costs|spending|income)"
     r"|how\s+much\s+(?:am\s+i|are\s+we|is\s+apex)\s+(?:spending|making|paying)", "costs"),
    (r"(?:show\s+(?:me\s+)?|list\s+|any\s+)?(?:the\s+|my\s+)?(?:pending\s+|open\s+)?approvals"
     r"|what(?:'s| is)\s+waiting\s+(?:for|on)\s+(?:me|my\s+(?:ok|yes|approval))"
     r"|what\s+needs\s+my\s+(?:ok|yes|approval)|anything\s+(?:waiting\s+)?(?:for\s+me\s+)?to\s+approve",
     "approvals"),
    (r"(?:send\s+(?:me\s+)?|show\s+(?:me\s+)?|give\s+me\s+)?(?:the\s+|my\s+|a\s+)?(?:morning\s+)?brief(?:ing)?"
     r"(?:\s+now)?|brief\s+me", "brief"),
    (r"(?:send\s+(?:me\s+)?|show\s+(?:me\s+)?|give\s+me\s+)?(?:the\s+|my\s+|a\s+)?weekly\s+review",
     "weekly review"),
    (r"(?:the\s+|my\s+|a\s+)?weekly(?:\s+(?:summary|report))?|how\s+(?:was|did)\s+(?:the|my|this)\s+week"
     r"(?:\s+go)?", "weekly"),
    (r"(?:any\s+|show\s+(?:me\s+)?|list\s+)?(?:the\s+)?recommendations|what\s+do\s+you\s+recommend",
     "recommend"),
    (r"(?:show\s+(?:me\s+)?)?(?:the\s+|my\s+)?friction(?:\s+log)?"
     r"|what\s+keeps\s+(?:getting\s+in\s+(?:the|my)\s+way|going\s+wrong)", "friction"),
    (r"(?:what(?:'s| is)\s+(?:running\s+)?on\s+the\s+gpu|(?:the\s+)?gpu(?:\s+status)?)", "gpu"),
    (r"(?:what|which)\s+mode\s+(?:is\s+(?:the\s+)?(?:pc|machine|computer)\s+in|are\s+we\s+in|is\s+it\s+in)"
     r"|(?:the\s+)?(?:machine\s+)?modes?", "mode"),
    (r"(?:the\s+)?(?:ups|power)(?:\s+status)?|how(?:'s| is)\s+the\s+(?:ups|power)", "ups"),
    (r"(?:the\s+)?forge(?:'s)?\s+status|what(?:'s| is)\s+forge\s+(?:doing|working\s+on|building)"
     r"|(?:show\s+(?:me\s+)?|list\s+)?(?:the\s+)?change\s+requests", "forge status"),
]
_KEYED_READS = [
    (r"(?:summari[sz]e|(?:give\s+me\s+)?(?:a\s+|the\s+)?summary\s+(?:of|for))\s+" + _KEY, "summary"),
    (_KEY + r"(?:'s)?\s+summary", "summary"),
    (r"what(?:'s| is)\s+missing\s+(?:in|from|for)\s+" + _KEY + r"(?:'s)?(?:\s+docs|\s+documents)?",
     "missing"),
    (r"(?:what\s+do(?:es)?\s+)?" + _KEY + r"(?:'s)?\s+(?:docs|documents)\s+(?:still\s+)?(?:lack|need|missing)",
     "missing"),
    (r"(?:show|list|what\s+are)\s+(?:me\s+)?(?:the\s+)?(?:open\s+|unfinished\s+)?tasks\s+(?:for|in|on)\s+"
     + _KEY, "task"),
    (_KEY + r"(?:'s)?\s+(?:open\s+|unfinished\s+)?tasks", "task"),
    (r"(?:show|list|read)\s+(?:me\s+)?(?:the\s+)?(?:last\s+)?notes\s+(?:for|in|on)\s+" + _KEY, "note"),
    (_KEY + r"(?:'s)?\s+notes", "note"),
    (r"(?:show|list|read|what\s+are)\s+(?:me\s+)?(?:the\s+)?decisions\s+(?:for|in|on|about)\s+" + _KEY,
     "decide"),
    (_KEY + r"(?:'s)?\s+decisions", "decide"),
    (r"what\s+(?:did|have)\s+(?:i|we)\s+decided?\s+(?:for|in|on|about)\s+" + _KEY, "decide"),
    (r"(?:show\s+(?:me\s+)?|open\s+|tell\s+me\s+about\s+|how(?:'s| is)\s+|what(?:'s| is)\s+up\s+with\s+)"
     + _KEY + r"(?:\s+(?:doing|going|looking))?", "project"),
    (_KEY + r"(?:\s+status)?", "project"),
]
_KEYED_CHANGES = [
    # /task KEY <title>
    (r"(?:" + _ADD + r"\s+(?:a\s+|an\s+)?(?:new\s+)?task|new\s+task|task)\s+(?:to|for|in|on|under)\s+"
     + _KEY + _SEP + r"(?P<rest>.+)", "task"),
    (r"(?:" + _ADD + r"\s+(?:a\s+|an\s+)?(?:new\s+)?task|new\s+task)" + _SEP + r"(?P<rest>.+?)\s+"
     r"(?:to|for|in|on|under)\s+" + _KEY + r"(?:'s)?(?:\s+tasks)?", "task"),
    (r"add\s+(?P<rest>.+?)\s+to\s+(?:the\s+)?" + _KEY + r"(?:'s)?\s+tasks", "task"),
    (_KEY + r"\s+task" + _SEP + r"(?P<rest>.+)", "task"),
    # /note KEY <text>
    (r"(?:" + _ADD + r"\s+(?:a\s+)?note|note)\s+(?:to|for|in|on|under|about)\s+" + _KEY + _SEP
     + r"(?P<rest>.+)", "note"),
    (r"(?:" + _ADD + r"\s+(?:a\s+)?note)" + _SEP + r"(?P<rest>.+?)\s+(?:to|for|in|on|under)\s+"
     + _KEY + r"(?:'s)?(?:\s+notes)?", "note"),
    (_KEY + r"\s+note" + _SEP + r"(?P<rest>.+)", "note"),
    # /decide KEY <what> because <why>
    (r"(?:" + _LOG + r"|decision)\s+(?:to|for|in|on|under|about)\s+" + _KEY
     + _SEP + r"(?P<rest>.+)", "decide"),
    (_KEY + r"\s+decision" + _SEP + r"(?P<rest>.+)", "decide"),
    (r"(?:i|we)(?:\s+have|'ve)?\s+decided\s+(?:for|in|on)\s+" + _KEY + _SEP + r"(?P<rest>.+)", "decide"),
    # /friction KEY <text>
    (r"(?:" + _ADD + r"\s+(?:a\s+|some\s+)?)?friction\s+(?:to|for|in|on|with)\s+" + _KEY + _SEP
     + r"(?P<rest>.+)", "friction"),
    # /forge KEY <request>
    (r"(?:have|ask|tell|get)\s+forge\s+(?:to\s+)?(?P<rest>.+?)\s+(?:in|on|for)\s+" + _KEY
     + r"(?:'s)?(?:\s+repo)?", "forge"),
    (r"(?:have|ask|tell|get)\s+forge\s+(?:to\s+)?(?:in|on|for)\s+" + _KEY + _SEP + r"(?P<rest>.+)",
     "forge"),
    (r"forge\s+(?:in\s+|on\s+|for\s+)?" + _KEY + _SEP + r"(?P<rest>.+)", "forge"),
]
_IDEA = re.compile(
    r"(?:(?:" + _ADD + r"|i\s+have|here(?:'s|\s+is)|got)\s+(?:a\s+|an\s+)?(?:new\s+)?idea|new\s+idea|idea)"
    + r"(?:\s*(?:[:,\-–—]\s*|\s+for\s+|\s+about\s+|\s+that\s+|\s+called\s+|\s+))(?P<rest>.+)",
    re.IGNORECASE | re.DOTALL)
_SCOUT = re.compile(
    r"(?:(?P<private>privately\s+|offline\s+)?(?:research|look\s+up|search\s+(?:the\s+web\s+)?for|"
    r"find\s+out|scout)(?P<private2>\s+privately|\s+offline)?)\s+(?:about\s+)?(?P<rest>.+)",
    re.IGNORECASE)
# Live research through Grok (src/scout/grok.py), with its web and X search. "privately" or
# "offline" wins: such a question is answered offline and never goes to Grok
_SCOUT_LIVE = re.compile(
    r"(?P<private>privately\s+|offline\s+)?"
    r"(?:search\s+(?:on\s+)?(?:x|twitter)\s+(?:for|about)|ask\s+grok(?:\s+about)?|"
    # "live" as the mode, never as the topic: "search for live music" is ordinary research
    r"(?:research|look\s+up|search)\s+live(?:\s+on\s+the\s+web)?\s+(?:for|about|on)|"
    r"live\s+(?:search|research)(?:\s+for|\s+on|\s+about)?)\s+(?P<rest>.+?)"
    r"(?P<private2>\s+privately|\s+offline)?",
    re.IGNORECASE)
# The whole sentence is the question here
_ON_X = re.compile(r"what(?:'s|\s+is|\s+are)\s+(?:people\s+)?(?:on\s+)?(?:x|twitter)\s+saying\s+"
                   r"about\s+.+?(?P<private>\s+privately|\s+offline)?", re.IGNORECASE)
_MODE = re.compile(
    r"(?:switch|change|set|put|move|go|turn)\s+(?:the\s+)?(?:pc|machine|computer|it)?\s*(?:over\s+)?"
    r"(?:in)?to\s+(?P<mode>normal|quiet(?:\s+build)?|covert(?:\s+sleep)?|high(?:\s+performance)?|"
    r"performance)(?:\s+mode)?|(?P<mode2>normal|quiet(?:\s+build)?|covert(?:\s+sleep)?|"
    r"high(?:\s+performance)?|performance)\s+mode(?:\s+(?:now|please))?",
    re.IGNORECASE)
# The machine is always named: a bare "restart" or "shut down" may be about anything
_PC = r"(?:the|my)\s+(?:pc|computer|machine)"
_POWER = [
    (r"(?:shut\s*down|power\s+(?:off|down)|turn\s+off)\s+" + _PC
     + r"|shut\s+" + _PC + r"\s+(?:down|off)", "shutdown"),
    (r"(?:restart|reboot)\s+" + _PC, "reboot"),
]
_PAUSE = re.compile(r"pause(?:\s+(?:apex|everything|all\s+work|the\s+builds?|builds?|forge))?"
                    r"(?:\s*(?:[:,\-–—]\s*|\s+because\s+|\s+for\s+)(?P<rest>.+))?", re.IGNORECASE)
# Not "go on" or "carry on": in a chat they mean "tell me more"
_RESUME = re.compile(r"(?:resume|unpause)(?:\s+(?:apex|everything|work|builds?))?",
                     re.IGNORECASE)
_GPU_HOLD = re.compile(
    r"i(?:'m|\s+am)\s+(?P<what>gaming|playing(?:\s+a\s+game|\s+games)?|using\s+the\s+(?:pc|computer|gpu))"
    r"(?:\s+for\s+(?:the\s+next\s+)?(?P<hours>\d{1,2}|an?|one|two|three|four|five|six)\s+hours?)?",
    re.IGNORECASE)
_GPU_CLEAR = re.compile(r"(?:i(?:'m|\s+am)\s+)?(?:done|finished)\s+(?:gaming|playing|with\s+the\s+(?:pc|gpu))"
                        r"|(?:clear|free)\s+the\s+gpu|gpu\s+clear", re.IGNORECASE)
_NEW = re.compile(r"(?:start\s+(?:a\s+)?new\s+conversation|new\s+conversation|start\s+over|"
                  r"forget\s+(?:this|our)\s+conversation)", re.IGNORECASE)
_HAS_WHY = re.compile(r"\S[\s,;]+because\s+\S|\S\s*\|\s*\S", re.IGNORECASE)  # as /decide reads it
_DECISION_READ = re.compile(r"D-?\d{1,7}|\?.*", re.IGNORECASE)  # /decide KEY D-12, /decide KEY ? words
_DECISION = re.compile(r"(?P<name>approve|reject|confirm|promote)\b", re.IGNORECASE)
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}

# Words that make a text look like a request when no rule matched: worth asking the local model
REQUEST_WORDS = re.compile(
    r"^(?:add|create|make|put|log|save|write|take|jot|record|note|task|idea|new|remind|switch|"
    r"change|set|turn|shut|restart|reboot|power|pause|resume|research|look\s+up|search|scout|"
    r"forge|build|book|bought|i\s+bought)\b",
    re.IGNORECASE)


_PRIVATE_WORD = re.compile(r"(?i)\b(?:privately|offline)\b")


def _without_private_words(text: str) -> str:
    """The question without its "privately" or "offline", and the commas or brackets around it."""
    text = re.sub(r"(?i)[\s,;:(\[-]*\b(?:privately|offline)\b[)\]]*", " ", text)
    return " ".join(text.split()).strip(" ,;:")


def _topic(rest: str) -> str:
    """The question as /scout must read it: /scout takes a first word of "private" or "live" as
    its mode, so "live music" or "private equity" as the topic gets "about" in front."""
    return f"about {rest}" if re.match(r"(?:live|private)\b", rest, re.IGNORECASE) else rest


def _whole(pattern: str, text: str):
    return re.fullmatch(pattern, text, re.IGNORECASE)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def with_keys(said: str, aliases: dict[str, str]) -> str:
    """The text with each project's other names (its name, the key spelled out as in a voice
    memo's "A P X") written as its key, so the rules see one word."""
    for alias in sorted(aliases, key=len, reverse=True):
        said = re.sub(r"(?<![\w-])" + re.escape(alias) + r"(?![\w-])", aliases[alias], said,
                      flags=re.IGNORECASE)
    return said


def aliases_for(projects: list[dict]) -> dict[str, str]:
    """Other names for each project with a key: its name, its name without spaces or with its
    words split ("Gear Game Daily"), and its key spelled letter by letter ("A P X", "A.P.X.").
    A name two projects share is left out."""
    seen: dict[str, set[str]] = {}
    # A name that is also some project's key stays that key: "APX" never means another project
    all_keys = {str(p["key"]).upper() for p in projects if p.get("key")}
    for project in projects:
        key = project.get("key")
        if not key:
            continue
        names = {" ".join(str(project.get("name") or "").split())}
        names |= {n.replace(" ", "") for n in names}
        # "GearGame Daily" as a voice memo's words write it: "gear game daily"
        names |= {re.sub(r"(?<=[a-z])(?=[A-Z])", " ", n) for n in names}
        spelled = " ".join(key)
        names |= {spelled, spelled.replace(" ", ". ") + ".", spelled.replace(" ", ".") + "."}
        for name in names:
            # A name that is one of the rules' own words ("Status", "Notes") would change
            # what every request with that word means: it stays a name, never a key
            if len(name) >= 3 and name.upper() not in all_keys and name.lower() not in RESERVED:
                seen.setdefault(name.lower(), set()).add(key)
    return {name: next(iter(found)) for name, found in seen.items() if len(found) == 1}


def understand(text: str, keys: frozenset[str], commands: frozenset[str],
               aliases: dict[str, str] | None = None) -> Understood | None:
    """What to do with a message, or None when no rule matched. keys: the projects' keys, in
    capitals. commands: the bot's command names, so a request maps only to one it has. aliases:
    other names for the projects (aliases_for)."""
    said = tidy(with_keys(text, aliases or {}))
    if not said or said.startswith("/"):
        return None
    found = _changes(said, keys) or _reads(said, keys)
    if found is None:
        return None
    if found.command.startswith("/idea "):
        found = _in_own_words(text) or found
    if found.kind in (RUN, ASK):
        name = found.command[1:].split(maxsplit=1)[0]
        if name not in commands:
            return None  # e.g. /weekly before the bot has it: a message for Hermes
    return found


def _reads(said: str, keys: frozenset[str]) -> Understood | None:
    for pattern, command in _READS:
        if _whole(pattern, said):
            return Understood(RUN, "/" + command)
    for pattern, command in _KEYED_READS:
        if (m := _whole(pattern, said)) and (key := _key_in(m.group("key"), keys)):
            return Understood(RUN, f"/{command} {key}")
    return None


def _changes(said: str, keys: frozenset[str]) -> Understood | None:
    if (m := _DECISION.match(said)) and re.match(r"\s*(?:request\s+|number\s+)?(?:a-?)?\d", said[m.end():],
                                                  re.IGNORECASE):
        name = m.group("name").lower()
        return Understood(REFUSE, reply=TYPED_ONLY_REPLY.format(name=name))
    for pattern, command in _KEYED_CHANGES:
        if m := _whole(pattern, said):
            rest = m.group("rest").strip(" ,.:;-–—\"'")
            key = _key_in(m.group("key"), keys)
            if not rest:
                continue
            if key is None:
                # A word in capitals was meant as a key; any other word may not be one at all. Nor
                # may it in "friction on PTFE liners is high", which asks for nothing
                if m.group("key").isupper() and len(m.group("key")) <= 6 and (
                        command != "friction" or re.match(_ADD + r"\b", said, re.IGNORECASE)):
                    return _which_project(command, m.group("key"), keys, rest)
                continue
            if command == "decide" and not _HAS_WHY.search(rest):
                return Understood(UNCLEAR, reply=DECISION_WHY.format(key=key))
            return Understood(ASK, f"/{command} {key} {rest}")
    # A task, note or decision with no project named at all
    if m := re.fullmatch(r"(?:" + _ADD + r"\s+(?:a\s+|an\s+)?(?:new\s+)?(?P<what>task|note)|new\s+(?P<what2>task))"
                         + _SEP + r"(?P<rest>.+)", said, re.IGNORECASE):
        rest = m.group("rest").strip(" ,.:;-–—\"'")
        return _which_project((m.group("what") or m.group("what2")).lower(), None, keys, rest)
    if m := re.fullmatch(_LOG + _SEP + r"(?P<rest>.+)", said, re.IGNORECASE):
        rest = m.group("rest").strip(" ,.:;-–—\"'")
        if not _HAS_WHY.search(rest):
            return Understood(UNCLEAR, reply=DECISION_WHY.format(key="<KEY>"))
        return _which_project("decide", None, keys, rest)
    if m := _IDEA.fullmatch(said):
        rest = m.group("rest").strip(" ,.:;-–—\"'")
        if rest:
            return Understood(ASK, "/idea " + _idea_text(rest))
    if m := _SCOUT_LIVE.fullmatch(said):
        # "privately" or "offline" anywhere keeps it on this PC: never to Grok
        private = bool(m.group("private") or m.group("private2") or _PRIVATE_WORD.search(said))
        if rest := _without_private_words(m.group("rest")) if private else m.group("rest").strip():
            return Understood(ASK, f"/scout {'private' if private else 'live'} {_topic(rest)}")
    if m := _ON_X.fullmatch(said):
        if m.group("private") or _PRIVATE_WORD.search(said):
            return Understood(ASK, f"/scout private {_without_private_words(said)}")
        return Understood(ASK, f"/scout live {said.strip()}")
    if m := _SCOUT.fullmatch(said):
        rest = m.group("rest").strip()
        # "Look up my inbox" is the inbox, not web research
        if rest and (inner := _reads(tidy(rest), keys)):
            return inner
        if rest:
            private = "private " if (m.group("private") or m.group("private2")) else ""
            return Understood(ASK, f"/scout {private}{_topic(rest)}")
    if m := _MODE.fullmatch(said):
        word = " ".join((m.group("mode") or m.group("mode2")).lower().split())
        return Understood(ASK, f"/mode {MODES[word]}")
    for pattern, command in _POWER:
        if _whole(pattern, said):
            return Understood(ASK, "/" + command)
    if m := _PAUSE.fullmatch(said):
        rest = (m.group("rest") or "").strip()
        return Understood(ASK, "/pause" + (f" {rest}" if rest else ""))
    if _RESUME.fullmatch(said):
        return Understood(ASK, "/resume")
    if m := _GPU_HOLD.fullmatch(said):
        level = "using" if m.group("what").lower().startswith("using") else "gaming"
        hours = m.group("hours")
        if hours:
            hours = _NUMBERS.get(hours.lower()) or int(hours)
            hours = max(1, min(int(hours), MAX_GPU_HOURS))
        return Understood(ASK, f"/gpu {level}" + (f" {hours}" if hours else ""))
    if _GPU_CLEAR.fullmatch(said):
        return Understood(ASK, "/gpu clear")
    if _NEW.fullmatch(said):
        return Understood(ASK, "/new")
    return None


def _which_project(command: str, said_key: str | None, keys: frozenset[str],
                   rest: str = "") -> Understood:
    known = ", ".join(sorted(keys)) or "none yet"
    what = {"task": "task", "note": "note", "forge": "Forge request", "decide": "decision",
            "friction": "friction"}[command]
    start = (f"There is no project with the key {said_key.upper()[:10]}. " if said_key
             else "")
    if not rest or not keys:
        return Understood(UNCLEAR, reply=f"{start}Which project is the {what} for? Keys: {known}. "
                                         f"Say it again with the key, or send /{command} <KEY> ...")
    return Understood(UNCLEAR, reply=f"{start}Which project is the {what} for? Send just its key "
                                     f"({known}).",
                      needs_key=f"/{command} {{key}} {rest.replace('{', '(').replace('}', ')')}")


def key_answer(text: str, keys: frozenset[str], aliases: dict[str, str] | None = None) -> str | None:
    """The project key, if the whole message is one (or another name for one): the answer to
    "which project?"."""
    said = tidy(with_keys(text, aliases or {}))
    return _key_in(said, keys) if said and " " not in said else None


def _idea_text(rest: str) -> str:
    """/idea takes "title | description": a long idea's first sentence is its title."""
    rest = _one_line(rest)
    if "|" in rest:
        return rest
    first = re.match(r"(.{8,120}?[.!?])\s+(.+)", rest)
    if first:
        return f"{first.group(1).rstrip('.')} | {first.group(2)}"
    # One sentence: it is the title (cut to the 120 an idea's title takes) and the description
    title = rest if len(rest) <= IDEA_TITLE_CHARS else (
        rest[:IDEA_TITLE_CHARS].rsplit(" ", 1)[0] or rest[:IDEA_TITLE_CHARS])
    return f"{title.rstrip('.')} | {rest}"


# What the full stop after it doesn't end a sentence for: e.g., i.e., U.S., etc., Mr.
_ABBREVIATION = re.compile(r"(?:[a-z]\.)+[a-z]|etc|vs|approx|incl|mrs?|ms|dr|inc|ltd", re.IGNORECASE)


def idea_title(text: str) -> str:
    """A title for an idea told in one go: its first sentence, cut to what a title takes."""
    line = _one_line(text)
    end = next((m.start() for m in re.finditer(r"[.!?]\s", line + " ") if m.start() >= 8
                and not _ABBREVIATION.fullmatch(line[:m.start()].split()[-1].lstrip("(\"'“‘"))), None)
    title = line[:end].replace("|", "/")
    if len(title) > IDEA_TITLE_CHARS:
        title = title[:IDEA_TITLE_CHARS].rsplit(" ", 1)[0] or title[:IDEA_TITLE_CHARS]
    return title.strip(" ,.:;-–—")


def idea_parts(text: str) -> tuple[str, str] | None:
    """(title, description) of an idea: "title | description", or one told in one go, which then is
    all of the description. None when it says too little to be one."""
    text = text.strip("| \t\r\n")
    title, bar, description = (part.strip() for part in text.partition("|"))
    if not (bar and title and description and len(title) <= IDEA_TITLE_CHARS):
        title, description = idea_title(text), text
    return (title, description) if title and len(text.replace("|", " ").split()) > 1 else None


def idea_command(words: str) -> str | None:
    """/idea with these words as they are, or None when they say too little. A bar goes first when
    the idea begins with what could be another one's ref ("2027 reach goals"): then it is a new one."""
    parts = idea_parts(words)
    if parts is None:
        return None
    bar = "| " if intake.REF.fullmatch(parts[0].split()[0].lower()) else ""
    return f"/idea {bar}{parts[0]} | {parts[1]}"


def _in_own_words(text: str) -> Understood | None:
    """The /idea for a message that tells an idea. What follows "I have an idea for" is kept word
    for word: line breaks, project names and the full stops too, which the rules take out."""
    text = _FILLER.sub("", text.strip(), count=1)
    # "idea 3fa2c1 money ...": about one that is there. known_idea in bot.py looks whether it is. Said
    # any other way ("an idea for 2027 reach goals") it is a new one
    about = re.fullmatch(r"idea\s+(.+)", text, re.IGNORECASE | re.DOTALL)
    if about and intake.names_an_idea(about.group(1), intake.REF_NO_WORD):
        return Understood(ASK, f"/idea {about.group(1)}")
    m = _IDEA.fullmatch(text)
    command = idea_command(m.group("rest").strip(" \t\r\n,:;")) if m else None
    return Understood(ASK, command) if command else None


def looks_like_request(text: str, keys: frozenset[str], aliases: dict[str, str] | None = None) -> bool:
    """Whether a text no rule matched may still be a request: it starts like one or names a
    project. Only then is the local model asked; everything else goes straight to Hermes."""
    said = tidy(with_keys(text, aliases or {}))
    if not said or len(said) > 600:
        return False
    if REQUEST_WORDS.match(said):
        return True
    return any(word.strip(",.:;!?'\"").upper() in keys for word in said.split())


# ── Checking a command that came from the local model ──────────────

def check_command(command: str, keys: frozenset[str], commands: frozenset[str]) -> Understood | None:
    """The model's answer as a RUN or ASK, if it is one command this module would also have
    made: a command it may map to, with a project key that exists where one is needed. Anything
    else is None (and the message goes to Hermes)."""
    command = _one_line(command or "").strip("`\"' ")
    if not command.startswith("/") or "\n" in command:
        return None
    parts = command.split(maxsplit=2)
    name = parts[0][1:].lower()
    # The command as the bot has it: /Shutdown is /shutdown
    command = f"/{name}{command[len(parts[0]):]}"
    if not re.fullmatch(r"[a-z]{2,20}", name) or name not in commands:
        return None
    if name in TYPED_ONLY:
        return Understood(REFUSE, reply=TYPED_ONLY_REPLY.format(name=name))
    args = parts[1:]
    if name == "weekly" and [word.lower() for word in args] == ["review"]:
        return Understood(RUN, "/weekly review")
    if name in READ_ONLY:
        return Understood(RUN, f"/{name}") if not args else None
    if name in READ_ONLY_KEYED:
        if len(args) == 1 and (key := _key_in(args[0], keys)):
            return Understood(RUN, f"/{name} {key}")
        return None
    if name in READ_ONLY_BARE and not args:
        return Understood(RUN, f"/{name}")
    if name == "bought" and args[0].lower() == "shared":  # for no project
        return Understood(ASK if len(args) == 2 else RUN, " ".join(("/bought shared", *args[1:])))
    if name in ("task", "note", "decide", "friction", "bought") and len(args) == 1:  # what the project has of them
        return Understood(RUN, f"/{name} {key}") if (key := _key_in(args[0], keys)) else None
    if name == "forge" and args[:1] == ["status"] and len(args) == 1:
        return Understood(RUN, "/forge status")
    if name not in CHANGES:
        return None
    if name == "decide" and len(args) == 2:
        if _DECISION_READ.fullmatch(args[1]):
            return Understood(RUN, f"/decide {key} {args[1]}") if (key := _key_in(args[0], keys)) else None
        if not _HAS_WHY.search(args[1]):
            return None
    if name in ("task", "note", "forge", "decide", "friction", "bought"):
        if len(args) < 2 or not (key := _key_in(args[0], keys)) or args[0].lower() in (
                "status", "cancel", "lite", "grok", "hide", "unhide"):
            return None
        return Understood(ASK, f"/{name} {key} {args[1]}")
    if name == "mode":
        if len(args) < 1 or args[0].lower() not in ("normal", "quiet", "covert", "high"):
            return None
        return Understood(ASK, f"/mode {args[0].lower()}")
    if name == "gpu":
        words = " ".join(args).split()
        level = words[0].lower() if words else ""
        if level == "clear" and len(words) == 1:
            return Understood(ASK, "/gpu clear")
        if level not in ("gaming", "using") or len(words) > 2:
            return None
        if len(words) == 2:  # the hours, as the rules give them: a whole number, 1 to 24
            if not re.fullmatch(r"\d{1,2}", words[1]) or not 1 <= int(words[1]) <= MAX_GPU_HOURS:
                return None
            return Understood(ASK, f"/gpu {level} {int(words[1])}")
        return Understood(ASK, f"/gpu {level}")
    if name == "idea":
        return Understood(ASK, "/idea " + _idea_text(" ".join(args))) if args else None
    if name == "build" and len(args) > 1 and args[1].lower().split()[:1] == ["approve"]:
        return None  # a decision: only ever typed
    if name in ("scout", "build"):
        return Understood(ASK, command) if args else None
    # pause [reason], resume, shutdown, reboot, new
    if name in ("resume", "new") and args:
        return None
    return Understood(ASK, command)
