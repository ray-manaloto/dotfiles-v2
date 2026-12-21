"""The hosted gate compares actual pytest node IDs, including parametrizations."""

import json

import pytest
from tasks_py_loader import load_module

shards = load_module("ci_pytest")


def test_controller_counts_worker_collection_once_and_requires_completion():
    recorder = shards.Recorder()
    for _ in range(2):
        recorder.pytest_xdist_node_collection_finished(["a", "b"])
    for node, seconds in (("a", 0.4), ("b", 0.7)):
        location = ("test_file.py", 1, node)
        for kind in (pytest.TestReport, pytest.SubtestReport):
            recorder.pytest_runtest_logreport(
                kind(node, location, {}, "passed", None, "call", duration=seconds)
            )
    recorder.pytest_runtest_logfinish("a")
    with pytest.raises(ValueError, match="exactly once"):
        recorder.timings()
    recorder.pytest_runtest_logfinish("b")
    assert recorder.timings() == {"a": 0.4, "b": 0.7}
    recorder.pytest_runtest_logfinish("b")
    with pytest.raises(ValueError, match="exactly once"):
        recorder.timings()


def test_partition_preserves_ids_and_per_test_totals():
    ids = ["a[0]", "a[1]", "b", "c", "d"]
    reports = [{"b": 2.5}, {"a[1]": 1}, {"c": 0}, {"a[0]": 0.1, "d": 0.9}]
    assert shards.combine(ids, reports) == {
        "a[0]": 0.1,
        "a[1]": 1,
        "b": 2.5,
        "c": 0,
        "d": 0.9,
    }


@pytest.mark.parametrize(
    "last",
    [
        {},  # Empty shard.
        {"a": 1},  # Same count, one duplicate and one missing.
        {"other": 1},  # Same count, wrong selection.
        {"d": 1, "extra": 1},
    ],
)
def test_partition_rejects_incomplete_or_invalid_reports(last):
    with pytest.raises(ValueError):
        shards.combine(["a", "b", "c", "d"], [{"a": 1}, {"b": 2}, {"c": 3}, last])


@pytest.mark.parametrize("value", [-1, 0, float("nan"), float("inf"), True, "1"])
def test_split_and_gate_reject_unusable_timings(tmp_path, value):
    history = tmp_path / "durations.json"
    history.write_text(json.dumps({"a": value}))
    with pytest.raises(ValueError, match="invalid test durations"):
        shards.read_durations(history)


def test_gate_requires_every_report_even_if_remaining_ids_match(tmp_path):
    (tmp_path / "collection.json").write_text(json.dumps(["a", "b", "c"]))
    for index, name in enumerate("abc", 1):
        (tmp_path / f"pytest-{index}.json").write_text(json.dumps({name: 1}))
    with pytest.raises(FileNotFoundError):
        shards.verify(tmp_path, tmp_path / "durations.json")
    assert not (tmp_path / "durations.json").exists()
