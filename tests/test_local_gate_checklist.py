"""local_gate_receipt checklist gate: enforcement follows the PLAN_ID pin."""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "local_gate_receipt", REPO / "tasks/py/local_gate_receipt.py"
)
assert SPEC is not None and SPEC.loader is not None
local_gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(local_gate)


def _repo(tmp_path: Path, *, pin: bool = True, status: str = "done") -> Path:
    (tmp_path / "templates").mkdir(parents=True)
    shutil.copy(
        REPO / "templates/pr-checklist.md", tmp_path / "templates/pr-checklist.md"
    )
    if pin:
        (tmp_path / "mise.local.toml").write_text(
            '[env]\nPLAN_ID = "2026-01-01-fixture"\n', encoding="utf-8"
        )
    plan_dir = tmp_path / ".planning" / "2026-01-01-fixture"
    plan_dir.mkdir(parents=True)
    block = (REPO / "templates/pr-checklist.md").read_text(encoding="utf-8")
    lines = []
    for line in block.splitlines():
        if line.startswith("- [ ]"):
            line = line.replace("status: pending", f"status: {status}")
            line = line.replace(
                "evidence: ;", "evidence: file:.planning/2026-01-01-fixture/r.json;"
            )
            if status == "n-a":
                line = line.replace("reason:", "reason: fixture")
        lines.append(line)
    (plan_dir / "task_plan.md").write_text("\n".join(lines), encoding="utf-8")
    return tmp_path


def test_no_pin_means_no_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("PLAN_ID", raising=False)
    repo = _repo(tmp_path, pin=False, status="pending")
    assert local_gate.pinned_plan_id(repo) == ""
    assert local_gate.checklist_gate_error(repo) == ""


def test_complete_plan_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert local_gate.pinned_plan_id(repo) == "2026-01-01-fixture"
    assert local_gate.checklist_gate_error(repo) == ""


def test_pending_plan_fails_closed(tmp_path: Path) -> None:
    repo = _repo(tmp_path, status="pending")
    error = local_gate.checklist_gate_error(repo)
    assert "incomplete under --strict" in error
    assert "PW4" in error


def test_pinned_but_missing_plan_fails(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".planning" / "2026-01-01-fixture" / "task_plan.md").unlink()
    assert "is missing" in local_gate.checklist_gate_error(repo)
