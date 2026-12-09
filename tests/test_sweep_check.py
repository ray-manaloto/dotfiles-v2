"""sweep:check report validation: good and bad fixtures."""

from __future__ import annotations

import json

import pytest
from tasks_py_loader import load_module

sweep_check = load_module("sweep_check")
sweep_brief = load_module("sweep_brief")

PLAN_ID = "2026-12-08-test"
DECISIONS = """# Owner decisions log

| ID | Date | Status | Scope | Ruling |
| --- | --- | --- | --- | --- |
| D103 | 2026-12-01 | active | parity | environment never changes the rules |
| D135 | 2026-12-07 | active | sweep | sibling repo sweep order |
"""

GOOD_REPORT = """# python sweep

## Pins

| Pin | Current | Upstream latest | Outdated |
| --- | --- | --- | --- |
| python | 3.15.2 | 3.15.2 | no |

## Gaps

| Rank | Feature / gap | Source | Recommendation |
| --- | --- | --- | --- |
| 1 | new upstream flag | gh release v9 | adopt-now |

## Recommendations

- adopt-now: new upstream flag

## Risks

- none; guests stay reproducible (D103)
"""


def make_repo(tmp_path, report=GOOD_REPORT, name="python.md"):
    repo = tmp_path / "repo"
    (repo / "docs" / "decisions").mkdir(parents=True)
    (repo / "docs" / "decisions" / "decisions-log.md").write_text(DECISIONS)
    reports = repo / ".planning" / PLAN_ID / "reports"
    reports.mkdir(parents=True)
    if report is not None:
        (reports / name).write_text(report)
    return repo


def run_check(repo, capsys, *extra):
    code = sweep_check.main(["--repo", str(repo), "--plan-id", PLAN_ID, *extra])
    return code, capsys.readouterr()


def test_good_report_passes(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 0
    assert "sweep:check: OK 1 family(ies)" in out.out


@pytest.mark.parametrize("section", ["Pins", "Gaps", "Risks"])
def test_missing_required_section_fails(tmp_path, capsys, section):
    repo = make_repo(tmp_path, GOOD_REPORT.replace(f"## {section}", "## Other"))
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert f"missing-section: {section.lower()}" in out.out


def test_missing_report_fails(tmp_path, capsys):
    repo = make_repo(tmp_path, report=None)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "missing-report: python.md" in out.out


def test_pin_table_is_required(tmp_path, capsys):
    report = GOOD_REPORT.replace(
        "| Pin | Current | Upstream latest | Outdated |\n"
        "| --- | --- | --- | --- |\n"
        "| python | 3.15.2 | 3.15.2 | no |",
        "No table yet.",
    )
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "pin-table-missing" in out.out


def test_gaps_need_a_ranked_table(tmp_path, capsys):
    report = GOOD_REPORT.replace(
        "| Rank | Feature / gap | Source | Recommendation |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | new upstream flag | gh release v9 | adopt-now |",
        "- unranked note",
    )
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "gap-rank-missing" in out.out


def test_gaps_need_a_ranked_entry(tmp_path, capsys):
    report = GOOD_REPORT.replace(
        "| Rank | Feature / gap | Source | Recommendation |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | new upstream flag | gh release v9 | adopt-now |",
        "| Feature | Source |\n| --- | --- |\n| unranked | gh |",
    )
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "gap-rank-missing" in out.out


ALIASED_REPORT = """# python sweep

## 1. Pin table

| Item | Current | Latest |
| --- | --- | --- |
| python | 3.15.2 | 3.15.2 |

## 6. Gap list, ranked

1. adopt the new flag
2. skip the old one

## 7. Risks

- one risk
"""


@pytest.mark.parametrize(
    "heading", ["Pin table", "Snapshot", "2. Pin table (ours vs upstream)"]
)
def test_pin_heading_aliases_pass(tmp_path, capsys, heading):
    report = ALIASED_REPORT.replace("## 1. Pin table", f"## {heading}")
    repo = make_repo(tmp_path, report)
    code, _ = run_check(repo, capsys, "--families", "python")
    assert code == 0


def test_ranked_ordered_list_counts_as_gaps(tmp_path, capsys):
    repo = make_repo(tmp_path, ALIASED_REPORT)
    code, _ = run_check(repo, capsys, "--families", "python")
    assert code == 0


def test_risks_need_a_bullet(tmp_path, capsys):
    repo = make_repo(
        tmp_path, GOOD_REPORT.replace("- none; guests stay reproducible (D103)", "")
    )
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "risks-empty" in out.out


def test_unknown_d_id_fails(tmp_path, capsys):
    repo = make_repo(tmp_path, GOOD_REPORT.replace("D103", "D9999"))
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "unknown-d-id: D9999" in out.out


def test_placeholder_marker_fails(tmp_path, capsys):
    repo = make_repo(
        tmp_path,
        GOOD_REPORT.replace(
            "- none; guests stay reproducible (D103)", "- TODO investigate D103"
        ),
    )
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "placeholder: TODO" in out.out


def test_placeholder_inside_fence_is_ignored(tmp_path, capsys):
    repo = make_repo(
        tmp_path,
        GOOD_REPORT.replace(
            "- none; guests stay reproducible (D103)",
            "```\nTODO quoted upstream marker\n```\n- none (D103)",
        ),
    )
    code, _ = run_check(repo, capsys, "--families", "python")
    assert code == 0


def test_requested_file_supplies_families(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reports = repo / ".planning" / PLAN_ID / "reports"
    (reports / "requested.txt").write_text("# families\npython\n")
    code, out = run_check(repo, capsys)
    assert code == 0
    assert "OK 1 family(ies)" in out.out


def test_missing_plan_id_is_a_usage_error(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("PLAN_ID", raising=False)
    repo = make_repo(tmp_path)
    code = sweep_check.main(["--repo", str(repo), "--families", "python"])
    assert code == 2
    assert "--plan-id or PLAN_ID is required" in capsys.readouterr().err


def test_missing_family_selection_is_a_usage_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code, out = run_check(repo, capsys)
    assert code == 2
    assert "requested.txt" in out.err


def test_unknown_family_is_a_usage_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code, out = run_check(repo, capsys, "--families", "python,nope")
    assert code == 2
    assert "unknown family nope" in out.err


def test_missing_decisions_log_is_a_usage_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "docs" / "decisions" / "decisions-log.md").unlink()
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 2
    assert "decisions log not found" in out.err


def test_json_output_shape(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code, out = run_check(repo, capsys, "--families", "python", "--json")
    payload = json.loads(out.out)
    assert code == 0
    assert payload["schema"] == "dotfiles-v2/sweep-check/1"
    assert payload["plan_id"] == PLAN_ID
    assert payload["ok"] is True
    assert payload["families"][0]["family"] == "python"
    assert payload["reviews"] == []


def test_reprioritize_review_requires_stamp_and_research(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir()
    (reviews / "reprioritize-20260101T000000Z.md").write_text("# run\n\nno stamp\n")
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "reprioritize-stamp" in out.out
    assert "reprioritize-research" in out.out


def test_reprioritize_review_with_stamp_and_research_passes(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir()
    (reviews / "reprioritize-20260101T000000Z.md").write_text(
        "# run\n\nharness_rev: abc123\n\nResearch checked: local used\n"
    )
    code, _ = run_check(repo, capsys, "--families", "python")
    assert code == 0


def test_split_family_filename_tokens_pass(tmp_path, capsys):
    repo = make_repo(tmp_path, report=None)
    reports = repo / ".planning" / PLAN_ID / "reports"
    (reports / "python-runtime.md").write_text(GOOD_REPORT)
    (reports / "python-packages.md").write_text(GOOD_REPORT)
    (reports / "requested.txt").write_text("python-runtime.md\npython-packages.md\n")
    code, out = run_check(repo, capsys)
    assert code == 0
    assert "OK 2 family(ies)" in out.out


@pytest.mark.parametrize(
    ("token", "name"),
    [("python.md", "python.md"), ("python/runtime", "python-runtime.md")],
)
def test_family_token_forms_pass(tmp_path, capsys, token, name):
    repo = make_repo(tmp_path, report=GOOD_REPORT, name=name)
    reports = repo / ".planning" / PLAN_ID / "reports"
    (reports / "requested.txt").write_text(token + "\n")
    code, _ = run_check(repo, capsys)
    assert code == 0


def test_empty_requested_file_is_a_usage_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reports = repo / ".planning" / PLAN_ID / "reports"
    (reports / "requested.txt").write_text("# nothing requested\n\n")
    code, out = run_check(repo, capsys)
    assert code == 2
    assert "requested.txt" in out.err
    assert "names no reports" in out.err


def test_empty_families_flag_is_a_usage_error(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code, out = run_check(repo, capsys, "--families", "")
    assert code == 2
    assert "--families" in out.err
    assert "names no reports" in out.err


@pytest.mark.parametrize(
    ("heading", "section", "kind"),
    [("Shipping", "Pins", "pins"), ("Asterisk notes", "Risks", "risks")],
)
def test_substring_headings_do_not_count(tmp_path, capsys, heading, section, kind):
    repo = make_repo(tmp_path, GOOD_REPORT.replace(f"## {section}", f"## {heading}"))
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert f"missing-section: {kind}" in out.out


def test_empty_harness_rev_fails(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir()
    (reviews / "reprioritize-20260101T000000Z.md").write_text(
        "harness_rev:\n\nResearch checked: local used\n"
    )
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "reprioritize-stamp" in out.out


def test_fenced_research_line_does_not_count(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir()
    (reviews / "reprioritize-20260101T000000Z.md").write_text(
        "harness_rev: abc123\n\n```\nResearch checked: local used\n```\n"
    )
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "reprioritize-research" in out.out


def test_verbatim_brief_schema_fails(tmp_path, capsys):
    entry = sweep_brief.sweep_families.FAMILIES["python"]
    rendered = sweep_brief.render_brief("python", entry, PLAN_ID)
    schema = rendered.split("## Report schema", 1)[1]
    repo = make_repo(tmp_path, schema)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "placeholder" in out.out


def test_fenced_only_sections_fail(tmp_path, capsys):
    report = "# python sweep\n\n```markdown\n" + GOOD_REPORT + "```\n"
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    for kind in ("pins", "gaps", "risks"):
        assert f"missing-section: {kind}" in out.out


def test_unranked_header_does_not_count(tmp_path, capsys):
    report = GOOD_REPORT.replace(
        "| Rank | Feature / gap | Source | Recommendation |",
        "| Unranked feature | Source | Recommendation |",
    )
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "gap-rank-missing" in out.out


def test_nested_long_fence_does_not_leak_headings(tmp_path, capsys):
    inner = GOOD_REPORT.split("\n", 1)[1]
    report = "# python sweep\n\n````markdown\n```markdown\n" + inner + "```\n````\n"
    repo = make_repo(tmp_path, report)
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    for kind in ("pins", "gaps", "risks"):
        assert f"missing-section: {kind}" in out.out


def test_fenced_decision_id_is_ignored(tmp_path, capsys):
    report = GOOD_REPORT + "\n```\nexample cites D9999\n```\n"
    repo = make_repo(tmp_path, report)
    code, _ = run_check(repo, capsys, "--families", "python")
    assert code == 0


def test_todo_stamp_text_fails(tmp_path, capsys):
    repo = make_repo(tmp_path)
    reviews = repo / ".planning" / PLAN_ID / "reviews"
    reviews.mkdir()
    (reviews / "reprioritize-20260101T000000Z.md").write_text(
        "harness_rev: TODO fill this in\n\nResearch checked: TODO later\n"
    )
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 1
    assert "reprioritize-stamp" in out.out
    assert "reprioritize-research" in out.out


def test_non_utf8_report_is_a_named_error(tmp_path, capsys):
    repo = make_repo(tmp_path, report=None)
    reports = repo / ".planning" / PLAN_ID / "reports"
    (reports / "python.md").write_bytes(b"# python sweep\n\xff\xfe invalid\n")
    code, out = run_check(repo, capsys, "--families", "python")
    assert code == 2
    assert "not valid UTF-8" in out.err
    assert "Traceback" not in out.err


def test_plan_id_traversal_is_rejected(tmp_path, capsys):
    repo = make_repo(tmp_path)
    code = sweep_check.main(
        ["--repo", str(repo), "--plan-id", "../escape", "--families", "python"]
    )
    assert code == 2
    assert "invalid plan id" in capsys.readouterr().err
