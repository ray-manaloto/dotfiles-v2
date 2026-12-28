"""env:doctor path-dups rows: warn-only, red on repeated or unexpanded-~ guest PATH entries."""

from __future__ import annotations

import os
import re
import select
import signal
import subprocess
from pathlib import Path

import pytest

DOCTOR = Path(__file__).resolve().parents[1] / "tasks/env/doctor"


def _rows(probe_out: str) -> list[str]:
    text = DOCTOR.read_text(encoding="utf-8")
    fn = re.search(r"^path_rows\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL)
    assert fn, "path_rows() not found"
    out = subprocess.run(
        ["bash", "-c", fn.group(0) + 'path_rows mac "$1"', "_", probe_out],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    return out.stdout.splitlines()


def test_clean_probe_has_no_rows() -> None:
    assert _rows("bash -l\x1fok\x1f\x1f\nzsh -i\x1fok\x1f\x1f") == []


def test_repeats_and_literal_tilde_each_warn() -> None:
    rows = _rows(
        "bash -l\x1fok\x1f$HOME/.local/bin\x1f~/.local/bin\nzsh -i\x1fok\x1f\x1f"
    )
    assert rows == [
        "WARN  mac     path-dups: bash -l PATH repeats $HOME/.local/bin "
        "(likely an installer rc block re-adding an entry)",
        "WARN  mac     path-dups: bash -l PATH has unexpanded ~/.local/bin "
        "(a quoted ~ never resolves)",
    ]


def test_tilde_with_no_repeats_is_not_read_as_a_repeat() -> None:
    # Empty fields must survive the split (a whitespace IFS would collapse them).
    assert _rows("bash -l\x1fok\x1f\x1f~/.local/bin") == [
        "WARN  mac     path-dups: bash -l PATH has unexpanded ~/.local/bin "
        "(a quoted ~ never resolves)"
    ]


def test_a_pipe_in_an_entry_does_not_shift_fields() -> None:
    rows = _rows("bash -l\x1fok\x1f/opt/a|b\x1f")
    assert rows == [
        "WARN  mac     path-dups: bash -l PATH repeats /opt/a|b "
        "(likely an installer rc block re-adding an entry)"
    ]


def test_degraded_probe_is_a_named_warn_not_a_pass() -> None:
    assert _rows("") == [
        "WARN  mac     path-dups probe unavailable (no output from the guest)"
    ]
    assert _rows("zsh -i\x1fnopath\x1f\x1f") == [
        "WARN  mac     path-dups: zsh -i printed no PATH"
    ]
    assert _rows("zsh -i\x1ftimeout\x1f\x1f") == [
        "WARN  mac     path-dups: zsh -i timed out after 20s before printing PATH"
    ]


def test_probe_starts_each_shell_from_a_clean_environment() -> None:
    text = DOCTOR.read_text(encoding="utf-8")
    probe = text[text.index('path_probe="$(') : text.index("PROBE\n)")]
    assert "env -i HOME=" in probe
    assert "@@PATH=" in probe


def test_rows_run_beside_parity_before_the_gates() -> None:
    text = DOCTOR.read_text(encoding="utf-8")
    for check in ("check_container", "check_vm"):
        body = text[text.index(f"{check}() {{") :]
        parity = body.index("parity_rows ")
        assert body.index("path_rows ") > parity
        gate = 'doctor_out="$(' if check == "check_container" else "tart exec -i"
        assert body.index("path_rows ") < body.index(gate)


def test_target_timeout_preserves_other_rows_and_mac_host_skip_policy(tmp_path):
    for tool, body in {
        "uname": "echo Linux",
        "bash": "exit 0",  # host harness versions
        "docker": "echo false",
        "ssh": "exit 1",
        "timeout": 'case "$*" in 30*) echo abc;; *" vm") exit 124;; -k*) shift 3; exec "$@";; *) exit 2;; esac',
    }.items():
        stub = tmp_path / tool
        stub.write_text("#!/bin/sh\n" + body + "\n")
        stub.chmod(0o755)

    def run(target):
        result = subprocess.run(
            ["/bin/bash", str(DOCTOR)],
            capture_output=True,
            text=True,
            timeout=10,
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "usage_target": target,
            },
        )
        assert result.returncode == 1, result.stderr
        return result.stdout

    out = run("all")
    assert "[mac-host] (rc=0)" in out and "SKIPPED mac-host" in out
    assert "[pc-ctr] (rc=1)" in out and "container" in out
    assert "[vm] (rc=124)" in out and "target timeout" in out
    assert "target timeout" in run("vm")
    assert "FAIL  mac-host" in run("mac-host")


@pytest.mark.parametrize("cancel", [True, False], ids=["cancel", "deadline"])
def test_doctor_stops_the_transport_and_its_child(tmp_path, cancel):
    # The open pipe outlives the parent if either the transport or its child survives.
    for tool, body in {
        "git": "echo abc",
        "bash": "exit 0",
        "ssh": 'sleep 5 &\nprintf x >&"$ready"\nwait',
        "timeout": (
            'if [[ $1 == -k ]]; then shift 3; set -- -k 1 "$limit" "$@"; fi\n'
            'exec /usr/bin/timeout "$@"'
        ),
    }.items():
        stub = tmp_path / tool
        stub.write_text("#!/bin/bash\n" + body + "\n")
        stub.chmod(0o755)

    reader, writer = os.pipe()
    with (
        os.fdopen(reader, "rb") as done,
        subprocess.Popen(
            ["/bin/bash", str(DOCTOR)],
            env={
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "HOME": str(tmp_path),
                "usage_target": "pc-host",
                "usage_host": "fixture.invalid",
                "ready": str(writer),
                "limit": "10" if cancel else "1",
            },
            start_new_session=True,
            pass_fds=(writer,),
        ) as doctor,
    ):
        os.close(writer)
        assert select.select([done], [], [], 5)[0] and done.read(1) == b"x"
        if cancel:
            os.killpg(doctor.pid, signal.SIGTERM)
        assert doctor.wait(timeout=3) != 0
        assert select.select([done], [], [], 1)[0] and done.read(1) == b""


def test_guest_drift_does_not_count_failed_status_as_clean(tmp_path):
    text = DOCTOR.read_text()
    git = tmp_path / "git"
    git.write_text(
        '#!/bin/sh\ncase "$*" in *abbrev*) echo main;; *rev-parse*) echo abc;; *) exit 2;; esac\n'
    )
    git.chmod(0o755)
    script = (
        text[: text.index("# Advisory")]
        + text[text.index("guest_checkout=") : text.index("version_ge()")]
    )
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            script
            + """
want_main_sha=abc
have=$(sh -c "$guest_checkout" sh /workspace) || have=""
check_drift pc sync "$have"
check_drift vm sync "main abc"
check_drift vm sync "main abc 0"
""",
        ],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert [row.split()[0] for row in result.stdout.splitlines()] == [
        "FAIL",
        "FAIL",
        "PASS",
    ]
