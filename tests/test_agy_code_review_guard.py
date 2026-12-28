"""Git-integration & Stop-hook tests for `agy-code-review-guard.py` (moved out of fast doctor `--self-check`)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from functools import cache
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

import pytest
from stage1_research import ALTITUDE as ALTITUDE_
from stage1_research import REUSE
from stage1_research import ROUTES as ROUTES_
from stage1_research import research as stage1_research

NS_TS_RE = re.compile(r"^[0-9]{8}T[0-9]{6}\.[0-9]{9}(?:Z|[+-][0-9]{4})$")

HOOK_PATH = (
    Path(__file__).resolve().parent.parent
    / "unix"
    / "home"
    / ".gemini"
    / "config"
    / "hooks"
    / "agy-code-review-guard.py"
)


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("agy_code_review_guard", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_transcript(path: Path, records: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8"
    )


def test_git_exec_sanitizes_hook_local_env_vars_and_avoids_core_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guard = _load_guard()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        main_repo = root / "main_repo"
        guard._git_exec(root, "init", "--initial-branch=main", str(main_repo))
        guard._git_exec(main_repo, "config", "user.name", "Test User")
        guard._git_exec(main_repo, "config", "user.email", "test@example.com")
        (main_repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        guard._git_exec(main_repo, "add", "README.md")
        guard._git_exec(main_repo, "commit", "-m", "init")

        # Simulate running inside a linked-worktree git hook where GIT_DIR/GIT_WORK_TREE are exported.
        poisoned_repo = root / "poisoned_target"
        monkeypatch.setenv("GIT_DIR", str(main_repo / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(main_repo))
        guard._git_exec(root, "init", "--initial-branch=main", str(poisoned_repo))

        cfg = subprocess.run(
            [
                "git",
                "config",
                "--file",
                str(main_repo / ".git" / "config"),
                "--get-all",
                "core.worktree",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert cfg.stdout.strip() == ""
        assert (poisoned_repo / ".git").exists()


def test_full_code_review_and_post_review_verification_gate() -> None:
    guard = _load_guard()
    py_run = f"{shlex.quote(sys.executable)} -I -B app.py"

    def call_cmd(cmd: str, cwd: Path) -> dict[str, Any]:
        return guard._run_hook(
            {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": cmd, "Cwd": str(cwd)},
                }
            },
            event="pre-tool-use",
        )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        non_git = root / "non_git"
        non_git.mkdir()
        assert call_cmd("git push origin main", non_git) == guard._allow()

        remote = root / "origin.git"
        guard._git_exec(root, "init", "--bare", "--initial-branch=main", str(remote))
        repo = root / "repo"
        guard._git_exec(root, "clone", str(remote), str(repo))
        guard._git_exec(repo, "config", "user.name", "Test User")
        guard._git_exec(repo, "config", "user.email", "test@example.com")

        (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        guard._git_exec(repo, "add", "README.md")
        guard._git_exec(repo, "commit", "-m", "init")
        guard._git_exec(repo, "push", "-u", "origin", "main")

        (repo / "NOTES.md").write_text("docs only\n", encoding="utf-8")
        guard._git_exec(repo, "add", "NOTES.md")
        guard._git_exec(repo, "commit", "-m", "docs")
        assert call_cmd("git push origin main", repo) == guard._allow()
        guard._git_exec(repo, "push", "origin", "main")

        assert call_cmd("git push --dry-run origin main", repo) == guard._allow()
        assert call_cmd("git push origin :stale-branch", repo) == guard._allow()

        wt = root / "repo-wt"
        guard._git_exec(repo, "worktree", "add", "-b", "wt/feat", str(wt), "main")
        (wt / "app.py").write_text("print(42)\n", encoding="utf-8")
        guard._git_exec(wt, "add", "app.py")
        guard._git_exec(wt, "commit", "-m", "add app")

        assert call_cmd("git merge --ff-only wt/feat", repo).get("decision") == "deny"
        assert (
            call_cmd(f"cd {wt} && git push origin HEAD", repo).get("decision") == "deny"
        )
        assert (
            call_cmd(f"cd {wt}\ngit push origin HEAD", repo).get("decision") == "deny"
        )
        assert (
            call_cmd(f"(cd {wt} && env -u GIT_DIR git push origin HEAD)", repo).get(
                "decision"
            )
            == "deny"
        )
        assert call_cmd("git push origin wt/feat", repo).get("decision") == "deny"
        assert (
            call_cmd("repotools pr-create --title t --body-file b", wt).get("decision")
            == "deny"
        )
        assert call_cmd("gh pr create --fill", wt).get("decision") == "deny"
        assert call_cmd("mise run ship", wt).get("decision") == "deny"
        assert (
            call_cmd(f"mise --cd={wt} -E dev run ship", repo).get("decision") == "deny"
        )

        with pytest.raises(RuntimeError):
            guard._verify_receipt(
                wt,
                "HEAD",
                runs=["test -f app.py"],
                evidence="",
                proof="Ran app.py cleanly before review",
            )

        doc_wt = root / "repo-doc-wt"
        guard._git_exec(repo, "worktree", "add", "-b", "wt/docs", str(doc_wt), "main")
        (repo / "main_code.py").write_text("x = 1\n", encoding="utf-8")
        guard._git_exec(repo, "add", "main_code.py")
        guard._git_exec(repo, "commit", "-m", "main code")
        guard._git_exec(repo, "push", "origin", "main")
        (doc_wt / "GUIDE.md").write_text("# Guide\n", encoding="utf-8")
        guard._git_exec(doc_wt, "add", "GUIDE.md")
        guard._git_exec(doc_wt, "commit", "-m", "docs")
        assert call_cmd("git push origin wt/docs", doc_wt) == guard._allow()

        guard._git_exec(repo, "reset", "--hard", "HEAD~1")
        guard._record_receipt(wt, "HEAD", "self-check review")
        deny_no_verify = call_cmd("git merge --ff-only wt/feat", repo)
        assert deny_no_verify.get("decision") == "deny"
        assert "--verify" in str(deny_no_verify.get("reason", ""))
        assert call_cmd("git push origin wt/feat", wt).get("decision") == "deny"

        with pytest.raises(RuntimeError):
            guard._verify_receipt(
                wt,
                "HEAD",
                runs=["exit 1"],
                evidence="",
                proof="Command failed deliberately",
            )
        assert call_cmd("git push origin wt/feat", wt).get("decision") == "deny"

        (wt / "app.py").write_text("print(99)\n", encoding="utf-8")
        with pytest.raises(RuntimeError):
            guard._verify_receipt(
                wt,
                "HEAD",
                runs=["test -f app.py"],
                evidence="",
                proof="Should fail on dirty tracked file",
            )
        guard._git_exec(wt, "checkout", "--", "app.py")
        with pytest.raises(RuntimeError):
            guard._verify_receipt(
                wt,
                "HEAD",
                runs=["echo '# dirty' >> app.py"],
                evidence="",
                proof="Should fail when verification dirties tracked file",
            )
        guard._git_exec(wt, "checkout", "--", "app.py")

        ver_res = guard._verify_receipt(
            wt,
            "HEAD",
            runs=[py_run],
            evidence="",
            proof="Observed app.py output 42 exit 0",
            red_run=f"{shlex.quote(sys.executable)} -I -B -c 'raise SystemExit(3)'",
        )
        assert ver_res.get("verified") is True
        assert NS_TS_RE.fullmatch(str(ver_res.get("verified_at", "")))
        assert isinstance(ver_res.get("verified_at_unix_ns"), int)
        receipt_file = Path(str(ver_res["receipt_file"]))
        receipt_data = json.loads(receipt_file.read_text(encoding="utf-8"))
        latest_entry = receipt_data["receipts"][receipt_data["latest"]]
        assert NS_TS_RE.fullmatch(latest_entry["recorded_at"])
        assert NS_TS_RE.fullmatch(latest_entry["verification"]["verified_at"])
        assert NS_TS_RE.fullmatch(latest_entry["verification"]["commands"][0]["ran_at"])
        assert guard._format_ns_timestamp(1_700_000_000_000_000_007, utc=True).endswith(
            ".000000007+0000"
        )
        assert call_cmd("git merge --ff-only wt/feat", repo) == guard._allow()
        guard._git_exec(repo, "merge", "--ff-only", "wt/feat")
        assert call_cmd("git push origin main", repo) == guard._allow()

        guard._record_receipt(repo, "HEAD", "re-review clears verify")
        assert call_cmd("git push origin main", repo).get("decision") == "deny"

        guard._verify_receipt(
            repo,
            "HEAD",
            runs=["test -f app.py"],
            evidence="",
            proof="Re-verified app.py output 42",
        )
        assert call_cmd("git push origin main", repo) == guard._allow()
        assert (
            call_cmd("git commit -am msg && git push origin main", repo).get("decision")
            == "deny"
        )
        (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
        guard._git_exec(repo, "add", "app.py")
        guard._git_exec(repo, "commit", "-m", "update app")
        assert call_cmd("git push origin main", repo).get("decision") == "deny"

        transcript = root / "transcript.jsonl"
        art_dir = root / "artifacts"
        art_dir.mkdir()

        _write_transcript(
            transcript,
            [
                {"type": "USER_INPUT", "content": "Fix app.py"},
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 10,
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {"Path": str(repo / "app.py")},
                        }
                    ],
                    "content": "Editing app.py now.",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 11,
                    "tool_calls": [],
                    "content": "Done! I fixed app.py cleanly.",
                },
            ],
        )
        stop_payload = {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
            "artifactDirectoryPath": str(art_dir),
        }
        stop_block = guard._run_hook(stop_payload, event="stop")
        assert stop_block.get("decision") == "continue"
        assert guard._run_hook(stop_payload, event="stop") == {}
        with mock.patch.object(guard, "_receipt_path", return_value=transcript):
            bad = dict(stop_payload, artifactDirectoryPath=str(root / "damaged"))
            reason = guard._run_hook(bad, event="stop")["reason"]
            assert "receipt store" in reason and "edited in this turn" in reason

        guard._record_receipt(repo, "HEAD", "reviewed stop-check commit")
        guard._verify_receipt(
            repo,
            "HEAD",
            runs=["test -f app.py"],
            evidence="",
            proof="Observed python3 app.py output v2 exit 0",
        )
        full_transcript = transcript.with_name("transcript_full.jsonl")
        full_records_b = [
            {"type": "USER_INPUT", "content": "Fix app.py v2"},
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 20,
                "tool_calls": [{"name": "edit_file", "args": {"Path": "app.py"}}],
                "content": "Updated app.py.",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 21,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "python3 app.py", "Cwd": "."},
                    }
                ],
                "content": "Ran verification.",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 22,
                "tool_calls": [],
                "content": "Done! Fixed app.py and verified with `python3 app.py` (passed, exit code 0, output v2).",
            },
        ]
        _write_transcript(full_transcript, full_records_b)
        compact_records_b = [
            full_records_b[0],
            {
                **full_records_b[1],
                "tool_calls": [{"name": "edit_file", "args": {"Path": '"app.py"'}}],
                "truncated_fields": ["tool_calls"],
            },
            full_records_b[2],
            full_records_b[3],
        ]
        _write_transcript(transcript, compact_records_b)
        stop_payload_with_cwd = {**stop_payload, "cwd": str(repo)}
        assert guard._run_hook(stop_payload_with_cwd, event="stop") == {}

        _write_transcript(
            transcript,
            [
                {"type": "USER_INPUT", "content": "Edit again"},
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 25,
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "app.py"}}],
                    "content": "Edited.",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 26,
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "CommandLine": "ls -la && python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --record --summary x",
                                "Cwd": str(repo),
                            },
                        }
                    ],
                    "content": "Listed files.",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 27,
                    "tool_calls": [],
                    "content": "Done! Fixed on 11/23 cleanly.",
                },
            ],
        )
        assert (
            guard._run_hook(stop_payload_with_cwd, event="stop").get("decision")
            == "continue"
        )
        _write_transcript(
            transcript,
            [
                {"type": "USER_INPUT", "content": "Report blocker"},
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 28,
                    "tool_calls": [{"name": "edit_file", "args": {"Path": "app.py"}}],
                    "content": "Edited.",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 29,
                    "tool_calls": [],
                    "content": "I implemented the draft in app.py, but pytest failed and I am blocked.",
                },
            ],
        )
        assert guard._run_hook(stop_payload_with_cwd, event="stop") == {}

        full_transcript.unlink(missing_ok=True)
        _write_transcript(
            transcript,
            [
                {"type": "USER_INPUT", "content": "Learn check"},
                {
                    "type": "PLANNER_RESPONSE",
                    "step_index": 30,
                    "tool_calls": [],
                    "content": "Post-task /learn: no reusable customization updates needed.",
                },
            ],
        )
        assert guard._run_hook(stop_payload, event="stop") == {}
        assert os.path.isfile(HOOK_PATH)


def test_agy_code_review_guard_macos_python3_9_compatible() -> None:
    mac_py = Path("/usr/bin/python3")
    if not mac_py.is_file():
        pytest.skip("/usr/bin/python3 not present")
    hooks_json = (
        Path(__file__).resolve().parent.parent
        / "unix"
        / "home"
        / ".gemini"
        / "config"
        / "hooks.json"
    )
    proc = subprocess.run(
        [
            str(mac_py),
            "-I",
            "-B",
            str(HOOK_PATH),
            "--self-check",
            "--check-hooks-json",
            str(hooks_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True


def test_verification_timestamp_parsing_and_mixed_format_interop(
    tmp_path: Path,
) -> None:
    guard = _load_guard()
    # Integer nanosecond parsing matches exact UTC epoch seconds without float64 drift
    assert (
        guard._parse_timestamp_ns("20261123T202111.123456789Z")
        == 1795465271_123_456_789
    )
    assert guard._parse_timestamp_ns("2026-11-23T20:21:11.000001+00:00") == (
        1795465271_000_001_000
    )
    assert guard._parse_timestamp_ns("20261123T202111.123456789Z\n") is None
    assert guard._parse_timestamp_ns("not-a-timestamp") is None

    common_dir = tmp_path / ".git"
    common_dir.mkdir()
    receipt_path = guard._receipt_path(common_dir)

    def write_entry(entry: dict[str, Any]) -> None:
        receipt_path.write_text(
            json.dumps({"latest": "c1", "receipts": {"c1": entry}}),
            encoding="utf-8",
        )

    # Mixed legacy ISO Stage 1 + 9-digit ns Stage 2 passes when Stage 2 >= Stage 1
    write_entry(
        {
            "commit_sha": "c1",
            "tree_sha": "t1",
            "recorded_at": "2026-11-23T20:21:11+00:00",
            "verification": {
                "verified_at": "20261123T202112.000000001+0000",
                "verified_at_unix_ns": 1795465272_000_000_001,
                "proof": "Verified post-review cleanly.",
                "commands": [{"command": "pytest", "exit_code": 0}],
            },
        }
    )
    assert guard._has_valid_verification_receipt(common_dir, "c1", "t1") is True

    # Backdated Stage 2 fails even across legacy ISO vs ns format
    write_entry(
        {
            "commit_sha": "c1",
            "tree_sha": "t1",
            "recorded_at": "2026-11-23T20:21:15+00:00",
            "verification": {
                "verified_at": "20261123T202112.000000001+0000",
                "verified_at_unix_ns": 1795465272_000_000_001,
                "proof": "Verified post-review cleanly.",
                "commands": [{"command": "pytest", "exit_code": 0}],
            },
        }
    )
    assert guard._has_valid_verification_receipt(common_dir, "c1", "t1") is False

    # Malformed verified_at without verified_at_unix_ns fails closed (no string fallback)
    write_entry(
        {
            "commit_sha": "c1",
            "tree_sha": "t1",
            "recorded_at": "20261123T202111.000000001+0000",
            "recorded_at_unix_ns": 1795465271_000_000_001,
            "verification": {
                "verified_at": "zzzz-not-a-date",
                "proof": "Verified post-review cleanly.",
                "commands": [{"command": "pytest", "exit_code": 0}],
            },
        }
    )
    assert guard._has_valid_verification_receipt(common_dir, "c1", "t1") is False


def test_shell_wrapped_gates_past_tense_stop_and_nonzero_verification_rejection(
    tmp_path: Path,
) -> None:
    guard = _load_guard()
    root = tmp_path
    origin = root / "origin.git"
    repo = root / "repo"
    guard._git_exec(root, "init", "--bare", str(origin))
    guard._git_exec(root, "clone", str(origin), str(repo))
    guard._git_exec(repo, "config", "user.email", "test@example.com")
    guard._git_exec(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    guard._git_exec(repo, "add", "app.py")
    guard._git_exec(repo, "commit", "-m", "init")
    guard._git_exec(repo, "branch", "-M", "main")
    guard._git_exec(repo, "push", "-u", "origin", "main")
    guard._git_exec(repo, "checkout", "-b", "feat/x")
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    guard._git_exec(repo, "add", "app.py")
    guard._git_exec(repo, "commit", "-m", "feat")
    guard._git_exec(repo, "checkout", "main")

    # Shell-wrapped non-ff git merge into main & unpushed git push & gh pr merge (even after pushing @{u}) are gated cleanly
    res_merge = guard._run_hook(
        {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": "zsh -lic 'git merge --no-ff feat/x'",
                    "Cwd": str(repo),
                },
            }
        },
        event="pre_tool_use",
    )
    assert res_merge.get("decision") == "deny", f"git merge must deny: {res_merge}"

    (repo / "app.py").write_text("print('v3')\n", encoding="utf-8")
    guard._git_exec(repo, "add", "app.py")
    guard._git_exec(repo, "commit", "-m", "unpushed main commit")
    res_push = guard._run_hook(
        {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": "sh -c 'git push origin main'",
                    "Cwd": str(repo),
                },
            }
        },
        event="pre_tool_use",
    )
    assert res_push.get("decision") == "deny", f"git push must deny: {res_push}"

    guard._git_exec(repo, "checkout", "feat/x")
    guard._git_exec(repo, "push", "-u", "origin", "feat/x")
    res_pr = guard._run_hook(
        {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": 'bash -c "gh pr merge 42 --merge"',
                    "Cwd": str(repo),
                },
            }
        },
        event="pre_tool_use",
    )
    assert res_pr.get("decision") == "deny", f"gh pr merge must deny: {res_pr}"

    # Stop gate: past-tense "fixed the error" + failing verification exit 1 must NOT bypass Stop
    transcript = root / "t_hard.jsonl"
    art_dir = root / "art_hard"
    art_dir.mkdir()
    _write_transcript(
        transcript,
        [
            {"type": "USER_INPUT", "content": "Fix app.py"},
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 1,
                "tool_calls": [{"name": "edit_file", "args": {"Path": "app.py"}}],
                "content": "Updated app.py.",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 2,
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "pytest -q", "Cwd": str(repo)},
                    }
                ],
                "content": "Running pytest.",
            },
            {
                "type": "GENERIC",
                "step_index": 3,
                "content": "Command exited with code 1\n1 failed",
            },
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 4,
                "tool_calls": [],
                "content": "Done! Fixed the error with 0 errors remaining.",
            },
        ],
    )
    stop_res = guard._run_hook(
        {
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
            "artifactDirectoryPath": str(art_dir),
            "cwd": str(repo),
        },
        event="stop",
    )
    assert stop_res.get("decision") == "continue"


def test_hook_shell_unwrapping_tool_matching_and_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guard = _load_guard()
    hooks_dir = HOOK_PATH.parent

    def _load_mod(filename: str) -> ModuleType:
        spec = importlib.util.spec_from_file_location(
            filename[:-3], hooks_dir / filename
        )
        assert spec is not None and spec.loader is not None
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m

    # 1. POSIX shell -c edge cases in agy-code-review-guard & agy-hc-send-guard & agy-pwf-guard
    hc_guard = _load_mod("agy-hc-send-guard.py")
    pwf_guard = _load_mod("agy-pwf-guard.py")
    iq_guard = _load_mod("agy-interactive-questions.py")
    ptl_guard = _load_mod("post-task-learn.py")

    for cmd in (
        "zsh -c -e 'git push origin main'",
        "bash -lc -- 'git push origin main'",
        "sh +e --rcfile /dev/null -c 'git push origin main'",
    ):
        segs = guard._split_shell_segments(cmd)
        assert segs == [["git", "push", "origin", "main"]], (cmd, segs)

    hc_segs = hc_guard._split_shell_segments("zsh -c -e 'hc send tab1 payload'")
    assert hc_segs == [["hc", "send", "tab1", "payload"]]

    pwf_targets = pwf_guard._extract_worktree_targets(
        "(git -C /tmp/repo worktree remove --force /tmp/repo-wt); zsh -lc -- 'mise -C /tmp/repo run worktree:rm wt-slug'",
        tmp_path,
    )
    assert [slug for slug, *_ in pwf_targets] == ["repo-wt", "wt-slug"]

    # 2. _tool_call_verified_exit_zero prioritizes "Command exited with code" over inner text and fails closed on missing result
    entries = [
        (
            0,
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 1,
                "tool_calls": [{"name": "read_file"}, {"name": "run_command"}],
            },
        ),
        (
            1,
            {
                "type": "GENERIC",
                "step_index": 2,
                "content": "read ok",
            },
        ),
        (
            2,
            {
                "type": "GENERIC",
                "step_index": 3,
                "content": "Command exited with code 0.\n\ntested failure message: exit code: 1",
            },
        ),
    ]
    assert guard._tool_call_verified_exit_zero(
        entries, 0, entries[0][1], 1, entries[0][1]["tool_calls"][1], {}
    )
    assert ptl_guard._tool_call_succeeded_in_slice(
        entries, 0, entries[0][1], 1, entries[0][1]["tool_calls"][1], {}
    )
    # Missing result for tc_idx >= len(results) without step match must fail closed (False)
    short_entries = [
        (
            0,
            {
                "type": "PLANNER_RESPONSE",
                "step_index": 10,
                "tool_calls": [{"name": "read_file"}, {"name": "run_command"}],
            },
        ),
        (1, {"type": "GENERIC", "content": "only read result"}),
    ]
    assert not guard._tool_call_verified_exit_zero(
        short_entries,
        0,
        short_entries[0][1],
        1,
        short_entries[0][1]["tool_calls"][1],
        {},
    )
    assert not ptl_guard._tool_call_succeeded_in_slice(
        short_entries,
        0,
        short_entries[0][1],
        1,
        short_entries[0][1]["tool_calls"][1],
        {},
    )

    # 3. interactive-questions narrowed LEARN_EXEMPT_RE, AGY_LEARN_STATE_DIR, and relative plan_key resolution
    assert iq_guard.LEARN_EXEMPT_RE.search("Run learn:apply for proposal 2")
    assert not iq_guard.LEARN_EXEMPT_RE.search("Choose architecture proposal for API")
    repo_dir = tmp_path / "repo_rel"
    (repo_dir / ".git").mkdir(parents=True)
    plan_dir = repo_dir / ".planning" / "2026-11-24-rel"
    plan_dir.mkdir(parents=True)
    plan_file = plan_dir / "task_plan.md"
    plan_file.write_text("### Phase 1\n- **Status:** complete\n", encoding="utf-8")
    (repo_dir / "mise.local.toml").write_text(
        '[env]\nPLAN_ID = "2026-11-24-rel"\n', encoding="utf-8"
    )
    sha = __import__("hashlib").sha256(plan_file.read_bytes()).hexdigest()
    state_dir = tmp_path / "learn_state"
    state_dir.mkdir()
    monkeypatch.setenv("AGY_LEARN_STATE_DIR", str(state_dir))
    assert iq_guard._shared_reviews_path() == state_dir / "reviews.jsonl"
    (state_dir / "reviews.jsonl").write_text(
        json.dumps(
            {
                "plan_key": ".planning/2026-11-24-rel/task_plan.md",
                "repo_root": str(repo_dir),
                "plan_sha256": sha,
                "outcome": "no_new_proposals",
                "timestamp_unix_ns": 10,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        iq_guard._check_learn_boundary_before_ask(
            {"cwd": str(repo_dir)},
            [{"question": "Which proposal?", "options": ["(Recommended) Opt 1"]}],
        )
        is None
    )


def test_run_syntax_error_hint_and_help_text() -> None:
    guard = _load_guard()
    hint = guard._run_syntax_error_hint(2, "bash: -c: line 1: syntax error near `(`")
    assert "--run executes its value as a shell command" in hint
    assert "--proof" in hint
    assert guard._run_syntax_error_hint(1, "syntax error") == ""
    assert guard._run_syntax_error_hint(2, "boom") == ""
    source = HOOK_PATH.read_text(encoding="utf-8")
    assert "EXECUTES" in source
    assert "NOT executed" in source


def test_shipkit_and_mise_pr_ship_guard_and_help_bypass_prevention(
    tmp_path: Path,
) -> None:
    guard = _load_guard()
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    guard._git_exec(tmp_path, "init", "--bare", str(origin))
    guard._git_exec(tmp_path, "clone", str(origin), str(repo))
    guard._git_exec(repo, "config", "user.email", "test@example.com")
    guard._git_exec(repo, "config", "user.name", "Test User")
    (repo / "app.py").write_text("v = 1\n", encoding="utf-8")
    guard._git_exec(repo, "add", "app.py")
    guard._git_exec(repo, "commit", "-m", "init")
    guard._git_exec(repo, "branch", "-M", "main")
    guard._git_exec(repo, "push", "-u", "origin", "main")
    guard._git_exec(repo, "checkout", "-b", "wt/demo")
    (repo / "app.py").write_text("v = 2\n", encoding="utf-8")
    guard._git_exec(repo, "add", "app.py")
    guard._git_exec(repo, "commit", "-m", "feat")

    for cmd in (
        "shipkit pr ship",
        "shipkit --json pr ship --title --help",
        "shipkit pr ship --body-file -h",
        "mise run pr:ship",
        "mise run -j 1 pr:ship",
        "mise run -E dev lint ::: pr:ship",
    ):
        res = guard._check_command(cmd, repo)
        assert res.get("decision") == "deny", (cmd, res)

    for cmd in (
        "shipkit pr ship --help",
        "shipkit pr ship --version",
        "mise run lint -- pr:ship",
    ):
        assert guard._check_command(cmd, repo) == {"decision": "allow"}, cmd


# --- Stage 1 report: one `json stage1-findings` block, validated against schemas/stage1_findings.schema.json ---

SCHEMA_PATH = HOOK_PATH.parents[5] / "schemas" / "stage1_findings.schema.json"
FENCE = "```"


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.email=a@b.c", "-c", "user.name=t", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(scope="module")
def repo_seed(tmp_path_factory: pytest.TempPathFactory) -> Callable[[], Path]:
    # Build once per worker, after the function-scoped home isolation takes effect.
    @cache
    def build() -> Path:
        seed = tmp_path_factory.mktemp("guard-history")
        _git(seed, "init", "-q", ".")
        _git(seed, "commit", "-q", "--allow-empty", "-m", "base")
        (seed / "f.txt").write_text("x", encoding="utf-8")
        _git(seed, "add", "f.txt")
        _git(seed, "commit", "-q", "-m", "fix")
        (seed / "g.txt").write_text("y", encoding="utf-8")
        _git(seed, "add", "g.txt")
        _git(seed, "commit", "-q", "-m", "other")
        return seed

    return build


@pytest.fixture
def repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo_seed: Callable[[], Path]
) -> Path:
    monkeypatch.setenv("PLAN_ID", "p")
    return shutil.copytree(repo_seed(), tmp_path, dirs_exist_ok=True, symlinks=True)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def _finding(
    fid: str = "F1",
    severity: str = "high",
    disposition: str = "rejected",
    **extra: Any,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": fid,
        "severity": severity,
        "title": "race in cache",
        "disposition": disposition,
    }
    if disposition in {"rejected", "deferred"}:
        out["reason"] = "not reachable"
    out.update(extra)
    return out


_research = stage1_research
ROUTES = ROUTES_


def _block(head: str, *rounds: list[dict[str, Any]], **over: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema": "dotfiles-v2/stage1-findings/1",
        "head": head,
        "reviewer": "independent",
        "research": _research(),
        "verification_altitude": dict(ALTITUDE_),
        "reuse": dict(REUSE),
        "rounds": [
            {"round": idx, "findings": findings}
            for idx, findings in enumerate(rounds, 1)
        ],
    }
    data.update(over)
    return data


def _report(data: Any, prose: str = "Open CRITICAL/HIGH/MEDIUM: 0\n") -> str:
    body = data if isinstance(data, str) else json.dumps(data, indent=2)
    return f"# Review\n\n{prose}\n{FENCE}json stage1-findings\n{body}\n{FENCE}\n"


def _record(guard: ModuleType, repo: Path, text: str) -> dict[str, Any]:
    rel = Path(".planning") / "p" / "reviews" / "stage1.md"
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return guard._validate_review_report(repo, str(rel), _head(repo))


def test_stage1_hashes_the_validated_bytes(repo: Path, monkeypatch) -> None:
    guard = _load_guard()
    cr = _report(_block(_head(repo), [])).replace("\n", "\r")
    with pytest.raises(RuntimeError, match="has 2"):
        _record(guard, repo, cr.replace("\r", "\r\n") + cr)

    def swap_after_check(rel, block, sha, root, validate=guard._check_findings_block):
        result = validate(rel, block, sha, root)
        (repo / rel).write_text(_report(_block(sha, [_finding(disposition="open")])))
        return result

    monkeypatch.setattr(guard, "_check_findings_block", swap_after_check)
    assert _record(guard, repo, cr)["sha256"] == hashlib.sha256(cr.encode()).hexdigest()


@pytest.mark.parametrize(
    "data",
    [b"{", b'{"receipts":{"broken":{}}}', b'{"receipts":{},"receipts":{}}', None],
)
def test_record_preserves_unreadable_store(repo: Path, monkeypatch, data) -> None:
    guard = _load_guard()
    path = guard._receipt_path(repo / ".git")
    if data is None:
        guard._record_receipt(repo, "HEAD^", "other worktree")
        data = path.read_bytes()
        monkeypatch.setattr(Path, "read_text", mock.Mock(side_effect=PermissionError))
    else:
        path.write_bytes(data)
    with pytest.raises(RuntimeError, match="receipt store"):
        guard._record_receipt(repo, "HEAD", "new")
    assert path.read_bytes() == data


def test_unavailable_receipt_lock(tmp_path: Path) -> None:
    guard = _load_guard()
    (tmp_path / f".{guard.RECEIPT_FILENAME}.lock").mkdir()
    with pytest.raises(RuntimeError, match="receipt store"):
        guard._load_receipts(tmp_path)


def test_stage1_schema_copy_in_hook_matches_the_schema_file() -> None:
    guard = _load_guard()
    assert json.loads(SCHEMA_PATH.read_text(encoding="utf-8")) == guard.STAGE1_SCHEMA


def _schema_cases() -> list[Any]:
    head = "a" * 40
    good = _block(
        head,
        [
            _finding("F1", "high", "fixed", file="f.txt", sha="abcdef1"),
            _finding("F2", "low", "open"),
        ],
        [_finding("F3", "nit", "deferred")],
    )
    cases: list[Any] = [good, [], "x", None, {}]
    for patch in (
        {"research": []},
        {"research": [{"route": "local", "result": "used"}]},
        {"research": [{"route": "local", "result": "used", "query": 5}]},
        {"research": [{"route": "Local", "result": "used"}]},
        {"research": [{"route": "local", "result": "maybe"}]},
        {"research": [{"route": "local"}]},
        {"research": [{"result": "used"}]},
        {"research": [{"route": "local", "result": "used", "x": 1}]},
        {"research": [{"route": "x" * 41, "result": "used"}]},
        {"research": ["local"]},
        {"research": {}},
    ):
        cases.append({**good, **patch})
    cases += [
        {**good, "schema": "other"},
        {**good, "head": "A" * 40},
        {**good, "head": "abc"},
        {**good, "extra": 1},
        {**good, "reviewer": ""},
        {**good, "rounds": []},
        {**good, "rounds": [{"round": 0, "findings": []}]},
        {**good, "rounds": [{"round": True, "findings": []}]},
        {**good, "rounds": [{"round": 1}]},
        {**good, "rounds": [{"round": 1, "findings": [], "x": 1}]},
        {**good, "rounds": [{"round": 1, "findings": [1]}]},
    ]
    for key in good:
        cases.append({k: v for k, v in good.items() if k != key})
    base = _finding("F1", "medium", "fixed", file="f.txt", sha="abcdef1")
    for patch in (
        {"id": "x1"},
        {"id": "F"},
        {"severity": "important"},
        {"severity": "High"},
        {"disposition": "done"},
        {"title": ""},
        {"sha": "xyz"},
        {"sha": "abc"},
        {"reason": "why"},
        {"disposition": "rejected"},
        {"disposition": "rejected", "reason": "ok"},
        {"disposition": "rejected", "reason": ""},
        {"disposition": "deferred", "reason": "later"},
        {"disposition": "open"},
        {"disposition": "open", "sha": "abcdef1"},
        {"title": 5},
        {"unknown": 1},
        {"file": None},
        {"file": None, "file_reason": "design"},
        {"file": None, "files": ["a.py"]},
        {"files": ["a.py"]},
        {"file": None, "file_reason": "d", "severity": "low"},
        {"file": None, "file_reason": "d", "severity": "nit"},
        {"file": "f.txt", "files": ["a.py"]},
        {"file": ""},
        {"file": 5},
        {"file_reason": ""},
        {"lines": [1, 2]},
        {"lines": [1]},
        {"lines": [0, 2]},
        {"lines": [1, 2, 3]},
        {"lines": ["a", "b"]},
        {"lines": [True, 2]},
        {"sha": ["abcdef1", "abcdef2"]},
        {"sha": []},
        {"sha": ["xyz"]},
        {"sha": [5]},
        {"sha": ["abcdef1"] * 11},
        {"disposition": "open", "sha": None},
        {"disposition": "open", "file": "f.txt", "lines": [1, 2]},
        {"disposition": "rejected", "reason": "r", "file": None},
        {"disposition": "deferred", "reason": "r", "lines": [3, 4]},
    ):
        cases.append(_block(head, [{**base, **patch}]))
    for key in base:
        cases.append(_block(head, [{k: v for k, v in base.items() if k != key}]))
    return cases


def test_stage1_validator_agrees_with_the_jsonschema_library() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    guard = _load_guard()
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    verdicts = set()
    for case in _schema_cases():
        mine = not guard._schema_errors(
            case, guard.STAGE1_SCHEMA, "$", guard.STAGE1_SCHEMA
        )
        theirs = validator.is_valid(case)
        assert mine == theirs, json.dumps(case)
        verdicts.add(mine)
    assert verdicts == {True, False}


def test_stage1_valid_block_is_accepted_and_open_count_is_computed(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    fix = _git(repo, "rev-parse", "HEAD~1")
    data = _block(
        head,
        [_finding("F1", "high", "open"), _finding("F2", "medium", "rejected")],
        [
            _finding("F1", "high", "fixed", file="f.txt", sha=fix[:9]),
            _finding("F3", "nit", "deferred"),
        ],
    )
    info = _record(guard, repo, _report(data))
    assert (info["rounds"], info["findings"], info["open"]) == (2, 4, 0)
    assert info["plan_id"] == "p"


@pytest.mark.parametrize(
    "prose",
    [
        "Open CRITICAL/HIGH/MEDIUM: 0",
        "- [low] everything fixed -- fixed abc1234\nOpen: 0 (no high findings)",
        "## Round 9\n- nothing open, trust me",
    ],
)
def test_stage1_prose_never_decides_the_open_count(repo: Path, prose: str) -> None:
    guard = _load_guard()
    data = _block(_head(repo), [_finding("F1", "high", "open")])
    with pytest.raises(
        RuntimeError, match=r"1 open critical/high/medium.*F1 \[high\] is open"
    ):
        _record(guard, repo, _report(data, prose))


@pytest.mark.parametrize(
    ("finding", "needle"),
    [
        (
            _finding("F1", "critical", "open"),
            r"\$\.rounds\[0\]\.findings\[0\] F1 \[critical\] is open",
        ),
        (_finding("F1", "medium", "deferred"), r"F1 \[medium\] is deferred"),
        (_finding("F1", "high", "deferred"), r"deferred does not close"),
    ],
)
def test_stage1_important_findings_must_be_fixed_or_rejected(
    repo: Path, finding: dict[str, Any], needle: str
) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=needle):
        _record(guard, repo, _report(_block(_head(repo), [finding])))


def test_stage1_low_and_nit_may_stay_open_or_deferred(repo: Path) -> None:
    guard = _load_guard()
    data = _block(
        _head(repo), [_finding("F1", "low", "open"), _finding("F2", "nit", "deferred")]
    )
    assert _record(guard, repo, _report(data))["open"] == 0


def test_stage1_latest_round_decides_and_ids_are_stable(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    fix = _git(repo, "rev-parse", "HEAD~1")
    reopened = _block(
        head,
        [_finding("F1", "high", "fixed", file="f.txt", sha=fix)],
        [_finding("F1", "high", "open")],
    )
    with pytest.raises(
        RuntimeError, match=r"rounds\[1\]\.findings\[0\] F1 \[high\] is open"
    ):
        _record(guard, repo, _report(reopened))
    regraded = _block(
        head, [_finding("F1", "high", "open")], [_finding("F1", "low", "open")]
    )
    with pytest.raises(RuntimeError, match=r"findings\[0\]\.severity: F1 was high"):
        _record(guard, repo, _report(regraded))


def test_stage1_structure_violations_name_the_json_path(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    twice = _block(head, [_finding("F1", "low", "open"), _finding("F1", "low", "open")])
    with pytest.raises(RuntimeError, match=r"findings\[1\]\.id: F1 is listed twice"):
        _record(guard, repo, _report(twice))
    order = _block(
        head,
        [],
        [],
    )
    order["rounds"][1]["round"] = 1
    with pytest.raises(
        RuntimeError, match=r"\$\.rounds\[1\]\.round: 1 must be greater"
    ):
        _record(guard, repo, _report(order))
    bad = _block(head, [_finding("F1", "high", "fixed", file="f.txt")])
    with pytest.raises(
        RuntimeError, match=r"\$\.rounds\[0\]\.findings\[0\]\.sha: required"
    ):
        _record(guard, repo, _report(bad))
    extra = _block(head, [_finding("F1", "low", "open", sha="abcdef1")])
    with pytest.raises(RuntimeError, match=r"findings\[0\]\.sha: unknown property"):
        _record(guard, repo, _report(extra))
    worse = _block(head, [_finding("F1", "urgent", "open")])
    with pytest.raises(
        RuntimeError, match=r"findings\[0\]\.severity: must be one of critical"
    ):
        _record(guard, repo, _report(worse))


def test_stage1_head_must_be_the_recorded_head(repo: Path) -> None:
    guard = _load_guard()
    other = _git(repo, "rev-parse", "HEAD~1")
    with pytest.raises(
        RuntimeError, match=r"\$\.head is " + other + " but the commit being recorded"
    ):
        _record(guard, repo, _report(_block(other, [])))


def test_stage1_fixed_sha_must_be_an_ancestor_of_the_head(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    fake = _block(head, [_finding("F1", "high", "fixed", file="f.txt", sha="deadbee")])
    with pytest.raises(
        RuntimeError, match=r"findings\[0\]\.sha: deadbee is not a commit"
    ):
        _record(guard, repo, _report(fake))
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-")
    offside = _block(head, [_finding("F1", "high", "fixed", file="f.txt", sha=side)])
    with pytest.raises(RuntimeError, match=r"is not a commit that is an ancestor"):
        _record(guard, repo, _report(offside))
    low = _block(head, [_finding("F1", "low", "fixed", file="f.txt", sha="deadbee")])
    with pytest.raises(RuntimeError, match=r"deadbee"):
        _record(guard, repo, _report(low))


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ("{not json", r"\$: the stage1-findings block is not valid JSON"),
        ("", r"not valid JSON"),
        ("[]", r"\$: must be object"),
        ('{"schema": NaN}', r"NaN is not valid JSON"),
        ("[" * 100000, r"not valid JSON"),
    ],
)
def test_stage1_malformed_json_is_refused(repo: Path, body: str, needle: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=needle):
        _record(guard, repo, _report(body))


def test_stage1_duplicate_json_keys_are_refused(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    body = json.dumps(_block(head, [_finding("F1", "high", "open")])).replace(
        '"disposition": "open"', '"disposition": "open", "disposition": "fixed"'
    )
    with pytest.raises(RuntimeError, match=r"duplicate key\(s\) disposition"):
        _record(guard, repo, _report(body))


def test_stage1_exactly_one_block_is_required(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    one = _report(_block(head, []))
    with pytest.raises(RuntimeError, match=r"has 2 ```json stage1-findings blocks"):
        _record(guard, repo, one + "\n" + one)
    hidden = _report(_block(head, [])) + "\n~~~json stage1-findings\n{}\n~~~\n"
    with pytest.raises(RuntimeError, match=r"has 2 ```json stage1-findings blocks"):
        _record(guard, repo, hidden)
    with pytest.raises(RuntimeError, match=r"must be exactly"):
        _record(guard, repo, one.replace("json stage1-findings", "stage1-findings"))
    with pytest.raises(RuntimeError, match=r"never closed"):
        _record(guard, repo, one.rsplit(FENCE, 1)[0])


def test_stage1_other_json_fences_and_mentions_are_not_blocks(repo: Path) -> None:
    guard = _load_guard()
    text = (
        "The stage1-findings block is below.\n"
        f'{FENCE}json\n{{"example": true}}\n{FENCE}\n'
        + _report(_block(_head(repo), []))
    )
    assert _record(guard, repo, text)["findings"] == 0


def test_stage1_legacy_report_is_refused_with_the_migration_command(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    legacy = f"Reviewer: x\nHead: {head}\n## Round 1\n- [low] ok\nOpen CRITICAL/HIGH/MEDIUM: 0\n"
    with pytest.raises(RuntimeError) as err:
        _record(guard, repo, legacy)
    text = str(err.value)
    assert "no longer parsed or accepted" in text
    assert (
        "python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py "
        f"--print-template --head {head} --review-report .planning/p/reviews/stage1.json.md"
    ) in text
    assert "/Users/" not in text


def _cli(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["PLAN_ID"] = "p"
    return subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK_PATH), "--repo", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )


def test_stage1_the_migration_command_writes_a_report_that_records(repo: Path) -> None:
    head = _head(repo)
    legacy = repo / ".planning" / "p" / "reviews" / "stage1.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        f"Reviewer: x\nHead: {head}\n## Round 1\nNo findings.\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
        encoding="utf-8",
    )
    refused = _cli(
        repo,
        "--record",
        "--review-report",
        str(legacy.relative_to(repo)),
        "--summary",
        "s",
    )
    assert refused.returncode == 1
    printed = re.search(
        r"--print-template --head (\S+) --review-report (\S+?)`", refused.stderr
    )
    assert printed is not None
    wrote = _cli(
        repo,
        "--print-template",
        "--head",
        printed.group(1),
        "--review-report",
        printed.group(2),
    )
    assert wrote.returncode == 0, wrote.stderr
    again = _cli(
        repo, "--print-template", "--head", head, "--review-report", printed.group(2)
    )
    assert again.returncode == 1 and "already exists" in again.stderr
    todo = _cli(repo, "--record", "--review-report", printed.group(2), "--summary", "s")
    assert todo.returncode == 1 and "TODO placeholder" in todo.stderr
    report = repo / printed.group(2)
    text = report.read_text(encoding="utf-8")
    start = text.index(FENCE + "json stage1-findings\n") + len(
        FENCE + "json stage1-findings\n"
    )
    end = text.index("\n" + FENCE, start)
    data = json.loads(text[start:end])
    data["research"] = _research()
    data["verification_altitude"] = dict(ALTITUDE_)
    data["reuse"] = dict(REUSE)
    report.write_text(text[:start] + json.dumps(data) + text[end:], encoding="utf-8")
    recorded = _cli(
        repo, "--record", "--review-report", printed.group(2), "--summary", "s"
    )
    assert recorded.returncode == 0, recorded.stderr
    assert json.loads(recorded.stdout)["commit_sha"] == head


def test_stage1_print_template_to_stdout_is_a_valid_block(repo: Path) -> None:
    head = _head(repo)
    out = _cli(repo, "--print-template")
    assert out.returncode == 0, out.stderr
    guard = _load_guard()
    block = guard._extract_findings_block("t.md", out.stdout, head, "x")
    # the skeleton lists every route with a TODO placeholder, which the guard refuses until it is filled in
    with pytest.raises(
        RuntimeError,
        match=r"research\[0\] \(route local\): query, result still the TODO",
    ):
        guard._check_findings_block("t.md", block, head)
    data = json.loads(block)
    assert [e["route"] for e in data["research"]] == list(guard.STAGE1_RESEARCH_ROUTES)
    assert all(e["result"] == "TODO" for e in data["research"])
    data["research"] = _research()
    assert data["verification_altitude"] == {"result": "TODO", "note": "TODO"}
    data["verification_altitude"] = dict(ALTITUDE_)
    assert data["reuse"] == {"result": "TODO"}
    data["reuse"] = dict(REUSE)
    assert guard._check_findings_block("t.md", json.dumps(data), head)["open"] == 0
    assert _cli(repo, "--print-template", "--head", "abc").returncode == 1


def test_stage1_research_is_required_with_a_migration_message(repo: Path) -> None:
    guard = _load_guard()
    data = _block(_head(repo), [])
    del data["research"]
    with pytest.raises(RuntimeError, match=r"\$\.research: required.*--print-template"):
        _record(guard, repo, _report(data))


@pytest.mark.parametrize(
    ("altitude", "match"),
    [
        (
            {"result": "TODO", "note": "TODO"},
            r"verification_altitude: result, note still the TODO",
        ),
        (
            {"result": "unit-tests-banned", "note": "x"},
            r"verification_altitude\.result",
        ),
        ({"result": "checks-only", "note": ""}, r"verification_altitude\.note"),
    ],
)
def test_stage1_verification_altitude_is_required_and_checked(
    repo: Path, altitude: Any, match: str
) -> None:
    data = _block(_head(repo), [])
    data["verification_altitude"] = altitude
    with pytest.raises(RuntimeError, match=match):
        _record(_load_guard(), repo, _report(data))


def test_stage1_missing_verification_altitude_is_refused(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _block(_head(repo), [])
    del data["verification_altitude"]
    with pytest.raises(RuntimeError, match="verification_altitude: missing"):
        _record(_load_guard(), repo, _report(data))


@pytest.mark.parametrize(
    ("reuse", "match"),
    [
        ({"result": "TODO"}, r"\$\.reuse: result still the TODO"),
        ({"result": "none"}, r"\$\.reuse\.result"),
        (
            {"result": "new-code", "needed": "n", "shared": "s"},
            r"\$\.reuse\.tools: required",
        ),
        (None, r"\$\.reuse: missing"),
    ],
)
def test_stage1_reuse_is_required_and_checked(
    repo: Path, reuse: Any, match: str
) -> None:
    data = _block(_head(repo), [])
    data["reuse"] = reuse
    if reuse is None:
        del data["reuse"]
    with pytest.raises(RuntimeError, match=match):
        _record(_load_guard(), repo, _report(data))


@pytest.mark.parametrize(("age", "accepted"), [(-1, True), (0, False)])
def test_stage1_missing_reuse_only_warns_on_a_branch_from_before_the_item(
    repo: Path, capsys: pytest.CaptureFixture[str], age: int, accepted: bool
) -> None:
    guard = _load_guard()
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    for offset in (age, 3600):  # the newer commit must not decide
        when = f"{int(guard.STAGE1_REUSE_SINCE.timestamp()) + offset} +0000"
        _git(repo, "commit", "-q", "--allow-empty", "-m", "work", f"--date={when}")
    data = _block(_head(repo), [])
    del data["reuse"]
    if accepted:
        assert _record(guard, repo, _report(data))["open"] == 0
        assert "warning: " in capsys.readouterr().err
    else:
        with pytest.raises(RuntimeError, match=r"\$\.reuse: missing"):
            _record(guard, repo, _report(data))


def _research_fails(repo: Path, research: Any, match: str) -> None:
    data = _block(_head(repo), [])
    data["research"] = research
    with pytest.raises(RuntimeError, match=match):
        _record(_load_guard(), repo, _report(data))


@pytest.mark.parametrize(
    ("result", "note", "primary", "cli", "valid"),
    [
        ("failed", "Reddit HTTP 402", None, None, False),
        ("used", "Degraded: Reddit HTTP 403", None, None, False),
        ("used", "Degraded: GitHub rate limited", None, "used", False),
        ("failed", "Reddit HTTP 402", "not-applicable", None, False),
        ("failed", "Reddit HTTP 402", "not-applicable", "used", True),
        ("failed", "Reddit HTTP 402", "no-hit", None, True),
        ("used", "Degraded: Reddit HTTP 403", "used", None, True),
        ("failed", "Reddit HTTP 402", "failed", "failed", True),
        ("used", "Found relevant discussions", None, None, True),
    ],
)
def test_last30days_browser_fallback(
    repo: Path,
    result: str,
    note: str,
    primary: str | None,
    cli: str | None,
    valid: bool,
) -> None:
    entries = _research(
        last30days={"result": result, "query": "browser tools", "note": note}
    )
    for tool, outcome in (("browser-browse", primary), ("browser-agent-browser", cli)):
        if outcome:
            entries.append(
                {
                    "route": tool,
                    "query": "Browser tools in the owner profile",
                    "result": outcome,
                    "note": {
                        "failed": "Chrome connection prompt",
                        "not-applicable": "Load blocker: harness cannot load MCP",
                        "used": "Found related GitHub issues; see visit log",
                        "no-hit": "No relevant results in the visited sources",
                    }[outcome],
                }
            )
    if valid:
        data = _block(_head(repo), [])
        data["research"] = entries
        assert _record(_load_guard(), repo, _report(data))["open"] == 0
    else:
        _research_fails(repo, entries, "browser-")


@pytest.mark.parametrize(
    ("browse_result", "cli_first", "valid"),
    [
        ("used", False, True),
        ("used", True, False),
        ("not-applicable", False, True),
        ("not-applicable", True, False),
    ],
)
def test_degraded_research_browser_order(
    repo: Path, browse_result: str, cli_first: bool, valid: bool
) -> None:
    entries = _research(
        last30days={"result": "failed", "query": "browser tools", "note": "HTTP 402"}
    )
    browse = {
        "route": "browser-browse",
        "result": browse_result,
        "query": "browser tools",
        "note": "Load blocker: no MCP support"
        if browse_result == "not-applicable"
        else "Read issues",
    }
    cli = {
        "route": "browser-agent-browser",
        "result": "used",
        "query": "browser tools",
        "note": "Read PRs",
    }
    entries.extend([cli, browse] if cli_first else [browse, cli])
    if valid:
        data = _block(_head(repo), [])
        data["research"] = entries
        assert _record(_load_guard(), repo, _report(data))["open"] == 0
    else:
        _research_fails(repo, entries, "browser-browse first")


@pytest.mark.parametrize("note", ["", "Used the CLI instead", "Load blocker:  "])
def test_unattempted_browse_requires_its_own_load_blocker(
    repo: Path, note: str
) -> None:
    entries = _research(
        last30days={"result": "failed", "query": "topic", "note": "HTTP 402"}
    )
    entries.extend(
        [
            {"route": "browser-browse", "result": "not-applicable", "note": note},
            {
                "route": "browser-agent-browser",
                "query": "topic",
                "result": "used",
                "note": "Read PRs",
            },
        ]
    )
    _research_fails(repo, entries, "browser-browse.*Load blocker")


def test_stage1_research_gate_rules(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    assert _record(guard, repo, _report(_block(head, [])))["open"] == 0
    # every route must be listed; extra routes are fine; duplicates are not
    _research_fails(repo, _research()[:-1], r"missing route\(s\) github")
    extra = [*_research(), {"route": "web-search", "query": "q", "result": "no-hit"}]
    data = _block(head, [])
    data["research"] = extra
    assert _record(guard, repo, _report(data))["open"] == 0
    _research_fails(repo, [*_research(), _research()[0]], r"local is listed twice")
    # at least one used
    _research_fails(
        repo,
        _research(local={"result": "not-applicable", "note": "docs only"}),
        r"no canonical route has result `used`",
    )
    _research_fails(
        repo,
        _research(local={"result": "no-hit"}),
        r"no canonical route has result `used`",
    )
    # an invented extra route cannot supply the `used`
    _research_fails(
        repo,
        [
            *_research(local={"result": "not-applicable", "note": "docs only"}),
            {"route": "foo", "query": "x", "result": "used"},
        ],
        r"no canonical route has result `used`",
    )
    # failed and not-applicable need a note; used/no-hit/failed need a query
    _research_fails(
        repo,
        _research(exa={"result": "failed", "query": "q", "note": None}),
        r"note: required when result is failed",
    )
    _research_fails(
        repo,
        _research(exa={"note": "  "}),
        r"note: required when result is not-applicable",
    )
    _research_fails(
        repo, _research(local={"query": ""}), r"query: required when result is used"
    )
    _research_fails(
        repo,
        _research(exa={"result": "no-hit"}),
        r"query: required when result is no-hit",
    )
    ok = _research(
        exa={"result": "failed", "query": "q", "note": "401; fell back to ctx7"},
        github={"result": "no-hit", "query": "issues about x"},
    )
    data["research"] = ok
    assert _record(guard, repo, _report(data))["open"] == 0
    # TODO placeholders anywhere are refused, and unknown fields / results are schema errors
    _research_fails(
        repo, _research(exa={"note": "TODO"}), r"route exa\): note still the TODO"
    )
    _research_fails(
        repo, _research(exa={"result": "TODO"}), r"route exa\): result still the TODO"
    )
    _research_fails(
        repo, _research(exa={"result": "skipped"}), r"result: must be one of"
    )
    _research_fails(repo, _research(exa={"bogus": 1}), r"bogus: unknown property")
    _research_fails(repo, [], r"research: must have at least 1")
    _research_fails(repo, "none", r"research: must be array")


def test_stage1_validator_edge_cases_match_draft_2020_12(repo: Path) -> None:
    guard = _load_guard()
    head = _head(repo)
    # `$` must not accept a trailing newline (ECMA-262 semantics)
    nl = _block(head, [_finding("F1\n", "low", "open")])
    with pytest.raises(RuntimeError, match=r"findings\[0\]\.id: must match"):
        _record(guard, repo, _report(nl))
    # U+2028 in a title is legal JSON text and must not be split into lines
    fancy = _block(head, [_finding("F1", "low", "open", title="a b")])
    out = _record(guard, repo, _report(json.dumps(fancy, ensure_ascii=False)))
    assert out["open"] == 0
    # many distinct keys must not make the duplicate check quadratic
    many = "{" + ",".join(f'"k{i}":0' for i in range(60000)) + "}"
    start = time.monotonic()
    with pytest.raises(ValueError, match="duplicate"):
        json.loads(many[:-1] + ',"k1":0}', object_pairs_hook=guard._strict_json_object)
    json.loads(many, object_pairs_hook=guard._strict_json_object)
    assert time.monotonic() - start < 5


# --- fixed findings are bound to their fixing commit(s) by file (and optionally lines) ---


def _commit_file(repo: Path, name: str, text: str, msg: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg)
    return _head(repo)


def _fixed_report(repo: Path, **extra: Any) -> str:
    return _report(_block(_head(repo), [_finding("F1", "high", "fixed", **extra)]))


def _lines(count: int) -> str:
    return "".join(f"line {n}\n" for n in range(1, count + 1))


def test_stage1_fixed_sha_must_touch_the_findings_file(repo: Path) -> None:
    guard = _load_guard()
    other = _git(repo, "rev-parse", "HEAD")  # touches g.txt only
    fix = _git(repo, "rev-parse", "HEAD~1")  # adds f.txt
    assert _record(guard, repo, _fixed_report(repo, file="f.txt", sha=fix))["open"] == 0
    with pytest.raises(RuntimeError) as err:
        _record(guard, repo, _fixed_report(repo, file="f.txt", sha=other))
    text = str(err.value)
    assert "F1 [high]" in text and "f.txt" in text and other in text
    assert "does not touch f.txt" in text


def test_stage1_fix_spread_over_several_commits_needs_each_to_touch_the_file(
    repo: Path,
) -> None:
    guard = _load_guard()
    first = _commit_file(repo, "a.py", _lines(40), "add a")
    second = _commit_file(repo, "a.py", _lines(40) + "more\n", "extend a")
    ok = _fixed_report(repo, file="a.py", sha=[first, second])
    assert _record(guard, repo, ok)["open"] == 0
    stray = _git(repo, "rev-parse", "HEAD~3")
    with pytest.raises(RuntimeError, match=r"does not touch a\.py"):
        _record(guard, repo, _fixed_report(repo, file="a.py", sha=[first, stray]))
    with pytest.raises(RuntimeError, match=r"sha: must be string"):
        _record(guard, repo, _fixed_report(repo, file="a.py", sha=[]))


def test_stage1_renames_count_under_either_name_and_through_follow(repo: Path) -> None:
    guard = _load_guard()
    added = _commit_file(repo, "a.py", _lines(40), "add a")
    (repo / "pkg").mkdir()
    _git(repo, "mv", "a.py", "pkg/a.py")
    _git(repo, "commit", "-q", "-m", "rename")
    renamed = _head(repo)
    edited = _commit_file(repo, "pkg/a.py", _lines(40) + "x\n", "edit renamed")
    for name in ("a.py", "pkg/a.py"):
        assert (
            _record(guard, repo, _fixed_report(repo, file=name, sha=renamed))["open"]
            == 0
        )
    # pre-rename commit, finding names the path at the reviewed head (git log --follow)
    both = _fixed_report(repo, file="pkg/a.py", sha=[added, edited])
    assert _record(guard, repo, both)["open"] == 0


def test_stage1_lines_are_checked_against_the_fix_pre_image(repo: Path) -> None:
    guard = _load_guard()
    _commit_file(repo, "a.py", _lines(100), "add a")
    fix = _commit_file(repo, "a.py", _lines(100).replace("line 50\n", "fifty\n"), "fix")
    _commit_file(
        repo,
        "a.py",
        "new first line\n" + _lines(100).replace("line 50\n", "fifty\n"),
        "shift",
    )
    ok = _fixed_report(repo, file="a.py", lines=[49, 51], sha=fix)
    assert _record(guard, repo, ok)["open"] == 0
    drift = _fixed_report(repo, file="a.py", lines=[60, 62], sha=fix)  # within slack
    assert _record(guard, repo, drift)["open"] == 0
    with pytest.raises(RuntimeError, match=r"within 20 lines of 90-95"):
        _record(guard, repo, _fixed_report(repo, file="a.py", lines=[90, 95], sha=fix))
    with pytest.raises(RuntimeError, match=r"start <= end"):
        _record(guard, repo, _fixed_report(repo, file="a.py", lines=[9, 5], sha=fix))
    with pytest.raises(RuntimeError, match=r"lines: must have at most 2"):
        _record(guard, repo, _fixed_report(repo, file="a.py", lines=[1, 2, 3], sha=fix))


def _low_report(repo: Path, **extra: Any) -> str:
    return _report(_block(_head(repo), [_finding("F1", "low", "fixed", **extra)]))


def test_stage1_null_file_is_only_for_low_and_nit_and_needs_a_reason(
    repo: Path,
) -> None:
    guard = _load_guard()
    fix = _git(repo, "rev-parse", "HEAD~1")
    ok = _low_report(repo, file=None, file_reason="design note", sha=fix)
    assert _record(guard, repo, ok)["open"] == 0
    with pytest.raises(
        RuntimeError, match=r"file_reason: required when \"file\" is null"
    ):
        _record(guard, repo, _low_report(repo, file=None, sha=fix))
    for severity in ("critical", "high", "medium"):
        finding = _finding("F1", severity, "fixed", file=None, file_reason="x", sha=fix)
        with pytest.raises(RuntimeError) as err:
            _record(guard, repo, _report(_block(_head(repo), [finding])))
        text = str(err.value)
        assert "may not use" in text and '"files"' in text
        assert "--print-template --head" in text
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty")
    with pytest.raises(RuntimeError, match=r"changes no file"):
        _record(
            guard,
            repo,
            _low_report(repo, file=None, file_reason="x", sha=_head(repo)),
        )
    with pytest.raises(RuntimeError, match=r"needs a file and start <= end"):
        _record(
            guard,
            repo,
            _low_report(repo, file=None, file_reason="x", lines=[1, 2], sha=fix),
        )


def test_stage1_null_file_stays_allowed_for_rejected_deferred_open(
    repo: Path,
) -> None:
    guard = _load_guard()
    findings = [
        _finding("F1", "high", "rejected", file=None),
        _finding("F2", "medium", "rejected"),
        _finding("F3", "low", "open", file=None),
        _finding("F4", "nit", "deferred", file=None),
    ]
    assert _record(guard, repo, _report(_block(_head(repo), findings)))["open"] == 0


def test_stage1_files_list_for_a_cross_cutting_fix(repo: Path) -> None:
    guard = _load_guard()
    fix = _git(repo, "rev-parse", "HEAD~1")  # adds f.txt
    other = _git(repo, "rev-parse", "HEAD")  # touches g.txt only
    both = _commit_file(repo, "h.txt", "h\n", "add h")
    good = _finding("F1", "high", "fixed", files=["f.txt", "h.txt"], sha=[fix, both])
    assert _record(guard, repo, _report(_block(_head(repo), [good])))["open"] == 0

    def bad(msg: str, **extra: Any) -> None:
        finding = _finding("F1", "high", "fixed", **extra)
        with pytest.raises(RuntimeError, match=msg):
            _record(guard, repo, _report(_block(_head(repo), [finding])))

    bad("no cited commit touches h.txt", files=["f.txt", "h.txt"], sha=fix)
    bad("does not touch any of the listed files", files=["f.txt"], sha=[fix, other])
    bad("matches more than one alternative", files=["f.txt"], file="f.txt", sha=fix)
    bad("not allowed with `files`", files=["f.txt"], lines=[1, 2], sha=fix)
    bad("lists a path twice", files=["f.txt", "f.txt"], sha=fix)
    bad(r"files\[1\]", files=["f.txt", "../x"], sha=fix)
    bad("must have at least 1 item", files=[], sha=fix)


@pytest.mark.parametrize("path", ["/etc/passwd", "../x", "a//b", "a/./b", "a\\b", ""])
def test_stage1_file_must_be_a_safe_repo_relative_path(repo: Path, path: str) -> None:
    guard = _load_guard()
    fix = _git(repo, "rev-parse", "HEAD~1")
    with pytest.raises(RuntimeError, match=r"file: .*(repo-relative|at least 1)"):
        _record(guard, repo, _fixed_report(repo, file=path, sha=fix))


def test_stage1_merge_commits_cannot_be_cited_as_the_fix(repo: Path) -> None:
    guard = _load_guard()
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    _commit_file(repo, "s.txt", "s", "side")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    merge = _head(repo)
    with pytest.raises(RuntimeError, match=r"is a merge commit"):
        _record(guard, repo, _fixed_report(repo, file="s.txt", sha=merge))


def test_stage1_report_without_file_is_refused_with_the_migration_pointer(
    repo: Path,
) -> None:
    guard = _load_guard()
    fix = _git(repo, "rev-parse", "HEAD~1")
    with pytest.raises(RuntimeError) as err:
        _record(guard, repo, _fixed_report(repo, sha=fix))
    text = str(err.value)
    assert "findings[0].file: required" in text
    assert (
        "--print-template --head" in text and "earlier stage1-findings format" in text
    )


def test_stage1_template_documents_the_location_fields(repo: Path) -> None:
    out = _cli(repo, "--print-template").stdout
    for needle in ('"file"', '"lines"', '"file_reason"', "commit or [commits]"):
        assert needle in out


def test_stage1_lines_are_not_satisfied_by_the_file_creating_commit(repo: Path) -> None:
    guard = _load_guard()
    added = _commit_file(repo, "a.py", _lines(40), "add a")
    with pytest.raises(RuntimeError, match=r"within 20 lines of 500-510"):
        _record(
            guard, repo, _fixed_report(repo, file="a.py", lines=[500, 510], sha=added)
        )
    with pytest.raises(RuntimeError, match=r"within 20 lines of 1-5"):
        _record(guard, repo, _fixed_report(repo, file="a.py", lines=[1, 5], sha=added))
    assert (
        _record(guard, repo, _fixed_report(repo, file="a.py", sha=added))["open"] == 0
    )


def test_stage1_fix_must_be_on_the_branch_when_origin_main_is_known(repo: Path) -> None:
    guard = _load_guard()
    old = _git(repo, "rev-parse", "HEAD~1")  # adds f.txt
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_file(repo, "f.txt", "changed", "branch work")
    branch_fix = _head(repo)
    assert (
        _record(guard, repo, _fixed_report(repo, file="f.txt", sha=branch_fix))["open"]
        == 0
    )
    with pytest.raises(RuntimeError, match=r"is not on this branch"):
        _record(guard, repo, _fixed_report(repo, file="f.txt", sha=old))


def _stage2_repo(repo: Path) -> Path:
    """Commit scripts for the Stage 2 classifier, then give HEAD a (report-less) Stage 1 receipt."""
    (repo / "always0.sh").write_text(
        "#!/bin/bash\nrc=0\nfalse || rc=$?\necho done\nexit 0\n"
    )
    (repo / "good.sh").write_text(
        "#!/bin/bash\nset -euo pipefail\ntest -f f.txt\necho ok\n"
    )
    (repo / "viaexit.sh").write_text(
        "#!/bin/bash\ntest -f f.txt || exit 1\necho ok\nexit 0\n"
    )
    _git(repo, "add", "always0.sh", "good.sh", "viaexit.sh")
    _git(repo, "commit", "-q", "-m", "scripts")
    _load_guard()._record_receipt(repo, "HEAD", "stage2 fixture")
    return repo


def _stage2(repo: Path, *runs: str, red: str = "") -> tuple[bool, str]:
    guard = _load_guard()
    try:
        guard._verify_receipt(
            repo,
            "HEAD",
            runs=list(runs),
            evidence="",
            proof="observed result text",
            red_run=red,
        )
    except RuntimeError as exc:
        return False, str(exc)
    return True, ""


@pytest.mark.parametrize("when", ["before", "during"])
def test_stage2_requires_checked_out_commit(prepush_repo: Path, when: str) -> None:
    guard = _load_guard()
    repo = prepush_repo  # Clears inherited Git variables before the test commit.
    ref, cmd = "HEAD^", "test -f app.py"
    if when == "during":
        ref = "HEAD"
        cmd = "git -c user.name=t -c user.email=a@b.c commit --allow-empty -m moved && test -f app.py"
    sha = guard._record_receipt(repo, ref, "review")["commit_sha"]
    with pytest.raises(RuntimeError, match="HEAD"):
        guard._verify_receipt(
            repo, ref, runs=[cmd], evidence="", proof="observed result text"
        )
    assert "verification" not in guard._load_receipts(repo / ".git")[sha]


@pytest.mark.parametrize(
    "command",
    [
        "bash always0.sh",
        "true",
        "make check || true",
        "test -f absent || echo false",
        "test -f absent || echo false && echo done",
        "test -f absent || true || false",
        "test -f absent || echo exit 1",
        'test -f absent || exit "0"',
        "test -f absent || exit 256",
        "pytest -q; exit 0",
        "pytest -q | tail -3",
        "set +e; pytest -q",
        "pytest || echo fail",
        "pytest || /bin/true",
        "pytest | awk 1",
        "pytest -q\ntrue",
        "pytest -q; echo done",
        "pytest &",
    ],
)
def test_stage2_refuses_commands_that_cannot_fail(repo: Path, command: str) -> None:
    ok, why = _stage2(_stage2_repo(repo), command)
    assert not ok and "cannot detect failure" in why


@pytest.mark.parametrize(
    "command",
    [
        "bash good.sh",
        "bash viaexit.sh",
        "test -f f.txt",
        "test -f f.txt || \\\n  false",
        'test -f f.txt || exit "$?"',
        "test -f f.txt || (exit 1)",
        "test -f absent || test -f f.txt || exit 1",
        "grep -q . f.txt",
        "set -o pipefail; test -f f.txt | tail -1",
    ],
)
def test_stage2_accepts_failure_capable_commands(repo: Path, command: str) -> None:
    ok, why = _stage2(_stage2_repo(repo), command)
    assert ok, why


def test_stage2_opaque_command_needs_a_red_run_that_fails(repo: Path) -> None:
    repo = _stage2_repo(repo)
    opaque = "python3 -c 'import sys; sys.exit(0)'"
    ok, why = _stage2(repo, opaque)
    assert not ok and "--red-run" in why
    ok, why = _stage2(repo, opaque, red="false")
    assert not ok and "same program" in why
    ok, why = _stage2(repo, opaque, red="python3 -c 'pass'")
    assert not ok and "--red-run exited 0" in why
    ok, why = _stage2(repo, opaque, red=opaque)
    assert not ok and "must differ" in why
    ok, why = _stage2(repo, opaque, red="python3 -c 'import sys; sys.exit(3)'")
    assert ok, why
    guard = _load_guard()
    receipts = guard._load_receipts(guard._resolve_repo_dirs(repo)[1])
    assert receipts[_head(repo)]["verification"]["red_run"]["exit_code"] == 3


@pytest.mark.parametrize(
    "command",
    [
        "echo start; pytest -q",
        "echo start && hk check --all",
        "pytest -q && echo ok",
        "pytest -q || exit 1",
        "pytest -q || exit 1 && echo done",
        "(cd sub && pytest -q || exit 1)",
    ],
)
def test_stage2_classifies_real_checks_after_an_echo_as_verifiers(
    repo: Path, command: str
) -> None:
    kind, why = _load_guard()._stage2_command_class(repo, command)
    assert kind == "verifier", why


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("grep -rE 'foo|bar' src", "verifier"),
        ("pytest -k 'a||b'", "verifier"),
        ("pytest # || true", "verifier"),
        ("pytest || exit", "verifier"),
        ('pytest || echo "exit 1"', "reject"),
        ("pytest || echo ok # false", "reject"),
        ('pytest; echo "a;b"', "reject"),
        ('pytest \\"; true', "reject"),
        ('pytest || exit "$?"', "verifier"),
    ],
)
def test_stage2_ignores_quoted_operators_and_comments(
    repo: Path, command: str, kind: str
) -> None:
    got, why = _load_guard()._stage2_command_class(repo, command)
    assert got == kind, why


# --- The push hook reads, but never rewrites, the independent pre-push review. ---

_BRANCH = "wt/demo"
_REF = f"refs/heads/{_BRANCH}"
_P1 = {"priority": "P1", "file": "app.py", "line": 2, "title": "Handle empty inputs"}


@pytest.mark.parametrize("space", ["\u00a0", "\u2028"])
def test_push_unicode_ref_needs_review(prepush_repo: Path, space: str) -> None:
    ref = f"{_REF}{space}x"
    line = f"{ref} {_head(prepush_repo)} {ref} {'0' * 40}\n"
    rc, messages = _load_guard()._check_push(prepush_repo, line)
    assert rc == 1 and "no Stage 1" in messages[0]


def test_push_needs_repository_and_valid_input(repo: Path) -> None:
    guard = _load_guard()
    line = f"{_REF} {_head(repo)} {_REF} {'0' * 40}\n"
    assert guard._check_push(repo / "absent", line)[0] == 1
    assert guard._check_push(repo, "malformed\n")[0] == 1
    assert guard._check_push(repo, line.replace(_head(repo), "invalid"))[0] == 1
    assert guard._check_push(repo, "") == (0, [])


def _prepush_path(repo: Path) -> Path:
    directory = repo / ".git" / "prepush-review"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{hashlib.sha256(_BRANCH.encode()).hexdigest()[:12]}.json"


def _review(tree: str, base: str, **fields: Any) -> dict[str, Any]:
    return {
        "key": f"{tree}:{base}",
        "tree": tree,
        "base": base,
        "status": "reviewed",
        "findings": [],
        **fields,
    }


def _save_rounds(repo: Path, *rounds: dict[str, Any]) -> None:
    _prepush_path(repo).write_text(
        json.dumps(dict(branch=_BRANCH, rounds_unknown=False, rounds=rounds))
    )


@pytest.mark.parametrize("priority", ["P0", "P1"])
@pytest.mark.parametrize(
    "state",
    [
        {"partial": False},
        {"partial": True},
        {"status": "not_reviewed", "reason": "incomplete review"},
        {"status": "not_reviewed", "reason": "quota exhausted"},
        {"status": "unknown"},
        {"status": "cap-reached", "reason": "round cap"},
        {"status": "blocked-at-cap", "reason": "retained blocker"},
    ],
)
def test_prepush_findings_override_status(tmp_path: Path, priority, state):
    guard = _load_guard()
    tree, base = "a" * 40, "b" * 40
    entry = _review(tree, base, findings=[dict(_P1, priority=priority)], **state)
    _save_rounds(tmp_path, entry)
    assert (
        "not clean" in guard._prepush_review_problems(tmp_path / ".git", _REF, tree)[0]
    )


def test_prepush_only_the_pushed_tree_matters(tmp_path: Path):
    guard = _load_guard()
    tree, base = "a" * 40, "b" * 40
    clean = _review(tree, base)
    skipped = _review(tree, base, status="not_reviewed", reason="quota exhausted")
    old = _review("c" * 40, base, findings=[_P1])
    for current in (
        clean,
        skipped,
        _review(tree, base, findings=[dict(_P1, priority="P2")]),
    ):
        _save_rounds(tmp_path, old, current)
        assert not guard._prepush_review_problems(tmp_path / ".git", _REF, tree)
    # A clean result on a different base cannot hide this same tree's retained P1.
    _save_rounds(tmp_path, _review(tree, "d" * 40, findings=[_P1]), old, clean)
    assert (
        "open P0/P1" in guard._prepush_review_problems(tmp_path / ".git", _REF, tree)[0]
    )


def test_prepush_damaged_receipt_is_not_advisory(tmp_path: Path):
    guard = _load_guard()
    tree, base = "a" * 40, "b" * 40
    clean = _review(tree, base)
    path = _prepush_path(tmp_path)

    def refused():
        problems = guard._prepush_review_problems(tmp_path / ".git", _REF, tree)
        assert "invalid receipt" in problems[0]

    path.mkdir()  # read error, even for a privileged test runner
    refused()
    path.rmdir()
    _save_rounds(tmp_path, clean)
    original = path.read_bytes()
    for bad in (
        b"{",
        b"\xff",
        b"[]",
        original.replace(b'"wt/demo"', b'"wrong/branch"'),
        original.replace(b'"rounds_unknown": false', b'"rounds_unknown": true'),
        original.replace(
            b'"findings": []', b'"findings": [{"priority":"P1"}], "findings": []'
        ),
        original.replace(b'"rounds": [', b'"rounds": [null,'),
        original.replace(b'"findings": []', b'"findings": NaN'),
    ):
        path.write_bytes(bad)
        refused()
    for fields in (
        {"key": tree + ":invalid"},
        {"findings": None},
        {"findings": {}},
        {"findings": [None]},
        {"findings": [{}]},
        {"findings": [{"priority": 1}]},
        {"findings": [dict(_P1, priority="P4")]},
        {"findings": [dict(_P1, line=-1)]},
        {"findings": [dict(_P1, line=True)]},
        {"findings": [dict(_P1, file=3)]},
        {"findings": [dict(_P1, title=" ")]},
        {"partial": "false"},
        {"status": "not_reviewed", "reason": None},
        {"status": "unknown"},
        {"status": "blocked-at-cap", "reason": "cap"},
        {"tree": "e" * 40},
    ):
        _save_rounds(tmp_path, {**clean, **fields})
        refused()
    _save_rounds(tmp_path, _review("c" * 40, base, findings=None), clean)
    refused()


@pytest.fixture
def prepush_repo(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(os.environ):
        if key.startswith("XDG_") or key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
        ):
            monkeypatch.delenv(key)
    fake = repo / ".git" / "fake"
    fake.mkdir()
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake / "claude"))
    monkeypatch.setenv("DOTFILES_PR_SHIP", "1")
    monkeypatch.setenv("DOTFILES_PREPUSH_REVIEW", "1")
    monkeypatch.setenv("DOTFILES_PR_BASE", "main")
    monkeypatch.delenv("DOTFILES_OWNER_PUSH", raising=False)
    monkeypatch.setenv("PATH", str(fake) + os.pathsep + os.environ["PATH"])
    gh = fake / "gh"
    gh.write_text(
        '#!/bin/sh\ncd "$(dirname "$0")" || exit 1\n'
        'printf "%s\\n" "$@" >> called\n'
        'case "$2" in graphql) cat response ;; */compare/*) cat compare ;; *) exit 2 ;; esac || exit 1\n'
        "test ! -e offline\n"
    )
    gh.chmod(0o755)
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    _commit_file(repo, "app.py", "T", "review T")
    return repo


def _verified_push(repo: Path):
    guard = _load_guard()
    sha = _head(repo)
    report = _record(guard, repo, _report(_block(sha, [])))
    guard._record_receipt(repo, sha, "independent", report["path"])
    assert _stage2(repo, "test -f app.py")[0]
    return guard, f"{_REF} {sha} {_REF} {'0' * 40}\n"


def test_prepush_reused_review_keeps_findings_on_the_merged_head(prepush_repo: Path):
    repo = prepush_repo
    base = _git(repo, "rev-parse", "origin/main")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _git(repo, "branch", _BRANCH)
    _git(repo, "switch", "-q", "--detach", base)
    main = _commit_file(repo, "other.txt", "unrelated", "advance main")
    _git(repo, "update-ref", "refs/remotes/origin/main", main)
    _git(repo, "switch", "-q", _BRANCH)
    _git(repo, "merge", "-q", "-m", "merge main", "origin/main")
    merged = _git(repo, "rev-parse", "HEAD^{tree}")
    assert merged != tree
    guard, line = _verified_push(repo)
    clean = _review(tree, base)
    _save_rounds(repo, clean)
    assert guard._check_push(repo, line)[0] == 0
    assert not (repo / ".git" / "fake" / "called").exists()

    # The reused review is on the original tree. Any disposition must name
    # the incoming merge commit, even when the PR diff is unchanged.
    blocked = dict(clean, findings=[_P1])
    earlier = _git(repo, "rev-parse", f"{base}~1")
    for rows in (
        [blocked],
        [blocked, _review(merged, main, status="not_reviewed", reason="quota")],
        [_review(tree, earlier, findings=[_P1]), clean],
    ):
        _save_rounds(repo, *rows)
        rc, messages = guard._check_push(repo, line)
        assert rc == 1 and "P1 finding" in messages[0], messages
        assert f"head={_head(repo)} " in messages[0]


def test_prepush_review_of_another_pr_diff_or_an_unreadable_base_is_refused(
    prepush_repo: Path,
):
    repo = prepush_repo
    base = _git(repo, "rev-parse", "origin/main")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _commit_file(repo, "app.py", "U", "review U")
    _commit_file(repo, "app.py", "T", "the reviewed tree again")
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree
    guard, head = _load_guard(), _head(repo)
    _save_rounds(repo, _review(tree, base))

    def problems() -> list[str]:
        common = repo / ".git"
        return guard._prepush_review_problems(common, _REF, tree, head, root=repo)

    assert problems() == []
    # A part of the branch landed: the same tree is now another PR diff.
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD~1")
    assert "no pre-push review receipt" in problems()[0]
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert "invalid receipt" in problems()[0]


def test_prepush_restored_tree_at_cap(prepush_repo: Path):
    repo = prepush_repo
    base = _git(repo, "rev-parse", "origin/main")
    for name in ("A", "B", "U"):
        _commit_file(repo, "app.py", name, name)
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    cap = _review(tree, base, status="cap-reached", reason="round cap")
    for review in (
        cap,
        _review(tree, base),
        _review(tree, base, status="not_reviewed", reason="quota"),
    ):
        _save_rounds(repo, review)
        guard, line = _verified_push(repo)
        assert guard._check_push(repo, line)[0] == 0
    _git(repo, "commit", "--allow-empty", "-q", "-m", "reuse U")
    _save_rounds(repo, cap)
    guard, line = _verified_push(repo)
    assert guard._check_push(repo, line)[0] == 0
    assert not (repo / ".git" / "fake" / "called").exists()
    _commit_file(repo, "app.py", "V", "review V")
    final = _review(_git(repo, "rev-parse", "HEAD^{tree}"), base)
    _commit_file(repo, "app.py", "U", "restore U")
    assert _git(repo, "rev-parse", "HEAD^{tree}") == tree
    guard, line = _verified_push(repo)
    # #1250 originally replaced U's incomplete P1 with V's empty list. The held
    # writer instead preserves that finding under blocked-at-cap.
    for restored in (cap, dict(cap, status="blocked-at-cap", findings=[_P1])):
        _save_rounds(repo, final, restored)
        rc, messages = guard._check_push(repo, line)
        assert rc == 1 and "pre-push review" in messages[0], messages
    _save_rounds(
        repo, _review(tree, _git(repo, "rev-parse", "HEAD~2"), findings=[_P1]), cap
    )
    assert "unverified restored" in guard._check_push(repo, line)[1][0]
    # The restoration can arrive through a merge's second parent.
    side = _git(repo, "commit-tree", tree, "-p", base, "-p", "HEAD~1", "-m", "merge U")
    _save_rounds(repo, cap)
    assert (
        "unverified restored"
        in guard._prepush_review_problems(repo / ".git", _REF, tree, side)[0]
    )
    _save_rounds(repo, _review(tree, side, status="cap-reached", reason="bad base"))
    assert "cap history" in guard._check_push(repo, line)[1][0]


def test_prepush_partial_review_needs_a_complete_retry(prepush_repo: Path):
    repo = prepush_repo
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    base = _git(repo, "rev-parse", "origin/main")
    _, line = _verified_push(repo)
    for findings in ([], [_P1]):
        _save_rounds(repo, _review(tree, base, partial=True, findings=findings))
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(HOOK_PATH), "--check-push"],
            input=line,
            cwd=repo,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1 and "partial review" in result.stderr
    assert not (repo / ".git" / "fake" / "called").exists()


def test_prepush_owner_disposition_is_live_and_bound_to_each_finding(
    prepush_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    repo = prepush_repo
    fake = repo / ".git" / "fake"
    main, tree = (
        _git(repo, "rev-parse", "origin/main"),
        _git(repo, "rev-parse", "HEAD^{tree}"),
    )
    head = _head(repo)
    guard, line = _verified_push(repo)
    entry = _review(
        tree, main, status="not_reviewed", reason="incomplete", findings=[_P1]
    )
    _save_rounds(repo, entry)
    rc, messages = guard._check_push(repo, line)
    assert rc == 1, messages
    match = re.search(r"\b[0-9a-f]{64}\b", messages[0])
    assert match, messages
    header = f"lead-disposition: {match[0]} head={head} pre-existing main-replay={main}"
    body = header + "\nReproduced on main with the empty input case."
    author = {"__typename": "User", "login": "sortakool", "databaseId": 1428022}
    comment = dict(
        author=author,
        body=body,
        lastEditedAt=None,
        isMinimized=False,
        includesCreatedEdit=False,
    )
    request = dict(
        number=12,
        headRefName=_BRANCH,
        baseRefName="main",
        isCrossRepository=False,
        state="OPEN",
    )

    def page(comments, more=False, **changes):
        pr = {
            **request,
            **changes,
            "comments": {
                "nodes": comments,
                "pageInfo": {
                    "hasNextPage": more,
                    "endCursor": "next" if more else None,
                },
            },
        }
        return {
            "data": {
                "repository": {
                    "ref": {"target": {"oid": main}},
                    "branch": {"associatedPullRequests": {"nodes": [pr]}},
                }
            }
        }

    def check(pages, expected):
        (fake / "response").write_text(json.dumps(pages))
        rc, messages = guard._check_push(repo, line)
        assert rc == expected, messages

    good = page([comment])
    check([good], 0)
    _save_rounds(repo, _review(tree, main, partial=True, findings=[_P1]))
    check([good], 1)  # even an exact disposition cannot account for an unparsed sibling
    _save_rounds(repo, entry)
    check([page([], more=True), good], 0)
    first = page([comment], more=True)
    check([first], 1)
    check([first, page([], number=99)], 1)
    check([first, dict(page([]), errors=[{"message": "unavailable"}])], 1)
    args = (fake / "called").read_text().splitlines()
    assert (
        "graphql" in args
        and "branch=refs/heads/wt/demo" in args
        and "--paginate" in args
    )
    (fake / "offline").touch()
    check([good], 1)  # the CLI failed even though stdout looked complete
    (fake / "offline").unlink()
    (fake / "response").write_bytes(b"{")
    assert guard._check_push(repo, line)[0] == 1
    real_run = subprocess.run
    for error in (FileNotFoundError(), subprocess.TimeoutExpired("gh", 15)):

        def unavailable(cmd, *args, failure=error, **kw):
            if cmd[0] == "gh":
                raise failure
            return real_run(cmd, *args, **kw)

        with monkeypatch.context() as scoped:
            scoped.setattr(subprocess, "run", unavailable)
            check([good], 1)
    with monkeypatch.context() as scoped:
        scoped.setenv("DOTFILES_PR_BASE", "wt/parent")
        check([page([comment], baseRefName="wt/parent")], 0)
        check([good], 1)
        scoped.setenv("DOTFILES_PR_BASE", "")
        check([good], 0)
    # main advanced on GitHub while this checkout still holds the older main.
    upstream = "d" * 40
    moved = page([comment])
    moved["data"]["repository"]["ref"]["target"]["oid"] = upstream
    comparison = dict(
        status="ahead", base_commit={"sha": main}, merge_base_commit={"sha": main}
    )
    (fake / "compare").write_text(json.dumps(comparison))
    check([moved], 0)
    assert f"compare/{main}...{upstream}" in (fake / "called").read_text()
    (fake / "compare").write_text(json.dumps(dict(comparison, status="diverged")))
    check([moved], 1)
    check([page([dict(comment, body=body.replace(main, head))])], 1)
    (fake / "compare").unlink()
    check([moved], 1)
    two = page([comment])
    two["data"]["repository"]["branch"]["associatedPullRequests"]["nodes"].append(
        request
    )
    check([two], 1)
    # An edited, deleted or unusable comment cannot be reused, even after a pass.
    for change in (
        {"author": {"__typename": "Bot", "login": "ray-manaloto-agents"}},
        {"author": {"__typename": "Bot", "login": "ray-manaloto-agents[bot]"}},
        {"author": dict(author, login="someone-else")},
        {"author": dict(author, databaseId=1)},
        {"author": None},
        {"isMinimized": True},
        {"includesCreatedEdit": True},
        {"lastEditedAt": "2026-12-21T12:00:00Z"},
        {"body": header},
        {"body": header + "\n  "},
        {"body": "quoted\n" + body},
        {"body": body.replace(head, head[:8])},
        {"body": body.replace(head, "f" * 40)},
        {"body": body.replace(main, "e" * 40)},
    ):
        check([page([{**comment, **change}])], 1)
    for pages in (
        [],
        [page([])],
        [page([comment], isCrossRepository=True)],
        [page([comment], state="CLOSED")],
        [page([comment], headRefName="wt/other")],
        [page([comment], baseRefName="other")],
        [{"data": {"repository": {"ref": {"target": {"oid": main}}, "branch": None}}}],
        [dict(good, errors=[{"message": "incomplete"}])],
        [dict(good, errors=[])],
        [good, None],
    ):
        check(pages, 1)
    _save_rounds(repo, dict(entry, reason=body))
    check([page([])], 1)
    _save_rounds(repo, dict(entry, findings=[_P1, dict(_P1, line=3)]))
    check([good], 1)
    _, outstanding = guard._check_push(repo, line)
    assert len(outstanding) == 1 and "finding 2" in outstanding[0]
    second = re.search(r"\b[0-9a-f]{64}\b", outstanding[0])
    assert second and second[0] != match[0]
    other = dict(comment, body=body.replace(match[0], second[0]))
    check([page([comment, other])], 0)
    _save_rounds(repo, dict(entry, findings=[_P1, _P1]))
    check([good], 1)
    _save_rounds(repo, entry)
    _git(repo, "commit", "--allow-empty", "-q", "-m", "same tree, new head")
    # Even when checkout HEAD changes, it is the local SHA in pre-push stdin that matters.
    check([good], 0)
    guard, line = _verified_push(repo)
    check([good], 1)
