"""The grok-review job, with the fake gh and grok of test_grok_review: nothing reaches GitHub or xAI."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src import grok_auto_review as auto
from src import grok_review as gr
from src.config import get_settings
from src.grok_review import ReviewError
from src.scheduler.jobs import StillFailing
from tests.test_grok_review import INIT, SHA, pull
from tests.test_grok_review import fakes  # noqa: F401 (a fixture)

SETTLE = auto.SETTLE_SECONDS
APX = gr.REPO.lower()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
async def fresh(monkeypatch):
    for memory in (auto._first_seen, auto._tries, auto._wait_until, auto._reviewed, auto._given_up,
                   auto._reported, auto._running):
        memory.clear()
    settings = get_settings()
    monkeypatch.setattr(auto, "get_settings", lambda: settings)
    yield settings
    await auto.stop_reviews()


def use(monkeypatch, settings, **changes):
    monkeypatch.setattr(auto, "get_settings", lambda: settings.model_copy(update=changes))


def listed(number=39, commit=SHA, **changes) -> dict:
    return {**pull(headRefOid=commit), "number": number, "isDraft": False, **changes}


def comment(body, login="Lazerhal") -> dict:
    return {"user": {"login": login}, "body": body}


def posted(fakes) -> list[str]:
    """The numbers of the PRs that got a comment, in order."""
    return [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]]


async def finished():
    """Every review under way ends, and those that start after them."""
    while auto._tasks:
        await asyncio.wait(list(auto._tasks))


async def look(clock):
    """One run of the job, and all it starts."""
    try:
        await auto.review_new_commits(clock)
    finally:
        await finished()


async def look_twice(clock, settled=True):
    """The first look only sees the commits; the second, a settle time later, starts their reviews."""
    await look(clock)
    clock.now += SETTLE if settled else SETTLE - 1
    await look(clock)


async def test_a_new_commit_is_reviewed_once_it_has_settled(fakes):
    fakes.github(open=[listed()])
    clock = Clock()
    await look_twice(clock, settled=False)
    assert fakes.seen is None
    clock.now += 1
    await look(clock)
    assert posted(fakes) == ["39"] and f"Grok review of {SHA[:7]}" in fakes.comment
    # Reviewed: not again, and its comments are not read again
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    await look(clock)
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


@pytest.mark.parametrize("ago, starts", [(SETTLE + 5, True), (SETTLE - 60, False), (-3600, False)])
async def test_a_push_that_settled_before_the_first_look_is_reviewed_at_once(fakes, ago, starts):
    updated = datetime.now(timezone.utc) - timedelta(seconds=ago)
    fakes.github(open=[listed(updatedAt=f"{updated:%Y-%m-%dT%H:%M:%SZ}")])
    await look(Clock())
    assert (fakes.comment is not None) == starts


@pytest.mark.parametrize("change", [
    {"isDraft": True}, {"isDraft": None}, {"isCrossRepository": True}, {"state": "CLOSED"},
    {"author": {"login": "someone"}}, {"headRefOid": None},
])
async def test_other_prs_are_left_alone(fakes, change):
    fakes.github(open=[listed(**change)])
    await look_twice(Clock())
    assert fakes.seen is None


async def test_a_commit_with_a_review_is_skipped(fakes):
    other = [comment(f"### Grok review of {SHA[:7]}", login="stranger")] * 120
    fakes.github(open=[listed()], comments={"39": other + [comment(f"### Grok review of {SHA[:7]}\n\nx")]})
    await look_twice(Clock())
    assert fakes.seen is None
    pages = [call[1] for call in fakes.gh_calls if call[0] == "api"]
    assert pages[-1].endswith("page=2")


async def test_a_review_by_someone_else_does_not_count(fakes):
    fakes.github(open=[listed()], comments={"39": [comment(f"### Grok review of {SHA[:7]}", "x")]})
    await look_twice(Clock())
    assert fakes.comment


async def test_every_due_pr_after_one_look_lowest_number_first(fakes):
    fakes.github(open=[listed(number=41), listed()])
    await look_twice(Clock())
    assert len(fakes.calls) == 4  # the review and its check, of each
    assert posted(fakes) == ["39", "41"]


class FakeReview:
    """Stands in for review(): the PRs in `failing` fail."""
    def __init__(self, failing=()):
        self.failing, self.numbers = set(failing), []

    async def __call__(self, number, settled, repo=gr.REPO, allowed=None):
        self.numbers.append(number)
        if number in self.failing:
            raise ReviewError("Grok stopped without a review.")
        return f"https://github.com/x/pull/{number}#c"


class HeldReview:
    """Stands in for review(): each one goes on until end() lets it. The PRs in `failing` fail then."""
    def __init__(self):
        self.started, self.gates, self.failing = [], {}, set()

    async def __call__(self, number, settled, repo=gr.REPO, allowed=None):
        self.started.append((number, settled))
        gate = self.gates[number] = asyncio.Event()
        await gate.wait()
        if number in self.failing:
            raise ReviewError("Grok stopped without a review.")
        return f"https://github.com/x/pull/{number}#c"

    async def end(self, number):
        """This one ends, and the look after it has started what it may."""
        others = {task for task in auto._tasks}
        self.gates[number].set()
        await asyncio.wait(others, return_when=asyncio.FIRST_COMPLETED)
        await asyncio.sleep(0)

    @property
    def numbers(self):
        return [number for number, _ in self.started]


@pytest.fixture
def held(monkeypatch):
    review = HeldReview()
    monkeypatch.setattr(auto, "review", review)

    async def none_today():
        return 0
    monkeypatch.setattr(auto, "reviews_today", none_today)
    return review


async def begin(clock):
    """One run of the job; the reviews it starts are under way after it."""
    await auto.review_new_commits(clock)
    await asyncio.sleep(0)


async def test_a_long_review_does_not_keep_the_next_look_from_new_commits(fakes, held):
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)  # the job's run is over, the review is not
    assert held.numbers == [39]
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock.now += 300
    await begin(clock)
    assert (APX, 41, SHA) in auto._first_seen and held.numbers == [39]  # one at a time
    clock.now += 300
    await held.end(39)
    assert held.numbers == [39, 41]  # at once, not at the job's next run
    await held.end(41)
    assert auto._reviewed == {(APX, 39, SHA), (APX, 41, SHA)} and not auto._running


async def test_as_many_at_once_as_the_setting_says(fakes, held, monkeypatch, fresh):
    use(monkeypatch, fresh, grok_reviews_at_once=2)
    fakes.github(open=[listed(number=n) for n in (39, 40, 41, 42)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    await begin(clock)  # another look starts no review twice
    assert held.numbers == [39, 40]
    await held.end(40)
    assert held.numbers == [39, 40, 41]  # the long one, #39, only takes up its own place
    await held.end(41)
    assert held.numbers == [39, 40, 41, 42]


async def test_a_newer_commit_waits_for_the_review_of_its_pr(fakes, held, monkeypatch, fresh):
    use(monkeypatch, fresh, grok_reviews_at_once=2)
    fakes.github(open=[listed()])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    fakes.github(open=[listed(commit="e" * 40)])
    for _ in range(2):
        clock.now += SETTLE
        await begin(clock)
    assert held.started == [(39, SHA)]
    await held.end(39)
    assert held.started == [(39, SHA), (39, "e" * 40)]


async def test_the_daily_cap_counts_the_reviews_under_way(fakes, held, monkeypatch, fresh):
    use(monkeypatch, fresh, grok_reviews_at_once=4, grok_reviews_per_day=2)
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    assert held.numbers == [39, 40]
    assert (APX, 41, SHA) not in auto._tries  # no try used up


@pytest.mark.parametrize("cap, started", [(1, [39]), (2, [39, 41])])
async def test_a_review_that_ends_during_the_count_still_counts(fakes, held, monkeypatch, fresh, cap,
                                                                started):
    use(monkeypatch, fresh, grok_reviews_at_once=2, grok_reviews_per_day=cap)
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)

    async def count():
        # The database answers with none, and then #39 is logged and ends
        held.gates[39].set()
        while (APX, 39) in auto._running:
            await asyncio.sleep(0)
        return 0
    monkeypatch.setattr(auto, "reviews_today", count)
    fakes.github(open=[listed(number=39), listed(number=41)])
    auto._first_seen[(APX, 41, SHA)] = clock.now - SETTLE
    auto._reviewed.add((APX, 39, SHA))
    monkeypatch.setattr(auto, "_review_then_look", only_review)
    await begin(clock)
    assert held.numbers == started


async def only_review(pr, allowed, now):
    """_review_then_look() without the look after it."""
    await auto._review_one(pr, allowed, now)


async def test_a_pr_that_a_hand_run_is_reviewing_is_left_to_it(fakes):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    with gr.only_review(gr.REPO, 39):
        await look_twice(clock)
        assert posted(fakes) == ["41"]  # the others get theirs
        assert auto._tries[(APX, 39, SHA)] == 0  # not a try
    clock.now += SETTLE
    await look(clock)
    assert posted(fakes) == ["41", "39"]  # the hand run posted nothing


async def test_a_review_posted_since_the_look_is_not_made_again(fakes, monkeypatch):
    fakes.github(open=[listed()], comments={"39": [comment(f"### Grok review of {SHA[:7]}")]})

    async def not_yet(repo, number, commit):
        return False
    monkeypatch.setattr(auto, "has_review", not_yet)  # what the look saw
    await look_twice(Clock())
    assert fakes.seen is None and (APX, 39, SHA) in auto._reviewed


async def test_a_review_that_was_not_logged_still_counts(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    monkeypatch.setattr(gr, "_unlogged", {})

    async def not_stored(*args, **kwargs):
        return False
    monkeypatch.setattr(gr, "log_run", not_stored)
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    await look_twice(clock)  # reached Grok, its run was not stored
    assert await db.fetchval("select count(*) from model_runs where task_type = 'grok.review'") == 0
    assert gr.unlogged_today() == 1
    # Counted later too: one more, then the day's limit
    for commit in ("d" * 40, "e" * 40):
        fakes.github(pull(headRefOid=commit), open=[listed(commit=commit)])
        clock.now += 1
        await look_twice(clock)
    assert gr.unlogged_today() == 2
    assert posted(fakes) == ["39", "39"]


async def test_a_failure_before_grok_does_not_count(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=1)
    monkeypatch.setattr(gr, "_unlogged", {})
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    fake = FakeReview(failing={39, 40})  # e.g. the PR moved on: Grok never asked
    monkeypatch.setattr(auto, "review", fake)
    await look_twice(Clock())
    assert fake.numbers == [39, 40, 41]


async def test_every_pr_given_up_on_is_named_until_the_supervisor_has_looked(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(failing={39, 41}))
    await look_twice(clock)  # the first failures are only logged
    clock.now += auto.RETRY_SECONDS
    await look(clock)  # the last ones come after this run of the job
    named = r"PR #39 .*; Lazerhal/apex-control PR #41 "
    with pytest.raises(ReviewError, match=named):
        await look(clock)
    clock.now += auto.REPORT_SECONDS - 1
    with pytest.raises(StillFailing, match=named):  # no second job.failed event
        await look(clock)
    clock.now += 1
    await look(clock)


async def test_a_pr_given_up_on_is_reported_no_more_once_it_has_a_new_commit(fakes, monkeypatch):
    monkeypatch.setattr(auto, "TRIES", 1)
    fakes.github(open=[listed()])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(failing={39}))
    await look_twice(clock)
    with pytest.raises(ReviewError, match="PR #39"):
        await look(clock)
    fakes.github(open=[listed(commit="e" * 40)])
    await look(clock)


async def test_a_look_that_hangs_does_not_block_the_next(fakes, held, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    real = gr.allowed_repos

    async def hangs():
        await asyncio.sleep(60)
    monkeypatch.setattr(gr, "allowed_repos", hangs)
    monkeypatch.setattr(auto, "LOOK_LIMIT_SECONDS", 0.05)
    await held.end(39)
    assert held.numbers == [39]
    monkeypatch.setattr(gr, "allowed_repos", real)
    monkeypatch.setattr(auto, "LOOK_LIMIT_SECONDS", 60)  # this one starts gh, which takes a moment
    await begin(clock)
    assert held.numbers == [39, 41]


async def test_what_is_known_stays_while_the_list_of_repos_cannot_be_read(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge")
    fakes.github(open=[listed()])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview())
    await look_twice(clock)
    known = set(auto._reviewed)
    assert ("lazerhal/voltforge", 39, SHA) in known
    del fakes.allowed["lazerhal/voltforge"]  # as allowed_repos() answers without the database
    await look(clock)
    assert auto._reviewed == known


async def test_a_failed_review_waits_before_its_next_try(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    fake = FakeReview(failing={39})
    monkeypatch.setattr(auto, "review", fake)
    await look_twice(clock)
    assert fake.numbers == [39, 41]  # it does not hold up the others
    clock.now += auto.RETRY_SECONDS - 1
    await look(clock)
    assert fake.numbers == [39, 41]
    clock.now += 1
    await look(clock)
    assert fake.numbers == [39, 41, 39]
    clock.now += auto.RETRY_SECONDS
    with pytest.raises(ReviewError, match="PR #39"):
        await look(clock)
    assert fake.numbers == [39, 41, 39]


async def test_a_review_that_takes_too_long_is_stopped_and_given_up_on(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    done = []

    async def endless(number, settled, **_):
        if number == 39:
            await asyncio.sleep(60)
        done.append(number)
        return "https://github.com/x/pull/41#c"
    monkeypatch.setattr(auto, "review", endless)
    monkeypatch.setattr(auto, "REVIEW_LIMIT_SECONDS", 0.05)
    await look_twice(clock)
    assert done == [41]  # it is not stuck behind #39
    clock.now += auto.RETRY_SECONDS
    await look(clock)
    with pytest.raises(ReviewError, match="PR #39 .* it took longer than"):
        await look(clock)


async def test_an_unexpected_error_is_a_failed_try_too(fakes, monkeypatch):
    fakes.github(open=[listed(number=39)])
    clock = Clock()

    async def broken(number, settled, **_):
        raise KeyError("something private")
    monkeypatch.setattr(auto, "review", broken)
    await look_twice(clock)
    clock.now += auto.RETRY_SECONDS
    await look(clock)
    with pytest.raises(ReviewError, match=r"PR #39 at \w+: KeyError$"):
        await look(clock)


async def test_a_pr_given_up_on_is_named_when_a_later_step_fails(fakes, monkeypatch):
    fakes.github(open=[listed(number=n) for n in (39, 40)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(failing={39}))

    async def has_review(repo, number, commit):
        if number == 40:
            raise ReviewError("gh: 502")
        return False
    monkeypatch.setattr(auto, "has_review", has_review)
    await look_twice(clock)
    clock.now += auto.RETRY_SECONDS
    await look(clock)

    async def gone():
        raise OSError("database gone")
    monkeypatch.setattr(gr, "allowed_repos", gone)
    with pytest.raises(ReviewError, match=r"PR #39 .*; Lazerhal/apex-control PR #40 at \w+: its comments "
                                          r"could not be read \(gh: 502\); then OSError: database gone"):
        await look(clock)


async def test_a_failure_of_an_outdated_commit_is_not_reported(fakes, held, monkeypatch):
    monkeypatch.setattr(auto, "TRIES", 1)
    held.failing = {39}
    fakes.github(open=[listed()])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    fakes.github(open=[listed(commit="e" * 40)])
    await begin(clock)
    await held.end(39)  # e.g. the PR moved on
    assert not auto._given_up and not auto._tries
    clock.now += SETTLE
    await begin(clock)
    await held.end(39)
    assert set(auto._given_up) == {(APX, 39, "e" * 40)}


async def test_a_pr_whose_comments_cannot_be_read_does_not_stop_the_others(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge")
    fakes.github(open=[listed(number=39)])
    fake = FakeReview()
    monkeypatch.setattr(auto, "review", fake)

    async def has_review(repo, number, commit):
        if repo == gr.REPO:
            raise ReviewError("gh: 502")
        return False
    monkeypatch.setattr(auto, "has_review", has_review)
    await look_twice(Clock())
    assert auto._reviewed == {("lazerhal/voltforge", 39, SHA)}


async def test_what_is_known_of_an_unread_repo_stays(fakes, monkeypatch):
    fakes.allowed["lazerhal/gone"] = gr.Repo("Lazerhal/gone")
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview())
    await look(clock)
    first = dict(auto._first_seen)
    real = auto.open_prs

    async def open_prs(repo):
        if repo == "Lazerhal/gone":
            raise ReviewError("gh: 502")
        return await real(repo)
    monkeypatch.setattr(auto, "open_prs", open_prs)
    clock.now += 60
    with pytest.raises(ReviewError, match="Lazerhal/gone"):
        await look(clock)
    assert auto._first_seen[("lazerhal/gone", 39, SHA)] == first[("lazerhal/gone", 39, SHA)]


def test_the_job_looks_every_5_minutes_and_a_review_may_take_every_step_to_its_limit():
    from src.scheduler.jobs import JOBS
    job = next(job for job in JOBS if job.id == "grok-review")
    assert job.trigger(timezone.utc).interval == timedelta(minutes=5)
    assert job.timeout_seconds > 2 * auto.LOOK_LIMIT_SECONDS  # it may first wait for another look
    assert auto.REVIEW_LIMIT_SECONDS >= auto.REVIEW_MOST_SECONDS + gr.COPY_WAIT + 5 * 60


async def test_the_daily_cap_stops_part_way(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class) "
                     "values (gen_random_uuid(), 'grok.review', 'grok', 'xai', 'plan')")
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    await look_twice(Clock())
    assert posted(fakes) == ["39"]  # the real review logs its run: 2 of 2


async def test_the_daily_cap_counts_every_review(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class) "
                     "values (gen_random_uuid(), 'grok.review', 'grok', 'xai', 'plan'), "
                     "(gen_random_uuid(), 'grok.review_check', 'grok', 'xai', 'plan')")
    fakes.github(open=[listed()])
    clock = Clock()
    await look_twice(clock)  # 1 of 2 so far: the check step doesn't count
    fakes.github(pull(headRefOid="d" * 40), open=[listed(commit="d" * 40)])
    clock.now += 1
    await look_twice(clock)  # 2 of 2
    assert len(fakes.calls) == 2
    # Yesterday's don't count
    await db.execute("update model_runs set created_at = now() - interval '2 days'")
    clock.now += SETTLE
    await look(clock)
    assert posted(fakes) == ["39", "39"]


@pytest.mark.parametrize("changes", [{"grok_auto_review": False}, {"grok_reviews_per_day": 0}])
async def test_turned_off(fakes, monkeypatch, fresh, changes):
    use(monkeypatch, fresh, **changes)
    fakes.github(open=[listed()])
    await look_twice(Clock())
    assert not (fakes.folder / "gh.log").exists()


async def test_a_failing_review_is_tried_twice_then_reported(fakes):
    fakes.github(open=[listed()])
    fakes.grok([INIT], exit=1)
    clock = Clock()
    await look_twice(clock)  # the first failure is only logged
    clock.now += auto.RETRY_SECONDS
    await look(clock)
    with pytest.raises(ReviewError, match="without a review"):
        await look(clock)
    clock.now += auto.REPORT_SECONDS
    await look(clock)
    assert len(fakes.calls) == 2 and fakes.comment is None


async def test_a_commit_with_nothing_to_review_is_skipped_for_good(fakes):
    fakes.github(open=[listed()], diff="diff --git a/package-lock.json b/package-lock.json\n+x\n")
    clock = Clock()
    await look_twice(clock)  # not a failure: nothing is raised
    assert (APX, 39, SHA) in auto._reviewed and fakes.seen is None
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    await look(clock)
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


async def test_a_new_commit_starts_over(fakes):
    fakes.github(open=[listed(commit="e" * 40)])
    clock = Clock()
    await look(clock)
    assert set(auto._first_seen) == {(APX, 39, "e" * 40)}
    fakes.github(open=[listed()])
    clock.now += SETTLE
    await look(clock)
    assert fakes.seen is None  # the new commit has to settle first
    assert set(auto._first_seen) == {(APX, 39, SHA)}


async def test_two_prs_with_one_commit_each_get_a_review(fakes):
    fakes.github(open=[listed(number=39), listed(number=41)])
    await look_twice(Clock())
    assert posted(fakes) == ["39", "41"]  # #41 is not taken for done
    assert {(APX, 39, SHA), (APX, 41, SHA)} <= auto._reviewed


async def test_only_the_settled_commit_is_reviewed(fakes):
    # Listed at SHA, but the PR moved on by the time the review reads it
    fakes.github(pull(headRefOid="b" * 40), open=[listed()])
    await look_twice(Clock())  # one failed try, only logged
    assert fakes.seen is None and fakes.comment is None


async def test_a_pr_made_a_draft_during_the_review_gets_no_comment(fakes):
    fakes.github(pull(isDraft=False), pull(isDraft=False), pull(isDraft=True), open=[listed()])
    await look_twice(Clock())
    assert fakes.seen is not None and fakes.comment is None


async def test_every_repo_on_the_list_is_reviewed(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge", "VLF")
    fakes.github(open=[listed(number=39)])  # the fake gh lists the same PR for each repo
    seen = []

    async def fake(number, settled, repo=gr.REPO, allowed=None):
        assert allowed is fakes.allowed
        seen.append((repo, number))
        return f"https://github.com/{repo}/pull/{number}#c"
    monkeypatch.setattr(auto, "review", fake)
    await look_twice(Clock())
    assert seen == [("Lazerhal/apex-control", 39), ("Lazerhal/voltforge", 39)]
    assert ("lazerhal/voltforge", 39, SHA) in auto._reviewed
    listed_repos = [call[call.index("-R") + 1] for call in fakes.gh_calls if call[:2] == ["pr", "list"]]
    assert set(listed_repos) == {"Lazerhal/apex-control", "Lazerhal/voltforge"}


async def test_the_longest_waiting_pr_goes_first_across_repos(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge", "VLF")
    lists = {"Lazerhal/apex-control": [], "Lazerhal/voltforge": [listed(number=5)]}

    async def open_prs(repo):
        return [{**pr, "repo": repo} for pr in lists[repo]]
    monkeypatch.setattr(auto, "open_prs", open_prs)
    fake = FakeReview()
    monkeypatch.setattr(auto, "review", fake)
    clock = Clock()
    await look(clock)  # voltforge's PR is seen first
    clock.now += 60
    lists["Lazerhal/apex-control"] = [listed(number=39)]
    await look(clock)
    clock.now += SETTLE
    await look(clock)
    assert fake.numbers == [5, 39]  # though apex-control comes first on the list


async def test_a_repo_that_cannot_be_read_does_not_stop_the_others(fakes, monkeypatch):
    fakes.allowed["lazerhal/gone"] = gr.Repo("Lazerhal/gone")
    fakes.github(open=[listed(number=39)])
    real = auto.open_prs

    async def open_prs(repo):
        if repo == "Lazerhal/gone":
            raise ReviewError("gh pr list failed: HTTP 404")
        return await real(repo)
    monkeypatch.setattr(auto, "open_prs", open_prs)
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview())
    with pytest.raises(ReviewError, match="Lazerhal/gone: its PRs could not be read"):
        await look(clock)
    clock.now += SETTLE
    with pytest.raises(StillFailing, match="Lazerhal/gone"):
        await look(clock)
    assert ("lazerhal/apex-control", 39, SHA) in auto._reviewed


async def test_reviews_stop_with_the_scheduler(fakes, held, monkeypatch):
    from src.scheduler import service
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    await begin(clock)
    clock.now += SETTLE
    await begin(clock)
    assert held.numbers == [39] and auto._running
    await service.stop_scheduler(SimpleNamespace(running=False, lock=None))
    await asyncio.sleep(0)
    assert not auto._tasks and not auto._running
    assert held.numbers == [39]  # and the next one does not start


def test_the_defaults():
    from src.config import Settings
    assert Settings.model_fields["grok_reviews_per_day"].default == 100
    # Two share one Grok login: Hunter turns that on once it is tried on his PC
    assert Settings.model_fields["grok_reviews_at_once"].default == 1
