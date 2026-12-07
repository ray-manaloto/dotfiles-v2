"""D33: every sync updates Claude and Codex marketplaces and plugins to latest, with no commit pins."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MISE = ROOT / "unix/home/.config/mise"
ASSETS = MISE / "assets"


def _lib():
    spec = importlib.util.spec_from_file_location(
        "reviewer_plugins_latest_under_test", MISE / "lib/reviewer_plugins.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sync_updates_claude_marketplaces_then_each_installed_plugin(
    monkeypatch,
) -> None:
    lib = _lib()
    calls: list[str] = []

    def run(argv, timeout=180):
        calls.append(" ".join(argv[1:]))
        return 0, "ok"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(
        lib, "claude_state", lambda _c: ({"a@m", "b@m", "outside@m"}, {"m", "personal"})
    )
    log = lib._update_claude({"plugins": ["a@m", "b@m", "absent@m"]}, {}, "claude")
    assert calls == [
        "plugin marketplace update m",
        "plugin update a@m --scope user",
        "plugin update b@m --scope user",
    ]
    assert not lib.sync_failed(log)


def test_claude_update_failure_is_reported(monkeypatch) -> None:
    lib = _lib()
    monkeypatch.setattr(lib, "_run", lambda argv, timeout=180: (1, "network down"))
    monkeypatch.setattr(lib, "claude_state", lambda _c: ({"a@m"}, {"m"}))
    log = lib._update_claude({"plugins": ["a@m"]}, {}, "claude")
    assert lib.sync_failed(log)


def test_codex_update_runs_marketplace_upgrade(monkeypatch) -> None:
    lib = _lib()
    calls: list[list[str]] = []

    def run(argv, timeout=180):
        calls.append(argv)
        return 0, "Upgraded 3 marketplace(s)."

    monkeypatch.setattr(lib, "_run", run)
    assert not lib.sync_failed(lib._update_codex("codex"))
    assert calls[0] == ["codex", "plugin", "marketplace", "upgrade"]


def test_codex_upgrade_then_re_trusts_plugin_hooks(monkeypatch) -> None:
    """D130: a plugin upgrade changes the hook bundle hash, so trust is repaired right after it."""
    lib = _lib()
    calls: list[list[str]] = []

    def run(argv, timeout=180):
        calls.append(argv)
        return 0, "ok"

    monkeypatch.setattr(lib, "_run", run)
    log = lib._update_codex("codex")
    assert not lib.sync_failed(log)
    assert calls[1] == ["env", "usage_repair=true", str(lib._HOOK_TRUST_TASK)]
    assert lib._HOOK_TRUST_TASK == MISE / "tasks/codex/hook-trust"
    assert lib._HOOK_TRUST_TASK.is_file()
    assert log[-1] == "codex hook-trust --repair: rc=0"


def test_failed_codex_upgrade_skips_re_trust(monkeypatch) -> None:
    lib = _lib()
    calls: list[list[str]] = []

    def run(argv, timeout=180):
        calls.append(argv)
        return 1, "network down"

    monkeypatch.setattr(lib, "_run", run)
    log = lib._update_codex("codex")
    assert len(calls) == 1
    assert lib.sync_failed(log)


def test_re_trust_is_skipped_where_the_task_is_not_shipped(
    monkeypatch, tmp_path
) -> None:
    """The image build's phase1b bootstrap copies only tasks/bootstrap, so the task is absent there."""
    lib = _lib()
    calls: list[list[str]] = []

    def run(argv, timeout=180):
        calls.append(argv)
        return 0, "ok"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(lib, "_HOOK_TRUST_TASK", tmp_path / "tasks/codex/hook-trust")
    log = lib._update_codex("codex")
    assert calls == [["codex", "plugin", "marketplace", "upgrade"]]
    assert not lib.sync_failed(log)
    assert log[-1].startswith("codex hook-trust --repair: skipped")


def test_failed_re_trust_fails_the_sync(monkeypatch) -> None:
    lib = _lib()

    def run(argv, timeout=180):
        return (
            (0, "ok")
            if argv[0] == "codex"
            else (1, "ERROR ERR_RESTART_FAILED: restart exited 1")
        )

    monkeypatch.setattr(lib, "_run", run)
    log = lib._update_codex("codex")
    assert lib.sync_failed(log)
    assert log[-1].startswith("FAIL: codex hook-trust --repair: rc=1")


def test_sync_runs_update_after_install(monkeypatch, tmp_path) -> None:
    lib = _lib()
    order: list[str] = []
    monkeypatch.setattr(lib, "_platform", lambda home: {})
    monkeypatch.setattr(lib, "_harness_bins", lambda m, h: {"claude": "claude"})
    monkeypatch.setattr(lib, "_read_states", lambda bins: {"claude": (set(), set())})
    monkeypatch.setattr(
        lib, "_sync_claude", lambda *a: order.append("install") or ["install"]
    )
    monkeypatch.setattr(
        lib, "_update_claude", lambda *a: order.append("update") or ["update"]
    )
    monkeypatch.setattr(lib, "_bin", lambda name, home: None)
    monkeypatch.setattr(lib, "repowise_repos", lambda roots: [])
    lib.sync({"claude": {"plugins": []}}, tmp_path)
    assert order == ["install", "update"]


def test_unpinned_codex_source_lifts_a_leftover_live_pin(monkeypatch, tmp_path) -> None:
    lib = _lib()
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text(
        '[marketplaces.m]\nsource = "https://github.com/o/r.git"\nref = "'
        + "a" * 40
        + '"\n',
        encoding="utf-8",
    )
    monkeypatch.delenv("CODEX_HOME", raising=False)
    calls: list[str] = []

    def run(argv, timeout=180):
        calls.append(" ".join(argv[3:]))
        return 0, "ok"

    monkeypatch.setattr(lib, "_run", run)
    monkeypatch.setattr(lib, "_marketplaces", lambda spec, host: {"m": "o/r"})
    lib._sync_codex({"plugins": []}, {}, "codex", (set(), {"m"}, set()), home=tmp_path)
    assert calls == ["remove m", "add o/r"]


def test_manifest_and_policy_carry_no_commit_pins() -> None:
    manifest = json.loads((ASSETS / "reviewer-plugins.json").read_text())
    for harness in ("claude", "codex"):
        for name, src in manifest[harness]["marketplaces"].items():
            assert "@" not in src, f"{harness} marketplace {name} is pinned: {src}"
    policy = json.loads((ASSETS / "codex/marketplaces.json").read_text())
    assert "pinned" not in policy
    assert manifest["opencode"]["plugins"] == ["graphify-opencode@latest"]


def _doctor():
    import sys

    sys.path.insert(0, str(ROOT / "tasks/py"))
    spec = importlib.util.spec_from_file_location(
        "doctor_checks_latest_under_test", ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_native_fragments_match_the_manifest_and_detect_drift() -> None:
    doc = _doctor()
    manifest = json.loads((ASSETS / "reviewer-plugins.json").read_text())
    assert doc._native_manifest_parity_errors(manifest, MISE) == []
    drift = json.loads(json.dumps(manifest))
    drift["claude"]["plugins"].append("new-plugin@claude-community")
    drift["claude"]["marketplaces"]["extra"] = "o/extra"
    drift["codex"]["plugins"].append("new@egm")
    errs = doc._native_manifest_parity_errors(drift, MISE)
    assert any("new-plugin@claude-community missing" in e for e in errs)
    assert any("marketplace extra" in e for e in errs)
    assert any("codex plugin new@egm missing" in e for e in errs)
    drift2 = json.loads(json.dumps(manifest))
    drift2["codex"]["marketplaces"].pop("egm")
    drift2["codex"]["plugins"].remove("egm@egm")
    errs2 = doc._native_manifest_parity_errors(drift2, MISE)
    assert any("declares marketplace egm but" in e for e in errs2)
    drift3 = json.loads(json.dumps(manifest))
    drift3["codex"]["plugins"].remove("egm@egm")
    assert any(
        "enables egm@egm but" in e
        for e in doc._native_manifest_parity_errors(drift3, MISE)
    )


def test_policy_check_rejects_a_source_that_is_not_the_allowlisted_repo() -> None:
    doc = _doctor()
    policy = json.loads((ASSETS / "codex/marketplaces.json").read_text())
    reviewer = json.loads(
        json.dumps(json.loads((ASSETS / "reviewer-plugins.json").read_text()))
    )
    defaults = {
        "desktop": {
            "external-agent-import-sync-enabled": False,
            "external-agent-import-sync-item-types": dict.fromkeys(
                policy["import_item_types"], False
            ),
        }
    }
    assert doc._codex_marketplace_policy_errors(policy, defaults, reviewer) == []
    name = next(
        iter(n for n in reviewer["codex"]["marketplaces"] if n in policy["allowed"])
    )
    reviewer["codex"]["marketplaces"][name] = "evil/other"
    errs = doc._codex_marketplace_policy_errors(policy, defaults, reviewer)
    assert any(f"marketplace {name} source evil/other" in e for e in errs)


def test_parity_survives_wrong_shaped_native_settings(tmp_path) -> None:
    doc = _doctor()
    for sub in ("assets/claude", "assets/codex"):
        (tmp_path / sub).mkdir(parents=True)
    (tmp_path / "assets/claude/settings-common.json").write_text("[]")
    (tmp_path / "assets/codex/config-common.toml").write_text("")
    errs = doc._native_manifest_parity_errors({}, tmp_path)
    assert errs
    (tmp_path / "assets/claude/settings-common.json").write_text(
        '{"enabledPlugins": ["x"]}'
    )
    assert doc._native_manifest_parity_errors({}, tmp_path)
    (tmp_path / "assets/claude/settings-common.json").write_text("{}")
    (tmp_path / "assets/codex/config-common.toml").write_text('plugins = ["a"]\n')
    assert doc._native_manifest_parity_errors({}, tmp_path)
    (tmp_path / "assets/codex/config-common.toml").write_text("[plugins]\nfoo = true\n")
    assert doc._native_manifest_parity_errors({}, tmp_path)


def test_parity_reports_malformed_marketplace_entry(tmp_path) -> None:
    doc = _doctor()
    (tmp_path / "assets/claude").mkdir(parents=True)
    (tmp_path / "assets/codex").mkdir(parents=True)
    (tmp_path / "assets/claude/settings-common.json").write_text(
        '{"extraKnownMarketplaces": {"m": {"source": "github"}}}'
    )
    (tmp_path / "assets/codex/config-common.toml").write_text("")
    errs = doc._native_manifest_parity_errors(
        {"claude": {"marketplaces": {"m": "o/r"}}}, tmp_path
    )
    assert any("extraKnownMarketplaces.m" in e for e in errs)
