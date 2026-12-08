"""pr-shepherd OpenCode subagent: effective-permission contract.

OpenCode resolves `permissions` with findLast: the LAST rule whose action
matches and whose resource glob matches the command/path wins
(https://opencode.ai/docs/agents: "The last matching rule wins, so put
broad rules before exceptions"). These tests therefore never assert mere
presence of allow/deny pairs; they run a tiny last-match-wins resolver
over the frontmatter rules and assert the EFFECTIVE verdict for
representative commands, including the quoted-`--dry-run` and
`--flag=value` spoofs the globs must still refuse.

Stdlib only: the hk pytest step has no YAML dependency guarantee.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "unix/home/.config/mise/assets/opencode/agents/pr-shepherd.md"
CONFIG = ROOT / "unix/home/.config/mise/config.toml"

# Documented V2 agent fields (docs/agents.md options + name). Anything
# outside this set is a legacy or invented key and fails closed here.
V2_KEYS = {
    "name",
    "description",
    "mode",
    "model",
    "permissions",
    "steps",
    "hidden",
    "color",
    "disabled",
    "request",
}
EXPECTED_KEYS = {"description", "mode", "model", "permissions", "steps"}

_PERM = re.compile(
    r"-\s+action:\s*(\S+)\s+resource:\s*\"([^\"]*)\"\s+effect:\s*(\w+)", re.S
)


def _parts():
    text = ASSET.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "agent markdown must open with frontmatter"
    front, body = text[4:].split("\n---\n", 1)
    keys = set(re.findall(r"^([A-Za-z_]+):", front, re.M))
    scalars = dict(re.findall(r"^([A-Za-z_]+):\s*(.+)$", front, re.M))
    perms = [
        (action, resource, effect) for action, resource, effect in _PERM.findall(front)
    ]
    assert perms, "frontmatter must carry an ordered permissions list"
    return keys, scalars, perms, body


def _effective(perms, action, value):
    """findLast resolution: last matching rule wins; default deny."""
    verdict = "deny"
    for act, resource, effect in perms:
        if act == action and fnmatch.fnmatchcase(value, resource):
            verdict = effect
    return verdict


def test_v2_key_allowlist():
    keys, _scalars, _perms, _body = _parts()
    assert keys <= V2_KEYS, f"non-V2 frontmatter keys: {keys - V2_KEYS}"
    assert keys == EXPECTED_KEYS


def test_v2_frontmatter_scalars():
    _keys, scalars, _perms, _body = _parts()
    assert scalars["description"].strip('"') == (
        "Owns PR progression: triages bot/OpenAI review comments with "
        "evidence, runs pr:finish dry-runs, and prepares READY PRs; "
        "never merges."
    )
    assert scalars["mode"] == "subagent"
    assert scalars["model"].strip('"') == "opencode/subq-savant-1.4-free#max"
    assert scalars["steps"] == "40"


def test_effective_shell_allows():
    _keys, _scalars, perms, _body = _parts()
    allowed = [
        "gh pr list --state open --json number,headRefName",
        "gh pr view 5 --json state,mergeStateStatus",
        "gh pr checks 5",
        "gh pr diff 5",
        "gh api repos/ray-manaloto/dotfiles-v2/pulls/5/comments",
        "dotfiles-sanctioned gh:reply --pr 5 --comment-id 9 "
        "--body-file .planning/reply.md",
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        '--no-new-proposals --reason "triage complete, no new proposals '
        'arise from these threads" --dry-run',
    ]
    for command in allowed:
        assert _effective(perms, "shell", command) == "allow", command


def test_effective_shell_denies():
    _keys, _scalars, perms, _body = _parts()
    denied = [
        "git push origin wt/pr-shepherd-agent",
        "gh pr merge 5",
        "gh pr close 5",
        "mise run pr:ship --pr 5",
        "mise run pr:finish --pr 5 --sha abc123deadbeef",
        "mise run deps:bulk --apply",
        # Non-dry-run through the sanctioned wrapper.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        '--no-new-proposals --reason "triage complete, no new proposals '
        'arise from these threads"',
        # Spoof: --dry-run inside a quoted --reason value (argparse dry_run
        # stays false); the exact-end allow must not match.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        '--no-new-proposals --reason "evidence gathered --dry-run"',
        # Spoof: --flag=value form smuggling a trailing --dry-run token.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        "--reason=x --dry-run",
        # gh api write forms, incl. implicit POST.
        "gh api repos/o/r/pulls/5 -F state=closed",
        "gh api repos/o/r/pulls/5/reviews -X POST",
        "gh api repos/o/r/pulls/5 --method POST",
        "gh api repos/o/r/issues/5/comments -f body=hi",
        "gh api repos/o/r/pulls/5 --input body.json",
    ]
    for command in denied:
        assert _effective(perms, "shell", command) == "deny", command


def test_effective_edit_and_discovery():
    _keys, _scalars, perms, _body = _parts()
    for action, value in [
        ("read", "tasks/py/pr_finish.py"),
        ("glob", "tasks/**/*.py"),
        ("grep", "pr:finish"),
        ("edit", ".planning/2026-12-08-pr-shepherd-agent/reply.md"),
        ("edit", "/tmp/reply.md"),
        ("edit", "/private/tmp/reply.md"),
    ]:
        assert _effective(perms, action, value) == "allow", (action, value)
    for action, value in [
        ("edit", "tasks/py/pr_finish.py"),
        ("edit", "unix/home/.config/mise/config.toml"),
        ("edit", "/Users/someone/notes.md"),
        ("subagent", "general"),
        ("webfetch", "https://example.com"),
    ]:
        assert _effective(perms, action, value) == "deny", (action, value)


def test_body_shepherd_loop():
    _keys, _scalars, _perms, body = _parts()
    for needle in (
        "gh pr list",
        "mergeStateStatus",
        "gh:reply",
        "--body-file",
        ".planning/",
        "1200",
        "--pr <n>",
        "--sha <head-sha>",
        "--no-new-proposals",
        "--reason",
        "--dry-run",
        "gate blockers",
        "next action",
        "untrusted",
    ):
        assert needle in body, needle
    assert "NEVER merge or push" in body


def test_render_entry_and_file_mode():
    config = CONFIG.read_text(encoding="utf-8")
    line = next(ln for ln in config.splitlines() if "agents/pr-shepherd.md" in ln)
    assert '"~/.config/opencode/agents/pr-shepherd.md"' in line
    assert 'source = "assets/opencode/agents/pr-shepherd.md"' in line
    assert 'mode = "copy"' in line
    assert 'permissions = "0600"' in line
