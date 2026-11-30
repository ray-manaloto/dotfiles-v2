"""`tasks/pr/ship` waits out GitHub's stale PR head instead of refusing (pr-ship-stale-head-read).

`shipkit` and `gh` are PATH shims: shipkit refuses with `#N head is <old>, expected <pushed>` until it
is rerun with `--skip-local-gates`; gh answers `pr view --json headRefOid` with the old head for N calls
and then the pushed one. The task is driven end to end through `tasks/pr/ship` in a throwaway wt/* repo.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIP = Path(os.environ.get("PR_SHIP_UNDER_TEST", ROOT / "tasks/pr/ship"))
OLD = "1" * 40

SHIPKIT = """#!/usr/bin/env bash
echo "$*" >> "$SHIM_DIR/shipkit.calls"
case "$*" in
*--skip-local-gates*) echo "pr:ship: READY #7 head $HEAD_SHA"; exit "${RERUN_CODE:-0}" ;;
esac
case "$SHIPKIT_MODE" in
stale) echo "pr:ship: REFUSED: #7 head is $OLD_SHA, expected $HEAD_SHA"; exit 3 ;;
twopr) echo "pr:ship: REFUSED: #3 head is $OLD_SHA, expected ${OLD_SHA}"; echo "pr:ship: REFUSED: #7 head is $OLD_SHA, expected $HEAD_SHA"; exit 3 ;;
other) echo "pr:ship: REFUSED: #7 head is $OLD_SHA, expected ${OLD_SHA}"; exit 1 ;;
boom) echo "local gates failed (exit 2)"; exit 2 ;;
noisy) printf 'bad \\xff\\xfe\\n'; head -c 400000 /dev/zero | tr "\\0" "x"; echo; exit 2 ;;
esac
"""

GH = """#!/usr/bin/env bash
echo "$*" >> "$SHIM_DIR/gh.calls"
[ -n "$GH_SLEEP" ] && sleep "$GH_SLEEP"
[ -n "$MOVE_HEAD" ] && git commit -q --allow-empty -m moved
[ -n "$DIRTY" ] && echo x > tracked.txt
n=$(wc -l < "$SHIM_DIR/gh.calls")
if [ "$n" -le "$GH_STALE_CALLS" ]; then echo "$OLD_SHA"; else echo "$HEAD_SHA"; fi
"""


def _shim(path: Path, body: str) -> None:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _drive(
    tmp_path: Path,
    mode: str,
    stale_calls: int,
    wait: str = "30",
    extra=None,
    ship_args=(),
    tracked=False,
):
    work = tmp_path / "work"
    shims = tmp_path / "shims"
    work.mkdir()
    shims.mkdir()
    env = {
        **os.environ,
        "HK": "0",
        "HOME": str(tmp_path / "home"),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    env.pop("PLAN_ID", None)
    for cmd in (
        ["git", "init", "-q", "-b", "wt/demo", str(work)],
        ["git", "-C", str(work), "commit", "-q", "--allow-empty", "-m", "c"],
    ):
        subprocess.run(cmd, check=True, env=env)
    head = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True, env=env,
    ).stdout.strip()  # fmt: skip
    if tracked:
        (work / "tracked.txt").write_text("a\n")
        subprocess.run(
            ["git", "-C", str(work), "add", "tracked.txt"], check=True, env=env
        )
        subprocess.run(
            ["git", "-C", str(work), "commit", "-q", "-m", "t"], check=True, env=env
        )
        head = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
    _shim(shims / "shipkit", SHIPKIT)
    _shim(shims / "gh", GH)
    env.update(
        PATH=f"{shims}:{env['PATH']}",
        SHIM_DIR=str(shims),
        HEAD_SHA=head,
        OLD_SHA=OLD,
        SHIPKIT_MODE=mode,
        GH_STALE_CALLS=str(stale_calls),
        PR_SHIP_HEAD_FIRST_DELAY="0.05",
        PR_SHIP_HEAD_WAIT_SECONDS=wait,
    )
    env.update(extra or {})
    proc = subprocess.run(
        ["bash", str(SHIP), *ship_args],
        cwd=work, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60,
    )  # fmt: skip

    def calls(name: str) -> list[str]:
        f = shims / f"{name}.calls"
        return f.read_text().splitlines() if f.exists() else []

    return proc, calls


def test_waits_for_the_pr_head_then_resumes(tmp_path):
    proc, calls = _drive(tmp_path, "stale", stale_calls=3)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "READY #7" in out
    assert len(calls("gh")) == 4  # three stale reads, then the pushed head
    shipkit = calls("shipkit")
    assert len(shipkit) == 2 and "--skip-local-gates" in shipkit[1]


def test_timeout_fails_closed_without_resuming(tmp_path):
    proc, calls = _drive(tmp_path, "stale", stale_calls=10**6, wait="0.3")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 3, out
    assert "READY" not in out
    assert "still" in out and OLD in out
    assert len(calls("shipkit")) == 1  # no resume after the timeout


def test_refusal_for_another_sha_is_not_polled(tmp_path):
    proc, calls = _drive(tmp_path, "other", stale_calls=0)
    assert proc.returncode == 1
    assert calls("gh") == [] and len(calls("shipkit")) == 1


def test_other_failures_keep_their_exit_code(tmp_path):
    proc, calls = _drive(tmp_path, "boom", stale_calls=0)
    assert proc.returncode == 2
    assert calls("gh") == [] and len(calls("shipkit")) == 1


def test_head_moving_during_the_wait_fails_closed(tmp_path):
    proc, calls = _drive(tmp_path, "stale", stale_calls=0, extra={"MOVE_HEAD": "1"})
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert len(calls("shipkit")) == 1  # the rerun would have skipped the gates


def test_rerun_failure_exit_code_propagates_and_args_forward(tmp_path):
    proc, calls = _drive(
        tmp_path,
        "stale",
        stale_calls=1,
        extra={"RERUN_CODE": "4", "usage_title": "T"},
    )
    assert proc.returncode == 4
    first, second = calls("shipkit")
    assert "--title T" in first and "--title T" in second
    assert second.count("--skip-local-gates") == 1


def test_dirty_tracked_tree_during_the_wait_fails_closed(tmp_path):
    proc, calls = _drive(
        tmp_path, "stale", stale_calls=0, extra={"DIRTY": "1"}, tracked=True
    )
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert len(calls("shipkit")) == 1


def test_polls_the_pr_named_in_the_refusal(tmp_path):
    _, calls = _drive(tmp_path, "stale", stale_calls=0)
    assert calls("gh")[0].startswith("pr view 7 ")


def test_invalid_utf8_and_large_output_do_not_hang(tmp_path):
    proc, calls = _drive(tmp_path, "noisy", stale_calls=0)
    assert proc.returncode == 2
    assert len(calls("shipkit")) == 1


def test_polls_the_pr_of_the_matching_refusal_line(tmp_path):
    proc, calls = _drive(tmp_path, "twopr", stale_calls=1)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert all(c.split()[:3] == ["pr", "view", "7"] for c in calls("gh")), calls("gh")


def test_a_slow_gh_call_cannot_outlive_the_wait_budget(tmp_path):
    start = time.monotonic()
    proc, calls = _drive(
        tmp_path, "stale", stale_calls=0, wait="1", extra={"GH_SLEEP": "20"}
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 3, out
    assert len(calls("shipkit")) == 1
    # the 15s per-call cap alone would take 15s; the 1s budget must cut the call short
    assert time.monotonic() - start < 10, "gh call outlived the wait budget"
