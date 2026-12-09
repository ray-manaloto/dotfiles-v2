"""PR checklist validator: template coverage, evidence rules, PR-block round-trip.

Fixture plans are generated from the real template into tmp_path, then mutated one
way at a time (missing item, missing phase, n-a without reason, done without a
ref). The module is loaded by path because hk runs it as `python3 -I -B`.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "pr_checklist", REPO / "tasks/py/pr_checklist.py"
)
assert SPEC is not None and SPEC.loader is not None
pr_checklist = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pr_checklist)

TEMPLATE_TEXT = (REPO / "templates/pr-checklist.md").read_text(encoding="utf-8")
DONE_EVIDENCE = "file:.planning/2026-01-01-fixture/receipt.json"


def _section(status: str = "done", evidence: str = DONE_EVIDENCE) -> str:
    """The template checklist block with every status/evidence rewritten."""
    block = pr_checklist.extract_section(TEMPLATE_TEXT)
    out: list[str] = []
    for line in block.splitlines():
        if line.startswith("- [ ]"):
            line = line.replace("status: pending", f"status: {status}")
            line = line.replace("evidence: ;", f"evidence: {evidence};")
            if status == "n-a":
                line = line.replace("reason:", "reason: not applicable here")
        out.append(line)
    return "\n".join(out)


def _plan(tmp_path: Path, body: str) -> Path:
    plan = tmp_path / "task_plan.md"
    plan.write_text(f"# Plan\n\n{body}\n", encoding="utf-8")
    return plan


def test_complete_done_plan_passes_strict(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section())
    report = pr_checklist.validate_report(plan, strict=True)
    assert report["errors"] == []
    assert len(report["items"]) == 54
    assert pr_checklist.main(["--plan", str(plan), "--strict"]) == 0


def test_dispatch_integrity_items_present(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section())
    by_id = {i["id"]: i for i in pr_checklist.validate_report(plan)["items"]}
    assert by_id["PROTO42"]["phase"] == "Work"
    assert by_id["PROTO43"]["phase"] == "Continuous"
    for item_id in ("PROTO42", "PROTO43"):
        desc = by_id[item_id]["description"]
        assert desc.startswith("Dispatch integrity: every subagent/tool dispatch")
        assert "never claim a launch without an id" in desc


def test_pending_passes_default_but_fails_strict(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section(status="pending", evidence=""))
    assert pr_checklist.validate_report(plan)["errors"] == []
    strict = pr_checklist.validate_report(plan, strict=True)
    assert strict["errors"] and all("pending" in e for e in strict["errors"])
    assert pr_checklist.main(["--plan", str(plan), "--strict"]) == 2


def test_missing_item_exits_2(tmp_path: Path) -> None:
    lines = [ln for ln in _section().splitlines() if "`PW4`" not in ln]
    plan = _plan(tmp_path, "\n".join(lines))
    report = pr_checklist.validate_report(plan)
    assert any("PW4: missing" in e for e in report["errors"])
    assert pr_checklist.main(["--plan", str(plan)]) == 2


def test_missing_phase_is_reported(tmp_path: Path) -> None:
    block = _section()
    start = block.index("### Ship")
    end = block.index("### Merge-land")
    plan = _plan(tmp_path, block[:start] + block[end:])
    errors = pr_checklist.validate_report(plan)["errors"]
    assert any("missing phase heading: ### Ship" in e for e in errors)
    assert any("PROTO25: missing" in e for e in errors)


def test_na_without_reason_fails(tmp_path: Path) -> None:
    lines = _section(status="n-a", evidence="").replace(
        "reason: not applicable here", "reason:"
    )
    plan = _plan(tmp_path, lines)
    errors = pr_checklist.validate_report(plan)["errors"]
    assert errors and all("n-a without a reason" in e for e in errors)


def test_done_without_ref_evidence_fails(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section(evidence="looks good"))
    errors = pr_checklist.validate_report(plan)["errors"]
    assert errors and all("without ref-style evidence" in e for e in errors)


def test_no_section_and_unknown_id_fail(tmp_path: Path) -> None:
    bare = _plan(tmp_path, "# Plan\n\nNo checklist here.\n")
    assert pr_checklist.validate_report(bare)["errors"]
    block = _section().replace("`PW4`", "`ZZ9`")
    plan = _plan(tmp_path, block)
    errors = pr_checklist.validate_report(plan)["errors"]
    assert any("ZZ9: not in the template" in e for e in errors)
    assert any("PW4: missing" in e for e in errors)


def test_wrong_phase_fails(tmp_path: Path) -> None:
    block = _section().replace("### Pre-work\n", "### Work\n", 1)
    # PW items now sit under the duplicated Work heading: phase mismatch.
    plan = _plan(tmp_path, block)
    errors = pr_checklist.validate_report(plan)["errors"]
    assert any("PW4: under ### Work" in e for e in errors)


def test_write_pr_block_refuses_incomplete_plan(tmp_path: Path, capsys) -> None:
    lines = [ln for ln in _section().splitlines() if "`PW4`" not in ln]
    plan = _plan(tmp_path, "\n".join(lines))
    assert pr_checklist.main(["--plan", str(plan), "--write-pr-block"]) == 2
    captured = capsys.readouterr()
    assert "pr-checklist:start" not in captured.out
    assert "refusing to emit" in captured.err


def test_pr_block_round_trip(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section())
    report = pr_checklist.validate_report(plan, strict=True)
    block = pr_checklist.render_pr_block(report["items"])
    assert block.startswith("<!-- pr-checklist:start -->")
    assert block.rstrip().endswith("<!-- pr-checklist:end -->")
    rt_dir = tmp_path / "rt"
    rt_dir.mkdir()
    round_tripped = rt_dir / "task_plan.md"
    round_tripped.write_text(f"# Plan\n\n{block}\n", encoding="utf-8")
    again = pr_checklist.validate_report(round_tripped, strict=True)
    assert again["errors"] == []
    assert [i["id"] for i in again["items"]] == [i["id"] for i in report["items"]]


def test_generated_model_accepts_report(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section())
    report = pr_checklist.validate_report(plan, strict=True)
    assert pr_checklist._model_errors(report) == []


def test_task_wrapper_validates(tmp_path: Path) -> None:
    plan = _plan(tmp_path, _section())
    env = {**os.environ, "usage_plan": str(plan), "usage_strict": "true"}
    proc = subprocess.run(
        ["bash", str(REPO / "tasks/checklist/pr")],
        env=env,
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "errors=0" in proc.stdout
