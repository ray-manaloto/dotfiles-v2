"""The Savant agent check, and the canary facts that a doctor check reads from its fixture tree."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]


def _doctor() -> Any:
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO / "tasks" / "py" / "doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_canary_facts_only_reads_the_fixture_tree(
    tmp_path: Path, monkeypatch: Any
) -> None:
    doctor = _doctor()
    tree = tmp_path / "tests/fixtures/doctor-canaries/demo/tree"
    tree.mkdir(parents=True)
    (tree / "facts.json").write_text('{"a": 1}', encoding="utf-8")
    monkeypatch.setenv("DOTFILES_DOCTOR_CANARY", "1")
    assert doctor._canary_facts(tree, "facts.json") == (True, {"a": 1})
    assert doctor._canary_facts(tree, "missing.json") == (True, None)
    monkeypatch.delenv("DOTFILES_DOCTOR_CANARY")
    assert doctor._canary_facts(tree, "facts.json") == (False, None)


# --- manifest shape guards ---


# --- savant agent sync entries ([dotfiles] / [dotfile_groups.*.entries]) ---

_SAVANT_AGENT = """---
mode: subagent
model: opencode/subq-savant-1.4-free#max
permissions:
  - { action: "edit", resource: "*", effect: "deny" }
  - { action: "subagent", resource: "*", effect: "deny" }
  - { action: "question", resource: "*", effect: "deny" }
  - { action: "shell", resource: "*", effect: "deny" }
  - { action: "read", resource: "*", effect: "allow" }
  - { action: "grep", resource: "*", effect: "allow" }
  - { action: "glob", resource: "*", effect: "allow" }
  - { action: "webfetch", resource: "*", effect: "allow" }
  - { action: "websearch", resource: "*", effect: "allow" }
  - { action: "skill", resource: "*", effect: "allow" }
  - { action: "external_directory", resource: "~/.agents/**", effect: "allow" }
---
"""

_SAVANT_SYNC_CFG = """[dotfiles]
"~/.config/opencode/agents/savant.md" = { main_checkout = true }

[dotfile_groups.agents-skills.entries]
"~/.agents/skills/opencode-savant-review" = { source = "opencode-savant-review", mode = "symlink" }
"""


def _savant_repo(tmp_path: Path, cfg_text: str) -> Path:
    agent = tmp_path / "unix/home/.config/opencode/agents/savant.md"
    agent.parent.mkdir(parents=True)
    agent.write_text(_SAVANT_AGENT, encoding="utf-8")
    skill = tmp_path / "unix/home/.agents/skills/opencode-savant-review"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: opencode-savant-review\n---\n", encoding="utf-8"
    )
    (skill / "scripts/run_savant.py").write_text("", encoding="utf-8")
    (tmp_path / "unix/home/.config/mise").mkdir(parents=True, exist_ok=True)
    (tmp_path / "unix/home/.config/mise/config.toml").write_text(
        cfg_text, encoding="utf-8"
    )
    return tmp_path


def _savant_errors(tmp_path: Path, monkeypatch: Any, cfg_text: str) -> list[str]:
    monkeypatch.setenv("CI", "1")  # skip live probes; repo facts only
    errors, _, _ = _doctor().check_savant_agent(_savant_repo(tmp_path, cfg_text))
    return errors


def test_savant_agent_sync_entries_in_sync_tables_pass(
    tmp_path: Path, monkeypatch: Any
) -> None:
    assert _savant_errors(tmp_path, monkeypatch, _SAVANT_SYNC_CFG) == []


def test_savant_agent_commented_out_sync_entries_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg = """[dotfiles]
# "~/.config/opencode/agents/savant.md" = { main_checkout = true }

[dotfile_groups.agents-skills.entries]
# "~/.agents/skills/opencode-savant-review" = { source = "opencode-savant-review", mode = "symlink" }
"""
    errors = _savant_errors(tmp_path, monkeypatch, cfg)
    assert len(errors) == 2
    assert all("missing sync entry" in error for error in errors)


def test_savant_agent_sync_entries_under_wrong_table_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg = """[tools]
"~/.config/opencode/agents/savant.md" = "latest"
"~/.agents/skills/opencode-savant-review" = "latest"
"""
    errors = _savant_errors(tmp_path, monkeypatch, cfg)
    assert len(errors) == 2
    assert all("missing sync entry" in error for error in errors)


def test_savant_agent_retired_sync_entry_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cfg = _SAVANT_SYNC_CFG + (
        '"~/.agents/skills/herdr-opencode-savant" = { source = "herdr-opencode-savant" }\n'
    )
    errors = _savant_errors(tmp_path, monkeypatch, cfg)
    assert len(errors) == 1
    assert "retired herdr-opencode-savant" in errors[0]


def test_savant_agent_malformed_config_toml_is_an_error_not_a_crash(
    tmp_path: Path, monkeypatch: Any
) -> None:
    errors = _savant_errors(tmp_path, monkeypatch, "[dotfiles\n")
    assert len(errors) == 1
    assert "unix/home/.config/mise/config.toml" in errors[0]
    assert "TOML" in errors[0]


def _savant_agent_errors(
    tmp_path: Path,
    monkeypatch: Any,
    agent_text: str,
    *,
    yaml_importable: bool = True,
) -> list[str]:
    monkeypatch.setenv("CI", "1")  # skip live probes; repo facts only
    if not yaml_importable:
        # Equivalent to PyYAML missing from the interpreter: `import yaml`
        # raises ImportError when sys.modules holds None.
        monkeypatch.setitem(sys.modules, "yaml", None)
    repo = _savant_repo(tmp_path, _SAVANT_SYNC_CFG)
    (repo / "unix/home/.config/opencode/agents/savant.md").write_text(
        agent_text, encoding="utf-8"
    )
    errors, _, _ = _doctor().check_savant_agent(repo)
    return errors


def test_savant_agent_real_frontmatter_passes(tmp_path: Path, monkeypatch: Any) -> None:
    assert _savant_agent_errors(tmp_path, monkeypatch, _SAVANT_AGENT) == []


def test_savant_agent_commented_out_mode_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace("mode: subagent", "# mode: subagent")
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "mode must be subagent" in errors[0]


def test_savant_agent_commented_out_model_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace(
        "model: opencode/subq-savant-1.4-free#max",
        "# model: opencode/subq-savant-1.4-free#max",
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "model must pin" in errors[0]


def test_savant_agent_model_with_extra_suffix_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Exact pin equality: a longer variant id must not pass on the #max prefix.
    agent = _SAVANT_AGENT.replace("#max", "#max-extra")
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "model must pin" in errors[0]


def test_savant_agent_pin_text_only_in_description_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace(
        "mode: subagent\nmodel: opencode/subq-savant-1.4-free#max\n",
        'description: "mode: subagent model: opencode/subq-savant-1.4-free#max"\n',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 2
    assert any("mode must be subagent" in error for error in errors)
    assert any("model must pin" in error for error in errors)


def test_savant_agent_commented_out_permission_deny_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Issue #767 item 3: a commented-out permission line must not satisfy the
    # exact contract (structural parse, never a substring search).
    agent = _SAVANT_AGENT.replace(
        '  - { action: "edit", resource: "*", effect: "deny" }',
        '  # - { action: "edit", resource: "*", effect: "deny" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "missing permission rule" in errors[0]
    assert "'edit'" in errors[0]


def test_savant_agent_settings_inside_block_scalar_description_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # PR #761 F1: a block scalar's continuation lines are description text,
    # not top-level settings; OpenCode never receives them as mode/model or
    # permissions, so they must not satisfy the check.
    agent = """---
description: |
  mode: subagent
  model: opencode/subq-savant-1.4-free#max
  permissions:
    - { action: "edit", resource: "*", effect: "deny" }
    - { action: "shell", resource: "*", effect: "deny" }
    - { action: "subagent", resource: "*", effect: "deny" }
---
"""
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 3  # mode, model and one permission-contract diff
    assert any("mode must be subagent" in error for error in errors)
    assert any("model must pin" in error for error in errors)
    assert any("missing permission rule" in error for error in errors)


def test_savant_agent_settings_inside_folded_block_scalar_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = """---
description: >-
  mode: subagent
  model: opencode/subq-savant-1.4-free#max
---
"""
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 3  # mode, model and one permission-contract diff
    assert any("mode must be subagent" in error for error in errors)
    assert any("model must pin" in error for error in errors)


def test_savant_agent_nested_mapping_settings_do_not_count(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Indented keys belong to a nested mapping, not the frontmatter root.
    agent = """---
metadata:
  mode: subagent
  model: opencode/subq-savant-1.4-free#max
  permissions:
    - { action: "edit", resource: "*", effect: "deny" }
    - { action: "shell", resource: "*", effect: "deny" }
    - { action: "subagent", resource: "*", effect: "deny" }
---
"""
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 3


def test_savant_agent_top_level_settings_after_block_scalar_still_count(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Control: the block scalar ends at the dedent, so real top-level entries
    # after it are still parsed.
    agent = """---
description: |
  advisory reviewer
  mode: subagent is only mentioned here
mode: subagent
model: opencode/subq-savant-1.4-free#max
permissions:
  - { action: "edit", resource: "*", effect: "deny" }
  - { action: "subagent", resource: "*", effect: "deny" }
  - { action: "question", resource: "*", effect: "deny" }
  - { action: "shell", resource: "*", effect: "deny" }
  - { action: "read", resource: "*", effect: "allow" }
  - { action: "grep", resource: "*", effect: "allow" }
  - { action: "glob", resource: "*", effect: "allow" }
  - { action: "webfetch", resource: "*", effect: "allow" }
  - { action: "websearch", resource: "*", effect: "allow" }
  - { action: "skill", resource: "*", effect: "allow" }
  - { action: "external_directory", resource: "~/.agents/**", effect: "allow" }
---
"""
    assert _savant_agent_errors(tmp_path, monkeypatch, agent) == []


def test_savant_agent_extra_allow_after_catch_all_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # F1: overlapping globs (allow src/* then deny src/?) still leave
    # src/main.py allowed; the exact contract rejects any extra rule.
    agent = _SAVANT_AGENT.replace(
        '  - { action: "edit", resource: "*", effect: "deny" }',
        '  - { action: "edit", resource: "*", effect: "deny" }\n'
        '  - { action: "edit", resource: "src/*", effect: "allow" }\n'
        '  - { action: "edit", resource: "src/?", effect: "deny" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "unexpected permission rule" in errors[0]
    assert "'edit', 'src/*', 'allow'" in errors[0]


def test_savant_agent_missing_deny_fails(tmp_path: Path, monkeypatch: Any) -> None:
    agent = _SAVANT_AGENT.replace(
        '  - { action: "shell", resource: "*", effect: "deny" }\n', ""
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "missing permission rule" in errors[0]
    assert "'shell'" in errors[0]


def test_savant_agent_reordered_permissions_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Order is semantic under last-match-wins, so the contract compares it.
    agent = _SAVANT_AGENT.replace(
        '  - { action: "read", resource: "*", effect: "allow" }\n'
        '  - { action: "grep", resource: "*", effect: "allow" }',
        '  - { action: "grep", resource: "*", effect: "allow" }\n'
        '  - { action: "read", resource: "*", effect: "allow" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 2  # a move shows as one unexpected and one missing rule
    assert any("unexpected permission rule" in error for error in errors)
    assert any("missing permission rule" in error for error in errors)
    assert all("grep" in error for error in errors)


def test_savant_agent_changed_effect_fails(tmp_path: Path, monkeypatch: Any) -> None:
    agent = _SAVANT_AGENT.replace(
        '  - { action: "edit", resource: "*", effect: "deny" }',
        '  - { action: "edit", resource: "*", effect: "allow" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "changed permission rule" in errors[0]
    assert "'allow'" in errors[0]


def test_savant_agent_changed_resource_fails(tmp_path: Path, monkeypatch: Any) -> None:
    agent = _SAVANT_AGENT.replace(
        '  - { action: "edit", resource: "*", effect: "deny" }',
        '  - { action: "edit", resource: "docs/**", effect: "deny" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "changed permission rule" in errors[0]
    assert "'docs/**'" in errors[0]


def test_savant_agent_block_style_permissions_pass(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # YAML block mappings are the same rules as the flow style.
    permissions = "\n".join(
        f'  - action: "{action}"\n    resource: "{resource}"\n    effect: "{effect}"'
        for action, resource, effect in _savant_expected_permissions()
    )
    agent = (
        "---\nmode: subagent\nmodel: opencode/subq-savant-1.4-free#max\n"
        f"permissions:\n{permissions}\n---\n"
    )
    assert _savant_agent_errors(tmp_path, monkeypatch, agent) == []


def test_savant_agent_permissions_non_list_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = """---
mode: subagent
model: opencode/subq-savant-1.4-free#max
permissions: deny
---
"""
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "permissions must be a list" in errors[0]


def test_savant_agent_malformed_yaml_fails(tmp_path: Path, monkeypatch: Any) -> None:
    agent = _SAVANT_AGENT.replace("mode: subagent", "mode: [unclosed")
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "not valid YAML" in errors[0]


def _savant_expected_permissions() -> tuple[tuple[str, str, str], ...]:
    return _doctor()._SAVANT_EXPECTED_PERMISSIONS


def test_savant_agent_expected_contract_is_self_consistent() -> None:
    mod = _doctor()
    assert mod._savant_contract_violations() == []
    assert len(mod._SAVANT_EXPECTED_PERMISSIONS) == 11


def test_savant_agent_contract_guard_rejects_reopened_action() -> None:
    # The guard is a plain list scan, and it must be able to fail.
    mod = _doctor()
    unsafe = (
        ("edit", "*", "deny"),
        ("edit", "src/*", "allow"),
        ("edit", "src/?", "deny"),
    )
    violations = mod._savant_contract_violations(unsafe)
    assert any("edit" in violation for violation in violations)


class _Proc:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.returncode = 0


def _savant_probe(stdout: str = "", returncode: int = 0) -> Any:
    proc = _Proc(stdout)
    proc.returncode = returncode
    return proc


def _savant_debug_agents(*permissions: dict[str, str]) -> Any:
    return _savant_probe(
        json.dumps([{"name": "savant", "permissions": list(permissions)}])
    )


def _savant_expected_debug_agents() -> Any:
    return _savant_probe(
        json.dumps(
            [
                {
                    "name": "savant",
                    "permissions": [
                        {"action": action, "resource": resource, "effect": effect}
                        for action, resource, effect in _savant_expected_permissions()
                    ],
                }
            ]
        )
    )


def _savant_live(
    tmp_path: Path, monkeypatch: Any, *, models: Any, debug_agents: Any
) -> tuple[list[str], list[str], list[list[str]]]:
    """Run check_savant_agent's live probes with stubbed subprocess results."""
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    repo = _savant_repo(tmp_path, _SAVANT_SYNC_CFG)
    mod = _doctor()
    monkeypatch.setattr(mod.shutil, "which", lambda _: "/bin/opencode")
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: Any) -> Any:
        calls.append(argv[1:])
        if argv[1:] == ["--standalone", "models"]:
            if isinstance(models, BaseException):
                raise models
            return models
        if argv[1:] == ["--standalone", "debug", "agents"]:
            if isinstance(debug_agents, BaseException):
                raise debug_agents
            return debug_agents
        raise AssertionError(f"unexpected probe {argv}")

    monkeypatch.setattr(mod.subprocess, "run", runner)
    errors, warnings, _ = mod.check_savant_agent(repo)
    return errors, warnings, calls


def test_savant_agent_models_failure_still_probes_resolved_permissions(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # PR #761 F3: a failed `opencode models` listing is advisory; the
    # `opencode debug agents` permission probe must still run and report
    # contract drift as a warning.
    errors, warnings, calls = _savant_live(
        tmp_path,
        monkeypatch,
        models=_savant_probe("", returncode=1),
        debug_agents=_savant_debug_agents(
            {"action": "edit", "resource": "*", "effect": "allow"}
        ),
    )
    assert errors == []
    assert any("opencode models" in warning for warning in warnings)
    assert any(
        "daemon-resolved" in warning and "permission rule" in warning
        for warning in warnings
    )
    assert ["--standalone", "models"] in calls and [
        "--standalone",
        "debug",
        "agents",
    ] in calls


def test_savant_agent_models_timeout_still_probes_resolved_permissions(
    tmp_path: Path, monkeypatch: Any
) -> None:
    errors, warnings, calls = _savant_live(
        tmp_path,
        monkeypatch,
        models=subprocess.TimeoutExpired("opencode", 30),
        debug_agents=_savant_debug_agents(
            {"action": "edit", "resource": "*", "effect": "allow"}
        ),
    )
    assert errors == []
    assert any("live model probe failed" in warning for warning in warnings)
    assert any("daemon-resolved" in warning for warning in warnings)
    assert ["--standalone", "debug", "agents"] in calls


def test_savant_agent_models_undecodable_output_is_advisory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Sweep: undecodable probe output must warn, not crash the check.
    errors, warnings, calls = _savant_live(
        tmp_path,
        monkeypatch,
        models=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        debug_agents=_savant_expected_debug_agents(),
    )
    assert errors == []
    assert any("live model probe failed" in warning for warning in warnings)
    assert ["--standalone", "debug", "agents"] in calls


def test_savant_agent_models_failure_with_clean_agent_is_advisory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    errors, warnings, calls = _savant_live(
        tmp_path,
        monkeypatch,
        models=_savant_probe("", returncode=1),
        debug_agents=_savant_expected_debug_agents(),
    )
    assert errors == []
    assert any("opencode models" in warning for warning in warnings)
    assert not any("daemon-resolved" in warning for warning in warnings)
    assert ["--standalone", "models"] in calls and [
        "--standalone",
        "debug",
        "agents",
    ] in calls


def test_savant_agent_non_list_resolved_permissions_is_advisory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # A truthy non-iterable permissions value must warn, not raise TypeError.
    errors, warnings, _ = _savant_live(
        tmp_path,
        monkeypatch,
        models=_savant_probe("opencode/subq-savant-1.4-free\n"),
        debug_agents=_savant_probe(
            json.dumps([{"name": "savant", "permissions": True}])
        ),
    )
    assert errors == []
    assert any(
        "daemon-resolved" in warning and "not comparable" in warning
        for warning in warnings
    )


def test_savant_frontmatter_preserves_quoted_comma_resource() -> None:
    # F2: the parser must keep the whole quoted resource, not truncate at ",".
    mod = _doctor()
    agent = _SAVANT_AGENT.replace('resource: "*"', 'resource: "*,backup"', 1)
    mapping, fm_errors = mod._savant_frontmatter(agent)
    assert fm_errors == []
    rules, perm_error = mod._savant_permission_rules(mapping)
    assert perm_error is None
    assert ("edit", "*,backup", "deny") in rules


def test_savant_agent_duplicate_permissions_key_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # F3: a repeated top-level permissions key must be rejected, not merged.
    agent = _SAVANT_AGENT.replace(
        "permissions:\n",
        "permissions:\n"
        '  - { action: "question", resource: "*", effect: "deny" }\n'
        "permissions:\n",
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent)
    assert len(errors) == 1
    assert "duplicate key" in errors[0]


def test_savant_agent_strict_fallback_parses_simple_frontmatter(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # Without PyYAML the strict fallback still reads the simple subset.
    errors = _savant_agent_errors(
        tmp_path, monkeypatch, _SAVANT_AGENT, yaml_importable=False
    )
    assert errors == []


def test_savant_agent_strict_fallback_rejects_block_scalar(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace(
        "mode: subagent\n", "description: |\n  text\nmode: subagent\n"
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "strict fallback" in errors[0]


def test_savant_agent_strict_fallback_rejects_quoted_comma(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace('resource: "*"', 'resource: "*,backup"', 1)
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "strict fallback" in errors[0]


def test_savant_agent_strict_fallback_rejects_duplicate_keys(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace(
        "mode: subagent\n", "mode: subagent\nmode: subagent\n"
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "duplicate key" in errors[0]


def test_savant_agent_strict_fallback_rejects_nested_mapping(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent = _SAVANT_AGENT.replace("mode: subagent\n", "metadata:\n  mode: subagent\n")
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "strict fallback" in errors[0]


def test_savant_agent_strict_fallback_rejects_inline_permissions(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # An inline permissions value followed by list items is not valid YAML; the
    # fallback must reject it instead of dropping the inline value.
    agent = _SAVANT_AGENT.replace(
        "permissions:\n",
        'permissions: [{ action: "edit", resource: "*", effect: "deny" }]\n',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "strict fallback" in errors[0]


def test_savant_agent_strict_fallback_rejects_mixed_permissions_indentation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    # 17d164e9 F2: sibling list items must share one indentation level; mixed
    # indentation is malformed YAML that OpenCode cannot load.
    agent = _SAVANT_AGENT.replace(
        '  - { action: "shell", resource: "*", effect: "deny" }',
        '    - { action: "shell", resource: "*", effect: "deny" }',
    )
    errors = _savant_agent_errors(tmp_path, monkeypatch, agent, yaml_importable=False)
    assert len(errors) == 1
    assert "indentation" in errors[0]
