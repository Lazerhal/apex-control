"""What Austin says about Ventures' drafts (src/ventures/drafts.py): in the notice of a new one, and on
/ventures. Only the words: bot.py asks the API and sends them."""

USAGE = ("Usage:\n/ventures — the drafts that wait for you, and those ready to copy\n"
         "/ventures <A-n> — one draft, its words in a message of their own to copy\n"
         "/ventures <A-n> edit <new words> — change what it says while it waits\n"
         "/ventures <A-n> subject <new subject> — the same for an email's subject")
SHOWN = 10        # of each kind in the list
NOTICE_CHARS = 3_000  # of a draft in its notice. Hunter approves the words, so they are not cut sooner
WORDS = {"waiting": "waits for your OK", "ready": "approved, ready to copy", "posted": "you posted it",
         "rejected": "turned down", "failed": "went wrong", "ended": "expired or withdrawn"}


def is_draft(req: dict) -> bool:
    """Whether an approval request, as the API gives it, is a Ventures draft."""
    return (str(req.get("type")).startswith("outreach.")
            and isinstance((req.get("proposed_action") or {}).get("draft"), dict))


def in_notice(req: dict) -> str:
    """The description of a draft's request for its notice: whole, or cut with where the rest is."""
    text = (req.get("description") or "").strip()
    if req["proposed_action"]["draft"].get("private"):  # the API says only that it is there
        return f"{text}\nOr here in Telegram: /ventures {req['key']}"
    if len(text) <= NOTICE_CHARS:
        return text
    return f"{text[:NOTICE_CHARS].rstrip()}…\n\nThere is more. Read all of it first: /ventures {req['key']}"


def approved(req: dict) -> str:
    """After /approve: where the words are."""
    after = str(req.get("description") or "").rsplit("\n", 1)[-1]  # as describe() ends it
    # An older notice still shows the first ones
    if req["proposed_action"]["draft"].get("version", 1) > 1:
        after = f"These are the words as you changed them. {after}"
    return f"{after}\n/ventures {req['key']} gives you the words."


def _line(draft: dict) -> str:
    # A private one's words are shown only when he asks for that one
    said = "" if draft["private"] else " ".join((draft["subject"] or draft["text"]).split())
    return (f"{draft['key']} {draft['role_name']}: {draft['kind_name']}"
            + (f" for {draft['project_key']}" if draft["project_key"] else "")
            + (f"\n  {said[:100].rstrip()}{'…' if len(said) > 100 else ''}" if said else ""))


def listed(drafts: list[dict]) -> str:
    lines = []
    for state, heading in (("waiting", "Waiting for you"), ("ready", "Ready to copy")):
        if found := [d for d in drafts if d["state"] == state]:
            lines += [f"{heading} ({len(found)}):", *(_line(d) for d in found[:SHOWN])]
            if len(found) > SHOWN:
                lines.append(f"… and {len(found) - SHOWN} more on the Ventures page")
            lines.append("")
    if not lines:
        return ("No drafts wait for you and none is ready to copy.\nVentures' roles file them as they have "
                "something to say. Nothing goes out without you.")
    return "\n".join([*lines, "/ventures A-n shows one · /approve A-n · /reject A-n <reason>"])


def one(draft: dict) -> tuple[str, str]:
    """A draft as two messages: what it is, and the words alone, to copy."""
    lines = [f"{draft['key']} {draft['role_name']}: {draft['kind_name']}"
             + (f" for {draft['project_key']}" if draft["project_key"] else "") + f", {WORDS[draft['state']]}",
             f"Where: {draft['where']}"]
    if draft["why"]:
        lines.append(f"Why: {draft['why']}")
    lines += [f"From {s['label']}" + (f": {s['text']}" if s["text"] and not draft["private"] else "") for s in draft["sources"]]
    if handed := draft["handed"]:
        lines.append(" ".join(filter(None, [handed["words"] and f"{handed['words']}:", handed["url"],
                                            handed["problem"]])))
    if draft["version"] > 1:
        lines.append("You changed its words.")
    if draft["subject"]:
        lines.append(f"Subject: {draft['subject']}")
    if draft["state"] == "waiting":
        lines += ["", f"/approve {draft['key']} · /reject {draft['key']} <reason>",
                  f"Other words: /ventures {draft['key']} edit <new words>", draft["after"]]
    return "\n".join(lines), draft["text"]
