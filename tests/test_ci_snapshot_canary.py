"""Hermetic tests for the snapshot canary (fake docker, curl and gh on PATH)."""

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module

canary = load_module("ci_snapshot_canary")
SCRIPT = Path(str(canary.__file__))

PREFLIGHT_OK = {
    "ok": True,
    "exit_code": 0,
    "duration_s": 3.0,
    "failure_class": "none",
    "http_status": None,
}
PREFLIGHT_503 = {
    "ok": False,
    "exit_code": 1,
    "duration_s": 9.0,
    "failure_class": "http_5xx",
    "http_status": 503,
}


def _attempt(status: int, rate: int) -> dict:
    return {
        "http_status": status,
        "bytes": 5_000_000 if status == 200 else 0,
        "seconds": 1.0,
        "bytes_per_s": rate,
    }


def _tp(*attempts: dict) -> dict:
    rate = next((a["bytes_per_s"] for a in attempts if a["http_status"] == 200), 0)
    return {
        "ok": rate > 0,
        "url_path": "pool/main/x/x.deb",
        "expected_bytes": 5_000_000,
        "bytes_per_s": rate,
        "attempts": list(attempts),
    }


@pytest.mark.parametrize(
    ("preflight", "tp", "err", "verdict"),
    [
        (PREFLIGHT_OK, _tp(_attempt(200, 4_800_000)), None, "pass"),
        (PREFLIGHT_OK, _tp(_attempt(200, 999_999)), None, "warn"),
        (PREFLIGHT_OK, _tp(_attempt(200, 249_999)), None, "fail"),
        (PREFLIGHT_OK, _tp(_attempt(200, 250_000)), None, "warn"),
        (PREFLIGHT_OK, _tp(_attempt(503, 0), _attempt(200, 3_000_000)), None, "warn"),
        (
            PREFLIGHT_OK,
            _tp(_attempt(503, 0), _attempt(502, 0), _attempt(503, 0)),
            None,
            "fail",
        ),
        (PREFLIGHT_503, None, None, "fail"),
        (PREFLIGHT_OK, None, "docker pull failed", "error"),
    ],
)
def test_verdict_thresholds(preflight, tp, err, verdict) -> None:
    got, reasons = canary.verdict_for(preflight, tp, 1_000_000, 250_000, err)
    assert got == verdict
    assert (reasons == []) == (verdict == "pass")


def test_classify_preflight_reads_apt_text() -> None:
    text = "snapshot.ubuntu.com 2026 unavailable (HTTP 503); retry later"
    assert canary.classify_preflight(1, text) == ("http_5xx", 503)
    assert canary.classify_preflight(1, "not found (HTTP 404); check") == (
        "http_4xx",
        404,
    )
    assert canary.classify_preflight(1, "unavailable (timeout after 30s); retry") == (
        "timeout",
        None,
    )
    assert canary.classify_preflight(0, "") == ("none", None)


def test_ubuntu_base_ref_comes_from_the_dockerfile() -> None:
    assert canary.ubuntu_base_ref().startswith("ubuntu:26.10@sha256:")


def test_parse_pick() -> None:
    out = "noise\nCANARY_PICK pool/main/l/linux/a.deb 4900000\nCANARY_BASE https://s/ubuntu/20261201T192657Z\n"
    assert canary.parse_pick(out) == (
        "pool/main/l/linux/a.deb",
        4_900_000,
        "https://s/ubuntu/20261201T192657Z",
    )
    assert canary.parse_pick("nothing") is None


def _write_exe(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_bin(
    tmp_path: Path, docker_rc: int, docker_out: str, curl_out: str
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_exe(
        bin_dir / "docker",
        f"if [ \"$1\" = pull ]; then exit 0; fi\ncat <<'EOF'\n{docker_out}\nEOF\nexit {docker_rc}\n",
    )
    _write_exe(bin_dir / "curl", f"echo '{curl_out}'\n")
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def _probe(tmp_path: Path, env: dict[str, str], *extra: str) -> tuple[int, dict]:
    out = tmp_path / "probe.jsonl"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "probe", "--arch", "amd64", "--runner", "ubuntu-24.04", "--out", str(out), *extra],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode in (0, 1), proc.stderr
    return proc.returncode, json.loads(out.read_text(encoding="utf-8").splitlines()[-1])


PICK = "CANARY_PREFLIGHT_DONE 0 0.100\nCANARY_PICK pool/main/l/linux/a.deb 4900000\nCANARY_BASE https://snapshot.example/ubuntu/20261201T192657Z"


def test_probe_green_writes_a_schema_valid_record(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 1.020 4803921")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (0, "pass")
    assert record["throughput"]["bytes_per_s"] == 4_803_921


def test_probe_below_warn_line_warns_and_still_exits_zero(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 9.0 540000")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (0, "warn")


def test_probe_below_fail_line_fails(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 40.0 120000")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "fail")


def test_probe_threshold_override_forces_red(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 1.0 4800000")
    rc, record = _probe(tmp_path, env, "--fail-bps", "999999999")
    assert (rc, record["verdict"]) == (1, "fail")
    assert record["thresholds"]["fail_bytes_per_s"] == 999_999_999


def test_probe_bad_pin_reaches_the_container_and_fails_on_5xx(tmp_path: Path) -> None:
    text = "CANARY_PREFLIGHT_DONE 1 0.500\napt-snapshot-preflight: snapshot.ubuntu.com 20200101T000000Z not found (HTTP 404); check APT::Snapshot"
    env = _fake_bin(tmp_path, 1, text, "000 0 0 0")
    rc, record = _probe(tmp_path, env, "--pin", "20200101T000000Z")
    assert (rc, record["verdict"], record["pin"]) == (1, "fail", "20200101T000000Z")
    assert record["preflight"]["failure_class"] == "http_4xx"


def test_probe_three_5xx_downloads_in_a_row_fail(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "503 0 0.1 0")
    rc, record = _probe(tmp_path, env, "--retry-pause", "0")
    assert (rc, record["verdict"]) == (1, "fail")
    assert [a["http_status"] for a in record["throughput"]["attempts"]] == [
        503,
        503,
        503,
    ]


def test_probe_container_setup_error_is_error_not_fail(tmp_path: Path) -> None:
    env = _fake_bin(
        tmp_path,
        3,
        "CANARY_PREFLIGHT_DONE 0 0.100\nCANARY_PICK_ERROR no main Packages uri",
        "000 0 0 0",
    )
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "error")


def _fake_gh(tmp_path: Path, listing: list[dict]) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "ghbin"
    bin_dir.mkdir()
    log = tmp_path / "gh.log"
    listing_file = tmp_path / "listing.json"
    listing_file.write_text(json.dumps(listing), encoding="utf-8")
    _write_exe(
        bin_dir / "gh",
        f'echo "$*" >> {log}\ncase "$*" in *"-X "*) echo "{{}}";; *) cat {listing_file};; esac\n',
    )
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}, log


def _round(tmp_path: Path, *verdicts: str) -> Path:
    directory = tmp_path / "round"
    directory.mkdir(exist_ok=True)
    lines = []
    for n, verdict in enumerate(verdicts):
        lines.append(
            json.dumps(
                {
                    "arch": ("amd64", "arm64")[n],
                    "verdict": verdict,
                    "reasons": [],
                    "throughput": None,
                    "preflight": {"failure_class": "none"},
                }
            )
        )
    (directory / "r.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return directory


def _alert(tmp_path: Path, listing: list[dict], *verdicts: str) -> list[str]:
    env, log = _fake_gh(tmp_path, listing)
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "alert", "--records-dir", str(_round(tmp_path, *verdicts)), "--repo", "o/r"],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    if not log.exists():
        return []
    return [
        c
        for c in re.split(r"(?m)^(?=api )", log.read_text(encoding="utf-8"))
        if c.strip()
    ]


def test_alert_healthy_round_without_issue_costs_one_call(tmp_path: Path) -> None:
    calls = _alert(tmp_path, [], "pass", "warn")
    assert len(calls) == 1
    assert "issues?state=open&labels=ci-health-canary" in calls[0]


def test_alert_failure_opens_one_issue(tmp_path: Path) -> None:
    calls = _alert(tmp_path, [], "pass", "fail")
    assert len(calls) == 2
    assert "-X POST repos/o/r/issues" in calls[1]
    assert "labels[]=ci-health-canary" in calls[1]


def test_alert_missing_probe_counts_as_failure(tmp_path: Path) -> None:
    assert len(_alert(tmp_path, [], "pass")) == 2


def test_alert_failure_resets_the_streak_on_the_open_issue(tmp_path: Path) -> None:
    issue = {"number": 7, "body": "<!-- ci-health-canary streak=2 -->"}
    calls = _alert(tmp_path, [issue], "fail", "pass")
    assert len(calls) == 2
    assert "-X PATCH repos/o/r/issues/7" in calls[1]
    assert "streak=0" in calls[1]
    assert "state=closed" not in calls[1]


def test_alert_closes_after_three_healthy_rounds(tmp_path: Path) -> None:
    open_issue = {"number": 7, "body": "<!-- ci-health-canary streak=1 -->"}
    calls = _alert(tmp_path, [open_issue], "pass", "pass")
    assert "streak=2" in calls[1]
    assert "state=closed" not in calls[1]
    last = {"number": 7, "body": "<!-- ci-health-canary streak=2 -->"}
    (tmp_path / "again").mkdir()
    calls = _alert(tmp_path / "again", [last], "pass", "warn")
    assert "state=closed" in calls[1]
    assert len(calls) == 2


def test_alert_ignores_pull_requests_in_the_listing(tmp_path: Path) -> None:
    calls = _alert(
        tmp_path, [{"number": 3, "pull_request": {}, "body": ""}], "pass", "fail"
    )
    assert "-X POST" in calls[1]


def test_alert_duplicate_arch_does_not_hide_a_missing_arch(tmp_path: Path) -> None:
    directory = tmp_path / "round"
    directory.mkdir()
    line = json.dumps(
        {
            "arch": "amd64",
            "verdict": "pass",
            "reasons": [],
            "throughput": None,
            "preflight": {},
        }
    )
    (directory / "r.jsonl").write_text(line + "\n" + line + "\n", encoding="utf-8")
    records = canary.load_round(directory)
    assert canary.round_failed(records, 2)


def test_alert_duplicate_arch_with_both_arches_present_fails_the_round() -> None:
    good = {
        "arch": "amd64",
        "verdict": "pass",
        "reasons": [],
        "throughput": None,
        "preflight": {},
    }
    other = {**good, "arch": "arm64"}
    assert canary.round_failed([good, other], 2) is False
    assert canary.round_failed([good, other, dict(good)], 2) is True


def test_alert_corrupt_record_fails_the_round_instead_of_crashing(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "round"
    directory.mkdir()
    good = json.dumps({"arch": "arm64", "verdict": "pass"})
    (directory / "r.jsonl").write_text(
        '{"arch": "amd64", "verd\n' + good + "\n", encoding="utf-8"
    )
    records = canary.load_round(directory)
    assert canary.round_failed(records, 2)
    assert "unreadable" in canary.render_body(records, 0, True, "now", "url")


def test_probe_rejects_a_malformed_pin(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "probe", "--arch", "amd64", "--runner", "r", "--out", str(tmp_path / "o"), "--pin", "x\\g<0>"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert proc.returncode == 2


def test_probe_truncated_download_is_not_a_success(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 1000 0.1 10000000")
    rc, record = _probe(tmp_path, env, "--retry-pause", "0")
    assert (rc, record["verdict"]) == (1, "fail")


def test_docker_launch_failure_is_a_canary_error_not_an_outage(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 125, "docker: Error response from daemon", "000 0 0 0")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "error")


def test_curl_failure_after_a_200_is_not_a_success(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 1.0 4900000")
    _write_exe(tmp_path / "bin" / "curl", "echo '200 4900000 1.0 4900000'\nexit 18\n")
    rc, record = _probe(tmp_path, env, "--retry-pause", "0")
    assert (rc, record["verdict"]) == (1, "fail")


@pytest.mark.parametrize(
    "raw",
    [
        {"arch": ["amd64"], "verdict": "pass"},
        {"arch": "amd64", "verdict": "great"},
        {"arch": "amd64", "verdict": "pass", "reasons": "oops"},
        {"arch": "amd64", "verdict": "pass", "throughput": 5},
        {"arch": "mips", "verdict": "pass"},
    ],
)
def test_malformed_valid_json_records_fail_the_round(raw: dict) -> None:
    assert canary.normalize_record(raw)["verdict"] == "error"


def test_alert_same_run_is_counted_once(tmp_path: Path) -> None:
    issue = {"number": 7, "body": "<!-- ci-health-canary streak=1 run=99 -->"}
    env, log = _fake_gh(tmp_path, [issue])
    env = {**env, "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "2"}
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "alert", "--records-dir", str(_round(tmp_path, "pass", "pass")), "--repo", "o/r"],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 0, proc.stderr
    assert log.read_text(encoding="utf-8").count("api ") == 1
    assert "already counted" in proc.stdout


def test_container_killed_after_the_marker_is_a_canary_error(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 137, "CANARY_PREFLIGHT_DONE 0 0.100", "000 0 0 0")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "error")


def test_preflight_record_uses_the_marker_not_the_whole_container(
    tmp_path: Path,
) -> None:
    out = "CANARY_PREFLIGHT_DONE 0 0.250\nCANARY_PICK_ERROR no main Packages uri"
    env = _fake_bin(tmp_path, 3, out, "000 0 0 0")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "error")
    assert record["preflight"]["ok"] is True
    assert record["preflight"]["exit_code"] == 0
    assert record["preflight"]["duration_s"] == 0.25


def test_preflight_duration_comes_from_the_marker(tmp_path: Path) -> None:
    pick = PICK.replace("0.100", "0.250")
    env = _fake_bin(tmp_path, 0, pick, "200 4900000 1.020 4803921")
    _, record = _probe(tmp_path, env)
    assert record["preflight"]["duration_s"] == 0.25


def test_docker_pull_and_run_pin_the_requested_platform(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "docker.log"
    _write_exe(
        bin_dir / "docker",
        f'echo "$*" >> {log}\nif [ "$1" = pull ]; then exit 0; fi\n'
        f"cat <<'EOF'\n{PICK}\nEOF\nexit 0\n",
    )
    _write_exe(bin_dir / "curl", "echo '200 4900000 1.0 4900000'\n")
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    _probe(tmp_path, env)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert any(ln.startswith("pull") and "--platform linux/amd64" in ln for ln in lines)
    assert any(ln.startswith("run") and "--platform linux/amd64" in ln for ln in lines)


def test_index_fetch_failure_after_a_passing_preflight_is_an_upstream_fail(
    tmp_path: Path,
) -> None:
    out = "CANARY_PREFLIGHT_DONE 0 0.250\nCANARY_PICK_ERROR cannot fetch Packages index"
    env = _fake_bin(tmp_path, 4, out, "000 0 0 0")
    rc, record = _probe(tmp_path, env)
    assert (rc, record["verdict"]) == (1, "fail")
    assert "Packages index" in record["reasons"][0]
    assert record["preflight"]["ok"] is True


def _alert_with_marker(tmp_path: Path, marker: str, run_id: str, *verdicts: str):
    issue = {"number": 7, "body": marker}
    env, log = _fake_gh(tmp_path, [issue])
    env = {**env, "GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": "1"}
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "alert", "--records-dir", str(_round(tmp_path, *verdicts)), "--repo", "o/r"],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    return proc, log


def test_alert_rerun_of_an_older_healthy_run_is_stale(tmp_path: Path) -> None:
    proc, log = _alert_with_marker(
        tmp_path, "<!-- ci-health-canary streak=2 run=200 -->", "150", "pass", "pass"
    )
    assert proc.returncode == 0, proc.stderr
    assert log.read_text(encoding="utf-8").count("api ") == 1
    assert "stale" in proc.stdout


def test_alert_rerun_of_an_older_failed_run_does_not_reset_the_streak(
    tmp_path: Path,
) -> None:
    proc, log = _alert_with_marker(
        tmp_path, "<!-- ci-health-canary streak=2 run=200 -->", "150", "fail", "pass"
    )
    assert proc.returncode == 0, proc.stderr
    assert log.read_text(encoding="utf-8").count("api ") == 1
    assert "stale" in proc.stdout


def test_probe_missing_config_still_writes_an_error_record(tmp_path: Path) -> None:
    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 1.0 4900000")
    nested = tmp_path / "x" / "y"
    nested.mkdir(parents=True)
    copy = nested / "ci_snapshot_canary.py"
    copy.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    out = tmp_path / "probe.jsonl"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(copy), "probe", "--arch", "amd64", "--runner", "r", "--out", str(out)],
        capture_output=True, text=True, env=env, check=False,
    )  # fmt: skip
    assert proc.returncode == 1, proc.stderr
    record = json.loads(out.read_text(encoding="utf-8").splitlines()[-1])
    assert record["verdict"] == "error"


def test_alert_job_is_limited_to_the_default_branch_ref() -> None:
    text = (SCRIPT.parents[2] / ".github/workflows/snapshot-canary.yml").read_text(
        encoding="utf-8"
    )
    assert "github.ref == format('refs/heads/{0}'" in text
    assert "github.ref_name ==" not in text


def test_a_download_one_byte_short_of_the_index_size_is_not_complete(
    monkeypatch,
) -> None:
    short = {
        "http_status": 200,
        "bytes": 4_999_999,
        "seconds": 1.0,
        "bytes_per_s": 4_999_999,
        "curl_exit": 0,
    }
    monkeypatch.setattr(canary, "curl_attempt", lambda url: dict(short))
    result = canary.run_throughput("http://x/y.deb", "y.deb", 5_000_000, 0)
    assert result["bytes_per_s"] == 0
    assert len(result["attempts"]) == canary.ATTEMPTS

    full = {**short, "bytes": 5_000_000, "bytes_per_s": 4_800_000}
    monkeypatch.setattr(canary, "curl_attempt", lambda url: dict(full))
    result = canary.run_throughput("http://x/y.deb", "y.deb", 5_000_000, 0)
    assert result["bytes_per_s"] == 4_800_000


def test_probe_records_validate_against_the_generated_model(tmp_path: Path) -> None:
    from dotfiles_py.generated.ci_health.canary_probe_schema import CanaryProbe

    env = _fake_bin(tmp_path, 0, PICK, "200 4900000 1.020 4803921")
    _, record = _probe(tmp_path, env)
    CanaryProbe.model_validate(record)
