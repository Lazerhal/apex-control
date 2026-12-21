"""The grok-review job, with the fake gh and grok of test_grok_review: nothing reaches GitHub or xAI."""
import pytest

from src import grok_auto_review as auto
from src.config import get_settings
from src.grok_review import ReviewError
from tests.test_grok_review import INIT, SHA, pull
from tests.test_grok_review import fakes  # noqa: F401 (a fixture)

SETTLE = auto.SETTLE_SECONDS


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
    assert await auto.review_new_commits(clock) is None
    clock.now += SETTLE if settled else SETTLE - 1
    return await auto.review_new_commits(clock)


async def test_a_new_commit_is_reviewed_once_it_has_settled(fakes):
    fakes.github(open=[listed()])
    clock = Clock()
    assert await run_twice(clock, settled=False) is None
    assert fakes.seen is None
    clock.now += 1
    assert await auto.review_new_commits(clock) == "https://github.com/x/pull/1#issuecomment-1"
    assert f"Grok review of {SHA[:7]}" in fakes.comment
    # Reviewed: not again, and its comments are not read again
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) is None
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


@pytest.mark.parametrize("change", [
    {"isDraft": True}, {"isDraft": None}, {"isCrossRepository": True}, {"state": "CLOSED"},
    {"author": {"login": "someone"}}, {"headRefOid": None},
])
async def test_other_prs_are_left_alone(fakes, change):
    fakes.github(open=[listed(**change)])
    assert await run_twice(Clock()) is None
    assert fakes.seen is None


async def test_a_commit_with_a_review_is_skipped(fakes):
    other = [comment(f"### Grok review of {SHA[:7]}", login="stranger")] * 120
    fakes.github(open=[listed()], comments={"39": other + [comment(f"### Grok review of {SHA[:7]}\n\nx")]})
    assert await run_twice(Clock()) is None
    assert fakes.seen is None
    pages = [call[1] for call in fakes.gh_calls if call[0] == "api"]
    assert pages[-1].endswith("page=2")


async def test_a_review_by_someone_else_does_not_count(fakes):
    fakes.github(open=[listed()], comments={"39": [comment(f"### Grok review of {SHA[:7]}", "x")]})
    assert await run_twice(Clock())
    assert fakes.comment


async def test_one_review_a_run_lowest_number_first(fakes):
    fakes.github(open=[listed(number=41, commit="c" * 40), listed()])
    clock = Clock()
    await run_twice(clock)
    assert len(fakes.calls) == 2  # the review and its check, of #39 only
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
    assert await run_twice(clock) is None  # 2 of 2
    assert len(fakes.calls) == 2
    # Yesterday's don't count
    await db.execute("update model_runs set created_at = now() - interval '2 days'")
    clock.now += SETTLE
    assert await auto.review_new_commits(clock)


@pytest.mark.parametrize("changes", [{"grok_auto_review": False}, {"grok_reviews_per_day": 0}])
async def test_turned_off(fakes, monkeypatch, fresh, changes):
    use(monkeypatch, fresh, **changes)
    fakes.github(open=[listed()])
    assert await run_twice(Clock()) is None
    assert not (fakes.folder / "gh.log").exists()


async def test_a_failing_review_is_tried_twice_then_reported(fakes):
    fakes.github(open=[listed()])
    fakes.grok([INIT], exit=1)
    clock = Clock()
    assert await run_twice(clock) is None  # the first failure is only logged
    clock.now += SETTLE
    with pytest.raises(ReviewError, match="without a review"):
        await auto.review_new_commits(clock)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) is None
    assert len(fakes.calls) == 2 and fakes.comment is None


async def test_a_commit_with_nothing_to_review_is_skipped_for_good(fakes):
    fakes.github(open=[listed()], diff="diff --git a/package-lock.json b/package-lock.json\n+x\n")
    clock = Clock()
    assert await run_twice(clock) is None  # not a failure: nothing is raised
    assert (39, SHA) in auto._reviewed and fakes.seen is None
    calls = len(fakes.gh_calls)
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) is None
    assert [call[:2] for call in fakes.gh_calls[calls:]] == [["pr", "list"]]


async def test_a_new_commit_starts_over(fakes):
    fakes.github(open=[listed(commit="e" * 40)])
    clock = Clock()
    await auto.review_new_commits(clock)
    assert set(auto._first_seen) == {(39, "e" * 40)}
    fakes.github(open=[listed()])
    clock.now += SETTLE
    assert await auto.review_new_commits(clock) is None  # the new commit has to settle first
    assert set(auto._first_seen) == {(39, SHA)}


async def test_two_prs_with_one_commit_each_get_a_review(fakes):
    fakes.github(open=[listed(number=39), listed(number=41)])
    clock = Clock()
    assert await run_twice(clock)
    assert (39, SHA) in auto._reviewed and (41, SHA) not in auto._reviewed
    assert await auto.review_new_commits(clock)  # #41 is not taken for done
    assert [call[2] for call in fakes.gh_calls if call[:2] == ["pr", "comment"]] == ["39", "41"]


async def test_only_the_settled_commit_is_reviewed(fakes):
    # Listed at SHA, but the PR moved on by the time the review reads it
    fakes.github(pull(headRefOid="b" * 40), open=[listed()])
    clock = Clock()
    assert await run_twice(clock) is None  # one failed try, only logged
    assert fakes.seen is None and fakes.comment is None


async def test_a_pr_made_a_draft_during_the_review_gets_no_comment(fakes):
    fakes.github(pull(isDraft=False), pull(isDraft=False), pull(isDraft=True), open=[listed()])
    clock = Clock()
    assert await run_twice(clock) is None
    assert fakes.seen is not None and fakes.comment is None
