"""Harness version lookup, the deps:audit native-harness fix, and the release.detected event emitter."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tasks_py_loader import load_module

from deps_audit import auditor
from deps_audit import harness_versions as hv
from deps_audit import harness_watch as hw
from dotfiles_py.generated.deps_audit_schema import DepsAuditStatus

event_source = load_module("event_source")

RESPONSES = {
    "https://downloads.claude.ai/claude-code-releases/latest": "2.1.334\n",
    "https://api.github.com/repos/openai/codex/releases/latest": json.dumps(
        {
            "tag_name": "rust-v0.173.0",
            "html_url": "https://github.com/openai/codex/releases/tag/rust-v0.173.0",
        }
    ),
    "https://opencode.ai/update/api/latest/cli/npm": json.dumps({"version": "2.4.3"}),
}


def fake_get(url: str) -> str | None:
    if "antigravity-cli-auto-updater" in url:
        return json.dumps({"version": "1.5.22"})
    return RESPONSES.get(url)


def must(latest: hv.Latest | None) -> hv.Latest:
    assert latest is not None
    return latest


def test_fetch_latest_per_harness() -> None:
    assert must(hv.fetch_latest("claude", fake_get))[0] == "2.1.334"
    codex = must(hv.fetch_latest("codex", fake_get))
    assert (codex[0], codex[1].endswith("rust-v0.173.0")) == (
        "0.173.0",
        True,
    )
    assert must(hv.fetch_latest("opencode", fake_get))[0] == "2.4.3"
    assert must(hv.fetch_latest("agy", fake_get))[0] == "1.5.22"
    assert hv.fetch_latest("zcode", fake_get) is None
    assert hv.fetch_latest("claude", lambda _u: None) is None


@pytest.mark.parametrize(
    ("latest", "installed", "newer"),
    [
        ("2.1.334", "2.1.331", True),
        ("2.1.334", "2.1.334", False),
        ("0.173.0", "0.9.0", True),  # numeric, not lexical
        ("1.0.0", "1.0.0-rc.1", True),
        ("1.0.0-rc.1", "1.0.0", False),
        (None, "1.0.0", False),
        ("1.0.0", None, False),
    ],
)
def test_is_newer(latest: str | None, installed: str | None, newer: bool) -> None:
    assert hv.is_newer(latest, installed) is newer


def test_audit_reports_outdated_and_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """Red before the fix: latest_version was hard-coded None so nothing was ever OUTDATED."""
    installed = {"claude": "2.1.300", "codex": "0.173.0"}
    monkeypatch.setattr(
        auditor.shutil, "which", lambda n: f"/bin/{n}" if n in installed else None
    )
    monkeypatch.setattr(
        auditor.subprocess,
        "check_output",
        lambda cmd, **_k: f"{Path(cmd[0]).name} {installed[Path(cmd[0]).name]}\n",
    )
    monkeypatch.setattr(hv, "http_get", fake_get)
    monkeypatch.setattr(
        hv, "fetch_latest", lambda tool, get=fake_get: _orig_fetch(tool)
    )
    rows = {i.name: i for i in auditor._audit_native_harnesses()}
    assert rows["claude"].status == DepsAuditStatus.OUTDATED
    assert rows["claude"].latest_version == "2.1.334"
    assert rows["codex"].status == DepsAuditStatus.CURRENT
    assert (rows["codex"].release_url or "").endswith("rust-v0.173.0")
    assert rows["agy"].status == DepsAuditStatus.UNKNOWN  # not installed


_real_fetch = hv.fetch_latest


def _orig_fetch(tool: str):
    return _real_fetch(tool, fake_get)


def test_audit_offline_makes_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        auditor.shutil, "which", lambda n: "/bin/x" if n == "claude" else None
    )
    monkeypatch.setattr(
        auditor.subprocess, "check_output", lambda *_a, **_k: "claude 2.1.300\n"
    )

    def boom(*_a, **_k):
        raise AssertionError("network lookup in offline mode")

    monkeypatch.setattr(hv, "fetch_latest", boom)
    claude = {i.name: i for i in auditor._audit_native_harnesses(offline=True)}[
        "claude"
    ]
    assert (claude.current_version, claude.latest_version) == ("2.1.300", None)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("DOTFILES_EVENT_HOOKS_DIR", raising=False)
    return tmp_path


def events(tmp: Path) -> list[dict]:
    log = tmp / "state" / "dotfiles-v2" / "events" / "events.jsonl"
    return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


def run(state, tool="claude", installed="2.1.334", **kw):
    return hw.check_tool(
        tool,
        state,
        emit=kw.pop("emit", True),
        upgrade=kw.pop("upgrade", False),
        dry_run=kw.pop("dry_run", False),
        get=fake_get,
        installed=lambda _t: installed,
        event_source=event_source,
    )


def test_first_sight_records_baseline_without_event(env: Path) -> None:
    state: dict[str, str] = {}
    run(state)
    assert state == {"claude": "2.1.334"}
    assert events(env) == []


def test_new_release_emits_event_with_required_fields_once(env: Path) -> None:
    state = {"claude": "2.1.331"}
    run(state)
    run(state)  # same release again: no duplicate
    (ev,) = events(env)
    assert ev["type"] == "dev.dotfiles-v2.release.detected"
    assert ev["data"] == {
        "tool": "claude",
        "old_version": "2.1.331",
        "new_version": "2.1.334",
        "notes_url": "https://github.com/anthropics/claude-code/blob/main/CHANGELOG.md",
    }
    assert state["claude"] == "2.1.334"


def test_event_fires_even_when_native_autoupdate_already_installed_it(
    env: Path,
) -> None:
    state = {"claude": "2.1.331"}
    run(state, installed="2.1.334")
    assert len(events(env)) == 1


def test_hook_subscriber_receives_the_event(env: Path) -> None:
    hooks = (
        env / "config" / "dotfiles-v2" / "hooks" / "dev.dotfiles-v2.release.detected.d"
    )
    hooks.mkdir(parents=True)
    hooks.chmod(0o755)
    hook = hooks / "10-record"
    out = env / "hook-out.json"
    hook.write_text(f"#!/bin/sh\ncat > {out}\n")
    hook.chmod(0o755)
    run({"claude": "2.1.331"})
    assert json.loads(out.read_text())["data"]["new_version"] == "2.1.334"


def test_no_emit_and_dry_run_write_nothing(env: Path) -> None:
    state = {"claude": "2.1.331"}
    run(state, emit=False)
    run(state, dry_run=True)
    assert events(env) == [] and state == {"claude": "2.1.331"}


def test_lookup_failure_is_reported_not_silent(env: Path) -> None:
    msgs, failed = hw.check_tool(
        "claude",
        {},
        emit=True,
        upgrade=True,
        dry_run=False,
        get=lambda _u: None,
        installed=lambda _t: "1.0.0",
    )
    assert failed and "lookup failed" in msgs[0]


def test_upgrade_runs_only_when_behind(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hw, "run_upgrade", lambda t: calls.append(t) or 0)
    run({"claude": "2.1.334"}, installed="2.1.331", upgrade=True)
    run({"claude": "2.1.334"}, installed="2.1.334", upgrade=True)
    assert calls == ["claude"]


def test_failed_upgrade_sets_failure(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hw, "run_upgrade", lambda _t: 3)
    _msgs, failed = run({"claude": "2.1.334"}, installed="2.1.331", upgrade=True)
    assert failed


def test_state_roundtrip_and_corrupt_state(tmp_path: Path) -> None:
    p = tmp_path / "s" / "state.json"
    hw.save_state(p, {"claude": "1.0.0"})
    assert hw.load_state(p) == {"claude": "1.0.0"}
    p.write_text("not json")
    assert hw.load_state(p) == {}
    assert (tmp_path / "s" / "state.corrupt").exists()


def test_missing_event_source_still_upgrades_and_retries(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hw, "run_upgrade", lambda t: calls.append(t) or 0)
    state = {"claude": "2.1.300"}
    _msgs, failed = hw.check_tool(
        "claude",
        state,
        emit=True,
        upgrade=True,
        dry_run=False,
        get=fake_get,
        installed=lambda _t: "2.1.334" if calls else "2.1.331",
        event_source=None,
    )
    assert failed and calls == ["claude"]
    assert state["claude"] == "2.1.300"  # not advanced, so the next run retries


def test_emit_oserror_is_contained(env: Path) -> None:
    class Boom:
        @staticmethod
        def emit(*_a, **_k):
            raise OSError("disk full")

    state = {"claude": "2.1.300"}
    _msgs, failed = hw.check_tool(
        "claude",
        state,
        emit=True,
        upgrade=False,
        dry_run=False,
        get=fake_get,
        installed=lambda _t: "2.1.334",
        event_source=Boom,
    )
    assert failed and state["claude"] == "2.1.300"


def test_upgrade_that_leaves_old_version_is_a_failure(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hw, "run_upgrade", lambda _t: 0
    )  # installer swallowed its error
    _msgs, failed = run({"claude": "2.1.334"}, installed="2.1.331", upgrade=True)
    assert failed


def test_prerelease_numeric_order() -> None:
    assert hv.is_newer("1.0.0-beta.10", "1.0.0-beta.9")
    assert not hv.is_newer("1.0.0-beta.9", "1.0.0-beta.10")


def test_upgrade_that_leaves_no_runnable_binary_is_a_failure(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hw, "run_upgrade", lambda t: calls.append(t) or 0)
    _msgs, failed = hw.check_tool(
        "claude",
        {"claude": "2.1.334"},
        emit=False,
        upgrade=True,
        dry_run=False,
        get=fake_get,
        installed=lambda _t: None if calls else "2.1.331",
        event_source=None,
    )
    assert failed


def test_dry_run_leaves_corrupt_state_in_place(tmp_path: Path) -> None:
    p = tmp_path / "state.json"
    p.write_text("not json")
    assert hw.load_state(p, quarantine=False) == {}
    assert p.exists() and not p.with_suffix(".corrupt").exists()


def test_agy_platform_is_none_on_unsupported_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hv.platform, "system", lambda: "FreeBSD")
    assert hv.agy_platform() is None
    assert hv.fetch_latest("agy", fake_get) is None
    monkeypatch.setattr(hv.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hv.platform, "machine", lambda: "arm64")
    assert hv.agy_platform() == "darwin_arm64"


def test_http_get_turns_http_protocol_errors_into_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client

    def boom(*_a, **_k):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(hv.urllib.request, "urlopen", boom)
    assert hv.http_get("https://example.invalid/x") is None


def test_hyphenated_prerelease_is_parsed_and_ordered() -> None:
    assert hv.parse_version("v1.2.3-beta-hotfix") == "1.2.3-beta-hotfix"
    assert hv.is_newer("1.2.3", "1.2.3-beta-hotfix")


def test_state_write_failure_does_not_stop_the_loop(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake_check(tool, state, **_k):
        seen.append(tool)
        return [f"{tool}: ok"], False

    def bad_save(_p, _s):
        raise OSError("disk full")

    monkeypatch.setattr(hw, "check_tool", fake_check)
    monkeypatch.setattr(hw, "save_state", bad_save)
    monkeypatch.setattr(hw, "load_event_source", lambda: None)
    assert hw.main(["--emit"]) == 1
    assert seen == list(hv.HARNESSES)


def _fake_run(responses):
    calls: list[list[str]] = []

    def run_(argv, **_k):
        calls.append(list(argv))
        out, rc = responses(argv)

        class R:
            returncode = rc
            stdout = out

        return R()

    return run_, calls


def test_container_upgrade_execs_in_place_as_dev(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_, calls = _fake_run(lambda a: ("true\n" if "inspect" in a else "", 0))
    monkeypatch.setattr(hw.subprocess, "run", run_)
    msg, failed = hw.upgrade_container(
        "ctr-mac", ["docker", "--context", "desktop-linux"]
    )
    assert not failed and "in place" in msg
    ex = calls[1]
    assert ex[:4] == ["docker", "--context", "desktop-linux", "exec"]
    assert "container=docker" in ex and "-u" in ex and "dev" in ex
    flat = " ".join(c for call in calls for c in call)
    assert "--privileged" not in flat
    assert not {"rm", "run", "create", "restart"} & {c for call in calls for c in call}
    assert "--emit" not in flat and "--scheduled" not in flat


@pytest.mark.parametrize("tools", [[], ["codex"], ["codex", "agy"]])
def test_container_upgrade_preserves_selection(env, monkeypatch, tools) -> None:
    run_, calls = _fake_run(lambda _: ("true\n", 0))
    monkeypatch.setattr(hw.subprocess, "run", run_)
    monkeypatch.setattr(hw, "check_tool", lambda *a, **kw: ([], False))
    args = [arg for tool in tools for arg in ("--tool", tool)]
    assert hw.main(["--containers", "local", *args]) == 0
    command = "MISE_YES=1 mise run bootstrap:upgrade"
    assert [a[-1] for a in calls if "exec" in a] == (
        [f"{command} --tool {tool}" for tool in tools] or [command]
    )


def test_stopped_or_missing_container_is_skipped_not_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_, calls = _fake_run(lambda a: ("false\n", 0))
    monkeypatch.setattr(hw.subprocess, "run", run_)
    msg, failed = hw.upgrade_container("ctr-pc", ["docker"])
    assert not failed and "skipped" in msg and len(calls) == 1


def test_one_container_failure_does_not_block_the_other(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake(label, _docker, tool=None):
        seen.append(label)
        return (f"{label}: x", label == "ctr-mac")

    monkeypatch.setattr(hw, "upgrade_container", fake)
    monkeypatch.setattr(hw, "check_tool", lambda t, s, **_k: ([f"{t}: ok"], False))
    assert hw.main(["--containers", "all"]) == 1
    assert seen == ["ctr-mac", "ctr-pc"]


def test_hyphenated_prerelease_longer_identifier_sorts_higher() -> None:
    assert hv.is_newer("1.2.3-beta-hotfix", "1.2.3-beta")
    assert hv.is_newer("1.2.3", "1.2.3-beta-hotfix")
