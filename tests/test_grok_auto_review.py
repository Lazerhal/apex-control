"""The grok-review job, with the fake gh and grok of test_grok_review: nothing reaches GitHub or xAI."""
import pytest

from src import grok_auto_review as auto
from src import grok_review as gr
from src.config import get_settings
from src.grok_review import ReviewError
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
def fresh(monkeypatch):
    for memory in (auto._first_seen, auto._tries, auto._reviewed):
        memory.clear()
    settings = get_settings()
    monkeypatch.setattr(auto, "get_settings", lambda: settings)
    return settings


def use(monkeypatch, settings, **changes):
    monkeypatch.setattr(auto, "get_settings", lambda: settings.model_copy(update=changes))


def listed(number=39, commit=SHA, **changes) -> dict:
    return {**pull(headRefOid=commit), "number": number, "isDraft": False, **changes}


def comment(body, login="Lazerhal") -> dict:
    return {"user": {"login": login}, "body": body}


async def run_twice(clock, settled=True):
    """The first run only sees the commits; the second, a settle time later, reviews."""
    assert await auto.review_new_commits(clock) == []
    clock.now += SETTLE if settled else SETTLE - 1
    return await auto.review_new_commits(clock)


async def test_a_new_commit_is_reviewed_once_it_has_settled(fakes):
    fakes.github(open=[listed()])
    clock = Clock()
    assert await run_twice(clock, settled=False) == []
    assert fakes.seen is None
    clock.now += 1
    assert await auto.review_new_commits(clock) == ["https://github.com/x/pull/1#issuecomment-1"]
    assert f"Grok review of {SHA[:7]}" in fakes.comment
    # Reviewed: not again, and its comments are not read again
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) == []
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


@pytest.mark.parametrize("change", [
    {"isDraft": True}, {"isDraft": None}, {"isCrossRepository": True}, {"state": "CLOSED"},
    {"author": {"login": "someone"}}, {"headRefOid": None},
])
async def test_other_prs_are_left_alone(fakes, change):
    fakes.github(open=[listed(**change)])
    assert await run_twice(Clock()) == []
    assert fakes.seen is None


async def test_a_commit_with_a_review_is_skipped(fakes):
    other = [comment(f"### Grok review of {SHA[:7]}", login="stranger")] * 120
    fakes.github(open=[listed()], comments={"39": other + [comment(f"### Grok review of {SHA[:7]}\n\nx")]})
    assert await run_twice(Clock()) == []
    assert fakes.seen is None
    pages = [call[1] for call in fakes.gh_calls if call[0] == "api"]
    assert pages[-1].endswith("page=2")


async def test_a_review_by_someone_else_does_not_count(fakes):
    fakes.github(open=[listed()], comments={"39": [comment(f"### Grok review of {SHA[:7]}", "x")]})
    assert await run_twice(Clock())
    assert fakes.comment


async def test_every_due_pr_in_one_run_lowest_number_first(fakes):
    fakes.github(open=[listed(number=41), listed()])
    clock = Clock()
    assert len(await run_twice(clock)) == 2
    assert len(fakes.calls) == 4  # the review and its check, of each
    assert [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]] == ["39", "41"]


class FakeReview:
    """Stands in for review(): each call takes `takes` seconds on the clock, and the PRs in
    `failing` fail."""
    def __init__(self, clock, takes=0, failing=()):
        self.clock, self.takes, self.failing, self.numbers = clock, takes, set(failing), []

    async def __call__(self, number, settled, repo=gr.REPO, allowed=None):
        self.numbers.append(number)
        self.clock.now += self.takes
        if number in self.failing:
            raise ReviewError("Grok stopped without a review.")
        return f"https://github.com/x/pull/{number}#c"


async def test_no_new_review_starts_late_in_a_run(fakes, monkeypatch):
    fakes.github(open=[listed(number=n) for n in (39, 40, 41, 42)])
    clock = Clock()
    fake = FakeReview(clock, takes=auto.START_WITHIN_SECONDS // 2)
    monkeypatch.setattr(auto, "review", fake)
    assert len(await run_twice(clock)) == 2  # the third would start at the limit
    assert fake.numbers == [39, 40]
    assert len(await auto.review_new_commits(clock)) == 2  # the rest, next run
    assert fake.numbers == [39, 40, 41, 42]


async def test_the_count_itself_can_take_a_run_past_its_start_window(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=40)])
    clock = Clock()
    fake = FakeReview(clock)
    monkeypatch.setattr(auto, "review", fake)
    counts = 0

    async def slow_count():
        nonlocal counts
        counts += 1
        if counts == 2:  # the second PR's look (the first run has nothing due, so no look)
            clock.now += auto.START_WITHIN_SECONDS
        return 0
    monkeypatch.setattr(auto, "reviews_today", slow_count)
    assert len(await run_twice(clock)) == 1
    assert fake.numbers == [39] and (APX, 40, SHA) not in auto._tries  # no try used up


async def test_a_review_that_was_not_logged_still_counts(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    monkeypatch.setattr(gr, "_unlogged", {})

    async def not_stored(*args, **kwargs):
        return False
    monkeypatch.setattr(gr, "log_run", not_stored)
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    assert await run_twice(clock)  # reached Grok, its run was not stored
    assert await db.fetchval("select count(*) from model_runs where task_type = 'grok.review'") == 0
    assert gr.unlogged_today() == 1
    # Counted in later runs too: one more, then the day's limit
    for commit in ("d" * 40, "e" * 40):
        fakes.github(pull(headRefOid=commit), open=[listed(commit=commit)])
        clock.now += 1
        await run_twice(clock)
    assert gr.unlogged_today() == 2
    assert [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]] == ["39", "39"]


async def test_a_failure_before_grok_does_not_count(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=1)
    monkeypatch.setattr(gr, "_unlogged", {})
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    clock = Clock()
    fake = FakeReview(clock, failing={39, 40})  # e.g. the PR moved on: Grok never asked
    monkeypatch.setattr(auto, "review", fake)
    assert await run_twice(clock) == ["https://github.com/x/pull/41#c"]


async def test_every_pr_given_up_on_is_named(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(clock, failing={39, 41}))
    assert await run_twice(clock) == []
    clock.now += SETTLE
    with pytest.raises(ReviewError, match=r"PR #39 .*; Lazerhal/apex-control PR #41 "):
        await auto.review_new_commits(clock)


async def test_a_review_always_cut_off_is_given_up_on(fakes, monkeypatch):
    import asyncio
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    reviewed = []

    async def cut_off(number, settled, **_):
        if number == 39:
            raise asyncio.CancelledError
        reviewed.append(number)
        return "https://github.com/x/pull/41#c"
    monkeypatch.setattr(auto, "review", cut_off)
    assert await auto.review_new_commits(clock) == []
    for _ in range(auto.TRIES):
        clock.now += SETTLE
        with pytest.raises(asyncio.CancelledError):
            await auto.review_new_commits(clock)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) == ["https://github.com/x/pull/41#c"]  # not stuck


async def test_a_pr_given_up_on_is_named_when_a_later_step_fails(fakes, monkeypatch):
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(clock, failing={39, 40}))
    assert len(await run_twice(clock)) == 1  # 39's and 40's first tries fail, 41 is reviewed

    async def has_review(repo, number, commit):
        if number == 40:
            raise ReviewError("gh: 502")
        return False
    monkeypatch.setattr(auto, "has_review", has_review)
    clock.now += SETTLE  # 39's last try fails, then reading #40's comments does: its last try
    with pytest.raises(ReviewError, match=r"PR #39 .*; Lazerhal/apex-control PR #40 at \w+: its "
                                          r"comments could not be read \(gh: 502\)"):
        await auto.review_new_commits(clock)


async def test_a_pr_given_up_on_is_named_when_the_count_fails(fakes, monkeypatch):
    fakes.github(open=[listed(number=n) for n in (39, 40)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(clock, failing={39, 40}))
    assert await run_twice(clock) == []
    calls = []

    async def reviews_today():
        calls.append(1)
        if len(calls) > 1:
            raise OSError("database gone")
        return 0
    monkeypatch.setattr(auto, "reviews_today", reviews_today)
    clock.now += SETTLE  # 39's last try fails, then counting for #40 does
    with pytest.raises(ReviewError, match=r"PR #39 .*then OSError: database gone"):
        await auto.review_new_commits(clock)


async def test_a_pr_whose_comments_cannot_be_read_does_not_stop_the_others(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge")
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(clock))

    async def has_review(repo, number, commit):
        if repo == gr.REPO:
            raise ReviewError("gh: 502")
        return False
    monkeypatch.setattr(auto, "has_review", has_review)
    assert await run_twice(clock) == ["https://github.com/x/pull/39#c"]  # voltforge's
    assert ("lazerhal/voltforge", 39, SHA) in auto._reviewed


async def test_what_is_known_of_an_unread_repo_stays(fakes, monkeypatch):
    fakes.allowed["lazerhal/gone"] = gr.Repo("Lazerhal/gone")
    fakes.github(open=[listed(number=39)])
    clock = Clock()
    monkeypatch.setattr(auto, "review", FakeReview(clock))
    await auto.review_new_commits(clock)
    first = dict(auto._first_seen)
    real = auto.open_prs

    async def open_prs(repo):
        if repo == "Lazerhal/gone":
            raise ReviewError("gh: 502")
        return await real(repo)
    monkeypatch.setattr(auto, "open_prs", open_prs)
    clock.now += 60
    with pytest.raises(ReviewError, match="Lazerhal/gone"):
        await auto.review_new_commits(clock)
    assert auto._first_seen[("lazerhal/gone", 39, SHA)] == first[("lazerhal/gone", 39, SHA)]


def test_the_job_outlasts_the_longest_last_review():
    from src.scheduler.jobs import JOBS
    job = next(job for job in JOBS if job.id == "grok-review")
    assert job.timeout_seconds >= auto.START_WITHIN_SECONDS + auto.REVIEW_MOST_SECONDS + 5 * 60


async def test_a_failing_pr_does_not_hold_up_the_others(fakes, monkeypatch):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    fake = FakeReview(clock, failing={39})
    monkeypatch.setattr(auto, "review", fake)
    assert await run_twice(clock) == ["https://github.com/x/pull/41#c"]  # 39's first try: logged
    clock.now += SETTLE
    with pytest.raises(ReviewError):  # its second: reported
        await auto.review_new_commits(clock)
    assert fake.numbers == [39, 41, 39]


async def test_the_daily_cap_stops_a_run_part_way(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class) "
                     "values (gen_random_uuid(), 'grok.review', 'grok', 'xai', 'plan')")
    fakes.github(open=[listed(number=n) for n in (39, 40, 41)])
    clock = Clock()
    assert len(await run_twice(clock)) == 1  # the real review logs its run: 2 of 2
    assert [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]] == ["39"]


async def test_the_daily_cap_counts_every_review(fakes, monkeypatch, fresh, db):
    use(monkeypatch, fresh, grok_reviews_per_day=2)
    await db.execute("insert into model_runs (id, task_type, model, provider, routing_class) "
                     "values (gen_random_uuid(), 'grok.review', 'grok', 'xai', 'plan'), "
                     "(gen_random_uuid(), 'grok.review_check', 'grok', 'xai', 'plan')")
    fakes.github(open=[listed()])
    clock = Clock()
    assert await run_twice(clock)  # 1 of 2 so far: the check step doesn't count
    fakes.github(pull(headRefOid="d" * 40), open=[listed(commit="d" * 40)])
    clock.now += 1
    assert await run_twice(clock) == []  # 2 of 2
    assert len(fakes.calls) == 2
    # Yesterday's don't count
    await db.execute("update model_runs set created_at = now() - interval '2 days'")
    clock.now += SETTLE
    assert await auto.review_new_commits(clock)


@pytest.mark.parametrize("changes", [{"grok_auto_review": False}, {"grok_reviews_per_day": 0}])
async def test_turned_off(fakes, monkeypatch, fresh, changes):
    use(monkeypatch, fresh, **changes)
    fakes.github(open=[listed()])
    assert await run_twice(Clock()) == []
    assert not (fakes.folder / "gh.log").exists()


async def test_a_failing_review_is_tried_twice_then_reported(fakes):
    fakes.github(open=[listed()])
    fakes.grok([INIT], exit=1)
    clock = Clock()
    assert await run_twice(clock) == []  # the first failure is only logged
    clock.now += SETTLE
    with pytest.raises(ReviewError, match="without a review"):
        await auto.review_new_commits(clock)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) == []
    assert len(fakes.calls) == 2 and fakes.comment is None


async def test_a_commit_with_nothing_to_review_is_skipped_for_good(fakes):
    fakes.github(open=[listed()], diff="diff --git a/package-lock.json b/package-lock.json\n+x\n")
    clock = Clock()
    assert await run_twice(clock) == []  # not a failure: nothing is raised
    assert (APX, 39, SHA) in auto._reviewed and fakes.seen is None
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) == []
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


async def test_a_new_commit_starts_over(fakes):
    fakes.github(open=[listed(commit="e" * 40)])
    clock = Clock()
    await auto.review_new_commits(clock)
    assert set(auto._first_seen) == {(APX, 39, "e" * 40)}
    fakes.github(open=[listed()])
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) == []  # the new commit has to settle first
    assert set(auto._first_seen) == {(APX, 39, SHA)}


async def test_two_prs_with_one_commit_each_get_a_review(fakes):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    assert len(await run_twice(clock)) == 2  # #41 is not taken for done
    assert {(APX, 39, SHA), (APX, 41, SHA)} <= auto._reviewed
    assert [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]] == ["39", "41"]


async def test_only_the_settled_commit_is_reviewed(fakes):
    # Listed at SHA, but the PR moved on by the time the review reads it
    fakes.github(pull(headRefOid="b" * 40), open=[listed()])
    clock = Clock()
    assert await run_twice(clock) == []  # one failed try, only logged
    assert fakes.seen is None and fakes.comment is None


async def test_a_pr_made_a_draft_during_the_review_gets_no_comment(fakes):
    fakes.github(pull(isDraft=False), pull(isDraft=False), pull(isDraft=True), open=[listed()])
    clock = Clock()
    assert await run_twice(clock) == []
    assert fakes.seen is not None and fakes.comment is None


async def test_every_repo_on_the_list_is_reviewed(fakes, monkeypatch):
    fakes.allowed["lazerhal/voltforge"] = gr.Repo("Lazerhal/voltforge", "VLF")
    fakes.github(open=[listed(number=39)])  # the fake gh lists the same PR for each repo
    clock = Clock()
    seen = []

    async def fake(number, settled, repo=gr.REPO, allowed=None):
        assert allowed is fakes.allowed
        seen.append((repo, number))
        return f"https://github.com/{repo}/pull/{number}#c"
    monkeypatch.setattr(auto, "review", fake)
    assert len(await run_twice(clock)) == 2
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
    clock = Clock()
    seen = []

    async def fake(number, settled, repo=gr.REPO, allowed=None):
        seen.append((repo, number))
        clock.now += auto.START_WITHIN_SECONDS  # one review a run
        return f"https://github.com/{repo}/pull/{number}#c"
    monkeypatch.setattr(auto, "review", fake)
    assert await auto.review_new_commits(clock) == []  # voltforge's PR is seen first
    clock.now += 60
    lists["Lazerhal/apex-control"] = [listed(number=39)]
    assert await auto.review_new_commits(clock) == []
    clock.now += SETTLE
    await auto.review_new_commits(clock)
    assert seen == [("Lazerhal/voltforge", 5)]  # though apex-control comes first on the list
    await auto.review_new_commits(clock)
    assert seen == [("Lazerhal/voltforge", 5), ("Lazerhal/apex-control", 39)]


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
    monkeypatch.setattr(auto, "review", FakeReview(clock))
    with pytest.raises(ReviewError, match="Lazerhal/gone: its PRs could not be read"):
        await auto.review_new_commits(clock)
    clock.now += SETTLE
    with pytest.raises(ReviewError, match="Lazerhal/gone"):
        await auto.review_new_commits(clock)
    assert ("lazerhal/apex-control", 39, SHA) in auto._reviewed


def test_the_default_limit_is_raised():
    from src.config import Settings
    assert Settings.model_fields["grok_reviews_per_day"].default == 100
