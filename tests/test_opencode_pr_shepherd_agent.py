"""pr-shepherd OpenCode subagent: guard the managed V2 agent contract.

The asset is the source `mise dot apply` renders to
`~/.config/opencode/agents/pr-shepherd.md` (a copy entry in config.toml
[dotfiles]). OpenCode V2 forbids the legacy frontmatter fields, so this
test fails if one creeps back, if the ordered permission list loses a
deny, or if the shepherd loop in the body is edited away. Stdlib only:
the hk pytest step runs without a YAML dependency guarantee.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "unix/home/.config/mise/assets/opencode/agents/pr-shepherd.md"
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
    perms = [
        (action, resource, effect) for action, resource, effect in _PERM.findall(front)
    ]
    assert perms, "frontmatter must carry an ordered permissions list"
    return scalars, perms, body


def test_v2_frontmatter_scalars():
    scalars, _perms, _body = _parts()
    assert scalars["description"].strip('"') == (
        "Owns PR progression: triages bot/OpenAI review comments with "
        "evidence, runs pr:finish dry-runs, and prepares READY PRs; "
        "never merges."
    )
    assert scalars["mode"] == "subagent"
    assert scalars["model"].strip('"') == "opencode/subq-savant-1.4-free#max"
    assert scalars["steps"] == "40"


def test_no_legacy_v1_fields():
    scalars, _perms, _body = _parts()
    for key in LEGACY:
        assert key not in scalars, f"V2 forbids legacy field {key!r}"


def test_permission_ordering_denies_and_catchalls():
    _scalars, perms, _body = _parts()
    shell = [(r, e) for a, r, e in perms if a == "shell"]
    for pattern in (
        "gh pr view *",
        "gh pr checks *",
        "gh pr diff *",
        "gh api repos/*",
        "dotfiles-sanctioned gh:reply *",
        "dotfiles-sanctioned --slot pr:finish * --dry-run*",
    ):
        assert (pattern, "allow") in shell, pattern
    for pattern in (
        "git push*",
        "gh pr merge*",
        "gh pr close*",
        "deps:bulk --apply*",
        "pr:finish *",
        "pr:ship*",
        "gh api *-X POST*",
        "gh api *-X DELETE*",
        "gh api *-X PATCH*",
        "gh api *-X PUT*",
        "gh api *--input*",
    ):
        assert (pattern, "deny") in shell, pattern
    subagent = [(r, e) for a, r, e in perms if a == "subagent"]
    assert subagent == [("*", "deny")], "no nested subagents"
    edits = [(r, e) for a, r, e in perms if a == "edit"]
    assert edits == [
        (".planning/**", "allow"),
        ("/private/var/folders/*/T/opencode/**", "allow"),
        ("*", "deny"),
    ]
    # Last match wins: the catch-all denies must close the list.
    assert perms[-2:] == [("edit", "*", "deny"), ("shell", "*", "deny")]


def test_body_shepherd_loop():
    _scalars, _perms, body = _parts()
    for needle in (
        "gh pr list",
        "mergeStateStatus",
        "gh:reply",
        "--body-file",
        "1200",
        "--dry-run",
        "gate blockers",
        "next action",
        "untrusted",
    ):
        assert needle in body, needle
    assert "NEVER merge or push" in body


def test_render_entry_in_config_toml():
    config = CONFIG.read_text(encoding="utf-8")
    assert (
        '"~/.config/opencode/agents/pr-shepherd.md" = '
        '{ source = "assets/opencode/agents/pr-shepherd.md", mode = "copy"'
    ) in config
