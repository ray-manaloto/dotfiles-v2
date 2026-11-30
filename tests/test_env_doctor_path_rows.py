"""env:doctor path-dups rows: warn-only, red on repeated or unexpanded-~ guest PATH entries."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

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
    assert _rows("timeout\x1fnotimeout\x1f\x1f") == [
        "WARN  mac     path-dups: guest has no timeout command; shells not probed"
    ]


def test_probe_without_timeout_never_runs_a_shell(tmp_path: Path) -> None:
    # A guest without `timeout` whose login rc stalls must not hang env:doctor.
    text = DOCTOR.read_text(encoding="utf-8")
    probe = text[text.index("cat <<'PROBE'\n") + 14 : text.index("PROBE\n)")]
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("env", "id", "awk", "sed", "tr", "grep", "paste", "tail", "bash"):
        real = shutil.which(tool)
        if real:
            (bindir / tool).symlink_to(real)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bash_profile").write_text("sleep 30\n", encoding="utf-8")
    out = subprocess.run(
        [shutil.which("bash") or "bash", "-c", probe],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "PATH": str(bindir)},
        timeout=10,
    )
    assert out.stdout == "timeout\x1fnotimeout\x1f\x1f\n"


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


def _mac_host(arg: str) -> subprocess.CompletedProcess:
    text = DOCTOR.read_text(encoding="utf-8")
    fn = re.search(r"^check_mac_host\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL)
    pr = re.search(r"^fail_row\(\) \{\n.*?^\}\n", text, re.MULTILINE | re.DOTALL)
    assert fn and pr
    script = (
        "uname() { echo Linux; }\nfail_count=0\n"
        + pr.group(0)
        + fn.group(0)
        + f"check_mac_host {arg}\necho fail_count=$fail_count\n"
    )
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=20
    )


def test_mac_host_is_skipped_visibly_in_the_all_fan_out_off_darwin() -> None:
    out = _mac_host("skip-ok").stdout
    assert "SKIPPED mac-host" in out and "fail_count=0" in out, out


def test_explicit_mac_host_target_still_fails_off_darwin() -> None:
    out = _mac_host("").stdout
    assert "FAIL  mac-host" in out and "fail_count=1" in out, out


def test_all_fan_out_passes_skip_ok_to_the_mac_host_probe() -> None:
    assert "check_mac_host skip-ok &" in DOCTOR.read_text(encoding="utf-8")
