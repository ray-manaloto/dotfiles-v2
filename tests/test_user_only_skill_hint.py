"""user-only-skill-hint: names user-only slash commands buried after a prompt's first word."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "unix/home/.config/mise/assets/hooks/user-only-skill-hint.py"
FRAGMENT = REPO / "unix/home/.config/mise/assets/claude/prompt-hooks.json"


def _skill(root: Path, rel: str, user_only: bool) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    flag = "disable-model-invocation: true\n" if user_only else ""
    p.write_text(f"---\nname: x\n{flag}---\nbody\n", encoding="utf-8")


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    install = home / ".claude/plugins/cache/mp/mp-skills/1.0.0"
    _skill(install, "skills/engineering/retro/SKILL.md", True)
    _skill(install, "skills/engineering/tdd/SKILL.md", False)
    _skill(home, ".claude/skills/mine-only/SKILL.md", True)
    (home / ".claude/plugins").mkdir(parents=True, exist_ok=True)
    (home / ".claude/plugins/installed_plugins.json").write_text(
        json.dumps(
            {"version": 2, "plugins": {"mp-skills@mp": [{"installPath": str(install)}]}}
        ),
        encoding="utf-8",
    )
    return home


def _run(home: Path, payload: object) -> dict:
    out = subprocess.run(
        [sys.executable, "-I", "-B", str(HOOK)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        check=True,
        timeout=20,
    )
    return json.loads(out.stdout)


def _ctx(res: dict) -> str:
    return res.get("hookSpecificOutput", {}).get("additionalContext", "")


def test_names_embedded_user_only_commands(tmp_path: Path) -> None:
    home = _home(tmp_path)
    res = _run(
        home,
        {"prompt": "/verify ship it, then /mp-skills:retro and /ship and /mine-only"},
    )
    assert res["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    ctx = _ctx(res)
    for cmd in ("`/mp-skills:retro`", "`/ship`", "`/mine-only`"):
        assert cmd in ctx
    assert "/verify" not in ctx


def test_trailing_sentence_punctuation_still_hints(tmp_path: Path) -> None:
    home = _home(tmp_path)
    for prompt in (
        "/verify x then /ship.",
        "/verify x /mp-skills:retro...",
        "/a b /steward!",
    ):
        assert _ctx(_run(home, {"prompt": prompt})), prompt


def test_ignores_leading_model_invocable_and_paths(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert (
        _run(home, {"prompt": "/mp-skills:retro"}) == {}
    )  # leading: Claude Code runs it
    assert _run(home, {"prompt": "  /ship now"}) == {}
    assert (
        _run(home, {"prompt": "run /mp-skills:tdd on /Users/x/a.py and /tmp/b"}) == {}
    )
    assert _run(home, {"prompt": "see https://example.com/ship or a/ship"}) == {}


def test_never_breaks_the_prompt(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert _run(home, "not json") == {}
    assert _run(home, {"prompt": 7}) == {}
    assert _run(tmp_path / "missing-home", {"prompt": "x /mp-skills:retro"}) == {}


def test_fragment_carries_the_hint_and_no_jouet_hook() -> None:
    # mise's JSON merge replaces arrays, so the fragment must carry every UserPromptSubmit entry.
    entries = json.loads(FRAGMENT.read_text(encoding="utf-8"))["hooks"][
        "UserPromptSubmit"
    ]
    commands = [h["command"] for e in entries for h in e["hooks"]]
    assert not any(
        "jouet" in c for c in commands
    )  # jouet is retired (owner, 2026-12-19)
    assert any("user-only-skill-hint.py" in c for c in commands)
