"""Record pytest's actual collection and check the partition on a bare CI runner.

Only collect and shard run in the project environment. The final gate needs
neither pytest nor a tool install. A successful report is also a pytest-split
duration file, keyed by the original node IDs (including parameter IDs).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

SHARDS = 4


def read_durations(path: Path) -> dict[str, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data:
        raise ValueError(f"missing test durations in {path.name}")
    if not all(
        type(value) in (int, float) and math.isfinite(value) and value >= 0
        for value in data.values()
    ) or not any(data.values()):
        raise ValueError(f"invalid test durations in {path.name}")
    return data


def combine(collection: list[str], reports: list[dict[str, float]]) -> dict[str, float]:
    if (
        not isinstance(collection, list)
        or not collection
        or len(set(collection)) != len(collection)
    ):
        raise ValueError("expected a nonempty, unique unsharded collection")
    if len(reports) != SHARDS or not all(reports):
        raise ValueError(f"expected {SHARDS} nonempty shards")
    selected = Counter(node for report in reports for node in report)
    expected = Counter(collection)
    if selected != expected:
        raise ValueError(
            f"shards differ from collection: {(expected - selected).total()} missing, "
            f"{(selected - expected).total()} duplicate or unexpected"
        )
    return {node: value for report in reports for node, value in report.items()}


def verify(directory: Path, output: Path) -> None:
    collection = json.loads((directory / "collection.json").read_text(encoding="utf-8"))
    reports = [
        read_durations(directory / f"pytest-{index}.json")
        for index in range(1, SHARDS + 1)
    ]
    totals = combine(collection, reports)
    output.write_text(json.dumps(totals, sort_keys=True), encoding="utf-8")
    counts = " + ".join(str(len(report)) for report in reports)
    sys.stdout.write(f"Verified {counts} = {len(collection)} unique pytest node IDs\n")


class Recorder:
    """Controller-only hooks. Each xdist worker collects the same shard."""

    def __init__(self) -> None:
        self.collected: list[str] = []
        self.finished: list[str] = []
        self.seconds: dict[str, float] = defaultdict(float)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        if session.config.option.collectonly:
            self.collected = [item.nodeid for item in session.items]

    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        self.collected = list(ids)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        import pytest

        # The parent's call already includes each subtest. Count setup and teardown too.
        if not isinstance(report, pytest.SubtestReport):
            self.seconds[report.nodeid] += report.duration

    def pytest_runtest_logfinish(self, nodeid: str) -> None:
        self.finished.append(nodeid)

    def timings(self) -> dict[str, float]:
        if not self.collected or not (
            Counter(self.collected)
            == Counter(self.finished)
            == Counter(self.seconds.keys())
        ):
            raise ValueError("shard did not finish every collected test exactly once")
        return self.seconds


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect")
    collect.add_argument("output", type=Path)
    shard = commands.add_parser("shard")
    shard.add_argument("index", type=int, choices=range(1, SHARDS + 1))
    shard.add_argument("history", type=Path)
    shard.add_argument("output", type=Path)
    gate = commands.add_parser("verify")
    gate.add_argument("directory", type=Path)
    gate.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.command == "verify":
        verify(args.directory, args.output)
        return 0

    import pytest

    recorder = Recorder()
    options = ["-c", "pyproject.toml"]
    if args.command == "collect":
        options.extend(["--collect-only", "-q"])
    else:
        # pytest-split silently falls back to even weights for a missing file.
        read_durations(args.history)
        options.extend(
            [
                "-n",
                "auto",
                "--dist",
                "worksteal",
                "--splits",
                str(SHARDS),
                "--group",
                str(args.index),
                "--splitting-algorithm",
                "least_duration",
                "--durations-path",
                str(args.history),
            ]
        )
    status = pytest.main(options, plugins=[recorder])
    if status != pytest.ExitCode.OK:
        return int(status)
    result = recorder.collected if args.command == "collect" else recorder.timings()
    args.output.write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
