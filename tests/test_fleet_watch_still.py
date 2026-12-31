"""The alarm must be explainable by current evidence on this host."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from env_smoke import quota
from fleet import core, tab_health, watch_still

NOW = 100_000


def tab(name="t1", status="done", seconds=900, agent="codex"):
    return SimpleNamespace(
        address=name, status=status, wait_seconds=seconds, agent=agent
    )


@pytest.fixture
def inspect_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = watch_still.directory() / "parked.json"
    path.parent.mkdir(parents=True)

    def detect(tabs, *, parked=(), others=(), command=pytest.fail, errors=None):
        entries = [
            {"tab": f"pc/t{i}", "reason": row} for i, row in enumerate(parked, 1)
        ]
        path.write_text(json.dumps({"others": others, "parked": entries}))
        events = []
        watch_still.findings(
            tabs,
            core.FleetHost.PC,
            NOW,
            command,
            lambda kind, subject, message: events.append((kind, subject, message)),
            errors.append if errors is not None else pytest.fail,
        )
        assert all(
            kind == "STANDS-STILL" and "private" not in msg for kind, _, msg in events
        )
        return [subject for _, subject, _ in events]

    return detect


def test_only_stopped_owned_local_sessions_with_known_age(inspect_stops):
    tabs = [
        tab(),
        tab("t2", "idle"),
        tab("t3", "error"),
        tab("t4", "stopped"),
        tab("t5", "working"),
        tab("t6", seconds=899),
        tab("t7", seconds=None),
        tab("t8"),
        tab("mac/t9"),
        tab("t10", "blocked"),
        tab("private\nbad"),
    ]
    errors = []
    assert inspect_stops(tabs, others=["pc/t8", "mac/t1"], errors=errors) == [
        "t1",
        "t2",
        "t3",
        "t4",
        "t10",
    ]
    assert errors == ["Missing status time for stopped tab t7"]


@pytest.mark.parametrize(
    ("reason", "quiet"),
    [
        ({"owner": "private question", "at": NOW - 86399}, True),
        ({"owner": "private question", "at": NOW - 86400}, False),
        ({"owner": "private question", "at": NOW + 1}, False),
        ({"owner": " Finished. ", "at": NOW}, False),
        ({"until": NOW + 3600, "why": "finished"}, False),
        ({"until": NOW + 21600, "why": "private reason"}, True),
        ({"until": NOW + 21601, "why": "private reason"}, False),
        ({"until": NOW, "why": "private reason"}, False),
    ],
)
def test_bounded_reasons(inspect_stops, reason, quiet):
    assert inspect_stops([tab()], parked=[reason]) == ([] if quiet else ["t1"])


def test_bad_entry_never_hides_a_stop_or_cancels_valid_exclusions(inspect_stops):
    errors = []
    parked = [{"finished": True}, {"owner": "private question", "at": NOW}]
    assert inspect_stops(
        [tab(), tab("t2"), tab("t3")],
        parked=parked,
        others=["pc/t3", "invalid"],
        errors=errors,
    ) == ["t1"]
    assert errors == [
        "Invalid others entry in fleet watch parking",
        "Invalid parked entry in fleet watch parking",
    ]


def test_pr_queried_once_each_scan_and_failure_cannot_excuse(inspect_stops):
    calls = []

    def command(*args):
        calls.append(args)
        if answer is None:
            raise subprocess.TimeoutExpired("private text", 3)
        return answer

    for answer in ("OPEN", "MERGED", "CLOSED", None):
        errors = []
        found = inspect_stops(
            [tab(), tab("t2")],
            parked=[{"pr": "org/repo#12"}] * 2,
            command=command,
            errors=errors,
        )
        assert found == ([] if answer == "OPEN" else ["t1", "t2"])
        assert bool(errors) == (answer is None)
    assert len(calls) == 4
    assert calls[0][:6] == ("gh", "pr", "view", "12", "-R", "org/repo")


@pytest.mark.parametrize(
    ("numbers", "fresh", "probe_ok", "quiet"),
    [
        ([0, 4.9], True, True, True),
        ([0, 5], True, True, False),
        ([0, None], True, True, False),
        ([0], False, True, False),
        ([0], True, False, False),
        ([], True, True, False),
    ],
)
def test_only_all_fresh_groups_below_five_excuse_implicit_and_explicit_waits(
    inspect_stops, numbers, fresh, probe_ok, quiet
):
    calls = []

    def command(*args):
        calls.append(args)
        row = quota.failed("fixture").model_dump(mode="json")
        return json.dumps(
            {
                "readings": [
                    {
                        "harness": "agy",
                        "quota": dict(
                            row, probe_ok=probe_ok, fresh=fresh, percent_left=n
                        ),
                    }
                    for n in numbers
                ],
                "timestamp": "20261228T100000.000000000+0000",
                "timestamp_unix_ns": 1,
                "credits": [],
                "errors": [],
                "returns": [{"code": "RET_OK"}],
            }
        )

    errors = []
    found = inspect_stops(
        [tab(), tab("t2", agent="antigravity")],
        parked=[{"quota": "agy"}],
        command=command,
        errors=errors,
    )
    assert found == ([] if quiet else ["t1", "t2"])
    assert bool(errors) == (not probe_ok or not fresh or not numbers)
    assert calls == [("mise", "run", "-q", "env:quota", "--json", "--harness", "agy")]


def test_unread_allowance_fails_the_scan_only_for_a_wait_that_needs_it(inspect_stops):
    """The bare pc is not signed in to Antigravity, only its guests are."""

    def command(*_):
        raise subprocess.CalledProcessError(1, "env:quota")

    tabs, errors = [tab(agent="antigravity")], []
    assert inspect_stops(tabs, command=command, errors=errors) == ["t1"]
    assert errors == []
    wait = {"parked": [{"quota": "agy"}]}
    assert inspect_stops(tabs, **wait, command=command, errors=errors) == ["t1"]
    assert errors


def test_claude_wait_uses_statusline_only_before_expiry(inspect_stops):
    path = tab_health.claude_usage_path()
    path.parent.mkdir(exist_ok=True)
    full = {"used_percentage": 96, "resets_at": NOW + 1}
    for age, window, expected, unread in [
        (1, full, [], False),
        (1, {**full, "resets_at": NOW}, ["t1"], False),
        (1, {"used_percentage": 95, "resets_at": None}, ["t1"], False),
        (901, full, ["t1"], True),
        (-1, full, [], False),
        (-901, full, ["t1"], True),
        (1, None, ["t1"], True),
        (1, "damaged", ["t1"], True),
        (1, {**full, "used_percentage": None}, ["t1"], True),
        (1, {**full, "resets_at": None}, ["t1"], True),
    ]:
        usage = {"written_at_unix_ns": (NOW - age) * 10**9, "five_hour": window}
        path.write_text(json.dumps(usage))
        errors = []
        found = inspect_stops([tab()], parked=[{"quota": "claude"}], errors=errors)
        assert (found, bool(errors)) == (expected, unread)
    # One unusable window does not hide that the other one is exhausted.
    usage |= {"five_hour": {**full, "resets_at": None}, "seven_day": full}
    path.write_text(json.dumps(usage))
    assert not inspect_stops([tab()], parked=[{"quota": "claude"}])
