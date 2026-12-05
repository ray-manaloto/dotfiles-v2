"""Logic tests for the per-run Image Build health check (the baseline file shape is a doctor check)."""

import json
from pathlib import Path

import pytest
from tasks_py_loader import load_module

from dotfiles_py.generated.ci_health.image_build_check_schema import ImageBuildCheck

check = load_module("ci_image_build_check")

BASELINE = {
    "schema_version": 1,
    "image_build": {"job_warn_s": 1000, "step_warn_s": {"Build image": 900}},
    "apt": {"warn_bytes_per_s": 1_000_000, "fail_bytes_per_s": 250_000},
}
RUN = {"run_id": "1", "run_attempt": "1", "event": "push", "ref": "refs/heads/main"}


def _job(name: str, job_s: int, build_s: int, conclusion: str = "success") -> dict:
    return {
        "name": name,
        "conclusion": conclusion,
        "started_at": "2026-12-04T10:00:00Z",
        "completed_at": f"2026-12-04T10:{job_s // 60:02d}:{job_s % 60:02d}Z",
        "steps": [
            {
                "name": "Build image",
                "started_at": "2026-12-04T10:00:00Z",
                "completed_at": f"2026-12-04T10:{build_s // 60:02d}:{build_s % 60:02d}Z",
            }
        ],
    }


def test_inside_the_baseline_passes() -> None:
    record = check.evaluate(
        [_job("Image Build (linux/amd64)", 700, 650)], BASELINE, RUN, None
    )
    assert record["verdict"] == "pass"
    assert record["reasons"] == []
    assert check.annotations(record) == []


def test_slow_job_and_step_warn_but_never_fail() -> None:
    record = check.evaluate(
        [_job("Image Build (linux/arm64)", 1100, 1000)], BASELINE, RUN, None
    )
    assert record["verdict"] == "warn"
    assert len(record["reasons"]) == 2
    assert check.annotations(record)[0].startswith("::warning title=")


@pytest.mark.parametrize(
    ("bps", "verdict"),
    [
        (250_000, "warn"),
        (249_999, "fail"),
        (1_000_000, "pass"),
        (999_999, "warn"),
        (None, "pass"),
    ],
)
def test_apt_rate_decides_warn_and_the_only_fail(bps: int | None, verdict: str) -> None:
    record = check.evaluate(
        [_job("Image Build (linux/amd64)", 600, 500)], BASELINE, RUN, bps
    )
    assert record["verdict"] == verdict


def test_skipped_and_unexpanded_matrix_jobs_are_not_measured() -> None:
    jobs = [
        _job("Image Build (${{ matrix.platform }})", 0, 0, "skipped"),
        _job("Image Build (linux/amd64)", 10, 5, "skipped"),
        _job("Image Build", 5000, 5000),
    ]
    assert check.evaluate(jobs, BASELINE, RUN, None)["jobs"] == []


def test_records_validate_against_the_generated_model() -> None:
    ok = check.evaluate(
        [_job("Image Build (linux/amd64)", 1100, 1000)], BASELINE, RUN, 100
    )
    ImageBuildCheck.model_validate(ok)
    ImageBuildCheck.model_validate(check.error_record(RUN, BASELINE, "boom"))
    ImageBuildCheck.model_validate(check.error_record(RUN, None, "no baseline"))


def test_a_broken_check_warns_and_exits_zero(tmp_path: Path, capsys) -> None:
    bad = tmp_path / "baseline.json"
    bad.write_text("{}", encoding="utf-8")
    out = tmp_path / "record.json"
    rc = check.main(["--baseline", str(bad), "--run-id", "9", "--output", str(out)])
    assert rc == 0
    record = json.loads(out.read_text(encoding="utf-8"))
    assert record["verdict"] == "error"
    assert capsys.readouterr().out.startswith("::warning title=")


def test_fail_verdict_exits_one(tmp_path: Path, monkeypatch) -> None:
    good = tmp_path / "baseline.json"
    good.write_text(json.dumps(BASELINE), encoding="utf-8")
    monkeypatch.setattr(check, "fetch_jobs", lambda repo, run_id, attempt: [])
    assert (
        check.main(["--baseline", str(good), "--run-id", "9", "--apt-bps", "10"]) == 1
    )


def test_no_matching_job_or_missing_timestamps_warn_instead_of_passing() -> None:
    none = check.evaluate([], BASELINE, RUN, None)
    assert none["verdict"] == "warn"
    assert "no Image Build job" in none["reasons"][0]
    job = _job("Image Build (linux/amd64)", 10, 5)
    del job["completed_at"]
    undated = check.evaluate([job], BASELINE, RUN, None)
    assert undated["verdict"] == "warn"
    assert "timestamps" in undated["reasons"][0]
    ImageBuildCheck.model_validate(none)


def test_unexpected_api_shapes_and_unwritable_outputs_still_exit_zero(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    good = tmp_path / "baseline.json"
    good.write_text(json.dumps(BASELINE), encoding="utf-8")
    monkeypatch.setattr(
        check, "fetch_jobs", lambda repo, run_id, attempt: ["oops", None]
    )
    args = ["--baseline", str(good), "--run-id", "9"]
    assert check.main([*args, "--output", str(tmp_path / "missing" / "r.json")]) == 0
    assert check.main([*args, "--summary", str(tmp_path)]) == 0
    assert "::warning" in capsys.readouterr().out


def test_workflow_command_text_is_escaped() -> None:
    record = check.error_record(RUN, BASELINE, "a\nb::error::x 100%")
    line = check.annotations(record)[0]
    assert "\n" not in line
    assert "%0A" in line
    assert "%25" in line


def test_negative_apt_rate_is_an_error_not_a_failure(
    tmp_path: Path, monkeypatch
) -> None:
    good = tmp_path / "baseline.json"
    good.write_text(json.dumps(BASELINE), encoding="utf-8")
    monkeypatch.setattr(check, "fetch_jobs", lambda repo, run_id, attempt: [])
    out = tmp_path / "r.json"
    args = ["--baseline", str(good), "--run-id", "9", "--apt-bps", "-5"]
    assert check.main([*args, "--output", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["verdict"] == "error"


def test_an_unwritable_summary_does_not_skip_the_record(
    tmp_path: Path, monkeypatch
) -> None:
    good = tmp_path / "baseline.json"
    good.write_text(json.dumps(BASELINE), encoding="utf-8")
    monkeypatch.setattr(check, "fetch_jobs", lambda repo, run_id, attempt: [])
    out = tmp_path / "r.json"
    args = ["--baseline", str(good), "--run-id", "9", "--output", str(out)]
    assert check.main([*args, "--summary", str(tmp_path)]) == 0
    assert out.is_file()
