"""harness-config-drift: the ownership walk behind the D97 fail-closed check.

The doctor check itself runs on the real host (red/green proof on a scratch HOME is in the PR's
Stage 2); these tests cover the branching logic: ownership merging, govern lists, allowlist,
deferred entries, fallback shadowing, fragment state and marketplace sources.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "unix/home/.config/mise/lib/harness_config_drift.py"
S = "~/.claude/settings.json"
G = "~/.claude.json"


def _load():
    spec = importlib.util.spec_from_file_location("harness_config_drift", LIB)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hcd = _load()


def _walk(live, owned, govern="all", allowlist=(), deferred=()):
    return hcd.walk(
        live,
        owned,
        file=S,
        govern=govern,
        allowlist=list(allowlist),
        deferred=list(deferred),
        used=set(),
    )


def test_owned_leaf_covers_subtree_and_reports_shallowest_unowned():
    owned: dict = {}
    hcd.add_owned(
        owned, {"hooks": {"PostToolUse": [1]}, "env": {"A": "1"}, "worktree": {}}
    )
    live = {
        "hooks": {"PostToolUse": [1, 2], "SubagentStart": [3]},
        "env": {"A": "1", "B": "2"},
        "worktree": {"baseRef": "fresh"},
        "extra": {"deep": {"x": 1}},
    }
    unowned, notes = _walk(live, owned)
    # A non-object value owns its subtree; an object, even `{}`, owns only the keys it lists.
    assert sorted(unowned) == [
        f"{S}: env.B",
        f"{S}: extra",
        f"{S}: hooks.SubagentStart",
        f"{S}: worktree.baseRef",
    ]
    assert notes == []


def test_non_object_under_an_owned_object_is_reported():
    owned = {"extraKnownMarketplaces": {"m": True}}
    unowned, _ = _walk({"extraKnownMarketplaces": ["m"]}, owned)
    assert unowned == [f"{S}: extraKnownMarketplaces (not an object)"]


def test_check_fails_closed_on_malformed_status_and_live_types(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(
        tmp_path, dict(common, extraKnownMarketplaces="x")
    )
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [f"unowned {S}: extraKnownMarketplaces (not an object)"]
    try:
        hcd.check(home, ["not", "a", "status"], manifest, reviewer)  # type: ignore[arg-type]
    except hcd.DriftError as exc:
        assert "edits" in str(exc)
    else:
        raise AssertionError("a malformed status must raise DriftError")


def test_govern_list_ignores_ungoverned_top_level_state():
    unowned, _ = _walk({"numStartups": 9, "theme": "dark"}, {}, govern=["theme"])
    assert unowned == [f"{S}: theme"]


def test_allowlist_glob_and_deferred_note():
    allow = [{"file": S, "path": ["modelSettings", "claude-*"], "reason": "r"}]
    defer = [{"file": S, "path": ["pluginConfigs"], "layer": "G32-3", "reason": "r"}]
    live = {
        "modelSettings": {"claude-old": {}, "other": {}},
        "pluginConfigs": {"p": {}},
    }
    owned = {"modelSettings": {"claude-new": True}}
    unowned, notes = _walk(live, owned, allowlist=allow, deferred=defer)
    assert unowned == [f"{S}: modelSettings.other"]
    assert notes == [f"{S}: pluginConfigs (deferred to G32-3)"]


def test_tera_fragment_keys(tmp_path):
    frag = tmp_path / "env.json.tera"
    frag.write_text(
        '{"env": {"CAP": "{% if os() == \'macos\' %}16{% else %}20{% endif %}"}}'
    )
    # Tags go, literal text between them stays: only the key tree matters for ownership.
    assert hcd.fragment_keys(frag) == {"env": {"CAP": "1620"}}


def _registry(config_dir, entries):
    (config_dir / "plugins").mkdir(parents=True, exist_ok=True)
    (config_dir / "plugins/known_marketplaces.json").write_text(json.dumps(entries))


def _fixture(
    tmp_path,
    settings,
    claude_json=None,
    state="applied",
    src_dir=None,
    plugin=True,
    registry=True,
):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    if plugin and isinstance(settings.get("enabledPlugins", {}), dict):
        # The declared reviewer plugin is enabled unless the test sets it.
        settings = dict(
            settings, enabledPlugins={"p@m": True, **settings.get("enabledPlugins", {})}
        )
    (home / ".claude/settings.json").write_text(json.dumps(settings))
    if registry:
        # The declared reviewer marketplace is registered with Claude unless the test sets it.
        _registry(
            home / ".claude",
            {"m": {"source": {"source": "github", "repo": "o/r", "ref": "abc"}}},
        )
    if claude_json is not None:
        (home / ".claude.json").write_text(json.dumps(claude_json))
    src_dir = src_dir or hcd.ASSETS / "claude"
    status = {
        "edits": [
            {
                "path": S,
                "edit": "merge:common",
                "state": state,
                "origin": {"source": str(src_dir / "settings-common.json")},
            }
        ]
    }
    manifest = {
        "targets": [
            {
                "harness": "claude",
                "file": S,
                "format": "json",
                "govern": "all",
                "reason": "r",
            },
            {
                "harness": "claude",
                "file": G,
                "format": "json",
                "govern": ["theme", "verbose"],
                "reason": "r",
                "shadowed_by": {"file": S, "keys": ["theme", "verbose"], "reason": "r"},
            },
        ],
        "allowlist": [],
        "deferred": [],
    }
    reviewer = {"claude": {"marketplaces": {"m": "o/r@abc"}, "plugins": ["p@m"]}}
    return home, status, manifest, reviewer


def test_check_green_then_red_on_unmanaged_key(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    settings: dict[str, Any] = dict(common, enabledPlugins={"p@m": True})
    home, status, manifest, reviewer = _fixture(tmp_path, settings)
    assert hcd.check(home, status, manifest, reviewer)[0] == []
    settings["spinnerTipsEnabled"] = False
    home, status, manifest, reviewer = _fixture(tmp_path / "red", settings)
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [f"unowned {S}: spinnerTipsEnabled"]


def test_check_fallback_shadowing(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(
        tmp_path, common, {"theme": "dark", "verbose": True}
    )
    failures, _ = hcd.check(home, status, manifest, reviewer)
    # settings-common.json renders neither key, so neither fallback copy is shadowed.
    assert failures == [f"unowned {G}: theme", f"unowned {G}: verbose"]


def test_check_not_applied_and_source_outside(tmp_path):
    home, status, manifest, reviewer = _fixture(tmp_path, {}, state="differs")
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert any(f.startswith(f"not-applied {S} merge:common") for f in failures)
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "settings-common.json").write_text("{}")
    home, status, manifest, reviewer = _fixture(tmp_path / "o", {}, src_dir=outside)
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures and failures[0].startswith(f"source {S} merge:common")


def test_check_marketplace_source_value(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    good = {"source": {"source": "github", "repo": "o/r", "ref": "abc"}}
    bad = {"source": {"source": "directory", "path": "/somewhere"}}
    home, status, manifest, reviewer = _fixture(
        tmp_path, dict(common, extraKnownMarketplaces={"m": good})
    )
    assert hcd.check(home, status, manifest, reviewer)[0] == []
    home, status, manifest, reviewer = _fixture(
        tmp_path / "b", dict(common, extraKnownMarketplaces={"m": bad})
    )
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert len(failures) == 1 and failures[0].startswith(
        f"value {S}: extraKnownMarketplaces.m"
    )
    manifest["deferred"] = [
        {
            "file": S,
            "path": ["extraKnownMarketplaces"],
            "layer": "G32-3",
            "reason": "r",
        },
        {
            "file": S,
            "path": ["extraKnownMarketplaces", "*"],
            "layer": "G32-3",
            "reason": "r",
        },
    ]
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert len(failures) == 1 and failures[0].startswith(
        f"value {S}: extraKnownMarketplaces.m"
    ), "a prefix or glob deferral must not hide a declared marketplace's source"
    manifest["deferred"].append(
        {
            "file": S,
            "path": ["extraKnownMarketplaces", "m"],
            "layer": "G32-3",
            "reason": "r",
        }
    )
    failures, notes = hcd.check(home, status, manifest, reviewer)
    assert failures == [] and any("deferred to G32-3" in n for n in notes)


def test_repo_manifest_targets_order_settings_first():
    manifest = json.loads((hcd.ASSETS / "harness-config.json").read_text())
    files = [t["file"] for t in manifest["targets"]]
    # shadowed_by reads the owned tree of a target walked earlier.
    for i, target in enumerate(manifest["targets"]):
        if "shadowed_by" in target:
            assert target["shadowed_by"]["file"] in files[:i]


def test_deferred_keys_print_as_warn_with_layer(tmp_path, monkeypatch, capsys):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    settings: dict[str, Any] = dict(common, enabledPlugins={"p@m": True}, theme="dark")
    home, status, manifest, reviewer = _fixture(tmp_path, settings)
    manifest["deferred"] = [
        {
            "file": S,
            "path": ["theme"],
            "layer": "G32-2",
            "reason": "guest onboarding default",
        }
    ]
    paths = {"m": tmp_path / "m.json", "r": tmp_path / "r.json"}
    paths["m"].write_text(json.dumps(manifest))
    paths["r"].write_text(json.dumps(reviewer))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(hcd, "dot_status", lambda _home: status)
    monkeypatch.setattr(
        "sys.argv",
        ["x", "--manifest", str(paths["m"]), "--reviewer-plugins", str(paths["r"])],
    )
    assert hcd.main() == 0
    assert (
        f"harness-config-drift: WARN {S}: theme (deferred to G32-2)"
        in capsys.readouterr().out
    )


def test_config_dir_env_relocates_the_claude_state_file(tmp_path):
    settings = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    settings["enabledPlugins"] = {"p@m": True}
    home, status, manifest, reviewer = _fixture(
        tmp_path, settings, claude_json={"theme": "x"}
    )
    manifest["targets"][1]["config_dir_env"] = "CLAUDE_CONFIG_DIR"
    moved = home / ".claude/.claude.json"
    moved.write_text(json.dumps({"diffTool": "auto"}))
    manifest["targets"][1]["govern"] = ["theme", "verbose", "diffTool"]
    env = {"CLAUDE_CONFIG_DIR": str(home / ".claude")}
    failures, _ = hcd.check(home, status, manifest, reviewer, env=env)
    # The relocated file is the one walked: its unrendered diffTool fails, the ignored ~/.claude.json does not.
    assert failures == [f"unowned {G}: diffTool"]
    assert hcd.check(home, status, manifest, reviewer, env={})[0] == [
        f"unowned {G}: theme"
    ]


def test_marketplace_ref_must_match_the_declared_ref(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    for name, src in {
        "no-ref": {"source": "github", "repo": "o/r"},
        "other-ref": {"source": "github", "repo": "o/r", "ref": "def"},
    }.items():
        home, status, manifest, reviewer = _fixture(
            tmp_path / name, dict(common, extraKnownMarketplaces={"m": {"source": src}})
        )
        failures, _ = hcd.check(home, status, manifest, reviewer)
        assert failures == [
            f"value {S}: extraKnownMarketplaces.m is not the github source o/r@abc that "
            "reviewer-plugins.json declares; run `claude plugin marketplace remove m` then "
            "`mise run bootstrap:reviewer-plugins`"
        ], name


def test_declared_plugin_disabled_live_fails(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(
        tmp_path, dict(common, enabledPlugins={"p@m": False})
    )
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [
        f"value {S}: enabledPlugins.p@m is not true, but reviewer-plugins.json declares it; "
        "run `claude plugin enable` for it (or drop it from the manifest)"
    ]


def test_config_dir_env_equal_to_home_maps_onto_home(tmp_path):
    target = {"file": "~/.claude/settings.json", "config_dir_env": "CLAUDE_CONFIG_DIR"}
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path)}
    assert hcd.physical_file(target, tmp_path, env) == "~/settings.json"
    target = {"file": "~/.claude.json", "config_dir_env": "CLAUDE_CONFIG_DIR"}
    assert hcd.physical_file(target, tmp_path, env) == "~/.claude.json"
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / ".claude")}
    assert hcd.physical_file(target, tmp_path, env) == "~/.claude/.claude.json"


def test_declared_plugin_absent_live_fails(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    for name, settings in {
        "no-entry": dict(common, enabledPlugins={}),
        "no-key": {k: v for k, v in common.items() if k != "enabledPlugins"},
    }.items():
        home, status, manifest, reviewer = _fixture(
            tmp_path / name, settings, plugin=False
        )
        failures, _ = hcd.check(home, status, manifest, reviewer)
        assert failures == [
            f"value {S}: enabledPlugins.p@m is absent, but reviewer-plugins.json declares it; "
            "run `mise run bootstrap:reviewer-plugins` (or drop it from the manifest)"
        ], name


def test_absent_settings_file_fails_when_plugins_are_declared(tmp_path):
    home, status, manifest, reviewer = _fixture(tmp_path, {})
    (home / ".claude/settings.json").unlink()
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [
        f"value {S}: the file is absent, but reviewer-plugins.json declares 1 enabled plugins; "
        "run `mise dot apply` then `mise run bootstrap:reviewer-plugins`"
    ]


def test_malformed_edits_entry_raises(tmp_path):
    home, _status, manifest, reviewer = _fixture(tmp_path, {})
    for bad in (None, "x", 1):
        try:
            hcd.check(home, {"edits": [bad]}, manifest, reviewer)
        except hcd.DriftError as exc:
            assert "non-object" in str(exc)
        else:
            raise AssertionError(f"edits entry {bad!r} must raise DriftError")
    # A valid empty list is accepted (no fragment owns anything, so nothing is unowned here).
    assert hcd.check(home, {"edits": []}, manifest, reviewer)[0] == []


def test_repo_manifest_matches_its_schema():
    import jsonschema

    schema = json.loads((ROOT / "schemas/harness_config.schema.json").read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    manifest = json.loads(hcd.MANIFEST.read_text())
    assert list(validator.iter_errors(manifest)) == []
    dup = json.loads(hcd.MANIFEST.read_text())
    listed = next(t for t in dup["targets"] if isinstance(t["govern"], list))
    listed["govern"] = listed["govern"] + listed["govern"][:1]
    assert list(validator.iter_errors(dup)), (
        "a duplicate govern key must fail the schema"
    )


def test_declared_marketplace_missing_from_the_registry_fails(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(tmp_path, common, registry=False)
    _registry(home / ".claude", {"other": {}})
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [
        "value ~/.claude/plugins/known_marketplaces.json: marketplace m is not registered, but "
        "reviewer-plugins.json declares it; run `mise run bootstrap:reviewer-plugins` "
        "(or drop it from the manifest)"
    ]


def test_marketplace_registered_only_in_the_registry_passes(tmp_path):
    # The real host: declared marketplaces are registered with Claude but absent from settings.json.
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    names = [
        "astral-sh",
        "claude-community",
        "claude-plugins-official",
        "last30days-skill",
        "mattpocock",
        "openai-codex",
    ]
    # The native manifest lists marketplaces in settings-common.json; drop them to keep this premise.
    settings = {k: v for k, v in common.items() if k != "extraKnownMarketplaces"}
    settings["enabledPlugins"] = {f"p@{n}": True for n in names}
    home, status, manifest, reviewer = _fixture(
        tmp_path, settings, plugin=False, registry=False
    )
    reviewer["claude"]["marketplaces"] = {n: f"o/{n}" for n in names}
    reviewer["claude"]["plugins"] = [f"p@{n}" for n in names]
    _registry(
        home / ".claude",
        {n: {"source": {"source": "github", "repo": f"o/{n}"}} for n in names},
    )
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == []


def test_missing_registry_file_fails_when_marketplaces_are_declared(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(tmp_path, common, registry=False)
    failures, _ = hcd.check(home, status, manifest, reviewer)
    assert failures == [
        "value ~/.claude/plugins/known_marketplaces.json: the marketplace registry is absent, but "
        "reviewer-plugins.json declares 1 marketplaces; run `mise run bootstrap:reviewer-plugins` "
        "(or drop it from the manifest)"
    ]


def test_registry_follows_claude_config_dir(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(tmp_path, common, registry=False)
    moved = tmp_path / "elsewhere"
    _registry(
        moved, {"m": {"source": {"source": "github", "repo": "o/r", "ref": "abc"}}}
    )
    env = {"CLAUDE_CONFIG_DIR": str(moved)}
    failures, _ = hcd.check(home, status, manifest, reviewer, env=env)
    assert failures == []
    failures, _ = hcd.check(home, status, manifest, reviewer, env={})
    assert len(failures) == 1 and "registry is absent" in failures[0]


def test_registry_entry_must_name_the_declared_source(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    for name, entry in {
        "null": None,
        "empty": {},
        "other-repo": {"source": {"source": "github", "repo": "evil/other"}},
        "other-ref": {"source": {"source": "github", "repo": "o/r", "ref": "def"}},
    }.items():
        home, status, manifest, reviewer = _fixture(
            tmp_path / name, common, registry=False
        )
        _registry(home / ".claude", {"m": entry})
        failures, _ = hcd.check(home, status, manifest, reviewer)
        assert failures == [
            "value ~/.claude/plugins/known_marketplaces.json: marketplace m is not the github source "
            "o/r@abc that reviewer-plugins.json declares; run `mise run bootstrap:reviewer-plugins` "
            "(or drop it from the manifest)"
        ], name
    home, status, manifest, reviewer = _fixture(tmp_path / "ok", common, registry=False)
    _registry(
        home / ".claude",
        {"m": {"source": {"source": "github", "repo": "o/r", "ref": "abc"}}},
    )
    assert hcd.check(home, status, manifest, reviewer)[0] == []


def test_malformed_registry_is_one_failure_not_a_crash(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    for name, raw in {"truncated": '{"m": {', "empty": "", "list": "[]"}.items():
        home, status, manifest, reviewer = _fixture(
            tmp_path / name, dict(common, spinnerTipsEnabled=False)
        )
        (home / ".claude/plugins/known_marketplaces.json").write_text(raw)
        failures, _ = hcd.check(home, status, manifest, reviewer)
        assert any("unowned" in f and "spinnerTipsEnabled" in f for f in failures), name
        assert any("known_marketplaces.json" in f for f in failures), name


def test_mise_failure_reports_the_exit_code_never_its_stderr(tmp_path, monkeypatch):
    secret = "resolved-" + "config-value"

    def fake_run(*_args, **_kwargs):
        return hcd.subprocess.CompletedProcess(["mise"], 3, "", secret)

    monkeypatch.setattr(hcd.subprocess, "run", fake_run)
    try:
        hcd.dot_status(tmp_path)
    except hcd.DriftError as exc:
        assert "exited 3" in str(exc)
        assert secret not in str(exc)
    else:
        raise AssertionError("a failing mise must raise DriftError")


def test_registry_directory_source_is_the_deferred_case_not_a_failure(tmp_path):
    common = json.loads((hcd.ASSETS / "claude/settings-common.json").read_text())
    home, status, manifest, reviewer = _fixture(tmp_path, common, registry=False)
    _registry(
        home / ".claude",
        {"m": {"source": {"source": "directory", "path": "/some/local/checkout"}}},
    )
    assert hcd.check(home, status, manifest, reviewer)[0] == []
