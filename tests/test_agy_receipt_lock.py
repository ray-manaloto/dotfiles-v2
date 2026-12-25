"""Receipt-file read-modify-write is serialised across worktrees and its lock wait is bounded."""

from __future__ import annotations

import fcntl
import importlib.util
import multiprocessing
import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

HOOK_PATH = (
    Path(__file__).resolve().parent.parent
    / "unix/home/.gemini/config/hooks/agy-code-review-guard.py"
)
WORKTREES = 6
ROUNDS = 5  # 30 receipts in total


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("agy_code_review_guard", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(path: Path, *args: str) -> str:
    env = {
        **os.environ,
        "HK": "0",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()  # fmt: skip


def _worker(wt: str, idx: int, barrier: Any) -> list[str]:
    guard = _load_guard()
    shas = []
    barrier.wait()
    for n in range(ROUNDS):
        (Path(wt) / f"f{idx}.txt").write_text(f"{n}\n")
        _git(Path(wt), "add", f"f{idx}.txt")
        _git(Path(wt), "commit", "-q", "-m", f"c{idx}-{n}")
        out = guard._record_receipt(Path(wt), "HEAD", f"w{idx} r{n}")
        shas.append(out["commit_sha"])
    return shas


def test_concurrent_records_from_many_worktrees_lose_no_entry(tmp_path: Path) -> None:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    (main / "README.md").write_text("x\n")
    _git(main, "add", "README.md")
    _git(main, "commit", "-q", "-m", "base")
    wts = []
    for i in range(WORKTREES):
        wt = tmp_path / f"wt{i}"
        _git(main, "worktree", "add", "-q", "-b", f"wt/n{i}", str(wt))
        wts.append(wt)
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as mgr:
        barrier = mgr.Barrier(WORKTREES)
        with ctx.Pool(WORKTREES) as pool:
            results = pool.starmap(
                _worker, [(str(w), i, barrier) for i, w in enumerate(wts)]
            )
    expected = {sha for shas in results for sha in shas}
    assert len(expected) == WORKTREES * ROUNDS
    common = main / ".git"
    stored = set(_load_guard()._load_receipts(common))
    assert expected - stored == set(), f"lost {len(expected - stored)} receipt(s)"


def test_lock_wait_is_bounded_with_a_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = _load_guard()
    monkeypatch.setattr(guard, "RECEIPT_LOCK_TIMEOUT_S", 0.3)
    lock_path = tmp_path / f".{guard.RECEIPT_FILENAME}.lock"
    with lock_path.open("a+") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
        with (
            pytest.raises(RuntimeError, match=r"receipt lock.*within 0\.3s"),
            guard._receipt_lock(tmp_path),
        ):
            pass
        with (
            pytest.raises(RuntimeError, match="receipt lock"),
            guard._receipt_lock(tmp_path, shared=True),
        ):
            pass
    with guard._receipt_lock(tmp_path):  # free again once the holder lets go
        pass


def test_lock_timeout_in_hook_and_push_paths_is_a_clear_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io
    import json
    import sys

    guard = _load_guard()

    def boom(*_a: object, **_k: object) -> object:
        msg = "could not take the receipt lock X within 0.1s"
        raise RuntimeError(msg)

    monkeypatch.setattr(guard, "_check_push", boom)
    monkeypatch.setattr(sys, "argv", ["guard", "--check-push", "--repo", "."])
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert guard.main() == 1
    assert "REFUSED: could not take the receipt lock" in capsys.readouterr().err

    monkeypatch.setattr(guard, "_run_hook", boom)
    monkeypatch.setattr(sys, "argv", ["guard", "--event", "pre-tool-use"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    assert guard.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "deny" and "receipt lock" in out["reason"]


def _receipt(sha: str) -> dict[str, str]:
    return {"commit_sha": sha, "tree_sha": "t"}


def test_count_cap_never_evicts_an_unmerged_wt_tip(tmp_path: Path) -> None:
    """#1217: the oldest receipt, an open wt/* tip, survives the cap; a merged wt/* tip does not."""
    guard = _load_guard()
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "commit", "-q", "--allow-empty", "-m", "base")
    _git(main, "branch", "wt/open")
    _git(main, "branch", "wt/merged")
    _git(main, "commit", "-q", "--allow-empty", "-m", "open")
    _git(main, "update-ref", "refs/heads/wt/open", "HEAD")
    _git(main, "reset", "-q", "--hard", "HEAD~1")
    _git(main, "commit", "-q", "--allow-empty", "-m", "merged")
    _git(main, "update-ref", "refs/heads/wt/merged", "HEAD")
    _git(main, "update-ref", "refs/remotes/origin/main", "HEAD")
    open_tip = _git(main, "rev-parse", "wt/open")
    merged_tip = _git(main, "rev-parse", "wt/merged")
    fakes = [f"{n:040x}" for n in range(40)]
    receipts = {sha: _receipt(sha) for sha in [open_tip, merged_tip, *fakes]}
    guard._write_receipts(main / ".git", fakes[-1], receipts)
    stored = guard._load_receipts(main / ".git")
    assert len(stored) == guard.MAX_STORED_RECEIPTS
    assert open_tip in stored and merged_tip not in stored and fakes[-1] in stored


def test_unreadable_branch_state_evicts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = _load_guard()
    monkeypatch.setattr(guard, "_git_output", lambda *_a, **_k: (1, ""))
    receipts = {f"{n:040x}": _receipt(f"{n:040x}") for n in range(40)}
    guard._write_receipts(tmp_path, f"{39:040x}", receipts)
    assert len(guard._load_receipts(tmp_path)) == 40
