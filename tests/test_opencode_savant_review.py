"""Unit tests for the ephemeral OpenCode Savant review wrapper (stub `opencode`)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.agents/skills/opencode-savant-review/scripts/run_savant.py"
)

PLAN_ID = "2026-01-01-test"


def _load_wrapper() -> Any:
    spec = importlib.util.spec_from_file_location("run_savant", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_stub(
    tmp_path: Path,
    *,
    models: str = "listed",
    run: str = "approve",
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if models == "listed":
        models_body = 'printf "%s\\n" "opencode/deepseek-v4.1-flash-free" "opencode/subq-savant-1.4-free"\n'
    elif models == "absent":
        models_body = 'printf "%s\\n" "opencode/deepseek-v4.1-flash-free"\n'
    elif models == "error":
        models_body = 'printf "%s\\n" "models boom" >&2\nexit 1\n'
    else:  # pragma: no cover - guard
        raise AssertionError(models)

    if run == "approve":
        run_body = (
            "printf '%s\\n' "
            '\'{"type":"step_start","part":{"type":"step-start"}}\' '
            '\'{"type":"text","part":{"type":"text","text":"verdict: approve\\npass: code-review\\nhead: abc1234\\nfindings:\\n"}}\' '
            '\'{"type":"step_finish","part":{"type":"step-finish"}}\'\n'
        )
    elif run == "unable":
        run_body = (
            "printf '%s\\n' "
            '\'{"type":"text","part":{"type":"text","text":"verdict: unable\\nlimits: patch unreadable\\n"}}\'\n'
        )
    elif run == "rate-limited":
        run_body = 'printf "%s\\n" "Free usage limit reached (429)" >&2\nexit 1\n'
    elif run == "error":
        run_body = 'printf "%s\\n" "spawn exploded" >&2\nexit 3\n'
    elif run == "approve-mentions-limit":
        # Stage 1 F1 regression: review text mentioning 429/rate must still deliver.
        run_body = (
            "printf '%s\\n' "
            '\'{"type":"text","part":{"type":"text","text":"verdict: approve\\nfindings:\\n- severity: low\\n  finding: HTTP 429 rate handling looks correct (verified)\\n"}}\'\n'
        )
    elif run == "tool-verdict-only":
        # No top-level text event: a verdict inside tool output must not deliver.
        run_body = (
            "printf '%s\\n' "
            '\'{"type":"tool_use","part":{"type":"tool","tool":"read","state":{"status":"completed","output":"verdict: approve"}}}\'\n'
        )
    elif run == "sleep":
        run_body = "exec sleep 10\n"
    elif run == "sleep-grandchild":
        # Grandchild inherits the output pipes; only a process-group kill frees them.
        run_body = "(sleep 10 &)\nexec sleep 10\n"
    elif run == "bad-utf8":
        # Invalid bytes in the child output must classify skip-error, not crash.
        run_body = "printf '\\377\\376 broken\\n'\n"
    else:  # pragma: no cover - guard
        raise AssertionError(run)

    stub = bin_dir / "opencode"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "models" ]; then\n'
        f"{models_body}"
        "exit 0\n"
        "fi\n"
        f"{run_body}"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bin_dir


def _worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "worktree"
    reviews = wt / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir(parents=True)
    (wt / ".planning" / PLAN_ID / "task_plan.md").write_text(
        "# plan\n", encoding="utf-8"
    )
    (reviews / "pass2.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")
    return wt


def _use_stub(monkeypatch: pytest.MonkeyPatch, bin_dir: Path) -> None:
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def _pass2_args(wt: Path) -> list[str]:
    return [
        "pass2",
        "--cwd",
        str(wt),
        "--patch",
        f".planning/{PLAN_ID}/reviews/pass2.patch",
        "--base",
        "a" * 40,
        "--head",
        "b" * 40,
        "--slug",
        "test-slug",
        "--timeout-seconds",
        "5",
    ]


def test_probe_listed_absent_and_temp_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrap = _load_wrapper()
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed"))
    rc, info = wrap.probe_model()
    assert rc == 0
    assert info["available"] is True
    assert info["status"] == "listed"
    assert info["model_id"] == "opencode/subq-savant-1.4-free"
    assert info["model"] == "opencode/subq-savant-1.4-free#max"

    _use_stub(monkeypatch, _write_stub(tmp_path / "absent", models="absent"))
    rc, info = wrap.probe_model()
    assert rc == 3
    assert info["available"] is False
    assert info["status"] == "retired"

    _use_stub(monkeypatch, _write_stub(tmp_path / "err", models="error"))
    rc, info = wrap.probe_model()
    assert rc == 6
    assert info["status"] == "temp-failure"


def test_probe_binary_missing_is_temp_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrap = _load_wrapper()
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    rc, info = wrap.probe_model()
    assert rc == 6
    assert info["available"] is False
    assert info["status"] == "temp-failure"


def test_extract_jsonl_text_collects_text_parts_in_order() -> None:
    wrap = _load_wrapper()
    stdout = "\n".join(
        [
            '{"type":"step_start","part":{"type":"step-start"}}',
            '{"type":"text","part":{"type":"text","text":"verdict: approve\\n"}}',
            "not json at all",
            '{"type":"text","part":{"type":"text","text":"findings:\\n- none\\n"}}',
            '{"type":"step_finish","part":{"type":"step-finish","reason":"stop"}}',
        ]
    )
    text = wrap.extract_jsonl_text(stdout)
    assert text.startswith("verdict: approve\n")
    assert "findings:" in text
    assert "not json" not in text


def test_extract_jsonl_text_excludes_tool_output_pollution() -> None:
    # Live-smoke regression: tool results carry nested `text` values; only the
    # assistant `text` event may contribute, or the verdict loses line-start.
    wrap = _load_wrapper()
    stdout = "\n".join(
        [
            '{"type":"tool_use","part":{"type":"tool","tool":"read","state":'
            '{"status":"completed","output":"file body","metadata":{"content":'
            '[{"type":"text","text":"file body"}]}}}}',
            '{"type":"text","part":{"type":"text","text":"verdict: approve\\npass: code-review\\n"}}',
        ]
    )
    text = wrap.extract_jsonl_text(stdout)
    assert text.startswith("verdict: approve")
    assert "file body" not in text
    assert wrap.parse_verdict(text) == "approve"


def test_extract_jsonl_text_newline_guards_glued_verdict() -> None:
    # Without the newline guard the parts glue into "verdict: approvefindings:"
    # and the anchored envelope parse (#767 item 3) sees no verdict at all.
    wrap = _load_wrapper()
    stdout = "\n".join(
        [
            '{"type":"text","part":{"type":"text","text":"verdict: approve"}}',
            '{"type":"text","part":{"type":"text","text":"findings: none so far"}}',
        ]
    )
    text = wrap.extract_jsonl_text(stdout)
    assert text == "verdict: approve\nfindings: none so far"
    assert wrap.parse_verdict(text) == "approve"


def test_pass2_tool_only_verdict_is_skip_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(
        monkeypatch, _write_stub(tmp_path, models="listed", run="tool-verdict-only")
    )
    rc = wrap.main(_pass2_args(wt))
    assert rc == 6
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-error"
    assert payload["verdict"] is None


def test_pass2_spawn_oserror_writes_127_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="approve"))

    def _boom(argv: list[str], *, cwd: Path, timeout: float) -> Any:
        raise OSError("binary vanished")

    monkeypatch.setattr(wrap, "_spawn_with_timeout", _boom)
    rc = wrap.main(_pass2_args(wt))
    assert rc == 6
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-error"
    exit_file = (wt / ".planning" / PLAN_ID / "reviews" / "pass2.exit").read_text(
        encoding="utf-8"
    )
    assert exit_file.strip() == "127"


def test_envelope_prompts_carry_paths_and_shas_not_absolute_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Assert on the prompts actually handed to the spawn: building a prompt
    # from an already-relative path and then checking the worktree string is
    # absent is vacuous (#767 item 4).
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="approve"))
    prompts: list[str] = []

    def _capture(argv: list[str], *, cwd: Path, timeout: float) -> Any:
        prompts.append(argv[-1])
        return (
            False,
            0,
            '{"type":"text","part":{"type":"text","text":"verdict: approve\\n"}}',
            "",
        )

    monkeypatch.setattr(wrap, "_spawn_with_timeout", _capture)
    assert wrap.main(_pass2_args(wt)) == 0
    assert (
        wrap.main(
            [
                "pass1",
                "--cwd",
                str(wt),
                "--plan",
                f".planning/{PLAN_ID}/task_plan.md",
                "--slug",
                "test-slug",
                "--timeout-seconds",
                "5",
            ]
        )
        == 0
    )
    p2, p1 = prompts
    assert "PASS2-REVIEW" in p2
    assert f".planning/{PLAN_ID}/reviews/pass2.patch" in p2
    assert "a" * 40 in p2
    assert "b" * 40 in p2
    assert str(wt) not in p2
    assert "PASS1-EGM" in p1
    assert f".planning/{PLAN_ID}/task_plan.md" in p1
    assert str(wt) not in p1


def test_pass2_delivered_writes_artifacts_and_verdict_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="approve"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "delivered"
    assert payload["verdict"] == "approve"
    reviews = wt / ".planning" / PLAN_ID / "reviews"
    assert "verdict: approve" in (reviews / "pass2.jsonl").read_text(encoding="utf-8")
    assert (reviews / "pass2.exit").read_text(encoding="utf-8").strip() == "0"
    verdicts = (reviews / "savant-verdicts.md").read_text(encoding="utf-8")
    assert "delivered" in verdicts
    assert "verdict: approve" in verdicts


def test_pass2_appends_to_preexisting_verdicts_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Regression (live Pass 2 on dfc720cb): append-mode end-relative seek
    # crashed the wrapper on an existing verdicts file; fresh-file tests missed it.
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    verdicts = wt / ".planning" / PLAN_ID / "reviews" / "savant-verdicts.md"
    verdicts.write_text(
        "## pass2 old 00000000 — delivered (exit 0) —", encoding="utf-8"
    )
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="approve"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 0
    text = verdicts.read_text(encoding="utf-8")
    assert text.startswith(
        "## pass2 old 00000000 — delivered (exit 0) —\n## pass2 test-slug"
    )
    assert "verdict: approve" in text


def test_pass2_retired_probe_skips_with_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="absent", run="approve"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 3
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-retired"
    verdicts = (
        wt / ".planning" / PLAN_ID / "reviews" / "savant-verdicts.md"
    ).read_text(encoding="utf-8")
    assert "skip-retired" in verdicts


def test_pass2_rate_limit_classifies_skip_429(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="rate-limited"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 4
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-429"


def test_pass2_nonzero_exit_classifies_skip_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="error"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 6
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-error"
    err = (wt / ".planning" / PLAN_ID / "reviews" / "pass2.err").read_text(
        encoding="utf-8"
    )
    assert "spawn exploded" in err


def test_pass2_unable_verdict_classifies_skip_unable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="unable"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 6
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-unable"
    assert payload["verdict"] == "unable"


def test_pass2_timeout_classifies_skip_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="sleep"))
    args = _pass2_args(wt)
    args[args.index("--timeout-seconds") + 1] = "1"
    rc = wrap.main(args)
    assert rc == 5
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-timeout"
    exit_file = (wt / ".planning" / PLAN_ID / "reviews" / "pass2.exit").read_text(
        encoding="utf-8"
    )
    assert exit_file.strip() == "timeout"


def test_pass2_verdict_mentioning_429_still_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(
        monkeypatch,
        _write_stub(tmp_path, models="listed", run="approve-mentions-limit"),
    )
    rc = wrap.main(_pass2_args(wt))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "delivered"
    assert payload["verdict"] == "approve"


def test_pass2_timeout_kills_grandchildren_holding_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(
        monkeypatch, _write_stub(tmp_path, models="listed", run="sleep-grandchild")
    )
    args = _pass2_args(wt)
    args[args.index("--timeout-seconds") + 1] = "1"
    started = time.monotonic()
    rc = wrap.main(args)
    elapsed = time.monotonic() - started
    assert rc == 5
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-timeout"
    # Without a process-group kill the wrapper would block ~9s on the grandchild-held pipes.
    assert elapsed < 8


def test_pass1_prompt_path_resolves_plan_id_and_delivers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="approve"))
    rc = wrap.main(
        [
            "pass1",
            "--cwd",
            str(wt),
            "--plan",
            f".planning/{PLAN_ID}/task_plan.md",
            "--slug",
            "test-slug",
            "--timeout-seconds",
            "5",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "delivered"
    assert payload["pass"] == "pass1"
    reviews = wt / ".planning" / PLAN_ID / "reviews"
    assert (reviews / "pass1.jsonl").is_file()


def test_pass2_undecodable_output_classifies_skip_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Issue #767 item 1: a UnicodeDecodeError is a ValueError, not an OSError,
    # so it escaped _run_pass and crashed the wrapper instead of failing open.
    wrap = _load_wrapper()
    wt = _worktree(tmp_path)
    _use_stub(monkeypatch, _write_stub(tmp_path, models="listed", run="bad-utf8"))
    rc = wrap.main(_pass2_args(wt))
    assert rc == 6
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "skip-error"
    exit_file = (wt / ".planning" / PLAN_ID / "reviews" / "pass2.exit").read_text(
        encoding="utf-8"
    )
    assert exit_file.strip() == "127"


def test_resolve_plan_id_requires_a_directory_after_planning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Issue #767 item 2: a file directly under .planning/ (or a file where a
    # plan directory is expected) must never become the plan ID.
    wrap = _load_wrapper()
    monkeypatch.delenv("PLAN_ID", raising=False)
    planning = tmp_path / ".planning"
    (planning / "real-plan").mkdir(parents=True)
    (planning / "plan.md").write_text("x", encoding="utf-8")
    (planning / "not-a-dir").write_text("x", encoding="utf-8")
    assert wrap.resolve_plan_id(tmp_path, None, ".planning/plan.md") == "real-plan"
    assert (
        wrap.resolve_plan_id(tmp_path, None, ".planning/not-a-dir/task_plan.md")
        == "real-plan"
    )


def test_resolve_plan_id_file_only_planning_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrap = _load_wrapper()
    monkeypatch.delenv("PLAN_ID", raising=False)
    (tmp_path / ".planning").mkdir()
    (tmp_path / ".planning" / "plan.md").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        wrap.resolve_plan_id(tmp_path, None, ".planning/plan.md")


def test_parse_verdict_anchored_to_opening_envelope() -> None:
    # Issue #767 item 3: only the opening envelope block may supply a verdict.
    wrap = _load_wrapper()
    assert wrap.parse_verdict("verdict: approve\npass: code-review\n") == "approve"
    assert wrap.parse_verdict("\nverdict: reject\nfindings:\n") == "reject"
    assert wrap.parse_verdict("findings:\n- none\n\nverdict: approve\n") is None
    assert wrap.parse_verdict("tool output:\nverdict: approve\n") is None
