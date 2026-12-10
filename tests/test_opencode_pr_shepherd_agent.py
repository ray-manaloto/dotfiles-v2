"""pr-shepherd OpenCode subagent: effective-permission contract.

OpenCode resolves `permissions` with findLast over `Wildcard.match`
(packages/core/src/permission/policy.ts `matchLast`/`evaluate`,
util/wildcard.ts): the LAST rule whose action and resource both match
wins, and unmatched requests default to `ask`. These tests mirror that
matcher exactly (backslash normalization, regex escaping, `*`/`?`, the
trailing ` .*` optionality, darwin case-insensitivity for path actions,
`ask` fallback) and assert EFFECTIVE verdicts for representative
commands — including the redirect and quoted-flag attacks: shell
redirects are denied after the allows, and raw `gh api` is denied
outright because quoting (`"-""X"`) defeats command-text globs. API
reads go through the sanctioned `gh:read` helper, whose argv validation
runs after shell parsing; those cases are asserted here too.

Stdlib only (plus importlib for the helper): the hk pytest step has no
YAML dependency guarantee.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSET = ROOT / "unix/home/.config/mise/assets/opencode/agents/pr-shepherd.md"
CONFIG = ROOT / "unix/home/.config/mise/config.toml"
HELPER = ROOT / "tasks/py/gh_read.py"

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
PATH_ACTIONS = {"read", "edit", "external_directory"}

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


def _wildcard_match(value: str, pattern: str, ignore_case: bool = False) -> bool:
    """Mirror util/wildcard.ts `match` (flag `s`, plus `i` when ignoreCase)."""
    value = value.replace("\\", "/")
    esc = pattern.replace("\\", "/")
    esc = re.sub(r"[.+^${}()|[\]\\]", lambda m: "\\" + m.group(0), esc)
    esc = esc.replace("*", ".*").replace("?", ".")
    if esc.endswith(" .*"):
        esc = esc[:-3] + "( .*)?"
    flags = re.S | (re.I if ignore_case else 0)
    return re.match("^" + esc + "$", value, flags) is not None


def _effective(perms, action, value):
    """policy.ts `evaluate`: findLast match wins; no match defaults to ask."""
    verdict = "ask"
    if action in PATH_ACTIONS:
        # ignoresCase: darwin/win32 volumes ignore case for path actions.
        ignore_case = sys.platform in ("darwin", "win32")
    else:
        ignore_case = sys.platform == "win32"
    for act, resource, effect in perms:
        if _wildcard_match(action, act, sys.platform == "win32") and _wildcard_match(
            value, resource, ignore_case
        ):
            verdict = effect
    return verdict


def _load_helper():
    spec = importlib.util.spec_from_file_location("gh_read", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
        "dotfiles-sanctioned gh:read repos/ray-manaloto/dotfiles-v2/pulls/5/comments",
        "dotfiles-sanctioned gh:reply --pr 5 --comment-id 9 "
        "--body-file .planning/reply.md",
        "dotfiles-sanctioned pr:finish-dry-run --pr 5 "
        "--sha 0123456789abcdef0123456789abcdef01234567 "
        '--no-new-proposals --reason "triage complete, no new proposals '
        'arise from these threads"',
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
        # Raw pr:finish in every form is denied (the dry-run glob spoof):
        # only the pr:finish-dry-run wrapper, which validates parsed argv
        # and appends --dry-run itself, may run.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        '--no-new-proposals --reason "triage complete, no new proposals '
        'arise from these threads" --dry-run',
        "mise run pr:finish --pr 5 --sha abc123deadbeef --dry-run",
        # Spoof: --dry-run inside a quoted --reason value (argparse dry_run
        # stays false); the wrapper allow must not match the raw form.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        '--no-new-proposals --reason "evidence gathered --dry-run"',
        # Spoof: --flag=value form smuggling a trailing --dry-run token.
        "dotfiles-sanctioned --slot pr:finish --pr 5 --sha abc123deadbeef "
        "--reason=x --dry-run",
        # Raw gh api is denied outright, including the quoted-flag attack
        # (`"-""X"` parses to -X after the glob has already matched text).
        "gh api repos/ray-manaloto/dotfiles-v2/pulls/5/comments",
        'gh api repos/o/r/pulls/5 "-""X" POST',
        "gh api repos/o/r/pulls/5 -F state=closed",
        "gh api repos/o/r/pulls/5/reviews -X POST",
        "gh api repos/o/r/pulls/5 --method POST",
        "gh api repos/o/r/issues/5/comments -f body=hi",
        "gh api repos/o/r/pulls/5 --input body.json",
        # Shell redirects write files even when the command itself is allowed.
        "gh pr view 1 > unix/home/.config/mise/config.toml",
        "gh pr view 5 >> notes.md",
        "gh pr checks 5 2>/dev/null",
        "gh pr diff 5 > /tmp/diff.patch",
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
    ]:
        assert _effective(perms, action, value) == "allow", (action, value)
    for action, value in [
        ("edit", "tasks/py/pr_finish.py"),
        ("edit", "unix/home/.config/mise/config.toml"),
        ("edit", "/Users/someone/notes.md"),
        # /tmp edit allows are unreachable (edit matches worktree-relative
        # paths), so they were removed; the catch-all deny governs.
        ("edit", "/tmp/reply.md"),
        ("edit", "/private/tmp/reply.md"),
        ("subagent", "general"),
    ]:
        assert _effective(perms, action, value) == "deny", (action, value)
    # policy.ts evaluate() fallback: no matching rule asks, never allows.
    assert _effective(perms, "webfetch", "https://example.com") == "ask"
    assert _effective(perms, "skill", "research-sweep") == "ask"
    if sys.platform == "darwin":
        # ignoresCase: darwin path actions match case-insensitively.
        assert _effective(perms, "edit", ".PLANNING/reply.md") == "allow"


def test_gh_read_helper_argv_validation():
    helper = _load_helper()
    ep = "repos/ray-manaloto/dotfiles-v2/pulls/5/comments"
    assert helper.build_argv([ep]) == [ep, "--method", "GET"]
    assert helper.build_argv([ep, "--jq", ".[].id"]) == [
        ep,
        "--method",
        "GET",
        "--jq",
        ".[].id",
    ]
    assert helper.build_argv(["/" + ep])[0] == "/" + ep

    def refused(argv):
        try:
            helper.build_argv(argv)
        except helper.Refused:
            return True
        return False

    for argv in [
        [],
        ["-X", "POST", ep],
        [ep, "-X", "POST"],  # the "-""X" attack, after shell parsing
        [ep, "-XPOST"],
        [ep, "--method", "POST"],
        [ep, "--method=POST"],
        [ep, "-f", "state=closed"],
        [ep, "-F", "state=closed"],
        [ep, "--field", "a=b"],
        [ep, "--raw-field", "a=b"],
        [ep, "--input", "body.json"],
        [ep, "--hostname", "evil.example"],
        ["repos/o/r/pulls/5"],
        ["repos/ray-manaloto/dotfiles-v2/../other"],
        ["--jq"],
        [ep, ep],
    ]:
        assert refused(argv), argv


def test_body_shepherd_loop():
    _keys, _scalars, _perms, body = _parts()
    for needle in (
        "gh pr list",
        "mergeStateStatus",
        "gh:read",
        "pr:finish-dry-run",
        "every page",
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
