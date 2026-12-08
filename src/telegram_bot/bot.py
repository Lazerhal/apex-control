import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    ContextTypes, filters
)
from src.config import get_settings
from src.forge_rules import PROJECT_KEY_PATTERN

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

settings = get_settings()
OWNER_ID = int(settings.telegram_owner_chat_id)


def owner_only(func):
    """Decorator — silently drops messages not from owner."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or update.effective_user.id != OWNER_ID:
            logger.warning(f"Blocked message from non-owner: {update.effective_user}")
            return
        return await func(update, context)
    return wrapper


@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "APEX Control Bot online.\n\n"
        "Commands:\n"
        "/status — portfolio summary\n"
        "/projects — list projects\n"
        "/idea <title> | <description> — log an idea\n"
        "/costs — cost summary\n"
        "/forge <KEY> <request> — queue a Forge change request\n"
        "/forge status — the last 5 change requests\n"
        "/scout <question> — research a question on the web\n"
        "/scout private <question> — offline: the local model only, no search\n"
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
                await update.message.reply_text("Could not reach APEX API.")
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
            await update.message.reply_text(text)
    except Exception as e:
        logger.error(f"Status error: {e}")
        await update.message.reply_text(f"Error fetching status: {e}")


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
                await update.message.reply_text("Could not fetch projects.")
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
            await update.message.reply_text("\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


@owner_only
async def cmd_costs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            res = await client.get(
                "http://localhost:8001/api/projects",
                headers={"X-Bot-Auth": settings.apex_internal_key},
                timeout=10
            )
            projects = res.json()
            total = sum(p["monthly_cost_usd"] for p in projects)
            lines = ["Monthly Costs\n" + "="*28]
            for p in projects:
                if p["monthly_cost_usd"] > 0:
                    lines.append(f"  {p['name']}: ${p['monthly_cost_usd']:.2f}")
            lines.append(f"\nTotal: ${total:.2f}/mo")
            lines.append(f"Annual: ${total*12:.2f}/yr")
            await update.message.reply_text("\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


@owner_only
async def cmd_idea(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    text = " ".join(context.args) if context.args else ""
    if "|" not in text:
        await update.message.reply_text(
            "Usage: /idea <title> | <description>\n"
            "Example: /idea New tool | A calculator for X"
        )
        return
    parts = text.split("|", 1)
    title = parts[0].strip()
    description = parts[1].strip()
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(
                "http://localhost:8001/api/ideas",
                headers={"X-Bot-Auth": settings.apex_internal_key},
                json={"title": title, "raw_description": description, "source": "telegram"},
                timeout=10
            )
            if res.status_code == 201:
                idea = res.json()
                await update.message.reply_text(
                    f"Idea logged\n"
                    f"Title: {idea['title']}\n"
                    f"Status: {idea['status']}"
                )
            else:
                await update.message.reply_text(f"Failed to log idea: {res.status_code}")
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")


# ── Forge ─────────────────────────────────────────────────────────

API_URL = "http://localhost:8001"
FORGE_USAGE = (
    "Usage:\n"
    "/forge <KEY> <request> — queue a change request, e.g. /forge APX Add a health check\n"
    "/forge status — the last 5 change requests"
)
# Status changes Hunter hears about, and how often the bot looks for them
FORGE_NOTIFY = frozenset({"building", "review", "failed"})
FORGE_POLL_SECONDS = 15
FORGE_EVENT_WINDOW = 100
MAX_REASON = 500
# A notice that keeps failing (e.g. Telegram refuses its text) is given up after this many
# polls, so it cannot hold back the ones after it for long
MAX_NOTIFY_ATTEMPTS = 20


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
                                    json={"project": key, "text": request}, timeout=10)
    except Exception as e:
        logger.error("Forge request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code == 201:
        await message.reply_text(f"{res.json()['key']} queued")
    elif res.status_code == 404:
        await message.reply_text(f"Unknown project key {key}.\n\n{FORGE_USAGE}")
    else:
        await message.reply_text(
            f"Could not queue the request ({res.status_code}): {_detail(res)}".strip())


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


# ── Scout ─────────────────────────────────────────────────────────

SCOUT_USAGE = ("Usage:\n/scout <question> — research a question on the web\n"
               "/scout private <question> — offline: the local model only, no search\n"
               "(a first word of \"private\" always means offline)")
SCOUT_OFFLINE_MARK = "Offline answer, no sources (local model, no web search)."
# Longer than the API's own worst case: search, pages, NVIDIA, then the local model
SCOUT_TIMEOUT_SECONDS = 400
SCOUT_MAX_SOURCES = 5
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


def scout_reply(result: dict) -> str:
    lines = [SCOUT_OFFLINE_MARK + "\n"] if result.get("offline") else []
    lines.append(result.get("answer", "").strip())
    sources = (result.get("sources") or [])[:SCOUT_MAX_SOURCES]
    if sources:
        lines.append("\nSources:")
        lines += [f"[{n}] {s.get('title') or s['url']}\n{s['url']}"
                  for n, s in enumerate(sources, 1)]
    lines.append(f"\n(answered by {result.get('provider_used', 'unknown')})")
    return "\n".join(lines)


@owner_only
async def cmd_scout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import httpx
    message = update.effective_message
    parts = (message.text or "").split(maxsplit=1)
    question = parts[1].strip() if len(parts) == 2 else ""
    # "private" as the first word, followed by any space or a line break (or ":" / ","), means
    # offline. Splitting on spaces alone would send "private\n<question>" to the web.
    words = question.split(maxsplit=1)
    sensitive = bool(words) and words[0].rstrip(":,").lower() == "private"
    if sensitive:
        question = words[1].strip() if len(words) == 2 else ""
    if not question:
        await message.reply_text(SCOUT_USAGE)
        return
    await message.reply_text("Answering offline with the local model..." if sensitive
                             else "Researching...")
    try:
        async with httpx.AsyncClient() as client:
            res = await client.post(f"{API_URL}/api/scout/research", headers=_api_headers(),
                                    json={"question": question, "sensitive": sensitive},
                                    timeout=SCOUT_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error("Scout request error: %s", type(e).__name__)
        await message.reply_text("Could not reach the APEX API.")
        return
    if res.status_code != 200:
        await message.reply_text(f"Scout failed ({res.status_code}): {_detail(res)}".strip())
        return
    # Plain text, no Markdown: the answer is built from web pages
    for piece in split_message(scout_reply(res.json())):
        await message.reply_text(piece, disable_web_page_preview=True)


@owner_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


@owner_only
async def unknown_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Unknown command. Send /help for available commands."
    )


def build_app() -> Application:
    app = (Application.builder().token(settings.telegram_bot_token)
           .post_init(start_forge_watch).post_shutdown(stop_forge_watch).build())
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("forge", cmd_forge))
    # Research takes minutes: it must not hold up the other commands
    app.add_handler(CommandHandler("scout", cmd_scout, block=False))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("projects", cmd_projects))
    app.add_handler(CommandHandler("costs", cmd_costs))
    app.add_handler(CommandHandler("idea", cmd_idea))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    return app


def run():
    if not settings.apex_internal_key:
        raise SystemExit("APEX_INTERNAL_KEY is not set: the bot cannot call the API")
    logger.info(f"Starting APEX Telegram bot (owner: {OWNER_ID})")
    app = build_app()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    run()
