"""The Covert stop test: proves on the real PC that the overnight batch stops when the PC leaves
Covert mode (master plan, Stage 3, Dec 23: the batch starts on /mode covert, confirmed there;
its stop on leaving Covert was untested).

In ~/repos/apex-control, with the PC in Covert (/mode covert, approved):

    .venv/bin/python -m src.covert_drill               # waits up to 15 minutes for you to leave
    .venv/bin/python -m src.covert_drill --minutes 5
    .venv/bin/python -m src.covert_drill --quiet       # prints only, no Austin message

Then switch away (/mode normal, approved). It runs a stand-in for the batch's work under the
very watch a real run has (night_batch.until_left_covert): every COVERT_CHECK_SECONDS it reads
the mode, and stops the work once the PC has left Covert. When it stops, it says how long after
the switch away that was, here and through Austin.

The stand-in only waits: no model, no GPU, no PR comment, no draft, no scheduler job. It leaves
the batch's own record of which switch to Covert has had its run alone, so the real batch still
runs for this switch if NIGHT_BATCH_ENABLED is true (and then stops on the same switch away, with
its own Austin report). Nothing on the PC is changed: the mode switches are Hunter's.

Exit status: 0 the stand-in stopped in time; 1 it didn't (not in Covert to begin with, still in
Covert at the end, or stopped late); 2 the mode can't be read, so the test can't tell (also when
the stop came but the time of the switch away can't be read).
"""
import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

from src import night_batch
from src.config import get_settings

DEFAULT_MINUTES = 15
# How late after the switch away a stop still passes: one look's wait, plus a read of the mode
LATE_SLACK_SECONDS = 15


@dataclass
class Result:
    ok: bool
    text: str
    code: int
    ran: bool = True  # the stand-in ran: only then does Austin hear of it


async def switched_away(since: datetime) -> dict | None:
    """The first switch away from Covert done with success after since (label, key, at), or
    None. The first one, so a second switch before the stop can't make a late stop look on
    time."""
    from src.db.session import AsyncSessionLocal
    from src.machine import morpheus
    async with AsyncSessionLocal() as db:
        return await morpheus.first_switch_away(db, night_batch.COVERT, since)


def utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


async def drill(minutes: float = DEFAULT_MINUTES, work=None) -> Result:
    """The test itself. Prints what to do and what it sees. work: the stand-in's own wait, a
    coroutine function (the tests'); by default it waits the minutes out."""
    began = datetime.now(timezone.utc)
    stay, known = await night_batch.covert_now()
    if not known:
        return Result(False, "Could not read the machine mode, so the test didn't start.", 2,
                      ran=False)
    if stay is None:
        return Result(False, "The PC isn't in Covert mode. Switch to it first (/mode covert, "
                             "then approve it), and run this again.", 1, ran=False)
    since = utc(stay["at"]) if stay.get("at") else began
    limit = night_batch.COVERT_CHECK_SECONDS + LATE_SLACK_SECONDS
    print(f"In Covert since its switch {stay['key']}. A stand-in batch is running: it only "
          f"waits (no model, GPU or PR comments). Switch away now (/mode normal, then approve "
          f"it): it should stop within {limit} seconds of the switch. Waiting up to "
          f"{minutes:g} minutes.", flush=True)
    stopped = asyncio.Event()

    async def stand_in() -> None:
        try:
            await (work() if work else asyncio.sleep(minutes * 60))
        except asyncio.CancelledError:
            stopped.set()
            raise

    reads: list = []  # each read of the mode during the watch that worked
    left = await night_batch.until_left_covert(stand_in(), reads=reads)
    at = datetime.now(timezone.utc)
    if not left:
        worked = [r for r in reads if not isinstance(r, Exception)]
        if reads and not worked:
            return Result(False, f"The machine mode couldn't be read at all during the "
                                 f"{minutes:g} minutes, so the test can't tell whether the "
                                 f"stop works.", 2)
        # No look at all (a wait shorter than one look): Covert as the test began, so still in it
        if worked and worked[-1] is None:
            # The watch saw the PC out of Covert, but the stand-in ended first: not a stop
            return Result(False, "The PC left Covert but the stand-in batch was not stopped: "
                                 "stop-on-leave failed.", 1)
        return Result(False, f"Still in Covert after {minutes:g} minutes, so nothing was "
                             f"stopped. Run it again and switch away sooner.", 1)
    if not stopped.is_set():
        return Result(False, "The PC left Covert but the stand-in batch was not stopped: "
                             "stop-on-leave failed.", 1)
    try:
        away = await switched_away(since)
    except Exception as e:
        away = None
        logging.getLogger(__name__).warning("Could not read the switch away (%s)",
                                            type(e).__name__)
    if not away or not away.get("at"):
        # The stop happened, but without its time it can't be called on time
        return Result(False, "Covert stop test: the stand-in batch stopped once the PC left "
                             "Covert, but when the switch away was done couldn't be read, so "
                             "the test can't say it stopped in time. Run it again.", 2)
    after = max(0, round((at - utc(away["at"])).total_seconds()))
    where = f"the switch to {away['label']} ({away['key']})"
    if after > limit:
        return Result(False, f"Covert stop test: the stand-in batch stopped {after} s after "
                             f"{where}, later than the {limit} s it should take.", 1)
    return Result(True, f"Covert stop test passed: the stand-in batch stopped {after} s after "
                        f"{where}.", 0)


async def tell(text: str) -> bool:
    settings = get_settings()
    if not (settings.telegram_bot_token and settings.telegram_owner_chat_id):
        return False
    from src.supervisor import send
    return await send(settings.telegram_bot_token, settings.telegram_owner_chat_id, f"🧪 {text}")


async def main_async(minutes: float, quiet: bool) -> int:
    result = await drill(minutes)
    print(result.text)
    if not quiet and result.ran and not await tell(result.text):
        print("(Austin's message could not be sent.)")
    return result.code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.covert_drill",
                                     description="Test that the Covert overnight batch stops "
                                                 "when the PC leaves Covert mode.")
    parser.add_argument("--minutes", type=float, default=DEFAULT_MINUTES,
                        help=f"how long to wait for the switch away (default {DEFAULT_MINUTES})")
    parser.add_argument("--quiet", action="store_true", help="print only; no Austin message")
    args = parser.parse_args(argv)
    if not 0 < args.minutes <= 180:
        parser.error("--minutes must be more than 0 and at most 180")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    return asyncio.run(main_async(args.minutes, args.quiet))


if __name__ == "__main__":
    sys.exit(main())
