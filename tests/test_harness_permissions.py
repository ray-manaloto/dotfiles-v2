"""Logic of tasks/py/harness_permissions.py: rule translation per harness, overlap, the harness models, the splice."""

from __future__ import annotations

import json

from tasks_py_loader import load_module

hp = load_module("harness_permissions")


def test_agy_prefix_only_for_trailing_wildcards_and_plain_words() -> None:
    assert hp.agy_prefix("Bash(gh secret*)") == "gh secret"
    assert hp.agy_prefix("Bash(gh pr view *)") == "gh pr view"
    assert hp.agy_prefix("Bash(git push)") == "git push"
    assert hp.agy_prefix("Bash(gh api*git/refs* -X*)") is None
    assert hp.agy_prefix("Bash(gh -* secret*)") is None
    assert hp.agy_prefix("Bash(HK=0 git push *)") is None
    assert hp.agy_prefix("Bash(*)") is None
    assert hp.agy_prefix("Read(~/x)") is None


def test_codex_pattern_is_a_literal_argv_prefix() -> None:
    assert hp.codex_pattern("Bash(git push *)") == ["git", "push"]
    assert hp.codex_pattern("Bash(gh release create*)") == ["gh", "release", "create"]
    assert hp.codex_pattern("Bash(mise run gate:slot -- git*)") == [
        "mise",
        "run",
        "gate:slot",
        "--",
        "git",
    ]
    assert hp.codex_pattern("Bash(git -* push*)") is None
    assert hp.codex_pattern("Bash(gh issue create *--body-file*)") is None
    assert hp.codex_pattern("Bash(\\git push*)") is None


def test_opencode_resources() -> None:
    assert hp.opencode_resource("Bash(git -* push*)") == "shell:git -* push*"
    assert (
        hp.opencode_resource("Read(~/.config/fnox/**/*.age)")
        == "read:*/.config/fnox/*.age"
    )
    assert hp.opencode_resource("Edit(~/.local/bin/x)") == "edit:*/.local/bin/x"
    assert hp.opencode_resource("mcp__clion__*") is None


def test_globs_intersect() -> None:
    assert hp.globs_intersect("gh api repos/*", "gh api * -X*")
    assert hp.globs_intersect("a*", "*b")
    assert not hp.globs_intersect("gh pr view", "gh pr merge*")
    assert not hp.globs_intersect("abc", "abx")


def test_overlap_respects_gh_verbs_and_named_commands() -> None:
    # A different gh verb of the same noun never overlaps, whatever the wildcard between them.
    assert not hp.overlaps("gh pr view", "Bash(gh pr * merge*--admin*)")
    assert hp.overlaps("gh issue create", "Bash(gh issue create *--body-file*)")
    assert hp.overlaps("gh api repos/", "Bash(gh api * -X*)")
    # A leading-wildcard rule concerns only allows that name one of its words.
    assert not hp.overlaps("hc read", "Bash(*container:sync*--target all*)")
    assert hp.overlaps(
        "mise run container:sync --target pc --sha",
        "Bash(*container:sync*--target all*)",
    )


def test_render_agy_keeps_carve_outs_and_renders_asks() -> None:
    perms = {
        "allow": [
            "Bash(gh pr view *)",
            "Bash(gh issue create *)",
            "Bash(git diff)",
            "Bash(~/.local/bin/dotfiles-sanctioned *)",
        ],
        "ask": [
            "Bash(gh issue create *--body-file*)",
            "Bash(claude mcp add *)",
            "Bash(~/.local/bin/dotfiles-sanctioned * ::: *)",
        ],
        "deny": ["Bash(gh secret*)", "Bash(gh pr * merge*--admin*)"],
    }
    rules = hp.render_agy(perms)
    assert "command(gh pr view)" in rules["allow"]
    assert (
        "command(gh issue create)" not in rules["allow"]
    )  # agy cannot keep the --body-file ask
    assert (
        "command(git diff)" in rules["allow"]
    )  # from AGY_ONLY_ALLOW, not the exact Claude rule
    assert (
        "command(~/.local/bin/dotfiles-sanctioned)" in rules["allow"]
    )  # the launcher refuses `:::` itself
    assert rules["ask"] == ["command(claude mcp add)"]
    assert "command(gh secret)" in rules["deny"]
    assert r"command(regex:.*\bgh\s+secret.*)" in rules["deny"]


def test_agy_verdict_model() -> None:
    rules = {
        "allow": ["command(gh pr view)"],
        "ask": ["command(claude mcp add)"],
        "deny": ["command(git push)", r"command(regex:.*\bgit\s+push.*)"],
    }
    assert hp.agy_verdict(rules, "gh pr view 1") == "allow"
    assert (
        hp.agy_verdict(rules, "GH_HOST=x gh pr view 1") == "allow"
    )  # agy strips the assignment
    assert hp.agy_verdict(rules, "gh pr view 1 && git push") == "deny"
    assert hp.agy_verdict(rules, "gh pr view 1 && ls") == "free"
    assert hp.agy_verdict(rules, "claude mcp add x") == "ask"
    assert hp.agy_verdict(rules, "echo $(git push)") == "deny"  # raw-line regex
    assert (
        hp.agy_verdict(rules, "echo $(gh pr view 1)") == "free"
    )  # prefixes are off on hidden execution


def test_codex_model_most_restrictive_per_segment() -> None:
    rules = hp.load_codex_rules(
        [
            'prefix_rule(pattern = ["git", ["status", "log"]], decision = "allow")\n'
            'prefix_rule(pattern = ["git", "push"], decision = "forbidden")\n'
            'prefix_rule(pattern = ["gh", "pr"], decision = "prompt")\n'
        ]
    )
    assert hp.codex_verdict(rules, "git status") == "run"
    assert hp.codex_verdict(rules, "git status && git push origin x") == "deny"
    assert (
        hp.codex_verdict(rules, "gh pr view 1") == "deny"
    )  # prompt cannot be answered under approval never
    assert hp.codex_verdict(rules, "git -C /x push") == "run"


def test_opencode_model() -> None:
    policies = [
        {"action": "tool.use", "resource": "shell:git push *", "effect": "deny"}
    ]
    assert (
        hp.opencode_verdict(policies, "git push") == "deny"
    )  # a trailing ` *` matches the bare command
    assert hp.opencode_verdict(policies, "ls && git push origin x") == "deny"
    assert hp.opencode_verdict(policies, "git pushx") == "run"


def test_expectations_follow_the_owner_ruling() -> None:
    for harness in ("codex", "opencode"):
        assert hp.EXPECT[harness]["ask"] == {"deny"}
        assert hp.EXPECT[harness]["free"] == {"run"}
    assert hp.EXPECT["agy"]["ask"] == {"ask", "deny"}


def test_splice_opencode_is_idempotent_and_keeps_the_rest() -> None:
    text = '{\n  "model": "x",\n  "share": { "a": 1 }\n}\n'
    perms = [{"action": "shell", "resource": "*", "effect": "allow"}]
    pols = [{"action": "tool.use", "resource": "shell:git push *", "effect": "deny"}]
    once = hp.splice_opencode(text, perms, pols)
    assert once.startswith(
        '{\n  "model": "x",\n  "share": { "a": 1 },\n  "permissions": '
    )
    assert hp.splice_opencode(once, perms, pols) == once
    assert json.loads(once)["policies"] == pols


def test_dump_matches_the_repo_hand_style() -> None:
    assert (
        hp._dump({"a": ["x", "y"], "b": {"c": 1}})
        == '{\n  "a": ["x", "y"],\n  "b": {\n    "c": 1\n  }\n}\n'
    )
    assert hp._dump({"b": {"c": 1}}, inline_objects=True) == '{\n  "b": { "c": 1 }\n}\n'


def test_herdr_allow_renders_because_the_hook_holds_the_push_rule() -> None:
    perms = {
        "allow": ["Bash(herdr-app *)", "Bash(hc *)"],
        "ask": [],
        "deny": ["Bash(herdr-app *git*push*)", "Bash(herdr-app *--no-verify*)"],
    }
    rules = hp.render_agy(perms)
    assert "command(herdr-app)" in rules["allow"]
    assert "command(hc)" in rules["allow"]
    push = 'herdr-app do tab.new --argv \'["git","push"]\''
    assert (
        hp.agy_verdict(rules, push) == "deny"
    )  # the PreToolUse hook, not a command rule
    assert hp.agy_verdict(rules, "herdr-app do tab.new --argv '[\"codex\"]'") == "allow"
    assert hp.codex_verdict([], push) == "deny"
