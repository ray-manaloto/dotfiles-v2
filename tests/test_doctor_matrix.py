"""Fail-closed advisory output handling for doctor:matrix."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "tasks/doctor/matrix"
DOCTOR_CHECKS = ROOT / "tasks/py/doctor_checks.py"


def test_list_advisories_matches_the_ordered_registry() -> None:
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(DOCTOR_CHECKS), "list-advisories"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.splitlines() == [
        "reviewer-plugins-auth",
        "main-checkout-plan-pin",
        "apt-snapshot-age",
        "native-status-coverage",
        "landed-plan-open-phases",
        "host-dns",
        "host-load",
        "stale-workaround",
        "codex-catalog-cache",
        "agent-tab-health",
        "mise-outdated-coverage",
        "agent-tabs-launched-right",
        "roster-state-drift",
        "native-health",
    ]


@pytest.fixture
def matrix_env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text(
        "#!/bin/sh\n"
        'if [ "${4:-}" = "list-advisories" ]; then\n'
        '  printf "%b" "${MATRIX_ADVISORY_OUTPUT-advisory-one\\n}"\n'
        "  exit 0\n"
        "fi\n"
        # doctor:matrix replays each advisory as `run-advisory <name>`.
        'name="${4:-}"; [ "${name}" = "run-advisory" ] && name="${5:-}"\n'
        'if [ -n "${MATRIX_FAIL_ADVISORY:-}" ] && '
        '[ "${name}" = "${MATRIX_FAIL_ADVISORY}" ]; then\n'
        '  echo "synthetic advisory failure" >&2\n'
        "  exit 17\n"
        "fi\n"
        'printf "WARN synthetic advisory warning\\n"\n',
        encoding="utf-8",
    )
    (bin_dir / "mise").write_text(
        "#!/bin/sh\n"
        'case "${1:-} ${2:-}" in\n'
        '  "doctor project")\n'
        '    if [ -n "${MATRIX_TIMEOUT:-}" ]; then echo "ERROR slow timed out"; exit 1; fi\n'
        '    echo "4 passed, 0 failed" ;;\n'
        '  "which shipkit") exit 1 ;;\n'
        '  "run -q") exit 0 ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    for name in ("sh", "dirname", "grep", "sed", "tail"):
        executable = shutil.which(name)
        assert executable
        (bin_dir / name).symlink_to(executable)
    (bin_dir / "python3").chmod(0o755)
    (bin_dir / "mise").chmod(0o755)
    return {
        **os.environ,
        "PATH": str(bin_dir),
        "HOME": str(tmp_path),
        "MATRIX_ADVISORY_OUTPUT": "advisory-one\\n",
    }


def _run_matrix(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", str(MATRIX)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_matrix_names_timed_out_checks(matrix_env: dict[str, str]) -> None:
    result = _run_matrix({**matrix_env, "MATRIX_TIMEOUT": "1"})
    assert result.returncode and "ERROR slow timed out" in result.stdout


def test_matrix_prints_advisory_warnings_and_preserves_success(
    matrix_env: dict[str, str],
) -> None:
    result = _run_matrix(matrix_env)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert "WARN synthetic advisory warning" in result.stderr
    assert "doctor:matrix: 1 of 4 shells ran and passed" in result.stdout


@pytest.mark.parametrize(
    ("advisory_output", "fail_advisory", "diagnostic"),
    [
        ("", "", "list-advisories returned no checks"),
        ("advisory-one\\n\\nadvisory-two\\n", "", "returned a blank check"),
        ("advisory-one\\n\\n", "", "returned a blank check"),
        (
            "advisory-one\\n",
            "advisory-one",
            "advisory advisory-one failed with exit 17",
        ),
    ],
)
def test_matrix_fails_closed_for_bad_advisory_results(
    matrix_env: dict[str, str],
    advisory_output: str,
    fail_advisory: str,
    diagnostic: str,
) -> None:
    matrix_env["MATRIX_ADVISORY_OUTPUT"] = advisory_output
    matrix_env["MATRIX_FAIL_ADVISORY"] = fail_advisory

    result = _run_matrix(matrix_env)

    assert result.returncode != 0
    assert diagnostic in result.stderr


def _build_agent_health_matrix_env(
    tmp_path: Path, *, screen: str, cwd_exists: bool
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fixture_dir = tmp_path / "fixture"
    fixture_dir.mkdir()
    tab_cwd = fixture_dir / "wt" if cwd_exists else fixture_dir / "landed"
    if cwd_exists:
        tab_cwd.mkdir()

    row = {
        "state": "live",
        "agent": "codex",
        "address": "t1",
        "where": "space / reviewer",
        "cwd": str(tab_cwd),
    }
    (fixture_dir / "ls").write_text(json.dumps({"terminals": [row]}), encoding="utf-8")
    (fixture_dir / "read").write_text(screen, encoding="utf-8")
    (fixture_dir / "quota").write_text(
        json.dumps(
            {
                "readings": [
                    {
                        "harness": harness,
                        "quota": {
                            "probe_ok": True,
                            "windows": [
                                {
                                    "label": "Weekly",
                                    "remaining_percent": 9
                                    if harness == "codex"
                                    else 80,
                                }
                            ],
                        },
                    }
                    for harness in ("agy", "claude", "codex")
                ]
            }
        ),
        encoding="utf-8",
    )

    real_python = shlex.quote(sys.executable)
    (bin_dir / "python3").write_text(
        "#!/bin/sh\n"
        'if [ "${4:-}" = "list-advisories" ]; then\n'
        f"  out=$({real_python} -I -B tasks/py/doctor_checks.py list-advisories) || exit $?\n"
        '  printf "%s\\n" "$out" | grep -qx "agent-tab-health" || {\n'
        '    echo "missing agent-tab-health from list-advisories" >&2\n'
        "    exit 1\n"
        "  }\n"
        '  printf "agent-tab-health\\n"\n'
        "  exit 0\n"
        "fi\n"
        f'exec {real_python} "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "hc").write_text(
        '#!/bin/sh\ncd "$FIXTURE" && cat "$1"\n',
        encoding="utf-8",
    )
    (bin_dir / "mise").write_text(
        "#!/bin/sh\n"
        'case "${1:-} ${2:-} ${3:-}" in\n'
        '  "run env:quota "*) cat "$FIXTURE/quota" ;;\n'
        '  "run env:quota"*) cat "$FIXTURE/quota" ;;\n'
        "  *)\n"
        '    case "${1:-} ${2:-}" in\n'
        '      "doctor project") echo "4 passed, 0 failed" ;;\n'
        '      "which shipkit") exit 1 ;;\n'
        '      "run -q") exit 0 ;;\n'
        "      *) exit 0 ;;\n"
        "    esac\n"
        "    ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    for name in ("sh", "cat", "dirname", "grep", "sed", "tail"):
        executable = shutil.which(name)
        assert executable
        (bin_dir / name).symlink_to(executable)
    for exe in ("python3", "hc", "mise"):
        (bin_dir / exe).chmod(0o755)
    env = dict(os.environ)
    env.pop("CI", None)
    env.pop("DOTFILES_DOCTOR_SCOPE", None)
    env["PATH"] = str(bin_dir)
    env["HOME"] = str(tmp_path)
    env["FIXTURE"] = str(fixture_dir)
    return env


def test_matrix_replays_agent_tab_health_advisories_on_pass(tmp_path: Path) -> None:
    env = _build_agent_health_matrix_env(
        tmp_path, screen="Context 15% left", cwd_exists=True
    )

    result = _run_matrix(env)

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert (
        "WARN agent-tab-health: reviewer (t1): Codex context 15% left" in result.stderr
    )
    assert "WARN agent-tab-health: codex Weekly quota 9.0% left" in result.stderr
    assert "doctor:matrix: 1 of 4 shells ran and passed" in result.stdout


def test_matrix_fails_when_agent_tab_health_hits_hard_error(tmp_path: Path) -> None:
    env = _build_agent_health_matrix_env(
        tmp_path,
        screen="• Hook failed\n  └ No such file or directory (os error 2)",
        cwd_exists=False,
    )

    result = _run_matrix(env)

    assert result.returncode != 0
    assert (
        "doctor:matrix: advisory agent-tab-health failed with exit 1" in result.stderr
    )
    assert "reviewer (t1):" in result.stderr
