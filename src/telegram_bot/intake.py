"""What Austin writes, and reads back, when it asks about an idea (src/idea_intake.py keeps it all).

A question's last line carries the idea's ref and the question's number, so an answer needs nothing
the bot remembers: it is a Telegram reply to the question, typed or as a voice memo, and works after
a restart too. A message that is no reply to a question is never taken as an answer.

Nothing here calls anything: the bot does the rest.
"""
import re

ANSWER_SHOWN = 400  # of one field, in a summary
_QUESTION = re.compile(r"\AQuestion (\d{1,3}) of \d{1,3} · idea ([0-9a-f]{6})\b")
REF = re.compile(r"[0-9a-f]{4,12}")
# In plain words: with a digit, or as long as the refs Austin shows. So not "cafe", and "facade" only
# because known_idea in bot.py takes it for a word when no idea has it
REF_SAID = re.compile(r"(?=.*\d|.{6})" + REF.pattern)
# As idea_intake.MOVED_ON
MOVED_ON = ("promoted", "archived", "rejected", "killed")
ASK, STOP = "ask", "stop"
# What /idea <ref> calls each field, in the order of idea_intake.FIELDS
WORDS = {"problem": "problem", "audience": "audience", "version": "first_version",
         "money": "earning", "limits": "constraints", "reach": "reach", "fit": "personal_fit"}

USAGE = (
    "Usage:\n/idea <your idea> — log an idea in your own words, e.g. /idea A calculator that works "
    "out coolant mixes for small shops\n"
    "/idea <title> | <description> — the same, with a title of its own\n"
    "I then ask about what it leaves out. Reply to a question to answer it, or reply skip or stop.\n"
    "/idea <ref> — what is known of an idea (/build lists the refs, and where each stands)\n"
    "/idea <ref> ask — ask me about what is still open\n"
    "/idea <ref> stop — no more questions\n"
    "/idea <ref> <word> <text> — set one part yourself. The words: " + ", ".join(WORDS))


def names_an_idea(text: str, ref: re.Pattern = re.compile(r"[0-9a-f]{6,12}")) -> bool:
    """Whether /idea's text reads as one about an idea that is there: a full ref, alone or with a
    word that goes after one."""
    words = text.lower().split(maxsplit=2)
    return bool(words) and ref.fullmatch(words[0]) is not None and (
        len(words) == 1 or words[1].rstrip(":,") in (ASK, STOP, *WORDS))


def _line(text) -> str:
    return " ".join(str(text or "").split())


def _cut(text: str, limit: int = ANSWER_SHOWN) -> str:
    text = _line(text)
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def question_text(item: dict) -> str:
    """The question as it is sent, from GET /api/ideas/intake/due. Its last line is the marker that
    question_replied_to() reads."""
    question = item["intake"]["question"]
    return (f"{_line(item['title'])}: {_line(question['text'])}\n\n"
            "Reply to this message to answer (typed or a voice memo), or reply skip or stop.\n"
            f"Question {question['number']} of {question['total']} · idea {item['ref']}")


def question_replied_to(message) -> tuple[str, int] | None:
    """(the idea's ref, the question's number) when the message is a reply to one of Austin's
    questions about an idea."""
    asked = getattr(message, "reply_to_message", None)
    if asked is None or not getattr(getattr(asked, "from_user", None), "is_bot", False):
        return None
    lines = (getattr(asked, "text", None) or "").splitlines()
    found = _QUESTION.match(lines[-1]) if len(lines) > 1 else None
    return (found.group(2), int(found.group(1))) if found else None


def fields_text(intake: dict, ref: str, asks: bool = True) -> str:
    """What is known, Hunter's words apart from the model's guesses. asks: say how to go on."""
    said = [f for f in intake["fields"] if f["source"] == "said"]
    guessed = [f for f in intake["fields"] if f["source"] == "guess"]
    empty = [f for f in intake["fields"] if not f["source"]]
    parts = []
    if said:
        parts.append("In your words:\n" + "\n".join(
            f"- {f['label']}: {_cut(f['value'])}" for f in said))
    if guessed:
        parts.append("Only guessed by the local model:\n" + "\n".join(
            f"- {f['label']}: {_cut(f['value'])}" for f in guessed))
    if empty:
        parts.append("Still open: " + ", ".join(f["label"].lower() for f in empty))
    if asks and (left := guessed + empty):
        # While questions are under way, ask is refused
        more = (f"/idea {ref} ask goes on with the questions, and " if intake["status"] == "done"
                else "")
        parts.append(f"{more}/idea {ref} {left[0]['word']} <text> sets one yourself (words: "
                     + ", ".join(f["word"] for f in left) + ").")
    return "\n\n".join(parts)


def summary_text(item: dict) -> str:
    """Sent once the questions are over."""
    start = "No more questions" if item["intake"]["stopped"] else "That's all I need"
    spec = ("The build spec was drafted before the questions were over, so it may miss your later "
            f"answers: /build {item['ref']} redo drafts it again with them.\n\n"
            if item["has_spec"] else "")
    ref = item["ref"]
    decide = "" if item["has_spec"] else (
        f"\n\nNext, yours to decide: /build {ref} asks for a build spec, /build {ref} backlog keeps it for "
        f"later, /build {ref} drop lets it go.")
    return (f"{start} about {_line(item['title'])} ({ref}). It is saved.\n\n"
            + spec + fields_text(item["intake"], ref) + decide)


def idea_text(idea: dict, ref: str) -> str:
    """/idea <ref>: the idea word for word, then its fields."""
    intake = idea.get("intake")
    text = f"{_line(idea['title'])} ({ref}, {idea['status']})\n\n{idea['raw_description'].strip()}\n\n"
    if intake is None:
        if idea["status"] in MOVED_ON:
            return text.rstrip()
        return text + f"I never asked about this one: /idea {ref} ask starts the questions."
    if idea["status"] in MOVED_ON:
        return text + fields_text(intake, ref, asks=False)
    if intake["status"] == "to_read":
        text += "The local model reads it now; then I ask about what it leaves out."
        known = any(f["value"] for f in intake["fields"])
        return text + ("\n\n" + fields_text(intake, ref, asks=False) if known else "")
    if question := intake["question"]:
        text += (f"Waiting for your answer to question {question['number']} of {question['total']}: "
                 f"{_line(question['text'])}\n\n")
    return text + fields_text(intake, ref)
