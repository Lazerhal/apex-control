"""Refreshes tests/durations.json, which CI uses to spread test files evenly over its shards.

    python -m pytest --junitxml=junit.xml            # a full run, sharded or not
    python scripts/update_test_durations.py junit.xml [more.xml ...]

Every CI run keeps each shard's report as the artifact api-shard-N (junit-N.xml), so the
four reports from one run on GitHub are a full run.

Each file's time is the sum of its tests' times, rounded to a tenth of a second. Files that
no longer exist drop out; files the reports don't mention keep their old time.
"""
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

DURATIONS = Path(__file__).resolve().parent.parent / "tests" / "durations.json"


def file_times(report: Path) -> dict[str, float]:
    times: dict[str, float] = defaultdict(float)
    for case in ET.parse(report).iter("testcase"):
        # classname is the dotted module path plus any class, such as tests.test_ledger.TestSync
        parts = case.get("classname", "").split(".")
        module = next((i for i, part in enumerate(parts) if part.startswith("test_")), None)
        if module is None:
            continue
        times["/".join(parts[:module + 1]) + ".py"] += float(case.get("time") or 0)
    return times


def main(reports: list[str]) -> None:
    if not reports:
        sys.exit(__doc__)
    old = json.loads(DURATIONS.read_text()) if DURATIONS.exists() else {}
    new: dict[str, float] = defaultdict(float)
    for report in reports:
        for name, seconds in file_times(Path(report)).items():
            new[name] += seconds
    root = DURATIONS.parent.parent
    merged = {name: round(new.get(name, old.get(name, 0.0)), 1)
              for name in sorted(set(old) | set(new)) if (root / name).exists()}
    DURATIONS.write_text(json.dumps(merged, indent=2) + "\n")
    print(f"{len(merged)} files, {sum(merged.values()):.0f} s in all, written to {DURATIONS}")


if __name__ == "__main__":
    main(sys.argv[1:])
