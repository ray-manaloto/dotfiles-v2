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
    "claude": {"plugins": ["a@m"]},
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


def test_matching_targets_are_in_parity() -> None:
    plugins = [("egm", "0.2.0"), ("macos-only", "1")]
    inv = [_inv("host", plugins), _inv("vm", plugins), _inv("pc", [("egm", "0.2.0")])]
    assert _drift(inv) == []  # macos-only does not apply to the linux container


def test_egm_version_drift_is_a_failure() -> None:
    """The reported bug: egm 0.1.1 on a target while the host runs 0.2.0."""
    inv = [
        _inv("host", [("egm", "0.2.0"), ("macos-only", "1")]),
        _inv("vm", [("egm", "0.1.1"), ("macos-only", "1")]),
    ]
    assert _drift(inv) == ["agy plugin egm on vm: 0.1.1 != mac 0.2.0"]


def test_missing_plugin_and_missing_host_are_failures() -> None:
    host = _inv("host", [("egm", "0.2.0"), ("macos-only", "1")])
    assert _drift([host, _inv("pc", [])]) == [
        "agy plugin egm on ctr-pc: missing or disabled"
    ]
    assert "reference missing" in _drift([_inv("pc", [("egm", "1")])])[0]


def test_surplus_plugins_and_unreachable_targets_are_ignored() -> None:
    host = _inv("host", [("egm", "0.2.0"), ("macos-only", "1"), ("extra", "9")])
    down = {**_inv("vm", []), "reachable": False}
    assert _drift([host, down]) == []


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
