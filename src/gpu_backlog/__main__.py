"""The nightly GPU backlog by hand, in ~/repos/apex-control:

    .venv/bin/python -m src.gpu_backlog                   # which kinds of work this PC can do, so far
    .venv/bin/python -m src.gpu_backlog check             # what is set up, and one question to each model
    .venv/bin/python -m src.gpu_backlog check --claude    # one to Claude too: paid, 5 cents at most
    .venv/bin/python -m src.gpu_backlog run               # its work now, whatever the hour

With GPU_BACKLOG=false, run does nothing and says so: the setting is the off switch for all of this work.
For one time only, put GPU_BACKLOG=true in front of the command.

run stops like the nightly job does once something else wants the GPU. From a shell it can't see what
runs in the API's own queue, only its holds, /pause and how busy the card is.
"""
import argparse
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from src.config import get_settings
from src.db.session import AsyncSessionLocal, engine
from src.gpu_backlog import bench, claude
from src.gpu_backlog.run import card_busy, run_round, wanted
from src.gpu_backlog.samples import NOTES
from src.llm import ProviderError


def local_now(settings) -> datetime:
    return datetime.now(ZoneInfo(settings.apex_timezone))


def limits(settings, tonight, total) -> str:
    return (f"Claude: {'on' if settings.gpu_backlog_claude else 'off (GPU_BACKLOG_CLAUDE)'}. Spent "
            f"{bench.dollars(float(total))} of ${settings.gpu_backlog_claude_total_usd:.2f} in all, "
            f"{bench.dollars(float(tonight))} of ${settings.gpu_backlog_claude_night_usd:.2f} tonight")


async def show(settings) -> int:
    now = local_now(settings)
    async with AsyncSessionLocal() as db:
        found = await bench.results(db, now)
        try:
            print(limits(settings, *await claude.spent(db, now)))
        except claude.LimitReached as e:
            print(f"Claude: {e}")
    for result in found:
        print(f"\n{result.job.name}: {bench.in_words(result)}")
        if money := bench.money_words(result):
            print(f"  {money}")
        for m in result.models:
            mark = "-" if m.mark is None else f"{m.mark:.0%}"
            speed = "" if m.seconds is None else f", {m.seconds:.0f} s an answer"
            print(f"  {m.model}: {mark}, {m.right} of {len(result.job.samples)} right every time "
                  f"in {m.rounds} round(s){speed}")
        if result.claude_answers:
            mark = "-" if result.claude_mark is None else f"{result.claude_mark:.0%}"
            print(f"  {claude.MODEL}: {mark}, {result.claude_right} of {len(result.job.samples)} right")
        if result.job.note:
            print(f"  {result.job.note}")
    print("\nThese are recommendations: no job was moved.")
    return 0


async def check(settings, paid: bool) -> int:
    wrong = 0
    print(f"GPU_BACKLOG: {'on' if settings.gpu_backlog else 'false, so nothing runs'}, "
          f"hours {settings.gpu_backlog_hours} ({settings.apex_timezone})")
    print("The GPU now: " + (await wanted() or await card_busy() or "free"))
    sample = NOTES.samples[0]
    for name, spec in bench.LocalModel.models.items():
        # A game, say, also one that began just now: a model would take its memory
        if reason := await wanted() or await card_busy():
            wrong += 1
            print(f"{spec.model}: not asked ({reason}). Run this again when the GPU is free")
            continue
        try:
            await bench.local_model(name, settings).complete(
                NOTES.system, sample.question, task_type=bench.TASK, sensitive=False)
            print(f"{spec.model}: ok")
        except ProviderError as e:
            wrong += 1
            print(f"{spec.model}: {e}")
    if paid:
        wrong += await _check_claude(settings)
    async with AsyncSessionLocal() as db:
        try:
            print(limits(settings, *await claude.spent(db, local_now(settings))))
        except claude.LimitReached as e:
            wrong += 1
            print(f"Claude: {e}")
    return int(wrong > 0)


async def _check_claude(settings) -> int:
    """One sample it has no answer to yet, so the money isn't spent for the check alone."""
    try:
        async with AsyncSessionLocal() as db:
            asked = await claude.questions(db)
        now = local_now(settings)
        tries = {s: claude.tries_of(NOTES, s, asked) for s in NOTES.samples}
        sample = next((s for s in NOTES.samples
                       if claude.settled(tries[s], claude.night_of(now)) is None), None)
        if sample is None:
            answered = any(a.said is not None for those in tries.values() for a in those)
            print(f"{claude.MODEL}: ok (its answers are there already, so it wasn't asked)" if answered
                  else f"{claude.MODEL}: not asked, it gave no answer to any of these before")
            return int(not answered)
        answer = await claude.ask(NOTES, sample, settings, now)
    except (claude.LimitReached, claude.AlreadyAsked, claude.Unanswered) as e:
        print(f"{claude.MODEL}: {e}")
        return 1
    print(f"{claude.MODEL}: ok, for {bench.dollars(float(answer.counted))}")
    return 0


async def run(settings) -> int:
    if not settings.gpu_backlog:
        print("The GPU backlog is off (GPU_BACKLOG=false), so nothing was run. To run it this once:\n"
              "GPU_BACKLOG=true .venv/bin/python -m src.gpu_backlog run")
        return 1
    print("Working. Ctrl+C stops it: what is done is kept.")
    done = await run_round(settings, any_hour=True)
    for line in (*done.done, *done.notes):
        print(line)
    print(f"Stopped: {done.stopped}" if done.stopped else
          "All done." if done.done else "There was nothing to do.")
    return 0


async def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.gpu_backlog",
                                     description="What the GPU does at night, and what came of it.")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("show", help="which kinds of work this PC can do, so far (the default)")
    checks = commands.add_parser("check", help="what is set up, and one question to each model")
    checks.add_argument("--claude", action="store_true", help="ask Claude one question too (paid)")
    commands.add_parser("run", help="do its work now, whatever the hour")
    args = parser.parse_args(argv)
    settings = get_settings()
    if args.command == "check":
        return await check(settings, args.claude)
    if args.command == "run":
        return await run(settings)
    return await show(settings)


async def _closing() -> int:
    try:
        return await _main()
    finally:
        await engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(_closing()))


if __name__ == "__main__":
    main()
