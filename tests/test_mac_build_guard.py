"""tasks/py/mac_build_guard.py: every Mac image build needs >= 40 GiB free to start and stops under 25 GiB (#649)."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import os
import platform
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD = REPO_ROOT / "tasks/py/mac_build_guard.py"


def _write_free_gib(stub: Path, value: str) -> None:
    tmp = stub.with_name(f".{stub.name}.{os.getpid()}.tmp")
    tmp.write_text(value, encoding="utf-8")
    os.replace(tmp, stub)


def _heartbeat_body(
    beat: Path, pgid_file: Path, *, background_child: bool = False
) -> str:
    pgid_tmp = pgid_file.with_name(f".{pgid_file.name}.{os.getpid()}.tmp")
    record = (
        f'printf "%s\\n" "$$" > {shlex.quote(str(pgid_tmp))} '
        f"&& mv {shlex.quote(str(pgid_tmp))} {shlex.quote(str(pgid_file))}"
    )
    loop = f"while :; do echo x >> {shlex.quote(str(beat))}; sleep 0.05; done"
    if background_child:
        return f"{record}; sh -c {shlex.quote(loop)} & wait"
    return f"{record} && {loop}"


def _guard(
    tmp: Path, free_gib: str | None, *cmd: str, interval: str = "0.2"
) -> subprocess.Popen[str]:
    env = {**os.environ, "DOTFILES_GATE_TEST_HOOKS": "1"}
    stub = tmp / "free-gib"
    if free_gib is not None:
        _write_free_gib(stub, free_gib)
    env["DOTFILES_MAC_BUILD_FREE_GIB_FILE"] = str(stub)
    return subprocess.Popen(
        [sys.executable, "-I", "-B", str(GUARD), "--interval", interval, "--", *cmd],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@contextlib.contextmanager
def _managed_guard(
    tmp: Path,
    free_gib: str | None,
    *cmd: str,
    interval: str = "0.2",
    pgid_file: Path | None = None,
) -> Generator[subprocess.Popen[str]]:
    proc = _guard(tmp, free_gib, *cmd, interval=interval)
    failed = False
    try:
        yield proc
    except BaseException:
        failed = True
        raise
    finally:
        if failed and pgid_file is not None and pgid_file.exists():
            with contextlib.suppress(OSError, ValueError):
                pgid = int(pgid_file.read_text(encoding="utf-8").strip())
                if pgid > 0 and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()


def _load_guard():
    spec = importlib.util.spec_from_file_location("mac_build_guard_under_test", GUARD)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_build_lock_is_exclusive_names_its_holder_and_is_released(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Mac builds hold the docker-build lock exclusively (#1212): a second build waits, prints who holds
    the lock, and gives up after the bounded wait; the cap prune is refused the same way."""
    mod = _load_guard()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    lock_path = tmp_path / "state" / "dotfiles-v2" / "docker-build.lock"
    first, reason = mod.acquire_build_lock(0)
    assert first is not None and reason == ""
    try:
        assert lock_path.read_text().startswith(
            f"pid {os.getpid()} mac_build_guard build"
        )
        second, reason = mod.acquire_build_lock(0.3)
        assert second is None
        assert f"held by pid {os.getpid()} mac_build_guard build" in reason
        seen = capsys.readouterr()
        assert "waiting for the docker-build lock" in seen.out + seen.err
        probe = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)
    finally:
        os.close(first)
    released, reason = mod.acquire_build_lock(0)
    assert released is not None and reason == ""
    os.close(released)


def test_lock_holder_ignores_a_finished_holders_line(tmp_path: Path) -> None:
    mod = _load_guard()
    lock = tmp_path / "docker-build.lock"
    lock.write_text("pid 999999999 mac_build_guard build since x\n")
    assert "records nothing" in mod.lock_holder(lock)
    lock.write_text("")
    assert "records nothing" in mod.lock_holder(lock)


@pytest.mark.parametrize(
    ("raw", "want"),
    [("", 7200.0), ("60", 60.0), ("nan", 7200.0), ("-1", 7200.0), ("x", 7200.0)],
)
def test_lock_wait_override(monkeypatch, raw: str, want: float) -> None:
    mod = _load_guard()
    monkeypatch.setenv("DOTFILES_MAC_BUILD_LOCK_WAIT_S", raw)
    assert mod.lock_wait_s() == want


@pytest.mark.parametrize("free_gib", ["39", "39.9"])
def test_refuses_to_start_under_40_gib(tmp_path: Path, free_gib: str) -> None:
    marker = tmp_path / "started"
    with _managed_guard(tmp_path, free_gib, "touch", str(marker)) as proc:
        _, err = proc.communicate(timeout=30)
        assert proc.returncode == 73
        assert "below the 40 GiB needed to start" in err
        assert not marker.exists()


@pytest.mark.parametrize("free_gib", ["40", "41"])
def test_proceeds_at_or_above_40_gib_and_keeps_exit_status(
    tmp_path: Path, free_gib: str
) -> None:
    marker = tmp_path / "started"
    with _managed_guard(tmp_path, free_gib, "touch", str(marker)) as ok:
        assert ok.wait(timeout=30) == 0
        assert marker.exists()
    with _managed_guard(tmp_path, free_gib, "sh", "-c", "exit 3") as failed:
        assert failed.wait(timeout=30) == 3


@pytest.mark.parametrize("free_gib", [None, "abc", "nan", "inf", "-5"])
def test_unreadable_free_space_at_start_fails_closed(
    tmp_path: Path, free_gib: str | None
) -> None:
    marker = tmp_path / "started"
    with _managed_guard(tmp_path, free_gib, "touch", str(marker)) as proc:
        _, err = proc.communicate(timeout=30)
        assert proc.returncode == 73
        assert "fail-closed" in err
        assert not marker.exists()


@pytest.mark.parametrize("drop_to", ["24", "24.9"])
def test_aborts_the_whole_build_group_when_free_space_drops_under_25_gib(
    tmp_path: Path, drop_to: str
) -> None:
    beat = tmp_path / "beat"
    pgid_file = tmp_path / "build.pgid"
    # A child of the build (like buildx under `env`) keeps writing until the guard stops the group.
    body = _heartbeat_body(beat, pgid_file, background_child=True)
    with _managed_guard(tmp_path, "100", "sh", "-c", body, pgid_file=pgid_file) as proc:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert beat.exists(), "build never started"
        assert proc.poll() is None
        _write_free_gib(tmp_path / "free-gib", drop_to)
        _, err = proc.communicate(timeout=60)
        assert proc.returncode == 73
        assert "under the 25 GiB abort floor" in err
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size, "a build process survived the abort"


def test_aborts_mid_build_when_free_space_becomes_unreadable(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    pgid_file = tmp_path / "build.pgid"
    body = _heartbeat_body(beat, pgid_file, background_child=True)
    with _managed_guard(tmp_path, "100", "sh", "-c", body, pgid_file=pgid_file) as proc:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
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
        ["--interval", "nope", "--", "true"],
        ["--start-gib", "nope", "--", "true"],
        ["--bogus", "--", "true"],
        ["--interval"],
    ):
        res = subprocess.run(
            [sys.executable, "-I", "-B", str(GUARD), *args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 64, args
        assert "mac-build-guard:" in res.stderr, args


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
    pgid_file = tmp_path / "build.pgid"
    body = _heartbeat_body(beat, pgid_file)
    with _managed_guard(tmp_path, "100", "sh", "-c", body, pgid_file=pgid_file) as proc:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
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
    pgid_file = tmp_path / "build.pgid"
    body = _heartbeat_body(beat, pgid_file)
    with _managed_guard(tmp_path, "100", "sh", "-c", body, pgid_file=pgid_file) as proc:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert beat.exists(), "build never started"
        proc.terminate()
        proc.communicate(timeout=60)
        assert proc.returncode == 128 + 15
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size


def test_double_signal_tears_down_cleanly_without_unhandled_stop(
    tmp_path: Path,
) -> None:
    beat = tmp_path / "beat"
    pgid_file = tmp_path / "build.pgid"
    body = _heartbeat_body(beat, pgid_file)
    with _managed_guard(tmp_path, "100", "sh", "-c", body, pgid_file=pgid_file) as proc:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert beat.exists(), "build never started"
        proc.send_signal(signal.SIGTERM)
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=60)
        assert proc.returncode in (128 + signal.SIGTERM, 128 + signal.SIGINT), err
        assert "Traceback" not in err, err
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size


def test_signal_killed_build_child_reports_128_plus_signal(tmp_path: Path) -> None:
    with _managed_guard(tmp_path, "100", "sh", "-c", "kill -KILL $$") as proc:
        _, err = proc.communicate(timeout=30)
        assert proc.returncode == 128 + signal.SIGKILL, err


def test_signal_during_spawn_is_caught_and_reaps_child(tmp_path: Path) -> None:
    """A signal arriving during/right around Popen must never leak an unowned child or die with -SIGTERM."""
    stub = tmp_path / "free-gib"
    _write_free_gib(stub, "100")
    pgid_file = tmp_path / "spawned.pgid"
    script = (
        "import os, signal, subprocess, sys\n"
        f"import importlib.util\n"
        f"spec = importlib.util.spec_from_file_location('g', {str(GUARD)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "real_popen = mod.subprocess.Popen\n"
        "def spawn_then_signal(*args, **kwargs):\n"
        "    child = real_popen(*args, **kwargs)\n"
        f"    open({str(pgid_file)!r}, 'w').write(str(child.pid))\n"
        "    os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return child\n"
        "mod.subprocess.Popen = spawn_then_signal\n"
        "rc = mod.run(['sh', '-c', 'sleep 30'], interval=0.2, grace=1.0)\n"
        "sys.exit(rc)\n"
    )
    env = {
        **os.environ,
        "DOTFILES_GATE_TEST_HOOKS": "1",
        "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(stub),
    }
    err_file = tmp_path / "guard.err"
    proc: subprocess.Popen[bytes] | None = None
    try:
        with err_file.open("w", encoding="utf-8") as err_handle:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=err_handle,
            )
            rc = proc.wait(timeout=15)
        err = err_file.read_text(encoding="utf-8")
        assert rc == 128 + signal.SIGTERM, err
        assert "Traceback" not in err, err
        assert pgid_file.exists()
        pgid = int(pgid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            assert time.monotonic() < deadline, (
                f"process group {pgid} survived teardown"
            )
            time.sleep(0.05)
    finally:
        if pgid_file.exists():
            with contextlib.suppress(OSError, ValueError):
                pgid = int(pgid_file.read_text(encoding="utf-8").strip())
                if pgid > 0 and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)


def test_late_second_signal_during_exit_never_kills_guard(tmp_path: Path) -> None:
    """A late second signal during interpreter exit must not restore default_int_handler and kill with -SIGINT."""
    stub = tmp_path / "free-gib"
    _write_free_gib(stub, "100")
    beat = tmp_path / "beat"
    pgid_file = tmp_path / "build.pgid"
    body = _heartbeat_body(beat, pgid_file)
    script = (
        "import atexit, os, runpy, signal, sys\n"
        "atexit.register(lambda: os.kill(os.getpid(), signal.SIGINT))\n"
        f"sys.argv = [{str(GUARD)!r}, '--interval', '0.2', '--', 'sh', '-c', {body!r}]\n"
        f"runpy.run_path({str(GUARD)!r}, run_name='__main__')\n"
    )
    env = {
        **os.environ,
        "DOTFILES_GATE_TEST_HOOKS": "1",
        "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(stub),
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while (
            not (beat.exists() and pgid_file.exists()) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert beat.exists(), "build never started"
        proc.send_signal(signal.SIGTERM)
        _, err = proc.communicate(timeout=60)
        assert proc.returncode == 128 + signal.SIGTERM, err
        assert "Traceback" not in err, err
        size = beat.stat().st_size
        time.sleep(0.5)
        assert beat.stat().st_size == size
    finally:
        if pgid_file.exists():
            with contextlib.suppress(OSError, ValueError):
                pgid = int(pgid_file.read_text(encoding="utf-8").strip())
                if pgid > 0 and pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGKILL)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=5)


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
    is_darwin = platform.system() == "Darwin"
    for label, docker_host, guarded in (
        ("mac", "", True),
        ("pc", "", False),
        ("local", "", is_darwin),
        ("local", "unix:///var/run/docker.sock", is_darwin),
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


def test_doctor_check_rejects_narrowed_cpp_cert_condition(tmp_path: Path) -> None:
    """check_mac_build_disk_guard refuses tasks/cpp/cert if the Darwin local guard branch is dropped."""
    spec = importlib.util.spec_from_file_location(
        "doctor_checks_under_test", REPO_ROOT / "tasks/py/doctor_checks.py"
    )
    assert spec is not None and spec.loader is not None
    dc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dc)

    (tmp_path / "tasks/py").mkdir(parents=True)
    (tmp_path / "tasks/container").mkdir(parents=True)
    (tmp_path / "tasks/cpp").mkdir(parents=True)
    (tmp_path / "tasks/py/mac_build_guard.py").write_text("# stub\n", encoding="utf-8")
    (tmp_path / "tasks/container/up").write_text(
        'python3 -I -B "${root}/tasks/py/mac_build_guard.py" -- docker --builder desktop-linux\n',
        encoding="utf-8",
    )
    (tmp_path / "tasks/cpp/cert").write_text(
        "if [[ ${label} == mac ]]; then\n"
        '  bcmd=(python3 -I -B "${root}/tasks/py/mac_build_guard.py" -- "${bcmd[@]}")\n'
        "fi\n"
        'env -u BUILDX_BUILDER DOCKER_BUILDKIT=1 "${bcmd[@]}" "${root}"\n',
        encoding="utf-8",
    )
    errs = dc.check_mac_build_disk_guard(tmp_path)
    assert any("Darwin non-ssh label==local" in err for err in errs), errs


def test_imported_main_and_run_restore_mask_and_drop_cleanup_signal(
    tmp_path: Path,
) -> None:
    """Imported main()/run() must restore signal mask & handlers and discard cleanup-window signals."""
    stub = tmp_path / "free-gib"
    _write_free_gib(stub, "100")
    script = (
        "import importlib.util, os, signal\n"
        f"spec = importlib.util.spec_from_file_location('g', {str(GUARD)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "sigs = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)\n"
        "seen = []\n"
        "sentinels = {s: (lambda signum, _f, _s=s: seen.append((_s, signum))) for s in sigs}\n"
        "for s, h in sentinels.items():\n"
        "    signal.signal(s, h)\n"
        "signal.pthread_sigmask(signal.SIG_UNBLOCK, sigs)\n"
        "rc_main = mod.main(['--interval', '0.2', '--', 'true'])\n"
        "assert rc_main == 0, rc_main\n"
        "for s, h in sentinels.items():\n"
        "    assert signal.getsignal(s) is h, (s, signal.getsignal(s))\n"
        "blocked = signal.pthread_sigmask(signal.SIG_BLOCK, set()) & set(sigs)\n"
        "assert not blocked, f'leaked blocked signals after main: {blocked}'\n"
        "calls = [0]\n"
        "injected = [False]\n"
        "orig_sleep = mod.time.sleep\n"
        "def sleep_hook(secs):\n"
        "    if secs == 0 and calls[0] >= 2 and not injected[0]:\n"
        "        injected[0] = True\n"
        "        os.kill(os.getpid(), signal.SIGINT)\n"
        "    return orig_sleep(secs)\n"
        "def reader():\n"
        "    calls[0] += 1\n"
        "    if calls[0] == 3:  # reads 1-2 are the pre-spawn start checks; 3 is the first in-build poll\n"
        "        os.kill(os.getpid(), signal.SIGTERM)\n"
        "    return 100 * mod.GIB\n"
        "mod.time.sleep = sleep_hook\n"
        "try:\n"
        "    rc_run = mod.run(['sleep', '30'], interval=0.05, grace=0.2, reader=reader, restore_signals=True)\n"
        "finally:\n"
        "    mod.time.sleep = orig_sleep\n"
        "assert rc_run == 128 + signal.SIGTERM, rc_run\n"
        "assert injected[0] is True, 'finally time.sleep(0) hook did not run'\n"
        "assert seen == [], f'caller handler fired for discarded cleanup signal: {seen}'\n"
        "for s, h in sentinels.items():\n"
        "    assert signal.getsignal(s) is h, (s, signal.getsignal(s))\n"
        "blocked2 = signal.pthread_sigmask(signal.SIG_BLOCK, set()) & set(sigs)\n"
        "assert not blocked2, f'leaked blocked signals after run: {blocked2}'\n"
        "rc_cli = mod.main(['--interval', '0.2', '--', 'true'], restore_signals=False)\n"
        "assert rc_cli == 0, rc_cli\n"
        "for s in sigs:\n"
        "    assert signal.getsignal(s) is signal.SIG_IGN, (s, signal.getsignal(s))\n"
        "blocked3 = signal.pthread_sigmask(signal.SIG_BLOCK, set()) & set(sigs)\n"
        "assert not blocked3, f'leaked blocked signals after restore_signals=False: {blocked3}'\n"
    )
    env = {
        **os.environ,
        "DOTFILES_GATE_TEST_HOOKS": "1",
        "DOTFILES_MAC_BUILD_FREE_GIB_FILE": str(stub),
    }
    res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, (
        f"rc={res.returncode}\nstdout={res.stdout}\nstderr={res.stderr}"
    )


def test_build_refuses_when_the_cap_prune_holds_the_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """The exclusive cap prune wins: the build waits briefly, then starts nothing (exit 75)."""
    mod = _load_guard()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    lock_path = tmp_path / "state" / "dotfiles-v2" / "docker-build.lock"
    lock_path.parent.mkdir(parents=True)
    holder = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    try:
        assert mod.run(["true"], reader=lambda: 100 * mod.GIB, lock_wait=0.2) == 75
    finally:
        os.close(holder)
    assert mod.run(["true"], reader=lambda: 100 * mod.GIB, lock_wait=0.2) == 0


def _reader_dropping_free_gib(
    mod, stub: Path, after_first_read: str | None
) -> tuple[Callable[[], int | None], list[int | None]]:
    """Reads the real free-GiB stub, then changes it before the next read."""
    reads: list[int | None] = []

    def reader() -> int | None:
        value = mod.free_bytes()
        reads.append(value)
        if len(reads) == 1:
            if after_first_read is None:
                stub.unlink()
            else:
                _write_free_gib(stub, after_first_read)
        return value

    return reader, reads


def test_refuses_when_free_space_drops_while_waiting_for_the_build_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """The pre-wait reading can be stale: free space is rechecked after the lock wait."""
    mod = _load_guard()
    monkeypatch.setenv("DOTFILES_GATE_TEST_HOOKS", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    stub = tmp_path / "free-gib"
    _write_free_gib(stub, "100")
    monkeypatch.setenv("DOTFILES_MAC_BUILD_FREE_GIB_FILE", str(stub))
    marker = tmp_path / "started"
    reader, reads = _reader_dropping_free_gib(mod, stub, "30")

    assert mod.run(["touch", str(marker)], reader=reader, lock_wait=0.2) == 73
    assert len(reads) == 2 and reads[1] == 30 * mod.GIB
    assert not marker.exists()
    # The lock fd taken for the build is closed before the refusal returns.
    probe = os.open(
        tmp_path / "state" / "dotfiles-v2" / "docker-build.lock",
        os.O_RDWR | os.O_CREAT,
        0o600,
    )
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)


def test_refuses_when_free_space_becomes_unreadable_while_waiting(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    mod = _load_guard()
    monkeypatch.setenv("DOTFILES_GATE_TEST_HOOKS", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    stub = tmp_path / "free-gib"
    _write_free_gib(stub, "100")
    monkeypatch.setenv("DOTFILES_MAC_BUILD_FREE_GIB_FILE", str(stub))
    marker = tmp_path / "started"
    reader, reads = _reader_dropping_free_gib(mod, stub, None)

    assert mod.run(["touch", str(marker)], reader=reader, lock_wait=0.2) == 73
    assert len(reads) == 2 and reads[1] is None
    assert not marker.exists()
    assert "fail-closed" in capsys.readouterr().err


def test_interrupt_during_the_lock_wait_exits_like_a_signal(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    mod = _load_guard()
    marker = tmp_path / "started"

    def interrupted(_wait: float):
        raise KeyboardInterrupt

    monkeypatch.setattr(mod, "acquire_build_lock", interrupted)
    assert mod.run(["touch", str(marker)], reader=lambda: 100 * mod.GIB) == (
        128 + signal.SIGINT
    )
    assert not marker.exists()
    assert "nothing was started" in capsys.readouterr().err
