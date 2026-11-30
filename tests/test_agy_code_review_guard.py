"""Git-integration & Stop-hook tests for `agy-code-review-guard.py` (moved out of fast doctor `--self-check`)."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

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
                runs=["true"],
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
                runs=["true"],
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
            runs=["true"],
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

        guard._record_receipt(repo, "HEAD", "reviewed stop-check commit")
        guard._verify_receipt(
            repo,
            "HEAD",
            runs=["true"],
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
    assert [slug for slug, _ in pwf_targets] == ["repo-wt", "wt-slug"]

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


_REPORT_HEAD = "Reviewer: indep\nHead: abc\n"


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (
            "## Round 1\n- [high] x -- fixed abc1234\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            None,
        ),
        (
            "## Round 1\n- [important] x -- deferred: later\n- [low] y\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            "line 4 [important]",
        ),
        (
            "## Round 1\n- [medium] x\n## Round 2\n- [medium] y -- rejected: unreachable\n"
            "- [low] z -- deferred: later\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            None,
        ),
        (
            "## Round 1\n- [medium] x\n## Round 2\n- [high] y\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            "line 6 [high]",
        ),
        ("Open CRITICAL/HIGH/MEDIUM: 0\n", "no `## Round N` section"),
        (
            "## Round 1\n- [high] x -- rejected:\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            "line 4 [high]",
        ),
    ],
)
def test_review_report_findings_are_checked_mechanically(
    body: str, error: str | None
) -> None:
    guard = _load_guard()
    text = _REPORT_HEAD + body
    if error is None:
        guard._check_review_findings("r.md", text)
    else:
        with pytest.raises(RuntimeError, match=re.escape(error)):
            guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "finding",
    [
        "1. [high] bug",
        "+ [high] bug",
        "- **[high]** bug",
        "- [ ] [medium] bug",
        "- HIGH: bug",
        "| high | bug | open |",
        "- [high] not fixed deadbeef yet",
        "- [high] x -- rejected: -",
        "- [high] x -- fixed 1234567 but still broken",
    ],
)
def test_review_report_rejects_other_finding_shapes(finding: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n## Summary\n{finding}\nOpen CRITICAL/HIGH/MEDIUM: 0\n"
    with pytest.raises(RuntimeError, match="line 5"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "tail",
    [
        "Open CRITICAL/HIGH/MEDIUM: 0\nOpen CRITICAL/HIGH/MEDIUM: 5\n",
        "Open CRITICAL/HIGH/MEDIUM: 2\n",
        "",
    ],
)
def test_review_report_needs_one_matching_open_line(tail: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match="exactly one"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] x\n{tail}"
        )


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (
            "## Round 1\n- [high] a -- fixed `abcdef1`.\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            None,
        ),
        (
            "## Round 1\n- [high] a\n## Round 2\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            "is empty",
        ),
        ("## Round 1\nNo findings.\nOpen CRITICAL/HIGH/MEDIUM: 0\n", None),
        (
            "## Round 2\n- [low] a\n## Round 1\n- [low] b\nOpen CRITICAL/HIGH/MEDIUM: 0\n",
            "strictly increase",
        ),
    ],
)
def test_review_report_round_ordering_and_trailing_markup(
    body: str, error: str | None
) -> None:
    guard = _load_guard()
    text = _REPORT_HEAD + body
    if error is None:
        guard._check_review_findings("r.md", text)
    else:
        with pytest.raises(RuntimeError, match=error):
            guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "finding",
    [
        "- HIGH: real bug, cf [nit] style",
        "- [low] x also [high] y",
    ],
)
def test_review_report_takes_highest_severity_on_a_line(finding: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{finding}\nOpen CRITICAL/HIGH/MEDIUM: 0\n"
    with pytest.raises(RuntimeError, match="line 4"):
        guard._check_review_findings("r.md", text)


def test_review_report_accepts_fixed_in_sha_and_bulleted_open_line() -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md",
        f"{_REPORT_HEAD}## Round 1\n- [high] a -- fixed in abc1234\n- Open CRITICAL/HIGH/MEDIUM: 0\n",
    )


_OPEN0 = "Open CRITICAL/HIGH/MEDIUM: 0\n"


@pytest.mark.parametrize(
    "body",
    [
        "```\n## Round 2\nNo findings.\n```\n",
        "~~~\n## Round 2\nNo findings.\n~~~\n",
        "````\n## Round 2\n```\nnested\n```\nNo findings.\n````\n",
    ],
)
def test_review_report_fenced_round_heading_is_not_a_round(body: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n- [high] bug\n{body}{_OPEN0}"
    with pytest.raises(RuntimeError, match="line 4 \\[high\\]"):
        guard._check_review_findings("r.md", text)


def test_review_report_ignores_findings_and_open_line_in_fences() -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md",
        f"{_REPORT_HEAD}## Round 1\n- [low] ok\n```\n- [high] example\nOpen CRITICAL/HIGH/MEDIUM: 5\n```\n{_OPEN0}",
    )
    with pytest.raises(RuntimeError, match="exactly one"):
        guard._check_review_findings(
            "r.md",
            f"{_REPORT_HEAD}## Round 1\n- [low] ok\n```\n{_OPEN0}```\n",
        )
    with pytest.raises(RuntimeError, match="unterminated code fence opened at line 6"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{_OPEN0}```\n- [high] x\n"
        )


@pytest.mark.parametrize(
    "finding",
    [
        "- bug (high)",
        "- HIGH - bug",
        "- High — bug",
        "### HIGH\n- bug under a severity heading",
        "### MEDIUM\n1. bug",
        "### High: bug",
        "**High:** bug",
        "**High** - bug",
        "F3 HIGH cli.py:1 bug",
        "M3 (MEDIUM) bug",
        "N1 MEDIUM cli.py:152 bug",
        "- High cli.py:3 bug",
        "1. **MEDIUM — bug**",
        "High: 0, Medium: 1",
        "- 2 high",
        "- Open CRITICAL/HIGH/MEDIUM: 0 [high] hidden",
    ],
)
def test_review_report_recognizes_more_severity_spellings(finding: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{finding}\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"undisposed|without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "line",
    [
        "- High: 0",
        "High: 0, Medium: 0",
        "- **High**: 0 / **Medium**: 0",
        "- 0 high, 0 medium",
        "- Critical: 0, High: 0, Medium: 0 findings",
        "### HIGH\n- None",
        "### HIGH\nNo findings.",
        "- High-level summary is fine",
        "- Highly readable",
        "- Medium: 1 -- rejected: counted twice",
        "- bug (high) -- fixed abc1234",
    ],
)
def test_review_report_accepts_zero_tallies_and_closed_lines(line: str) -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{line}\n{_OPEN0}"
    )


@pytest.mark.parametrize(
    "open_line",
    [
        "- **Open CRITICAL/HIGH/MEDIUM:** 0",
        "**Open CRITICAL/HIGH/MEDIUM: 0**",
        "**Open CRITICAL/HIGH/MEDIUM**: 0",
        "> Open CRITICAL/HIGH/MEDIUM: 0",
    ],
)
def test_review_report_open_line_accepts_markdown_emphasis(open_line: str) -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{open_line}\n"
    )


def test_review_report_fixed_sha_must_be_a_real_commit(tmp_path: Path) -> None:
    guard = _load_guard()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for cmd in (
        ["init", "-q", "."],
        [
            "-c",
            "user.email=a@b.c",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
    ):
        subprocess.run(["git", *cmd], cwd=tmp_path, env=env, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ok = f"{_REPORT_HEAD}## Round 1\n- [high] a -- fixed {sha[:7]}\n{_OPEN0}"
    guard._check_review_findings("r.md", ok, tmp_path)
    bad = f"{_REPORT_HEAD}## Round 1\n- [high] a -- fixed deadbee\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"do not exist.*line 4: deadbee"):
        guard._check_review_findings("r.md", bad, tmp_path)
    guard._check_review_findings("r.md", bad)  # no repo given: format-only check


@pytest.mark.parametrize(
    "finding",
    [
        "### High (2)\n- crash in x.py",
        "### Severity: HIGH\n- crash",
        "### High severity\n- crash",
        "- **F3** HIGH crash",
        "- **F3 HIGH** crash",
        "- F3 - HIGH - crash",
        "- F3/HIGH crash",
        "- (F3, high) crash",
        "- id=3 sev=HIGH crash",
        "- [ ] HIGH: crash",
        "- `HIGH`: crash",
        "- HIGH(x.py): crash",
        "- HIGH. crash",
        "- Severity HIGH: crash",
    ],
)
def test_review_report_recognizes_id_and_heading_shapes(finding: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{finding}\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"undisposed|without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "tail",
    [
        "Open CRITICAL/HIGH/MEDIUM: 0 -- 1 high deferred",
        "Open CRITICAL/HIGH/MEDIUM: 0 plus one HIGH finding",
        "Open CRITICAL/HIGH/MEDIUM: 0 (High: 1)",
    ],
)
def test_review_report_checks_text_after_the_open_count(tail: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{tail}\n"
        )


@pytest.mark.parametrize(
    "line",
    [
        "### HIGH\n- None identified",
        "### HIGH\n- (none)",
        "- Critical: None",
        "- High: None, Medium: None",
    ],
)
def test_review_report_accepts_none_markers(line: str) -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{line}\n{_OPEN0}"
    )


def test_review_report_open_line_ends_a_severity_heading() -> None:
    guard = _load_guard()
    guard._check_review_findings(
        "r.md",
        f"{_REPORT_HEAD}## Round 1\n### HIGH\n- None\n{_OPEN0}- Reviewer note: tests passed\n",
    )


def test_review_report_fixed_sha_must_be_reachable_from_head(tmp_path: Path) -> None:
    guard = _load_guard()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git = ["git", "-c", "user.email=a@b.c", "-c", "user.name=t"]

    def run(*args: str) -> str:
        return subprocess.run(
            [*git, *args],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    run("init", "-q", ".")
    run("commit", "-q", "--allow-empty", "-m", "a")
    first = run("rev-parse", "HEAD")
    run("checkout", "-q", "-b", "other")
    run("commit", "-q", "--allow-empty", "-m", "b")
    side = run("rev-parse", "HEAD")
    run("checkout", "-q", "-")
    run("commit", "-q", "--allow-empty", "-m", "c")
    head = run("rev-parse", "HEAD")
    body = f"{_REPORT_HEAD}## Round 1\n- [high] a -- fixed {{}}\n{_OPEN0}"
    guard._check_review_findings("r.md", body.format(first[:9]), tmp_path, head)
    guard._check_review_findings("r.md", body.format(head[:9]), tmp_path, head)
    with pytest.raises(RuntimeError, match="do not exist"):
        guard._check_review_findings("r.md", body.format(side[:9]), tmp_path, head)


@pytest.mark.parametrize(
    "line",
    [
        "- Critical: 0 findings; High: 2 findings",
        "- Medium: 0 remaining, High: 1 remaining",
        "- High: 0 open, Medium: 3 open",
        "- High: 0 (Medium: 3)",
        "- High: 0 — Medium crash in x",
    ],
)
def test_review_report_tally_cannot_hide_a_second_count(line: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n- [low] ok\n{line}\n{_OPEN0}"
        )


def test_review_report_odd_input_raises_runtime_error_or_is_fast() -> None:
    import time

    guard = _load_guard()
    start = time.monotonic()
    guard._check_review_findings(
        "r.md", f"{_REPORT_HEAD}## Round 1\n- {'-' * 1990}\n{_OPEN0}"
    )
    assert time.monotonic() - start < 2
    for text in (
        f"{_REPORT_HEAD}## Round 1\n## Round {'9' * 5000}\n- x\n{_OPEN0}",
        f"{_REPORT_HEAD}## Round 1\n- x\nOpen CRITICAL/HIGH/MEDIUM: {'9' * 5000}\n",
    ):
        with contextlib.suppress(RuntimeError):
            guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "block",
    [
        "- [**HIGH**] foo",
        "- [`high`] foo",
        "- (**High**) foo",
        "- [sec: HIGH] foo",
        "- [High, security] foo",
        "- [security/high] foo",
        "- CRITICAL/HIGH: foo",
        "- High/Medium: foo",
        "- HIGH： foo",
        "| 1 | a.py:3 | High | x |",
        "| 1 | a.py | **High** | x |",
        "-" + " " * 600 + "HIGH: foo",
        "### High\n#### F1 foo.py:3\nbody text here",
        "### High\nsome paragraph about foo.py",
        "### High-severity findings\n- foo",
        "### \U0001f534 High\n- foo",
        "### Critical and High\n- foo",
        "### High\n| 1 | foo.py | bug |",
    ],
)
def test_review_report_round3_shapes_are_findings(block: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n{block}\n{_OPEN0}"
        )


@pytest.mark.parametrize(
    "block",
    [
        "### High\nNo findings.\n### Low\n- nit",
        "| # | File | Severity | Issue |\n|---|---|---|---|\n| 1 | a.py | Low | x |",
        "### High\n- None\n## Notes\n- high-level overview is fine",
        "- [low] x -- fixed abc",
    ],
)
def test_review_report_round3_shapes_stay_accepted(block: str) -> None:
    guard = _load_guard()
    guard._check_review_findings("r.md", f"{_REPORT_HEAD}## Round 1\n{block}\n{_OPEN0}")


_DEFER = "- [medium] cache never expires -- deferred: later\n"


def test_review_report_earlier_round_deferral_stays_open() -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{_DEFER}## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


def test_review_report_earlier_deferral_closed_by_repeat_in_last_round() -> None:
    guard = _load_guard()
    for closing in ("fixed abc1234", "rejected: out of scope"):
        text = (
            f"{_REPORT_HEAD}## Round 1\n{_DEFER}## Round 2\n"
            f"- [high] Cache never expires. -- {closing}\n{_OPEN0}"
        )
        guard._check_review_findings("r.md", text)


def test_review_report_earlier_deferral_of_low_or_fenced_is_ignored() -> None:
    guard = _load_guard()
    text = (
        f"{_REPORT_HEAD}## Round 1\n- [low] nit -- deferred: x\n```\n{_DEFER}```\n"
        f"## Round 2\nNo findings.\n{_OPEN0}"
    )
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "block",
    [
        "- \U0001f534 High: crash on empty input",
        "- \U0001f534 **High**: crash",
        "- ⚠️ HIGH cli.py:3 crash",
        "- [High Severity] crash",
        "- [HIGH-RISK] crash",
        "- [Critical Security] crash",
        "- {high} crash",
        "- <high> crash",
        "### Critical / High\n- crash",
        "### CRITICAL & HIGH\n- crash",
        "- high-severity: crash",
        "- cli.py:3 crash. Severity: High.",
        "- Priority: High -- crash",
        "### High: 2\n",
    ],
)
def test_review_report_round4_shapes_are_findings(block: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n{block}\n{_OPEN0}"
        )


@pytest.mark.parametrize(
    "block",
    [
        "### High: 0\n### Low\n- nit",
        "### High (0)",
        "### High: none",
        "### High - none",
        "### High findings: 0",
        "### Severity: High\n- crash -- fixed abc1234",
        "### High\n-",
        "### High\n0 findings",
        "### High\nZero findings.",
        "### High\nNot applicable.",
        "### High\nClean.",
        "### High\nAll resolved.",
        "### High\nThere are no high findings.",
        "### High\n> none",
        "### High\n| Item | Status |\n|---|---|",
    ],
)
def test_review_report_round4_clean_shapes_stay_accepted(block: str) -> None:
    guard = _load_guard()
    guard._check_review_findings("r.md", f"{_REPORT_HEAD}## Round 1\n{block}\n{_OPEN0}")


@pytest.mark.parametrize(
    "earlier",
    [
        "- [high] foo bar -- deferred to follow-up PR",
        "- [high] foo bar -- Deferred",
        "- [high] foo bar (deferred)",
        "- [high] foo bar -- **deferred**: x",
        "- [high] foo bar -- `deferred:` x",
        "- [high] foo bar -- follow-up: #12",
        "- [high] foo bar. Deferred: later",
        "| 1 | high | foo bar | deferred: x |",
        "### High\n- foo bar -- deferred: x",
        "- [high] cli.py:3 -- race in lock -- deferred: later",
    ],
)
def test_review_report_deferral_spellings_stay_open(earlier: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


def test_review_report_deferral_not_closed_by_a_different_finding() -> None:
    guard = _load_guard()
    text = (
        f"{_REPORT_HEAD}## Round 1\n- [high] cli.py:3 -- race in lock -- deferred: later\n"
        f"## Round 2\n- [high] cli.py:3 -- typo in message -- fixed abc1234\n{_OPEN0}"
    )
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)
    closed = text.replace("typo in message", "race in lock")
    guard._check_review_findings("r.md", closed)
    empty_key = (
        f"{_REPORT_HEAD}## Round 1\n- [high] -- deferred: x\n"
        f"## Round 2\n- [high] -- rejected: y\n{_OPEN0}"
    )
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", empty_key)


@pytest.mark.parametrize(
    "block",
    [
        "- [low] cli.py:3 (high-level) naming",
        "- [nit] bar (critical path) comment",
        "- [low] see [high-priority list] for context",
        "- [nit] priority: high-ish wording",
        "### Critical\n_None_",
        "### High\n| 1 | typo | -- fixed abc1234 |",
    ],
)
def test_review_report_round5_prose_stays_accepted(block: str) -> None:
    guard = _load_guard()
    guard._check_review_findings("r.md", f"{_REPORT_HEAD}## Round 1\n{block}\n{_OPEN0}")


@pytest.mark.parametrize(
    "line",
    [
        "- Low-level overflow in parse() [security: critical]",
        "- Low-level overflow in parse(), severity: high",
        "- Low-risk change, impact: high on prod",
        "- Nit: naming; also a [bug: high] in x.c",
        "- Low priority [P1: high]",
    ],
)
def test_review_report_low_word_lead_does_not_hide_a_labelled_high(line: str) -> None:
    guard = _load_guard()
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings(
            "r.md", f"{_REPORT_HEAD}## Round 1\n{line}\n{_OPEN0}"
        )


@pytest.mark.parametrize(
    "earlier",
    [
        "- [medium] foo bar -- fixed deadbee (follow-up test added in deadbee)",
        "- [high] foo bar -- fixed deadbee; follow-up #12 tracks docs",
        "| 1 | high | foo | fixed deadbee | follow-up: docs |",
        "### Medium\n- foo -- fixed deadbee\n- Follow-up: add test for foo",
    ],
)
def test_review_report_fixed_earlier_finding_with_followup_note_is_closed(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize("word", ["won't fix", "wont fix", "will not fix"])
def test_review_report_wontfix_spellings_stay_open(word: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n- [high] foo bar -- {word}: x\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- Deferred: [high] race in y",
        "- DEFERRED (high): race in y",
        "- Deferred (High): race in y",
        "### High\n- Deferred: race in y",
        "### High\n- Follow-up: race in y",
        "### High\n- **Deferred** race in y",
        "### Deferred\n- [high] race in y",
        "- [high] race in y -- follow up later",
        "- [high] race in y -- deferring to next PR",
        "- [high] race in y -- defers to follow-ups",
        "- [high] race in y -- will not be fixed",
    ],
)
def test_review_report_marker_led_and_spelled_deferrals_stay_open(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- [high] race in y -- fixed by abc1234; follow-up test added",
        "- [high] race in y -- fixed in commit abc1234 (no follow-up needed)",
        "- [high] race in y -- addressed in abc1234; follow-up: none",
        "- [high] race in y; follow-up commit abc1234 fixes it",
        "Summary: 1 high, 2 medium; none deferred",
        "Summary: 1 high fixed, deferred nothing; no follow-up.",
        "Deferred 0 high findings",
        "- Follow-up: none (high risk avoided)",
    ],
)
def test_review_report_fixed_or_negated_earlier_mentions_are_not_deferrals(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- [high] SQL injection in query() -- deferred, no time this sprint",
        "- [high] SQL injection in query() -- deferred: no time",
        "- [high] SQL injection in query() -- deferred (no owner)",
        "- [high] SQL injection in query() -- deferred, 0 owners",
        "- [high] missing check, no fix deferred",
        "- [high] timeout of 1000000 ms too long -- deferred",
        "- [high] cert expires 20261130 -- deferred",
        "- [high] x -- deferred to PR 1234567",
        "- [high] x -- deferred, tracked in issue #2026113",
        "- [high] retry -- fixed abc1234\n- [high] Follow-up: retry backoff has no jitter",
        "- [medium] cache -- fixed abc1234\n- [high] Deferred: cache invalidation race",
    ],
)
def test_review_report_round8_false_negatives_stay_open(earlier: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "label",
    ["**Deferred:**", "Deferred:", "Deferred findings:", "**Deferred to follow-up:**"],
)
def test_review_report_deferral_label_line_scopes_items_below(label: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{label}\n- [high] foo bar\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


def test_review_report_other_label_line_ends_deferral_scope() -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n**Deferred:**\n- [low] nit\n**Fixed:**\n- [high] foo bar -- fixed deadbee\n## Round 2\nNo findings.\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- **Deferred:**\n  - [high] qq",
        "- Deferred:\n  - [high] qq",
        "**Deferred**\n- [high] qq",
    ],
)
def test_review_report_bullet_and_bold_deferral_labels_scope_items(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "No deferred items:\n- [high] real finding -- fixed deadbee\n- High-risk path reviewed",
        "Fixed (no follow-up needed):\n- Medium: auth bug handled",
        "No follow-ups:\n- High risk noted in summary line",
        "Deferred:\n- [low] z\n---\n- [high] unrelated -- fixed deadbee\n- High-level summary",
        "**Deferred:**\n- [low] z\n**Summary**\n- Medium: all fixed",
    ],
)
def test_review_report_negated_labels_and_section_breaks_end_deferral_scope(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- [high] cache race in store -- deferred: blocked on commit abc1234 landing",
        "- [high] cache race -- deferred: waits for resolved ref abc1234",
        "- [high] cache race -- deferred: the rejected: approach failed",
        "- [high] cache race -- no follow-up needed; deferred: later",
        "1. Deferred:\n   - [high] cache race",
    ],
)
def test_review_report_round11_false_negatives_stay_open(earlier: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- [high] regression introduced in commit a1b2c3d4 in parser -- deferred: needs redesign",
        "- [high] x was resolved in abc1234 earlier but regressed; deferred: later",
        "- [high] x, see abc1234 (merge commit 1234abcd) -- deferred: later",
    ],
)
def test_review_report_sha_attribution_does_not_close_a_deferral(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "earlier",
    [
        "- Deferred: HIGH race in cache",
        "- Deferred: HIGH: race",
        "- Deferred: **High** race",
        "- Deferred: critical race in cache",
        "- Deferred -- HIGH: race",
        "- Deferred to next PR: HIGH race in cache",
    ],
)
def test_review_report_severity_after_deferral_marker_stays_open(
    earlier: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{earlier}\n## Round 2\nNo findings.\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "body",
    [
        "- Summary: 0 high, 0 medium",
        "- Totals: 0 high",
        "- Result: 0 critical/high/medium",
        "- Findings: 0 high, 0 medium, 1 low",
        "- Remaining: 0 high",
        "- Open: 0 high 0 medium",
        "- Deferred: 0 high, 0 medium",
        "- Deferred: high 0",
    ],
)
def test_review_report_labeled_zero_tally_is_not_a_finding(body: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{body}\n## Round 2\n{body}\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


def test_review_report_labeled_nonzero_tally_is_a_finding() -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n- Summary: 0 high, 2 medium\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "body",
    [
        "- 0 critical/high/medium findings",
        "- Result: 0 critical/high/medium issues",
        "- Result: 0 critical/high/medium; 2 low",
        "- Result: 0 critical/high/medium (2 low)",
        "- Found 0 critical/high/medium findings",
        "- Summary: 0 high/medium findings, 3 low",
        "- Verdict: 0 high findings; 1 low nit",
        "- Result: 0 blocker/critical/high/medium",
    ],
)
def test_review_report_zero_summary_shapes_are_not_findings(body: str) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{body}\n{_OPEN0}"
    guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "line",
    [
        "- Result: 0 critical/high/medium; 2 high remain",
        "- src/a.py:42 -- HIGH: race",
        "- src/a.py:42: HIGH race",
        "- src/a.py: High: race",
        "- unix/home/x.py:42: Medium: leak",
        "- `src/a.py:42` HIGH race",
        "- **src/a.py:42** -- **High**: race",
        "1. src/a/b.py:42 -- high -- race",
        "- src/a.py:42 | high | race",
    ],
)
def test_review_report_path_first_and_mixed_summary_findings_are_refused(
    line: str,
) -> None:
    guard = _load_guard()
    text = f"{_REPORT_HEAD}## Round 1\n{line}\n{_OPEN0}"
    with pytest.raises(RuntimeError, match=r"without a trailing"):
        guard._check_review_findings("r.md", text)


@pytest.mark.parametrize(
    "body",
    [
        "- 0 high findings, 0 medium findings",
        "- 0 critical findings, 0 high findings, 0 medium findings",
        "- 0 critical issues; 0 high issues; 0 medium issues",
        "- 0 critical & 0 high & 0 medium",
        "- Summary: 0 critical & 0 high & 0 medium",
    ],
)
def test_review_report_leading_zero_clean_bill_is_not_a_finding(body: str) -> None:
    guard = _load_guard()
    guard._check_review_findings("r.md", f"{_REPORT_HEAD}## Round 1\n{body}\n{_OPEN0}")
