"""/lead: what Hunter asks the CRO role to draft (src/ventures/shop.py), from a Telegram message.

His own words and the other side's must never be mixed up: a price in his is one he gives, in theirs
it is only what they hope for. So what he pastes is theirs, and his own words count only where he says
that they are his."""
import re

# Telegram sends a text of more than 4,096 characters as several messages, each cut at a line or a space before
# that, and only the first is the command. So one that is nearly as long may be the first part of more
CUT_AT = 3_500  # as Telegram counts: an emoji is two

USAGE = ("A message for the machine shop, drafted on your PC for your OK:\n"
         "/lead reply <their message> — a reply to it\n"
         "/lead reply say <your words> — what you want to say, in one line, with their message on the next lines\n"
         "/lead followup <A-n> — a follow-up on a draft you approved, with \"say <your words>\" and what they wrote "
         "since like above, if any\n"
         "/lead new <business>: <your words> — a first message to a business\n"
         "Prices, dates and what the shop can do come only from your words and the shop's facts on the "
         "Ventures page. What you send here goes through Telegram; on the Ventures page it doesn't.")
TOO_LONG = ("Telegram cuts long messages, so I may not have all of this one and started nothing. "
            "Paste it on the Ventures page instead.")
NO_MESSAGE = "I have your words but not theirs. Put their message on the lines under yours, in the same message."


def _whose(text: str) -> dict:
    """Theirs, all but what stands on the first line after "say"."""
    if said := re.match(r"say:?[ \t]+([^\n]+)(.*)", text, re.IGNORECASE | re.DOTALL):
        return {"say": said[1].strip(), "theirs": said[2].strip()}
    return {"theirs": text}


def parse(text: str) -> dict | str:
    """What POST /api/ventures/shop/drafts takes, or what to tell him instead."""
    if len(text.encode("utf-16-le", "surrogatepass")) // 2 >= CUT_AT:
        return TOO_LONG
    verb, same_line, rest = re.match(r"\S*\s*(\S*)([ \t]*)(.*)", text.strip(), re.DOTALL).groups()
    verb, rest = verb.lower().rstrip(":"), rest.strip()
    if verb == "reply" and rest:
        # Only right after "reply", on its line: a message of theirs can begin with "say" too
        found = _whose(rest) if same_line else {"theirs": rest}
        return {"kind": "reply", **found} if found["theirs"] else NO_MESSAGE
    if verb == "followup" and (found := re.match(r"((?:a-?)?\d{1,9})(?!\S)([ \t]*)(.*)", rest, re.IGNORECASE | re.DOTALL)):
        said = found[3].strip()
        return {"kind": "followup", "follows": found[1], **(_whose(said) if found[2] else {"theirs": said})}
    if verb == "new":
        who, colon, say = rest.partition(":")
        # His words end with the line. What he pastes under them is the business's
        say, _, theirs = say.strip().partition("\n")
        if colon and who.strip() and say and "\n" not in who.strip():
            return {"kind": "intro", "who": " ".join(who.split()), "say": say.strip(), "theirs": theirs.strip()}
    return USAGE


def started(ask: dict) -> str:
    """Which words were taken as whose, without repeating theirs."""
    lines = [{"reply": "I'm drafting a reply.", "followup": f"I'm drafting a follow-up on {ask.get('follows')}.",
              "intro": "I'm drafting a first message."}[ask["kind"]]]
    if theirs := ask.get("theirs"):
        lines.append(f"Their message: {len(theirs)} characters.")
    lines.append(f"Your words: {ask['say']}" if ask.get("say") else
                 "No words of yours, so prices, dates and a yes stay open for you to fill in.")
    return "\n".join([*lines, "It comes as an approval request once it's written. That can take a few minutes."])
