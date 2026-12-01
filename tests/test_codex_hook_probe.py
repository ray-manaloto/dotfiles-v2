"""Tests for the live hook probe, stale-session detection, and doctor/check agreement."""

from __future__ import annotations

import importlib.util
import json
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
from dotfiles_py.generated import (
    CodexTrustErrorCode,
    CodexTrustReturnCode,
    ProbeErrorCode,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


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
            "timeoutSec": 5,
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
    assert read_trust_changed_ns() is None
    quiet = list_stale_sessions(codex_home=tmp_path, ps_runner=lambda: out)
    assert quiet.stale_sessions == []
    record_trust_change("test", now_ns=int(now * 1e9))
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
    assert read_trust_changed_ns() is not None
    assert sorted(s.pid for s in resp.stale_sessions) == [501, 502]
    assert any(
        r.code is CodexTrustReturnCode.RET_RESTART_SESSIONS for r in resp.returns
    )
    # A no-op repair must not move the trust-changed timestamp.
    before = read_trust_changed_ns()
    again = repair_hook_trust(
        cwd=tmp_path, codex_home=codex_home, client=client, ps_runner=lambda: ""
    )
    assert again.applied is False
    assert read_trust_changed_ns() == before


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


def test_probe_timeout_cap_fits_doctor_budget() -> None:
    import re

    from codex_trust.probe import MAX_TIMEOUT_CAP_SEC

    src = (
        Path(__file__).resolve().parents[1] / "tasks/py/doctor_checks.py"
    ).read_text()
    m = re.search(r'\["hook-probe", "--json"\], (\d+)\)', src)
    assert m
    budget = int(m.group(1))
    assert budget >= MAX_TIMEOUT_CAP_SEC + 30


def test_hk_pkl_pins_codex_hooks_live_step() -> None:
    text = (Path(__file__).resolve().parents[1] / "hk.pkl").read_text()
    assert text.count("codex-hooks-live") >= 2  # fastSteps entry + prePushExcluded
    assert "codex-hook-probe" in text  # post-merge step


def test_record_trust_change_never_moves_cutoff_backwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    record_trust_change("later command", now_ns=2_000_000_000_000)
    record_trust_change("earlier command finishing last", now_ns=1_000_000_000_000)
    assert read_trust_changed_ns() == 2_000_000_000_000
    record_trust_change("newer", now_ns=3_000_000_000_000)
    assert read_trust_changed_ns() == 3_000_000_000_000
