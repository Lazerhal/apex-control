import asyncio
import logging
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from zoneinfo import ZoneInfo
from telegram import Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, TypeHandler,
    ContextTypes, filters
)
from src import approval_rules, log_safety
from src.telegram_bot import intake, lead, plain, sending, ventures
from src.config import get_settings
from src.forge_rules import CANCELLABLE_FROM_TELEGRAM, PROJECT_KEY_PATTERN
from src.grok_rules import MAX_DECIDED, LessonRefProblem, lesson_ids

logging.basicConfig(level=logging.INFO)
# httpx logs each request URL at INFO, and a Telegram Bot API URL holds the bot token
log_safety.install()
logger = logging.getLogger(__name__)

settings = get_settings()
OWNER_ID = int(settings.telegram_owner_chat_id)


def owner_only(func):
    """Decorator — silently drops anything that is not the owner in their private chat with the
    bot. The owner's messages in a group are dropped too: a reply there would be read by the
    whole group. A reply that times out is sent again (src/telegram_bot/sending.py)."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user, chat = update.effective_user, update.effective_chat
        if not user or user.id != OWNER_ID:
            logger.warning(f"Blocked message from non-owner: {user}")
            return
        if not chat or chat.id != OWNER_ID or chat.type != "private":
            logger.warning("Blocked owner message outside the owner's private chat (chat %s, type %s)",
                           getattr(chat, "id", None), getattr(chat, "type", None))
            return
        with sending.replying():
            return await func(update, context)
    return wrapper


@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "APEX Control Bot online.\n\n"
        "Any message that is not a command goes to Hermes, the local assistant. What you say to it "
        "stays on your PC (and in this chat).\n\n"
        "Plain words work too (\"what's on my calendar\", \"add a task to APX: ...\"), and so do "
        "voice memos, turned into words on your PC. I run what only reads; anything that changes "
        "something I show you first, and do it when you type yes.\n\n"
        "Send me a screenshot or a photo and I say what it shows, read on your PC. Write a question "
        "under it, or \"receipt\" to have its figures read and checked.\n\n"
        "Commands:\n"
        "/new — start a new conversation with Hermes\n"
        "/status — portfolio summary\n"
        "/projects — list projects\n"
        "/project <KEY> — one project and its unfinished tasks; add remove or restore to take it out of APEX "
        "or bring it back\n"
        "/task <KEY> <title> — add a task (without a title: the unfinished tasks)\n"
        "/note <KEY> <text> — add a note (without a text: the last notes)\n"
        "/decide <KEY> <what> because <why> — log a decision (without a text: the ones that stand)\n"
        "/summary <KEY> — last handoff, documents score and open tasks\n"
        "/missing <KEY> — what the project's documents still lack\n"
        "/idea <your idea> — log an idea; I ask about what it leaves out\n"
        "/idea <ref> — what is known of an idea; /idea <ref> ask goes on with the questions\n"
        "/build — where each idea stands; /build <ref> goes on with one, from a spec to its first build\n"
        "/recommend [KEY] — open findings; /recommend <ref> <status> marks one\n"
        "/weekly review — the last weekly review Oracle wrote\n"
        "/weekly [days] — what happened in the last 7 days\n"
        "/friction [KEY] — what keeps getting in the way; /friction <KEY> <text> logs something\n"
        "/costs — costs and income, last 30 days\n"
        "/bought <KEY> <amount> <shop> — book something bought once (without an amount: the last ones)\n"
        "/forge <KEY> <request> — queue a Forge change request\n"
        "/forge lite <KEY> <request> — the same, built by Nemotron instead of Claude (small jobs, public repos)\n"
        "/forge grok <KEY> <request> — the same, built by Grok (a trial, APX only); /forge grok shows how it goes\n"
        "/forge status — the last 5 change requests\n"
        "/forge cancel <KEY-n> — cancel a queued or building request\n"
        "/forge hide <KEY-n> — take a finished request out of the lists (/forge unhide brings it back)\n"
        "/approvals — what is waiting for your yes or no\n"
        "/approve <A-n> [note] — approve a request\n"
        "/reject <A-n> [reason] — reject a request\n"
        "/confirm <A-n> <code> — finish approving an L3 request (within 60 seconds)\n"
        "/ventures — drafts of posts and emails for your OK; /ventures <A-n> gives you one to copy\n"
        "/lead reply <their message> — draft a message for the machine shop; /lead shows the other ways\n"
        "/promote <type> — move an action type up a level after a clean record\n"
        "/pause [reason] — no new builds, no overnight batch, nothing approved automatically\n"
        "/resume — go on after /pause\n"
        "/gpu — what runs on the GPU and what waits\n"
        "/gpu gaming [hours] [reason] — pause all GPU work (4 hours unless you say)\n"
        "/gpu using [hours] [reason] — pause batch work, your own questions still run\n"
        "/gpu clear — let GPU work go on\n"
        "/mode — the machine modes and the last one switched to\n"
        "/mode normal|quiet|covert|high [reason] — switch the PC's mode (you approve it)\n"
        "/fans — how each fan profile does, and what to change in it\n"
        "/fans done|skip <mode> — you made the change, or won't\n"
        "/shutdown [reason] — shut the PC down (you approve, then confirm a code)\n"
        "/reboot [reason] — restart the PC (you approve, then confirm a code)\n"
        "/ups — the UPS, a power outage and the last power events\n"
        "/ups cancel — stop the safe shutdown after a power loss\n"
        "/grok — the repos Grok reviews and the lessons waiting for your OK; /grok help for more\n"
        "/scout <question> — research a question on the web\n"
        "/scout private <question> — offline: the local model only, no search\n"
        "/scout live <question> — Grok, with live web and X search\n"
        "/scout growth <KEY> — where a live project's audience is\n"
        "/scout competitors <KEY> — what its competitors offer, ask and changed\n"
        "/today — today's and tomorrow's calendar events\n"
        "/inbox — the 10 newest emails (read-only)\n"
        "/brief — the morning brief now\n"
        "/help — show this message"
    )


@owner_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            summary_res = await client.get(
                "http://localhost:8001/api/dashboard/summary",
                headers={"X-Bot-Auth": settings.apex_internal_key},
                timeout=10
            )
            if summary_res.status_code != 200:
                await update.effective_message.reply_text("Could not reach APEX API.")
                return
            s = summary_res.json()
            proj = s["projects"]
            fin = s["financials"]
            tasks = s["tasks"]
            text = (
                f"APEX Portfolio Summary\n"
                f"{'='*28}\n"
                f"Projects: {proj['total']} total\n"
            )
            for stage, count in proj.get("by_stage", {}).items():
                text += f"  {stage}: {count}\n"
            text += (
                f"\nTasks: {tasks['open']} open, {tasks['critical']} critical\n"
                f"Ideas: {s['ideas']['new']} new\n"
                f"\nFinancials:\n"
                f"  Cost: ${fin['monthly_cost_usd']:.2f}/mo\n"
                f"  Revenue: ${fin['monthly_revenue_usd']:.2f}/mo\n"
                f"  P&L: ${fin['monthly_profit_usd']:.2f}/mo"
            )
            await update.effective_message.reply_text(text)
    except TelegramError:
        raise  # the reply failed, not what it says: it has been tried again already
    except Exception as e:
        logger.error(f"Status error: {e}")
        await update.effective_message.reply_text(f"Error fetching status: {e}")


@owner_only
async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                "http://localhost:8001/api/projects",
                headers={"X-Bot-Auth": settings.apex_internal_key},
                timeout=10
            )
            if res.status_code != 200:
                await update.effective_message.reply_text("Could not fetch projects.")
                return
            projects = res.json()
            lines = ["Active Projects\n" + "="*28]
            for p in projects:
                lines.append(
                    f"\n{p['name']} [{p['stage']}]\n"
                    f"  ID: {p['apex_id']}\n"
                    f"  Type: {p['type']}\n"
                    f"  Cost: ${p['monthly_cost_usd']}/mo"
                )
            await update.effective_message.reply_text("\n".join(lines))
    except TelegramError:
        raise  # the reply failed, not what it says: it has been tried again already
    except Exception as e:
        await update.effective_message.reply_text(f"Error: {e}")


COSTS_DAYS = 30


def dollars(value) -> str:
    """$1,234.50, or -$12.00."""
    value = float(value or 0)
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


def costs_text(body: dict) -> str:
    """/costs: what each project costs a month, its paid model calls and what came in over the
    last COSTS_DAYS days, then the totals and how each income source's last read went."""
    days = body["days"]
    lines = [f"Costs and income, last {days} days\n" + "=" * 28]
    total_month = 0.0
    for row in body["projects"]:
        # As on the Costs page: the larger of the docs' estimate and the fixed-price items
        month = max(row["monthly_cost_usd"] or 0, row["items_monthly_usd"] or 0)
        total_month += month
        income = row["income"]
        # As the Costs page's hasIncome: anything that came in or went back, in any currency
        has_income = any(income[k] for k in ("sales", "sales_usd", "refunds_usd", "fees_usd",
                                             "net_usd", "other_currency", "partly_refunded"))
        incomplete = row.get("model_paid_incomplete")
        if not (month or row["model_paid_usd"] or incomplete or has_income):
            continue
        label = row["project"]["key"] or row["project"]["apex_id"]
        parts = [f"costs {dollars(month)}/mo"]
        if row["model_paid_usd"] or incomplete:
            parts.append(f"models {dollars(row['model_paid_usd'])}"
                         + (" so far (not all read yet)" if incomplete else ""))
        if any(income[k] for k in ("sales", "sales_usd", "refunds_usd", "fees_usd", "net_usd")):
            parts.append(f"income {dollars(income['net_usd'])} net")
        if income["refunds_usd"]:
            # Signed: a refund or dispute taken back (a reversal) counts the other way
            parts.append(f"refunds and disputes {dollars(income['refunds_usd'])}")
        if income["other_currency"]:
            parts.append(f"{income['other_currency']} in another currency")
        lines.append(f"  {label} {row['project']['name']}: " + ", ".join(parts))
    totals = body["totals"]
    income = totals["income"]
    lines.append(f"\nCosts: {dollars(total_month)}/mo ({dollars(total_month * 12)}/yr)")
    lines.append(f"Paid to models: {dollars(totals['model_paid_usd'])}"
                 + (" so far (not all read yet)" if totals.get("model_paid_incomplete") else ""))
    lines.append(f"Income: {dollars(income['sales_usd'])} from {income['sales']} "
                 f"{'sale' if income['sales'] == 1 else 'sales'}, "
                 f"refunds and disputes {dollars(income['refunds_usd'])}, "
                 f"fees {dollars(income['fees_usd'])}, "
                 f"{dollars(income['net_usd'])} net")
    shared = totals["shared_income"]
    if any(shared[k] for k in ("sales", "sales_usd", "refunds_usd", "fees_usd", "net_usd")):
        lines.append(f"  of which shared (no project): {dollars(shared['net_usd'])}")
    if shared["other_currency"]:
        lines.append(f"  {shared['other_currency']} shared (no project) in another currency")
    if income["other_currency"]:
        lines.append(f"  {income['other_currency']} in another currency, not added in")
    if income["partly_refunded"]:
        lines.append(f"  {income['partly_refunded']} partly refunded on Gumroad, amount unknown")
    sources = body.get("income_sources") or []
    if not sources:
        lines.append("Stripe and Gumroad are not read yet: no LEDGER_ key is set")
    elif not any(s["configured"] for s in sources):
        lines.append("No LEDGER_ key is set now: what was read before still counts")
    for source in sources:
        if not source["configured"]:
            # As the Costs page: its key was taken out, what it read still counts
            last = source["last_ok_at"]
            state = "key taken out" + (f", last read {last[:10]}" if last else ", never read")
        elif source["last_ok_at"] is None and source["error"] is None:
            state = "not read yet"
        elif source["error"] and (source["last_ok_at"] is None
                                  or source["last_run_at"] != source["last_ok_at"]):
            state = f"last read failed: {source['error']}"
        else:
            state = source["error"] or "read"
            state += f" ({source['last_read']} records)" if source["last_read"] is not None else ""
        lines.append(f"{source['name']}: {state}")
    return "\n".join(lines)


BUDGET_SHOWN_FROM = 50  # percent


def budgets_text(body: dict) -> str:
    """/costs' credit watchdog part: each project past half of its model budget (or whose spend
    isn't all read, so it could be), and the first cheaper model to try for it."""
    lines = [f"\nModel budgets, last {body['days']} days"]
    for row in body["projects"]:
        if row["percent"] is None or (row["percent"] < BUDGET_SHOWN_FROM
                                      and not row["incomplete"]):
            continue
        label = (row["project"]["key"] or row["project"]["apex_id"]) if row["project"] else "shared"
        lines.append(f"  {label}: {dollars(row['paid_usd'])} of {dollars(row['budget_usd'])} "
                     f"({row['percent']}%)" + (" so far (not all read yet)" if row["incomplete"]
                                               else ""))
        for model in row["models"]:
            if model["source"] != "plan" and model["routes"]:
                route = model["routes"][0]
                lines.append(f"    try {route['model']} for {model['model']}: about "
                             f"{dollars(route['saves_usd'])} less a month"
                             + (f" ({route['note']})" if route["note"] else ""))
                break
    if len(lines) == 1:
        unwatched = any(row["percent"] is None for row in body["projects"])
        lines.append(f"  every project {'with a budget ' if unwatched else ''}is under "
                     f"{BUDGET_SHOWN_FROM}% of {'it' if unwatched else 'its budget'}")
    return "\n".join(lines)


def token_count(n) -> str:
    """12.3M, 450k, 980."""
    n = int(n or 0)
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + unit
    return str(n)


def tokens_text(body: dict) -> str:
    """/costs' Claude Code part: its tokens from the session logs and the live metrics, then the
    projects that used the most."""
    days, totals = body["days"], body["totals"]
    logs, live = totals["logs"], totals["live"]
    lines = [f"\nClaude Code tokens, last {days} days"]
    if not (logs["total"] or live["total"]):
        lines.append("  none counted yet" + (
            "" if body["logs_state"]["on"] or body["live_state"]["on"]
            else ": the session logs and the live metrics are both off"))
        return "\n".join(lines)

    def kinds(t: dict) -> str:
        return (f"{token_count(t['total'])} ({token_count(t['input'])} in, "
                f"{token_count(t['output'])} out, {token_count(t['cache_read'])} cache read, "
                f"{token_count(t['cache_creation'])} cache write)")
    lines.append(f"  From the logs: {kinds(logs)}" if logs["total"] else "  From the logs: none")
    lines.append(f"  Live: {kinds(live)}" if live["total"] else "  Live: none")
    for row in body["projects"][:5]:
        label = (row["project"]["key"] or row["project"]["apex_id"]) if row["project"] \
            else "no project"
        size = max(row["logs"]["total"], row["live"]["total"])
        lines.append(f"  {label}: {token_count(size)} in {row['sessions']} "
                     f"{'session' if row['sessions'] == 1 else 'sessions'}")
    check = body["check"]
    if check["differ"]:
        lines.append(f"  {check['differ']} {'session differs' if check['differ'] == 1 else 'sessions differ'} "
                     "between the two sources (Costs page)")
    return "\n".join(lines)


@owner_only
async def cmd_costs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        reply = costs_text(await api_json("GET", f"/api/costs?days={COSTS_DAYS}", "read costs"))
    except ApiProblem as e:
        reply = str(e)
    except (KeyError, TypeError, ValueError):
        logger.exception("Could not read the costs")
        reply = "Could not read the APEX API's answer."
    else:
        # Calls of their own: the costs still go out if one of these parts can't be read
        try:
            reply += "\n" + budgets_text(await api_json(
                "GET", "/api/costs/watchdog", "read the model budgets"))
        except ApiProblem as e:
            reply += f"\n\nModel budgets: {e}"
        except (KeyError, TypeError, ValueError):
            logger.exception("Could not read the model budgets")
            reply += "\n\nModel budgets: could not read the APEX API's answer."
        try:
            reply += "\n" + tokens_text(await api_json(
                "GET", f"/api/costs/claude-code?days={COSTS_DAYS}", "read Claude Code tokens"))
        except ApiProblem as e:
            reply += f"\n\nClaude Code tokens: {e}"
        except (KeyError, TypeError, ValueError):
            logger.exception("Could not read the Claude Code tokens")
            reply += "\n\nClaude Code tokens: could not read the APEX API's answer."
        try:
            bought = await api_json("GET", f"/api/ledger/purchases?days={COSTS_DAYS}",
                                    "read what was bought")
            if bought["count"]:
                reply += "\n\n" + bought_total(bought)
        except ApiProblem as e:
            reply += f"\n\nBought once: {e}"
        except (KeyError, TypeError, ValueError):
            logger.exception("Could not read the purchases")
            reply += "\n\nBought once: could not read the APEX API's answer."
    # Many projects can make it longer than one Telegram message
    for piece in split_message(reply):
        await update.effective_message.reply_text(piece)


@owner_only
async def cmd_idea(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A new idea, kept word for word, or /idea <ref> [ask|stop|<word> <text>] for one that is
    there (src/idea_intake.py)."""
    message = update.effective_message
    # The whole message, not context.args: the idea keeps its line breaks
    text = (message.text or "").split(maxsplit=1)[1:]
    text = text[0].strip() if text else ""
    try:
        reply = await known_idea(update, text)
        if reply is None and (parts := plain.idea_parts(text)) is None:
            reply = intake.USAGE
        elif reply is None:
            reply = NOT_ADDED_AGAIN if is_edit(update) else await new_idea(*parts)
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


async def new_idea(title: str, description: str) -> str:
    idea = await api_json("POST", "/api/ideas", "log the idea", json={
        "title": title, "raw_description": description, "source": "telegram", "ask": True})
    intake_wake.set()
    return (f"Idea logged ({short_ref(idea['id'])})\nTitle: {idea['title']}\n\n"
            "I read it on this PC now, then ask about what it leaves out, one question at a time.")


async def known_idea(update: Update, text: str) -> str | None:
    """The reply to /idea <ref> ..., or None when the text is a new idea. A first word such as
    "facade" reads as a ref too: it is one only if an idea has it and there is no bar, which makes it a
    title. Few ideas have a ref with letters only, so one that fits is rather that idea than chance: then
    a slip in the next word is said to be one, and never logged as an idea."""
    global asked_about_idea
    words = text.split(maxsplit=2)
    if not words or not intake.REF.fullmatch(words[0].lower()):
        return None
    action = words[1].lower().rstrip(":,") if len(words) > 1 else None
    is_word = not any(map(str.isdigit, words[0]))
    if is_word and "|" in text:
        return None
    try:
        idea = by_ref(await api_json("GET", "/api/ideas", "fetch the ideas"), words[0], "idea")
    except NoSuchRef:
        if action is None or intake.names_an_idea(text) and not is_word:
            raise
        return None
    except ManyHaveRef:
        if is_word and action not in (None, intake.ASK, intake.STOP, *intake.WORDS):
            return None  # it names no idea, so it is a word after all
        raise
    ref, path = short_ref(idea["id"]), f"/api/ideas/{idea['id']}/intake"
    if action is None:
        return intake.idea_text(idea, ref)
    if action not in (intake.ASK, intake.STOP, *intake.WORDS):
        new = " If that was a new idea, send it with a title: /idea <title> | <description>" if is_word else ""
        return (f"{words[0]} is the idea {one_line(idea['title'])}, and I don't know "
                f"\"{one_line(action, 40)}\". Nothing was changed.{new}\n\n{intake.USAGE}")
    if (action in intake.WORDS) != (len(words) == 3):
        return intake.USAGE
    if is_edit(update):
        return NOT_ADDED_AGAIN
    title = one_line(idea["title"])
    if action == intake.ASK:
        now = await api_json("POST", f"{path}/ask", "ask about the idea", check_first="")
        reply = f"I go on with the questions about {title}."
    elif action == intake.STOP:
        now = await api_json("POST", f"{path}/stop", "stop the questions", check_first="")
        reply = f"OK, no more questions about {title}."
    else:
        done = await api_json("POST", f"{path}/field", "keep that", check_first="",
                              json={"field": intake.WORDS[action], "value": words[2],
                                    "message": message_id_of(update.effective_message)})
        now = done["intake"]
        label = next(f["label"] for f in now["fields"] if f["word"] == action)
        reply = f"Kept for {title}. {label}: {words[2]}" + was_text(done["was"])
    if asked_about_idea and asked_about_idea.idea_id == idea["id"] and not now["question"]:
        asked_about_idea = None  # its questions are over: what he says next is no lost answer
    intake_wake.set()
    return reply


def message_id_of(message) -> int | None:
    found = getattr(message, "message_id", None)
    return found if isinstance(found, int) else None


def was_text(was: str | None) -> str:
    return f"\n\nIt was: {was}" if was else ""


# Set when Austin may have something to ask or tell about an idea, so intake_watch looks at once
intake_wake = asyncio.Event()
INTAKE_POLL_SECONDS = 15
# The API's worst case for reading an idea: the wait for the GPU, then the model's own limit
INTAKE_READ_TIMEOUT = 270
INTAKE_READ_AGAIN_SECONDS = 60  # after a read the API gave no answer for
INTAKE_HINT_SECONDS = 15 * 60
# After a send whose answer was lost, the wait before the next one: it may have arrived, so it is
# repeated seldom, but a question that never came would leave the idea waiting for good
INTAKE_SEND_AGAIN_SECONDS = (60, 600, 3600)


@dataclass(frozen=True)
class AskedAbout:
    at: float  # _monotonic
    idea_id: str
    title: str
    message: int | None  # the question's id in Telegram, where ids only go up


# Austin's last question about an idea, while nothing he sent since answered it or got the hint
asked_about_idea: AskedAbout | None = None


async def intake_reply(message, text: str) -> bool:
    """Whether the message was a reply to one of Austin's questions about an idea, and then kept
    (or refused, with why). Only a Telegram reply to the question counts, so no other message is
    ever taken for an answer."""
    global asked_about_idea, last_command_id
    if (question := intake.question_replied_to(message)) is None:
        return False
    # Like a command, it means the owner moved on: a yes after it runs nothing asked before
    sent_in = message_id_of(message)
    if sent_in is not None and (last_command_id is None or sent_in > last_command_id):
        last_command_id = sent_in
    asked_about_idea = None
    ref, number = question
    try:
        done = await api_json("POST", "/api/ideas/intake/reply", "keep that answer",
                              check_first=" Reply to the question once more.",
                              json={"ref": ref, "number": number, "text": text,
                                    "message": sent_in})
    except ApiProblem as e:
        await message.reply_text(str(e))
        return True
    label = done["label"]
    reply = {"changed": f"Kept. {label}: {one_line(text, intake.ANSWER_SHOWN)}" + was_text(done["was"]),
             "older": f"You sent something newer about this ({label.lower()}), so I kept that.",
             "unchanged": f"Nothing to change: that question ({label.lower()}) is over already."
             }.get(done["what"])
    if done["last"]:
        reply = "That was the last question. I put it together now."
    if reply:  # else the next question, or the summary, is the answer
        for piece in split_message(reply):
            await message.reply_text(piece, disable_web_page_preview=True)
    intake_wake.set()
    return True


async def intake_hint(message, text: str) -> None:
    """Says once that an answer has to be a reply, when what looks like one came as an ordinary
    message soon after a question. The message itself goes where it always goes."""
    global asked_about_idea
    if asked_about_idea is None or text.rstrip().endswith("?"):
        return
    if getattr(message, "reply_to_message", None) is not None:
        return  # a reply to something else, so he knows how
    sent_in = message_id_of(message)
    if None not in (sent_in, asked_about_idea.message) and sent_in < asked_about_idea.message:
        return  # sent before the question, and waited for Hermes: no answer to it
    asked, asked_about_idea = asked_about_idea, None
    if _monotonic() - asked.at < INTAKE_HINT_SECONDS:
        await message.reply_text(
            f"This goes to Hermes. If it was your answer about {one_line(asked.title)}, reply to my "
            "question's message with it: only then do I keep it.")


class IntakeWatch:
    """What intake_watch keeps between looks. The questions themselves are the API's to keep."""

    def __init__(self):
        self.reading: asyncio.Task | None = None  # one idea is read at a time
        self.read_after: dict[str, float] = {}    # by idea: no read until then (_monotonic)
        # Sent, but the API did not record it yet: never sent again by this process
        # (the idea's id, "number" or "round", which one)
        self.unrecorded: set[tuple[str, str, int]] = set()
        # Sends whose answer was lost: how many, and no other until then (_monotonic)
        self.unconfirmed: dict[tuple[str, str, int], tuple[int, float]] = {}
        # What Telegram won't take, whatever it is about them: /idea <ref> still shows it
        self.refused: set[tuple[str, str, int]] = set()


async def intake_once(bot, watch: IntakeWatch) -> None:
    """Does what is due for each idea: has it read, sends its question or its summary."""
    global asked_about_idea
    for key in list(watch.unrecorded):
        await intake_sent(watch, key)
    for item in await api_json("GET", "/api/ideas/intake/due", "look at the ideas"):
        if item["what"] == "read":
            if ((watch.reading is None or watch.reading.done())
                    and _monotonic() >= watch.read_after.get(item["idea_id"], 0)):
                # Apart, so that a read of some minutes holds up no other idea's questions
                watch.reading = asyncio.create_task(intake_read(watch, item["idea_id"]))
            continue
        asks = item["what"] == "question"
        key = ((item["idea_id"], "number", item["intake"]["question"]["number"]) if asks
               else (item["idea_id"], "round", item["round"]))
        lost, not_before = watch.unconfirmed.get(key, (0, 0))
        if key in watch.unrecorded or key in watch.refused or lost and _monotonic() < not_before:
            continue
        text = intake.question_text(item) if asks else intake.summary_text(item)
        try:
            for piece in split_message(text):
                sent = await bot.send_message(chat_id=OWNER_ID, text=piece,
                                              disable_web_page_preview=True)
        except BadRequest as e:
            logger.error("Idea %s: Telegram refused the %s (%s)", item["ref"], item["what"], e)
            watch.refused.add(key)
            continue
        except TelegramError as e:  # not reachable: tried again on the next look
            logger.warning("Idea %s: %s not sent (%s)", item["ref"], item["what"], type(e).__name__)
            if sending.may_have_arrived(e):
                waits = INTAKE_SEND_AGAIN_SECONDS
                watch.unconfirmed[key] = (lost + 1, _monotonic() + waits[min(lost, len(waits) - 1)])
            return
        watch.unconfirmed.pop(key, None)
        watch.unrecorded.add(key)
        if asks:
            asked_about_idea = AskedAbout(_monotonic(), item["idea_id"], item["title"],
                                          message_id_of(sent))
        await intake_sent(watch, key)


async def intake_sent(watch: IntakeWatch, key: tuple[str, str, int]) -> None:
    """Has the API record that it went out, or leaves it for the next look."""
    idea_id, what, which = key
    try:
        await api_json("POST", f"/api/ideas/{idea_id}/intake/sent", "record the question",
                       json={what: which})
    except ApiProblem as e:
        if "(404)" not in str(e):  # a deleted idea is asked about no more
            return
    watch.unrecorded.discard(key)


async def intake_read(watch: IntakeWatch, idea_id: str) -> None:
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/ideas/{idea_id}/intake/read",
                                    headers=_api_headers(), timeout=INTAKE_READ_TIMEOUT)
        # 404 or 409: deleted, or stopped meanwhile, so there is nothing to try again
        failed = res.status_code >= 400 and res.status_code not in (404, 409) and res.status_code
    except Exception as e:
        failed = type(e).__name__
    if failed:
        logger.warning("Idea intake: no reading (%s); trying again later", failed)
        watch.read_after[idea_id] = _monotonic() + INTAKE_READ_AGAIN_SECONDS
    else:
        watch.read_after.pop(idea_id, None)
        intake_wake.set()


async def intake_watch(bot, interval: float = INTAKE_POLL_SECONDS):
    watch = IntakeWatch()
    try:
        while True:
            intake_wake.clear()
            try:
                await intake_once(bot, watch)
            except Exception as e:
                logger.warning("Idea intake: poll failed (%s)", type(e).__name__)
            try:
                await asyncio.wait_for(intake_wake.wait(), interval)
            except TimeoutError:
                pass
    finally:
        if watch.reading:
            watch.reading.cancel()


# ── Forge ─────────────────────────────────────────────────────────

API_URL = "http://localhost:8001"
FORGE_USAGE = (
    "Usage:\n"
    "/forge <KEY> <request> — queue a change request, e.g. /forge APX Add a health check\n"
    "/forge lite <KEY> <request> — the same, built by Nemotron instead of Claude: docs, tests and "
    "small fixes on public repos\n"
    "/forge grok <KEY> <request> — the same, built by Grok (a trial, APX only)\n"
    "/forge grok — how the Grok trial is going\n"
    "/forge status — the last 5 change requests\n"
    "/forge cancel <KEY-n> — cancel a queued or building request, e.g. /forge cancel APX-12\n"
    "/forge hide <KEY-n> — take a finished request out of the lists and counts; nothing is "
    "deleted, and /forge unhide <KEY-n> brings it back"
)
# /forge lite and /forge grok: the model that builds, and its name in the reply
FORGE_LANES = {"lite": ("nemotron", "Forge Lite"), "grok": ("grok", "Grok")}
CR_KEY_PATTERN = PROJECT_KEY_PATTERN.strip("^$") + r"-\d{1,9}"  # APX-12
# Status changes Hunter hears about, and how often the bot looks for them
FORGE_NOTIFY = frozenset({"building", "review", "failed"})
FORGE_POLL_SECONDS = 15
FORGE_EVENT_WINDOW = 100
MAX_REASON = 500
# A notice that keeps failing (e.g. Telegram refuses its text) is given up after this many
# polls, so it cannot hold back the ones after it for long
MAX_NOTIFY_ATTEMPTS = 20
APPROVAL_PAGE = 100  # waiting requests read per page by the notice watch
RECORD_AT_STOP_SECONDS = 5


def _api_headers() -> dict:
    return {"X-Bot-Auth": settings.apex_internal_key}


def _detail(res) -> str:
    try:
        body = res.json()
    except ValueError:
        return ""
    return str(body.get("detail", "")) if isinstance(body, dict) else ""


@owner_only
async def cmd_forge(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    message = update.effective_message  # also an edited /forge message
    # The whole message, not context.args: the request keeps its line breaks
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) == 2 and parts[1].lower() == "status":
        return await forge_status(update)
    if len(parts) >= 2 and parts[1].lower() == "cancel":
        return await forge_cancel(update, parts[2].strip() if len(parts) == 3 else "")
    if len(parts) >= 2 and parts[1].lower() in ("hide", "unhide"):
        return await forge_hide(update, parts[1].lower(), parts[2].strip() if len(parts) == 3 else "")
    if len(parts) == 2 and parts[1].lower() == "grok":
        return await forge_grok_trial(update)
    # lite and grok name who builds it instead of Claude
    lane = parts[1].lower() if len(parts) >= 2 and parts[1].lower() in FORGE_LANES else None
    if lane:
        parts = [parts[0], *(parts[2].split(maxsplit=1) if len(parts) == 3 else [])]
    if len(parts) < 3 or not parts[2].strip():
        await message.reply_text(FORGE_USAGE)
        return
    key, request = parts[1].upper(), parts[2].strip()
    if not re.fullmatch(PROJECT_KEY_PATTERN, key):
        await message.reply_text(f"Unknown project key {key}.\n\n{FORGE_USAGE}")
        return
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/change-requests", headers=_api_headers(),
                                    json={"project": key, "text": request,
                                          **({"model": FORGE_LANES[lane][0]} if lane else {})}, timeout=10)
    except Exception as e:
        logger.error("Forge request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code == 201:
        await message.reply_text(f"{res.json()['key']} queued" + (f" for {FORGE_LANES[lane][1]}" if lane else ""))
    elif res.status_code == 404:
        await message.reply_text(f"Unknown project key {key}.\n\n{FORGE_USAGE}")
    else:
        await message.reply_text(
            f"Could not queue the request ({res.status_code}): {_detail(res)}".strip())


async def forge_cancel(update: Update, argument: str):
    """/forge cancel <KEY-n>: cancels a queued or building request through the API."""
    import httpx
    message = update.effective_message
    key = argument.upper()
    if not re.fullmatch(CR_KEY_PATTERN, key):
        await message.reply_text(f"Say which request to cancel, like APX-12.\n\n{FORGE_USAGE}")
        return
    try:
        async with httpx.AsyncClient() as client:
            found = await client.get(f"{API_URL}/api/change-requests/{key}", headers=_api_headers(),
                                     timeout=10)
            if found.status_code == 404:
                await message.reply_text(f"No change request {key}.")
                return
            if found.status_code != 200:
                await message.reply_text(f"Could not look up {key} ({found.status_code}).")
                return
            try:
                current = found.json()["status"]
            except (ValueError, KeyError, TypeError):
                logger.error("Forge cancel: unreadable answer for the lookup (%s)", found.status_code)
                await message.reply_text(f"Could not read the answer for {key} from the APEX API.")
                return
            if current not in CANCELLABLE_FROM_TELEGRAM:
                await message.reply_text(
                    f"{key} is {current}: only queued or building requests can be cancelled.")
                return
            # The API checks the status again with the request locked, so one that moved on
            # since the lookup (e.g. to review) is refused, not cancelled
            res = await client.post(f"{API_URL}/api/change-requests/{key}/cancel",
                                    params=[("only_from", s) for s in CANCELLABLE_FROM_TELEGRAM],
                                    headers=_api_headers(), timeout=10)
    except TelegramError:
        raise  # the reply failed, not what it says: it has been tried again already
    except Exception as e:
        logger.error("Forge cancel error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code == 200:
        try:
            await message.reply_text(f"{key} is now {res.json()['status']}")
        except (ValueError, KeyError, TypeError):
            await message.reply_text(f"{key} was cancelled, but the APEX API's answer could not be read.")
    elif res.status_code == 409:
        # It changed between the lookup and the cancel
        await message.reply_text(f"Could not cancel {key}: {_detail(res)}".strip())
    else:
        await message.reply_text(f"Could not cancel {key} ({res.status_code}): {_detail(res)}".strip())


def grok_trial_text(trial: dict) -> str:
    if not trial["jobs"]:
        return "No Grok jobs yet. Queue one with /forge grok APX <request>."
    by_itself = trial["merged"] - trial["merged_with_help"] - trial["merged_unknown"]
    lines = [f"Grok trial: {trial['finished']} of {trial['jobs']} jobs finished",
             f"Merged as Grok wrote it: {by_itself}",
             f"Merged after a fix or a second try: {trial['merged_with_help']}",
             f"Failed: {trial['failed']}, closed unmerged: {trial['closed']}"]
    if trial["merged_unknown"]:
        lines.append(f"Merged, could not check who fixed what: {trial['merged_unknown']}")
    lines.append(f"Waiting: {trial['waiting']}, in review: {trial['in_review']}")
    if trial["not_started"]:
        lines.append(f"Failed before Grok started, not counted: {trial['not_started']}")
    if trial["cut_off"]:
        lines.append(f"Cut off by a restart of the worker, not counted: {trial['cut_off']}")
    if trial["judged"]:
        lines.append(f"Rescued: {trial['rescued']} of {trial['judged']} (the trial stops above about 3 in 10)")
    used = trial["allowance_used"]
    measured = ("not measured yet" if used is None else
                f"about {used:g}% of a period for the {trial['allowance_jobs']} measured")
    lines.append(f"Allowance used: {measured}. "
                 f"Tokens: {trial['input_tokens'] + trial['output_tokens']:,} in {trial['runs']} runs")
    if trial["over_limit"]:
        lines.append("\nMore than 3 in 10 needed rescuing. The plan is to stop here and move it to after v1, if you agree.")
    return "\n".join(lines)


async def forge_grok_trial(update: Update):
    """/forge grok: how the trial of the Grok lane is going."""
    import httpx
    message = update.effective_message
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(f"{API_URL}/api/change-requests/grok-trial", headers=_api_headers(),
                                   timeout=10)
        text = (grok_trial_text(res.json()) if res.status_code == 200
                else f"Could not fetch the Grok trial ({res.status_code}).")
    except Exception as e:
        logger.error("Forge Grok trial error: %s", type(e).__name__)
        text = "Could not reach the APEX API."
    await message.reply_text(text)


async def forge_hide(update: Update, word: str, argument: str):
    """/forge hide <KEY-n> and /forge unhide <KEY-n>: the API checks that the request is over.
    Either is safe to send again, so an edited message is acted on too."""
    message = update.effective_message
    key = argument.upper()
    if not re.fullmatch(CR_KEY_PATTERN, key):
        await message.reply_text(f"Say which request to {word}, like APX-12.\n\n{FORGE_USAGE}")
        return
    try:
        await api_json("POST", f"/api/change-requests/{key}/{word}", f"{word} {key}", check_first="")
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(
        f"{key} is hidden from the lists and counts. /forge unhide {key} brings it back."
        if word == "hide" else f"{key} is back in the lists and counts.")


async def forge_status(update: Update):
    import httpx
    message = update.effective_message
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(f"{API_URL}/api/change-requests", headers=_api_headers(),
                                   params={"limit": 5}, timeout=10)
    except Exception as e:
        logger.error("Forge status error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code != 200:
        await message.reply_text(f"Could not fetch change requests ({res.status_code}).")
        return
    requests = res.json()
    if not requests:
        await message.reply_text("No change requests yet.")
        return
    lines = ["Last change requests"]
    for cr in requests:
        first = (cr["text"].strip().splitlines() or [""])[0]
        first = first if len(first) <= 60 else first[:57] + "..."
        lines.append(f"\n{cr['key']} — {cr['status']}\n  {first}")
        if cr.get("pr_url"):
            lines.append(f"  {cr['pr_url']}")
    await message.reply_text("\n".join(lines))


async def forge_notice(client, payload: dict) -> str:
    """The message for a request that moved to building, review or failed. The PR link and
    reason come from the event when it has them (as they were then), else from the request."""
    from src.forge_worker.runner import redact
    key, status = payload["key"], payload["to"]
    if status == "building":
        return f"{key} is building"
    detail = "pr_url" if status == "review" else "error"
    value = payload.get(detail)
    if not value:
        res = await client.get(f"{API_URL}/api/change-requests/{key}", headers=_api_headers(),
                               timeout=10)
        value = (res.json() if res.status_code == 200 else {}).get(detail)
    if status == "review":
        return f"{key} is in review: {value or '(no PR link recorded)'}"
    return f"{key} failed: {redact(value or 'no reason recorded')[:MAX_REASON]}"


class ForgeWatch:
    """What the Forge notifications have seen: events are sent once, oldest first."""

    def __init__(self, started: datetime | None = None):
        # Only events from before the bot started are skipped, even if the API is down at first
        self.started = started or datetime.now(timezone.utc)
        self.seen: set | None = None
        self.attempts: dict = {}


async def forge_notify_once(bot, watch: ForgeWatch) -> None:
    """Sends Hunter a message for each new status change to building, review or failed."""
    import httpx
    async with httpx.AsyncClient() as client:
        res = await client.get(f"{API_URL}/api/events", headers=_api_headers(), timeout=10,
                               params={"module": "forge", "kind": "change_request.status_changed",
                                       "limit": FORGE_EVENT_WINDOW})
        res.raise_for_status()
        events = res.json()
        if watch.seen is None:
            watch.seen = {e["id"] for e in events
                          if datetime.fromisoformat(e["created_at"]) < watch.started}
        for event in reversed(events):  # oldest first
            if event["id"] in watch.seen:
                continue
            payload = event.get("payload") or {}
            if payload.get("to") in FORGE_NOTIFY and payload.get("key"):
                try:
                    await bot.send_message(chat_id=OWNER_ID, text=await forge_notice(client, payload))
                except Exception as e:
                    tries = watch.attempts[event["id"]] = watch.attempts.get(event["id"], 0) + 1
                    if tries < MAX_NOTIFY_ATTEMPTS:
                        logger.warning("Forge notice for %s not sent (%s); trying again",
                                       payload["key"], type(e).__name__)
                        continue  # tried again next poll; the ones after it still go
                    logger.error("Forge notice for %s given up after %d tries (%s)",
                                 payload["key"], tries, type(e).__name__)
            watch.seen.add(event["id"])
            watch.attempts.pop(event["id"], None)
        window = {e["id"] for e in events}
        watch.seen &= window
        watch.attempts = {k: v for k, v in watch.attempts.items() if k in window}


async def forge_watch(bot, interval: float = FORGE_POLL_SECONDS):
    watch = ForgeWatch()
    while True:
        try:
            await forge_notify_once(bot, watch)
        except Exception as e:
            logger.warning("Forge notifications: poll failed (%s)", type(e).__name__)
        await asyncio.sleep(interval)


async def start_forge_watch(app: Application):
    app.bot_data["forge_watch"] = asyncio.create_task(forge_watch(app.bot))


async def stop_forge_watch(app: Application):
    if task := app.bot_data.get("forge_watch"):
        task.cancel()


async def start_background(app: Application):
    """The Forge, approval and Grok lesson notices, the questions about new ideas, and the morning
    brief if MORNING_BRIEF_TIME is set."""
    await start_forge_watch(app)
    app.bot_data["approval_watch"] = asyncio.create_task(approval_watch(app.bot))
    app.bot_data["lesson_watch"] = asyncio.create_task(lesson_watch(app.bot))
    app.bot_data["intake_watch"] = asyncio.create_task(intake_watch(app.bot))
    if settings.morning_brief_time:
        app.bot_data["morning_brief"] = asyncio.create_task(
            morning_brief_loop(app.bot, settings.morning_brief_time))
        logger.info("Morning brief at %s (%s)", settings.morning_brief_time, settings.apex_timezone)


async def stop_background(app: Application):
    await stop_forge_watch(app)
    if task := app.bot_data.get("approval_watch"):
        task.cancel()
        try:  # a notice being sent is recorded before the bot closes
            await task
        except asyncio.CancelledError:
            pass
    for name in ("lesson_watch", "intake_watch", "morning_brief"):
        if task := app.bot_data.get(name):
            task.cancel()
            try:  # it ends before the bot it sends with is closed
                await task
            except asyncio.CancelledError:
                pass


# ── Approvals: /approvals /approve /reject /confirm /pause /resume ─

APPROVE_USAGE = ("Usage:\n/approve <A-n> [note] — approve a request, e.g. /approve A-3\n"
                 "/approvals — what is waiting")
REJECT_USAGE = ("Usage:\n/reject <A-n> [reason] — reject a request, e.g. /reject A-3 not now\n"
                "/approvals — what is waiting")
CONFIRM_USAGE = ("Usage:\n/confirm <A-n> <code> — the code Austin sent when you approved, within "
                 "60 seconds, e.g. /confirm A-3 123456")
APPROVAL_REF = re.compile(r"^(?:A-?)?\d{1,9}$", re.IGNORECASE)
NOT_DECIDED_ON_EDIT = ("Edited messages are not acted on, so an old command never decides "
                       "anything. Send it as a new message.")
APPROVALS_SHOWN = 10
APPROVAL_DESCRIPTION_CHARS = 600
NOTE_LIMIT = 2000  # the API's limit for a note or reason
PAUSED_MEANS = ("The Forge worker starts no new builds, the overnight batch is skipped and nothing "
                "is approved automatically. Work already running finishes.")


def approval_ref(text: str) -> str | None:
    """A-12 from "a-12", "A12" or "12"; None if it is not a reference."""
    text = text.strip()
    if not APPROVAL_REF.fullmatch(text):
        return None
    return f"A-{int(re.sub(r'(?i)^a-?', '', text))}"


def decision_parts(update: Update) -> tuple[str | None, str]:
    """(the request's reference, the rest of the message) for /approve, /reject, /confirm."""
    parts = (update.effective_message.text or "").split(maxsplit=2)
    ref = approval_ref(parts[1]) if len(parts) >= 2 else None
    return ref, parts[2].strip() if len(parts) == 3 else ""


def when(iso: str | None) -> str:
    """A time from the API in APEX_TIMEZONE, like "Dec 21 3:05 PM"."""
    if not iso:
        return ""
    moment = datetime.fromisoformat(iso).astimezone(local_zone())
    return f"{moment:%b} {moment.day} {clock(moment)}"


def approval_line(req: dict) -> str:
    status = "" if req["status"] == "pending" else f", {req['status'].replace('_', ' ')}"
    return (f"{req['key']} [{req['level']}{status}] {one_line(req['title'])}"
            f" — from {one_line(req['requested_by'], 40)}")


def approval_notice(req: dict) -> str:
    """The message that tells Hunter about a new request."""
    heading = ("Suggestion" if req["level"] == "L1" else "Approval needed")
    lines = [f"{heading}: {req['key']} ({req['level']}, {one_line(req['type'], 50)})",
             one_line(req["title"], 200)]
    origin = f"From {one_line(req['requested_by'], 40)}"
    if req.get("project_key"):
        origin += f", project {req['project_key']}"
    lines.append(origin)
    description = (req.get("description") or "").strip()
    if ventures.is_draft(req):
        lines += ["", ventures.in_notice(req)]
    elif description:
        if len(description) > APPROVAL_DESCRIPTION_CHARS:
            description = description[:APPROVAL_DESCRIPTION_CHARS - 1].rstrip() + "…"
        lines += ["", description]
    lines.append("")
    if req.get("expires_at"):
        lines.append(f"Expires {when(req['expires_at'])}.")
    if req["level"] == "L3":
        lines.append("L3: approving asks for a code to /confirm within 60 seconds.")
    if req["level"] == "L1":
        lines.append("APEX only suggests this: you act on it yourself.")
        lines.append(f"/approve {req['key']} when seen · /reject {req['key']} <reason>")
    else:
        lines.append(f"/approve {req['key']} · /reject {req['key']} <reason>")
    return "\n".join(lines)


@owner_only
async def cmd_approvals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    try:
        waiting = await api_json("GET", "/api/approvals", "fetch the approvals",
                                 params={"status": "open", "limit": APPROVALS_SHOWN + 1})
        control = await api_json("GET", "/api/control", "check whether APEX is paused")
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    lines = []
    if control.get("paused"):
        reason = f" ({one_line(control['reason'])})" if control.get("reason") else ""
        lines += [f"APEX is paused{reason}. /resume to go on.", ""]
    if not waiting:
        lines.append("Nothing is waiting for approval.")
    else:
        count = str(len(waiting)) if len(waiting) <= APPROVALS_SHOWN else f"{APPROVALS_SHOWN}+"
        lines.append(f"Waiting for you ({count}):")
        lines += [approval_line(r) for r in waiting[:APPROVALS_SHOWN]]
        if len(waiting) > APPROVALS_SHOWN:
            lines.append("… and more on the dashboard's Approvals page")
        lines += ["", "/approve A-n · /reject A-n <reason>"]
    for piece in split_message("\n".join(lines)):
        await message.reply_text(piece, disable_web_page_preview=True)


@owner_only
async def cmd_approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    ref, note = decision_parts(update)
    if ref is None:
        await message.reply_text(APPROVE_USAGE)
        return
    try:
        req = await api_json("POST", f"/api/approvals/{ref}/approve", f"approve {ref}", owner=True,
                             json={"note": note[:NOTE_LIMIT]} if note else None)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    if req["status"] == "awaiting_confirm" and req.get("confirm_code"):
        await message.reply_text(
            f"{req['key']} is L3 (confirm, then execute): {one_line(req['title'])}\n"
            f"To approve it, send within 60 seconds:\n/confirm {req['key']} {req['confirm_code']}")
    elif req["level"] == "L1":
        await message.reply_text(f"{req['key']} marked as seen: {one_line(req['title'])}. "
                                 "APEX does not act on it; it is yours to do.")
    else:
        await message.reply_text(f"{req['key']} approved: {one_line(req['title'])}"
                                 + (f"\n{ventures.approved(req)}" if ventures.is_draft(req) else ""))


@owner_only
async def cmd_ventures(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ventures' drafts (src/ventures): the list, one with its words to copy, or other words for it."""
    message = update.effective_message
    words = (message.text or "").split(None, 3)  # the new words keep their line breaks
    replies = [ventures.USAGE]
    as_hunter = bool(settings.apex_owner_bot_key)  # without that key the private ones stay out
    try:
        ref = approval_ref(words[1]) if len(words) > 1 else None
        part = {"edit": "text", "subject": "subject"}.get(words[2].lower()) if len(words) == 4 else None
        if len(words) == 1:
            replies = [ventures.listed(await api_json("GET", "/api/ventures/drafts", "fetch the drafts",
                                                      owner=as_hunter))]
        elif ref and len(words) == 2:
            replies = [*ventures.one(await api_json("GET", f"/api/ventures/drafts/{ref}", "fetch the draft",
                                                    owner=as_hunter))]
        elif ref and part and is_edit(update):
            replies = [NOT_DECIDED_ON_EDIT]
        elif ref and part:
            draft = await api_json("PATCH", f"/api/ventures/drafts/{ref}", "change the draft", owner=True,
                                   json={part: words[3].strip()})
            replies = [f"{ref} has your words now and still waits. /ventures {ref} shows it · /approve {ref}"
                       if draft["version"] > 1 else f"{ref} says that already."]
    except ApiProblem as e:
        replies = [str(e)]
    for reply in replies:
        for piece in split_message(reply):
            await message.reply_text(piece, disable_web_page_preview=True)


@owner_only
async def cmd_lead(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A message for the machine shop, drafted by the local model (src/ventures/shop.py)."""
    message = update.effective_message
    try:
        if is_edit(update):
            reply = NOT_DECIDED_ON_EDIT
        elif isinstance(ask := lead.parse(message.text or ""), str):
            reply = ask
        else:
            await api_json("POST", "/api/ventures/shop/drafts", "start the draft", owner=True, json=ask,
                           check_first=" Look at /ventures in a few minutes before you send it again.")
            reply = lead.started(ask)
    except ApiProblem as e:
        reply = str(e)
    await message.reply_text(reply, disable_web_page_preview=True)


@owner_only
async def cmd_reject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    ref, reason = decision_parts(update)
    if ref is None:
        await message.reply_text(REJECT_USAGE)
        return
    try:
        req = await api_json("POST", f"/api/approvals/{ref}/reject", f"reject {ref}", owner=True,
                             json={"note": reason[:NOTE_LIMIT]} if reason else None)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(f"{req['key']} rejected: {one_line(req['title'])}")


@owner_only
async def cmd_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    ref, code = decision_parts(update)
    code = code.split()[0] if code else ""
    if ref is None or not code.isdigit():
        await message.reply_text(CONFIRM_USAGE)
        return
    try:
        req = await api_json("POST", f"/api/approvals/{ref}/confirm", f"confirm {ref}", owner=True,
                             json={"code": code})
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(f"{req['key']} approved: {one_line(req['title'])}")


@owner_only
async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    parts = (message.text or "").split(maxsplit=1)
    reason = parts[1].strip()[:500] if len(parts) == 2 else ""
    try:
        # Anyone signed in may pause, so without Austin's own key it still pauses, as the bot
        state = await api_json("POST", "/api/control/pause", "pause APEX",
                               owner=bool(settings.apex_owner_bot_key),
                               json={"reason": reason} if reason else None)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    first = "APEX paused." if state.get("changed") else "APEX was already paused."
    await message.reply_text(f"{first} {PAUSED_MEANS}\n/resume to go on.")


@owner_only
async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    try:
        state = await api_json("POST", "/api/control/resume", "resume APEX", owner=True)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text("APEX resumed: queued builds start again." if state.get("changed")
                             else "APEX was not paused.")


GPU_USAGE = ("Usage:\n/gpu — what runs on the GPU and what waits\n"
             "/gpu gaming [hours] [reason] — pause all GPU work, e.g. /gpu gaming 3 raid night\n"
             "/gpu using [hours] [reason] — pause batch work; your own questions still run\n"
             "/gpu clear — let GPU work go on")
GPU_LEVELS = {"gaming": "gaming", "using": "in_use"}
GPU_DEFAULT_HOURS = 4
GPU_MAX_HOURS = 24


def gpu_job_line(job: dict) -> str:
    line = f"- {one_line(job['name'], 60)} ({job['kind']}, {one_line(job['model'], 30)}, {job['seconds']}s)"
    return line + (f": waiting for {one_line(job['waiting_for'], 120)}" if job.get("waiting_for") else "")


def gpu_reply(state: dict) -> str:
    lines = []
    if not state["enabled"]:
        lines.append("The GPU broker is off (GPU_BROKER=false): local model calls run at once.")
    hold = state.get("hold")
    if hold:
        what = "all GPU work (gaming)" if hold["level"] == "gaming" else "batch work (PC in use)"
        until = datetime.fromisoformat(hold["until"]).astimezone(local_zone())
        reason = f": {one_line(hold['reason'], 100)}" if hold.get("reason") else ""
        lines.append(f"GPU held{reason}. Pausing {what} until {clock(until)}, "
                     f"set by {hold['source']}.")
    else:
        lines.append("GPU free: no hold.")
    running, waiting = state["running"], state["waiting"]
    lines.append("Running:" if running else "Nothing running.")
    lines.extend(gpu_job_line(job) for job in running)
    if waiting:
        lines.append("Waiting:")
        lines.extend(gpu_job_line(job) for job in waiting)
    memory = state.get("memory")
    if memory and memory.get("free_gb") is not None:
        loaded = ", ".join(f"{one_line(name, 30)} {size} GB"
                           for name, size in (memory.get("loaded") or {}).items())
        lines.append(f"Memory: {memory['free_gb']} of {memory['total_gb']} GB free"
                     + (f", loaded: {loaded}" if loaded else ""))
    return "\n".join(lines)


@owner_only
async def cmd_gpu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    words = (message.text or "").split(maxsplit=1)
    args = words[1].split() if len(words) == 2 else []
    if args and is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    try:
        if not args:
            state = await api_json("GET", "/api/gpu", "read the GPU's state")
            await send_parts(message, gpu_reply(state))
            return
        word = args[0].lower()
        if word == "clear" and len(args) == 1:
            state = await api_json("DELETE", "/api/gpu/holds", "clear the GPU holds", owner=True)
            first = "GPU holds cleared." if state.get("changed") else "There was no GPU hold."
            await send_parts(message, f"{first}\n{gpu_reply(state)}")
            return
        if word not in GPU_LEVELS:
            await message.reply_text(GPU_USAGE)
            return
        rest, hours = args[1:], GPU_DEFAULT_HOURS
        # Any number first is the hours, also one out of range: never part of the reason
        if rest and re.fullmatch(r"[-+]?(\d+(\.\d*)?|\.\d+)", rest[0]):
            hours = float(rest.pop(0))
            if not 1 / 60 <= hours <= GPU_MAX_HOURS:
                await message.reply_text(f"Hours must be at least a minute and at most "
                                         f"{GPU_MAX_HOURS}, e.g. /gpu gaming 0.5 for half an hour.")
                return
        body = {"level": GPU_LEVELS[word], "minutes": max(1, round(hours * 60))}
        if rest:
            body["reason"] = " ".join(rest)[:200]
        state = await api_json("PUT", "/api/gpu/holds/manual", "hold the GPU", owner=True, json=body)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await send_parts(message, f"{gpu_reply(state)}\n/gpu clear to let it go on.")


# The word Austin shows for each mode; the API's names and the aliases in src/machine/modes.py
# are taken too
MODE_WORDS = {"normal": "normal", "quiet_build": "quiet", "covert_sleep": "covert",
              "high_performance": "high"}
MODE_USAGE = ("Usage:\n/mode — the machine modes and the last one switched to\n"
              "/mode normal|quiet|covert|high [reason] — switch the PC's mode (you approve it)")


def mode_line(state: dict, what: str) -> str:
    at = datetime.fromisoformat(state["at"]).astimezone(local_zone()) if state.get("at") else None
    return (f"{what}: {one_line(state['label'], 40)} ({state['key']}"
            + (f", {clock(at)} {at:%b} {at.day}" if at else "") + ")")


def modes_reply(state: dict) -> str:
    lines = [mode_line(state["current"], "Last mode") if state.get("current")
             else "No mode switched to yet."]
    waiting = state.get("waiting")
    if waiting:
        lines.append(mode_line(waiting, "Waiting")
                     + (f": /approve {waiting['key']}" if waiting["status"] == "pending" else ""))
    lines.append("Modes:")
    for mode in state["modes"]:
        word = MODE_WORDS.get(mode["name"], mode["name"])
        lines.append(f"/mode {word} — {one_line(mode['about'], 200)}")
    return "\n".join(lines)


def mode_filed_reply(label: str, filed: dict) -> str:
    key = filed["key"]
    if filed["status"] == "approved":
        if filed.get("outcome") == "ok":
            return f"Switched to {label} mode ({key})."
        if filed.get("outcome") == "failed":
            return f"The switch to {label} mode failed ({key}). /approvals has the details."
        return f"{key} approved: the switch to {label} mode runs within a minute."
    if filed["level"] == "L1":
        # After a failure the type drops to L1, where APEX only suggests and never acts
        return (f"{key} is only a suggestion (L1): mode switches dropped to L1 after a failure, "
                f"so APEX won't switch to {label} mode. /promote machine.mode lets it switch "
                f"again.")
    return (f"Asked for {label} mode: {key} ({filed['level']}). /approve {key} to switch; it runs "
            f"within a minute of your OK.")


@owner_only
async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from src.machine import modes
    message = update.effective_message
    words = (message.text or "").split(maxsplit=2)
    if len(words) > 1 and is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    try:
        if len(words) == 1:
            state = await api_json("GET", "/api/machine/modes", "read the machine modes")
            await send_parts(message, modes_reply(state))
            return
        mode = modes.find(words[1])
        if mode is None:
            await message.reply_text(MODE_USAGE)
            return
        body = {"mode": mode.name}
        if len(words) == 3:
            body["reason"] = one_line(words[2], 300)
        filed = await api_json("POST", "/api/machine/mode", "ask for the mode", owner=True,
                               json=body)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(mode_filed_reply(mode.label, filed))


FANS_USAGE = ("Usage:\n/fans — how each fan profile does, and what to change in it\n"
              "/fans done normal|quiet|covert|high — you made its change, and I didn't notice\n"
              "/fans skip normal|quiet|covert|high — you won't make it")


def fans_reply(state: dict) -> str:
    if not state["enabled"]:
        return "The fan check is off (FAN_CHECK in APEX's .env)."
    lines = [state["problem"]] if state.get("problem") else []
    on = state.get("active")
    if on:
        lines.append(f"On now: {on['label'] or 'a profile APEX does not know'}")
    elif state["profiles"]:
        lines.append("I don't know which profile is on until you pick a mode once (/mode).")
    for profile in state["profiles"]:
        heat = [f"{h['label']} {h['load_c']:.0f}°C" for h in profile["heat"] if h["load_c"] is not None]
        lines.append(f"\n{profile['label']}: {profile['summary']}"
                     + (f" Under load: {', '.join(heat)}." if heat else ""))
        for advice in state["advice"]:
            if advice["profile"] == profile["name"] and advice["state"] == "open":
                lines += [f"{n}. {text}" for n, text in enumerate(advice["changes"], 1)]
    # What came of the last few, as on the Machine page
    past = [a for a in state["advice"] if a["state"] != "open"][:3]
    for n, advice in enumerate(past):
        lines.append(("\nLast changes:\n" if n == 0 else "") + f"• {advice['label']}: {advice['state_words']}."
                     + (f" {advice['after']}." if advice["after"] else
                        " I measure it once the PC has been under load again." if advice["checking"] else ""))
    if not state["profiles"] and not state.get("problem"):
        lines.append("Nothing looked at yet: the first look comes within 15 minutes.")
    return "\n".join(lines).strip()


@owner_only
async def cmd_fans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from src.machine import modes
    message = update.effective_message
    words = (message.text or "").split()[1:]
    if words and is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    try:
        if not words:
            await send_parts(message, fans_reply(await api_json("POST", "/api/machine/fans/look",
                                                                "look at the fans", check_first="")))
            return
        mode = modes.find(" ".join(words[1:])) if len(words) > 1 else None
        if words[0].lower() not in ("done", "skip") or mode is None:
            await message.reply_text(FANS_USAGE)
            return
        done = words[0].lower() == "done"
        await api_json("POST", f"/api/machine/fans/{mode.fan_config}", "note that", owner=True,
                       check_first=" /fans shows whether it was noted.", json={"done": done})
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(
        f"Noted. I check {mode.label} again from now on and tell you what it did." if done else
        f"Skipped. I won't suggest that again for {mode.label} until its curves change.")


# /shutdown and /reboot: (API action, what it does in a few words, its type)
POWER_COMMANDS = {"shutdown": ("shutdown", "shut the PC down", "machine.shutdown"),
                  "reboot": ("reboot", "restart the PC", "machine.reboot")}


def power_filed_reply(command: str, filed: dict) -> str:
    _, what, kind = POWER_COMMANDS[command]
    key = filed["key"]
    if filed["level"] == "L1":
        # After a failure the type drops to L1, where APEX only suggests and never acts. Only
        # Hunter brings it back, to L3 and never higher (approval_rules.BACK_FROM_L1)
        return (f"{key} is only a suggestion (L1): {kind} dropped to L1 after a failure, so APEX "
                f"won't {what}. Do it at the PC yourself, or bring it back to L3 with "
                f"/promote {kind} and ask again.")
    return (f"Asked to {what}: {key} (L3). To go ahead, /approve {key}, then send the /confirm "
            f"line it gives you within 60 seconds. APEX then sends it to the Windows agent at a "
            f"once-a-minute round, after any older approved request. If APEX hasn't sent it 5 "
            f"minutes after the confirm, it drops it. Windows gives its notice before it goes. "
            f"/reject {key} drops it.")


async def ask_power(update: Update, command: str):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    parts = (message.text or "").split(maxsplit=1)
    body = {"action": POWER_COMMANDS[command][0]}
    if len(parts) == 2 and parts[1].strip():
        body["reason"] = one_line(parts[1], 300)
    try:
        filed = await api_json("POST", "/api/machine/power", f"ask to {POWER_COMMANDS[command][1]}",
                               owner=True, json=body)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(power_filed_reply(command, filed))


@owner_only
async def cmd_shutdown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ask_power(update, "shutdown")


@owner_only
async def cmd_reboot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await ask_power(update, "reboot")


UPS_USAGE = ("Usage:\n/ups — the UPS, the outage going on and the last power events\n"
             "/ups cancel — stop the safe shutdown for this outage")
UPS_EVENTS_SHOWN = 5
UPS_EVENT_WORDS = {
    "signal_found": "UPS read", "signal_lost": "UPS signal lost", "on_battery": "power lost",
    "battery_low": "battery low", "on_mains": "power back",
    "shutdown_scheduled": "shutdown scheduled", "shutdown_cancelled": "shutdown cancelled",
    "shutdown_filed": "shutdown filed", "shutdown_started": "shutdown started",
    "step_ok": "step done", "step_failed": "step failed", "shutdown_done": "Windows shutting down",
    "shutdown_failed": "shutdown failed", "containers_started": "containers started",
}


def ups_reply(state: dict) -> str:
    settings, now = state["settings"], state["now"]
    if settings["source"] == "off":
        lines = ["The UPS isn't watched (UPS_SOURCE=off)."]
    elif not now.get("signal"):
        lines = [f"APEX can't read the UPS now ({settings['source']})."]
    else:
        power = ("on battery" if now.get("on_battery") else "on mains power"
                 if now.get("on_battery") is False else "power source unknown")
        parts = [power]
        if now.get("charge_pct") is not None:
            parts.append(f"{now['charge_pct']:.0f}% charged")
        if now.get("runtime_min") is not None:
            parts.append(f"about {now['runtime_min']:.0f} minutes of runtime")
        lines = [f"UPS {', '.join(parts)} ({settings['source']})."]
    if now.get("drill"):
        lines.append("A drill (simulated power loss) is running.")
    if now.get("outage_started_at"):
        started = datetime.fromisoformat(now["outage_started_at"]).astimezone(local_zone())
        lines.append(f"Power out since {clock(started)}.")
        stage = now.get("stage")
        if stage == "running":
            lines.append("The safe shutdown is running.")
        elif stage == "done":
            lines.append("Windows was asked to shut down.")
        elif stage == "filed" and now.get("request_key"):
            lines.append(f"Safe shutdown filed: {now['request_key']}. /ups cancel to stop it.")
        elif stage == "failed":
            # Before the cancel: a low battery overrides a cancel, and that flow can fail too
            lines.append("The safe shutdown didn't finish: APEX is likely paused.")
        elif now.get("cancelled_at") or stage == "cancelled":
            lines.append("The safe shutdown is off for this outage, unless the battery gets low.")
        elif now.get("due_at"):
            due = datetime.fromisoformat(now["due_at"]).astimezone(local_zone())
            lines.append(f"APEX shuts down safely at {clock(due)}. /ups cancel to stop it.")
    if settings["source"] != "off":
        lines.append(
            f"Automatic shutdown: on, {settings['cancel_minutes']} minutes to cancel."
            if settings["shutdown"] else "Automatic shutdown: off (UPS_SHUTDOWN=false).")
    if state.get("stopped_containers"):
        lines.append("Waiting to be started again: " + ", ".join(
            one_line(name, 40) for name in state["stopped_containers"]))
    events = state.get("events") or []
    if events:
        lines.append("Last power events:")
        for event in events[:UPS_EVENTS_SHOWN]:
            at = datetime.fromisoformat(event["at"]).astimezone(local_zone())
            word = UPS_EVENT_WORDS.get(event["kind"], event["kind"])
            lines.append(f"- {at:%b} {at.day} {clock(at)}: {word}"
                         + (" (drill)" if event.get("drill") else "")
                         + (f", {one_line(event['detail'], 120)}" if event.get("detail") else ""))
    return "\n".join(lines)


@owner_only
async def cmd_ups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    words = (message.text or "").split()
    if len(words) > 1 and is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    try:
        if len(words) == 1:
            state = await api_json("GET", "/api/machine/power", "read the UPS's state")
            await send_parts(message, ups_reply(state))
            return
        if len(words) != 2 or words[1].lower() != "cancel":
            await message.reply_text(UPS_USAGE)
            return
        await api_json("POST", "/api/machine/power/cancel", "cancel the safe shutdown",
                       owner=True)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text("Cancelled: APEX won't shut down for this outage, unless the "
                             "battery gets low. /ups shows where things stand.")


async def send_parts(message, text: str) -> None:
    """A reply that may be longer than one Telegram message: a long queue, say."""
    for piece in split_message(text):
        await message.reply_text(piece)


PROMOTE_USAGE = ("Usage:\n/promote <type> — move an action type up one level once Austin has "
                 "offered it, e.g. /promote scribe.scope_change")
ACTION_TYPE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")


@owner_only
async def cmd_promote(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if is_edit(update):
        await message.reply_text(NOT_DECIDED_ON_EDIT)
        return
    parts = (message.text or "").split()
    kind = parts[1].lower() if len(parts) == 2 else ""
    if not ACTION_TYPE.fullmatch(kind) or len(kind) > 50:
        await message.reply_text(PROMOTE_USAGE)
        return
    try:
        row = await api_json("POST", f"/api/approvals/levels/{kind}/promote", f"move {kind} up",
                             owner=True)
    except ApiProblem as e:
        await message.reply_text(str(e))
        return
    await message.reply_text(f"{row['type']} is now {row['level']} ({row['level_name']}). "
                             "A failure or a correction drops it back one level.")


GROK_USAGE = (
    "Usage:\n"
    "/grok — the repos Grok reviews, today's reviews and the lessons waiting\n"
    "/grok add <owner/name> [KEY] [about] — Grok reviews that repo too (its code goes to xAI)\n"
    "/grok remove <owner/name> — Grok stops reviewing it\n"
    "/grok lessons [owner/name] — lessons waiting for your OK; /grok lessons all for every one\n"
    "/grok ok <L-n> or /grok no <L-n> — approve or reject a lesson; several at once: "
    "/grok ok L2 L3 L5 or /grok ok L2-L9\n"
    "/grok lesson <owner/name or all> <check> — add your own lesson, used at once\n"
    "/grok wrong <owner/name or all> <what> — something Grok got wrong, not to report again")
LESSONS_FETCHED = 200
# A decision sent twice changes nothing more: a lesson that has it is left as it was
DECIDE_AGAIN = " Sending it again is safe; /grok lessons all shows what each lesson is now."
DECIDED_SHOWN = 10  # a decision on more lessons lists their numbers, not their words
GROK_DECIDE_USAGE = (f"Approve with /grok ok L2, several with /grok ok L2 L3 L5 or a range with "
                     f"/grok ok L2-L9 (at most {MAX_DECIDED} at once). Reject the same way with /grok no.")


def decided_text(results: list[dict], status: str) -> str:
    """What /grok ok or /grok no did to each lesson named, grouped: changed now, already so, and
    the numbers no lesson has."""
    done = [one for one in results if one["result"] == status]
    already = [one for one in results if one["result"] == "already"]
    missing = [one["ref"] for one in results if one["result"] == "missing"]
    lines = []
    if done:
        approved = status == "approved"
        if len(done) == 1:
            lines.append(f"{done[0]['ref']} " + ("approved: Grok checks for it from the next review on."
                                                 if approved else "rejected: it is not used."))
        else:
            lines.append(f"{len(done)} lessons " + ("approved: Grok checks for them from the next review on."
                                                    if approved else "rejected: they are not used."))
        if len(done) > DECIDED_SHOWN:
            # Hunter has just read them in /grok lessons: their numbers are enough
            lines.append(", ".join(one["ref"] + (f" (was {one['was']})" if one["was"] not in (None, "proposed")
                                                  else "") for one in done) + ".")
        for one in done if len(done) <= DECIDED_SHOWN else ():
            was = f" (was {one['was']})" if one["was"] not in (None, "proposed") else ""
            ref = "" if len(done) == 1 and not was else f"{one['ref']}{was}: "
            lines.append(ref + one_line(one["lesson"]["text"], 320))
    if already:
        lines.append(f"Already {status}, left as they were: "
                     + ", ".join(one["ref"] for one in already) + ".")
    if missing:
        lines.append("No such lesson: " + ", ".join(missing) + ".")
    return "\n".join(lines) or "Nothing was decided."


def grok_state_text(state: dict) -> str:
    on = [r for r in state["repos"] if r["enabled"]]
    lines = [f"Grok reviews {plural(len(on), 'repo')}:"]
    lines += [f"- {r['repo']}" + (f" ({r['project_key']})" if r["project_key"] else "") for r in on]
    if not on:
        lines.append("- none: /grok add owner/name")
    auto = ("off (GROK_AUTO_REVIEW=false)" if not state["auto_review"]
            else "off (GROK_REVIEWS_PER_DAY=0)" if state["reviews_per_day"] <= 0 else "on")
    lines.append(f"Reviews today: {state['reviews_today']} of {state['reviews_per_day']} "
                 f"(automatic reviews {auto})")
    learn = ("off (GROK_LEARN=false)" if not state["learn"]
             else "off (GROK_LESSONS_PER_DAY=0)" if state["lessons_per_day"] <= 0
             else f"on, up to {state['lessons_per_day']} a day")
    lines.append(f"Lessons: {state['lessons_approved']} in use, {state['lessons_proposed']} "
                 f"waiting for your OK. Learning {learn}.")
    if state["lessons_proposed"]:
        lines.append("See them with /grok lessons.")
    return "\n".join(lines)


def lesson_lines(lessons: list[dict], title: str) -> list[str]:
    if not lessons:
        return [f"{title}: none."]
    lines = [f"{title} ({len(lessons)}):"]
    for lesson in lessons:  # every one fetched: split_message cuts the reply into messages
        where = lesson["repo"] or "every repo"
        status = "" if lesson["status"] == "proposed" else f", {lesson['status']}"
        kind = "false alarm, " if lesson.get("kind") == "false_alarm" else ""
        lines.append(f"{lesson['ref']} [{kind}{where}, from {lesson['source']}{status}] "
                     f"{one_line(lesson['text'], 320)}")
    if len(lessons) >= LESSONS_FETCHED:
        lines.append(f"Only the newest {LESSONS_FETCHED}: python -m src.grok_lessons all lists every one.")
    if any(lesson["status"] == "proposed" for lesson in lessons):
        lines.append("Approve one with /grok ok L-n, or reject it with /grok no L-n. Several at once: "
                     "/grok ok L2 L3 L5, or a range: /grok ok L2-L9.")
    return lines


@owner_only
async def cmd_grok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Grok's repos and lessons. Only Hunter changes them, with Austin's own key: a repo on the
    list sends its code to xAI."""
    message = update.effective_message
    text = message.text or ""
    words = text.split()
    action = words[1].lower() if len(words) > 1 else ""
    try:
        if not action:
            reply = grok_state_text(await api_json("GET", "/api/grok", "read Grok's state"))
        elif action == "lessons" and len(words) <= 3:
            which = words[2] if len(words) == 3 else ""
            params = {"status": "all" if which.lower() == "all" else "proposed",
                      "limit": LESSONS_FETCHED}
            if which and which.lower() != "all":
                params["repo"] = which
            lessons = await api_json("GET", "/api/grok/lessons", "read the lessons", params=params)
            title = "Lessons" if params["status"] == "all" else "Lessons waiting for your OK"
            reply = "\n".join(lesson_lines(lessons, title))
        elif action in ("add", "remove", "ok", "no", "lesson", "wrong") and is_edit(update):
            reply = NOT_DECIDED_ON_EDIT
        elif action == "add" and len(words) >= 3:
            # /grok add owner/name [KEY] [about...]
            rest = text.split(maxsplit=3)[3:] or [""]
            key, about = None, rest[0].strip()
            first = about.split(maxsplit=1)
            if first and re.fullmatch(PROJECT_KEY_PATTERN, first[0]):
                key, about = first[0], first[1] if len(first) > 1 else ""
            row = await api_json("POST", "/api/grok/repos", f"add {one_line(words[2], 60)}",
                                 owner=True, json={"repo": words[2], "project_key": key,
                                                   "about": about or None})
            reply = (f"Grok now reviews {row['repo']}"
                     + (f" ({row['project_key']})" if row["project_key"] else "")
                     + ": its new PR commits from the next run on. Its code goes to xAI.")
        elif action == "remove" and len(words) == 3 and words[2].count("/") == 1:
            row = await api_json("DELETE", f"/api/grok/repos/{words[2]}",
                                 f"remove {one_line(words[2], 60)}", owner=True)
            reply = f"Grok no longer reviews {row['repo']}. Its lessons are kept."
        elif action in ("ok", "no") and len(words) >= 3:
            try:
                ids = lesson_ids(words[2:])
            except LessonRefProblem as e:
                reply = f"{e}\n{GROK_DECIDE_USAGE}"
            else:
                results = await api_json("POST", "/api/grok/lessons/decide", "decide on the lessons",
                                         owner=True, check_first=DECIDE_AGAIN,
                                         json={"ids": ids,
                                               "status": "approved" if action == "ok" else "rejected"})
                reply = decided_text(results, "approved" if action == "ok" else "rejected")
        elif action in ("lesson", "wrong") and len(words) >= 4:
            _, _, repo, check = text.split(maxsplit=3)
            kind = "check" if action == "lesson" else "false_alarm"
            row = await api_json("POST", "/api/grok/lessons", "add the lesson", owner=True,
                                 json={"repo": repo, "text": check, "kind": kind})
            where = row["repo"] or "every repo"
            what = "in use" if kind == "check" else "noted as a false alarm"
            reply = f"{row['ref']} {what} for {where}: {one_line(row['text'], 320)}"
        else:
            reply = GROK_USAGE
    except ApiProblem as e:
        reply = str(e)
    except (KeyError, TypeError, ValueError):
        logger.exception("Could not read Grok's state")
        reply = "Could not read the APEX API's answer."
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


LESSON_POLL_SECONDS = 60
LESSON_EVENT_WINDOW = 20  # the job proposes lessons once a day
LESSONS_TOLD = "austin.lessons_told"  # the event that says which runs Hunter was told about
# From this hour to this hour (APEX_TIMEZONE) the notice makes a sound. The job runs at 5:10, and
# a notice at that hour waits in the chat without one
LESSON_SOUND_HOURS = (7, 22)
# Seconds before each next try of a notice that did not get through: soon at first, then hourly,
# so that an outage of some hours does not lose it. The morning brief says the same anyway
LESSON_WAITS = (60, 300, 900) + (3600,) * 9


def lessons_waiting(count: int) -> str:
    return f"{plural(count, 'Grok lesson')} {'is' if count == 1 else 'are'} waiting for your OK"


class LessonWatch:
    """What the Grok lesson notices have seen: each run that proposed lessons is told once."""

    def __init__(self):
        # The runs told about, given up, or with nothing left to decide. Starts with those an
        # earlier process recorded as told, so a restart neither loses a notice nor repeats one
        self.told: set | None = None
        self.trying: set = set()  # the runs the failed tries below are about
        self.attempts = 0
        self.not_before: datetime | None = None  # no try until then


async def lesson_notify_once(bot, watch: LessonWatch, now: datetime | None = None) -> None:
    """Tells Hunter when the grok-learn job (or a run by hand) has proposed lessons: how many are
    new, how many wait, and how to read them. One message, however many runs it is about."""
    now = now or datetime.now(local_zone())
    # In UTC: in one zone Python compares wall-clock times, also across a clock change
    moment = now.astimezone(timezone.utc)
    if watch.not_before and moment < watch.not_before:
        return
    if watch.told is None:
        records = await api_json("GET", "/api/events", "fetch the lesson notices",
                                 params={"kind": LESSONS_TOLD, "limit": LESSON_EVENT_WINDOW})
        watch.told = {run for e in records for run in (e.get("payload") or {}).get("runs") or ()}
    events = await api_json("GET", "/api/events", "fetch the lesson events",
                            params={"kind": "grok.lessons_proposed", "limit": LESSON_EVENT_WINDOW})
    new = [e for e in events if e["id"] not in watch.told]
    if not new:
        return
    runs = {e["id"] for e in new}
    if runs != watch.trying:
        # Another run since: its lessons get their own tries, not what is left of the last one's
        watch.trying, watch.attempts = runs, 0
    # Only the lessons of these runs that still wait: Hunter may have decided on some already
    undecided = {lesson["id"] for lesson in await api_json(
        "GET", "/api/grok/lessons", "read the lessons",
        params={"status": "proposed", "limit": LESSONS_FETCHED})}
    added = undecided & {lesson for e in new for lesson in (e.get("payload") or {}).get("lessons") or ()}
    if not added:
        watch.told |= runs
        return
    waiting = (await api_json("GET", "/api/grok", "read Grok's state"))["lessons_proposed"]
    text = (f"Grok proposed {plural(len(added), 'new lesson')}. {lessons_waiting(waiting)}.\n"
            "Read them with /grok lessons")
    silent = not LESSON_SOUND_HOURS[0] <= now.hour < LESSON_SOUND_HOURS[1]
    try:
        await bot.send_message(chat_id=OWNER_ID, text=text, disable_notification=silent)
    except Exception as e:
        wait = retry_wait(e)  # None: refused, and sending it again can't help
        if wait is not None and not isinstance(e, RetryAfter):
            # A pause Telegram asks for is no failed try, however long it is
            watch.attempts += 1
            wait = LESSON_WAITS[watch.attempts - 1] if watch.attempts <= len(LESSON_WAITS) else None
        if wait is not None:
            watch.not_before = moment + timedelta(seconds=wait)
            logger.warning("Grok lesson notice not sent (%s); trying again in %d s",
                           type(e).__name__, wait)
            return
        # Not recorded as told: after a restart it is tried again
        logger.error("Grok lesson notice given up (%s)", type(e).__name__)
        watch.told |= runs
        return
    watch.told |= runs
    try:
        await api_json("POST", "/api/events", "record the lesson notice", json={
            "kind": LESSONS_TOLD, "source": "bot", "target": plural(len(added), "lesson"),
            "payload": {"runs": sorted(runs)}})
    except ApiProblem:
        logger.warning("Grok lesson notice sent but not recorded: a restart may send it again")


async def lesson_watch(bot, interval: float = LESSON_POLL_SECONDS):
    watch = LessonWatch()
    while True:
        try:
            await lesson_notify_once(bot, watch)
        except Exception as e:
            logger.warning("Grok lesson notices: poll failed (%s)", type(e).__name__)
        await asyncio.sleep(interval)


class ApprovalWatch:
    """Notices that failed to send, and how often, so one that keeps failing is given up."""

    def __init__(self):
        self.attempts: dict = {}
        # Given up, or sent: not sent again while the bot runs
        self.sent: set = set()
        # Sent, but the API did not record it yet: id -> Telegram message id, recorded again
        # on each poll until the API takes it, so a restart does not send it twice
        self.unrecorded: dict = {}


async def approval_notify_once(bot, watch: ApprovalWatch) -> None:
    """Tells Hunter about each waiting request he has not been told about. The API records the
    notice, so a restart does not send it again. One that keeps failing is given up until the
    bot restarts: it stays on /approvals and the dashboard."""
    for request_id, message_id in list(watch.unrecorded.items()):
        if await record_notice(request_id, message_id):
            watch.unrecorded.pop(request_id, None)
    after = 0
    while True:
        # Page by number: given-up ones stay unnotified in the answer, and are paged past
        page = await api_json("GET", "/api/approvals", "fetch the approvals",
                              params={"status": "pending", "notified": "false", "after": after,
                                      "limit": APPROVAL_PAGE})
        for req in page:  # oldest first
            await notify_one(bot, watch, req)
        if len(page) < APPROVAL_PAGE:
            return
        after = page[-1]["number"]


async def record_notice(request_id: str, message_id: str) -> bool:
    try:
        await api_json("POST", f"/api/approvals/{request_id}/notified", "record the notice",
                       json={"message_id": message_id})
    except ApiProblem:
        return False
    return True


async def notify_one(bot, watch: ApprovalWatch, req: dict) -> None:
    if req["id"] in watch.sent:
        return
    # Looked at again just before sending: one withdrawn or decided since the page was fetched
    # (an alert that ended before its start was told) is not sent. Best effort: one withdrawn
    # between this look and Telegram still goes out, and /approve then refuses it
    try:
        fresh = await api_json("GET", f"/api/approvals/{req['id']}", "check the request")
    except ApiProblem:
        return  # tried again on the next poll
    status = fresh.get("status")
    if fresh.get("telegram_message_id") is not None or status not in approval_rules.OPEN:
        # Told already, or decided or withdrawn: never needs a notice from this process
        watch.sent.add(req["id"])
        watch.attempts.pop(req["id"], None)
        return
    if status != "pending":
        return  # being confirmed now: looked at again if it comes back to the list
    try:
        sent = await bot.send_message(chat_id=OWNER_ID, text=approval_notice(req),
                                      disable_web_page_preview=True)
    except Exception as e:
        tries = watch.attempts[req["id"]] = watch.attempts.get(req["id"], 0) + 1
        if tries < MAX_NOTIFY_ATTEMPTS:
            logger.warning("Approval notice for %s not sent (%s); trying again",
                           req["key"], type(e).__name__)
            return
        logger.error("Approval notice for %s given up after %d tries (%s)",
                     req["key"], tries, type(e).__name__)
        # Not recorded as told: after a restart it is tried again
        watch.sent.add(req["id"])
        watch.attempts.pop(req["id"], None)
        return
    watch.attempts.pop(req["id"], None)
    # Sent: never sent again by this process; recorded now, or on a later poll, or at shutdown
    watch.sent.add(req["id"])
    watch.unrecorded[req["id"]] = str(getattr(sent, "message_id", "") or "sent")
    if await record_notice(req["id"], watch.unrecorded[req["id"]]):
        watch.unrecorded.pop(req["id"], None)
    else:
        logger.warning("Approval notice for %s sent but not recorded yet", req["key"])


async def approval_watch(bot, interval: float = FORGE_POLL_SECONDS):
    watch = ApprovalWatch()
    try:
        while True:
            try:
                await approval_notify_once(bot, watch)
            except Exception as e:
                logger.warning("Approval notifications: poll failed (%s)", type(e).__name__)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        # Shutting down: record the notices already sent, so the next start does not send
        # them again. Bounded, so a stuck API cannot hold the shutdown up
        for request_id, message_id in list(watch.unrecorded.items()):
            try:
                await asyncio.wait_for(record_notice(request_id, message_id), RECORD_AT_STOP_SECONDS)
            except Exception:  # a timeout too
                logger.warning("Approval notice for %s sent but not recorded at shutdown", request_id)
        raise


# ── /project, /note and /task ─────────────────────────────────────

PROJECT_USAGE = ("Usage:\n/project <KEY> — a project and its unfinished tasks, e.g. /project APX\n"
                 "/project <KEY> remove — take it out of APEX (you approve it first; nothing is deleted)\n"
                 "/project <KEY> restore — bring it back\n"
                 "/project removed — the ones that are out")
NOTE_USAGE = ("Usage:\n/note <KEY> <text> — add a note to a project\n"
              "/note <KEY> — its last 5 notes")
TASK_USAGE = ("Usage:\n/task <KEY> <title> — add a task to a project (more lines become its description)\n"
              "/task <KEY> — its unfinished tasks")
NOT_ADDED_AGAIN = ("Edited messages are not added, so nothing ends up there twice. "
                   "Send it as a new message.")
NOT_DONE_AGAIN = ("Edited messages take no project out of APEX and bring none back. Send it as a new "
                  "message.")
OPEN_TASKS_SHOWN = 15
NOTES_SHOWN = 5
NOTE_CHARS = 300  # a note in the list is cut to this
TASK_TITLE_CHARS = 300  # the API's limit
TASK_PRIORITIES = ("critical", "high", "medium", "low", "backlog")


def is_edit(update) -> bool:
    return bool(getattr(update, "edited_message", None))


class ApiProblem(Exception):
    """The API did not do what was asked; the text is for the owner."""


class NoSuchRef(ApiProblem):
    """Nothing has the ref that was given."""


class ManyHaveRef(ApiProblem):
    """More than one item has the ref that was given."""


async def api_json(method: str, path: str, what: str, owner: bool = False,
                   check_first: str | None = None, timeout: float = 10, **kwargs):
    """The API's answer as data. `what` says in the error what did not work: "add the note".
    owner: the call passes on a message from the owner (an approval decision), so it says who
    sent it; only owner_only handlers may set it."""
    import httpx
    if owner and not settings.apex_owner_bot_key:
        # The API takes owner decisions only with Austin's own key, never the shared one
        raise ApiProblem("Owner decisions from Telegram are off: APEX_OWNER_BOT_KEY is not set. "
                         "Use the dashboard, or add the key and restart the API and the bot.")
    headers = ({"X-Bot-Auth": settings.apex_owner_bot_key, "X-Telegram-User": str(OWNER_ID)}
               if owner else _api_headers())
    # It may have been stored all the same. check_first: what to say instead, for a POST
    # that is safe to send again or is checked some other way
    if check_first is None:
        check_first = ("" if method != "POST" else " Check /approvals before sending it again." if owner
                       else " Check whether it was added before sending it again.")
    try:
        async with httpx.AsyncClient() as client:
            res = await client.request(method, f"{API_URL}{path}", headers=headers,
                                       timeout=timeout, **kwargs)
    except Exception as e:
        logger.error("Could not %s: %s", what, type(e).__name__)
        raise ApiProblem("Could not reach the APEX API." + check_first) from None
    if res.status_code >= 400:
        raise ApiProblem(f"Could not {what} ({res.status_code}): {_detail(res)}".strip()
                         + (check_first if res.status_code >= 500 else ""))
    try:
        return res.json()
    except ValueError:
        logger.error("Could not %s: unreadable answer (%s)", what, res.status_code)
        raise ApiProblem("Could not read the APEX API's answer." + check_first) from None


async def find_project(key: str) -> dict:
    projects = await api_json("GET", "/api/projects", "fetch the projects")
    for project in projects:
        if project["key"] == key.upper():
            return project
    keys = ", ".join(sorted(p["key"] for p in projects if p["key"])) or "none yet"
    raise ApiProblem(f"No project with the key {one_line(key.upper(), 20)}. Keys: {keys}")


def open_task_lines(tasks: list[dict]) -> list[str]:
    """The tasks that are not done, the most urgent first."""
    tasks = [t for t in tasks if t["status"] not in ("done", "cancelled")]
    if not tasks:
        return ["No unfinished tasks."]
    rank = {priority: n for n, priority in enumerate(TASK_PRIORITIES)}
    tasks.sort(key=lambda t: rank.get(t["priority"], len(rank)))
    # Not "open": /status counts only the ones with that status
    lines = [f"Unfinished tasks ({len(tasks)}):"]
    for task in tasks[:OPEN_TASKS_SHOWN]:
        status = "" if task["status"] == "open" else f", {task['status']}"
        lines.append(f"{task['apex_task_id'] or '-'} [{task['priority']}{status}] "
                     f"{one_line(task['title'])}")
    if len(tasks) > OPEN_TASKS_SHOWN:
        lines.append(f"… and {len(tasks) - OPEN_TASKS_SHOWN} more")
    return lines


CHANGES_DAYS, CHANGES_SHOWN = 14, 5


def change_lines(changes: list[dict]) -> list[str]:
    """What was merged lately, in the overnight batch's words, the newest first. A change it has no
    words for has its own title."""
    if not changes:
        return []
    lines = [f"Merged in the last {CHANGES_DAYS} days, summed up by the local model:"]
    for change in changes[:CHANGES_SHOWN]:
        name = f"#{change['number']}" if change["number"] else change["commit"][:7]
        lines.append(f"{name} {one_line(change['headline'], 200)}"
                     + ("" if change["model"] else " (its own title)"))
    if len(changes) > CHANGES_SHOWN:
        lines.append(f"… and {len(changes) - CHANGES_SHOWN} more")
    return [*lines, ""]


def project_command(usage: str, adds: bool):
    """For a command that takes a project's key and maybe a text: the handler gets the project and
    the text, and what goes wrong is told to the owner. adds: whether a text adds something."""
    def decorate(func):
        async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
            message = update.effective_message
            # The whole message, not context.args: the text keeps its line breaks
            parts = (message.text or "").split(maxsplit=2)
            text = parts[2].strip() if len(parts) == 3 else ""
            if len(parts) < 2:
                await message.reply_text(usage)
                return
            try:
                if text and adds and is_edit(update):
                    raise ApiProblem(NOT_ADDED_AGAIN)
                reply = await func(await find_project(parts[1]), text)
            except ApiProblem as e:
                reply = str(e)
            for piece in split_message(reply):
                await message.reply_text(piece, disable_web_page_preview=True)
        return owner_only(handler)
    return decorate


async def remove_step(project: dict) -> str:
    """/project <KEY> remove: files the request, and shows what it does."""
    filed = await api_json("POST", f"/api/projects/{project['id']}/removal", "ask for the removal", owner=True)
    key = filed["key"]
    return (f"{filed['description']}\n\n{key} filed ({filed['level']}). Approve it with /approve {key}, then "
            f"/confirm {key} <code> within 60 seconds. It is done within a minute of that, or after /resume while "
            f"APEX is paused, and I tell you. /reject {key} leaves the project where it is.")


def removed_line(project: dict) -> str:
    day = datetime.fromisoformat(project["removed_at"]).astimezone(local_zone())
    key = f" ({project['key']})" if project["key"] else ""
    return f"{one_line(project['name'])}{key}, removed {day.strftime('%b')} {day.day}"


async def removed_projects() -> str:
    """/project removed: what is out of APEX."""
    found = await api_json("GET", "/api/projects/removed", "fetch the removed projects")
    if not found:
        return "No project was removed from APEX."
    lines = ["Out of APEX, with everything kept:", *(removed_line(p) for p in found)]
    return "\n".join([*lines, "", "/project <KEY> restore brings one back; one without a key comes back on "
                      "the Projects page."])


async def restore_step(key: str) -> str:
    """/project <KEY> restore."""
    key = key.upper()
    found = [p for p in await api_json("GET", "/api/projects/removed", "fetch the removed projects")
             if p["key"] == key]
    if not found:
        raise ApiProblem(f"No removed project has the key {one_line(key, 20)}. /project removed lists them.")
    if len(found) > 1:
        raise ApiProblem(f"{len(found)} removed projects had the key {key}. Choose one under Removed projects "
                         "on the Projects page.")
    back = await api_json("POST", f"/api/projects/{found[0]['id']}/restore", "bring it back", owner=True,
                          check_first=f" /project {key} shows whether it is back.")
    left = (f"\nThe idea it came from ({', '.join(back['ideas_left'])}) moved on meanwhile and stays as it is."
            if back["ideas_left"] else "")
    return f"{one_line(back['name'])} ({key}) is back in APEX, in {back['stage']}, as it was.{left}"


@owner_only
async def cmd_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/project <KEY>, and remove or restore after it, or /project removed."""
    words = (update.effective_message.text or "").lower().split()[1:]
    if len(words) == 2 and words[1] in ("remove", "restore") and is_edit(update):
        # An old message, corrected: what it did then isn't done again
        await update.effective_message.reply_text(NOT_DONE_AGAIN)
        return
    if words == ["removed"]:
        answer = removed_projects()
    elif len(words) == 2 and words[1] == "restore":  # not one that find_project() knows
        answer = restore_step(words[0])
    else:
        return await show_project(update, context)
    try:
        reply = await answer
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await update.effective_message.reply_text(piece, disable_web_page_preview=True)


@project_command(PROJECT_USAGE, adds=False)
async def show_project(project: dict, text: str) -> str:
    if text.lower() == "remove":
        return await remove_step(project)
    if text:
        return PROJECT_USAGE
    tasks = await api_json("GET", f"/api/projects/{project['id']}/tasks", "fetch the tasks")
    lines = [f"{project['name']} ({project['key']})", f"Stage: {project['stage']}"]
    lines += [f"{label}: {project[name]}" for label, name in
              (("About", "short_description"), ("Status", "status_note"), ("Live", "live_url"),
               ("Code", "github_repo")) if project[name]]
    lines.append(f"Cost: ${project['monthly_cost_usd']:.2f}/mo, "
                 f"revenue: ${project['monthly_revenue_usd']:.2f}/mo")
    return "\n".join([*lines, "", *open_task_lines(tasks)])


@project_command(NOTE_USAGE, adds=True)
async def cmd_note(project: dict, text: str) -> str:
    path = f"/api/projects/{project['id']}/notes"
    if text:
        await api_json("POST", path, "add the note", json={"content": text, "source": "telegram"})
        return f"Note added to {project['name']}"
    notes = (await api_json("GET", path, "fetch the notes"))[:NOTES_SHOWN]
    if not notes:
        return f"{project['name']} has no notes yet."
    zone = local_zone()
    lines = [f"Last notes on {project['name']}"]
    for note in notes:
        day = datetime.fromisoformat(note["created_at"]).astimezone(zone)
        lines.append(f"\n{day.strftime('%b')} {day.day}: {one_line(note['content'], NOTE_CHARS)}")
    return "\n".join(lines)


@project_command(TASK_USAGE, adds=True)
async def cmd_task(project: dict, text: str) -> str:
    path = f"/api/projects/{project['id']}/tasks"
    if not text:
        tasks = await api_json("GET", path, "fetch the tasks")
        return "\n".join([project["name"], *open_task_lines(tasks)])
    title, _, description = (part.strip() for part in text.partition("\n"))
    if len(title) > TASK_TITLE_CHARS:
        return (f"Not added: the first line is the title, and it can have {TASK_TITLE_CHARS} "
                "characters at most. Put the rest on the lines after it.")
    task = await api_json("POST", path, "add the task",
                          json={"title": title, "description": description or None})
    return f"{task['apex_task_id']} added to {project['name']}: {one_line(task['title'])}"


# ── /decide: the decision journal ─────────────────────────────────

DECIDE_USAGE = ("Usage:\n/decide <KEY> <what> because <why> — log a decision, e.g. /decide APX Backups go to "
                "Google Drive because it is free up to 15 GB\n"
                "/decide <KEY> <what> because <why> | <what would reopen it> — the same, and when to "
                "look at it again\n"
                "/decide <KEY> <what> | <why> | <what would reopen it> — in parts. The last one may be "
                "left out, but not when the word because is in the first\n"
                "/decide <KEY> instead of D-12: <what> because <why> — it takes D-12's place\n"
                "/decide <KEY> — the decisions that stand\n"
                "/decide <KEY> D-12 — one, with its reasons\n"
                "/decide <KEY> ? <words> — find some, replaced ones too")
DECIDE_WHY = ("Not logged: say why too, so it isn't opened again later. For example:\n"
              "/decide {key} {what} because ...")
DECISIONS_SHOWN = 10
DECISION_REF = re.compile(r"D-?\d{1,7}", re.IGNORECASE)
INSTEAD_OF = re.compile(r"(?:instead\s+of|replac(?:e|es|ing))\s+(D-?\d{1,7})(?:\s+with\s+|\s*[:,]\s*|\s+)(.+)",
                        re.IGNORECASE | re.DOTALL)
BECAUSE = re.compile(r"[\s,;]+because\s+", re.IGNORECASE)


def decision_day(decision: dict) -> str:
    day = date.fromisoformat(decision["date"])
    return f"{day.strftime('%b')} {day.day}, {day.year}"


def decision_text(decision: dict) -> str:
    """One decision with all there is to it."""
    made = f" by {decision['made_by']}" if decision["made_by"] else ""
    lines = [f"{decision['ref'] or 'D-?'} on {decision['project']['name']}, {decision_day(decision)}{made}"]
    if decision["replaced_by"]:
        lines.append(f"No longer stands: {decision['replaced_by']} took its place.")
    if decision["replaces"]:
        lines.append(f"Took the place of {', '.join(decision['replaces'])}.")
    lines += ["", decision["decision_made"], "", f"Why: {decision['rationale']}"]
    lines += [f"{label}: {text}" for label, text in (
        ("What it was about", decision["context"]),
        ("Also considered", "; ".join(decision["options_considered"])),
        ("Reopen if", decision["revisit_trigger"])) if text]
    return "\n".join(lines)


def decision_list(found: dict, title: str) -> list[str]:
    shown = found["decisions"]
    lines = [f"{title} ({found['total']}):"]
    for decision in shown:
        gone = f" (replaced by {decision['replaced_by']})" if decision["replaced_by"] else ""
        lines.append(f"{decision['ref'] or 'D-?'} {one_line(decision['title'], 120)}{gone}")
    if found["total"] > len(shown):
        lines.append(f"… and {found['total'] - len(shown)} more, on the Decisions page")
    return lines


@project_command(DECIDE_USAGE, adds=True)
async def cmd_decide(project: dict, text: str) -> str:
    chosen = {"project_id": project["id"]}
    if not text or text.startswith("?"):
        words = text.removeprefix("?").strip()
        found = await api_json(
            "GET", "/api/decisions", "fetch the decisions",
            params={**chosen, "limit": DECISIONS_SHOWN, **({"q": words} if words else {"standing": True})})
        if not found["decisions"]:
            return (f"No decision on {project['name']} has all of those words." if words
                    else f"No decisions are logged for {project['name']} yet.\n\n{DECIDE_USAGE}")
        title = "Decisions with those words" if words else "Decisions that stand"
        return "\n".join([project["name"], *decision_list(found, title), "",
                          f"/decide {project['key']} {found['decisions'][0]['ref'] or 'D-n'} says why."])
    if DECISION_REF.fullmatch(text):
        return decision_text(await api_json("GET", f"/api/decisions/{text}", "find the decision",
                                            params=chosen))
    old = None
    if instead := INSTEAD_OF.fullmatch(text):
        old, text = instead[1], instead[2]
    parts = text.split("|", 2)
    if len(parts) < 3:  # what because why, or what because why | what would reopen it
        parts = [*BECAUSE.split(parts[0], maxsplit=1), *parts[1:]]
    what, why, reopen = [*(part.strip() for part in parts), "", ""][:3]
    if not what:
        return DECIDE_USAGE
    if not why:
        return DECIDE_WHY.format(key=project["key"], what=one_line(what, 200))
    made = await api_json("POST", "/api/decisions", "log the decision", json={
        **chosen, "decision_made": what, "rationale": why, "revisit_trigger": reopen or None,
        "instead_of": old})
    # With what it took for the reason, so that a wrong reading is seen at once
    lines = [f"{made['ref']} logged for {project['name']}: {one_line(made['title'], 200)}",
             f"Why: {one_line(made['rationale'], 200)}"]
    if made["revisit_trigger"]:
        lines.append(f"Reopen if: {one_line(made['revisit_trigger'], 200)}")
    if made["replaces"]:
        lines.append(f"It takes the place of {', '.join(made['replaces'])}.")
    return "\n".join(lines)


# ── /missing and /summary ─────────────────────────────────────────

MISSING_USAGE = ("Usage:\n/missing <KEY> — what a project's documents still lack, and their score, "
                 "e.g. /missing APX")
SUMMARY_USAGE = ("Usage:\n/summary <KEY> — a project's last handoff, documents score and open "
                 "tasks, e.g. /summary APX")
PROBLEMS_SHOWN = 10
SYNC_WORDS = {"in_sync": "in sync", "db_ahead": "APEX has changes not yet written to the files",
              "markdown_ahead": "the files have changes not yet read in",
              "conflict": "conflict"}


def docs_line(docs: dict) -> str:
    sync = SYNC_WORDS.get(docs["sync_status"], docs["sync_status"])
    return f"Documents: {docs['score']}/100, {sync}"


@project_command(MISSING_USAGE, adds=False)
async def cmd_missing(project: dict, text: str) -> str:
    if text:
        return MISSING_USAGE
    docs = await api_json("GET", f"/api/projects/{project['id']}/docs", "fetch the documents")
    lines = [f"{project['name']} ({project['key']})", docs_line(docs)]
    if docs["missing"]:
        lines += ["", "Missing:"]
        lines += [f"• {m['section']}: {', '.join(m['fields'])}" if m["fields"]
                  else f"• {m['section']}" for m in docs["missing"]]
    # Critical (a value shaped like a secret) first, then errors, then warnings
    rank = {"critical": 0, "error": 1}
    problems = sorted(docs["problems"], key=lambda p: rank.get(p["severity"], 2))
    if problems:
        lines += ["", f"Problems ({len(problems)}):"]
        lines += [f"• {one_line(p['text'])}" for p in problems[:PROBLEMS_SHOWN]]
        if len(problems) > PROBLEMS_SHOWN:
            lines.append(f"… and {len(problems) - PROBLEMS_SHOWN} more")
    details = docs["sync_details"]
    if details:
        lines += ["", "Sync:", *(f"• {one_line(d)}" for d in details[:PROBLEMS_SHOWN])]
        if len(details) > PROBLEMS_SHOWN:
            lines.append(f"… and {len(details) - PROBLEMS_SHOWN} more")
    if not docs["missing"] and not problems:
        lines += ["", "Nothing is missing."]
    return "\n".join(lines)


@project_command(SUMMARY_USAGE, adds=False)
async def cmd_summary(project: dict, text: str) -> str:
    if text:
        return SUMMARY_USAGE
    base = f"/api/projects/{project['id']}"
    handoffs = await api_json("GET", f"{base}/handoffs", "fetch the handoffs")
    docs = await api_json("GET", f"{base}/docs", "fetch the documents")
    changes = await api_json("GET", f"{base}/changes?days={CHANGES_DAYS}", "fetch what was merged")
    tasks = await api_json("GET", f"{base}/tasks", "fetch the tasks")
    lines = [f"{project['name']} ({project['key']})", f"Stage: {project['stage']}"]
    if project["status_note"]:
        lines.append(f"Status: {project['status_note']}")
    lines.append(docs_line(docs))
    if handoffs:
        last = handoffs[0]  # the newest first
        tool = f" ({last['session_tool']})" if last["session_tool"] else ""
        lines += ["", f"Last handoff, {last['session_date']}{tool}:"]
        lines += [f"{label}: {last[name]}" for label, name in (
            ("Done", "what_was_done"), ("Remains", "what_remains"),
            ("Blocked", "what_is_blocked"), ("Next", "next_model_should"))]
    else:
        lines += ["", "No handoff yet."]
    return "\n".join([*lines, "", *change_lines(changes), *open_task_lines(tasks)])


# ── /recommend, /weekly and /build ────────────────────────────────

RECOMMEND_USAGE = ("Usage:\n/recommend — the open findings of every live project, most severe first\n"
                   "/recommend today — Oracle's list of the day, with the evidence\n"
                   "/recommend <KEY> — one project's open findings, e.g. /recommend GGD\n"
                   "/recommend <ref> <status> — mark a finding: reviewed, accepted, in-progress, "
                   "done, rejected or new, e.g. /recommend 3fa2c1 accepted")
FINDING_STATUSES = ("new", "reviewed", "accepted", "rejected", "in-progress", "done")
FINDINGS_SHOWN = 10
FINDINGS_SEARCHED = 500  # the API's most in one answer
NO_FINDINGS_YET = ("Findings come from Sentry errors, Plausible traffic and PostHog's app funnel "
                   "each hour, once they are set up, and from Oracle's look at everything else each "
                   "morning (/recommend today).")
NO_DAILY_LIST = ("Oracle hasn't made a daily list yet: it does every morning at 6:30 (unless "
                 "DAILY_FINDINGS is false).")
WEEKLY_USAGE = ("Usage:\n/weekly — what happened in the last 7 days\n"
                "/weekly <days> — the same for 1 to 31 days, e.g. /weekly 14\n"
                "/weekly review — the last review Oracle wrote (every Monday at 7:15)")
NO_REVIEW_YET = ("Oracle hasn't written a weekly review yet. The first one comes on Monday at 7:15. "
                 "/weekly counts the last 7 days.")
WEEKLY_MAX_DAYS = 31
BUILD_USAGE = ("Usage:\n/build — where each idea stands, and what comes next\n"
               "/build <ref> — draft a build spec for an idea (you approve it first), or show its "
               "spec once it's ready, e.g. /build 3fa2c1\n"
               "/build <ref> approve <version> — the spec is good to build from\n"
               "/build <ref> redo <what to change> — another draft with that changed; without a "
               "change, a new one from the idea as it is now\n"
               "/build <ref> v1 — an earlier version\n"
               "/build <ref> repo — a repo and project from the approved spec (you approve it first). "
               "To choose: /build <ref> repo key=ABC name=My tool type=saas folder=my-tool\n"
               "/build <ref> repo github — put that repo on GitHub, private (you approve it first)\n"
               "/build <ref> start — the first build: Forge does the project's first task and opens a "
               "pull request (you approve it first). Another task: /build <ref> start T-002\n"
               "/build <ref> backlog — keep the idea for later; /build <ref> drop — let it go; "
               "/build <ref> resume — pick it up again")
REF_MIN_CHARS = 4
WITH_SPEC = ("spec_ready", "spec_approved")  # src/idea_spec.py
CLOSED = ("backlog", *intake.MOVED_ON)  # their spec is only there to read
ASIDE = tuple(status for status in CLOSED if status != "promoted")  # src/idea_aside.py
MOVES = ("backlog", "drop", "resume")  # src/idea_gates.py
SPEC_COMMENT_MAX = 2_000  # the API's limit (MAX_COMMENT_CHARS there)
REPO_OPTION = re.compile(r"(?:^|\s)(name|key|type|folder)\s*=", re.IGNORECASE)


def short_ref(item_id: str) -> str:
    """The short reference Austin shows for a finding or an idea: the first 6 characters of its
    id (src/idea_build.py ref)."""
    return str(item_id).replace("-", "")[:6]


def by_ref(items: list[dict], ref: str, what: str) -> dict:
    """The one item whose id starts with ref (dashes and case ignored)."""
    wanted = ref.replace("-", "").lower()
    if len(wanted) < REF_MIN_CHARS or not re.fullmatch(r"[0-9a-f]+", wanted):
        raise ApiProblem(f"{one_line(ref, 40)} is not a {what} ref: use the 6 characters shown "
                         f"in the list (at least {REF_MIN_CHARS}).")
    found = [item for item in items if str(item["id"]).replace("-", "").startswith(wanted)]
    if not found:
        raise NoSuchRef(f"No {what} {wanted}.")
    if len(found) > 1:
        raise ManyHaveRef(f"More than one {what} starts with {wanted}: give more of its id.")
    return found[0]


def finding_lines(findings: list[dict], title: str) -> list[str]:
    if not findings:
        return [f"{title}: none.", NO_FINDINGS_YET]
    more = "+" if len(findings) >= FINDINGS_SEARCHED else ""
    # The API sends them most severe first already; sorted here too, so the order never depends
    # on it (stable: newest first within a severity, as the API has them)
    rank = {name: n for n, name in enumerate(("critical", "high", "medium", "low"))}
    findings = sorted(findings, key=lambda f: rank.get(f["severity"], len(rank)))
    lines = [f"{title} ({len(findings)}{more}):"]
    for f in findings[:FINDINGS_SHOWN]:
        key = f["project"].get("key") or one_line(f["project"].get("name"), 30)
        lines.append(f"\n{short_ref(f['id'])} [{f['severity']}, {f['status'] or 'new'}] {key}: "
                     f"{one_line(f['title'])}")
        if f.get("suggested_action"):
            lines.append(f"Do: {one_line(f['suggested_action'], 200)}")
    if len(findings) > FINDINGS_SHOWN:
        lines.append(f"\n… and {len(findings) - FINDINGS_SHOWN} more on the Findings page")
    lines.append("\nMark one: /recommend <ref> accepted (or reviewed, in-progress, done, rejected)")
    return lines


@owner_only
async def cmd_recommend(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Oracle's findings (L1: APEX recommends, Hunter acts). Marking one only records what he
    decided; APEX does nothing with it."""
    message = update.effective_message
    words = (message.text or "").split()
    try:
        if len(words) == 1:
            findings = await api_json("GET", "/api/findings", "fetch the findings",
                                      params={"limit": FINDINGS_SEARCHED})
            reply = "\n".join(finding_lines(findings, "Open findings"))
        elif len(words) == 2 and words[1].lower() == "today":
            daily = await api_json("GET", "/api/findings/daily", "fetch the daily findings")
            reply = daily["message"] if daily else NO_DAILY_LIST
            if daily and not daily["on"]:
                reply = f"The daily look is off (DAILY_FINDINGS=false). This was the last list.\n\n{reply}"
        elif len(words) == 2:
            key = words[1].upper()
            if not re.fullmatch(PROJECT_KEY_PATTERN, key):
                raise ApiProblem(RECOMMEND_USAGE)
            project = await find_project(key)
            findings = await api_json("GET", "/api/findings", "fetch the findings",
                                      params={"project": key, "limit": FINDINGS_SEARCHED})
            reply = "\n".join(finding_lines(findings, f"Open findings for {project['name']}"))
        elif len(words) == 3:
            status = words[2].lower().replace("_", "-")
            if status not in FINDING_STATUSES:
                raise ApiProblem(RECOMMEND_USAGE)
            if is_edit(update):
                raise ApiProblem(NOT_DECIDED_ON_EDIT)
            wanted = words[1].replace("-", "").lower()
            if re.fullmatch(r"[0-9a-f]{32}", wanted):
                # A full id, e.g. from the Findings page: marked directly, however many there are
                finding_id = str(uuid.UUID(wanted))
            else:
                findings = await api_json("GET", "/api/findings", "fetch the findings",
                                          params={"include_closed": "true",
                                                  "include_parked": "true",
                                                  "limit": FINDINGS_SEARCHED})
                if len(findings) >= FINDINGS_SEARCHED:
                    raise ApiProblem(f"There are {FINDINGS_SEARCHED}+ findings, so a short ref may "
                                     "match the wrong one: mark it on the Findings page, or send "
                                     "its full id (/recommend <id> <status>).")
                finding_id = by_ref(findings, words[1], "finding")["id"]
            done = await api_json("PATCH", f"/api/findings/{finding_id}", "mark the finding",
                                  json={"status": status})
            reply = f"{short_ref(done['id'])} marked {done['status']}: {one_line(done['title'])}"
        else:
            reply = RECOMMEND_USAGE
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else many or word + 's'}"


def weekly_project_line(p: dict) -> str:
    parts = [f"{p[name]} {one if p[name] == 1 else many}" for name, one, many in (
        ("tasks_done", "task done", "tasks done"), ("tasks_added", "task added", "tasks added"),
        ("notes", "note", "notes"), ("handoffs", "handoff", "handoffs"),
        ("findings_new", "new finding", "new findings")) if p[name]]
    forge = [f"{p[name]} {word}" for name, word in (
        ("changes_opened", "opened"), ("changes_merged", "merged"), ("changes_failed", "failed"))
        if p[name]]
    if forge:
        parts.append("Forge " + ", ".join(forge))
    name = one_line(p["name"], 40) + (f" ({p['key']})" if p["key"] else "")
    return f"{name}: " + ", ".join(parts)


def weekly_reply(week: dict) -> str:
    zone = local_zone()
    since = datetime.fromisoformat(week["since"]).astimezone(zone)
    until = datetime.fromisoformat(week["until"]).astimezone(zone)
    lines = [f"Last {plural(week['days'], 'day')} ({since.strftime('%b')} {since.day} – "
             f"{until.strftime('%b')} {until.day})"]
    if week["projects"]:
        for p in week["projects"]:
            lines.append("\n" + weekly_project_line(p))
            lines += [f"✓ {t['apex_task_id'] or '-'} {one_line(t['title'], 80)}"
                      for t in p["tasks_done_titles"]]
            if p["tasks_done"] > len(p["tasks_done_titles"]):
                lines.append(f"… and {p['tasks_done'] - len(p['tasks_done_titles'])} more done")
    else:
        lines.append("\nNothing changed in any project.")
    a = week["approvals"]
    lines += ["", f"Ideas logged: {week['ideas_logged']}",
              f"Approvals: {a['approved']} approved by you, {a['automatic']} automatic, "
              f"{a['rejected']} rejected, {a['expired']} expired",
              f"Model calls: {week['model_calls']} ({week['model_calls_failed']} failed), "
              f"${week['model_cost_usd']:.2f} spent"
              + (f", ${week['model_plan_usd']:.2f} list price on a plan"
                 if week.get("model_plan_usd") else "")]
    return "\n".join(lines)


@owner_only
async def cmd_weekly(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    words = (message.text or "").split()
    written = len(words) == 2 and words[1].lower() == "review"
    if len(words) > 2 or (len(words) == 2 and not written and not (
            re.fullmatch(r"[0-9]{1,2}", words[1]) and 1 <= int(words[1]) <= WEEKLY_MAX_DAYS)):
        await message.reply_text(WEEKLY_USAGE)
        return
    try:
        if written:
            found = await api_json("GET", "/api/weekly/reviews", "fetch the weekly review")
            reply = found[0]["message"] if found else NO_REVIEW_YET
        else:
            reply = weekly_reply(await api_json("GET", "/api/weekly", "fetch the week", params={
                "days": int(words[1]) if len(words) == 2 else 7}))
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


GATE_SECTIONS = (  # where an idea stands (src/idea_gates.py): its heading, and how many are shown
    ("yours", "Waiting for you", 10), ("decide", "New, and yours to decide", 10),
    ("apex", "APEX is on it", 10), ("backlog", "In the backlog", 5), ("built", "Built", 5),
    ("closed", "Dropped, or their project is parked", 5))
DECIDE = ("/build <ref> asks for a spec of one, /build <ref> backlog keeps it for later, "
          "/build <ref> drop lets it go")


def gate_section(gate: dict) -> str:
    """Which section of the list an idea is in."""
    if gate["waits_for"] == "you":
        return "decide" if gate["stage"] == "idea" else "yours"
    return "apex" if gate["waits_for"] else gate["stage"]


def gate_title(gate: dict) -> str:
    score = [f"{gate['score_total']}/100"] if gate["score_total"] is not None else []
    if score and gate["recommendation"]:
        score.append(gate["recommendation"])
    return f"{gate['ref']} {one_line(gate['title'])}" + (f" ({', '.join(score)})" if score else "")


def gate_next(gate: dict) -> str:
    """Where one idea stands and what comes next."""
    return gate["now"] + (f"\nNext: {gate['next']}" if gate["next"] else "")


def idea_list(gates: list[dict]) -> str:
    """Where every idea stands, in the API's order: what waits for him first."""
    if not gates:
        return "No ideas yet. Log one with /idea <your idea>"
    found: dict[str, list[dict]] = {}
    for gate in gates:
        found.setdefault(gate_section(gate), []).append(gate)
    parts = []
    for section, heading, most in GATE_SECTIONS:
        if not (here := found.get(section)):
            continue
        lines = [f"{heading} ({len(here)}):"]
        for gate in here[:most]:
            # The others only say their name: what comes next is the same for all of them
            says = (f"\n{gate_next(gate)}" if section == "yours" else f"\n{gate['now']}" if section == "apex"
                    else "")
            lines.append(("\n" if says else "") + gate_title(gate) + says)
        if len(here) > most:
            lines.append(f"… and {len(here) - most} more on the Ideas page")
        if section == "decide":
            lines.append(DECIDE)
        parts.append("\n".join(lines))
    return "\n\n".join(parts) + "\n\n/build <ref> goes on with one, /idea <ref> shows what is known of it"


def repo_next(ref: str) -> str:
    return f"Its repo and project: /build {ref} repo shows what would be made, and asks for your OK."


def spec_text(idea: dict, spec: dict) -> str:
    """An idea's spec with where it stands and what Hunter can do with it."""
    now, ref = spec["now"], spec["idea_ref"]
    lines = [f"Build spec for {one_line(idea['title'])} ({ref}), version {now['number']}"
             + (", in your words" if now["by"] == "hunter" else "")]
    if now["comment"]:
        lines.append(f"You asked for: {one_line(now['comment'])}")
    lines += ["", now["text"].strip(), ""]
    if spec["closed"]:
        lines.append(f"The idea is {'in the backlog' if spec['idea_status'] == 'backlog' else spec['idea_status']}, "
                     "so its spec is only there to read."
                     + (f" /build {ref} resume goes on with it." if spec["idea_status"] in ASIDE else ""))
        return "\n".join(lines)
    if spec["missing"]:
        lines.append(f"Nothing under: {', '.join(spec['missing'])}. Fill that in on the Ideas page, "
                     "or ask for another draft.")
    if spec["state"] == "approved":
        lines.append(f"You approved this version. {repo_next(ref)}")
    elif not spec["missing"]:
        lines.append(f"Good to build from? /build {ref} approve {now['number']}")
    if req := spec["request"]:
        lines.append(f"Another draft was asked for ({req['key']}): " + (
            "it waits for the local model." if req["approved"]
            else f"it waits for your OK, /approve {req['key']}"))
    else:
        lines.append(f"Something to change? /build {ref} redo <what>, or edit it on the Ideas page")
    if spec["earlier"]:
        lines.append("Earlier: " + ", ".join(f"/build {ref} v{one['number']}"
                                             for one in spec["earlier"][:3]))
    return "\n".join(lines)


def filed_text(filed: dict, what: str, ref: str) -> str:
    """What happens next with a spec request that was just filed."""
    if filed["level"] == "L1":
        return (f"{filed['key']} filed, but idea.to_spec is at L1 (suggest only) "
                "after a failure or a correction, so APEX won't draft the spec. "
                f"/promote idea.to_spec moves it back to L2; then ask once more:\n/build {ref}")
    if filed["status"] == "approved":
        return (f"{filed['key']} approved automatically ({filed['level']}): the local "
                f"model works on it ({what}), and I tell you when it's ready.")
    how = (f"/approve {filed['key']}, then /confirm {filed['key']} <code> within "
           "60 seconds" if filed["level"] == "L3" else f"/approve {filed['key']}")
    return (f"{filed['key']} filed ({filed['level']}): {what}.\nApprove it with {how}; "
            "the local model on this PC then drafts it, and I tell you when it's ready.")


def repo_options(rest: str) -> dict:
    """key=ABC name=My tool: a value goes on until the next of the four words."""
    parts = REPO_OPTION.split(rest)
    names = [name.lower() for name in parts[1::2]]
    if parts[0].strip() or len(names) != len(set(names)):
        raise ApiProblem(BUILD_USAGE)
    return dict(zip(names, (value.strip() for value in parts[2::2])))


def made_text(idea: dict, repo: dict) -> str:
    """Where an idea that became a project stands."""
    project, ref = repo["project"], repo["idea_ref"]
    if project is None:
        return f"{one_line(idea['title'])} ({ref}) became a project that was removed from APEX."
    lines = [f"{one_line(idea['title'])} ({ref}) is a project: {project['key']}, {one_line(project['name'])}"]
    if project["local_path"]:
        lines.append(f"Folder: {project['local_path']}")
    if project["github_repo"]:
        lines.append(f"GitHub: {project['github_repo']}")
    elif req := repo["request"]:
        lines.append(f"GitHub: {req['key']} " + ("starts within a minute, or after /resume" if req["approved"]
                                               else f"waits for your OK, /approve {req['key']}"))
    else:
        lines.append(f"GitHub: not there. /build {ref} repo github asks to put it there, private")
    return "\n".join(lines)


def repo_filed(filed: dict, description: str) -> str:
    """What the request would make, and how to say yes."""
    key = filed["key"]
    if filed["level"] == "L1":
        return (f"{key} filed, but idea.scaffold is at L1 (suggest only) after a failure or a correction, so "
                "APEX won't do it. /promote idea.scaffold moves it back to L3; then ask again.")
    return (f"{description}\n\n{key} filed ({filed['level']}). Approve it with /approve {key}, then "
            f"/confirm {key} <code> within 60 seconds. It starts within a minute of that, or after /resume while "
            "APEX is paused, and I tell you when it is done.")


async def repo_step(idea: dict, rest: str) -> str:
    """/build <ref> repo: files the request for the repo and project, or for GitHub, and shows it."""
    path = f"/api/ideas/{idea['id']}/repo"
    if rest.lower() == "github":
        filed = await api_json("POST", f"{path}/github", "ask for GitHub", owner=True,
                               timeout=60)  # every file in its history is looked through first
    else:
        filed = await api_json("POST", path, "ask for the repo", owner=True, json=repo_options(rest),
                               timeout=60)  # every file of the template is read first
    if filed["level"] == "L1":
        return repo_filed(filed, "")
    try:
        req = await api_json("GET", f"/api/approvals/{filed['key']}", "fetch the request")
    except ApiProblem as e:
        return repo_filed(filed, f"{e} But the request is there. Read what it would make on the Approvals page.")
    return repo_filed(filed, req["description"])


async def move_step(idea: dict, to: str) -> str:
    """/build <ref> backlog, drop or resume."""
    done = await api_json("POST", f"/api/idea-gates/{idea['id']}/move", "move the idea", owner=True,
                          check_first=" /build shows where it is.", json={"to": to})
    already = "It isn't set aside. " if to == "resume" else "It was there already. "
    return (("" if done["changed"] else already)
            + f"{one_line(idea['title'])} ({done['gate']['ref']}): {gate_next(done['gate'])}")


async def start_step(idea: dict, task: str) -> str:
    """/build <ref> start [T-002]: files the request for the first build, and shows it."""
    filed = await api_json("POST", f"/api/idea-gates/{idea['id']}/start", "ask for the first build",
                           owner=True, check_first=" /build shows whether it was asked for already.",
                           json={"task": task or None})
    key = filed["key"]
    try:
        shown = (await api_json("GET", f"/api/approvals/{key}", "fetch the request"))["description"]
    except ApiProblem as e:
        shown = f"{e} But the request is there. Read what Forge would be told on the Approvals page."
    code = f", then /confirm {key} <code> within 60 seconds," if filed["level"] == "L3" else ""
    return (f"{shown}\n\n{key} filed ({filed['level']}). /approve {key}{code} gives it to Forge within a "
            f"minute, /reject {key} doesn't.")


async def spec_step(idea: dict, step: str, rest: str) -> str:
    """/build <ref> approve, redo, repo, start, backlog, drop, resume or v<number>: the answer for Hunter."""
    path, ref = f"/api/ideas/{idea['id']}/spec", short_ref(idea["id"])
    if re.fullmatch(r"v\d{1,6}", step) and not rest:
        old = await api_json("GET", f"{path}/versions/{int(step[1:])}", "fetch that version")
        return (f"Version {old['number']} of the spec for {one_line(idea['title'])} ({ref})\n\n"
                f"{old['text'].strip()}\n\nThe Ideas page can bring it back.")
    if step == "approve" and re.fullmatch(r"([vV]?\d{1,6})?", rest):
        spec = await api_json("GET", path, "fetch the spec")
        if spec["now"] is None:
            raise ApiProblem(f"{one_line(idea['title'])} has no spec yet: /build {ref} asks for one.")
        if not rest:
            # Never a version he may not have seen
            raise ApiProblem(f"Which version? The newest is {spec['now']['number']}, /build {ref} shows "
                             f"it: /build {ref} approve {spec['now']['number']}")
        number = int(rest.lstrip("vV"))
        await api_json("POST", f"{path}/approve", "approve the spec", owner=True,
                       check_first=f" /build {ref} shows whether it is approved.",
                       json={"version": number})
        return (f"Approved: version {number} of the spec for "
                f"{one_line(idea['title'])}.\n{repo_next(ref)}")
    if step == "repo":
        return await repo_step(idea, rest)
    if step in MOVES and not rest:
        return await move_step(idea, step)
    if step == "start" and re.fullmatch(r"([tT]-\d{1,6})?", rest):
        return await start_step(idea, rest)
    if step == "redo":
        if len(rest) > SPEC_COMMENT_MAX:
            raise ApiProblem(f"That is {len(rest):,} characters: keep what to change to "
                             f"{SPEC_COMMENT_MAX:,}, or edit the spec on the Ideas page.")
        filed = await api_json("POST", f"{path}/redraft", "ask for another draft", owner=True,
                               check_first=f" /build {ref} shows whether it was asked for already.",
                               json={"comment": rest or None})
        # The version is named: a newer one may have come in since he read it
        reply = filed_text(filed, f"the spec for {one_line(idea['title'])} again, "
                          + (f"version {filed['base']} with this changed: {one_line(rest)}" if rest
                             else "from the idea as it is now"),
                          f"{ref} redo" + (" <what to change>" if rest else ""))
        if filed["reopened"]:
            reply += (f"\nVersion {filed['base']} isn't approved any more. To keep it after all: "
                      f"/build {ref} approve {filed['base']}")
        return reply
    raise ApiProblem(BUILD_USAGE)


@owner_only
async def cmd_build(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The idea pipeline from an idea to a repo: a build spec (idea.to_spec, L2) and Hunter's approval of
    it, see src/idea_build.py and src/idea_spec.py, its repo and project (idea.scaffold, L3), see
    src/scaffold.py, and its first build by Forge, see src/first_build.py. Alone it shows where every idea
    stands (src/idea_gates.py)."""
    message = update.effective_message
    # What to change keeps its line breaks
    words = (message.text or "").split(None, 3)
    try:
        if len(words) == 1:
            reply = idea_list(await api_json("GET", "/api/idea-gates", "fetch the ideas"))
        else:
            idea = by_ref(await api_json("GET", "/api/ideas", "fetch the ideas"), words[1], "idea")
            ref, spec = short_ref(idea["id"]), None
            if idea["status"] in (*WITH_SPEC, *CLOSED) and len(words) == 2:
                spec = await api_json("GET", f"/api/ideas/{idea['id']}/spec", "fetch the spec")
            if spec and idea["status"] == "promoted":
                repo = await api_json("GET", f"/api/ideas/{idea['id']}/repo", "fetch its repo")
                reply = made_text(idea, repo)
                if repo["project"] and repo["project"]["github_repo"]:
                    # From here on it is about what Forge builds
                    reply += "\n" + gate_next(await api_json("GET", f"/api/idea-gates/{idea['id']}",
                                                             "fetch its next step"))
                if spec["now"]:
                    reply += f"\nIts spec: /build {ref} v{spec['now']['number']}"
            elif spec and spec["now"]:
                reply = spec_text(idea, spec)
            elif is_edit(update) and not (len(words) == 3 and re.fullmatch(r"[vV]\d+", words[2])):
                reply = NOT_ADDED_AGAIN
            elif len(words) > 2:
                reply = await spec_step(idea, words[2].lower(),
                                        words[3].strip() if len(words) > 3 else "")
            else:
                # Austin's own key, when set, files it as Hunter's own request
                filed = await api_json("POST", f"/api/ideas/{idea['id']}/build",
                                       "ask for the spec",
                                       owner=bool(settings.apex_owner_bot_key))
                reply = filed_text(filed, f"draft a build spec for {one_line(idea['title'])}", ref)
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


# ── /bought ───────────────────────────────────────────────────────
# Things bought once, in Ledger (src/ledger/purchases.py). It only records: nothing is paid

BOUGHT_USAGE = (
    "Usage:\n/bought <KEY> <amount> <shop or thing> — book something bought once, e.g. "
    "/bought APX 22.19 Example Hardware\n"
    "Add the day and the tax at the end if you want: , 2026-12-03, tax 1.69\n"
    "/bought shared <amount> <shop> — for no project\n"
    "/bought <KEY> — what was bought for it in the last 90 days; /bought — for all of them")
BOUGHT_DAYS, BOUGHT_SHOWN = 90, 15
# Never a project: a key is two to five letters (PROJECT_KEY_PATTERN in src/forge_rules.py)
SHARED = "SHARED"
SHOP_CHARS = 100   # as in PurchaseCreate, src/api/ledger_schemas.py
BOUGHT_AMOUNT = re.compile(r"\$?(\d{1,3}(?:,\d{3})+|\d{1,8})(\.\d{1,2})?")
# What can stand after the shop, each once, in any order
BOUGHT_ENDS = {
    "again": re.compile(r"\s*,\s*(again)$", re.IGNORECASE),
    "tax_usd": re.compile(r"\s*,\s*tax\s+(\S+)$", re.IGNORECASE),
    "bought_on": re.compile(r"\s*,\s*(\d{4}-\d{1,2}-\d{1,2})$"),
}
# A day written any other way at the end: asked for again, rather than kept in the shop's name
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
BOUGHT_OTHER_DAY = re.compile(
    r",\s*(?:on\s+)?(\d{1,4}[/.]\d{1,2}(?:[/.]\d{1,4})?|\d{1,2}-\d{1,2}(?:-\d{1,4})?|today|yesterday"
    rf"|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s*\d{{4}})?|\d{{1,2}}\s+{_MONTH}(?:\s+\d{{4}})?)$",
    re.IGNORECASE)
MOST_BOUGHT, OLDEST_BOUGHT = 99_999_999.99, date(2000, 1, 1)  # as in PurchaseCreate


def bought_amount(word: str) -> str | None:
    """12.5, $12.50 or 1,200 as a plain number, or None."""
    found = BOUGHT_AMOUNT.fullmatch(word)
    return found and found[1].replace(",", "") + (found[2] or "")


def bought_parts(text: str) -> dict:
    """The fields in "22.19 Example Hardware, 2026-12-03, tax 1.69"."""
    first, _, shop = " ".join(text.split()).partition(" ")
    amount = bought_amount(first)
    if amount is None or not 0 < float(amount) <= MOST_BOUGHT:
        raise ApiProblem(f"I can't read {one_line(first, 30)} as an amount, so I booked nothing.\n"
                         + BOUGHT_USAGE)
    ends: dict[str, str] = {}
    while found := next(((name, m) for name, end in BOUGHT_ENDS.items()
                         if name not in ends and (m := end.search(shop))), None):
        ends[found[0]], shop = found[1][1], shop[:found[1].start()]
    if other := BOUGHT_OTHER_DAY.search(shop):
        raise ApiProblem(f"Write the day like 2026-12-03, not {one_line(other[1], 30)}. I booked "
                         "nothing.")
    fields = {"amount_usd": amount, "shop": shop.strip(" ,"), "again": "again" in ends}
    if not fields["shop"]:
        raise ApiProblem("Say what or where after the amount. I booked nothing.\n" + BOUGHT_USAGE)
    if len(fields["shop"]) > SHOP_CHARS:
        raise ApiProblem(f"Keep the shop to {SHOP_CHARS} characters. I booked nothing.")
    if "tax_usd" in ends:
        fields["tax_usd"] = bought_amount(ends["tax_usd"])
        if fields["tax_usd"] is None:
            raise ApiProblem(f"I can't read {one_line(ends['tax_usd'], 30)} as the tax, so I booked "
                             "nothing.")
        if float(fields["tax_usd"]) > float(amount):
            raise ApiProblem("The tax is more than the amount, so I booked nothing. The amount is what "
                             "was paid, tax included.")
    try:
        day = (datetime.strptime(ends["bought_on"], "%Y-%m-%d").date() if "bought_on" in ends
               else datetime.now(local_zone()).date())
    except ValueError:
        raise ApiProblem(f"There is no day {ends['bought_on']}, so I booked nothing.") from None
    if day < OLDEST_BOUGHT:
        raise ApiProblem(f"{ends['bought_on']} is too long ago, so I booked nothing.")
    return {**fields, "bought_on": day.isoformat()}


def bought_for(project: dict | None) -> str:
    return "shared" if project is None else project["key"] or project["apex_id"]


def bought_total(body: dict) -> str:
    """Bought once, last 30 days: $41.19 in 2 purchases (APX $22.19, shared $19.00)"""
    each = ", ".join(f"{bought_for(row['project'])} {dollars(row['total_usd'])}"
                     for row in body["projects"])
    things = "1 purchase" if body["count"] == 1 else f"{body['count']} purchases"
    return (f"Bought once, last {body['days']} days: {dollars(body['total_usd'])} in {things} "
            f"({each}). In no monthly figure above.")


def bought_line(item: dict) -> str:
    day = date.fromisoformat(item["bought_on"])
    tax = f" (tax {dollars(item['tax_usd'])})" if item["tax_usd"] is not None else ""
    return (f"{day.strftime('%b')} {day.day}, {day.year}: {dollars(item['amount_usd'])}{tax}, "
            f"{one_line(item['shop'])}")


def bought_reply(body: dict, name: str) -> str:
    if not body["count"]:
        return f"{name}: nothing bought once in the last {body['days']} days.\n{BOUGHT_USAGE}"
    lines = [f"{name}, bought once in the last {body['days']} days: {dollars(body['total_usd'])}"]
    lines += [f"{bought_line(item)}, {bought_for(item['project'])}"
              for item in body["items"][:BOUGHT_SHOWN]]
    if body["count"] > BOUGHT_SHOWN:
        lines.append(f"… and {body['count'] - BOUGHT_SHOWN} more, on the Costs page")
    return "\n".join(lines)


@owner_only
async def cmd_bought(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Things bought once: book one, or the last ones."""
    message = update.effective_message
    parts = (message.text or "").split(maxsplit=2)
    path = "/api/ledger/purchases"
    try:
        key = parts[1].upper() if len(parts) > 1 else None
        if key and key != SHARED and not re.fullmatch(PROJECT_KEY_PATTERN, key):
            raise ApiProblem(BOUGHT_USAGE)
        project = await find_project(key) if key and key != SHARED else None
        if len(parts) == 3:
            if is_edit(update):
                raise ApiProblem(NOT_ADDED_AGAIN)
            fields = {**bought_parts(parts[2]), "project": project and key, "source": "telegram"}
            try:
                item = await api_json("POST", path, "book it", json=fields,
                                      check_first=" Check /bought before sending it again.")
            except ApiProblem as e:
                raise ApiProblem(f"{e}\nIf this is another one, send the line again with , again at "
                                 "the end." if "(409)" in str(e) else str(e)) from None
            reply = (f"Booked for {bought_for(item['project'])}: {bought_line(item)}\n"
                     "Booked by mistake? Remove it on the Costs page.")
        else:
            which = {"project": key} if project else {"shared": "true"} if key else {}
            body = await api_json("GET", path, "read what was bought",
                                  params={"days": BOUGHT_DAYS, **which})
            reply = bought_reply(body, project["name"] if project else "Shared" if key
                                 else "Every project")
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


# ── /friction ─────────────────────────────────────────────────────

FRICTION_USAGE = (
    "Usage:\n/friction — what keeps getting in the way, in every project, worst first\n"
    "/friction <KEY> — the same for one project\n"
    "/friction <KEY> <text> — log something that bugs you, e.g. /friction APX deploys take too "
    "long. Said again in similar words, it counts for the same item\n"
    "Start the text with bug:, user: (it hurts users) or adoption: (it keeps people from using "
    "it) for another kind\n"
    "/friction <ref> fixed, ignored or open — mark an item\n"
    "/friction <ref> again [text] — count one of yours once more\n"
    "/friction <ref> split — the last thing counted for it was something else")
FRICTION_SHOWN = 10
FRICTION_MAX_CHARS = 1000  # MAX_SAID in src/api/friction_schemas.py
FRICTION_PREFIXES = {"bug": "bug", "user": "pain", "users": "pain", "pain": "pain",
                     "annoyance": "annoyance", "adoption": "adoption"}
# Longer than any project key, so /friction <KEY> and /friction <ref> never mix
FRICTION_REF = re.compile(r"[0-9a-f]{6,12}")


def friction_where(item: dict) -> str:
    project = item["project"]
    return (project["key"] or one_line(project["name"], 30)) if project else "APEX"


def friction_line(item: dict) -> str:
    """How often and when, or what kind of open item it is."""
    if item["times"] is None:
        return ("An open finding: /recommend marks it" if item["close_in"] == "findings"
                else "A known issue in the project's documents")
    last = datetime.fromisoformat(item["last_at"]).astimezone(local_zone())
    often = plural(item["times"], "time")
    if item["days"] > 1:
        often += f" on {item['days']} days"
    said = "You said it " if item["source"] == "report" else ""
    back = ". Back after it was marked fixed" if item["came_back"] else ""
    return f"{said}{often}, last {last.strftime('%b')} {last.day}{back}"


def friction_reply(log: dict, title: str) -> str:
    items = log["items"]
    if not items:
        return (f"{title}: nothing.\nLog something that bugs you with /friction <KEY> <text>. "
                "Errors that repeat, requests you keep turning down, findings and known issues "
                "come in by themselves.")
    count = len(items) + log["more"]
    lines = [f"{title} ({count}), repeats of the last {log['days']} days:"]
    for item in items[:FRICTION_SHOWN]:
        lines.append(f"\n{item['ref'][:6]} [{item['kind']}, {item['severity']}] "
                     f"{friction_where(item)}: {one_line(item['title'])}")
        lines.append(friction_line(item))
    if count > FRICTION_SHOWN:
        lines.append(f"\n… and {count - FRICTION_SHOWN} more on the Findings page")
    lines.append("\nMark one: /friction <ref> fixed (or ignored, open)")
    return "\n".join(lines)


def friction_parts(text: str) -> tuple[str, dict]:
    """The text without its bug:, user: or adoption: in front, and the kind that asks for."""
    found = re.match(r"([a-z]+)\s*:\s*(?=\S)", text, re.IGNORECASE)
    kind = FRICTION_PREFIXES.get(found.group(1).lower()) if found else None
    return (text[found.end():], {"kind": kind}) if kind else (text, {})


async def log_friction(text: str, **said) -> str:
    text, kind = friction_parts(text)
    if len(text) > FRICTION_MAX_CHARS:
        raise ApiProblem(f"That is {len(text)} characters: {FRICTION_MAX_CHARS} at most. Nothing "
                         "was logged.")
    said |= {"text": text, **kind} if text else {}
    answer = await api_json("POST", "/api/friction", "log it", json={"source": "telegram", **said})
    item, ref = answer["item"], answer["item"]["ref"][:6]
    if not answer["counted"]:
        return f"Logged for {friction_where(item)}: {one_line(item['title'])} ({ref}, {item['kind']})"
    # A way to undo a wrong guess, since only words were compared. With this report's own id:
    # another may be counted for the same item by then
    undo = f"\nSomething else? /friction {ref} split {answer['note_id'][:6]}"
    return (f"Counted for {ref}, {plural(item['times'], 'time')} now: {one_line(item['title'])}"
            + ("" if "again" in said else undo))


async def change_friction(ref: str, what: str, text: str) -> str:
    """/friction <ref> and what to do with it."""
    if what == "again":
        return await log_friction(text, again=ref)
    note = text.lower() if what == "split" and FRICTION_REF.fullmatch(text.lower()) else ""
    if text and not note or what not in ("fixed", "ignored", "open", "split"):
        raise ApiProblem(FRICTION_USAGE)
    if what == "split":
        item = await api_json("POST", f"/api/friction/{ref}/split", "split it",
                              check_first=" Check /friction before sending it again.",
                              **({"params": {"note": note}} if note else {}))
        return f"An item of its own now: {one_line(item['title'])} ({item['ref'][:6]})"
    item = await api_json("PATCH", f"/api/friction/{ref}", "mark it", json={"status": what})
    # What APEX counts by itself needs a few repeats before it is an item again
    if what == "open":
        after = ""
    elif item["source"] == "report":
        after = ". It comes back if you say it again"
    else:
        after = ". It stays away" if what == "ignored" else ". It comes back if it keeps happening"
    return f"{item['ref'][:6]} marked {what}: {one_line(item['title'])}{after}"


@owner_only
async def cmd_friction(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Oracle's friction log (src/friction.py): list it, add to it, mark an item."""
    message = update.effective_message
    # The whole message, not context.args: the text keeps its line breaks
    parts = (message.text or "").split(maxsplit=2)
    words = (message.text or "").split(maxsplit=3)
    try:
        if len(parts) == 1:
            reply = friction_reply(await api_json(
                "GET", "/api/friction", "fetch the friction log"), "Friction")
        elif FRICTION_REF.fullmatch(parts[1].lower()):
            if is_edit(update):
                raise ApiProblem(NOT_DECIDED_ON_EDIT)
            reply = await change_friction(parts[1].lower(),
                                          words[2].lower() if len(words) > 2 else "",
                                          words[3].strip() if len(words) > 3 else "")
        else:
            key = parts[1].upper()
            if not re.fullmatch(PROJECT_KEY_PATTERN, key):
                raise ApiProblem(FRICTION_USAGE)
            project = await find_project(key)
            if len(parts) == 2:
                reply = friction_reply(await api_json(
                    "GET", "/api/friction", "fetch the friction log", params={"project": key}),
                    f"Friction in {project['name']}")
            else:
                if is_edit(update):
                    raise ApiProblem(NOT_ADDED_AGAIN)
                reply = await log_friction(parts[2].strip(), project=key)
    except ApiProblem as e:
        reply = str(e)
    for piece in split_message(reply):
        await message.reply_text(piece, disable_web_page_preview=True)


# ── Scout ─────────────────────────────────────────────────────────

SCOUT_USAGE = ("Usage:\n/scout <question> — research a question on the web\n"
               "/scout private <question> — offline: the local model only, no search\n"
               "/scout live <question> — Grok, with live web and X search (only the question "
               "goes to Grok)\n"
               "/scout growth <KEY> or /scout competitors <KEY>: a scan of a live project\n"
               "(\"private\" among the first words always means offline)")
SCOUT_OFFLINE_MARK = "Offline answer, no sources (local model, no web search)."
SCOUT_GROK_MARK = "Answered by Grok, with live web and X search."
# Longer than the API's own worst case: search, pages, NVIDIA, then the local model
SCOUT_TIMEOUT_SECONDS = 400
# Every source a live answer cites: Grok's answers number more than five
SCOUT_MAX_SOURCES = 30


def scout_live_timeout() -> int:
    """A live question may first wait on Grok (SCOUT_GROK_TIMEOUT), and the usual research then
    gets its whole time again: a wide margin over both."""
    return SCOUT_TIMEOUT_SECONDS + get_settings().scout_grok_timeout + 100
TELEGRAM_MAX_CHARS = 4096


def split_message(text: str, limit: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """The text in pieces Telegram accepts, split at a blank line, line or space where it can."""
    pieces = []
    text = text.strip()
    while len(text) > limit:
        # The best break in the second half of the piece: a blank line, then a line, then a space
        cut = next((at for sep in ("\n\n", "\n", " ")
                    if (at := text.rfind(sep, limit // 2, limit + 1)) > 0), limit)
        pieces.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        pieces.append(text)
    return pieces


# A scan is a word and a key, and nothing else: "/scout growth hacks for a newsletter" is a question
SCOUT_SCAN = re.compile(r"(growth|competitors?)\s+([A-Z]{2,5})", re.IGNORECASE)


def scout_reply(result: dict, live: bool = False) -> str:
    lines = [SCOUT_OFFLINE_MARK + "\n"] if result.get("offline") else []
    if result.get("provider_used") == "grok":
        lines.append(SCOUT_GROK_MARK + "\n")
    elif live:
        # Asked live, answered the usual way: say why, in Scout's own words
        why = str(result.get("fallback_reason") or "").split("; ")[0].removeprefix("grok: ")
        lines.append(f"Grok was not used ({why[:200] or 'no reason given'}), so this is the "
                     "usual web search.\n")
    lines.append(result.get("answer", "").strip())
    sources = (result.get("sources") or [])[:SCOUT_MAX_SOURCES]
    if sources:
        lines.append("\nSources:")
        # A source without a link (a local address Scout took out) keeps its number
        lines += [f"[{n}] {s.get('title') or s.get('url')}" + (f"\n{s['url']}" if s.get("url") else "")
                  for n, s in enumerate(sources, 1)]
    lines.append(f"\n(answered by {result.get('provider_used', 'unknown')})")
    return "\n".join(lines)


async def _scout_scan(message, kind: str, key: str) -> bool:
    """Starts a scan; what comes of it follows as a message of its own. False when the word isn't a
    project's key: then it was a question ("/scout growth rates")."""
    import httpx
    kind = "growth" if kind == "growth" else "competitors"
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            res = await client.post(f"{API_URL}/api/scout/scans", headers=_api_headers(), timeout=30,
                                    json={"project": key, "kind": kind, "tell": True})
    except Exception as e:
        logger.error("Scout scan request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return True
    if res.status_code == 404:
        return False
    if res.status_code != 202:
        await message.reply_text(_detail(res) or f"Scout could not start the scan ({res.status_code}).")
        return True
    await message.reply_text(f"Looking for {'places for' if kind == 'growth' else 'competitors of'} {key}. "
                             "This takes some minutes: I'll send what comes of it.")
    return True


@owner_only
async def cmd_scout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    message = update.effective_message
    parts = (message.text or "").split(maxsplit=1)
    question = parts[1].strip() if len(parts) == 2 else ""
    # "private" or "live" as the first words, each followed by any space or a line break (or ":"
    # / ","). Splitting on spaces alone would send "private\n<question>" to the web. "private"
    # wins: "/scout live private ..." and "/scout private live ..." are both offline
    sensitive = live = False
    for _ in range(2):
        words = question.split(maxsplit=1)
        word = words[0].rstrip(":,").lower() if words else ""
        if word not in ("private", "live"):
            break
        sensitive, live = sensitive or word == "private", live or word == "live"
        question = words[1].strip() if len(words) == 2 else ""
    live = live and not sensitive
    if not question:
        await message.reply_text(SCOUT_USAGE)
        return
    if not sensitive and not live and (scan := SCOUT_SCAN.fullmatch(question)) \
            and await _scout_scan(message, scan[1].lower(), scan[2].upper()):
        return
    await message.reply_text("Answering offline with the local model..." if sensitive
                             else "Asking Grok, with live web and X search..." if live
                             else "Researching...")
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/scout/research", headers=_api_headers(),
                                    # "live" only when asked, so an API not yet
                                    # restarted with it still takes every other /scout
                                    json={"question": question, "sensitive": sensitive,
                                          **({"live": True} if live else {})},
                                    timeout=scout_live_timeout() if live
                                    else SCOUT_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error("Scout request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code != 200:
        await message.reply_text(f"Scout failed ({res.status_code}): {_detail(res)}".strip())
        return
    # Plain text, no Markdown: the answer is built from web pages
    for piece in split_message(scout_reply(res.json(), live)):
        await message.reply_text(piece, disable_web_page_preview=True)


# ── Hermes: ordinary messages, and /new ───────────────────────────
# Hermes only talks: its answer is shown, and nothing in it is ever run as a command.

# Longer than the API's own worst case: waiting for earlier messages, for the GPU, then the answer
HERMES_TIMEOUT_SECONDS = 1100
TYPING_SECONDS = 4  # Telegram shows "typing" for 5 seconds
# Messages and /new are handled one by one, in the order they came in
hermes_turn = asyncio.Lock()


async def show_typing(chat):
    """Shows "typing" in the chat until cancelled: an answer can take a minute or two."""
    while True:
        try:
            await chat.send_action("typing")
        except Exception as e:
            logger.warning("Could not show typing (%s)", type(e).__name__)
        await asyncio.sleep(TYPING_SECONDS)


async def hermes_call(message, path: str, body: dict | None = None):
    """The API's reply, or None after telling the owner what went wrong."""
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/hermes/{path}", headers=_api_headers(),
                                    json=body, timeout=HERMES_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error("Hermes request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return None
    if res.status_code >= 400:
        await message.reply_text(f"No answer from Hermes ({res.status_code}): {_detail(res)}")
        return None
    return res


async def ask_hermes(update: Update, text: str):
    message = update.effective_message
    typing = asyncio.create_task(show_typing(update.effective_chat))
    try:
        res = await hermes_call(message, "chat", {"message": text})
    finally:
        typing.cancel()
    if res is not None:
        # Plain text, no Markdown: the model's answer may hold anything
        for piece in split_message(res.json()["answer"]):
            await message.reply_text(piece, disable_web_page_preview=True)


@owner_only
async def chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A message that is not a command: an answer to a question about an idea (a reply to it), a
    plain-language request (src/telegram_bot/plain.py), the owner's yes or no to one, or a message
    for Hermes."""
    _, text = split_invisible_prefix(update.effective_message.text or "")
    if not text or await intake_reply(update.effective_message, text):
        return
    async with hermes_turn:  # in the order they came in
        handled, command = await answer_pending(update, text)
        if not handled:
            command = await handle_plain(update, text)
    if command:  # outside the turn: /new and others take it themselves
        await run_as_typed(update, context, command)


@owner_only
async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/new, or /new <first message>"""
    if is_edit(update):
        return  # correcting an old /new must not end the conversation that followed it
    message = update.effective_message
    parts = (message.text or "").split(maxsplit=1)
    async with hermes_turn:
        if await hermes_call(message, "new") is None:
            return
        if len(parts) == 2:
            await ask_hermes(update, parts[1])
        else:
            await message.reply_text("New conversation. Hermes still has the notes it made earlier.")


# ── Plain-language requests and voice memos ───────────────────────
# A message that reads as a command is handled as that command (plain.py says which). One that
# only reads runs at once; one that changes something is shown, and runs only after the owner
# types "yes", through the command's own handler: its checks and approvals are the same as typed.
# Voice memos are turned into words on this PC (POST /api/austin/transcribe), shown, then
# handled the same way. A spoken "yes" never confirms anything: only a typed one does.

PENDING_SECONDS = 300
# Only the words the question names: "ok" or "sure" must never run /shutdown
YES_WORDS = frozenset({"yes"})
NO_WORDS = frozenset({"no"})
EARLY_KEY_REPLY = ("That came before my question, so I did nothing with it. The question is still "
                   "open: send just the project's key, or no.")
EARLY_YES_REPLY = ("That came before my question, so I did nothing. The question is still open: "
                   "send yes to do it, or no.")
PENDING_REPLY = "I read that as:\n{command}\n\nSend yes to do it, or no."
UNDERSTAND_TIMEOUT_SECONDS = 150
# The API's worst case: fetching the model the first time, an earlier memo, the GPU wait, then the
# memo on the card and again on the processor (src/voice.py)
VOICE_TIMEOUT_SECONDS = 4600
VOICE_MAX_SECONDS = 300
HEARD_CHARS = 4000  # all the worker gives back (src/voice_worker.py): what is shown is what is used


class Pending:
    """The one request waiting for the owner: a command waiting for a yes, or (needs_key) a
    command waiting for its project's key, with {key} where it goes. asked_in: the id of the
    message that asked, so only an answer sent after it counts (message ids in a chat only go
    up)."""

    def __init__(self, command: str, asked_at: float, asked_in: int, needs_key: bool = False,
                 asked_on: datetime | None = None, asked_for: int | None = None):
        self.command, self.asked_at, self.asked_in = command, asked_at, asked_in
        # The id of the owner's message that made the request: a command sent after it (even
        # one handled while the question was being sent) means the owner moved on
        self.asked_for = asked_for
        self.needs_key = needs_key
        self.asked_on = asked_on  # Telegram's time for the question, when it gave one
        # An offer (to keep a receipt), not part of a request: a message sent before it is not a
        # try at an answer
        self.unasked = False


def _too_late(update: Update, waiting: Pending) -> bool:
    """Whether the answer came more than PENDING_SECONDS after the question, by the times
    Telegram gave both messages: an answer that waited behind a voice memo is not late for it."""
    sent_on = getattr(update.effective_message, "date", None)
    if isinstance(sent_on, datetime) and isinstance(waiting.asked_on, datetime):
        return (sent_on - waiting.asked_on).total_seconds() > PENDING_SECONDS
    return _monotonic() - waiting.asked_at > PENDING_SECONDS


def answer_word(text: str) -> str:
    """The message as one plain word: "Yes!" and "yes," are "yes"."""
    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


pending: Pending | None = None


def _monotonic() -> float:
    import time as _time
    return _time.monotonic()


async def run_as_typed(update: Update, context: ContextTypes.DEFAULT_TYPE, command: str) -> None:
    """Runs a command through its own handler, exactly as if the owner had typed it."""
    name = command[1:].split(maxsplit=1)[0].lower()
    entry = COMMANDS.get(name)
    if entry is None:
        await update.effective_message.reply_text(f"Austin has no /{name} command.")
        return
    logger.info("Plain-language request handled as /%s", name)
    context.args = command.split()[1:]
    await entry[0](_RetypedUpdate(update, command), context)


async def answer_pending(update: Update, text: str) -> tuple[bool, str | None]:
    """(whether the text was the owner's yes or no to the command waiting for it, the command to
    run now). Any other message drops the waiting command: an old yes must never run something
    asked about before it."""
    global pending
    waiting, pending = pending, None
    if waiting is None:
        return False, None
    if moved_on(waiting):
        return False, None
    if waiting.needs_key:
        return await answer_key(update, text, waiting), None
    word = answer_word(text)
    if word not in YES_WORDS | NO_WORDS:
        return False, None
    sent_in = getattr(update.effective_message, "message_id", None)
    if not isinstance(sent_in, int) or sent_in <= waiting.asked_in:
        # Sent before the question (it waited while the question was worked out): it answers
        # an older one, never this one. The question stays open
        pending = waiting
        await update.effective_message.reply_text(EARLY_YES_REPLY)
        return True, None
    if _too_late(update, waiting):
        await update.effective_message.reply_text(
            f"That was more than {PENDING_SECONDS // 60} minutes ago, so I did nothing. "
            f"Send the request again, or the command:\n{waiting.command}")
        return True, None
    if word in NO_WORDS:
        await update.effective_message.reply_text("OK, nothing done.")
        return True, None
    return True, waiting.command


def _sent_after(update: Update, waiting: Pending) -> bool:
    sent_in = getattr(update.effective_message, "message_id", None)
    return isinstance(sent_in, int) and sent_in > waiting.asked_in


async def answer_key(update: Update, text: str, waiting: Pending) -> bool:
    """Whether the text answered "which project?": a project's key (then the finished command
    is asked about like any other, and still waits for a yes) or no. Anything else is a new
    message, and the question is dropped. A message sent before the question leaves it open."""
    global pending
    if not _sent_after(update, waiting):
        # Sent before the question: never its answer, and not run either (it may be the key)
        pending = waiting
        if waiting.unasked:  # a message of its own: handled as one, and the offer stays open
            return False
        await update.effective_message.reply_text(EARLY_KEY_REPLY)
        return True
    if _too_late(update, waiting):
        await update.effective_message.reply_text(
            f"That was more than {PENDING_SECONDS // 60} minutes after my question, so I did "
            f"nothing. Send the whole request again.")
        return True
    if answer_word(text) in NO_WORDS:
        await update.effective_message.reply_text("OK, nothing done.")
        return True
    keys, aliases = await project_names()
    if not keys:  # the projects could not be read: the question stays open
        pending = waiting
        await update.effective_message.reply_text(
            "I couldn't read the projects just now, so I did nothing. The question is still open: "
            "send the key again in a moment, or no.")
        return True
    key = plain.key_answer(text, keys, aliases)
    if key is None:
        return False
    await ask_first(update.effective_message, waiting.command.format(key=key))
    return True


async def ask_first(message, command: str, needs_key: bool = False, question: str = "") -> None:
    """Shows the question, then arms the waiting request with the question's own id: an answer
    sent before it never counts."""
    global pending
    asked = None
    # Shown whole, in as many pieces as Telegram needs; an answer counts after the last one
    for piece in split_message(question or PENDING_REPLY.format(command=command)):
        asked = await message.reply_text(piece, disable_web_page_preview=True)
    asked_in = getattr(asked, "message_id", None)
    if not isinstance(asked_in, int):
        asked_in = getattr(message, "message_id", None)
    if isinstance(asked_in, int):
        asked_on = getattr(asked, "date", None)
        asked_for = getattr(message, "message_id", None)
        pending = Pending(command, _monotonic(), asked_in, needs_key,
                          asked_on if isinstance(asked_on, datetime) else None,
                          asked_for if isinstance(asked_for, int) else None)
    else:
        logger.warning("Plain language: no message id to tie an answer to, nothing waits for one")


async def project_names() -> tuple[frozenset[str], dict[str, str]]:
    """The projects' keys and their other names, or none if the API can't be read (then only
    the requests that need no project are understood)."""
    try:
        projects = await api_json("GET", "/api/projects", "fetch the projects")
    except Exception as e:
        logger.warning("Plain language: could not read the projects (%s)", type(e).__name__)
        return frozenset(), {}
    keys = frozenset(p["key"] for p in projects if p.get("key"))
    return keys, plain.aliases_for(projects)


async def ask_model(text: str, keys: frozenset[str]) -> "plain.Understood | None":
    """The local model's reading of a message the rules found nothing in, checked by the same
    rules. None: a message for Hermes (also when the model can't be asked)."""
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/austin/understand", headers=_api_headers(),
                                    json={"text": text[:2000], "keys": sorted(keys),
                                          "commands": sorted(COMMANDS)},
                                    timeout=UNDERSTAND_TIMEOUT_SECONDS)
        if res.status_code >= 400:
            logger.warning("Plain language: the local model gave no answer (%s)", res.status_code)
            return None
        body = res.json()
    except Exception as e:
        logger.warning("Plain language: could not ask the local model (%s)", type(e).__name__)
        return None
    if body.get("kind") == "unclear" and body.get("question"):
        # Not tied to a waiting request: the answer has to come as a whole new request
        return plain.Understood(plain.UNCLEAR, reply=one_line(body["question"], 300)
                                + " (Send the whole request again with the answer.)")
    if body.get("kind") == "command":
        found = plain.check_command(str(body.get("command") or ""), keys, frozenset(COMMANDS))
        # What the model made of it is always shown first, even a command that only reads
        if found is not None and found.kind == plain.RUN:
            return plain.Understood(plain.ASK, found.command)
        return found
    return None


async def handle_plain(update: Update, text: str) -> str | None:
    """A message, typed or spoken, that is not a command: ask, refuse, ask back or Hermes, or the
    command to run now (one that only reads)."""
    message = update.effective_message
    found = None
    if settings.plain_language:
        keys, aliases = await project_names()
        found = plain.understand(text, keys, frozenset(COMMANDS), aliases)
        if (found is None and settings.plain_language_model
                and plain.looks_like_request(text, keys, aliases)):
            found = await ask_model(plain.with_keys(text, aliases), keys)
            if found is not None and found.command.startswith("/idea "):
                # The idea in the owner's words, never in the model's
                command = plain.idea_command(text.strip())
                found = command and plain.Understood(plain.ASK, command)
    if found is None:
        await intake_hint(message, text)
        await ask_hermes(update, text)
    elif found.kind == plain.RUN:
        await message.reply_text(f"→ {found.command}")
        return found.command
    elif found.kind == plain.ASK:
        await ask_first(message, found.command)
    elif found.needs_key:  # UNCLEAR, only the project missing: a reply of just its key will do
        await ask_first(message, found.needs_key, needs_key=True, question=found.reply)
    else:  # REFUSE or UNCLEAR
        await message.reply_text(found.reply)
    return None


@owner_only
async def voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A voice memo: its words are worked out on this PC, shown, then handled as a typed
    message would be (but a spoken yes confirms nothing)."""
    global pending
    message = update.effective_message
    memo = message.voice  # voice memos only: a forwarded track or audio file is not a request
    if memo is None:
        return
    if not isinstance(memo.duration, int):
        await message.reply_text("I couldn't tell how long that memo is, so I didn't open it. "
                                 "Try recording it again, or type it.")
        return
    if memo.duration > VOICE_MAX_SECONDS:
        await message.reply_text(f"That memo is longer than {VOICE_MAX_SECONDS // 60} minutes. "
                                 "Send a shorter one, or type it.")
        return
    command = None
    # The words first, outside the turn: a typed yes or message is not held up by a memo
    typing = asyncio.create_task(show_typing(update.effective_chat))
    try:
        text = await transcribe_memo(message, memo)
    finally:
        typing.cancel()
    if text is None:
        return
    if not text:
        await message.reply_text("I couldn't make out any words in that memo.")
        return
    if intake.question_replied_to(message):
        await message.reply_text(f"Heard: {one_line(text, HEARD_CHARS)}")
        await intake_reply(message, text)
        return
    async with hermes_turn:
        await message.reply_text(f"Heard: {one_line(text, HEARD_CHARS)}")
        # A memo is a new request: whatever waited is dropped, unless the memo is the project's
        # key that a request asked for. A spoken yes never confirms: only a typed one does
        waiting, pending = pending, None
        if (waiting is None or not waiting.needs_key or moved_on(waiting)
                or not await answer_key(update, text, waiting)):
            command = await handle_plain(update, text)
    if command:
        await run_as_typed(update, context, command)


async def transcribe_memo(message, memo) -> str | None:
    """The memo's words, or None after telling the owner what went wrong."""
    import httpx
    try:
        data = bytes(await (await memo.get_file()).download_as_bytearray())
    except Exception as e:
        logger.error("Could not download a voice memo (%s)", type(e).__name__)
        await message.reply_text("Could not download the memo from Telegram. Try again.")
        return None
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/austin/transcribe", content=data,
                                    headers={**_api_headers(),
                                             "Content-Type": memo.mime_type or "audio/ogg"},
                                    timeout=VOICE_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error("Voice memo request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return None
    if res.status_code >= 400:
        await message.reply_text(f"Could not work out the memo's words ({res.status_code}): "
                                 f"{_detail(res)}")
        return None
    return str(res.json().get("text") or "").strip()


# ── Pictures and receipts ─────────────────────────────────────────
# A photo, or a JPEG or PNG sent as a file, is read by the vision model on this PC (POST
# /api/austin/picture) and Austin says what it shows. What was written under it is a question about
# it, or "receipt". Nothing read from a picture is ever run, sent to Hermes or taken as a yes. A
# receipt can be booked in Ledger (/bought), or kept as a note when a figure is missing or doesn't
# add up, through the same two typed answers as any request that lacks its project: which
# project, then yes.

PICTURE_MAX_BYTES = 20 * 1024 * 1024  # what Telegram lets a bot download (as in src/vision.py)
# The API's worst case: two questions, each with its wait for the GPU and its own time limit
# (GPU_WAIT_SECONDS in src/vision.py, the deadline of "vision" in src/llm.py)
PICTURE_TIMEOUT_SECONDS = 640
PICTURE_CONNECT_SECONDS = 5  # an API that is not running is known within this
# The whole download: Telegram's own limit is for each piece, and the next picture waits for this one
PICTURE_DOWNLOAD_SECONDS = 120
CAPTION_CHARS = 1024  # as MAX_CAPTION in src/vision.py
RECEIPT_ITEMS_SHOWN = 15
BOOK_RECEIPT = ("Nothing is booked yet. To book it in Ledger, in US dollars, send the project's key and "
                "I'll show you the line first. Or send no.\n\nFor no project, send this:\n"
                "/bought shared {line}")
# Most receipts show only a $, which other countries use too
WHICH_DOLLARS = "It doesn't say in which currency: book it only if it is in US dollars.\n\n"
# A receipt that can't be booked as it was read
KEEP_RECEIPT = ("Nothing is booked: Ledger takes only a receipt in US dollars with its shop, date and "
                "total read and nothing to check. You can book it yourself with /bought. To keep it as "
                "a note, send the project's key and I'll show you the note first. Or send no.")
KEEP_ONE_AT_A_TIME = "Nothing is booked. To book or keep one of these receipts, send that one on its own."
KEEP_LATER = ("Nothing is booked. My question before this one is still open, so I'm not asking about "
              "this receipt now. To book or keep it, send it again after that.")
picture_turn = asyncio.Lock()  # one picture at a time, in the order they came in
# What was written under each of the newest albums. Telegram puts that on one of its pictures only,
# the first or the last, so each waits until no other picture of its album has come for this long
ALBUM_SECONDS = 1.5
ALBUMS_KEPT = 20
album_captions: dict[str, str] = {}
album_seen: dict[str, float] = {}  # when the last picture of an album came in


def picture_reply(body: dict) -> str:
    """What the picture shows, as the API read it, for a picture that was not read as a receipt."""
    lines = [body["answer"] or "I can't say what this shows."]
    if body["text"]:
        lines.append("The words in it:\n" + body["text"])
    return "\n\n".join(lines)


def receipt_money(receipt: dict, value: float) -> str:
    """12.50 USD, or 12.50 when the receipt doesn't say in what."""
    return f"{value:,.2f} {receipt['currency']}".rstrip()


def receipt_day(receipt: dict) -> str | None:
    day = receipt["day"] and date.fromisoformat(receipt["day"])
    return f"{day.strftime('%b')} {day.day}, {day.year}" if day else None


def receipt_reply(receipt: dict) -> str:
    lines = ["Receipt: " + ", ".join(filter(None, (receipt["shop"] or "shop not read",
                                                   receipt_day(receipt))))]
    items = receipt["items"]
    lines += [f"- {one_line(item['name']) or 'item'}: "
              + ("not read" if item["amount"] is None else f"{item['amount']:,.2f}")
              for item in items[:RECEIPT_ITEMS_SHOWN]]
    if receipt["item_count"] > RECEIPT_ITEMS_SHOWN:
        lines.append(f"- and {receipt['item_count'] - RECEIPT_ITEMS_SHOWN} more")
    lines += [f"{name.capitalize()}: {receipt[name]:,.2f}" for name in ("subtotal", "tax", "tip")
              if receipt[name] is not None]
    lines.append("Total: " + ("not read" if receipt["total"] is None
                              else receipt_money(receipt, receipt["total"])))
    if receipt["problems"]:
        lines.append("\nCheck the receipt itself: " + "; ".join(receipt["problems"]) + ".")
    return "\n".join(lines)


def receipt_note(receipt: dict) -> str:
    """The receipt as one line for a note, without the braces that ask_first's {key} uses."""
    parts = [receipt["shop"] or "shop not read", receipt["day"] or "date not read"]
    if receipt["total"] is not None:
        parts.append(f"total {receipt_money(receipt, receipt['total'])}")
    if receipt["tax"] is not None:
        parts.append(f"tax {receipt_money(receipt, receipt['tax'])}")
    read = "read from a photo" + (", with figures to check" if receipt["problems"] else "")
    return re.sub(r"[{}]", "", f"Receipt: {', '.join(parts)} ({read})")


def receipt_booking(receipt: dict) -> str | None:
    """The receipt as what goes after /bought KEY, or None when it can't be booked as read: a part is
    missing, a figure is to be checked, or it is in another currency than US dollars. The shop goes in
    without the braces that ask_first's {key} uses, and without commas: a shop read as "X, again" or
    "X, tax 9" must not fill in a field."""
    shop = one_line(re.sub(r"[{}]", "", receipt["shop"]).replace(",", " "), SHOP_CHARS)
    total, tax = receipt["total"], receipt["tax"]
    if (receipt["problems"] or not shop or not total or not 0 < total <= MOST_BOUGHT
            or not receipt["day"] or receipt["currency"] not in ("", "USD")
            # Ledger takes no day to come; the reading itself allows one, for a shop further east
            or date.fromisoformat(receipt["day"]) > datetime.now(local_zone()).date()
            or tax is not None and not 0 <= tax <= total):  # one of the two was misread
        return None
    return f"${total:,.2f} {shop}, {receipt['day']}" + ("" if tax is None else f", tax {tax:,.2f}")


async def album_caption(album: str, caption: str) -> str:
    """What was written under the album, once all of its pictures are in."""
    now = _monotonic()
    album_seen.pop(album, None)  # last again: the one longest without a picture is first
    album_seen[album] = now
    if caption:
        album_captions[album] = caption
    while len(album_seen) > ALBUMS_KEPT:
        idle = next(iter(album_seen))
        if now - album_seen[idle] <= ALBUM_SECONDS:  # its pictures still wait for its words
            break
        del album_seen[idle]
        album_captions.pop(idle, None)
    while (left := album_seen.get(album, 0) + ALBUM_SECONDS - _monotonic()) > 0:
        await asyncio.sleep(left)
    return album_captions.get(album, caption)


@owner_only
async def picture_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A photo or a picture sent as a file: what it shows, or what a receipt says."""
    global pending
    message = update.effective_message
    caption, album = message.caption or "", getattr(message, "media_group_id", None)
    if album:
        caption = await album_caption(album, caption)
    # Telegram sends a photo in several sizes: the largest is the easiest to read
    sizes = message.photo or ()
    picture = max(sizes, key=lambda p: p.width * p.height) if sizes else message.document
    if picture is None:
        return
    if (picture.file_size or 0) > PICTURE_MAX_BYTES:
        await message.reply_text("That picture is over 20 MB, more than I can fetch from Telegram. "
                                 "Send it as a photo instead of a file.")
        return
    typing = asyncio.create_task(show_typing(update.effective_chat))
    try:
        async with picture_turn:
            if album:  # its words may have come in while this one waited for its turn
                caption = album_captions.get(album, caption)
            body = await read_picture(message, picture, caption)
    finally:
        typing.cancel()
    if body is None:
        return
    async with hermes_turn:
        # A picture is a new message: whatever waited for a yes before it is dropped. A question
        # about something sent after it, while it was being read, stays open
        if pending is not None and (pending.asked_for or pending.asked_in) < message.message_id:
            pending = None
        receipt = body["receipt"]
        # No previews: Telegram would open an address that is only written in the picture
        for piece in split_message(receipt_reply(receipt) if receipt else picture_reply(body)):
            await message.reply_text(piece, disable_web_page_preview=True)
        if not receipt or not (receipt["shop"] or receipt["total"] is not None):
            return
        if album or pending is not None:  # one question can wait at a time
            await message.reply_text(KEEP_ONE_AT_A_TIME if album else KEEP_LATER)
            return
        if booking := receipt_booking(receipt):
            command = "/bought {key} " + booking
            question = (("" if receipt["currency"] else WHICH_DOLLARS)
                        + BOOK_RECEIPT.format(line=booking))
        else:
            command, question = "/note {key} " + receipt_note(receipt), KEEP_RECEIPT
        await ask_first(message, command, needs_key=True, question=question)
        if pending is not None:
            # A command sent while the picture was being read came before the question: only one
            # sent after the question means the owner moved on
            pending.asked_for, pending.unasked = None, True


async def read_picture(message, picture, caption: str) -> dict | None:
    """What the API read in the picture, or None after telling the owner what went wrong."""
    import httpx
    from urllib.parse import quote
    try:
        async with asyncio.timeout(PICTURE_DOWNLOAD_SECONDS):
            data = bytes(await (await picture.get_file()).download_as_bytearray())
    except Exception as e:  # a timeout too
        logger.error("Could not download a picture (%s)", type(e).__name__)
        await message.reply_text("Could not download the picture from Telegram. Try again.")
        return None
    try:
        # trust_env: a picture must not go through a proxy that the environment names
        async with httpx.AsyncClient(trust_env=False) as client:
            res = await client.post(f"{API_URL}/api/austin/picture", content=data,
                                    headers={**_api_headers(),
                                             "X-Picture-Caption": quote(caption[:CAPTION_CHARS]),
                                             "Content-Type": "application/octet-stream"},
                                    timeout=httpx.Timeout(PICTURE_TIMEOUT_SECONDS,
                                                          connect=PICTURE_CONNECT_SECONDS))
    except Exception as e:
        logger.error("Picture request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return None
    if res.status_code >= 400:
        await message.reply_text(_detail(res) or f"Could not read the picture ({res.status_code}).")
        return None
    try:
        return res.json()
    except ValueError:
        await message.reply_text("Could not read the APEX API's answer about the picture.")
        return None


@owner_only
async def cmd_brief(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/brief: the morning brief now."""
    text = await morning_brief_text(datetime.now(local_zone()))
    for piece in split_message(text):
        await update.effective_message.reply_text(piece, disable_web_page_preview=True)


# ── Google: /today and /inbox ─────────────────────────────────────
# Read-only, and the results go nowhere but the reply: no database, no events, no log lines
# with content, and never Scout or NVIDIA.

GOOGLE_EXPIRED_REPLY = "Google login expired. Run scripts/google_auth.py at the keyboard"
INBOX_SIZE = 10
SNIPPET_CHARS = 120
FIELD_CHARS = 100  # a sender, subject, title or place is cut to this


def decoded(text) -> str:
    """A mail header with any RFC 2047 encoded words (=?UTF-8?B?...?=) decoded."""
    try:
        return str(make_header(decode_header(str(text or ""))))
    except (ValueError, LookupError):
        return str(text or "")


def one_line(text, limit: int = FIELD_CHARS) -> str:
    """Text from outside as a single plain line: whitespace and control characters become one
    space, and a long value is cut."""
    text = " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def local_zone() -> ZoneInfo:
    return ZoneInfo(settings.apex_timezone)


def clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def event_line(event: dict, day: date, zone: ZoneInfo) -> str | None:
    """One calendar event as a line for `day` (a date in `zone`), or None if it is not on that day."""
    title, place = one_line(event.get("summary") or "(no title)"), one_line(event.get("location"))
    suffix = f" — {title}" + (f" @ {place}" if place else "")
    if event.get("all_day"):
        first, last = date.fromisoformat(event["start"]), date.fromisoformat(event["end"])
        return f"All day{suffix}" if first <= day < max(last, first + timedelta(days=1)) else None
    start = datetime.fromisoformat(event["start"]).astimezone(zone)
    end = datetime.fromisoformat(event["end"]).astimezone(zone)
    day_start = datetime.combine(day, time.min, tzinfo=zone)
    day_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    # Overlaps the day; an event with no length counts only at its own moment
    if not (start < day_end and (end > day_start or start == end and start >= day_start)):
        return None
    if start < day_start:  # began on an earlier day
        return f"Until {clock(end)}{suffix}" if end < day_end else f"All day{suffix}"
    return f"{clock(start)}{suffix}"


def safe_event_line(event: dict, day: date, zone: ZoneInfo) -> str | None:
    """event_line, but an event whose times cannot be read is listed on today with its title only."""
    try:
        return event_line(event, day, zone)
    except (TypeError, ValueError, KeyError):
        if day != datetime.now(zone).date():
            return None
        return f"Time unknown — {one_line(event.get('summary') or '(no title)')}"


def today_reply(events: list[dict], now: datetime) -> str:
    zone = now.tzinfo
    blocks = []
    for offset, name in ((0, "Today"), (1, "Tomorrow")):
        day = now.date() + timedelta(days=offset)
        lines = [line for e in events if (line := safe_event_line(e, day, zone))]
        blocks.append(f"{name}, {day.strftime('%a %b')} {day.day}\n"
                      + ("\n".join(lines) if lines else "Nothing on the calendar"))
    return "\n\n".join(blocks) + f"\n\n(times in {zone.key})"


def sender_name(sender: str) -> str:
    name, address = parseaddr(sender or "")
    return one_line(decoded(name) or address or "(unknown sender)")


def email_time(date_header: str, zone: ZoneInfo, now: datetime) -> str:
    try:
        sent = parsedate_to_datetime(date_header)
        if sent.tzinfo is None:  # "-0000" means UTC with no local zone known
            sent = sent.replace(tzinfo=timezone.utc)
        sent = sent.astimezone(zone)
    except (TypeError, ValueError, IndexError, OverflowError):
        return "unknown time"
    if sent.date() == now.date():
        return clock(sent)
    return f"{sent.strftime('%b')} {sent.day}, {clock(sent)}"


def inbox_reply(emails: list[dict], now: datetime) -> str:
    if not emails:
        return "The inbox is empty."
    lines = []
    for n, mail in enumerate(emails, 1):
        lines.append(f"{n}. {sender_name(mail.get('from'))} — {one_line(decoded(mail.get('subject'))) or '(no subject)'}"
                     f" ({email_time(mail.get('date', ''), now.tzinfo, now)})")
        if snippet := one_line(mail.get("snippet"), SNIPPET_CHARS):
            lines.append(f"   {snippet}")
    return "\n".join(lines) + f"\n\n(times in {now.tzinfo.key})"


async def google_call(update: Update, read, *args):
    """Runs a Google helper off the event loop. Returns its answer, or None after replying that
    the login expired (or that Google could not be read). Only the error type is logged."""
    from src.integrations.google import GoogleAuthError
    try:
        return await asyncio.to_thread(read, *args)
    except GoogleAuthError:
        await update.effective_message.reply_text(GOOGLE_EXPIRED_REPLY)
    except Exception as e:
        logger.error("Google read failed: %s", type(e).__name__)
        await update.effective_message.reply_text("Could not read Google right now. Try again in a moment.")
    return None


@owner_only
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from src.integrations import google
    now = datetime.now(local_zone())
    midnight = datetime.combine(now.date(), time.min, tzinfo=local_zone())
    # Two calendar days: tomorrow's midnight is a day after today's, even across a clock change
    end = datetime.combine(now.date() + timedelta(days=2), time.min, tzinfo=local_zone())
    events = await google_call(update, google.list_events_between, midnight, end)
    if events is not None:
        for piece in split_message(today_reply(events, now)):
            await update.effective_message.reply_text(piece, disable_web_page_preview=True)


@owner_only
async def cmd_inbox(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from src.integrations import google
    emails = await google_call(update, google.list_recent_emails, INBOX_SIZE)
    if emails is not None:
        for piece in split_message(inbox_reply(emails, datetime.now(local_zone()))):
            await update.effective_message.reply_text(piece, disable_web_page_preview=True)


# ── Morning brief ─────────────────────────────────────────────────

BRIEF_EMAIL_HOURS = 24  # emails newer than this are in the brief
BRIEF_RETRY_SECONDS = 300
BRIEF_TRIES = 3
BRIEF_LATE_SECONDS = 3 * 3600  # later than this (the PC was asleep), that day's brief is skipped


def sent_at(mail: dict) -> datetime | None:
    try:
        sent = parsedate_to_datetime(mail.get("date", ""))
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc)


def brief_email_lines(emails: list[dict], now: datetime) -> list[str]:
    # The Date header is the sender's: one far in the future is not believed
    # In UTC: in one zone Python adds wall-clock hours, 23 or 25 across a clock change
    now = now.astimezone(timezone.utc)
    since, until = now - timedelta(hours=BRIEF_EMAIL_HOURS), now + timedelta(minutes=10)
    new = [m for m in emails if (sent := sent_at(m)) and since <= sent <= until]
    # All of the newest INBOX_SIZE are new: there may be more
    more = "+" if len(new) == len(emails) >= INBOX_SIZE else ""
    if not new:
        return [f"Email: nothing new in the last {BRIEF_EMAIL_HOURS} hours"]
    return [f"Email, last {BRIEF_EMAIL_HOURS} hours ({len(new)}{more}):",
            *(f"• {sender_name(m.get('from'))} — "
              f"{one_line(decoded(m.get('subject'))) or '(no subject)'}" for m in new)]


class GoogleLoginExpired(Exception):
    pass


async def google_read(what: str, read, *args):
    """A Google helper's answer, or a line saying it could not be read. Only the error type
    is logged. GoogleLoginExpired: the login has expired, so nothing else will work either."""
    from src.integrations.google import GoogleAuthError
    try:
        return await asyncio.to_thread(read, *args), None
    except GoogleAuthError:
        raise GoogleLoginExpired from None
    except Exception as e:
        logger.error("Morning brief: could not read the %s: %s", what, type(e).__name__)
        return None, f"Could not read the {what} this morning."


async def brief_google_lines(now: datetime) -> list[str]:
    """Today's calendar and the new emails; a part Google does not give is a line that says so."""
    from src.integrations import google
    zone = now.tzinfo
    midnight = datetime.combine(now.date(), time.min, tzinfo=zone)
    end = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=zone)
    try:
        events, events_problem = await google_read("calendar", google.list_events_between,
                                                   midnight, end)
        emails, emails_problem = await google_read("email", google.list_recent_emails, INBOX_SIZE)
    except GoogleLoginExpired:
        return [GOOGLE_EXPIRED_REPLY]
    if events_problem:
        calendar = [events_problem]
    else:
        lines = [line for e in events if (line := safe_event_line(e, now.date(), zone))]
        calendar = ["Calendar:", *(lines or ["Nothing on the calendar"])]
    return [*calendar, "", *([emails_problem] if emails_problem else brief_email_lines(emails, now))]


async def brief_apex_lines() -> list[str]:
    """Open tasks and ideas, and the documents score of each project that isn't parked."""
    try:
        summary = await api_json("GET", "/api/dashboard/summary", "fetch the summary")
        projects = await api_json("GET", "/api/projects", "fetch the projects")
        lines = [f"Tasks: {summary['tasks']['open']} open, "
                 f"{summary['tasks']['critical']} critical. Ideas: {summary['ideas']['new']} new"]
        scores = [f"{p['key']} {p['completeness_score']}"
                  for p in sorted((p for p in projects if p["key"] and p.get("stage") != "parked"),
                                  key=lambda p: p["key"])]
    except ApiProblem as e:
        return [str(e)]
    except Exception as e:  # an answer in another shape: the rest of the brief still goes
        logger.error("Morning brief: unexpected API answer: %s", type(e).__name__)
        return ["Could not read the tasks and documents this morning."]
    if scores:
        lines.append("Documents: " + ", ".join(scores))
    return lines


BRIEF_AUTOMATIC_SHOWN = 10
BRIEF_AUTOMATIC_READ = 500  # the most GET /api/approvals gives
# Many at a time, and none needs a look by itself: one line for all of them
BRIEF_COUNTED = {"idea.score": "Scored {n} ideas: see the Ideas page"}


async def brief_automatic_lines(now: datetime) -> list[str]:
    """What APEX did on its own (L4) in the last day, with how to undo it where it can be. A parked
    project's too, on purpose: Hunter hears of everything done without his yes."""
    since = (now - timedelta(days=1)).astimezone(timezone.utc).isoformat()
    try:
        done = await api_json("GET", "/api/approvals", "fetch the automatic actions",
                              params={"level": "L4", "status": "approved", "since": since,
                                      "limit": BRIEF_AUTOMATIC_READ})
        if not done:
            return []
        count = len(done) if len(done) < BRIEF_AUTOMATIC_READ else f"{BRIEF_AUTOMATIC_READ}+"
        # Approved at once when filed: that is not yet done, so each says how it went
        lines = [f"Approved automatically since yesterday ({count}):"]
        for kind, words in BRIEF_COUNTED.items():
            # Only the ones that went well: any other keeps its own line
            fine = [req for req in done if req["type"] == kind and req.get("outcome") == "ok"]
            if len(fine) > 1:
                lines.append(words.format(n=len(fine)))
                done = [req for req in done if req not in fine]
        for req in done[:BRIEF_AUTOMATIC_SHOWN]:
            line = f"{req['key']} {one_line(req['title'], 120)}"
            line += {"ok": " (done)", None: " (no result reported yet)"}.get(
                req.get("outcome"), f" ({req.get('outcome')})")
            if req.get("undo"):
                line += f" — undo: {one_line(req['undo'], 120)}"
            lines.append(line)
    except ApiProblem as e:
        return [str(e)]
    except Exception as e:  # an answer in another shape: the rest of the brief still goes
        logger.error("Morning brief: unexpected approvals answer: %s", type(e).__name__)
        return ["Could not read what was done automatically."]
    if len(done) > BRIEF_AUTOMATIC_SHOWN:
        lines.append("… and more on the dashboard's Approvals page")
    return lines


# ── The brief across projects: what needs attention, Forge's work and open pull requests ──
# Each part reads stored data through the API's own lists, and a part that can't be read is one
# line: the rest of the brief still comes. A parked project is in none of them; only its approval
# requests still count, since each waits for a yes or no

BRIEF_FORGE_SHOWN = 8
BRIEF_PRS_SHOWN = 5   # per project
BRIEF_ALERTS_SHOWN = 5
FORGE_OPEN = ("queued", "planning", "building", "review", "approved")
FORGE_WORDS = {"queued": "queued", "planning": "being planned", "building": "building",
               "review": "waiting for your review", "approved": "approved, not merged yet",
               "merged": "merged", "failed": "failed", "rejected": "rejected",
               "cancelled": "cancelled"}
CI_WORDS = {"success": "CI passing", "failure": "CI failing", "pending": "CI running",
            "partial": "CI passing so far", "none": "no CI", "unknown": "CI not known"}


def _at(iso) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def _brief_part(what: str, read):
    """read()'s lines, or one line saying the part could not be read."""
    try:
        return await read()
    except ApiProblem as e:
        return [str(e)]
    except Exception as e:  # an answer in another shape
        logger.error("Morning brief: unexpected %s answer: %s", what, type(e).__name__)
        return [f"Could not read the {what} this morning."]


async def brief_attention_lines(now: datetime) -> list[str]:
    """Anything broken or waiting: machine alerts, failing CI on a default branch, a GitHub read
    that fails, and approval requests and Grok lessons waiting for Hunter."""
    async def alerts():
        found = await api_json("GET", "/api/machine/alerts", "fetch the machine alerts",
                               params={"include_ended": "false", "limit": BRIEF_ALERTS_SHOWN + 1})
        lines = [f"Machine {a['severity']}: {one_line(a['rule'], 50)} on "
                 f"{one_line(a['sensor'], 60)} ({a['value']:g})"
                 for a in found[:BRIEF_ALERTS_SHOWN]]
        if len(found) > BRIEF_ALERTS_SHOWN:
            lines.append("… and more machine alerts on the dashboard's Machine page")
        return lines

    async def github():
        body = await api_json("GET", "/api/integrations", "fetch the GitHub status",
                              params={"include_parked": "false"})
        lines = []
        for item in body["projects"]:
            key, gh = item["project"]["key"] or item["project"]["name"], item["github"]
            label = one_line(key, 30)
            if gh["state"] == "error":
                lines.append(f"{label}: the last GitHub read failed")
            elif gh["state"] == "stale":
                lines.append(f"{label}: GitHub not read for a while")
            elif gh["state"] == "ok" and gh.get("ci") == "failure":
                branch = one_line(gh.get("default_branch") or "the default branch", 40)
                lines.append(f"{label}: CI failing on {branch}")
        return lines

    async def approvals():
        waiting = await api_json("GET", "/api/approvals", "fetch the approvals",
                                 params={"status": "open", "limit": 100})
        if not waiting:
            return []
        count = len(waiting) if len(waiting) < 100 else "100+"
        word = "request is" if len(waiting) == 1 else "requests are"
        return [f"{count} approval {word} waiting for you: /approvals"]

    async def lessons():
        waiting = (await api_json("GET", "/api/grok", "read Grok's state"))["lessons_proposed"]
        return [f"{lessons_waiting(waiting)}: /grok lessons"] if waiting else []

    lines = [*await _brief_part("machine alerts", alerts), *await _brief_part("GitHub status", github),
             *await _brief_part("approvals", approvals), *await _brief_part("Grok lessons", lessons)]
    return ["Needs attention:", *(lines or ["Nothing that APEX can see"])]


async def brief_findings_lines(now: datetime) -> list[str]:
    """What Oracle's daily look named this morning. Nothing before its first list, or when it is off."""
    async def read():
        daily = await api_json("GET", "/api/findings/daily", "fetch the daily findings")
        if not daily or not daily["on"]:
            return []
        if daily["day"] != now.date().isoformat():
            made = date.fromisoformat(daily["day"])
            return [f"Oracle's findings: today's aren't there yet, the last are of {made:%b} {made.day}: "
                    "/recommend today"]
        return daily["brief"]
    return await _brief_part("daily findings", read)


FORGE_ENDED = ("merged", "failed", "rejected", "cancelled")
FORGE_PAGE = 100  # the API's list gives at most 500; one status rarely has this many


async def brief_forge_lines(now: datetime) -> list[str]:
    """Forge's change requests that are still open, and the ones that ended in the last day.
    Read one status at a time, so old closed requests never crowd out the open ones."""
    async def read():
        since = now.astimezone(timezone.utc) - timedelta(days=1)
        shown, full = [], False
        for status in (*FORGE_OPEN, *FORGE_ENDED):
            params = {"status": status, "limit": FORGE_PAGE, "include_parked": "false"}
            if status in FORGE_ENDED:  # the API filters: a request asked long ago still counts
                params["ended_since"] = since.isoformat()
            found = await api_json("GET", "/api/change-requests", "fetch Forge's requests",
                                   params=params)
            recent = [cr for cr in found if status in FORGE_OPEN or
                      ((ended := _at(cr.get("finished_at") or cr.get("updated_at"))) and ended >= since)]
            shown += recent
            full = full or len(found) >= FORGE_PAGE
        if not shown and not full:
            return ["Forge: nothing open, nothing finished since yesterday"]
        lines = [f"Forge ({len(shown)}{'+' if full else ''}):"]
        for cr in shown[:BRIEF_FORGE_SHOWN]:
            line = f"{cr['key']} {FORGE_WORDS.get(cr['status'], cr['status'])}"
            if cr.get("pr_number"):
                line += f", PR #{cr['pr_number']}"
            lines.append(f"{line}: {one_line(cr['text'], 80)}")
        if len(shown) > BRIEF_FORGE_SHOWN:
            lines.append(f"… and {len(shown) - BRIEF_FORGE_SHOWN} more: /forge status")
        if full:
            lines.append("There may be more: the dashboard's Forge page lists them all")
        return lines
    return await _brief_part("Forge requests", read)


async def brief_pr_lines(now: datetime) -> list[str]:
    """Open pull requests in each project's repo, as Sentinel's GitHub ingestor last read them."""
    async def read():
        body = await api_json("GET", "/api/integrations", "fetch the pull requests",
                              params={"include_parked": "false"})
        lines = []
        for item in body["projects"]:
            gh, prs = item["github"], item["github"].get("open_prs") or []
            if not prs:
                continue
            label = one_line(item["project"]["key"] or item["project"]["name"], 30)
            total = gh.get("open_pr_count") or len(prs)
            more = "+" if gh.get("open_pr_count_capped") else ""
            lines.append(f"{label} ({total}{more} open):")
            for pr in prs[:BRIEF_PRS_SHOWN]:
                ci = CI_WORDS.get(pr.get("ci")) if pr.get("ci") else None
                draft = "draft, " if pr.get("draft") else ""
                tail = f" ({draft}{ci})" if ci else (" (draft)" if draft else "")
                lines.append(f"#{pr['number']} {one_line(pr['title'], 70)}{tail}")
            if total > BRIEF_PRS_SHOWN:
                lines.append(f"… and {total - BRIEF_PRS_SHOWN}{more} more")
        return ["Pull requests:", *lines] if lines else ["Pull requests: none open"]
    return await _brief_part("pull requests", read)


async def morning_brief_text(now: datetime) -> str:
    title = f"Good morning. {now.strftime('%A, %B')} {now.day}"
    automatic = await brief_automatic_lines(now)
    findings = await brief_findings_lines(now)
    return "\n".join([title, "", *await brief_google_lines(now),
                      "", *await brief_attention_lines(now),
                      *(["", *findings] if findings else []),
                      *(["", *automatic] if automatic else []),
                      "", *await brief_forge_lines(now), "", *await brief_pr_lines(now),
                      "", *await brief_apex_lines()])


def seconds_until(clock_time: str, now: datetime) -> float:
    """Seconds from `now` to the next `clock_time` (HH:MM) in now's time zone; on a day the
    clocks skip that time, the moment it is reached in the zone's new time."""
    hour, minute = (int(part) for part in clock_time.split(":"))
    day = now.date()
    while True:
        moment = datetime.combine(day, time(hour, minute), tzinfo=now.tzinfo)
        # A time that does not exist that day is moved on by the gap, as the clocks are
        moment = moment.astimezone(timezone.utc)
        # In UTC: in one zone Python subtracts wall-clock times, across clock changes too
        if moment > now:
            return (moment - now.astimezone(timezone.utc)).total_seconds()
        day += timedelta(days=1)


def retry_wait(error: Exception) -> float | None:
    """Seconds to wait before sending again, or None if sending again cannot help."""
    from telegram.error import BadRequest, NetworkError, RetryAfter
    if isinstance(error, RetryAfter):  # Telegram says how long
        after = error.retry_after
        return after.total_seconds() if hasattr(after, "total_seconds") else float(after)
    if isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        return BRIEF_RETRY_SECONDS  # includes TimedOut
    return None  # BadRequest, Forbidden (the bot was blocked), and the rest


async def send_morning_brief(bot) -> None:
    text = await morning_brief_text(datetime.now(local_zone()))
    # Piece by piece: a piece that was sent is not sent again, and one that fails does not
    # stop the ones after it
    for n, piece in enumerate(split_message(text), 1):
        for tries in range(1, BRIEF_TRIES + 1):
            try:
                await bot.send_message(chat_id=OWNER_ID, text=piece, disable_web_page_preview=True)
                break
            except Exception as e:
                wait = retry_wait(e)
                if wait is None or tries == BRIEF_TRIES:
                    logger.error("Morning brief part %d not sent after %d tries (%s)", n, tries,
                                 type(e).__name__)
                    break
                logger.warning("Morning brief part %d not sent, try %d (%s)", n, tries,
                               type(e).__name__)
                await asyncio.sleep(wait)


def next_brief(clock_time: str, after: datetime) -> datetime:
    """The next time the brief is due after `after`, in UTC."""
    # In UTC, for the same reason as in seconds_until
    return after.astimezone(timezone.utc) + timedelta(seconds=seconds_until(clock_time, after))


async def morning_brief_loop(bot, clock_time: str, step: float = 60):
    """Sends the brief each day at clock_time. Sleeps in short steps and looks at the wall
    clock after each, so a PC that was asleep does not move the brief to later in the day."""
    due = next_brief(clock_time, datetime.now(local_zone()))
    while True:
        now = datetime.now(local_zone())
        left = (due - now).total_seconds()
        if left > 0:
            await asyncio.sleep(min(left, step))
            continue
        if -left > BRIEF_LATE_SECONDS:
            logger.warning("Morning brief skipped: %.0f minutes late (the PC was asleep?)",
                           -left / 60)
            # The first time after the last one that can still be sent: today's, if it was
            # missed by less than BRIEF_LATE_SECONDS
            oldest = now.astimezone(timezone.utc) - timedelta(seconds=BRIEF_LATE_SECONDS)
            due = next_brief(clock_time, oldest.astimezone(local_zone()))
            continue
        try:
            await send_morning_brief(bot)
        except Exception as e:
            logger.error("Morning brief failed: %s", type(e).__name__)
        # From the time it was due: a clock that steps back a little does not send it twice
        after = max(datetime.now(timezone.utc), due)
        due = next_brief(clock_time, after.astimezone(local_zone()))


@owner_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


@owner_only
async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        f"Unknown command. Send /help for available commands."
    )


# ── Debug logging, and commands pasted with something invisible in front ──

# Every command: name -> (handler, block). block=False for the slow ones: research takes
# minutes and Google reads are network calls, and they must not hold up the other commands.
COMMANDS = {
    "start": (cmd_start, True),
    "forge": (cmd_forge, True),
    "scout": (cmd_scout, False),
    "new": (cmd_new, False),
    "today": (cmd_today, False),
    "inbox": (cmd_inbox, False),
    "brief": (cmd_brief, False),
    "help": (cmd_help, True),
    "status": (cmd_status, True),
    "projects": (cmd_projects, True),
    "costs": (cmd_costs, True),
    "bought": (cmd_bought, True),
    "idea": (cmd_idea, True),
    "project": (cmd_project, True),
    "note": (cmd_note, True),
    "task": (cmd_task, True),
    "decide": (cmd_decide, True),
    "missing": (cmd_missing, True),
    "summary": (cmd_summary, True),
    "recommend": (cmd_recommend, True),
    "weekly": (cmd_weekly, True),
    "friction": (cmd_friction, True),
    "build": (cmd_build, True),
    "approvals": (cmd_approvals, True),
    "approve": (cmd_approve, True),
    "reject": (cmd_reject, True),
    "confirm": (cmd_confirm, True),
    "ventures": (cmd_ventures, True),
    "lead": (cmd_lead, True),
    "promote": (cmd_promote, True),
    "pause": (cmd_pause, True),
    "resume": (cmd_resume, True),
    "gpu": (cmd_gpu, True),
    "mode": (cmd_mode, True),
    "fans": (cmd_fans, True),
    "shutdown": (cmd_shutdown, True),
    "reboot": (cmd_reboot, True),
    "ups": (cmd_ups, True),
    "grok": (cmd_grok, True),
}
PASTED_COMMAND_REPLY = ("That looks like a command, but something invisible was in front of the /. "
                        "Try typing the / yourself.")
COMMAND_WORD = re.compile(r"/([A-Za-z0-9_]{1,32})(?:@(\w+))?(?=\s|$)")
LOGGED_WORD_CHARS = 40  # the first word of a text is cut to this in the log


def is_invisible(char: str) -> bool:
    """Whitespace, or a character that shows nothing: zero-width space (U+200B), the byte order
    mark (U+FEFF), no-break space, other spaces, control and format characters."""
    return char.isspace() or unicodedata.category(char) in ("Cf", "Zs", "Zl", "Zp", "Cc")


def split_invisible_prefix(text: str) -> tuple[str, str]:
    """(the invisible or whitespace characters a text starts with, the rest)."""
    end = 0
    while end < len(text) and is_invisible(text[end]):
        end += 1
    return text[:end], text[end:]


def first_word_for_log(text: str | None) -> str | None:
    """Only the first word of a text, for the log, with any invisible characters in front of it
    shown as escapes (\\u200b). Never the rest of the text."""
    if text is None:
        return None
    prefix, rest = split_invisible_prefix(text)
    words = rest.split(maxsplit=1)
    return ascii(prefix[:LOGGED_WORD_CHARS] + (words[0][:LOGGED_WORD_CHARS] if words else ""))


last_command_id: int | None = None  # the newest command message from the owner


def moved_on(waiting: Pending) -> bool:
    """Whether a command came from the owner after the message that made the request: then the
    request is dropped, also if the command was handled while its question was being sent."""
    if last_command_id is None:
        return False
    after = waiting.asked_for if waiting.asked_for is not None else waiting.asked_in
    return last_command_id > after


async def drop_pending_on_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A command from the owner, typed or pasted, drops a request waiting for a yes, like any
    other message: an old yes must never run something after the owner moved on. log_update
    calls it for every update, before the commands (group -1); it replies to nothing."""
    global pending, last_command_id
    user, chat, message = update.effective_user, update.effective_chat, update.message
    if message is None or not user or user.id != OWNER_ID:
        return
    if not chat or chat.id != OWNER_ID or chat.type != "private":
        return
    _, text = split_invisible_prefix(message.text or "")
    if text.startswith("/"):
        pending = None
        sent_in = getattr(message, "message_id", None)
        if isinstance(sent_in, int) and (last_command_id is None or sent_in > last_command_id):
            last_command_id = sent_in


async def log_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Logs every update that reaches the bot, from anyone: its id, the chat type, whether the
    sender is the owner, and only the first word of its text. Replies to nothing. An owner's
    command first drops a plain-language request waiting for a yes."""
    await drop_pending_on_command(update, context)
    user, chat, message = update.effective_user, update.effective_chat, update.effective_message
    logger.info("Update %s: chat_type=%s owner=%s first_word=%s", update.update_id,
                chat.type if chat else None, bool(user and user.id == OWNER_ID),
                first_word_for_log(message.text if message else None))


class _RetypedMessage:
    """A message with another text. Everything else comes from the real message."""

    def __init__(self, message, text: str):
        self._message, self.text = message, text

    def __getattr__(self, name):
        return getattr(self._message, name)


class _RetypedUpdate:
    """An update whose message has another text, for handing to a command handler."""

    def __init__(self, update: Update, text: str):
        self._update = update
        self.effective_message = self.message = _RetypedMessage(update.effective_message, text)

    def __getattr__(self, name):
        return getattr(self._update, name)


class _PastedCommand(filters.MessageFilter):
    """A text message that has invisible or whitespace characters, then a "/" (so it is not
    a command to Telegram, but looks like one). Ordinary messages never reach cmd_pasted."""

    def filter(self, message) -> bool:
        prefix, rest = split_invisible_prefix(message.text or "")
        return bool(prefix) and rest.startswith("/")


PASTED_COMMAND = _PastedCommand(name="PastedCommand")


@owner_only
async def cmd_pasted(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A text that is not a command because something invisible comes before its "/" (a pasted
    command often carries a zero-width space or a no-break space): strip it and run the command.
    Telegram only treats a message as a command if the / is its first character."""
    message = update.effective_message
    text = message.text or ""
    prefix, cleaned = split_invisible_prefix(text)
    if not prefix or not cleaned.startswith("/"):
        return  # an ordinary message
    found = COMMAND_WORD.match(cleaned)
    username = (getattr(context.bot, "username", None) or "").lower()
    entry = COMMANDS.get(found.group(1).lower()) if found else None
    if entry is None or (found.group(2) and username and found.group(2).lower() != username):
        await message.reply_text(PASTED_COMMAND_REPLY)
        return
    logger.info("Command /%s sent with %d invisible character(s) in front: handled as typed",
                found.group(1).lower(), len(prefix))
    context.args = cleaned.split()[1:]
    await entry[0](_RetypedUpdate(update, cleaned), context)


def build_app() -> Application:
    app = (Application.builder().token(settings.telegram_bot_token)
           .request(sending.ReplyRequest())
           .post_init(start_background).post_shutdown(stop_background).build())
    # Group -1 runs before the commands (group 0), and does not stop them
    app.add_handler(TypeHandler(Update, log_update), group=-1)
    for name, (handler, block) in COMMANDS.items():
        app.add_handler(CommandHandler(name, handler, block=block))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & PASTED_COMMAND, cmd_pasted,
                                   block=False))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    # Only new messages: correcting a typo in an old one must not ask it again
    app.add_handler(MessageHandler(filters.TEXT & filters.UpdateType.MESSAGE, chat_message,
                                   block=False))
    app.add_handler(MessageHandler(filters.VOICE & filters.UpdateType.MESSAGE,
                                   voice_message, block=False))
    app.add_handler(MessageHandler((filters.PHOTO | filters.Document.IMAGE)
                                   & filters.UpdateType.MESSAGE, picture_message, block=False))
    return app


def run():
    if not settings.apex_internal_key:
        raise SystemExit("APEX_INTERNAL_KEY is not set: the bot cannot call the API")
    if not settings.apex_owner_bot_key:
        logger.warning("APEX_OWNER_BOT_KEY is not set: approvals and /resume from Telegram are off")
    logger.info(f"Starting APEX Telegram bot (owner: {OWNER_ID})")
    app = build_app()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    run()
