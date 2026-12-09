"""worktree-sentinel OpenCode subagent: guard the managed V2 agent contract.

The asset renders to `~/.config/opencode/agents/worktree-sentinel.md` via the
[dotfiles] copy entry in config.toml. Permissions resolve last-match-wins, so
this test replays representative commands through that resolver instead of
only checking that patterns exist somewhere in the list.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "unix/home/.config/mise/assets/opencode/agents/worktree-sentinel.md"
CONFIG = ROOT / "unix/home/.config/mise/config.toml"
LEGACY = (
    "temperature",
    "top_p",
    "prompt",
    "permission",
    "tools",
    "disable",
    "maxSteps",
)
_PERM = re.compile(
    r"-\s+action:\s*(\S+)\s+resource:\s*\"([^\"]*)\"\s+effect:\s*(\w+)", re.S
)


def _parts():
    text = ASSET.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "agent markdown must open with frontmatter"
    front, body = text[4:].split("\n---\n", 1)
    scalars = dict(re.findall(r"^([A-Za-z_]+):\s*(.+)$", front, re.M))
    perms = [(a.strip('"'), r, e) for a, r, e in _PERM.findall(front)]
    assert perms, "frontmatter must carry an ordered permissions list"
    return scalars, perms, body


def _resolve(perms, action: str, resource: str) -> str:
    """findLast semantics: the last matching rule for (action, resource) wins."""
    effect = "deny"
    for act, pattern, eff in perms:
        if fnmatch.fnmatchcase(action, act) and fnmatch.fnmatchcase(resource, pattern):
            effect = eff
    return effect


# altitude-ok: contract facts about the managed asset live here because the permission resolver is logic in this test
def test_v2_frontmatter():
    scalars, _perms, body = _parts()
    assert scalars["mode"] == "subagent"
    assert scalars["model"].strip('"') == "opencode/muse-ember-1.1-free#max"
    assert scalars["steps"] == "15"
    for key in LEGACY:
        assert key not in scalars, f"V2 forbids legacy field {key!r}"
    assert "NEVER edit files" in body


# altitude-ok: config render entry is part of the agent contract under test
def test_render_entry_and_cron():
    config = CONFIG.read_text(encoding="utf-8")
    assert '"~/.config/opencode/agents/worktree-sentinel.md"' in config
    assert 'source = "assets/opencode/agents/worktree-sentinel.md"' in config
    entry = next(
        ln
        for ln in config.splitlines()
        if '"~/.config/opencode/agents/worktree-sentinel.md"' in ln
    )
    assert 'permissions = "0600"' in entry and 'mode = "copy"' in entry
    pitchfork = (ROOT / "unix/home/.config/pitchfork/config.toml").read_text(
        encoding="utf-8"
    )
    assert "[daemons.sentinel-scan]" in pitchfork
    assert "sentinel:scan --notify" in pitchfork
    assert '"0 */15 * * * *"' in pitchfork


def test_permission_resolver():
    _scalars, perms, _body = _parts()
    for command in (
        "mise run sentinel:scan --notify",
        "mise run sentinel:scan --dry-run",
        "git worktree list --porcelain",
        "git -C /tmp/wt status --porcelain",
    ):
        assert _resolve(perms, "shell", command) == "allow", command
    for command in (
        "mise run sentinel:scan --state /tmp/x --notify",
        "mise run sentinel:scan --repo /elsewhere",
        "git push origin wt/a",
        "gh pr merge 1",
        "mise run pr:ship --title x",
        "mise run pr:finish --pr 1 --sha abc",
        "rm -rf /tmp/x",
    ):
        assert _resolve(perms, "shell", command) == "deny", command
    assert _resolve(perms, "edit", ".planning/x/task_plan.md") == "deny"
    assert _resolve(perms, "subagent", "anything") == "deny"
    assert _resolve(perms, "read", "any/file.md") == "allow"
    # Catch-all deny is FIRST: unnamed actions stay denied, named allows win.
    assert perms[0] == ("*", "*", "deny")
    assert _resolve(perms, "webfetch", "https://example.invalid") == "deny"
    assert _resolve(perms, "websearch", "query") == "deny"
    # Compound commands are a documented residual (prefix globs cannot see
    # past the first command); the asset body forbids them outright.
    _scalars, _perms, body = _parts()
    assert "never compound commands" in body
