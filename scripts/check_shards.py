"""Checks that CI's test shards together ran every collected test exactly once.

    python scripts/check_shards.py all.txt shard-1.txt shard-2.txt ...

all.txt is the full collection; each shard file lists the node ids one shard kept
(pytest --shard-list). Exits 1, naming the tests, if any test is missing or in two shards.
"""
import sys
from collections import Counter
from pathlib import Path


def read_ids(path: str) -> list[str]:
    return [line for line in Path(path).read_text().splitlines() if line.strip()]


def check(everything: list[str], shards: dict[str, list[str]]) -> list[str]:
    problems = []
    counts = Counter(node for ids in shards.values() for node in ids)
    missing = sorted(set(everything) - set(counts))
    twice = sorted(node for node, n in counts.items() if n > 1)
    unknown = sorted(set(counts) - set(everything))
    if missing:
        problems.append(f"{len(missing)} tests ran in no shard: " + ", ".join(missing[:20]))
    if twice:
        problems.append(f"{len(twice)} tests ran in more than one shard: " + ", ".join(twice[:20]))
    if unknown:
        problems.append(f"{len(unknown)} tests ran but were not collected: "
                        + ", ".join(unknown[:20]))
    return problems


def main(args: list[str]) -> int:
    if len(args) < 2:
        print(__doc__)
        return 2
    everything = read_ids(args[0])
    shards = {path: read_ids(path) for path in args[1:]}
    for path, ids in shards.items():
        print(f"{path}: {len(ids)} tests")
    total = sum(len(ids) for ids in shards.values())
    print(f"{total} tests in {len(shards)} shards, {len(everything)} collected")
    problems = check(everything, shards)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
