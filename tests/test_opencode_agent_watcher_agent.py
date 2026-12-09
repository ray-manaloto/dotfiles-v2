"""agent-watcher OpenCode subagent: guard the managed V2 agent contract.

The asset renders to `~/.config/opencode/agents/agent-watcher.md` via the
[dotfiles] copy entry in config.toml. Permissions resolve last-match-wins,
so this test replays representative commands through that resolver instead
of only checking that patterns exist somewhere in the list. The concrete
`model:` is a deployment-time default (re-rendered from
`mise run models:pick --role watcher` once that lands); the pairing rule
itself lives in the task's `--model auto` selection (docs/agent-watcher.md).
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "unix/home/.config/mise/assets/opencode/agents/agent-watcher.md"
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
def test_v2_frontmatter() -> None:
    scalars, _perms, body = _parts()
    assert scalars["mode"] == "subagent"
    assert scalars["model"].strip('"') == "opencode/subq-savant-1.4-free#max"
    assert scalars["steps"] == "20"
    for key in LEGACY:
        assert key not in scalars, f"V2 forbids legacy field {key!r}"
    assert "NEVER" in body
    # Model choice is deployment-time (models:pick), never a hardcoded family.
    assert "mise run models:pick --role watcher" in body
    assert "--model auto" in body


# altitude-ok: config render entry is part of the agent contract under test
def test_render_entry() -> None:
    config = CONFIG.read_text(encoding="utf-8")
    assert '"~/.config/opencode/agents/agent-watcher.md"' in config
    assert 'source = "assets/opencode/agents/agent-watcher.md"' in config
    entry = next(
        ln
        for ln in config.splitlines()
        if '"~/.config/opencode/agents/agent-watcher.md"' in ln
    )
    assert 'permissions = "0600"' in entry and 'mode = "copy"' in entry


def test_permission_resolver() -> None:
    _scalars, perms, _body = _parts()
    for command in (
        "mise run watcher:run --session ses_x --model auto --once --dry-run",
        "mise run watcher:run --session ses_x --model auto --once",
    ):
        assert _resolve(perms, "shell", command) == "allow", command
    for command in (
        "mise run watcher:run --session ses_x --model auto",
        "mise run watcher:run --session ses_x --model opus --once",
        "mise run watcher:run --session ses_x --once --dry-run --json",
        # Mid-command smuggled flags: trailing denies after the allows
        # (last-match-wins) plus the ses_* shape must deny these.
        "mise run watcher:run --session ses_x --state /tmp/victim --model auto --once",
        "mise run watcher:run --session ses_x --worktree / --model auto --once",
        "mise run watcher:run --session ses_x --interval 1s --model auto --once",
        "mise run watcher:run --session ses_x --max-corrections 20 --model auto --once",
        "mise run watcher:run --session ses_x --model auto --once --state /tmp/victim",
        "mise run watcher:run --session ses_x --model auto --once --dry-run --worktree /",
        "mise run watcher:run --session other --model auto --once",
        "opencode api post /api/session/ses_x/prompt --data {}",
        "opencode api get /api/session/ses_x/message",
        "git push origin wt/a",
        "gh pr merge 1",
        "mise run pr:ship --title x",
        "mise run pr:finish --pr 1 --sha abc",
        "mise run deps:bulk --apply",
        "rm -rf /tmp/x",
    ):
        assert _resolve(perms, "shell", command) == "deny", command
    assert _resolve(perms, "edit", ".planning/x/task_plan.md") == "deny"
    assert _resolve(perms, "subagent", "anything") == "deny"
    assert _resolve(perms, "read", "any/file.md") == "allow"
    # Env/secret files stay ask-gated despite the broad read allow.
    for resource in (".env", "config/.env", ".env.local", "secrets/.env.local"):
        assert _resolve(perms, "read", resource) == "deny", resource
    assert _resolve(perms, "glob", "src/.env") == "deny"
    assert _resolve(perms, "grep", ".env") == "deny"
    # Catch-all deny is FIRST: unnamed actions stay denied, named allows win.
    assert perms[0] == ("*", "*", "deny")
    assert _resolve(perms, "webfetch", "https://example.invalid") == "deny"
    assert _resolve(perms, "websearch", "query") == "deny"
    # Trailing denies + task-side path validation close the mid-command
    # smuggle (attack strings above deny); the body forbids extra flags
    # outright as belt-and-braces.
    _scalars, _perms, body = _parts()
    normalized = " ".join(body.split())
    assert "must not add flags" in normalized
    assert "task itself also refuses" in normalized
    assert "never compound commands" in body
