"""Splits the test suite into shards, so CI can run it as parallel jobs.

    python -m pytest --shard=2/4

runs the second of four shards. Each test file goes to exactly one shard, whole, so a file's
tests keep running together and in order. Files are spread by how long they took last time
(tests/durations.json, refreshed with scripts/update_test_durations.py), longest first onto the
least loaded shard. A file missing from that list counts as an average file.

--shard-list=PATH writes the node ids this shard kept, one per line. CI compares the lists from
every shard with a full collection, so no test can be dropped or run twice by the split.
"""
import json
from pathlib import Path

import pytest

DURATIONS = Path(__file__).with_name("durations.json")


def parse_shard(value: str) -> tuple[int, int]:
    try:
        index, total = (int(part) for part in value.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard expects N/M, such as 2/4, not {value!r}") from None
    if total < 1 or not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {value}: N must be between 1 and M")
    return index, total


def load_durations(path: Path = DURATIONS) -> dict[str, float]:
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    return {str(name): float(seconds) for name, seconds in data.items()}


def assign(files: list[str], total: int, durations: dict[str, float]) -> dict[str, int]:
    """Maps every file to a shard from 1 to total. The same inputs always give the same answer."""
    known = [durations[name] for name in files if name in durations]
    default = sum(known) / len(known) if known else 1.0
    weight = {name: durations.get(name, default) for name in files}
    loads = [0.0] * total
    shard_of = {}
    # Longest file first, ties by name, each onto the shard with the least time so far
    for name in sorted(files, key=lambda n: (-weight[n], n)):
        target = min(range(total), key=lambda i: (loads[i], i))
        loads[target] += weight[name]
        shard_of[name] = target + 1
    return shard_of


def file_of(item: pytest.Item) -> str:
    return item.nodeid.split("::", 1)[0]


def pytest_addoption(parser):
    group = parser.getgroup("sharding")
    group.addoption("--shard", default=None, metavar="N/M",
                    help="run only shard N of M (each test file goes to one shard)")
    group.addoption("--shard-list", default=None, metavar="PATH",
                    help="write the node ids kept in this shard to PATH")


@pytest.hookimpl(trylast=True)  # after -k, -m and other deselection, so the list is what runs
def pytest_collection_modifyitems(config, items):
    option = config.getoption("--shard")
    if option is None:
        return
    index, total = parse_shard(option)
    shard_of = assign(sorted({file_of(item) for item in items}), total, load_durations())
    kept = [item for item in items if shard_of[file_of(item)] == index]
    dropped = [item for item in items if shard_of[file_of(item)] != index]
    items[:] = kept
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    path = config.getoption("--shard-list")
    if path:
        Path(path).write_text("".join(f"{item.nodeid}\n" for item in kept))


def pytest_report_header(config):
    option = config.getoption("--shard")
    if option:
        return f"shard {option} (files spread by tests/durations.json)"
