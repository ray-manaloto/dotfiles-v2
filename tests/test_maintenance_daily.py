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


def test_the_summary_adds_the_trash_cause_to_its_failed_line(tmp_path, monkeypatch):
    mise = tmp_path / "mise"
    mise.write_text(
        "#!/bin/sh\necho 'ERROR mise cache prune: exit 1'\n"
        "echo 'ERROR trash-retention: cannot read x'\n"
        "for n in 1 2 3 4 5 6 7; do echo KEEP $n; done\n"
        "echo 'FAILED Trash retention'\necho '[host:prune] ERROR task failed'\nexit 1\n"
    )
    mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(md, "STEPS", md.STEPS[:1])
    log = tmp_path / "run.jsonl"
    assert md.run("apply", False, 4, log) == 1
    record = json.loads(log.read_text())
    # The cache-prune error is one host:prune may forgive; it is not this section's cause.
    both = "FAILED Trash retention; ERROR trash-retention: cannot read x"
    assert record["errors"][0]["message"] == both
    assert both in md._maintenance_problems(log, record["timestamp_unix_ns"], 30)[0]


def test_a_timeout_is_not_hidden_by_an_earlier_error_line(tmp_path, monkeypatch):
    mise = tmp_path / "mise"
    mise.write_text(
        "#!/bin/sh\necho 'ERROR mise cache prune: exit 1'\necho 'FAILED Trash retention'\n"
        "/bin/sleep 2\n"
    )
    mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(md, "STEPS", md.STEPS[:1])
    monkeypatch.setattr(md, "STEP_TIMEOUT", 0.5)
    log = tmp_path / "run.jsonl"
    assert md.run("apply", False, 4, log) == 1
    record = json.loads(log.read_text())
    assert record["errors"][0]["message"] == "host:prune: timed out after 0.5s"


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


def _fake_mise(tmp_path: Path, body: str) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    mise = bin_dir / "mise"
    mise.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    mise.chmod(0o755)
    return bin_dir


def test_run_keeps_host_prune_failed_lines_past_mise_footer(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    bin_dir = _fake_mise(
        tmp_path,
        """if [ "$2" = "host:prune" ]; then
  echo "MODE: APPLY (executing host prune and cleanup)"
  echo "ERROR mise prune: exit 1"
  echo "SKIP  staging-dir prune: staging-dir-check-failed: ps failed"
  echo "KEEP  installation: foo/1.0 (referenced by x)"
  echo "WARN  mise cache prune: Permission denied (os error 13)"
  echo "FAILED mise prune: exit 1" >&2
  echo "FAILED staging prune: reference or removal errors (see above)" >&2
  echo "host:prune: 2 step(s) failed; every other section ran" >&2
  echo "mise ERROR Failed to run task host:prune:" >&2
  echo "mise ERROR    0: task failed" >&2
  echo "mise ERROR    1: script exited with status 1" >&2
  echo "mise ERROR Location:" >&2
  echo "mise ERROR    src/task/task_script_parser.rs:123" >&2
  echo "mise ERROR Version:" >&2
  echo "mise ERROR    2026.12.18 macos-arm64 (2026-12-18)" >&2
  echo "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information" >&2
  exit 1
fi
exit 0
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{md.os.environ.get('PATH', '')}")
    log = tmp_path / "maintenance-daily.log.jsonl"
    reclaim = _write(
        tmp_path / "r.jsonl",
        _reclaim_line(md.time.time_ns(), "mac", []),
    )

    assert md.run("apply", False, 4, log) == 1
    capsys.readouterr()
    record = md.read_records(log)[-1]
    prune_step = record["steps"][0]
    tail = prune_step["tail"]
    assert "ERROR mise prune: exit 1" in tail
    assert "SKIP  staging-dir prune: staging-dir-check-failed: ps failed" in tail
    assert "FAILED mise prune: exit 1" in tail
    assert "FAILED staging prune: reference or removal errors (see above)" in tail
    # Chronological order preserved with no duplicates.
    assert tail.index("ERROR mise prune: exit 1") < tail.index(
        "FAILED mise prune: exit 1"
    )
    assert len(tail) == len(set(tail))
    assert "WARN  mise cache prune: Permission denied (os error 13)" not in tail

    err_msg = record["errors"][0]["message"]
    assert "FAILED mise prune: exit 1" in err_msg
    assert "staging-dir-check-failed: ps failed" in err_msg
    assert "Run with --verbose" not in err_msg

    assert md.check(log, reclaim, "mac", now_ns=record["timestamp_unix_ns"]) == 1
    err = capsys.readouterr().err
    assert "FAILED mise prune: exit 1" in err
    assert "Run with --verbose" not in err


def test_run_bounds_large_error_flood_and_keeps_first_and_last_failures(
    tmp_path: Path, monkeypatch
) -> None:
    bin_dir = _fake_mise(
        tmp_path,
        """if [ "$2" = "host:prune" ]; then
  i=1
  while [ "$i" -le 120 ]; do
    echo "ERROR noisy failure $i"
    i=$((i + 1))
  done
  echo "FAILED final prune summary" >&2
  echo "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information" >&2
  exit 1
fi
exit 0
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{md.os.environ.get('PATH', '')}")
    log = tmp_path / "maintenance-daily.log.jsonl"

    assert md.run("apply", False, 4, log) == 1
    record = md.read_records(log)[-1]
    tail = record["steps"][0]["tail"]
    assert len(tail) <= md.FAILURE_HEAD + md.FAILURE_TAIL + md.TAIL_LINES
    assert "ERROR noisy failure 1" in tail
    assert "FAILED final prune summary" in tail
    assert record["errors"][0]["message"] == "FAILED final prune summary"


def test_run_keeps_passing_tail_compact_and_preserves_due_lines(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    bin_dir = _fake_mise(
        tmp_path,
        """if [ "$2" = "agentsview:maintenance" ]; then
  echo "DUE: the weekly agentsview clean-up did not run: outside window"
  for i in 1 2 3 4 5 6 7; do
    echo "KEEP trailing info $i"
  done
fi
exit 0
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{md.os.environ.get('PATH', '')}")
    log = tmp_path / "maintenance-daily.log.jsonl"
    reclaim = _write(
        tmp_path / "r.jsonl",
        _reclaim_line(md.time.time_ns(), "pc", []),
    )

    assert md.run("apply", False, 4, log) == 0
    capsys.readouterr()
    record = md.read_records(log)[-1]
    av_step = next(s for s in record["steps"] if s["name"] == "agentsview:maintenance")
    assert av_step["tail"][0].startswith("DUE: the weekly agentsview clean-up")
    assert len(av_step["tail"]) == md.TAIL_LINES + 1
    assert md.check(log, reclaim, "pc", now_ns=record["timestamp_unix_ns"]) == 0
    assert (
        "WARN  maintenance-last-run: agentsview:maintenance: DUE: the weekly agentsview clean-up"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        (
            [
                "gh-scopes: login lacks read:user (have: repo)",
                "gh-email-readable: primary email verified=true",
                "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information",
            ],
            "gh-scopes: login lacks read:user (have: repo)",
        ),
        (
            [
                "agentsview: database is locked",
                "the hub runs again",
                "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information",
            ],
            "agentsview: database is locked",
        ),
        (
            [
                "host:packages: monit restart pending; retry with mise run host:packages --apply",
                "host:packages: not everything was upgraded; the last plan was:",
                "pour git/2.99.0 (requested)",
            ],
            "host:packages: monit restart pending; retry with mise run host:packages --apply",
        ),
        (
            [
                "host:lock-reap: lock-reap: FAILED /tmp/x.lock: unlink failed",
                "host:lock-reap: lock-reap: KEPT /tmp/y.lock: active",
            ],
            "host:lock-reap: lock-reap: FAILED /tmp/x.lock: unlink failed",
        ),
        (
            [
                "BLOCKED native tool prune: invalid mise ls --prunable response",
                "host:prune: mise prune is blocked; fix the cause above",
                "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information",
            ],
            "BLOCKED native tool prune: invalid mise ls --prunable response",
        ),
        (
            [
                "agentsview: database is locked",
                "the hub runs again",
                "[agentsview:maintenance] ERROR task failed",
                "mise ERROR error running host/prune: exited with code 1",
                "mise ERROR 1 task failed",
                "mise ERROR Version: 2026.12.18 macos-arm64 (2026-12-25)",
                "mise ERROR Run with --verbose or MISE_VERBOSE=1 for more information",
            ],
            "agentsview: database is locked",
        ),
        (
            ["agentsview: database is locked", "\x1b[0m"],
            "agentsview: database is locked",
        ),
        (
            ["\x1b[0m", "\x1b[?25h"],
            "exit 1",
        ),
    ],
)
def test_failure_summary_prefers_real_failure_over_trailing_noise(
    tail: list[str], expected: str
) -> None:
    assert md._failure_summary(tail, 1) == expected


def test_run_handles_indented_failures_and_ignores_indented_warnings(
    tmp_path: Path, monkeypatch
) -> None:
    bin_dir = _fake_mise(
        tmp_path,
        """if [ "$2" = "host:prune" ]; then
  echo "  WARN  mise cache prune: Permission denied (os error 13)"
  echo "  FAILED indented failure cause" >&2
  for i in 1 2 3 4 5 6; do
    echo "KEEP trailing $i"
  done
  echo "[host:prune] ERROR task failed" >&2
  echo "mise ERROR Version: 2026.12.18 macos-arm64 (2026-12-25)" >&2
  exit 1
fi
exit 0
""",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{md.os.environ.get('PATH', '')}")
    log = tmp_path / "maintenance-daily.log.jsonl"

    assert md.run("apply", False, 4, log) == 1
    record = md.read_records(log)[-1]
    tail = record["steps"][0]["tail"]
    assert "  FAILED indented failure cause" in tail
    assert "  WARN  mise cache prune: Permission denied (os error 13)" not in tail
    assert record["errors"][0]["message"] == "FAILED indented failure cause"
