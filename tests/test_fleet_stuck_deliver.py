"""Stuck work reaches the board and the lead once, and goes away once settled (#1825)."""

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from dotfiles_py.generated.fleet_stuck_schema import StuckCase, StuckReport
from fleet import stuck_deliver as deliver

HOUR = 3600 * 10**9
START = 1_798_600_000 * 10**9


def case(head="a", **changes):
    fields = {
        "kind": "PR-BEHIND",
        "project": "demo",
        "branch": "wt/nightly",
        "head": head * 40,
        "detail": "5 commit(s) that GitHub lacked at the last fetch there",
        "places": ["pc/proj-demo:/workspace/demo"],
        "pr": 1031,
        "waiting": None,
    }
    return StuckCase.model_validate(fields | changes)


@dataclass
class World:
    path: Path
    calls: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    fail: dict = field(default_factory=dict)
    listening: bool = True

    def board(self, *args):
        reason = self.fail.get(args[0]) or self.fail.get(args[1])
        self.calls.append(args)
        if reason:
            raise deliver.BoardError(reason)
        return f"task-{len(self.calls)}"

    def send(self, _directory, line):
        if self.listening:
            self.lines.append(line)
        return self.listening

    def run(self, *cases, hours=0, unknown=()):
        """Load and save like the job does. Return the calls of this run."""
        before = len(self.calls)
        now = START + hours * HOUR
        report = StuckReport(
            timestamp="20261230T120000.000000000+0000",
            timestamp_unix_ns=now,
            cases=list(cases),
            unknown=list(unknown),
            errors=[],
            returns=[],
        )
        deliver.deliver(deliver.load(self.path), report, self.path)
        return self.calls[before:]


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path / "run.json")
    monkeypatch.setattr(deliver, "board", world.board)
    monkeypatch.setattr(deliver.watch_alarm, "send", world.send)
    return world


def test_one_card_and_one_alarm_per_case_until_it_is_settled(world):
    ((command, channel, text, *_),) = world.run(case())
    assert (command, channel) == ("create", "work/demo")
    assert text.startswith("PR-BEHIND demo wt/nightly #1031\n")
    assert "PR-BEHIND demo wt/nightly #1031" in world.lines[0]
    assert world.run(case(), hours=1) == []
    assert len(world.lines) == 1
    # A second case raises the alarm at once, and only the first alarm calls a case new.
    assert len(world.run(case(), case("b"), hours=2)) == 1
    assert "1 new, 2 open" in world.lines[1]
    world.run(case(), case("b"), hours=25)
    assert len(world.lines) == 2
    world.run(case(), case("b"), hours=26)
    assert "0 new, 2 open" in world.lines[2]
    # One case gets a decision and the other one is gone.
    closed = world.run(case(waiting="dropped"), hours=27)
    assert [(c[0], c[1]) for c in closed] == [
        ("cancel", "task-1"),
        ("cancel", "task-2"),
    ]
    assert closed[0][2] == "Settled: dropped"
    assert closed[1][2].startswith("Settled: no longer found")
    assert world.run(case(waiting="dropped"), hours=60) == []
    assert len(world.lines) == 3
    # Its time is over: a new card, not the canceled one.
    (again,) = world.run(case(), hours=61)
    assert again[0] == "create"
    assert again[-1] != world.calls[0][-1]


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        ("pc/proj-demo", True),
        ("pc/proj-demo:/workspace/demo", True),
        ("pc guests", True),
        ("GitHub demo", True),
        ("pc", False),
        ("vm", False),
        ("mac guests", False),
        ("GitHub other", False),
    ],
)
def test_a_silent_source_settles_nothing(world, source, kept):
    world.run(case())
    calls = world.run(hours=1, unknown=[source])
    assert [c[0] for c in calls] == ([] if kept else ["cancel"])


def test_a_folder_above_the_checkout_can_be_silent(world):
    world.run(case())
    assert world.run(hours=1, unknown=["pc/proj-demo:/workspace"]) == []
    assert len(world.run(hours=2, unknown=["pc/proj-demo:/work"])) == 1


def test_a_silent_copy_stays_known_while_another_one_answers(world):
    guest, mac = "pc/proj-demo:/workspace/demo", "mac:/demo"
    world.run(case(places=[mac, guest]))
    world.run(case(places=[mac]), hours=1, unknown=["pc/proj-demo"])
    assert world.run(hours=2, unknown=["pc/proj-demo"]) == []
    assert len(world.run(hours=3)) == 1


def test_a_merged_pull_request_needs_no_answer_from_the_copies(world):
    world.run(case(kind="PR-IDLE"))
    assert len(world.run(hours=1, unknown=["pc/proj-demo"])) == 1


def test_branches_at_the_same_commit_get_their_own_cards(world):
    calls = world.run(case(), case(branch="wt/other"), case(project="other"))
    assert len({call[-1] for call in calls}) == 3


def test_a_case_that_returns_after_an_unconfirmed_cancel_gets_a_new_card(world):
    ((*_, first),) = world.run(case())
    world.fail = {"cancel": "network_error"}  # The board may have closed it anyway.
    world.run(hours=1)
    world.fail = {}
    cancel, create = world.run(case(), hours=2)
    assert (cancel[0], cancel[1], create[0]) == ("cancel", "task-1", "create")
    assert create[-1] != first
    assert "1 new, 1 open" in world.lines[-1]


def test_a_corrected_clock_does_not_stop_the_reminder(world):
    world.run(case(), hours=9000)
    world.run(case())
    assert len(world.lines) == 2


def test_a_damaged_file_stops_the_job_without_quoting_it(world, monkeypatch, capsys):
    monkeypatch.setattr(deliver, "STATE", world.path)
    monkeypatch.setattr(deliver.stuck, "report", lambda: pytest.fail("ran anyway"))
    world.path.write_text('{"cards": [{"case": {"project": "secret-project"}}]}')
    assert deliver.scheduled() == 1
    output = "".join(capsys.readouterr())
    assert "invalid" in output
    assert "secret" not in output


def test_a_failed_board_is_made_up_for(world):
    world.fail = {"create": "network_error"}
    assert len(world.run(case(), case("b"))) == 1  # It does not wait for each card.
    assert len(world.lines) == 1
    # The task may exist, so the retry has the same key and text, although the case changed.
    world.fail = {}
    retry, _ = world.run(case(detail="changed"), case("b"), hours=1)
    assert retry == world.calls[0]
    # A refused card does not hold up the next one. One that a person closed is done.
    world.fail = {"task-2": "task_not_owned", "task-3": "task_finished"}
    assert len(world.run(hours=2)) == 2
    assert [c[1] for c in world.run(hours=3)] == ["task-2"]


def test_an_alarm_that_nobody_heard_is_sent_again(world):
    world.listening = False
    world.run(case())
    world.listening = True
    world.run(case(), hours=1)
    assert "1 new, 1 open" in world.lines[0]


def test_the_alarm_line_fits_the_listener(world):
    many = [case(f"{n:x}", branch=f"wt/ü-{'long-' * 8}{n}") for n in range(16)]
    world.run(*many)
    (line,) = world.lines
    assert line.isascii()
    assert 400 < len(line) <= 512
    assert line.startswith("STUCK-WORK 16 new, 16 open, 0 source(s) unknown; PR-BEHIND")
    assert world.run(*many, hours=1) == []


def test_the_doctor_row_sees_a_missing_old_or_undelivered_run(
    world, monkeypatch, capsys
):
    monkeypatch.setattr(deliver, "STATE", world.path)
    clock = [START]
    monkeypatch.setattr(deliver, "time_ns", lambda: clock[0])
    monkeypatch.setattr("fleet.watch_run.time_ns", lambda: clock[0])

    def verdict():
        capsys.readouterr()
        rc = deliver.check()
        return rc, capsys.readouterr().out.split(":")[0]

    assert verdict() == (0, "WARN")
    clock[0] += 12 * HOUR
    assert verdict() == (1, "FAIL")  # The job never ran.
    clock[0] = START
    world.run(case())
    assert verdict() == (0, "PASS")
    world.run(case(), unknown=["vm"])
    assert verdict() == (0, "WARN")
    world.listening = False
    world.run(case(), case("b"))
    assert verdict() == (0, "WARN")
    clock[0] += 13 * HOUR
    assert verdict() == (1, "FAIL")
    world.path.write_text("{")
    assert verdict() == (1, "FAIL")
