"""The local model's PR review, with gh and the model faked."""
import re

import pytest

from src import llm, local_review
from src.grok_review import SAFE_AT, ReviewError


def file(name, size=10):
    return f"diff --git a/{name} b/{name}\n+{'x' * size}\n"


class FakeModel:
    model = "qwen3:14b"

    def __init__(self, *answers, error=None):
        self.answers, self.error, self.asked = list(answers), error, []

    async def complete(self, system, user, *, task_type, sensitive):
        assert sensitive and task_type == "local.review"
        self.asked.append(user)
        if self.error:
            raise self.error
        return self.answers.pop(0)


@pytest.fixture
def github(monkeypatch):
    state = {"diff": file("src/a.py"), "pr": {"author": {"login": "Lazerhal"}, "headRefOid": "abc1234def",
                                            "isCrossRepository": False, "state": "OPEN"},
             "comments": [], "later": None, "later_from": 3}  # read 2: right after the diff

    async def gh(*args):
        if args[:2] == ("pr", "diff"):
            return state["diff"]
        if args[:2] == ("pr", "comment"):
            with open(args[args.index("--body-file") + 1]) as body:
                state["comments"].append(body.read())
            return "https://github.com/x/pull/1#comment\n"
        raise AssertionError(args)

    reads = []

    async def read_pr(number):
        reads.append(number)
        return state["later"] if state["later"] and len(reads) >= state["later_from"] else state["pr"]

    monkeypatch.setattr(local_review, "gh", gh)
    monkeypatch.setattr(local_review, "read_pr", read_pr)
    return state


async def test_posts_one_comment_with_the_findings(github):
    model = FakeModel("Some words first\n- **Major** `src/a.py:1`: breaks.\n- **Minor** `src/a.py:2`: odd.")
    url = await local_review.review(1, model=model)
    assert url == "https://github.com/x/pull/1#comment"
    [comment] = github["comments"]
    assert "### Local review of abc1234" in comment and "qwen3:14b" in comment
    assert "- **Major** `src/a.py:1`: breaks." in comment and "Some words" not in comment


async def test_dry_run_posts_nothing(github):
    text = await local_review.review(1, dry_run=True, model=FakeModel("No problems found."))
    assert local_review.NO_FINDINGS in text and not github["comments"]


async def test_a_large_diff_is_reviewed_in_parts(github, monkeypatch):
    monkeypatch.setattr(local_review, "PART", 100)
    github["diff"] = file("a.py", 60) + file("b.py", 60) + file("c.py", 10)
    model = FakeModel("- **Minor** `a.py:1`: one.", "- **Minor** `b.py:1`: two.", "No problems found.")
    text = await local_review.review(1, dry_run=True, model=model)
    assert len(model.asked) == 3 and "in 3 parts" in text
    assert "one." in text and "two." in text


def test_parts_keep_files_whole_and_name_what_is_left_out():
    diff = (file("a.py", 50) + file("package-lock.json") + file("big.py", 500)
            + file("b.py", 20) + file("c.py", 50) + file("d.py", 50))
    result = local_review.parts_of(diff, size=130, limit=2)
    assert [p.count("diff --git") for p in result.parts] == [2, 1]
    assert "a/a.py" in result.parts[0] and "a/b.py" in result.parts[0] and "a/c.py" in result.parts[1]
    assert result.too_large == ["package-lock.json", "big.py"] and result.over == ["d.py"]
    text = local_review.build_comment([], "abc1234", "m", result)
    assert "(generated, or too large): `package-lock.json`, `big.py`" in text
    assert "(past the limit of 6 parts): `d.py`" in text


@pytest.mark.parametrize("answer, expected", [
    ("Intro\n- **Major** `a.py:1`: x.\n- **Minor** `a.py:2`: y.", ["- **Major** `a.py:1`: x.", "- **Minor** `a.py:2`: y."]),
    ("1. **Major** `a.py:1`: x.", ["1. **Major** `a.py:1`: x."]),
    ("No problems found.", []),
    ("", []),
    ("The loop on line 3 never ends.", ["The loop on line 3 never ends."]),
])
def test_findings_in_any_shape_are_kept(answer, expected):
    assert local_review.findings(answer) == expected


async def test_no_at_sign_reaches_the_model_or_github(github):
    github["diff"] = file("a.py").replace("x", "@coderabbitai ", 1)
    model = FakeModel("- **Minor** `a.py:1`: ask @coderabbitai")
    text = await local_review.review(1, dry_run=True, model=model)
    [body] = re.findall(r"=====DIFF \w+=====\n(.*)\n=====DIFF", model.asked[0], re.DOTALL)
    assert "coderabbitai" in body and "@" not in body
    assert "@" not in text and SAFE_AT in text


@pytest.mark.parametrize("change", [{"author": {"login": "someone"}}, {"isCrossRepository": True},
                                    {"state": "MERGED"}])
async def test_other_prs_are_not_reviewed(github, change):
    github["pr"] = {**github["pr"], **change}
    model = FakeModel()
    with pytest.raises(ReviewError):
        await local_review.review(1, model=model)
    assert not model.asked and not github["comments"]


async def test_a_model_error_gives_no_comment(github):
    with pytest.raises(ReviewError, match="no review"):
        await local_review.review(1, model=FakeModel(error=llm.ProviderError("LiteLLM is down")))
    assert not github["comments"]


async def test_new_commits_during_the_review_are_mentioned(github):
    github["later"] = {**github["pr"], "headRefOid": "fffffff000"}
    text = await local_review.review(1, dry_run=True, model=FakeModel("No problems found."))
    assert "Not reviewed: newer commits, up to fffffff" in text


async def test_a_commit_while_the_diff_is_fetched_gives_no_review(github):
    github["later"], github["later_from"] = {**github["pr"], "headRefOid": "fffffff000"}, 2
    model = FakeModel()
    with pytest.raises(ReviewError, match="new commit just now"):
        await local_review.review(1, model=model)
    assert not model.asked and not github["comments"]


def test_a_finding_keeps_its_indented_lines():
    answer = ("- **Major** `a.py:1`: breaks.\n  Fails when x is None.\n  Fix: check it.\n"
              "Not a finding\n- **Minor** `a.py:2`: odd.")
    assert local_review.findings(answer) == [
        "- **Major** `a.py:1`: breaks.\n  Fails when x is None.\n  Fix: check it.",
        "- **Minor** `a.py:2`: odd."]


def test_credentials_in_file_names_are_hidden():
    name = "keys/ghp_" + "a" * 36 + ".txt"
    text = local_review.build_comment([], "abc1234", "m",
                                      local_review.Parts(parts=["x"], too_large=[name], over=[name]))
    assert "ghp_" not in text and text.count("[redacted]") == 2


async def test_nothing_to_review(github):
    github["diff"] = file("package-lock.json")
    with pytest.raises(ReviewError, match="nothing to review.*`package-lock.json`"):
        await local_review.review(1, model=FakeModel())


def test_credentials_in_findings_are_hidden():
    text = local_review.build_comment(["- **Major** `a.py:1`: ghp_" + "a" * 36], "abc1234", "m",
                                      local_review.Parts(parts=["x"]))
    assert "ghp_" not in text and "[redacted]" in text
