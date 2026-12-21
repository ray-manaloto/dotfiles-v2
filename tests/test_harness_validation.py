"""Harness validation parsing: Codex doctor policy, agy findings, Claude validate sections.

Only parsing/verdict logic is tested here. The live commands (codex/claude/agy binaries
against this host) are covered by the doctor checks, not by pytest (verification-altitude).
"""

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


def _codex_check(
    name: str,
    *,
    category: str = "config",
    status: str = "ok",
    summary: str = "fine",
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": name,
        "category": category,
        "status": status,
        "summary": summary,
        "details": details or {},
        "remediation": None,
        "durationMs": 1,
    }


def _codex(*checks: dict[str, Any], overall: str = "ok") -> dict[str, Any]:
    helpers = _codex_check(
        "sandbox.helpers",
        details={"approval policy": "Never", "filesystem sandbox": "unrestricted"},
    )
    return {
        "schemaVersion": 1,
        "overallStatus": overall,
        "checks": {check["id"]: check for check in (helpers, *checks)},
    }


# --- codex doctor ---


def test_codex_doctor_clean_payload_passes() -> None:
    errors, warnings, message = _doctor().codex_doctor_verdict(
        _codex(_codex_check("app_server.status"))
    )
    assert errors == []
    assert warnings == []
    assert "2 checks, no blocking findings" in message

    payload = _codex(_codex_check("app_server.status"))
    helper = payload["checks"].pop("sandbox.helpers")
    verdict = _doctor().codex_doctor_verdict
    assert len(verdict(payload)[0]) == 2
    payload["checks"]["sandbox.helpers"] = helper
    for details in (
        None,
        {},
        {"approval policy": None, "filesystem sandbox": "restricted"},
        {"approval policy": "OnRequest", "filesystem sandbox": None},
    ):
        helper["details"] = details
        errors, _, _ = verdict(payload)
        assert len(errors) == 2
        assert "approval policy" in errors[0] and "filesystem sandbox" in errors[1]


def test_codex_doctor_advisory_category_warns() -> None:
    errors, warnings, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check(
                "terminal.title", category="title", status="warning", summary="bad"
            ),
            overall="warning",
        )
    )
    assert errors == []
    assert len(warnings) == 1
    assert "terminal.title" in warnings[0] and "advisory category title" in warnings[0]


def test_codex_doctor_overall_fail_with_ok_checks_fails() -> None:
    errors, warnings, message = _doctor().codex_doctor_verdict(
        _codex(_codex_check("app_server.status"), overall="fail")
    )
    assert (warnings, message) == ([], "")
    assert errors == ["codex-doctor: overallStatus is fail but no check reports one"]


def test_codex_doctor_unknown_vocabulary_fails_closed() -> None:
    # Codex CheckStatus is ok | warning | fail; "error" was never emitted and must not pass.
    verdict = _doctor().codex_doctor_verdict
    errors, _, _ = verdict(_codex(_codex_check("app_server.status"), overall="error"))
    assert errors == ["codex-doctor: unrecognised overallStatus 'error'"]
    errors, _, _ = verdict(
        _codex(_codex_check("auth.credentials", status="error"), overall="warning")
    )
    assert errors == ["codex-doctor: auth.credentials: unrecognised status 'error'"]


def test_codex_doctor_blocking_fail_names_check_and_remediation() -> None:
    check = _codex_check(
        "auth.credentials",
        category="auth",
        status="fail",
        summary="no Codex credentials were found",
    )
    check["remediation"] = "Run codex login."
    errors, warnings, message = _doctor().codex_doctor_verdict(
        _codex(check, overall="fail")
    )
    assert (warnings, message) == ([], "")
    assert errors == [
        "codex-doctor: auth.credentials: fail - no Codex credentials were found"
        " (codex: Run codex login.)"
    ]


def test_codex_doctor_tolerated_fail_explains_overall_fail() -> None:
    errors, warnings, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check(
                "network.status", category="network", status="fail", summary="offline"
            ),
            overall="fail",
        )
    )
    assert errors == []
    assert len(warnings) == 1 and "advisory category network" in warnings[0]


def test_codex_doctor_blocking_category_fails() -> None:
    errors, _, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check("auth.status", category="auth", status="warning"),
            overall="warning",
        )
    )
    assert len(errors) == 1
    assert "auth.status: warning" in errors[0]


def test_codex_doctor_recorded_advisory_warns() -> None:
    errors, warnings, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check("mcp.config", category="mcp", status="warning"),
            overall="warning",
        )
    )
    assert errors == []
    assert len(warnings) == 1 and "node_repl" in warnings[0]


def test_codex_doctor_recorded_advisory_fail_still_blocks() -> None:
    errors, warnings, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check("mcp.config", category="mcp", status="fail", summary="down"),
            overall="fail",
        )
    )
    assert warnings == []
    assert errors == ["codex-doctor: mcp.config: fail - down"]


def test_codex_doctor_rollout_parity_scan_capped_is_tolerated() -> None:
    errors, warnings, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check(
                "state.rollout_db_parity",
                category="threads",
                status="warning",
                details={
                    "rollout DB scan cap reached": "true",
                    "rollout DB missing active rows": "0",
                    "rollout DB duplicate rollout thread ids": "0",
                    "rollout DB archive mismatches": "skipped (scan cap reached)",
                },
            ),
            overall="warning",
        )
    )
    assert errors == []
    assert len(warnings) == 1 and "scan capped" in warnings[0]


def test_codex_doctor_rollout_parity_mismatch_fails() -> None:
    errors, _, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check(
                "state.rollout_db_parity",
                category="threads",
                status="warning",
                details={
                    "rollout DB scan cap reached": "true",
                    "rollout DB missing active rows": "3",
                },
            ),
            overall="warning",
        )
    )
    assert len(errors) == 1 and "state.rollout_db_parity" in errors[0]


def test_codex_doctor_rollout_parity_needs_scan_cap() -> None:
    errors, _, _ = _doctor().codex_doctor_verdict(
        _codex(
            _codex_check(
                "state.rollout_db_parity",
                category="threads",
                status="warning",
                details={"rollout DB missing active rows": "0"},
            ),
            overall="warning",
        )
    )
    assert len(errors) == 1


def test_codex_doctor_rejects_unsupported_schema_and_status() -> None:
    doctor = _doctor()
    payload = _codex(_codex_check("x"))
    payload["schemaVersion"] = 2
    assert "schemaVersion" in doctor.codex_doctor_verdict(payload)[0][0]
    payload = _codex(_codex_check("x"))
    payload["overallStatus"] = "weird"
    assert "overallStatus" in doctor.codex_doctor_verdict(payload)[0][0]


def test_codex_doctor_rejects_malformed_checks() -> None:
    doctor = _doctor()
    payload = _codex(_codex_check("x"))
    payload["checks"] = []
    assert "non-empty object" in doctor.codex_doctor_verdict(payload)[0][0]
    bad = _codex_check("x")
    bad["summary"] = ""
    assert "missing summary" in doctor.codex_doctor_verdict(_codex(bad))[0][0]
    mismatched = _codex_check("x")
    mismatched["id"] = "y"
    payload = _codex(mismatched)
    payload["checks"] = {"x": mismatched}
    assert "does not match its key" in doctor.codex_doctor_verdict(payload)[0][0]


# --- agy plugin validate ---


def _agy(name: str = "astral", findings: Any = None) -> dict[str, Any]:
    return {
        "dir": "/home/u/.gemini/config/plugins/astral",
        "manifest": "plugin.json",
        "name": name,
        "findings": [] if findings is None else findings,
    }


def test_agy_notes_pass() -> None:
    errors, warnings, message = _doctor().agy_plugin_findings(
        "astral",
        _agy(findings=[{"severity": "note", "file": "p.json", "message": "n"}]),
    )
    assert errors == []
    assert warnings == []
    assert "astral" in message


def test_agy_warning_is_one_summary_line() -> None:
    errors, warnings, _ = _doctor().agy_plugin_findings(
        "astral",
        _agy(
            findings=[
                {"severity": "warning", "file": "a/SKILL.md", "message": "too big"},
                {"severity": "warning", "file": "b/SKILL.md", "message": "no name"},
            ]
        ),
    )
    assert errors == []
    assert len(warnings) == 1
    assert "2 warnings" in warnings[0] and "too big" in warnings[0]


def test_agy_error_fails() -> None:
    errors, _, _ = _doctor().agy_plugin_findings(
        "astral",
        _agy(findings=[{"severity": "error", "file": "m.json", "message": "broken"}]),
    )
    assert len(errors) == 1
    assert "astral" in errors[0] and "m.json: broken" in errors[0]


def test_agy_unknown_severity_fails() -> None:
    errors, _, _ = _doctor().agy_plugin_findings(
        "astral", _agy(findings=[{"severity": "fatal", "message": "x"}])
    )
    assert len(errors) == 1 and "unrecognised severity" in errors[0]


def test_agy_malformed_payloads_fail() -> None:
    doctor = _doctor()
    assert "JSON object" in doctor.agy_plugin_findings("p", [])[0][0]
    assert "no plugin name" in doctor.agy_plugin_findings("p", {"name": ""})[0][0]
    assert (
        "findings is not a list"
        in doctor.agy_plugin_findings("p", {"name": "p", "findings": {}})[0][0]
    )
    assert (
        "has no message"
        in doctor.agy_plugin_findings(
            "p", {"name": "p", "findings": [{"severity": "note"}]}
        )[0][0]
    )


# --- claude plugin validate ---


def _claude(
    *,
    success: bool = True,
    manifest: Any = None,
    advice: Any = None,
    directory: Any = None,
) -> dict[str, Any]:
    return {
        "success": success,
        "strict": True,
        "target": "/x/.claude-plugin/marketplace.json",
        "manifest": manifest,
        "advice": [] if advice is None else advice,
        "directory": directory,
    }


def test_claude_clean_payload_has_no_sections() -> None:
    errors, warnings, advice, shape = _doctor().claude_validate_sections(_claude())
    assert (errors, warnings, advice, shape) == ([], [], [], "")


def test_claude_manifest_errors_and_warnings_are_split() -> None:
    payload = _claude(
        success=False,
        manifest={
            "errors": [{"path": "plugins[1].source", "message": "missing"}],
            "warnings": [{"path": "description", "message": "add one"}],
        },
    )
    errors, warnings, _, shape = _doctor().claude_validate_sections(payload)
    assert shape == ""
    assert errors == ["plugins[1].source: missing"]
    assert warnings == ["description: add one"]


def test_claude_advice_and_directory_findings() -> None:
    payload = _claude(
        success=False,
        advice=[{"message": "add an install line"}],
        directory={
            "findings": [
                {"severity": "error", "message": "bad"},
                {"severity": "warning", "blocking": False, "message": "icon"},
                {"severity": "warning", "blocking": True, "message": "held"},
            ]
        },
    )
    errors, warnings, advice, shape = _doctor().claude_validate_sections(payload)
    assert shape == ""
    assert advice == ["add an install line"]
    assert any("bad" in error for error in errors)
    assert any("held" in error for error in errors)
    assert len(warnings) == 1 and "icon" in warnings[0]


def test_claude_failure_without_findings_is_not_clean() -> None:
    errors, warnings, advice, shape = _doctor().claude_validate_sections(
        _claude(success=False)
    )
    assert shape == ""
    assert (warnings, advice) == ([], [])
    assert errors == ["validator reported failure with no parsed finding"]


def test_claude_failure_with_only_warnings_stays_advisory() -> None:
    payload = _claude(
        success=False,
        manifest={"warnings": [{"path": "description", "message": "add one"}]},
    )
    errors, warnings, _, shape = _doctor().claude_validate_sections(payload)
    assert shape == ""
    assert warnings == ["description: add one"]
    assert errors == []


def test_claude_malformed_payloads_fail() -> None:
    doctor = _doctor()
    assert "unrecognised" in doctor.claude_validate_sections([])[3]
    assert "unrecognised" in doctor.claude_validate_sections({"success": "yes"})[3]
    assert (
        "manifest is not an object"
        in doctor.claude_validate_sections(_claude(manifest=[]))[3]
    )
    assert (
        "warnings is not a list"
        in doctor.claude_validate_sections(_claude(manifest={"warnings": {}}))[3]
    )
    assert (
        "entry has no message"
        in doctor.claude_validate_sections(
            _claude(manifest={"errors": [{"path": "x"}]})
        )[3]
    )
    assert (
        "advice entry has no message"
        in doctor.claude_validate_sections(_claude(advice=[{}]))[3]
    )
    assert (
        "findings is not a list"
        in doctor.claude_validate_sections(_claude(directory={"findings": {}}))[3]
    )


# --- marketplace verdict ---


def _marketplace_payload(
    errors: int = 0, warnings: int = 0, *, success: bool | None = None
) -> dict[str, Any]:
    return _claude(
        success=not (errors or warnings) if success is None else success,
        manifest={
            "errors": [
                {"path": f"plugins[{i}].name", "message": f"error {i}"}
                for i in range(errors)
            ],
            "warnings": [
                {"path": f"plugins[{i}]", "message": f"warning {i}"}
                for i in range(warnings)
            ],
        },
    )


def test_marketplace_upstream_debt_demotes_errors() -> None:
    errors, warnings, _ = _doctor()._marketplace_verdict(
        "known",
        _marketplace_payload(errors=2),
        upstream_debt={
            "known": ("upstream catalog reason", r"^plugins\[\d+\]\.name: ")
        },
    )
    assert errors == []
    assert (
        len(warnings) == 1
        and "upstream debt" in warnings[0]
        and "2 errors" in warnings[0]
    )


def test_marketplace_debt_leaves_unmatched_errors_blocking() -> None:
    payload = _claude(
        success=False,
        manifest={
            "errors": [
                {"path": "plugins[1].name", "message": "reserved name"},
                {"path": "plugins[2].source", "message": "missing source"},
            ],
            "warnings": [],
        },
    )
    errors, warnings, _ = _doctor()._marketplace_verdict(
        "known",
        payload,
        upstream_debt={"known": ("upstream reason", r"^plugins\[\d+\]\.name: ")},
    )
    assert len(errors) == 1 and "plugins[2].source" in errors[0]
    assert len(warnings) == 1 and "1 errors" in warnings[0]


def test_marketplace_stale_debt_entry_warns() -> None:
    errors, warnings, _ = _doctor()._marketplace_verdict(
        "known",
        _marketplace_payload(),
        upstream_debt={"known": ("upstream reason", r"^plugins")},
    )
    assert errors == []
    assert len(warnings) == 1 and "stale upstream-debt entry" in warnings[0]


def test_marketplace_errors_fail_and_are_capped() -> None:
    errors, _, _ = _doctor()._marketplace_verdict(
        "third-party",
        _marketplace_payload(errors=5),
        upstream_debt={"known": ("other", r"^plugins")},
    )
    assert len(errors) == 4  # three named errors plus the remainder line
    assert "+2 more errors" in errors[-1]


def test_marketplace_warnings_are_one_summary_line() -> None:
    errors, warnings, _ = _doctor()._marketplace_verdict(
        "third-party",
        _marketplace_payload(warnings=4, success=True),
        upstream_debt={},
    )
    assert errors == []
    assert len(warnings) == 1 and "4 warnings" in warnings[0]


def test_marketplace_failure_with_only_warnings_stays_advisory() -> None:
    errors, warnings, _ = _doctor()._marketplace_verdict(
        "third-party",
        _marketplace_payload(warnings=2, success=False),
        upstream_debt={},
    )
    assert errors == []
    assert len(warnings) == 1 and "2 warnings" in warnings[0]


# --- recorded-fact helpers ---


def test_harness_rows_join_relative_paths(tmp_path: Path) -> None:
    doctor = _doctor()
    paths, shape = doctor._harness_rows(
        [{"name": "a", "path": "/abs/a"}, {"name": "b", "path": "rel/b"}],
        "path",
        tmp_path,
    )
    assert shape == ""
    assert paths == {"a": Path("/abs/a"), "b": tmp_path / "rel/b"}


def test_harness_rows_shape_failures() -> None:
    doctor = _doctor()
    assert doctor._harness_rows({}, "path", Path("/")) == (
        {},
        "unrecognised listing shape",
    )
    assert doctor._harness_rows([{}], "path", Path("/")) == (
        {},
        "unrecognised listing entry",
    )


def test_disabled_names_reads_enabled_false() -> None:
    doctor = _doctor()
    rows = [
        {"name": "a", "enabled": False},
        {"name": "b", "enabled": True},
        {"name": "c"},
    ]
    assert doctor._disabled_names(rows) == {"a"}
    assert doctor._disabled_names({}) == set()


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


def _manifest_repo(tmp_path: Path, payload: Any) -> Path:
    assets = tmp_path / "unix/home/.config/mise/assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "reviewer-plugins.json").write_text(json.dumps(payload), encoding="utf-8")
    return tmp_path


def _no_live_env(monkeypatch: Any) -> None:
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)


def test_agy_check_rejects_malformed_manifest(tmp_path: Path, monkeypatch: Any) -> None:
    _no_live_env(monkeypatch)
    doctor = _doctor()
    errors, _, _ = doctor.check_agy_plugin_validate(
        _manifest_repo(tmp_path, ["not", "an", "object"]), which=lambda _: None
    )
    assert "not an object" in errors[0]
    errors, _, _ = doctor.check_agy_plugin_validate(
        _manifest_repo(tmp_path, {"agy": ["x"]}), which=lambda _: None
    )
    assert "agy is not an object" in errors[0]
    errors, _, _ = doctor.check_agy_plugin_validate(
        _manifest_repo(tmp_path, {"agy": {"plugins": []}}), which=lambda _: None
    )
    assert "agy.plugins is not an object" in errors[0]
    errors, _, _ = doctor.check_agy_plugin_validate(
        _manifest_repo(tmp_path, {"agy": {"plugins": {}}}), which=lambda _: None
    )
    assert "no agy plugins declared" in errors[0]


def test_claude_check_rejects_malformed_manifest(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _no_live_env(monkeypatch)
    doctor = _doctor()
    errors, _, _ = doctor.check_claude_marketplace_validate(
        _manifest_repo(tmp_path, ["not", "an", "object"]), which=lambda _: None
    )
    assert "not an object" in errors[0]
    errors, _, _ = doctor.check_claude_marketplace_validate(
        _manifest_repo(tmp_path, {"claude": {"marketplaces": []}}),
        which=lambda _: None,
    )
    assert "claude.marketplaces is not an object" in errors[0]
    errors, _, _ = doctor.check_claude_marketplace_validate(
        _manifest_repo(tmp_path, {"claude": "x"}), which=lambda _: None
    )
    assert "claude is not an object" in errors[0]
    errors, _, _ = doctor.check_claude_marketplace_validate(
        _manifest_repo(tmp_path, {"claude": {"marketplaces": {}}}),
        which=lambda _: None,
    )
    assert "no Claude marketplaces declared" in errors[0]


# --- skill validator ---


class _Proc:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.returncode = 0


def _skills_repo(tmp_path: Path) -> Path:
    (tmp_path / "unix/home/.agents/skills/demo").mkdir(parents=True)
    return tmp_path


def test_skill_validate_warnings_and_advice_are_advisory(tmp_path: Path) -> None:
    payload = _claude(
        success=False,
        manifest={"warnings": [{"path": "demo/SKILL.md", "message": "add a trigger"}]},
        advice=[{"message": "consider a license"}],
    )
    errors, warnings, message = _doctor().check_skill_validate_claude(
        _skills_repo(tmp_path),
        which=lambda _: "/bin/claude",
        runner=lambda *_a, **_k: _Proc(json.dumps(payload)),
    )
    assert errors == []
    assert len(warnings) == 2 and all(w.startswith("WARN") for w in warnings)
    assert "advisory" in message


def test_skill_validate_timeout_is_a_visible_skip(tmp_path: Path) -> None:
    def runner(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired("claude", 20)

    errors, warnings, message = _doctor().check_skill_validate_claude(
        _skills_repo(tmp_path), which=lambda _: "/bin/claude", runner=runner
    )
    assert (errors, warnings) == ([], [])
    assert message.startswith("SKIP:")


def test_harness_json_timeout_names_elapsed_time_and_limit() -> None:
    doctor = _doctor()

    def runner(*_args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired("claude", kwargs["timeout"])

    payload, failure, kind = doctor._harness_json(
        ["claude", "plugin", "validate"], runner, doctor.HARNESS_VALIDATE_TIMEOUT_S
    )
    assert (payload, kind) == (None, "timeout")
    assert f"limit {doctor.HARNESS_VALIDATE_TIMEOUT_S:g}s" in failure


def test_skill_validate_errors_still_fail(tmp_path: Path) -> None:
    payload = _claude(
        success=False,
        manifest={"errors": [{"path": "demo/SKILL.md", "message": "missing name"}]},
    )
    errors, _, _ = _doctor().check_skill_validate_claude(
        _skills_repo(tmp_path),
        which=lambda _: "/bin/claude",
        runner=lambda *_a, **_k: _Proc(json.dumps(payload)),
    )
    assert errors == ["skill-validate-claude: demo/SKILL.md: missing name"]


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
        if argv[1:] == ["models"]:
            if isinstance(models, BaseException):
                raise models
            return models
        if argv[1:] == ["debug", "agents"]:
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
    assert ["models"] in calls and ["debug", "agents"] in calls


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
    assert ["debug", "agents"] in calls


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
    assert ["debug", "agents"] in calls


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
    assert ["models"] in calls and ["debug", "agents"] in calls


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
