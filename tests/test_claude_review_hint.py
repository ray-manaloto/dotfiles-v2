"""heredoc-script-hint points hand-rolled headless `claude -p` reviews at `mise run review:stage1`.

Escalated from learn proposals prop-52f05b2fa8d2 and prop-45396b445695 (second occurrences): the
reviewer's report never reached stdout because it ended with a pointer, sent the report with
SendUserMessage, or had its prompt swallowed by a variadic tool flag (prop-6dfc7641ae4d).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HOOK = (
    Path(__file__).resolve().parents[1]
    / "unix/home/.gemini/config/hooks/heredoc-script-hint.py"
)
_spec = importlib.util.spec_from_file_location("heredoc_script_hint_review", HOOK)
assert _spec and _spec.loader
hint = importlib.util.module_from_spec(_spec)
sys.modules["heredoc_script_hint_review"] = hint
_spec.loader.exec_module(hint)

RO = "--allowedTools 'Read,Grep,Glob'"
NO_MSG = "--disallowedTools SendUserMessage,Edit,Write"
STREAM = "--output-format stream-json --verbose"
TOOLS = "--tools Read,Grep,Glob --strict-mcp-config"

CASES = [
    # (id, command, expected reason or None)
    (
        "no-disallow",
        f"claude -p --model opus {RO} 'Review commit abc as Stage 1' </dev/null",
        "no-disallow",
    ),
    (
        "variadic-prompt",
        f"claude -p --model opus {STREAM} {NO_MSG} 'Review this diff for Stage 1'",
        "variadic-prompt",
    ),
    (
        "text-output",
        f"claude -p --model opus --output-format text {NO_MSG} -- 'Stage 1 review of HEAD'",
        "text-output",
    ),
    (
        "piped-prompt-text",
        f"cat prompt.md | claude -p {NO_MSG} > review.txt  # stage1",
        "text-output",
    ),
    (
        "prompt-then-option",
        f"claude -p {STREAM} --disallowedTools SendUserMessage 'Review this' --model opus",
        "variadic-prompt",
    ),
    (
        "rules-with-spaces",
        f"claude -p {STREAM} --allowedTools Read 'Bash(git diff:*)' {NO_MSG} < review.md",
        "no-allowlist",
    ),
    ("abs-path", f"/opt/bin/claude -p {RO} -- 'code review please'", "no-disallow"),
    (
        "good-recipe",
        f"claude -p --model opus {STREAM} {TOOLS} {NO_MSG} < review-prompt.md",
        None,
    ),
    ("deny-list-only", f"claude -p {STREAM} {NO_MSG} -- 'review it'", "no-allowlist"),
    ("tools-allowlist", f"claude -p {STREAM} {TOOLS} -- 'review it'", None),
    ("wrapper", "mise run review:stage1 --head abc --round 2", None),
    ("not-a-review", "claude -p --model haiku 'say hi' </dev/null", None),
    ("interactive", "claude --model opus 'review my code'", None),
    ("grep-mention", "grep -n 'claude -p' docs/review.md", None),
    ("echo-mention", "echo claude reviews are fun", None),
    # #267 deferred LOWs: the review word must belong to the claude call, not any other command.
    ("review-word-in-other-command", f"echo review; claude -p {RO} 'say hi'", None),
    (
        "review-word-on-other-line",
        f"git log --grep review\nclaude -p {RO} 'fix x'",
        None,
    ),
    (
        "review-word-in-own-call",
        f"echo hi; claude -p {RO} 'Review this'",
        "no-disallow",
    ),
    # A redirect glued to the program word.
    ("glued-heredoc", f"claude<<EOF -p {RO}\nReview this diff\nEOF", "no-disallow"),
    (
        "glued-heredoc-flags-after",
        f"claude -p {RO} <<EOF\nStage 1 review\nEOF",
        "no-disallow",
    ),
    ("tab-heredoc", f"claude -p {RO} <<-EOF\n\tReview this\nEOF", "no-disallow"),
    ("glued-tab-heredoc", f"claude<<-EOF -p {RO}\n\tReview this\nEOF", "no-disallow"),
    ("glued-stdin", f"claude</dev/null -p {RO} 'Review this'", "no-disallow"),
    ("glued-redirect-not-review", f"claude</dev/null -p {RO} 'say hi'", None),
]


@pytest.mark.parametrize(("cid", "cmd", "want"), CASES, ids=[c[0] for c in CASES])
def test_reason(cid: str, cmd: str, want: str | None) -> None:
    assert hint.find_raw_claude_review(cmd) == want


@pytest.mark.parametrize("harness", hint.HARNESSES)
def test_hint_is_non_blocking_and_names_the_task(harness: str) -> None:
    payload = {"tool_input": {"command": CASES[0][1]}}
    out = hint.run_hook(json.dumps(payload), harness)
    text = json.dumps(out)
    assert "mise run review:stage1" in text
    assert "deny" not in text and "block" not in out.get("decision", "")
    if harness == "agy":
        assert out["decision"] == "allow"


def test_quiet_for_the_recommended_recipe() -> None:
    good = next(c[1] for c in CASES if c[0] == "good-recipe")
    payload = {"tool_input": {"command": good}}
    assert hint.run_hook(json.dumps(payload), "claude") == {}


def test_post_tool_use_stays_quiet() -> None:
    payload = {"tool_input": {"command": CASES[0][1]}}
    assert hint.run_hook(json.dumps(payload), "codex", "post-tool-use") == {}


def test_multi_line_quoted_prompt_is_still_seen() -> None:
    cmd = f"claude -p {RO} 'Stage 1 review.\nCheck the diff.\nPrint the report.' </dev/null"
    assert hint.find_raw_claude_review(cmd) == "no-disallow"


def test_continuation_lines_belong_to_the_same_call() -> None:
    cmd = "claude -p \\\n  --tools Read,Grep,Glob --strict-mcp-config \\\n  --output-format stream-json --verbose -- 'Review this diff'"
    assert hint.find_raw_claude_review(cmd) is None


def test_a_quoted_executable_path_is_seen() -> None:
    cmd = "\"$HOME/.local/bin/claude\" -p 'Review this diff'"
    assert hint.find_raw_claude_review(cmd) == "no-disallow"


def test_a_continued_call_followed_by_another_line_keeps_its_flags() -> None:
    # The continuation must be joined itself, not only rescued by the whole-text fallback.
    cmd = "claude -p \\\n  --tools Read,Grep,Glob --output-format stream-json -- 'Review it'\necho done"
    assert hint.find_raw_claude_review(cmd) is None
