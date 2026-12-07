"""tasks/py/mac_build_guard.py: every Mac image build needs >= 40 GiB free to start and stops under 25 GiB (#649)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "tasks/py/mac_build_guard.py"


def _guard(
    tmp: Path, free_gib: str | None, *cmd: str, interval: str = "0.2"
) -> subprocess.Popen[str]:
    env = {**os.environ, "DOTFILES_GATE_TEST_HOOKS": "1"}
    stub = tmp / "free-gib"
    if free_gib is not None:
        stub.write_text(free_gib, encoding="utf-8")
    env["DOTFILES_MAC_BUILD_FREE_GIB_FILE"] = str(stub)
    return subprocess.Popen(
        [sys.executable, "-I", "-B", str(GUARD), "--interval", interval, "--", *cmd],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _load_guard():
    spec = importlib.util.spec_from_file_location("mac_build_guard_under_test", GUARD)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("free_gib", ["39", "39.9"])
def test_refuses_to_start_under_40_gib(tmp_path: Path, free_gib: str) -> None:
    marker = tmp_path / "started"
    proc = _guard(tmp_path, free_gib, "touch", str(marker))
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 73
    assert "below the 40 GiB needed to start" in err
    assert not marker.exists()


@pytest.mark.parametrize("free_gib", ["40", "41"])
def test_proceeds_at_or_above_40_gib_and_keeps_exit_status(
    tmp_path: Path, free_gib: str
) -> None:
    marker = tmp_path / "started"
    ok = _guard(tmp_path, free_gib, "touch", str(marker))
    assert ok.wait(timeout=30) == 0
    assert marker.exists()
    failed = _guard(tmp_path, free_gib, "sh", "-c", "exit 3")
    assert failed.wait(timeout=30) == 3


@pytest.mark.parametrize("free_gib", [None, "abc", "nan", "inf", "-5"])
def test_unreadable_free_space_at_start_fails_closed(
    tmp_path: Path, free_gib: str | None
) -> None:
    marker = tmp_path / "started"
    proc = _guard(tmp_path, free_gib, "touch", str(marker))
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 73
    assert "fail-closed" in err
    assert not marker.exists()


@pytest.mark.parametrize("drop_to", ["24", "24.9"])
def test_aborts_the_whole_build_group_when_free_space_drops_under_25_gib(
    tmp_path: Path, drop_to: str
) -> None:
    beat = tmp_path / "beat"
    # A child of the build (like buildx under `env`) keeps writing until the guard stops the group.
    body = f"sh -c 'while :; do echo x >> \"{beat}\"; sleep 0.05; done' & wait"
    proc = _guard(tmp_path, "100", "sh", "-c", body)
    deadline = time.monotonic() + 20
    while not beat.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert beat.exists(), "build never started"
    assert proc.poll() is None
    (tmp_path / "free-gib").write_text(drop_to, encoding="utf-8")
    _, err = proc.communicate(timeout=60)
    assert proc.returncode == 73
    assert "under the 25 GiB abort floor" in err
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size, "a build process survived the abort"


def test_aborts_mid_build_when_free_space_becomes_unreadable(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    body = f"sh -c 'while :; do echo x >> \"{beat}\"; sleep 0.05; done' & wait"
    proc = _guard(tmp_path, "100", "sh", "-c", body)
    deadline = time.monotonic() + 20
    while not beat.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert beat.exists(), "build never started"
    assert proc.poll() is None
    (tmp_path / "free-gib").unlink()
    _, err = proc.communicate(timeout=60)
    assert proc.returncode == 73
    assert "an unreadable amount of free" in err
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size, "a build process survived unreadable abort"


def test_reuses_gate_slot_disk_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_guard()
    monkeypatch.delenv("DOTFILES_GATE_TEST_HOOKS", raising=False)
    monkeypatch.delenv("DOTFILES_MAC_BUILD_FREE_GIB_FILE", raising=False)
    expected = 41 * (1 << 30)
    monkeypatch.setattr(
        mod,
        "_gate_slot",
        lambda: SimpleNamespace(
            disk_reading=lambda: ("/System/Volumes/Data", 50, expected)
        ),
    )
    assert mod.free_bytes() == expected

    # Real gate_slot.disk_reading() failing closed on an unreadable volume produces None.
    monkeypatch.undo()
    mod = _load_guard()
    monkeypatch.setenv("DOTFILES_GATE_TEST_HOOKS", "1")
    monkeypatch.delenv("DOTFILES_MAC_BUILD_FREE_GIB_FILE", raising=False)
    monkeypatch.setenv("DOTFILES_GATE_DISK_PATH", str(tmp_path / "missing-volume"))
    assert mod.free_bytes() is None


def test_usage_errors() -> None:
    for args in (
        [],
        ["--abort-gib", "50", "--", "true"],
        ["--interval", "0", "--", "true"],
        ["--start-gib", "inf", "--", "true"],
        ["--abort-gib", "nan", "--", "true"],
        ["--interval", "inf", "--", "true"],
    ):
        res = subprocess.run(
            [sys.executable, "-I", "-B", str(GUARD), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 64, args


def test_test_hook_needs_the_gate_test_switch(tmp_path: Path) -> None:
    """An inherited stub cannot weaken the guard: without DOTFILES_GATE_TEST_HOOKS=1 the real volume is read."""
    stub = tmp_path / "free-gib"
    stub.write_text("1000000", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "DOTFILES_GATE_TEST_HOOKS"}
    env["DOTFILES_MAC_BUILD_FREE_GIB_FILE"] = str(stub)
    probe = (
        "import importlib.util;"
        f"s=importlib.util.spec_from_file_location('g',{str(GUARD)!r});"
        "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
        "print(m.free_bytes())"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert out != str(1000000 * (1 << 30))


def test_a_killed_guard_takes_the_build_down_with_it(tmp_path: Path) -> None:
    """A step timeout SIGKILLs the guard; the build in its own group must not run on unguarded."""
    beat = tmp_path / "beat"
    proc = _guard(
        tmp_path, "100", "sh", "-c", f'while :; do echo x >> "{beat}"; sleep 0.05; done'
    )
    deadline = time.monotonic() + 20
    while not beat.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert beat.exists(), "build never started"
    proc.kill()
    proc.wait(timeout=10)
    time.sleep(2.5)  # the watcher polls the guard once a second
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size, "the build outlived its guard"


def test_sigterm_stops_the_build_and_reports_the_signal(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    proc = _guard(
        tmp_path, "100", "sh", "-c", f'while :; do echo x >> "{beat}"; sleep 0.05; done'
    )
    deadline = time.monotonic() + 20
    while not beat.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    proc.terminate()
    proc.communicate(timeout=60)
    assert proc.returncode == 128 + 15
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size


def test_cpp_cert_guard_block_runs_under_bash_32(tmp_path: Path) -> None:
    """Verify the mac_build_guard block in tasks/cpp/cert runs cleanly under bash 3.2 `set -u`."""
    cert = (REPO_ROOT / "tasks/cpp/cert").read_text(encoding="utf-8")
    start = cert.index("# Every Mac (Docker Desktop) build is disk-gated")
    end = cert.index(
        'env -u BUILDX_BUILDER DOCKER_BUILDKIT=1 "${bcmd[@]}" "${root}"', start
    )
    block = cert[start:end]
    bash = "/bin/bash" if Path("/bin/bash").exists() else "bash"
    script_path = tmp_path / "probe.sh"
    script_path.write_text(
        "set -euo pipefail\nf() {\n local label=$1 root=/r\n local -a bcmd=(docker buildx build)\n"
        + block
        + 'printf "%s\\n" "${bcmd[@]}"\n}\nf "$1"\n',
        encoding="utf-8",
    )
    for label, docker_host, guarded in (
        ("mac", "", True),
        ("pc", "", False),
        ("local", "ssh://pc", False),
    ):
        env = {k: v for k, v in os.environ.items() if k != "DOCKER_HOST"}
        if docker_host:
            env["DOCKER_HOST"] = docker_host
        out = subprocess.run(
            [bash, str(script_path), label],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        assert ("/r/tasks/py/mac_build_guard.py" in out) is guarded, (
            label,
            docker_host,
            out,
        )
        assert out[-3:] == ["docker", "buildx", "build"]
