"""Replay minimized terminal excerpts from the 27 December survey for #1165."""

import pytest

from fleet import watch_rules as rules

# Only the tool-owned rows survive. Omit project labels, paths, links and clocks.
APPROVAL = """ ┃ self: Independent Design Reviewer needs approval for Read
 ┃ ─────────────────────────
 ┃ ctrl+k approve · alt+j manage
[working] | Gemini Neon (XHigh) | ctx 94k/~508k (18% · ~414k left) | q:83%"""
LIMIT = """Antigravity CLI  quota limit reached
Quota limit reached  (Google AI Ultra)
> Upgrade your plan
  Add AI credits
  Switch model
  Not now
Keyboard: ↑/↓ Navigate  enter Select  esc Close
Gemini Neon (XHigh) | ctx 422k/~508k (83% · ~86k left) | q:28%"""
CREDITS = """Antigravity CLI  out of ai credits
Out of AI credits  (Google AI Ultra)
> Upgrade your plan
  Add AI credits
Keyboard: ↑/↓ Navigate  enter Select  esc Close
Orchestrator (Neon) | ctx 392k/~508k (77% · ~116k left) | q:85%"""
STATUS = """⚠ Statusline Error
  ⎿  ⚠ Statusline error:
     command failed: signal: killed (stderr: )"""
PLUGIN = """• Hook failed
  └ plugin contents changed; hook approval required"""
EXIT = """• Hook failed
  └ hook exited with code 1"""
DEPRECATED = "  -c/--config is deprecated for model_reasoning_effort. Save defaults in config.toml."


def findings(screen, agent="codex", status="working", age=0, **kwargs):
    return {
        kind.value: detail
        for kind, detail in rules.screen_signals(
            agent,
            status,
            screen,
            age,
            age,
            None,
            lambda _: None,
            lambda _: None,
            **kwargs,
        )
    }


@pytest.mark.parametrize(
    ("screen", "agent", "expected"),
    [
        (APPROVAL, "antigravity", "PERMISSION-REQUEST"),
        (CREDITS, "antigravity", "QUOTA-MENU"),
        (LIMIT, "antigravity", "QUOTA-MENU"),
        (STATUS, "antigravity", "STATUSLINE-ERROR"),
        (STATUS.splitlines()[1], "antigravity", "STATUSLINE-ERROR"),
        (PLUGIN, "codex", "HOOK-APPROVAL-REQUIRED"),
        (PLUGIN.splitlines()[-1], "codex", "HOOK-APPROVAL-REQUIRED"),
        (EXIT, "codex", "HOOK-FAILED"),
        (EXIT.splitlines()[-1], "codex", "HOOK-FAILED"),
        (DEPRECATED, "codex", "CODEX-CONFIG-DEPRECATED"),
        ("  ⎿ PreToolUse:Bash hook error", "claude-code", "HOOK-FAILED"),
        ("  └ dcg unavailable: guard fails closed", "codex", "GUARD-UNAVAILABLE"),
        (
            "• Hook failed\n  └ dcg unavailable: guard fails closed; only mise install/doctor may run",
            "codex",
            "GUARD-UNAVAILABLE",
        ),
        (
            "■ Your request was flagged for possible cybersecurity risk.",
            "codex",
            "CONTENT-CHECK-STOP",
        ),
        (
            "■ Your request was flagged for violating OpenAI\u2019s usage policies.",
            "codex",
            "CONTENT-CHECK-STOP",
        ),
        ("Neon | ctx 1.7M/~2M (85% · ~300k left)", "antigravity", "CONTEXT-HIGH"),
        ("▓▓▓▓▓▓▓░ 86% to compact", "claude", "CONTEXT-HIGH"),
    ],
)
def test_tool_diagnostic(screen, agent, expected):
    assert list(findings(screen, agent)) == [expected]


@pytest.mark.parametrize(
    "agent", ["claude", "claude-code", "codex", "opencode", "zcode", "antigravity"]
)
def test_permission_wait_has_only_the_question(agent):
    screen = "Do you want to proceed?\n  command output is private\n❯ 1. Yes\n  2. No"
    assert findings(screen, agent, "blocked") == {
        "PERMISSION-REQUEST": "Do you want to proceed?"
    }
    assert not findings("An example:\n" + screen, agent)


@pytest.mark.parametrize(
    ("agent", "screen"),
    [
        ("claude-code", PLUGIN),
        ("claude-code", "  └ dcg unavailable: guard fails closed"),
        ("claude-code", APPROVAL),
        ("codex", "• Hook failed was the line I saw"),
        ("codex", "Hook failed"),
        ("codex", "• I saw Hook failed: spawn (os error 2) earlier"),
        ("codex", "I read that Context 2% left matters"),
        ("codex", "The guard fails closed if dcg is unavailable."),
        (
            "codex",
            "• Investigate why a prompt was flagged for possible cybersecurity risk.",
        ),
        ("codex", "│ " + DEPRECATED),
        ("codex", "Context 2% left\n" + "output\n" * 8),
        ("antigravity", CREDITS + "\n> resumed"),
        ("antigravity", "Quoted: ctx 99%"),
        ("antigravity", "I saw ⚠ Statusline Error"),
        ("antigravity", APPROVAL + "\n> back to work"),
        ("antigravity", APPROVAL + "\n> back to work\nNeon | ctx 18%"),
    ],
)
def test_conversation_or_stale_dialog(agent, screen):
    assert not findings(screen, agent)


def test_recent_output_never_reopens_a_dialog_or_stop():
    assert not findings("resumed", "antigravity", recent=APPROVAL + "\n" + LIMIT)
    assert not findings(
        "resumed", recent="■ Your request was flagged for possible cybersecurity risk."
    )
    assert findings("working", recent=PLUGIN + "\n" + PLUGIN) == {
        "HOOK-APPROVAL-REQUIRED": "Plugin contents changed, hook approval required"
    }
    assert findings("❯ 1. Allow once", "opencode", "blocked") == {
        "PERMISSION-REQUEST": "Requesting permission"
    }
    assert list(findings("What's next?", "codex", "blocked")) == ["WAITING-ON-DECISION"]


def test_review_time_and_progress():
    assert not findings("result", "zcode", "done", 599)
    assert "RESULT-UNCOLLECTED" in findings("result", "zcode", "done", 601)
    assert not findings("result", "zcode", "idle", 601)
    assert "STALL" in findings("a note about watching CI", "opencode", age=1200)
    assert not findings("• Running mise run py:test", age=1200)
    history = {}
    rules.elapsed_screen(history, ("t1",), "plan\nNeon | ctx 88% | q:43%", 1)
    assert (
        rules.elapsed_screen(history, ("t1",), "plan\nNeon | ctx 88% | q:39%", 1201)
        == 1200
    )
