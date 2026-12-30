"""The canary facts that a doctor check reads from its fixture tree."""

from __future__ import annotations

import importlib.util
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
