"""Hermetic tests for the G19 phase 1a package-install guard (deadline plus clear snapshot message)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "unix/home/.config/mise/assets/container/apt-snapshot-guard.sh"
PIN = "20261201T192657Z"
POOL = f"https://snapshot.ubuntu.com/ubuntu/{PIN}/pool/main/g/gcc-16/libgomp1_16.1.0-1_arm64.deb"
BASH = shutil.which("bash") or "/bin/bash"


def _run(
    tmp_path: Path,
    body: str,
    *,
    deadline: str = "20",
    conf: bool = True,
    conf_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = tmp_path / "cmd.sh"
    cmd.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    cmd.chmod(0o755)
    conf_path = tmp_path / "apt-snapshot.conf"
    if conf:
        conf_path.write_text(
            conf_text if conf_text is not None else f'APT::Snapshot "{PIN}";\n',
            encoding="utf-8",
        )
    return subprocess.run(
        [BASH, str(SCRIPT), str(conf_path), str(cmd)],
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "TMPDIR": str(tmp_path),
            "APT_SNAPSHOT_DEADLINE": deadline,
        },
        timeout=60,
        check=False,
    )


def test_success_passes_output_through(tmp_path: Path) -> None:
    proc = _run(tmp_path, "echo 'Setting up gcc-16'\n")
    assert proc.returncode == 0, proc.stderr
    assert "Setting up gcc-16" in proc.stdout
    assert "apt-snapshot-guard" not in proc.stderr


def test_other_failure_keeps_its_own_message_and_code(tmp_path: Path) -> None:
    proc = _run(
        tmp_path, "echo \"E: Version '1.0' for 'gcc-16' was not found\"\nexit 100\n"
    )
    assert proc.returncode == 100
    assert "was not found" in proc.stdout
    assert "retry later" not in proc.stderr


@pytest.mark.parametrize(
    ("url", "code"),
    [
        (POOL, "503"),
        (POOL, "502"),
        (
            POOL.replace("https://", "http://HTTPS///"),
            "503",
        ),  # DOTFILES_APT_CACHE rewrite
        (POOL.replace(".com/", ".com:8443/"), "503"),  # explicit port
    ],
)
def test_snapshot_fetch_failure_is_named(tmp_path: Path, url: str, code: str) -> None:
    proc = _run(
        tmp_path,
        f"echo 'Ign:12 {url}'\n"
        f"echo 'E: Failed to fetch {url}  {code}  Service Unavailable [IP: 185.125.189.36 443]'\n"
        "echo 'E: Unable to fetch some archives, maybe run apt update or try with --fix-missing?'\n"
        "exit 100\n",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert (
        f"snapshot.ubuntu.com {PIN} unavailable (HTTP {code} during apt fetch"
        in proc.stderr
    )
    assert "retry later" in proc.stderr
    assert url in proc.stderr


def test_deadline_while_downloading_is_a_snapshot_failure(tmp_path: Path) -> None:
    # apt-get update finished (its own "Fetched"), then the install crawled (#520, #526 CI).
    proc = _run(
        tmp_path,
        "echo 'Fetched 34.1 MB in 7s (4784 kB/s)'\n"
        f"echo 'Get:1 {POOL} [52.1 kB]'\n"
        "sleep 30\n",
        deadline="2",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"snapshot.ubuntu.com {PIN} unavailable (too slow" in proc.stderr
    assert "2s deadline" in proc.stderr


def test_deadline_before_any_fetch_completes_is_a_snapshot_failure(
    tmp_path: Path,
) -> None:
    proc = _run(tmp_path, f"echo 'Ign:1 {POOL}'\nsleep 30\n", deadline="2")
    assert proc.returncode == 1
    assert "unavailable (too slow" in proc.stderr


def test_deadline_after_downloads_finished_is_not_blamed_on_the_snapshot(
    tmp_path: Path,
) -> None:
    proc = _run(
        tmp_path,
        f"echo 'Get:1 {POOL} [52.1 kB]'\n"
        "echo 'Fetched 224 MB in 47s (4795 kB/s)'\n"
        "echo 'Setting up gcc-16'\n"
        "sleep 30\n",
        deadline="2",
    )
    assert proc.returncode == 124
    assert "not a snapshot failure" in proc.stderr
    assert "retry later" not in proc.stderr


@pytest.mark.parametrize(
    ("argv_conf", "deadline", "expected"),
    [
        (False, "20", "usage:"),
        (True, "0", "positive number"),
        (True, "1m", "positive number"),
    ],
)
def test_usage_errors_exit_2(
    tmp_path: Path, argv_conf: bool, deadline: str, expected: str
) -> None:
    proc = _run(tmp_path, "exit 0\n", deadline=deadline, conf=argv_conf)
    assert proc.returncode == 2
    assert expected in proc.stderr


def test_early_sigkill_is_not_a_deadline_hit(tmp_path: Path) -> None:
    # An OOM or external SIGKILL (137) before the deadline keeps its own exit code.
    proc = _run(
        tmp_path, f"echo 'Get:1 {POOL} [52.1 kB]'\nkill -9 $$\n", deadline="100"
    )
    assert proc.returncode == 137
    assert "retry later" not in proc.stderr


def test_warning_fetch_line_does_not_mask_the_real_error(tmp_path: Path) -> None:
    diff = f"https://snapshot.ubuntu.com/ubuntu/{PIN}/dists/stonking/main/binary-arm64/Packages.diff/Index"
    proc = _run(
        tmp_path,
        f"echo 'W: Failed to fetch {diff}  404  Not Found [IP: 185.125.189.36 443]'\n"
        "echo 'E: dpkg: error processing archive gcc-16'\n"
        "exit 100\n",
    )
    assert proc.returncode == 100
    assert "dpkg: error processing archive" in proc.stdout
    assert "apt-snapshot-guard" not in proc.stderr


def test_pool_404_points_at_the_pin(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        f"echo 'E: Failed to fetch {POOL}  404  Not Found [IP: 185.125.189.36 443]'\nexit 100\n",
    )
    assert proc.returncode == 1
    assert (
        f"snapshot.ubuntu.com {PIN} not found (HTTP 404 during apt fetch); check APT::Snapshot"
        in proc.stderr
    )
    assert "retry later" not in proc.stderr


def test_deadline_without_apt_activity_is_not_blamed_on_the_snapshot(
    tmp_path: Path,
) -> None:
    proc = _run(tmp_path, "echo 'creating user dev'\nsleep 30\n", deadline="2")
    assert proc.returncode == 124
    assert "not a snapshot failure" in proc.stderr


def test_deadline_after_hit_only_update_is_not_blamed_on_the_snapshot(
    tmp_path: Path,
) -> None:
    # Warm lists cache: update prints only Hit: lines and no "Fetched"; the .debs are cached too.
    proc = _run(
        tmp_path,
        f"echo 'Hit:1 https://snapshot.ubuntu.com/ubuntu/{PIN} stonking InRelease'\n"
        "echo 'Need to get 0 B/224 MB of archives.'\n"
        "echo 'Setting up gcc-16'\n"
        "sleep 30\n",
        deadline="2",
    )
    assert proc.returncode == 124
    assert "not a snapshot failure" in proc.stderr
    assert "retry later" not in proc.stderr


SECURITY = "http://security.ubuntu.com/ubuntu/pool/main/o/openssl/libssl3_3.0_amd64.deb"


def test_self_exit_124_is_not_a_deadline_hit(tmp_path: Path) -> None:
    # F3 (#526 advisory): a command that returns 124 by itself, with a fetch line in its output,
    # used to be blamed on the snapshot and turned into exit 1. The timer never fired.
    proc = _run(tmp_path, f"echo 'Get:1 {POOL} [52.1 kB]'\nexit 124\n", deadline="100")
    assert proc.returncode == 124, proc.stdout + proc.stderr
    assert "retry later" not in proc.stderr
    assert "deadline" not in proc.stderr


def test_stalled_non_snapshot_repo_is_not_blamed_on_the_snapshot(
    tmp_path: Path,
) -> None:
    # F1: a stalled live security mirror keeps exit 124 and is named, not snapshot.ubuntu.com.
    proc = _run(
        tmp_path,
        "echo 'Fetched 34.1 MB in 7s (4784 kB/s)'\n"
        f"echo 'Get:1 {SECURITY} [52.1 kB]'\n"
        "sleep 30\n",
        deadline="2",
    )
    assert proc.returncode == 124, proc.stdout + proc.stderr
    assert "apt deadline exceeded (security.ubuntu.com)" in proc.stderr
    assert "snapshot.ubuntu.com" not in proc.stderr
    assert "retry later" not in proc.stderr


def test_cache_rewritten_non_snapshot_repo_names_its_real_host(
    tmp_path: Path,
) -> None:
    url = SECURITY.replace("http://", "http://HTTPS///")
    proc = _run(tmp_path, f"echo 'Get:1 {url} [52.1 kB]'\nsleep 30\n", deadline="2")
    assert proc.returncode == 124
    assert "apt deadline exceeded (security.ubuntu.com)" in proc.stderr
    assert "snapshot.ubuntu.com" not in proc.stderr


def test_other_pin_on_snapshot_host_is_not_blamed_on_this_pin(
    tmp_path: Path,
) -> None:
    other = POOL.replace(PIN, "20990101T000000Z")
    proc = _run(tmp_path, f"echo 'Get:1 {other} [52.1 kB]'\nsleep 30\n", deadline="2")
    assert proc.returncode == 124
    assert f"snapshot.ubuntu.com {PIN}" not in proc.stderr


def test_mixed_pending_fetches_are_not_attributed_to_the_snapshot(
    tmp_path: Path,
) -> None:
    proc = _run(
        tmp_path,
        f"echo 'Get:1 {POOL} [52.1 kB]'\necho 'Get:2 {SECURITY} [9 kB]'\nsleep 30\n",
        deadline="2",
    )
    assert proc.returncode == 124
    assert "apt deadline exceeded (" in proc.stderr
    assert "security.ubuntu.com" in proc.stderr
    assert "retry later" not in proc.stderr


def test_real_apt_fetch_line_shape_without_trailing_path_is_the_snapshot(
    tmp_path: Path,
) -> None:
    # apt prints the repository base URI, with no trailing slash, before "suite/component arch pkg".
    line = f"Ign:1 https://snapshot.ubuntu.com/ubuntu/{PIN} stonking/main amd64 gcc-16 amd64 16.1.0-1"
    proc = _run(tmp_path, f"echo '{line}'\nsleep 30\n", deadline="2")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"snapshot.ubuntu.com {PIN} unavailable (too slow" in proc.stderr


def test_prefixed_fetch_lines_are_still_attributed(tmp_path: Path) -> None:
    # A wrapper that prefixes each line (build log timestamps) must not hide the pending fetch.
    proc = _run(tmp_path, f"echo '#7 41.2 Ign:1 {POOL}'\nsleep 30\n", deadline="2")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"snapshot.ubuntu.com {PIN} unavailable (too slow" in proc.stderr


def test_unreadable_pin_never_claims_the_snapshot(tmp_path: Path) -> None:
    proc = _run(
        tmp_path,
        f"echo 'Ign:1 {POOL}'\nsleep 30\n",
        deadline="2",
        conf_text="# no pin here\n",
    )
    assert proc.returncode == 124
    assert "retry later" not in proc.stderr
    assert "apt deadline exceeded (snapshot.ubuntu.com)" in proc.stderr
