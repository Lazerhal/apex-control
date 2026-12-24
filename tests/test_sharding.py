"""CI's test shards: every file in exactly one shard, spread by time, and the check that proves it."""
import json
import textwrap

import pytest

from scripts import check_shards, update_test_durations
from tests import sharding

FILES = [f"tests/test_{name}.py" for name in "abcdefghij"]


def test_parse_shard():
    assert sharding.parse_shard("2/4") == (2, 4)
    assert sharding.parse_shard("1/1") == (1, 1)
    for bad in ("0/4", "5/4", "1/0", "2", "a/b", "1/2/3", ""):
        with pytest.raises(pytest.UsageError):
            sharding.parse_shard(bad)


@pytest.mark.parametrize("total", [1, 2, 3, 4, 7, 10, 13])
def test_every_file_lands_in_exactly_one_shard(total):
    shard_of = sharding.assign(FILES, total, {})
    assert sorted(shard_of) == sorted(FILES)
    assert set(shard_of.values()) <= set(range(1, total + 1))


def test_the_split_is_the_same_every_time_and_in_any_order():
    durations = {name: float(i % 4) for i, name in enumerate(FILES)}
    first = sharding.assign(FILES, 3, durations)
    assert sharding.assign(list(reversed(FILES)), 3, durations) == first


def test_long_files_are_spread_out():
    durations = {"tests/test_a.py": 100, "tests/test_b.py": 90, "tests/test_c.py": 10,
                 "tests/test_d.py": 10, "tests/test_e.py": 10}
    shard_of = sharding.assign(list(durations), 2, durations)
    assert shard_of["tests/test_a.py"] != shard_of["tests/test_b.py"]
    loads = {1: 0.0, 2: 0.0}
    for name, shard in shard_of.items():
        loads[shard] += durations[name]
    assert max(loads.values()) - min(loads.values()) <= 30


def test_a_new_file_counts_as_an_average_file():
    durations = {"tests/test_a.py": 10.0, "tests/test_b.py": 30.0}
    files = ["tests/test_a.py", "tests/test_b.py", "tests/test_new.py"]
    # test_new (20 s, the average) joins test_a (10 s) rather than test_b (30 s)
    shard_of = sharding.assign(files, 2, durations)
    assert shard_of["tests/test_new.py"] == shard_of["tests/test_a.py"]
    # Over 3 shards it goes second, ahead of test_a: a small constant would put it last
    assert sharding.assign(files, 3, durations) == {
        "tests/test_b.py": 1, "tests/test_new.py": 2, "tests/test_a.py": 3}


def test_durations_file_lists_only_files_that_exist():
    root = sharding.DURATIONS.parent.parent
    durations = sharding.load_durations()
    assert durations, "tests/durations.json is missing or empty"
    assert all((root / name).is_file() for name in durations)


def test_missing_durations_file_means_no_times(tmp_path):
    assert sharding.load_durations(tmp_path / "none.json") == {}


def test_check_finds_missing_and_doubled_tests():
    everything = ["t.py::a", "t.py::b", "u.py::c"]
    assert check_shards.check(everything, {"1": ["t.py::a", "t.py::b"], "2": ["u.py::c"]}) == []
    problems = check_shards.check(everything, {"1": ["t.py::a", "u.py::c"], "2": ["u.py::c"]})
    assert any("no shard" in p and "t.py::b" in p for p in problems)
    assert any("more than one shard" in p and "u.py::c" in p for p in problems)
    problems = check_shards.check(everything[:2], {"1": everything})
    assert any("not collected" in p and "u.py::c" in p for p in problems)


def test_check_command(tmp_path, capsys):
    (tmp_path / "all.txt").write_text("t.py::a\nt.py::b\n")
    (tmp_path / "s1.txt").write_text("t.py::a\n")
    (tmp_path / "s2.txt").write_text("t.py::b\n")
    files = [str(tmp_path / name) for name in ("all.txt", "s1.txt", "s2.txt")]
    assert check_shards.main(files) == 0
    assert "2 tests in 2 shards, 2 collected" in capsys.readouterr().out
    assert check_shards.main(files[:2]) == 1


def test_junit_times_add_up_per_file(tmp_path, monkeypatch):
    report = tmp_path / "junit.xml"
    report.write_text(textwrap.dedent("""\
        <testsuites><testsuite>
          <testcase classname="tests.test_ledger" name="test_one" time="1.25"/>
          <testcase classname="tests.test_ledger.TestSync" name="test_two" time="0.5"/>
          <testcase classname="tests.test_auth" name="test_three" time="2"/>
        </testsuite></testsuites>
        """))
    assert update_test_durations.file_times(report) == {
        "tests/test_ledger.py": 1.75, "tests/test_auth.py": 2.0}

    durations = tmp_path / "tests" / "durations.json"
    durations.parent.mkdir()
    for name in ("test_ledger.py", "test_auth.py", "test_kept.py"):
        (durations.parent / name).write_text("")
    durations.write_text(json.dumps({"tests/test_kept.py": 4.0, "tests/test_gone.py": 9.0}))
    monkeypatch.setattr(update_test_durations, "DURATIONS", durations)
    update_test_durations.main([str(report)])
    assert json.loads(durations.read_text()) == {
        "tests/test_auth.py": 2.0, "tests/test_kept.py": 4.0, "tests/test_ledger.py": 1.8}
