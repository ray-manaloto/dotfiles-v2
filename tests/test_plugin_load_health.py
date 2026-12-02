"""plugin-load-health: fail on any plugin load note or error, allow only upstream-backed exceptions."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
ALLOWLIST = "unix/home/.config/mise/assets/plugin-load-allowlist.json"
UPSTREAM = "https://github.com/google/elephant-goldfish-model/issues/126"


def _doctor() -> Any:
    spec = importlib.util.spec_from_file_location(
        "doctor_checks", REPO / "tasks" / "py" / "doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _entry(**over: str) -> dict[str, str]:
    base = {
        "harness": "claude",
        "plugin": "egm@egm",
        "type": "folder-shadowed-by-manifest",
        "component": "agents",
        "upstream": UPSTREAM,
        "reason": "intentional upstream layout",
    }
    base.update(over)
    return base


def _repo(tmp_path: Path, entries: list[dict[str, str]]) -> Path:
    assets = tmp_path / "unix/home/.config/mise/assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "plugin-load-allowlist.json").write_text(
        json.dumps({"$schema": "x", "entries": entries}), encoding="utf-8"
    )
    (assets / "reviewer-plugins.json").write_text(
        json.dumps(
            {
                "claude": {"plugins": ["egm@egm", "other@mkt"]},
                "agy": {"plugins": ["egm"]},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "schemas").mkdir(exist_ok=True)
    (tmp_path / "schemas/plugin-load-allowlist.schema.json").write_text(
        (REPO / "schemas/plugin-load-allowlist.schema.json").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    return tmp_path


def _runner(payloads: dict[str, Any]):
    def run(argv: list[str], **_: Any) -> Any:
        name = Path(argv[0]).name
        if name not in payloads:
            raise AssertionError(f"unexpected probe {argv}")
        payload = payloads[name]
        if isinstance(payload, SimpleNamespace):
            return payload
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    return run


NOTE = {
    "id": "egm@egm",
    "notes": ['Default agents/ folder is ignored because the manifest sets "agents"'],
    "noteDetails": [{"type": "folder-shadowed-by-manifest", "component": "agents"}],
}
CLEAN = {"id": "other@mkt", "version": "1"}


def _run(mod: Any, repo: Path, payloads: dict[str, Any], monkeypatch: Any):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    return mod.check_plugin_load_health(
        repo,
        which=lambda name: f"/bin/{name}" if name in payloads else None,
        runner=_runner(payloads),
    )


def test_note_without_allowlist_fails(tmp_path: Path, monkeypatch: Any) -> None:
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, []), {"claude": [NOTE, CLEAN]}, monkeypatch
    )
    assert any("egm@egm" in e and "folder-shadowed-by-manifest" in e for e in errors)
    assert warnings == []


def test_allowlisted_note_warns(tmp_path: Path, monkeypatch: Any) -> None:
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [NOTE, CLEAN]}, monkeypatch
    )
    assert errors == []
    assert len(warnings) == 1 and UPSTREAM in warnings[0] and "WARN" in warnings[0]


def test_stale_entry_for_installed_plugin_warns(
    tmp_path: Path, monkeypatch: Any
) -> None:
    errors, warnings, _ = _run(
        _doctor(),
        _repo(tmp_path, [_entry()]),
        {"claude": [{"id": "egm@egm"}, CLEAN]},
        monkeypatch,
    )
    assert errors == [] and any("stale allowlist entry" in w for w in warnings)


def test_stale_entry_for_absent_plugin_warns(tmp_path: Path, monkeypatch: Any) -> None:
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [CLEAN]}, monkeypatch
    )
    assert errors == [] and any("stale allowlist entry" in w for w in warnings)


def test_no_harness_cli_skips(tmp_path: Path, monkeypatch: Any) -> None:
    errors, warnings, msg = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {}, monkeypatch
    )
    assert errors == [] and warnings == [] and msg.startswith("SKIP")


def test_ci_skips_live_probe_but_keeps_static_guard(
    tmp_path: Path, monkeypatch: Any
) -> None:
    mod = _doctor()
    monkeypatch.setenv("CI", "1")
    errors, _, msg = mod.check_plugin_load_health(
        _repo(tmp_path, [_entry(upstream="TBD")]),
        which=lambda _: "/bin/claude",
        runner=_runner({}),
    )
    assert "CI" in msg and any("upstream" in e for e in errors)


def test_probe_failure_is_an_error(tmp_path: Path, monkeypatch: Any) -> None:
    bad = SimpleNamespace(returncode=2, stdout="", stderr="boom")
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": bad}, monkeypatch)
    assert any("exited 2" in e for e in errors)


def test_error_key_without_note_details_fails(tmp_path: Path, monkeypatch: Any) -> None:
    errors, _, _ = _run(
        _doctor(),
        _repo(tmp_path, []),
        {"claude": [{"id": "other@mkt", "errors": ["bad manifest"]}]},
        monkeypatch,
    )
    assert any("other@mkt" in e for e in errors)


def test_allowlist_is_scoped_to_its_component(tmp_path: Path, monkeypatch: Any) -> None:
    skills = {
        "id": "egm@egm",
        "noteDetails": [{"type": "folder-shadowed-by-manifest", "component": "skills"}],
    }
    errors, _, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [skills]}, monkeypatch
    )
    assert any("skills: folder-shadowed-by-manifest" in e for e in errors)


def test_typed_error_details_match_by_type_and_component(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {
        "id": "other@mkt",
        "errorDetails": [{"type": "hook-load-failed", "component": "hooks"}],
    }
    entry = _entry(plugin="other@mkt", type="hook-load-failed", component="hooks")
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [entry]), {"claude": [item]}, monkeypatch
    )
    assert errors == [] and len(warnings) == 1
    (tmp_path / "unix/home/.config/mise/assets/plugin-load-allowlist.json").write_text(
        json.dumps({"$schema": "x", "entries": []}), encoding="utf-8"
    )
    errors, _, _ = _run(_doctor(), tmp_path, {"claude": [item]}, monkeypatch)
    assert any("hooks: hook-load-failed" in e for e in errors)


def test_error_next_to_allowlisted_note_still_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    both = {**NOTE, "errors": ["failed to load hooks"]}
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [both, CLEAN]}, monkeypatch
    )
    assert any("errors" in e and "egm@egm" in e for e in errors)
    assert len(warnings) == 1


@pytest.mark.parametrize(
    "payload", [None, {"errors": ["boom"]}, {"installed": "x"}, ["str"]]
)
def test_unrecognised_listing_shape_fails_closed(
    tmp_path: Path, monkeypatch: Any, payload: Any
) -> None:
    errors, _, msg = _run(
        _doctor(), _repo(tmp_path, []), {"claude": payload}, monkeypatch
    )
    assert any("unrecognised" in e for e in errors)
    assert msg.startswith("SKIP")


def test_agy_bare_plugin_name_is_accepted(tmp_path: Path) -> None:
    errors, _ = _doctor().check_plugin_load_allowlist(
        _repo(tmp_path, [_entry(harness="agy", plugin="egm")])
    )
    assert errors == []


def test_schema_change_is_enforced(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_entry(reason="ten chars!")])
    schema_path = repo / "schemas/plugin-load-allowlist.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["$defs"]["PluginLoadAllowlistEntry"]["properties"]["reason"]["minLength"] = (
        40
    )
    schema_path.write_text(json.dumps(schema), encoding="utf-8")
    errors, _ = _doctor().check_plugin_load_allowlist(repo)
    assert any("reason needs at least 40" in e for e in errors)


@pytest.mark.parametrize(
    "bad",
    [
        _entry(upstream="https://github.com/google/elephant-goldfish-model/issues/TBD"),
        _entry(upstream=""),
        _entry(plugin="undeclared@mkt"),
        _entry(plugin="noatsign"),
        _entry(reason="short"),
        _entry(harness="vim"),
    ],
)
def test_static_guard_rejects_bad_entries(tmp_path: Path, bad: dict[str, str]) -> None:
    errors, _ = _doctor().check_plugin_load_allowlist(_repo(tmp_path, [bad]))
    assert errors


def test_static_guard_rejects_duplicates(tmp_path: Path) -> None:
    errors, _ = _doctor().check_plugin_load_allowlist(
        _repo(tmp_path, [_entry(), _entry()])
    )
    assert any("duplicates" in e for e in errors)


def test_real_allowlist_is_valid_and_schema_conformant() -> None:
    errors, entries = _doctor().check_plugin_load_allowlist(REPO)
    assert errors == []
    assert any(e["plugin"] == "egm@egm" for e in entries)
    schema = json.loads(
        (REPO / "schemas/plugin-load-allowlist.schema.json").read_text(encoding="utf-8")
    )
    required = set(schema["$defs"]["PluginLoadAllowlistEntry"]["required"])
    assert all(required <= set(e) for e in entries)


def test_cli_exit_codes(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_entry(upstream="TBD")])
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(REPO / "tasks/py/doctor_checks.py"),
            "plugin-load-health",
        ],
        cwd=repo,
        env={"PATH": "/usr/bin:/bin", "DOTFILES_DOCTOR_SCOPE": "repo"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1 and "upstream" in proc.stderr


def test_malformed_details_do_not_hide_text_diagnostics(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {"id": "other@mkt", "notes": ["x"], "noteDetails": ["bad"]}
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": [item]}, monkeypatch)
    assert any("notes" in e for e in errors)


def test_untyped_entries_are_rejected(tmp_path: Path) -> None:
    errors, _ = _doctor().check_plugin_load_allowlist(
        _repo(tmp_path, [_entry(type="unknown", component="-")])
    )
    assert any("typed note" in e for e in errors)


def test_partial_catalog_and_credentials_redaction(
    tmp_path: Path, monkeypatch: Any
) -> None:
    partial = SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"installed": []}),
        stderr="Warning: failed to list remote marketplace plugins",
    )
    errors, _, _ = _run(
        _doctor(), _repo(tmp_path, []), {"claude": partial}, monkeypatch
    )
    assert not errors
    _, warnings, _ = _run(
        _doctor(), _repo(tmp_path, []), {"claude": partial}, monkeypatch
    )
    assert any("remote catalog unverified" in w for w in warnings)
    leak = SimpleNamespace(
        returncode=1, stdout="", stderr="clone https://user:tok@example.com/r failed"
    )
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": leak}, monkeypatch)
    assert errors and all("tok" not in e for e in errors)


def test_surplus_text_beyond_typed_details_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {
        **NOTE,
        "notes": [
            'Default agents/ folder is ignored because the manifest sets "agents"',
            "another problem",
        ],
    }
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [item]}, monkeypatch
    )
    assert len(warnings) == 1 and any("another problem" in e for e in errors)


def test_missing_claude_cli_warns(tmp_path: Path, monkeypatch: Any) -> None:
    _, warnings, _ = _run(
        _doctor(), _repo(tmp_path, []), {"codex": {"installed": []}}, monkeypatch
    )
    assert any("claude not on PATH" in w for w in warnings)


def test_agy_allowlist_validates_against_real_manifest(tmp_path: Path) -> None:
    repo = _repo(tmp_path, [_entry(harness="agy", plugin="egm")])
    real = REPO / "unix/home/.config/mise/assets/reviewer-plugins.json"
    (repo / "unix/home/.config/mise/assets/reviewer-plugins.json").write_text(
        real.read_text(encoding="utf-8"), encoding="utf-8"
    )
    errors, _ = _doctor().check_plugin_load_allowlist(repo)
    assert errors == []


def test_componentless_typed_note_can_be_allowlisted(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {
        "id": "egm@egm",
        "noteDetails": [{"type": "plugin-agent-setting-deprecated"}],
    }
    entry = _entry(
        plugin="egm@egm", type="plugin-agent-setting-deprecated", component="(none)"
    )
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [entry]), {"claude": [item]}, monkeypatch
    )
    assert errors == [] and len(warnings) == 1


def test_credentials_redacted_before_truncation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    secret_url = "https://user:" + "s" * 300 + "@example.com/r"
    leak = SimpleNamespace(returncode=1, stdout="", stderr=secret_url)
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": leak}, monkeypatch)
    assert errors and all("sss" not in e for e in errors)


@pytest.mark.parametrize(
    "details", ["oops", {"agents": "x"}, ["str"], [{"type": "t"}, 3]]
)
def test_malformed_details_fail(tmp_path: Path, monkeypatch: Any, details: Any) -> None:
    item = {"id": "egm@egm", "noteDetails": details}
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": [item]}, monkeypatch)
    assert errors


def test_string_notes_next_to_typed_details_fail(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {**NOTE, "notes": "unrelated problem"}
    errors, _, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [item]}, monkeypatch
    )
    assert any("unrelated problem" in e for e in errors)


def test_untyped_note_before_typed_text_still_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {
        **NOTE,
        "notes": [
            "another problem",
            'Default agents/ folder is ignored because the manifest sets "agents"',
        ],
    }
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [item]}, monkeypatch
    )
    assert len(warnings) == 1 and any("another problem" in e for e in errors)


def test_listing_level_errors_fail(tmp_path: Path, monkeypatch: Any) -> None:
    payload = {"installed": [CLEAN], "errors": ["marketplace load failed"]}
    errors, _, _ = _run(
        _doctor(), _repo(tmp_path, []), {"claude": payload}, monkeypatch
    )
    assert any("marketplace load failed" in e for e in errors)


def test_query_string_credentials_redacted_in_diagnostics(
    tmp_path: Path, monkeypatch: Any
) -> None:
    item = {
        "id": "o@m",
        "errors": ["fetch https://h.example/x?token=" + "abc" + "def failed"],
    }
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": [item]}, monkeypatch)
    assert errors and all("abcdef" not in e for e in errors)


def test_lookalike_text_is_not_swallowed(tmp_path: Path, monkeypatch: Any) -> None:
    item = {**NOTE, "notes": ["agents failed to load: permission denied"]}
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [item]}, monkeypatch
    )
    assert len(warnings) == 1 and any("failed to load" in e for e in errors)


def test_verified_rendering_duplicate_matches_same_entry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    text = 'Default agents/ folder is ignored because the manifest sets "agents"'
    only_text = {"id": "egm@egm", "notes": [text]}
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [only_text]}, monkeypatch
    )
    assert errors == [] and len(warnings) == 1
    twin = {**NOTE, "notes": [text]}
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [_entry()]), {"claude": [twin]}, monkeypatch
    )
    assert errors == [] and len(warnings) == 1


def test_top_level_details_cannot_be_allowlisted(
    tmp_path: Path, monkeypatch: Any
) -> None:
    payload = {"installed": [CLEAN], "errorDetails": [{"type": "x", "component": "y"}]}
    errors, _, _ = _run(
        _doctor(), _repo(tmp_path, []), {"claude": payload}, monkeypatch
    )
    assert any("listing-level" in e for e in errors)


def test_harness_fields_are_redacted_in_output(
    tmp_path: Path, monkeypatch: Any
) -> None:
    secret = "https://u:" + "pw" + "@h.example/x?k=" + "tok" + "en"
    item = {
        "id": f"p@{secret}",
        "noteDetails": [{"type": f"t-{secret}", "component": f"c-{secret}"}],
    }
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": [item]}, monkeypatch)
    assert errors and all("pw@" not in e and "token" not in e for e in errors)


def test_rejected_upstream_value_is_not_echoed(tmp_path: Path) -> None:
    bad = "https://u:" + "pw" + "@h.example/x?k=" + "tok" + "en"
    errors, _ = _doctor().check_plugin_load_allowlist(
        _repo(tmp_path, [_entry(upstream=bad)])
    )
    assert errors and all("pw@" not in e and "token" not in e for e in errors)


def test_non_claude_timeout_warns_but_claude_timeout_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import subprocess

    def run(argv: list[str], **_: Any) -> Any:
        if Path(argv[0]).name == "claude":
            return SimpleNamespace(returncode=0, stdout=json.dumps([CLEAN]), stderr="")
        raise subprocess.TimeoutExpired(argv, 30)

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    errors, warnings, _ = _doctor().check_plugin_load_health(
        _repo(tmp_path, []), which=lambda n: f"/bin/{n}", runner=run
    )
    assert errors == [] and any("codex" in w and "timed out" in w for w in warnings)

    def run_claude(argv: list[str], **_: Any) -> Any:
        raise subprocess.TimeoutExpired(argv, 30)

    errors, _, _ = _doctor().check_plugin_load_health(
        _repo(tmp_path, []), which=lambda n: f"/bin/{n}", runner=run_claude
    )
    assert any("claude" in e and "timed out" in e for e in errors)


def test_undeclared_plugin_value_is_not_echoed(tmp_path: Path) -> None:
    bad = "https://u:" + "pw" + "@h.example/x?k=" + "tok" + "en"
    errors, _ = _doctor().check_plugin_load_allowlist(
        _repo(tmp_path, [_entry(plugin=bad)])
    )
    assert errors and all("pw@" not in e and "token" not in e for e in errors)


def test_empty_dict_details_fail_closed(tmp_path: Path, monkeypatch: Any) -> None:
    item = {"id": "egm@egm", "noteDetails": {}}
    errors, _, _ = _run(_doctor(), _repo(tmp_path, []), {"claude": [item]}, monkeypatch)
    assert any("unrecognised shape" in e for e in errors)


def test_invalid_allowlist_excuses_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    bad = "https://u:" + "pw" + "@h.example/x"
    entry = _entry(upstream=bad)
    errors, warnings, _ = _run(
        _doctor(), _repo(tmp_path, [entry]), {"claude": [NOTE]}, monkeypatch
    )
    blob = "\n".join([*errors, *warnings])
    assert "pw@" not in blob and any("folder-shadowed" in e for e in errors)
