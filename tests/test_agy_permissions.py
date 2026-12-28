"""Logic of tasks/agy/permissions: which Claude gh rules agy can express, and the allow carve-out rule."""

from __future__ import annotations

import json
import re
import types
from importlib.machinery import SourceFileLoader
from pathlib import Path

TASK = Path(__file__).resolve().parents[1] / "tasks/agy/permissions"
_loader = SourceFileLoader("agy_permissions", str(TASK))
mod = types.ModuleType(_loader.name)
mod.__file__ = str(TASK)
_loader.exec_module(mod)


def test_agy_prefix_trailing_wildcard_only() -> None:
    assert mod.agy_prefix("Bash(gh secret*)") == "gh secret"
    assert mod.agy_prefix("Bash(gh pr view *)") == "gh pr view"
    assert mod.agy_prefix("Bash(git push)") == "git push"
    assert mod.agy_prefix("Bash(gh api*git/refs* -X*)") is None
    assert mod.agy_prefix("Bash(*)") is None
    assert mod.agy_prefix("Read(~/x)") is None


def test_render_skips_carved_out_allows_and_lists_inner_wildcard_denies(
    tmp_path: Path, monkeypatch
) -> None:
    claude = tmp_path / "claude.json"
    claude.write_text(
        json.dumps(
            {
                "permissions": {
                    "allow": [
                        "Bash(gh pr view *)",
                        "Bash(gh issue comment *)",
                        "Bash(gh discussion *)",
                        "Bash(gh api repos/*)",
                        "Bash(git status *)",
                    ],
                    "ask": [
                        "Bash(gh api * -X*)",
                        "Bash(claude mcp add *)",
                        "Edit(~/.claude/plugins/**)",
                    ],
                    "deny": [
                        "Bash(gh secret*)",
                        "Bash(gh api*git/refs* -X*)",
                        "Bash(export GH_HOST=*)",
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "CLAUDE", claude)
    allow, deny, unexpressed = mod.render()
    assert "command(gh pr view)" in allow
    # gh-flag-guard.py --harness agy checks the files of the publishing verbs.
    assert "command(gh issue comment)" in allow
    assert "command(gh discussion)" in allow
    # `gh api * -X*` would carve writes out of `gh api repos/*`, which agy cannot express.
    assert "command(gh api repos/)" not in allow
    assert "command(gh secret)" in deny
    # Hidden-execution lines (`echo $(gh secret list)`) are matched whole against a whitespace-free regex.
    assert r"command(regex:.*\bgh\s+secret.*)" in deny
    assert r"command(regex:.*\bgh\s+api.*git/refs.*\s+-X.*)" in deny
    # The same second layer for agy's own prefixes, but not for ordinary words and reads.
    own = [r[len("command(regex:") : -1] for r in deny if r"|xargs|" in r]
    assert own
    for line, denied in (
        ("echo $(git push x)", True),
        ("cd x && git push $(cat b)", True),
        ("A=1 B=$(x) fnox get K", True),
        ("if sudo doppler run $(x); then", True),
        ('bash -lc "git push $(cat b)"', True),
        ("timeout 5 git push $(cat b)", True),
        ("rg -n 'git push' $(git ls-files docs)", False),
        ('git commit -m "explain git push" $(x)', False),
    ):
        assert any(re.search(r, line) for r in own) == denied, line
    assert not [r for r in deny if r"\bsudo\s" in r]
    assert not [r for r in deny if r.endswith(r"\bgh\s+-R.*)")]
    # A Claude ask is a deny here, because nobody answers.
    assert "command(claude mcp add)" in deny
    # agy compares whole tokens, so a prefix ending in `=` would never match.
    assert "command(export GH_HOST=)" not in deny
    assert unexpressed == ["Bash(gh api*git/refs* -X*)", "Bash(export GH_HOST=*)"]
