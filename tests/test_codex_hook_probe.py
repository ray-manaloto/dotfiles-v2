"""Tests for the live hook probe, stale-session detection, and doctor/check agreement."""

from __future__ import annotations

import importlib.util
import json
import shlex
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from test_codex_trust import _FakeRpcClient, _write_fake_plugin

from codex_trust import inspect_hook_trust, repair_hook_trust
from codex_trust.probe import probe_hooks
from codex_trust.sessions import (
    find_stale_sessions,
    parse_ps,
    read_trust_changed_ns,
    record_trust_change,
)
from codex_trust.trust import legacy_trust_path, list_stale_sessions
from dotfiles_py.generated.codex_hook_probe_schema import (
    ProbeErrorCode,
)
from dotfiles_py.generated.codex_trust_schema import (
    CodexTrustErrorCode,
    CodexTrustReturnCode,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _isolated_trust_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state-isolated"))


@pytest.fixture(autouse=True)
def _claude_binary_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("codex_trust.probe._claude_installed", lambda: True)


def _doctor_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "doctor_checks_under_test", REPO_ROOT / "tasks" / "py" / "doctor_checks.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _claude_home(tmp_path: Path, hooks: dict[str, Any]) -> Path:
    home = tmp_path / "claude"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    return home


def _one_hook(
    event: str, command: str, timeout: int = 5, matcher: str | None = None
) -> dict[str, Any]:
    group: dict[str, Any] = {
        "hooks": [{"type": "command", "command": command, "timeout": timeout}]
    }
    if matcher:
        group["matcher"] = matcher
    return {event: [group]}


def _probe_claude(tmp_path: Path, hooks: dict[str, Any], **kw: Any) -> Any:
    return probe_hooks(
        harnesses=("claude",),
        codex_home=tmp_path / "no-codex",
        claude_home=_claude_home(tmp_path, hooks),
        **kw,
    )


# --- hook probe -------------------------------------------------------------------------


def test_probe_passes_for_well_behaved_hooks(tmp_path: Path) -> None:
    hooks = {
        **_one_hook("PreToolUse", "echo '{}'", matcher="Bash"),
        **_one_hook("SessionStart", "echo 'plain text context'"),
        **_one_hook("Stop", "cat >/dev/null"),
    }
    resp = _probe_claude(tmp_path, hooks)
    assert resp.rc == 0, [e.message for e in resp.errors]
    assert resp.hooks_probed == 3


def test_probe_flags_missing_binary_statically(tmp_path: Path) -> None:
    resp = _probe_claude(
        tmp_path, _one_hook("SubagentStart", "/nonexistent/dir/some-tool --flag")
    )
    assert resp.rc == 1
    err = resp.errors[0]
    assert err.code is ProbeErrorCode.ERR_MISSING_BINARY
    assert "SubagentStart" in err.message and "SubagentStart[0.0]" in err.message
    assert "Fix:" in err.message


def test_probe_flags_missing_binary_at_runtime(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("Stop", "sh -c 'exec no-such-binary-xyz'"))
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_MISSING_BINARY


def test_probe_flags_non_json_stdout(tmp_path: Path) -> None:
    resp = _probe_claude(
        tmp_path, _one_hook("PreToolUse", "echo 'not json at all'", matcher="Bash")
    )
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_NOT_JSON


def test_probe_flags_malformed_json_even_on_plain_text_events(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("SessionStart", "echo '{broken'"))
    assert resp.errors[0].code is ProbeErrorCode.ERR_NOT_JSON


def test_probe_flags_exit_one(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("Stop", "echo boom >&2; exit 1"))
    assert resp.rc == 1
    err = resp.errors[0]
    assert err.code is ProbeErrorCode.ERR_NONZERO_EXIT
    assert "exited 1" in err.message


def test_probe_flags_wrong_hook_event_name(tmp_path: Path) -> None:
    cmd = """echo '{"hookSpecificOutput": {"hookEventName": "Stop"}}'"""
    resp = _probe_claude(tmp_path, _one_hook("PreToolUse", cmd, matcher="Bash"))
    assert resp.errors[0].code is ProbeErrorCode.ERR_BAD_CONTRACT


def test_probe_flags_timeout(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("Stop", "sleep 30", timeout=1))
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_TIMEOUT


def test_probe_expands_plugin_root_for_codex_rows(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "scripts").mkdir()
    hook = plugin / "scripts" / "te-hook"
    hook.write_text("#!/bin/sh\ncat >/dev/null\necho '{}'\n", encoding="utf-8")
    hook.chmod(0o755)
    rows = [
        {
            "key": "te@te:hooks/codex-hooks.json:stop:0:0",
            "eventName": "stop",
            "trustStatus": "trusted",
            "handlerType": "command",
            "command": '"${PLUGIN_ROOT:-$CLAUDE_PLUGIN_ROOT}/scripts/te-hook" --host',
            "timeoutSec": 60,  # a plain shell start took 25 s on a loaded host
            "sourcePath": str(plugin / "hooks" / "codex-hooks.json"),
            "pluginId": "te@te",
        }
    ]
    resp = probe_hooks(
        harnesses=("codex",),
        codex_home=codex_home,
        claude_home=tmp_path / "no-claude",
        codex_rows=lambda _h, _c: rows,
    )
    assert resp.rc == 0, [e.message for e in resp.errors]
    assert resp.hooks_probed == 1
    hook.unlink()
    resp = probe_hooks(
        harnesses=("codex",),
        codex_home=codex_home,
        claude_home=tmp_path / "no-claude",
        codex_rows=lambda _h, _c: rows,
    )
    assert resp.errors[0].code is ProbeErrorCode.ERR_MISSING_BINARY
    assert "te@te:hooks/codex-hooks.json:stop:0:0" in resp.errors[0].message


# --- stale sessions ---------------------------------------------------------------------


def _ps_line(pid: int, ppid: int, epoch: float, command: str) -> str:
    stamp = time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(epoch))
    return f"{pid:>6} {ppid:>6} {stamp} {command}"


def test_parse_ps_classifies_codex_processes() -> None:
    now = time.time()
    out = "\n".join(
        [
            "  PID  PPID STARTED COMMAND",
            _ps_line(100, 1, now, "/opt/bin/codex --no-daemon"),
            _ps_line(101, 1, now, "codex exec --json do-it"),
            _ps_line(102, 1, now, "codex -m gpt-x exec do-it"),
            _ps_line(103, 1, now, "codex app-server --listen stdio://"),
            _ps_line(104, 1, now, "codex login"),
            _ps_line(105, 1, now, "codex mcp list"),
            _ps_line(106, 1, now, "vim codex.md"),
            _ps_line(107, 999, now, "codex app-server --stdio"),
        ]
    )
    rows = {pid: kind.value for pid, _s, kind, _c in parse_ps(out, own_pid=999)}
    assert rows == {100: "tui", 101: "exec", 102: "exec", 103: "app-server"}


def test_find_stale_sessions_only_lists_processes_started_before_the_change() -> None:
    now = time.time()
    changed_ns = int(now * 1e9)
    out = "\n".join(
        [
            _ps_line(10, 1, now - 3600, "codex"),
            _ps_line(11, 1, now - 600, "codex exec task"),
            _ps_line(12, 1, now + 120, "codex"),
        ]
    )
    stale = find_stale_sessions(changed_ns, ps_runner=lambda: out, own_pid=999)
    assert [s.pid for s in stale] == [10, 11]
    assert find_stale_sessions(None, ps_runner=lambda: out) == []


def test_list_stale_sessions_reads_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    now = time.time()
    out = _ps_line(77, 1, now - 3600, "codex --no-daemon")
    assert read_trust_changed_ns(tmp_path.resolve()) is None
    quiet = list_stale_sessions(codex_home=tmp_path, ps_runner=lambda: out)
    assert quiet.stale_sessions == []
    record_trust_change("test", now_ns=int(now * 1e9), codex_home=tmp_path.resolve())
    resp = list_stale_sessions(codex_home=tmp_path, ps_runner=lambda: out)
    assert [s.pid for s in resp.stale_sessions] == [77]
    assert resp.rc == 0
    assert any(
        r.code is CodexTrustReturnCode.RET_RESTART_SESSIONS
        and "77" in (r.message or "")
        for r in resp.returns
    )


# --- doctor / check agreement ----------------------------------------------------------


def _trust_fixture(
    tmp_path: Path, *, with_content_hash: bool
) -> tuple[Path, Path, _FakeRpcClient, str]:
    codex_home = tmp_path / "codex"
    cache_root = codex_home / "plugins" / "cache" / "pwf" / "pwf" / "3.29.0"
    _write_fake_plugin(cache_root, version="3.29.0")
    cfg = codex_home / "config.toml"
    key = "pwf@pwf:hooks/hooks.json:stop:0:0"
    state = f'[hooks.state."{key}"]\ntrusted_hash = "sha256:decl"\n'
    if with_content_hash:
        state += 'trusted_content_hash = "sha256:bundle"\n'
    cfg.write_text(state, encoding="utf-8")
    cfg.chmod(0o600)
    leg = legacy_trust_path(cfg, "pwf@pwf")
    leg.parent.mkdir(parents=True, exist_ok=True)
    leg.write_text("sha256:stale-legacy\n", encoding="utf-8")
    client = _FakeRpcClient(
        config_path=cfg,
        hooks_rows=[
            {
                "source": "plugin",
                "key": key,
                "pluginId": "pwf@pwf",
                "sourcePath": str(cache_root / "hooks" / "hooks.json"),
                "eventName": "Stop",
                "trustStatus": "trusted",
                "currentHash": "sha256:decl/sha256:bundle",
            }
        ],
    )
    return codex_home, leg, client, key


def test_doctor_verdict_fails_whenever_the_check_exits_nonzero(tmp_path: Path) -> None:
    """Unmigrated hooks plus legacy drift: `--check` exits 1, so the doctor verdict must fail too."""
    doc = _doctor_module()
    codex_home, _leg, client, _key = _trust_fixture(tmp_path, with_content_hash=False)
    resp = inspect_hook_trust(cwd=tmp_path, codex_home=codex_home, client=client)
    assert resp.rc == 1
    assert any(
        e.code is CodexTrustErrorCode.ERR_LEGACY_BASELINE_DRIFT for e in resp.errors
    )
    errors, _warn = doc.codex_hook_trust_verdict(
        resp.rc, json.loads(resp.model_dump_json())
    )
    assert errors, "doctor must fail when codex:hook-trust --check fails"
    assert any("ERR_LEGACY_BASELINE_DRIFT" in e or "unmigrated" in e for e in errors)


def test_benign_legacy_drift_is_advisory_and_both_sides_agree(tmp_path: Path) -> None:
    """With every sibling hook migrated, a stale legacy baseline neither fails the check nor the doctor."""
    doc = _doctor_module()
    codex_home, leg, client, _key = _trust_fixture(tmp_path, with_content_hash=True)
    resp = inspect_hook_trust(cwd=tmp_path, codex_home=codex_home, client=client)
    assert resp.rc == 0, [e.message for e in resp.errors]
    assert leg.exists(), "check mode is read-only"
    errors, _warn = doc.codex_hook_trust_verdict(
        resp.rc, json.loads(resp.model_dump_json())
    )
    assert errors == []
    fixed = repair_hook_trust(
        cwd=tmp_path, codex_home=codex_home, client=client, ps_runner=lambda: ""
    )
    assert str(leg) in fixed.legacy_baselines_pruned
    assert not leg.exists()


def test_doctor_verdict_fails_on_bare_nonzero_rc_without_errors() -> None:
    doc = _doctor_module()
    errors, _warn = doc.codex_hook_trust_verdict(1, {"findings": [], "errors": []})
    assert errors and "exited 1" in errors[0]


def test_doctor_verdict_no_longer_swallows_legacy_or_orphan_codes() -> None:
    doc = _doctor_module()
    data = {
        "findings": [],
        "errors": [
            {"code": "ERR_ORPHANED_STATE", "message": "1 orphan"},
            {"code": "ERR_LEGACY_BASELINE_DRIFT", "message": "drift"},
        ],
    }
    errors, _warn = doc.codex_hook_trust_verdict(1, data)
    assert len(errors) == 2


def test_doctor_verdict_warns_with_restart_list_for_stale_sessions() -> None:
    doc = _doctor_module()
    data = {"findings": [], "errors": [], "stale_sessions": [{"pid": 41}, {"pid": 42}]}
    errors, warnings = doc.codex_hook_trust_verdict(0, data)
    assert errors == []
    assert any("restart these Codex sessions: 41 42" in w for w in warnings)


def test_repair_records_trust_change_and_lists_restart_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    codex_home, _leg, client, key = _trust_fixture(tmp_path, with_content_hash=False)
    now = time.time()
    ps_out = "\n".join(
        [
            _ps_line(501, 1, now - 7200, "codex --no-daemon"),
            _ps_line(502, 1, now - 60, "codex exec work"),
        ]
    )
    resp = repair_hook_trust(
        cwd=tmp_path, codex_home=codex_home, client=client, ps_runner=lambda: ps_out
    )
    assert resp.applied is True and key in resp.repaired_keys
    home = codex_home.resolve()
    assert read_trust_changed_ns(home) is not None
    assert sorted(s.pid for s in resp.stale_sessions) == [501, 502]
    assert any(
        r.code is CodexTrustReturnCode.RET_RESTART_SESSIONS for r in resp.returns
    )
    # A no-op repair must not move the trust-changed timestamp.
    before = read_trust_changed_ns(home)
    again = repair_hook_trust(
        cwd=tmp_path, codex_home=codex_home, client=client, ps_runner=lambda: ""
    )
    assert again.applied is False
    assert read_trust_changed_ns(home) == before


# --- review round 1 regressions ------------------------------------------------------------


def test_probe_never_executes_untrusted_or_modified_codex_hooks(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    sentinel = tmp_path / "ran"
    rows = [
        {
            "key": f"p@p:hooks/h.json:stop:0:{i}",
            "eventName": "stop",
            "handlerType": "command",
            "command": f"touch {sentinel}",
            "trustStatus": status,
        }
        for i, status in enumerate(("modified", "untrusted"))
    ]
    resp = probe_hooks(
        harnesses=("codex",),
        codex_home=codex_home,
        claude_home=tmp_path / "no-claude",
        codex_rows=lambda _h, _c: rows,
    )
    assert not sentinel.exists()
    assert resp.hooks_probed == 0


def test_probe_accepts_shell_builtin_first_tokens(tmp_path: Path) -> None:
    hooks = {
        **_one_hook("Stop", "cd /tmp && cat >/dev/null"),
        **_one_hook("SessionStart", "exec true"),
    }
    resp = _probe_claude(tmp_path, hooks)
    assert resp.rc == 0, [e.message for e in resp.errors]


def test_probe_exit_one_with_not_found_text_is_nonzero_not_missing(
    tmp_path: Path,
) -> None:
    resp = _probe_claude(
        tmp_path, _one_hook("Stop", "echo 'config not found' >&2; exit 1")
    )
    assert resp.errors[0].code is ProbeErrorCode.ERR_NONZERO_EXIT


def test_probe_requested_harness_missing_fails_closed(tmp_path: Path) -> None:
    resp = probe_hooks(
        harnesses=("claude",),
        codex_home=tmp_path / "x",
        claude_home=tmp_path / "absent",
        require_harnesses=True,
    )
    assert resp.rc == 1
    assert (
        probe_hooks(
            harnesses=("claude",), codex_home=tmp_path, claude_home=tmp_path / "absent"
        ).rc
        == 0
    )


def test_probe_empty_first_token_does_not_crash(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("Stop", "'' foo"))
    assert resp.errors  # typed failure, not a traceback


def test_probe_row_without_trust_status_is_not_executed(tmp_path: Path) -> None:
    sentinel = tmp_path / "ran"
    rows = [
        {
            "key": "x@x:h:stop:0:0",
            "eventName": "stop",
            "handlerType": "command",
            "command": f"touch {sentinel}",
            "timeoutSec": 5,
            "sourcePath": str(tmp_path / "hooks.json"),
        }
    ]
    probe_hooks(
        harnesses=("codex",),
        codex_home=tmp_path,
        claude_home=tmp_path / "absent",
        codex_rows=lambda _h, _c: rows,
    )
    assert not sentinel.exists()


def test_probe_requested_codex_harness_missing_fails_closed(tmp_path: Path) -> None:
    resp = probe_hooks(
        harnesses=("codex",),
        codex_home=tmp_path / "absent",
        claude_home=tmp_path / "absent",
        require_harnesses=True,
    )
    assert resp.rc == 1


def test_automatic_hook_checks_only_inspect_trust():
    hk = (REPO_ROOT / "hk.pkl").read_text()
    mise = json.dumps(_doctor_module()._mise_config_files().project_config(REPO_ROOT))
    assert "codex-hooks-live" in hk
    assert "codex-hook-guard" in hk
    assert "codex-hook-trust" in mise
    assert "codex-hook-probe" not in hk + mise
    assert "codex:restart-stale" not in hk


def test_record_trust_change_never_moves_cutoff_backwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    record_trust_change("later command", now_ns=2_000_000_000_000)
    record_trust_change("earlier command finishing last", now_ns=1_000_000_000_000)
    assert read_trust_changed_ns() == 2_000_000_000_000
    record_trust_change("newer", now_ns=3_000_000_000_000)
    assert read_trust_changed_ns() == 3_000_000_000_000


# --- Codex review round (N1-N20, S1-S4) ------------------------------------------------------


def _capture_hook(tmp_path: Path, out_name: str = "stdin.json") -> tuple[str, Path]:
    out = tmp_path / out_name
    return f"cat > {shlex.quote(str(out))}", out


def test_probe_payload_uses_wire_event_name_and_required_fields(tmp_path: Path) -> None:
    cmd, out = _capture_hook(tmp_path)
    resp = _probe_claude(tmp_path, _one_hook("PreToolUse", cmd, matcher="Bash"))
    assert resp.rc == 0
    payload = json.loads(out.read_text())
    assert payload["hook_event_name"] == "PreToolUse"
    assert payload["model"] and payload["turn_id"]


def test_probe_mcp_matcher_uses_a_matching_tool_name(tmp_path: Path) -> None:
    cmd, out = _capture_hook(tmp_path)
    resp = _probe_claude(tmp_path, _one_hook("PreToolUse", cmd, matcher="mcp__.*"))
    assert resp.rc == 0
    assert json.loads(out.read_text())["tool_name"].startswith("mcp__")


def test_probe_skips_when_matcher_selects_no_sample_tool(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("PreToolUse", "exit 1", matcher="^Nope$"))
    assert resp.rc == 0 and resp.hooks_probed == 0


def test_probe_honours_disable_all_hooks(tmp_path: Path) -> None:
    home = _claude_home(tmp_path, _one_hook("Stop", "exit 1"))
    (home / "settings.json").write_text(
        json.dumps(
            {
                "disableAllHooks": True,
                **json.loads((home / "settings.json").read_text()),
            }
        )
    )
    resp = probe_hooks(
        harnesses=("claude",), codex_home=tmp_path / "x", claude_home=home
    )
    assert resp.rc == 0 and resp.hooks_probed == 0


@pytest.mark.parametrize(
    "settings",
    [
        {"hooks": []},
        {"hooks": {"Stop": {"hooks": []}}},
        {"hooks": {"Stop": ["bad"]}},
        {"hooks": {"Stop": [{"hooks": "bad"}]}},
        {"hooks": {"Stop": [{"hooks": ["bad"]}]}},
        [],
    ],
)
def test_probe_rejects_malformed_claude_settings(tmp_path: Path, settings: Any) -> None:
    home = tmp_path / "claude"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(settings))
    resp = probe_hooks(
        harnesses=("claude",), codex_home=tmp_path / "x", claude_home=home
    )
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_CONFIG_UNREADABLE


@pytest.mark.parametrize(
    "scopes",
    [[], [{}], [{"hooks": [None]}], [{"hooks": [], "errors": [{"message": "boom"}]}]],
)
def test_probe_codex_discovery_errors_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scopes: list
) -> None:
    from codex_trust import probe as probe_mod

    class _Client:
        def __init__(self, codex_home: Path) -> None: ...

        def hooks_list(self, cwd: Path) -> dict[str, Any]:
            return {"data": scopes}

    monkeypatch.setattr(probe_mod, "CodexAppServerClient", _Client)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setattr(probe_mod.shutil, "which", lambda _n: "/bin/codex")
    resp = probe_hooks(
        harnesses=("codex",), codex_home=codex_home, claude_home=tmp_path / "x"
    )
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_RPC_FAILED


@pytest.mark.parametrize(
    "stdout",
    [
        '{"hookSpecificOutput": "oops"}',
        '{"hookSpecificOutput": {}}',
        '{"decision": "maybe"}',
        '{"continue": "yes"}',
        '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": 3}}',
    ],
)
def test_probe_rejects_invalid_event_contract(tmp_path: Path, stdout: str) -> None:
    resp = _probe_claude(
        tmp_path, _one_hook("PreToolUse", f"echo '{stdout}'", matcher="Bash")
    )
    assert resp.errors and resp.errors[0].code is ProbeErrorCode.ERR_BAD_CONTRACT


def test_probe_accepts_plain_text_subagent_start(tmp_path: Path) -> None:
    resp = _probe_claude(tmp_path, _one_hook("SubagentStart", "echo 'context text'"))
    assert resp.rc == 0


def test_probe_hooks_do_not_inherit_credential_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROBE_TEST_API_TOKEN", "x")
    monkeypatch.setenv("OPENAI_IDENTITY_TOKEN_FILE", "x")
    resp = _probe_claude(
        tmp_path,
        _one_hook(
            "Stop",
            '[ -z "$PROBE_TEST_API_TOKEN" ] && [ -z "$OPENAI_IDENTITY_TOKEN_FILE" ]',
        ),
    )
    assert resp.rc == 0, [e.message for e in resp.errors]


def test_probe_hooks_get_scratch_project_dir_and_resolved_homes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "/definitely/the/live/project")
    out = tmp_path / "env.txt"
    cmd = f'printf "%s\\n%s\\n%s\\n" "$CLAUDE_PROJECT_DIR" "$CLAUDE_CONFIG_DIR" "$PWD" > {shlex.quote(str(out))}'
    home = _claude_home(tmp_path, _one_hook("Stop", cmd))
    resp = probe_hooks(
        harnesses=("claude",), codex_home=tmp_path / "x", claude_home=home
    )
    assert resp.rc == 0
    proj, conf, pwd = out.read_text().splitlines()
    assert proj != "/definitely/the/live/project"
    assert Path(proj).resolve() == Path(pwd).resolve()
    assert conf == str(home)


def test_probe_errors_never_echo_hook_output_or_command(tmp_path: Path) -> None:
    marker = "SECRETMARKER" + "VALUE"
    resp = _probe_claude(tmp_path, _one_hook("Stop", f"echo {marker} >&2; exit 3"))
    blob = resp.model_dump_json()
    assert marker not in blob and resp.rc == 1
    (tmp_path / "second").mkdir()
    resp = _probe_claude(
        tmp_path / "second", _one_hook("PreToolUse", f"echo {marker}", matcher="Bash")
    )
    assert marker not in resp.model_dump_json() and resp.rc == 1


def test_probe_survives_undecodable_output(tmp_path: Path) -> None:
    resp = _probe_claude(
        tmp_path,
        {
            **_one_hook("Stop", "printf '\\377\\376'"),
            **_one_hook("SessionEnd", "true"),
        },
    )
    assert resp.hooks_probed == 2


def test_probe_rejects_unknown_harness_name(tmp_path: Path) -> None:
    resp = probe_hooks(harnesses=("clade",), codex_home=tmp_path, claude_home=tmp_path)
    assert resp.rc == 1
    assert resp.errors[0].code is ProbeErrorCode.ERR_CONFIG_UNREADABLE


def test_probe_requested_claude_without_binary_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("codex_trust.probe._claude_installed", lambda: False)
    home = _claude_home(tmp_path, _one_hook("Stop", "true"))
    explicit = probe_hooks(
        harnesses=("claude",),
        codex_home=tmp_path / "x",
        claude_home=home,
        require_harnesses=True,
    )
    assert explicit.rc == 1
    default = probe_hooks(
        harnesses=("claude",), codex_home=tmp_path / "x", claude_home=home
    )
    assert default.rc == 0 and default.hooks_probed == 0


def test_probe_skips_non_command_codex_handlers(tmp_path: Path) -> None:
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    rows = [
        {
            "key": "mcp-hook",
            "eventName": "preToolUse",
            "handlerType": "mcp",
            "enabled": True,
            "trustStatus": "trusted",
        }
    ]
    resp = probe_hooks(
        harnesses=("codex",),
        codex_home=codex_home,
        claude_home=tmp_path / "x",
        codex_rows=lambda _h, _c: rows,
    )
    assert resp.rc == 0 and resp.hooks_probed == 0


def test_cutoff_is_scoped_per_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    a, b = tmp_path / "a", tmp_path / "b"
    record_trust_change("a", now_ns=5_000_000_000, codex_home=a)
    assert read_trust_changed_ns(a) == 5_000_000_000
    assert read_trust_changed_ns(b) is None


def test_stale_scan_reports_incomplete_when_ps_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from codex_trust.sessions import SessionScanError

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = (tmp_path / "codex").resolve()
    record_trust_change("t", now_ns=int(time.time() * 1e9), codex_home=home)

    def boom() -> str:
        raise SessionScanError("ps exited 1")

    resp = list_stale_sessions(codex_home=home, ps_runner=boom)
    assert resp.rc == 1
    assert "incomplete" in (resp.errors[0].message or "")


def test_corrupt_cutoff_marker_is_a_failure_not_an_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = (tmp_path / "codex").resolve()
    from codex_trust.sessions import trust_changed_path

    p = trust_changed_path(home)
    p.parent.mkdir(parents=True)
    p.write_text("{not json")
    resp = list_stale_sessions(codex_home=home, ps_runner=lambda: "")
    assert resp.rc == 1


def test_stale_session_output_omits_command_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = (tmp_path / "codex").resolve()
    now = time.time()
    record_trust_change("t", now_ns=int(now * 1e9), codex_home=home)
    out = _ps_line(77, 1, now - 3600, "codex --no-daemon inline-prompt-text")
    resp = list_stale_sessions(codex_home=home, ps_runner=lambda: out)
    assert "inline-prompt-text" not in resp.model_dump_json()


def test_cli_rejects_repair_with_stale_sessions_and_unknown_harness(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from codex_trust.cli import main

    for argv in (
        ["hook-trust", "--repair", "--stale-sessions"],
        ["hook-probe", "--harness", "clade"],
    ):
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2


def test_probe_pool_is_bounded_by_workers(tmp_path: Path) -> None:
    hooks = {"Stop": [{"hooks": [{"type": "command", "command": "true"}] * 6}]}
    resp = _probe_claude(tmp_path, hooks, workers=2)
    assert resp.hooks_probed == 6 and resp.rc == 0


def test_doctor_fails_for_explicit_invalid_codex_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doctor = _doctor_module()
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "missing-home"))
    errs, _ = doctor.check_codex_hook_trust(REPO_ROOT)
    assert errs and "CODEX_HOME" in errs[0]
    # an unset CODEX_HOME on a host without a Codex home still skips
    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    errs, _ = doctor.check_codex_hook_trust(REPO_ROOT)
    assert errs == []


def test_trust_repair_never_prunes_on_incomplete_hooks_list(tmp_path: Path) -> None:
    codex_home, _leg, client, key = _trust_fixture(tmp_path, with_content_hash=True)
    for payload in (
        {"data": []},
        {"data": [{}]},
        {"data": [{"hooks": [], "errors": [{"message": "scope failed"}]}]},
    ):
        client.hooks_list = lambda _cwd, _p=payload: _p  # type: ignore[method-assign]
        resp = repair_hook_trust(cwd=tmp_path, codex_home=codex_home, client=client)
        assert resp.rc == 1 and resp.applied is False
        assert resp.errors[0].code is CodexTrustErrorCode.ERR_RPC_FAILED
        assert key in (codex_home / "config.toml").read_text()


def test_identical_reapply_requires_trust_state_to_already_match() -> None:
    from codex_trust.trust import _upserts_match_config

    cfg = {
        "hooks": {"state": {"k": {"trusted_hash": "h", "trusted_content_hash": "c"}}}
    }
    assert _upserts_match_config(cfg, {"k": ("h", "c")})
    assert not _upserts_match_config(cfg, {"k": ("h2", "c")})
    assert not _upserts_match_config(cfg, {"k": ("h", "c2")})
    assert not _upserts_match_config(cfg, {"new": ("h", None)})
    assert not _upserts_match_config({}, {"k": ("h", None)})


def test_probe_pool_never_exceeds_requested_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from codex_trust import probe as probe_mod

    live = peak = 0
    lock = threading.Lock()
    real = probe_mod.run_one

    def tracked(*a: Any, **k: Any) -> Any:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        try:
            time.sleep(0.05)
            return real(*a, **k)
        finally:
            with lock:
                live -= 1

    monkeypatch.setattr(probe_mod, "run_one", tracked)
    hooks = {"Stop": [{"hooks": [{"type": "command", "command": "true"}] * 8}]}
    resp = _probe_claude(tmp_path, hooks, workers=2)
    assert resp.hooks_probed == 8 and peak <= 2


@pytest.mark.parametrize(
    ("payload", "diagnostic"),
    [
        ("null", "expected a JSON object"),
        ("[]", "expected a JSON object"),
        ("1", "expected a JSON object"),
        (
            '{"findings":[{"key":"x","status":"bogus","issue":"invalid status","advisory":true}]}',
            "CodexTrustResponse schema",
        ),
        (
            '{"findings":"bad","errors":"bad","stale_sessions":{}}',
            "CodexTrustResponse schema",
        ),
        (
            '{"findings":[],"errors":[{}],"stale_sessions":[]}',
            "CodexTrustResponse schema",
        ),
        (
            '{"findings":[],"errors":[],"stale_sessions":[null]}',
            "CodexTrustResponse schema",
        ),
    ],
)
def test_doctor_rejects_malformed_trust_json(
    tmp_path, monkeypatch, payload, diagnostic
):
    import subprocess

    fields = json.loads(payload)
    if isinstance(fields, dict):
        payload = json.dumps(
            {
                "command": "hook-trust",
                "rc": 0,
                "codex_home": str(tmp_path),
                "cwd": ".",
                "applied": False,
                "timestamp": "20261203T010101.000000000Z",
                "timestamp_unix_ns": 0,
                "returns": [],
                "errors": [],
                **fields,
            }
        )
    doctor = _doctor_module()
    (tmp_path / "config.toml").touch()
    (tmp_path / "hooks.json").touch()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(doctor, "_live_host_skipped", lambda: False)
    monkeypatch.setattr(doctor.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(doctor, "_codex_trust_python", lambda _: sys.executable)
    monkeypatch.setattr(
        doctor,
        "_run_codex_trust_cli",
        lambda *args: subprocess.CompletedProcess([], 0, payload, ""),
    )
    errors, _ = doctor.check_codex_hook_trust(REPO_ROOT)
    assert errors and diagnostic in errors[0]


def test_replay_requires_live(tmp_path, monkeypatch):
    from codex_trust import cli

    monkeypatch.setattr(
        cli, "probe_hooks", lambda **kwargs: pytest.fail("unexpected replay")
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(["hook-probe", "--json"])
    assert exc.value.code == 2


@pytest.mark.parametrize("command", ["hook-trust", "plugin-update"])
@pytest.mark.parametrize(
    ("child_rc", "output", "expected_rc"),
    [
        (0, "[]", 0),
        (
            7,
            '[{"address":"t1","name":"fixture","status":"failed","reason":"timeout","replacement":null}]',
            7,
        ),
        (0, "{}", 1),
        (127, "", 127),
        (None, "", 1),
    ],
)
def test_mutation_json_includes_final_restart_outcome(
    monkeypatch, capsys, command, child_rc, output, expected_rc
):
    import subprocess

    from codex_trust import cli

    response = cli.CodexTrustResponse.model_validate(
        {
            "command": command,
            "applied": True,
            "repaired_keys": ["test"],
            "rc": 0,
            "cwd": ".",
            "codex_home": "sample home",
            "timestamp": "20261203T010101.000000000Z",
            "timestamp_unix_ns": 0,
            "errors": [],
            "returns": [],
        }
    )
    monkeypatch.setattr(cli, "_configure_logging", lambda **kwargs: None)

    def mutate(*args, **kwargs):
        return response

    monkeypatch.setattr(cli, "repair_hook_trust", mutate)
    monkeypatch.setattr(cli, "update_plugin", mutate)

    def run(argv, **kwargs):
        assert argv[-2:] == ["codex:restart-stale", "--json"]
        assert kwargs["env"]["CODEX_HOME"] == "sample home"
        assert not capsys.readouterr().out
        if child_rc is None:
            raise FileNotFoundError("mise")
        return subprocess.CompletedProcess(argv, child_rc, output.encode())

    monkeypatch.setattr(cli.subprocess, "run", run)
    argv = (
        ["hook-trust", "--repair"]
        if command == "hook-trust"
        else ["plugin-update", "example", "--apply"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main([*argv, "--json"])
    report = json.loads(capsys.readouterr().out)
    assert report["rc"] == exc.value.code == expected_rc
    assert report["applied"] and report["repaired_keys"] == ["test"]
    assert report["restart_tabs"] == (
        json.loads(output) if output.startswith("[") else None
    )
    assert [e["code"] for e in report["errors"]] == (
        ["ERR_RESTART_FAILED"] if expected_rc else []
    )
    if child_rc is None:
        assert "CODEX_HOME='sample home'" in report["errors"][0]["message"]


def test_doctor_declared_hook_parser_matches_the_trust_library(tmp_path: Path) -> None:
    """The doctor's stdlib parser and codex_trust must agree on every field, or the info lines lie."""
    from codex_trust.trust import _declared_user_hooks

    doc = _doctor_module()
    (tmp_path / "dcg-hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|apply_patch",
                            "hooks": [
                                {"type": "command", "command": "guard", "timeout": 5},
                                {"type": "prompt", "prompt": "not a command"},
                            ],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "learn-hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {"type": "command", "command": "learn", "async": True}
                            ]
                        }
                    ],
                    "SessionStart": [
                        {"hooks": [{"command": "start"}]},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    parsed = doc.codex_declared_hook_set(tmp_path)
    assert parsed == set(
        _declared_user_hooks(tmp_path)
    )  # well-formed: strict and lenient agree
    assert parsed == {
        ("preToolUse", "Bash|apply_patch", "guard", 5, False),
        ("stop", None, "learn", 600, True),
        ("sessionStart", None, "start", 600, False),
    }


def test_doctor_reports_branch_hook_changes_as_info(tmp_path: Path) -> None:
    doc = _doctor_module()

    def declaration(root: Path, commands: list[str]) -> Path:
        root.mkdir()
        (root / "dcg-hooks.json").write_text('{"hooks": {}}', encoding="utf-8")
        hooks = [{"hooks": [{"type": "command", "command": c}]} for c in commands]
        (root / "learn-hooks.json").write_text(
            json.dumps({"hooks": {"SessionStart": hooks}}), encoding="utf-8"
        )
        return root

    branch = declaration(tmp_path / "branch", ["kept", "added"])
    deployed = declaration(tmp_path / "deployed", ["kept", "dropped"])
    assert doc.codex_branch_hook_notes(branch, deployed) == [
        "declared, deploys after merge: sessionStart - added",
        "removed on this branch, stays live until merge: sessionStart - dropped",
    ]
    assert doc.codex_branch_hook_notes(branch, branch) == []


def test_doctor_linked_worktree_detection_fails_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a real linked worktree selects the deployed declaration; git errors and GIT_DIR stay strict."""
    import subprocess

    doc = _doctor_module()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert doc._is_linked_worktree(tmp_path) is False  # not a git checkout: git fails

    main, wt, other = tmp_path / "main", tmp_path / "wt", tmp_path / "other"
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    for repo in (main, other):
        subprocess.run([*git, "init", "-q", str(repo)], check=True)
        subprocess.run(
            [*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"],
            check=True,
        )
    subprocess.run(
        [*git, "-C", str(main), "worktree", "add", "-q", str(wt)], check=True
    )
    assert doc._is_linked_worktree(wt) is True
    assert doc._is_linked_worktree(main) is False
    # An inherited GIT_DIR naming another repository must not turn the main checkout into a "worktree".
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert doc._is_linked_worktree(main) is False


def test_doctor_declared_hook_parser_never_crashes_on_malformed_entries(
    tmp_path: Path,
) -> None:
    """Info lines come before the trust verdict, so a malformed declaration must not crash the gate."""
    doc = _doctor_module()
    (tmp_path / "dcg-hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": None}, {"hooks": 5}]}}),
        encoding="utf-8",
    )
    (tmp_path / "learn-hooks.json").write_text(
        json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"command": "x", "timeout": {"s": 1}}]}]}}
        ),
        encoding="utf-8",
    )
    assert doc.codex_declared_hook_set(tmp_path) == set()
