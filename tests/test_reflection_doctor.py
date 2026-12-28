"""The env doctor keeps reflection failures advisory and actionable."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DOCTOR = REPO / "tasks" / "env" / "doctor"


def _doctor_function(tmp_path: Path, *, helper: str | None = None) -> Path:
    source = DOCTOR.read_text(encoding="utf-8")
    start = source.index("reflection_row() {")
    end = source.index("\n}\n", start) + 3
    function = source[start:end]
    env_dir = tmp_path / "tasks" / "env"
    cpp_dir = tmp_path / "tasks" / "cpp"
    env_dir.mkdir(parents=True)
    cpp_dir.mkdir(parents=True)
    script = env_dir / "doctor"
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        'pass_row() { printf \'PASS  %s  %s\\n\' "$1" "$2"; }\n'
        + function
        + "\nreflection_row mac-host bash -c\nprintf 'FOLLOWUP-CHECK-RAN\\n'\n",
        encoding="utf-8",
    )
    if helper is not None:
        (cpp_dir / "reflection").write_text(helper, encoding="utf-8")
    return script


def _run(script: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, check=True, timeout=15
    )


def test_unreadable_reflection_helper_warns_and_continues(tmp_path: Path) -> None:
    script = _doctor_function(tmp_path)

    result = _run(script)

    assert result.returncode == 0
    assert "WARN  mac-host" in result.stdout
    assert "cannot read" in result.stdout
    assert "tasks/env/../cpp/reflection" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    ("helper", "expected"),
    [
        ("exit 124", "timed out (exit status 124): no diagnostic"),
        (
            "exit 137",
            "exited with status 137 (possible SIGKILL): no diagnostic",
        ),
        ("printf 'compiler error'; exit 7", "exited with status 7: compiler error"),
        ("exit 0", "returned an unexpected result (exit status 0): no diagnostic"),
    ],
)
def test_probe_failure_keeps_status_and_output(
    tmp_path: Path, helper: str, expected: str
) -> None:
    script = _doctor_function(tmp_path, helper=helper)

    result = _run(script)

    assert result.returncode == 0
    assert expected in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


def test_target_hard_stops_precede_the_client_deadline() -> None:
    source = DOCTOR.read_text(encoding="utf-8")
    assert 'timeout -k 5 65 "$@"' in source
    calls = [
        line
        for line in source.splitlines()
        if line.lstrip().startswith("reflection_row ")
    ]
    assert len(calls) == 3  # Shared container path, VM, and Mac host.
    assert all("timeout -k 5 55 " in line for line in calls)


def _smoke_script(tmp_path: Path, smoke_body: str | None) -> Path:
    source = DOCTOR.read_text(encoding="utf-8")
    start = source.index("smoke_row() {")
    end = source.index("\n}\n", start) + 3
    env_dir = tmp_path / "tasks" / "env"
    cpp_dir = tmp_path / "tasks" / "cpp"
    env_dir.mkdir(parents=True)
    cpp_dir.mkdir(parents=True)
    if smoke_body is not None:
        (cpp_dir / "smoke").write_text(smoke_body, encoding="utf-8")
        (cpp_dir / "reflection").write_text("echo reflection-text\n", encoding="utf-8")
    script = env_dir / "doctor"
    script.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        'pass_row() { printf \'PASS  %s  %s\\n\' "$1" "$2"; }\n'
        + source[start:end]
        + "\nsmoke_row mac-host bash -c\nprintf 'FOLLOWUP-CHECK-RAN\\n'\n",
        encoding="utf-8",
    )
    return script


def test_smoke_row_passes_on_ready_and_ships_reflection_text(tmp_path: Path) -> None:
    script = _smoke_script(
        tmp_path,
        'grep -q reflection-text "${CPP_SMOKE_REFLECTION}"\necho "cpp:smoke: READY"\n',
    )

    result = _run(script)

    assert "PASS  mac-host  cpp:smoke: READY" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # docker exec can deliver stderr after the last line of stdout.
        ('echo "cpp:smoke: READY"\necho "g++: 16"\n', "PASS  mac-host"),
        ('echo "not cpp:smoke: READY"\necho done\n', "WARN  mac-host"),
        ('echo "cpp:smoke: READY soon"\n', "WARN  mac-host"),
        ('echo "cpp:smoke: READY"\nexit 1\n', "WARN  mac-host"),
    ],
)
def test_smoke_row_wants_ready_as_a_whole_line(
    tmp_path: Path, body: str, expected: str
) -> None:
    assert _run(_smoke_script(tmp_path, body)).stdout.startswith(expected)


def test_smoke_row_aborts_before_any_write_when_mktemp_fails(tmp_path: Path) -> None:
    sentinel = tmp_path / "smoke-ran"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    script = _smoke_script(tmp_path, f'touch "{sentinel}"\necho "cpp:smoke: READY"\n')
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "mktemp").write_text(
        f"#!/bin/sh\necho {scratch}\nexit 1\n", encoding="utf-8"
    )
    (fake / "mktemp").chmod(0o755)
    env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}

    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, timeout=15
    )

    assert not sentinel.exists()
    assert "PASS" not in result.stdout
    assert list(scratch.iterdir()) == []


def test_smoke_row_removes_its_scratch_directory(tmp_path: Path) -> None:
    note = tmp_path / "scratch-path"
    script = _smoke_script(
        tmp_path,
        f'printf "%s" "${{CPP_SMOKE_REFLECTION}}" >{note}\necho "cpp:smoke: READY"\n',
    )

    _run(script)

    recorded = note.read_text(encoding="utf-8")
    assert recorded.endswith("/reflection")
    assert not Path(recorded).exists()


def test_smoke_row_warns_with_the_failing_verdict(tmp_path: Path) -> None:
    script = _smoke_script(
        tmp_path,
        'echo "cpp:smoke: NOT READY (failed: gcc)"\nexit 1\n',
    )

    result = _run(script)

    assert "WARN  mac-host  cpp:smoke failed: exited with status 1" in result.stdout
    assert "NOT READY (failed: gcc)" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


def test_smoke_row_warns_when_the_task_is_unreadable(tmp_path: Path) -> None:
    result = _run(_smoke_script(tmp_path, None))

    assert "WARN  mac-host  cpp:smoke unavailable" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


def test_reflection_success_remains_a_pass_row(tmp_path: Path) -> None:
    script = _doctor_function(
        tmp_path, helper="printf 'clang-p2996@21: reflection returned 42\\n'\n"
    )

    result = _run(script)

    assert result.returncode == 0
    assert "PASS  mac-host  clang-p2996@21: reflection returned 42" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    "helper",
    [
        "printf 'ld: warning: ignoring duplicate libraries\\nclang-p2996@21.20261103.0: reflection returned 42\\n'\n",
        "printf 'clang-p2996@21.20261103.0: reflection returned 42\\nld: warning: ignoring duplicate libraries\\n'\n",
    ],
)
def test_reflection_row_accepts_verdict_before_or_after_diagnostic(
    tmp_path: Path, helper: str
) -> None:
    script = _doctor_function(tmp_path, helper=helper)

    result = _run(script)

    assert result.returncode == 0
    assert (
        "PASS  mac-host  clang-p2996@21.20261103.0: reflection returned 42\n"
        in result.stdout
    )
    assert "WARN  mac-host" not in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    ("helper", "expected_reason"),
    [
        (
            "printf ' clang-p2996@21: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42 \\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\r\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'prefix clang-p2996@21: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42 (extra)\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 41\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 4\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: failed; clang-p2996@21: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\nclang-p2996@21: reflection returned 41\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996: no pin\\nclang-p2996@21: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\nclang-p2996@22: reflection returned 42\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\n'; exit 7\n",
            "exited with status 7",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\n'; exit 124\n",
            "timed out (exit status 124)",
        ),
        (
            "printf 'clang-p2996@21: reflection returned 42\\n'; exit 137\n",
            "exited with status 137 (possible SIGKILL)",
        ),
    ],
)
def test_reflection_row_rejects_malformed_contradictory_and_nonzero_verdicts(
    tmp_path: Path, helper: str, expected_reason: str
) -> None:
    script = _doctor_function(tmp_path, helper=helper)

    result = _run(script)

    assert result.returncode == 0
    assert "PASS  mac-host" not in result.stdout
    assert (
        f"WARN  mac-host  clang-p2996 reflection probe failed: {expected_reason}"
        in result.stdout
    )
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    "smoke_body",
    [
        "printf 'cpp:smoke gcc: g++ (Homebrew GCC 16.2.0) 16.2.0 built and ran a C++26 program\\ncpp:smoke: READY\\n'\n",
        "printf 'cpp:smoke: READY\\ncpp:smoke gcc: g++ (Homebrew GCC 16.2.0) 16.2.0 built and ran a C++26 program\\n'\n",
    ],
)
def test_smoke_row_accepts_ready_before_or_after_diagnostic(
    tmp_path: Path, smoke_body: str
) -> None:
    script = _smoke_script(tmp_path, smoke_body)

    result = _run(script)

    assert result.returncode == 0
    assert (
        "PASS  mac-host  cpp:smoke: READY (reflection, clang-p2996 and GCC 16 each compile and run C++26)\n"
        in result.stdout
    )
    assert "WARN  mac-host" not in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout


@pytest.mark.parametrize(
    ("smoke_body", "expected_reason"),
    [
        ("exit 0\n", "returned an unexpected result (exit status 0)"),
        (
            "printf ' cpp:smoke: READY\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: READY \\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: READY\\r\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'prefix cpp:smoke: READY\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: READY (extra)\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: READ\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: FAIL gcc\\ncpp:smoke: READY\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: READY\\ncpp:smoke: NOT READY (failed: gcc)\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke gcc: FAILED: compiler error\\ncpp:smoke: READY\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        (
            "printf 'cpp:smoke: mktemp -d failed; nothing written\\ncpp:smoke: READY\\n'\n",
            "returned an unexpected result (exit status 0)",
        ),
        ("printf 'cpp:smoke: READY\\n'; exit 7\n", "exited with status 7"),
        ("printf 'cpp:smoke: READY\\n'; exit 124\n", "timed out (exit status 124)"),
        (
            "printf 'cpp:smoke: READY\\n'; exit 137\n",
            "exited with status 137 (possible SIGKILL)",
        ),
    ],
)
def test_smoke_row_rejects_malformed_contradictory_and_nonzero_verdicts(
    tmp_path: Path, smoke_body: str, expected_reason: str
) -> None:
    script = _smoke_script(tmp_path, smoke_body)

    result = _run(script)

    assert result.returncode == 0
    assert "PASS  mac-host" not in result.stdout
    assert f"WARN  mac-host  cpp:smoke failed: {expected_reason}" in result.stdout
    assert "FOLLOWUP-CHECK-RAN" in result.stdout
