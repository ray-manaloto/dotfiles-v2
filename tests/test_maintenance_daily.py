"""Unit tests for the maintenance:daily runner: the due gate, the run record and the maintenance-last-run check."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import sys
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/lib"
TASKS = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/tasks"
sys.path.insert(0, str(LIB))
import maintenance_daily as md  # noqa: E402

H = md.NS_PER_HOUR


def _at(day: int, hour: int, minute: int = 0) -> int:
    """Local wall-clock time on 2026-12-<day> as unix ns."""
    return (
        int(dt.datetime(2026, 12, day, hour, minute).astimezone().timestamp()) * 10**9
    )


def _rec(
    ns: int, outcome: str = "ok", mode: str = "apply", steps: list | None = None
) -> dict:
    return {
        "task": "maintenance:daily",
        "mode": mode,
        "outcome": outcome,
        "rc": 0 if outcome == "ok" else 1,
        "timestamp": md.stamp(ns),
        "timestamp_unix_ns": ns,
        "steps": steps or [],
    }


@pytest.mark.parametrize(
    ("records", "now", "due"),
    [
        ([], _at(10, 13), True),  # never succeeded: run now
        (
            [_rec(_at(10, 4))],
            _at(10, 13),
            False,
        ),  # already ran after today's 04:00 slot
        (
            [_rec(_at(9, 4))],
            _at(10, 3),
            False,
        ),  # 23h old but the 04:00 slot has not come yet
        ([_rec(_at(9, 4))], _at(10, 4), True),  # the daily 04:00 run
        ([_rec(_at(9, 4))], _at(10, 9), True),  # Mac asleep at 04:00: catch up on wake
        ([_rec(_at(9, 10))], _at(10, 4), False),  # 18h after a catch-up: not yet
        (
            [_rec(_at(9, 10))],
            _at(10, 6),
            True,
        ),  # 20h after the catch-up and before the slot: drifts back
        (
            [_rec(_at(9, 4)), _rec(_at(10, 4), "failed")],
            _at(10, 5),
            False,
        ),  # failed: retry after 6h
        ([_rec(_at(9, 4)), _rec(_at(10, 4), "failed")], _at(10, 10), True),
        (
            [_rec(_at(10, 4), mode="dry-run")],
            _at(10, 13),
            True,
        ),  # a preview is not a success
        # A failed manual --apply after this slot's success retries after the backoff, not at the next slot.
        ([_rec(_at(10, 4)), _rec(_at(10, 5), "failed")], _at(10, 8), False),
        ([_rec(_at(10, 4)), _rec(_at(10, 5), "failed")], _at(10, 12), True),
    ],
)
def test_gate(records: list, now: int, due: bool) -> None:
    assert md.gate(records, now, 4)[0] is due


def test_read_records_skips_torn_lines(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps(_rec(_at(10, 4))) + "\n{torn\n[]\n", encoding="utf-8")
    assert [r["timestamp_unix_ns"] for r in md.read_records(log)] == [_at(10, 4)]


@pytest.mark.parametrize("orphan", [True, False])
def test_step_timeout_records_failure_and_releases_lock(tmp_path, monkeypatch, orphan):
    monkeypatch.chdir(tmp_path)
    hang = "exec >/dev/null 2>&1; exec /bin/sleep 2"
    if orphan:
        hang = "(trap '/bin/sleep 0.1; : > recovered' TERM; /bin/sleep 2) &"
    mise = tmp_path / "mise"
    mise.write_text(
        '#!/bin/sh\nif [ "$2" = host:prune ]; then\n'
        f"  printf 'partial'; {hang}\nelse\n  echo continued\nfi\n"
    )
    mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(md, "STEPS", md.STEPS[:2])
    monkeypatch.setattr(md, "STEP_TIMEOUT", 0.5)
    log = tmp_path / "run.jsonl"
    rc = md.run("dry-run", True, 4, log)
    record = json.loads(log.read_text())
    first, later = record["steps"]
    assert first["rc"] == 124
    assert first["duration_s"] < 2
    assert (tmp_path / "recovered").exists() == orphan
    assert rc == 1 and "timed out" in record["errors"][0]["message"]
    assert first["tail"][0] == "partial" and first["fix"]
    assert later["rc"] == 0 and later["tail"] == ["continued"]
    with (tmp_path / "maintenance-daily.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_step_preserves_child_timeout_diagnostic(tmp_path, monkeypatch):
    mise = tmp_path / "mise"
    mise.write_text(
        "#!/bin/sh\nprintf '\\033[32mDUE: retry\\033[0m\\rchild limit'\nexit 124\n"
    )
    mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    rc, tail, _ = md._run_step("fixture", None)
    assert (rc, tail) == (124, ["DUE: retry", "child limit"])


def _reclaim_line(ns: int, target: str, actions: list, apply: bool = True) -> str:
    return json.dumps(
        {
            "event": "host_reclaim",
            "timestamp": md.stamp(ns),
            "timestamp_unix_ns": ns,
            "response": {
                "reports": [{"target": target, "apply": apply, "actions": actions}],
                "errors": [],
            },
        }
    )


def _write(path: Path, *lines: str) -> Path:
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def test_check_passes_when_both_jobs_succeeded_recently(tmp_path: Path, capsys) -> None:
    log = _write(tmp_path / "m.jsonl", json.dumps(_rec(_at(10, 4))))
    reclaim = _write(
        tmp_path / "r.jsonl",
        _reclaim_line(
            _at(10, 4, 41), "mac", [{"source": "npm_cache", "status": "applied"}]
        ),
    )
    assert md.check(log, reclaim, "mac", now_ns=_at(10, 13)) == 0
    assert "ok" in capsys.readouterr().out


def test_check_shows_a_waiting_clean_up_without_failing(tmp_path: Path, capsys) -> None:
    step = {"name": "agentsview:maintenance", "rc": 0, "tail": ["x", "DUE: not run"]}
    log = _write(tmp_path / "m.jsonl", json.dumps(_rec(_at(10, 4), steps=[step])))
    reclaim = _write(tmp_path / "r.jsonl", _reclaim_line(_at(10, 4, 41), "pc", []))
    assert md.check(log, reclaim, "pc", now_ns=_at(10, 13)) == 0
    out = capsys.readouterr().out
    assert out.startswith(
        "WARN  maintenance-last-run: agentsview:maintenance: DUE: not run"
    )


def test_check_names_the_failed_step_and_its_fix(tmp_path: Path, capsys) -> None:
    step = {
        "name": "host:prune",
        "rc": 1,
        "outcome": "failed",
        "tail": ["mise ERROR Permission denied"],
        "fix": "do X",
    }
    log = _write(
        tmp_path / "m.jsonl", json.dumps(_rec(_at(10, 4), "failed", steps=[step]))
    )
    reclaim = _write(
        tmp_path / "r.jsonl",
        _reclaim_line(
            _at(10, 4, 41),
            "mac",
            [
                {
                    "source": "mise_cache",
                    "status": "failed",
                    "output_tail": [
                        "\x1b[91mPermission denied (os error 13)\x1b[0m",
                        "Location:",
                    ],
                }
            ],
        ),
        # A later dry run and another host's applying run are not this host's last applying run.
        _reclaim_line(_at(10, 9), "mac", [], apply=False),
        _reclaim_line(_at(10, 9), "pc", [{"source": "npm_cache", "status": "applied"}]),
    )
    assert md.check(log, reclaim, "mac", now_ns=_at(10, 13)) == 1
    err = capsys.readouterr().err
    assert "failed at host:prune (mise ERROR Permission denied); fix: do X" in err
    assert "failed at mise_cache (Permission denied (os error 13)); fix:" in err
    assert "\x1b" not in err


def test_check_fails_on_a_missing_or_stale_record(tmp_path: Path, capsys) -> None:
    reclaim = _write(tmp_path / "r.jsonl", _reclaim_line(_at(8, 4), "pc", []))
    assert md.check(tmp_path / "missing.jsonl", reclaim, "pc", now_ns=_at(10, 13)) == 1
    err = capsys.readouterr().err
    assert "no applying maintenance:daily run is recorded" in err
    assert "host:reclaim run on pc was 57.0h ago" in err
    assert (
        md.check(
            tmp_path / "missing.jsonl",
            tmp_path / "none.jsonl",
            "vm",
            now_ns=_at(10, 13),
        )
        == 1
    )
    assert "no applying host:reclaim run for vm" in capsys.readouterr().err


def test_check_surfaces_a_reclaim_run_that_failed_before_any_report(
    tmp_path: Path, capsys
) -> None:
    log = _write(tmp_path / "m.jsonl", json.dumps(_rec(_at(10, 4))))
    errored = json.dumps(
        {
            "timestamp": md.stamp(_at(10, 9)),
            "timestamp_unix_ns": _at(10, 9),
            "response": {
                "reports": [],
                "errors": [
                    {"code": "ERR_COMMAND_FAILED", "message": "registry unreadable"}
                ],
            },
        }
    )
    reclaim = _write(
        tmp_path / "r.jsonl",
        _reclaim_line(
            _at(10, 4, 41), "mac", [{"source": "npm_cache", "status": "applied"}]
        ),
        errored,
    )
    assert md.check(log, reclaim, "mac", now_ns=_at(10, 13)) == 1
    assert (
        "failed before reporting (ERR_COMMAND_FAILED: registry unreadable)"
        in capsys.readouterr().err
    )


def test_lines_backwards_reads_across_chunks(tmp_path: Path) -> None:
    path = _write(tmp_path / "f", *(f"line{i}" for i in range(50)))
    assert [b.decode() for b in md._lines_backwards(path, chunk=7)] == [
        f"line{i}" for i in reversed(range(50))
    ]
