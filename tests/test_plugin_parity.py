"""Post-sync plugin parity: every target matches the Mac host's plugin set and versions."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tasks/py/plugin_parity.py"
_spec = importlib.util.spec_from_file_location("plugin_parity_under_test", SCRIPT)
assert _spec is not None and _spec.loader is not None
pp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pp)

MANIFEST = {
    "claude": {"plugins": []},
    "codex": {"plugins": []},
    "agy": {
        "plugins": {"egm": "x", "macos-only": "x"},
        "platforms": {"macos-only": {"os": ["macos"]}},
    },
}


def _inv(target: str, agy: Sequence[tuple[str, str | None]], *, installed=True) -> dict:
    return {
        "target": target,
        "reachable": True,
        "harnesses": {
            "agy": {
                "installed": installed,
                "plugins": [{"id": n, "version": v, "enabled": True} for n, v in agy],
            },
            "claude": {"installed": False, "plugins": []},
            "codex": {"installed": False, "plugins": []},
        },
    }


def _drift(inventories: list[dict]) -> list[str]:
    return pp.drift(MANIFEST, pp.load_lib(ROOT), inventories)


def _fleet(**over: Sequence[tuple[str, str | None]]) -> list[dict]:
    """All four inventory targets in parity; `over` replaces one target's agy plugins."""
    base = {
        "host": [("egm", "0.2.0"), ("macos-only", "1")],
        "vm": [("egm", "0.2.0"), ("macos-only", "1")],
        "mac": [("egm", "0.2.0")],
        "pc": [("egm", "0.2.0")],
        "pc-host": [("egm", "0.2.0")],
    }
    base.update(over)
    return [_inv(t, p) for t, p in base.items()]


def test_matching_targets_are_in_parity() -> None:
    assert _drift(_fleet()) == []  # macos-only does not apply to the linux containers


def test_egm_version_drift_is_a_failure() -> None:
    """The reported bug: egm 0.1.1 on a target while the host runs 0.2.0."""
    vm: list[tuple[str, str | None]] = [("egm", "0.1.1"), ("macos-only", "1")]
    assert _drift(_fleet(vm=vm)) == ["agy plugin egm on vm: 0.1.1 != host 0.2.0"]


def test_missing_plugin_and_missing_host_are_failures() -> None:
    assert _drift(_fleet(pc=[])) == ["agy plugin egm on ctr-pc: missing or disabled"]
    no_host = [i for i in _fleet() if i["target"] != "host"]
    assert "reference missing" in _drift(no_host)[0]


def test_unreachable_target_and_absent_harness_fail_closed() -> None:
    down = [{**i, "reachable": False} if i["target"] == "vm" else i for i in _fleet()]
    assert _drift(down) == [
        "plugin parity: target vm is unreachable or missing from the inventory"
    ]
    bare = [
        _inv(t, [], installed=False) if t == "mac" else i
        for t, i in ((i["target"], i) for i in _fleet())
    ]
    assert _drift(bare) == ["agy plugin egm on ctr-mac: agy not installed"]


def test_surplus_and_project_scope_plugins_do_not_count() -> None:
    inv = _fleet(host=[("egm", "0.2.0"), ("macos-only", "1"), ("extra", "9")])
    assert _drift(inv) == []
    scoped = _fleet()
    for i in scoped:
        if i["target"] == "pc":
            i["harnesses"]["agy"]["plugins"] = [
                {"id": "egm", "version": "0.2.0", "enabled": True, "scope": "project"}
            ]
    assert _drift(scoped) == ["agy plugin egm on ctr-pc: missing or disabled"]


def test_cli_exit_code_follows_drift(tmp_path: Path) -> None:
    ok = tmp_path / "ok.json"
    ok.write_text(json.dumps({"inventories": [_inv("host", [])]}), encoding="utf-8")
    run = [sys.executable, "-I", "-B", str(SCRIPT), "--root", str(ROOT)]
    done = subprocess.run(
        [*run, "--inventory-file", str(ok)], capture_output=True, text=True, check=False
    )
    # The real manifest declares agy plugins the empty host lacks: drift, exit 1.
    assert done.returncode == 1 and "missing or disabled" in done.stdout
    bad = subprocess.run(
        [*run, "--inventory-file", str(tmp_path / "none.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1 and "cannot read inputs" in bad.stdout


def test_unversioned_host_does_not_match_a_versioned_target() -> None:
    """An unversioned host only matches an unversioned target."""
    host: list[tuple[str, str | None]] = [("egm", None), ("macos-only", "1")]
    assert _drift(_fleet(host=host)) == [
        "agy plugin egm on vm: 0.2.0 != host unversioned",
        "agy plugin egm on ctr-mac: 0.2.0 != host unversioned",
        "agy plugin egm on ctr-pc: 0.2.0 != host unversioned",
        "agy plugin egm on pc-host: 0.2.0 != host unversioned",
    ]
    same = [("egm", None)]
    assert (
        _drift(
            _fleet(
                host=host,
                vm=[("egm", None), ("macos-only", "1")],
                mac=same,
                pc=same,
                **{"pc-host": same},
            )
        )
        == []
    )


def test_manifest_and_library_load_from_the_selected_root(tmp_path: Path) -> None:
    inv = tmp_path / "inv.json"
    inv.write_text(json.dumps({"inventories": [_inv("host", [])]}), encoding="utf-8")
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "--root",
            str(tmp_path),
            "--inventory-file",
            str(inv),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and "cannot read inputs" in done.stdout


def test_malformed_inventory_entries_are_input_errors(tmp_path: Path) -> None:
    inv = tmp_path / "inv.json"
    inv.write_text(
        json.dumps(
            {"inventories": [{"target": "host", "reachable": True, "harnesses": []}]}
        ),
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPT),
            "--root",
            str(ROOT),
            "--inventory-file",
            str(inv),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 1 and "cannot read inputs" in done.stdout


def test_inventory_errors_are_input_errors(tmp_path: Path) -> None:
    """Probe errors (response- or target-level) make the inventory untrustworthy: fail closed."""
    for doc in (
        {"inventories": [_inv("host", [])], "errors": [{"message": "probe failed"}]},
        {
            "inventories": [
                {
                    **_inv("host", []),
                    "errors": [{"message": "codex catalog unreadable"}],
                }
            ]
        },
    ):
        inv = tmp_path / "inv.json"
        inv.write_text(json.dumps(doc), encoding="utf-8")
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPT),
                "--root",
                str(ROOT),
                "--inventory-file",
                str(inv),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 1 and "env:inventory reported errors" in done.stdout


def test_plugin_reported_as_uninstalled_does_not_count() -> None:
    gone = _fleet()
    for i in gone:
        if i["target"] == "pc":
            i["harnesses"]["agy"]["plugins"] = [
                {"id": "egm", "version": "0.2.0", "enabled": True, "installed": False}
            ]
    assert _drift(gone) == ["agy plugin egm on ctr-pc: missing or disabled"]
    unknown = _fleet()  # harnesses that do not report `installed` still count
    for i in unknown:
        if i["target"] == "pc":
            i["harnesses"]["agy"]["plugins"][0]["installed"] = None
    assert _drift(unknown) == []


def test_inventory_budget_follows_the_codex_catalog_timeout(monkeypatch) -> None:
    lib = pp.load_lib(ROOT)
    monkeypatch.delenv("DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S", raising=False)
    assert pp.inventory_timeout(lib) == 600.0
    monkeypatch.setenv("DOTFILES_CODEX_REMOTE_LIST_TIMEOUT_S", "900")
    assert pp.inventory_timeout(lib) == 1320.0  # the 900 s read plus the other probes


def test_harness_without_an_installed_key_still_counts() -> None:
    """Only an explicit `installed: false` means absent; a missing key must not hide listed plugins."""
    for i in (fleet := _fleet()):
        i["harnesses"]["agy"].pop("installed", None)
    assert _drift(fleet) == []
    for i in (gone := _fleet()):
        if i["target"] == "pc":
            i["harnesses"]["agy"]["installed"] = False
    assert _drift(gone) == ["agy plugin egm on ctr-pc: agy not installed"]
