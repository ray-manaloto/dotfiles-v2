"""Worktree sentinel rules (i)-(iv), dedupe state, fake OpenCode API notify.

Fixture repos are real tmp git repos with a linked worktree; the OpenCode API
is a fake executable injected via SENTINEL_OPENCODE_BIN that records prompt
posts. No network, no real sessions.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "worktree_sentinel", REPO / "tasks/py/worktree_sentinel.py"
)
assert SPEC is not None and SPEC.loader is not None
sentinel = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sentinel)

TEMPLATE = REPO / "templates/pr-checklist.md"
PLAN_ID = "2026-01-01-fixture"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


def _commit(root: Path, name: str, text: str) -> str:
    (root / name).write_text(text, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", f"add {name}")
    return subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    """(main checkout, linked wt/a worktree) with one commit on main."""
    main = tmp_path / "repo"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "config", "user.email", "fixture@example.com")
    _git(main, "config", "user.name", "Fixture")
    _commit(main, "README.md", "fixture\n")
    wt = tmp_path / "repo-wt-a"
    _git(main, "worktree", "add", "-q", "-b", "wt/a", str(wt))
    return main, wt


def _pin(wt: Path) -> None:
    (wt / "mise.local.toml").write_text(
        f'[env]\nPLAN_ID = "{PLAN_ID}"\n', encoding="utf-8"
    )


def _plan(wt: Path, body: str) -> None:
    plan_dir = wt / ".planning" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "task_plan.md").write_text(body, encoding="utf-8")


def _complete_plan_body() -> str:
    return (
        (TEMPLATE.read_text(encoding="utf-8"))
        .replace("status: pending", "status: n-a")
        .replace("evidence: ;", "evidence: ;")
        .replace("reason:", "reason: fixture")
    )


def _fake_opencode(tmp_path: Path, session_dirs: list[str]) -> tuple[Path, Path]:
    """Executable fake `opencode api ...`; posts are appended to the log file."""
    script = tmp_path / "fake-opencode"
    log = tmp_path / "posts.log"
    sessions = json.dumps(
        [{"id": "ses_fixture", "location": {"directory": d}} for d in session_dirs]
    )
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['api', 'get']:\n"
        f"    print({sessions!r})\n"
        "elif args[:2] == ['api', 'post']:\n"
        "    with open(os.environ['FAKE_POST_LOG'], 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps(args) + '\\n')\n"
        "else:\n"
        "    sys.exit(3)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def test_dirty_without_plan_pin(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    (wt / "README.md").write_text("dirty\n", encoding="utf-8")
    violations, _notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    rules = [v["rule"] for v in violations]
    assert rules == ["dirty-no-plan"]


def test_dirty_with_blank_plan_and_missing_checklist(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    _pin(wt)
    _plan(wt, "# Plan\n\nnothing real yet\n")
    (wt / "README.md").write_text("dirty\n", encoding="utf-8")
    violations, _notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    rules = {v["rule"] for v in violations}
    assert "dirty-no-plan" in rules
    assert "checklist-invalid" in rules


def test_valid_plan_and_clean_tree_is_quiet(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    _pin(wt)
    _plan(wt, _complete_plan_body())
    violations, _notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    assert violations == []


def test_checklist_invalid_detail_names_first_error(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    _pin(wt)
    body = _complete_plan_body().replace("`PW4`", "`PW4`")
    body = "\n".join(ln for ln in body.splitlines() if "`PW4`" not in ln)
    _plan(wt, body)
    violations, _notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    invalid = [v for v in violations if v["rule"] == "checklist-invalid"]
    assert len(invalid) == 1 and "PW4" in invalid[0]["detail"]


def _progress_failure(tmp_path: Path, heading: str) -> list[dict[str, str]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    main, wt = _repo(tmp_path)
    _pin(wt)
    _plan(wt, _complete_plan_body())
    progress = wt / ".planning" / PLAN_ID / "progress.md"
    progress.write_text(
        f"# Progress\n\n{heading}\n"
        "| Error | Resolution |\n|---|---|\n"
        "| pytest gate failed exit 1 with secret-token-text | |\n"
        "| typo fixed | corrected spelling |\n",
        encoding="utf-8",
    )
    violations, _notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    return violations


def test_open_progress_failure_real_heading(tmp_path: Path) -> None:
    # Real progress.md files use `### Errors`; task plans use
    # `## Errors Encountered`. Both must fire, and neither the row text
    # nor the secret-looking cell may leak into the violation detail.
    for heading in ("### Errors", "## Errors Encountered", "#### Errors"):
        violations = _progress_failure(
            tmp_path / heading.replace("#", "h").replace(" ", "_"), heading
        )
        assert [v["rule"] for v in violations] == ["progress-failure-open"], heading
        assert "secret-token-text" not in violations[0]["detail"]
        assert "first:" not in violations[0]["detail"]


def test_dirty_tracked_fails_closed_on_non_repo(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(RuntimeError, match="git status failed"):
        sentinel.dirty_tracked(tmp_path)


def test_receipt_unreadable_inputs_note_unknown(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    _pin(wt)
    _plan(wt, _complete_plan_body())
    # No origin/main ref at all: explicit [U], never a silent pass.
    _violations, notes = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: None)
    assert any("[U]" in n and "origin/main" in n for n in notes)


def test_receipts_stale_after_main_moves(tmp_path: Path) -> None:
    main, wt = _repo(tmp_path)
    _pin(wt)
    _plan(wt, _complete_plan_body())
    receipt_sha = subprocess.run(
        ["git", "-C", str(main), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _commit(main, "second.txt", "main moved\n")
    origin_sha = subprocess.run(
        ["git", "-C", str(main), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(main, "update-ref", "refs/remotes/origin/main", origin_sha)
    _commit(wt, "work.txt", "branch work\n")
    code, rel = sentinel._git(wt, "rev-parse", "--git-path", "dotfiles-local-gates-v2")
    assert code == 0
    receipt_path = Path(rel.strip())
    if not receipt_path.is_absolute():
        receipt_path = wt / receipt_path
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(receipt_sha + "\n", encoding="ascii")

    stale, _ = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: True)
    assert [v["rule"] for v in stale] == ["receipts-stale"]
    fresh, _ = sentinel.scan(main, TEMPLATE, gh_lookup=lambda b: False)
    assert fresh == []


def test_notify_once_dedupes_and_dry_run_sends_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    main, wt = _repo(tmp_path)
    (wt / "README.md").write_text("dirty\n", encoding="utf-8")
    fake, log = _fake_opencode(tmp_path, [str(wt)])
    monkeypatch.setenv("SENTINEL_OPENCODE_BIN", str(fake))
    monkeypatch.setenv("FAKE_POST_LOG", str(log))
    state = tmp_path / "state.json"
    argv = ["--repo", str(main), "--template", str(TEMPLATE), "--state", str(state)]

    assert sentinel.main(argv) == 0  # dry-run default
    assert not log.exists()

    assert sentinel.main([*argv, "--notify"]) == 0
    posts = log.read_text(encoding="utf-8").splitlines()
    assert len(posts) == 1
    assert "dirty-no-plan" in posts[0] and "ses_fixture" in posts[0]

    assert sentinel.main([*argv, "--notify"]) == 0  # deduped by state
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1


def test_no_session_records_unknown_and_continues(tmp_path: Path, monkeypatch) -> None:
    main, wt = _repo(tmp_path)
    (wt / "README.md").write_text("dirty\n", encoding="utf-8")
    fake, log = _fake_opencode(tmp_path, [])
    monkeypatch.setenv("SENTINEL_OPENCODE_BIN", str(fake))
    monkeypatch.setenv("FAKE_POST_LOG", str(log))
    state = tmp_path / "state.json"
    rc = sentinel.main(
        [
            "--repo",
            str(main),
            "--template",
            str(TEMPLATE),
            "--state",
            str(state),
            "--notify",
        ]
    )
    assert rc == 0
    assert not log.exists()
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["notified"] == {}


def test_message_is_short_and_secret_free(tmp_path: Path) -> None:
    _main, wt = _repo(tmp_path)
    message = sentinel.message_for(
        {
            "worktree": str(wt),
            "branch": "wt/a",
            "rule": "dirty-no-plan",
            "detail": "no PLAN_ID pinned; tracked dirty: README.md",
            "next_step": sentinel.NEXT_STEPS["dirty-no-plan"],
        }
    )
    assert len(message) < 280
    assert "dirty-no-plan" in message and "wt/a" in message
    assert os.environ.get("HOME", "") not in message
    # Dirty file names stay in local output, never in a session prompt.
    assert "README.md" not in message
    assert "tracked dirty files present" in message


def test_state_ttl_and_atomic_save(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    state = tmp_path / "state.json"
    old = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    state.write_text(
        json.dumps({"notified": {"k-old": old, "k-fresh": fresh, "k-junk": "nope"}}),
        encoding="utf-8",
    )
    loaded = sentinel.load_state(state)
    assert loaded["notified"] == {"k-fresh": fresh}
    sentinel.save_state(state, loaded)
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["notified"] == {"k-fresh": fresh}
    assert not (tmp_path / "state.json.tmp").exists()
    with sentinel.state_lock(state):
        assert (tmp_path / "state.json.lock").exists()


def test_gh_unknown_is_unreadable_not_false(tmp_path: Path) -> None:
    assert sentinel.gh_pr_mergeable("wt/a", None) is None
    fake_gh = tmp_path / "fake-gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "v = sys.argv[sys.argv.index('--head') + 1]\n"
        "state = 'UNKNOWN' if v == 'wt/unknown' else 'MERGEABLE'\n"
        "print(json.dumps([{'number': 1, 'mergeable': state}]))\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    assert sentinel.gh_pr_mergeable("wt/unknown", str(fake_gh)) is None
    assert sentinel.gh_pr_mergeable("wt/ok", str(fake_gh)) is True
