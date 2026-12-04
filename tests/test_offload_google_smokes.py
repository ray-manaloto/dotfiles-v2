"""Regression tests for Kaggle deadline polling, Colab config recovery, and gwscli fail-closed checks."""

from __future__ import annotations

import os
import runpy
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
KAGGLE_SMOKE = ROOT / "tools/offload/kaggle_smoke.py"
COLAB_SMOKE = ROOT / "tools/offload/colab_smoke.py"
GWSCLI_TASK = ROOT / "unix/home/.config/mise/tasks/bootstrap/gwscli"


@pytest.fixture(autouse=True)
def _restore_sigterm_handler():
    """The smokes install a SIGTERM handler; never leak it into the test process."""
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


def test_kaggle_smoke_enforces_monotonic_deadline_and_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    monkeypatch.setenv("KAGGLE_USERNAME", "test-user")
    monkeypatch.setattr(
        module["tempfile"], "TemporaryDirectory", lambda: _FakeTempDir(tmp_path)
    )

    run_timeouts: list[object] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        run_timeouts.append(kwargs.get("timeout"))
        if argv[1:3] == ["kernels", "output"]:
            (tmp_path / "result.json").write_text('{"job": 55}', encoding="utf-8")
        return subprocess.CompletedProcess(argv, 0)

    clock = iter([100.0, 100.0, 105.0, 110.0])
    sleep_calls: list[float] = []
    status_timeouts: list[object] = []
    statuses = iter(["RUNNING", "COMPLETE"])

    def fake_check_output(argv: list[str], **kwargs: object) -> str:
        status_timeouts.append(kwargs.get("timeout"))
        return _status_line(argv, next(statuses))

    monkeypatch.setattr(module["subprocess"], "run", fake_run)
    monkeypatch.setattr(module["subprocess"], "check_output", fake_check_output)
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock))
    monkeypatch.setattr(module["time"], "sleep", lambda s: sleep_calls.append(s))

    assert module["main"]() == 0
    assert run_timeouts == [120.0, 120.0, 120.0]
    assert status_timeouts == [900.0, 890.0]
    assert sleep_calls == [10.0]

    # TimeoutExpired during status polling raises TimeoutError and runs remote delete.
    clock_timeout = iter([0.0, 0.0])
    delete_on_timeout: list[list[str]] = []
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock_timeout))

    def run_track_timeout(
        argv: list[str], **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["kernels", "delete"]:
            delete_on_timeout.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    def raise_timeout(argv: list[str], **kwargs: object) -> str:
        raw = kwargs.get("timeout")
        timeout = float(raw) if isinstance(raw, (int, float)) else 0.0
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(module["subprocess"], "run", run_track_timeout)
    monkeypatch.setattr(module["subprocess"], "check_output", raise_timeout)
    with pytest.raises(TimeoutError):
        module["main"]()
    assert len(delete_on_timeout) == 1
    assert delete_on_timeout[0][:4] == ["kaggle", "kernels", "delete", "-y"]

    # Exceeding the 900s deadline raises TimeoutError immediately and runs remote delete.
    clock_expired = iter([0.0, 0.0, 905.0])
    sleep_after_expiry: list[float] = []
    delete_on_deadline: list[list[str]] = []
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock_expired))

    def run_track_deadline(
        argv: list[str], **_kw: object
    ) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["kernels", "delete"]:
            delete_on_deadline.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(module["subprocess"], "run", run_track_deadline)
    monkeypatch.setattr(
        module["subprocess"],
        "check_output",
        lambda argv, **_kw: _status_line(argv, "RUNNING"),
    )
    monkeypatch.setattr(module["time"], "sleep", lambda s: sleep_after_expiry.append(s))
    with pytest.raises(TimeoutError):
        module["main"]()
    assert sleep_after_expiry == []
    assert len(delete_on_deadline) == 1
    assert delete_on_deadline[0][:4] == ["kaggle", "kernels", "delete", "-y"]


def test_kaggle_smoke_cleanup_failure_warns_without_masking_primary_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    monkeypatch.setenv("KAGGLE_USERNAME", "test-user")
    monkeypatch.setattr(
        module["tempfile"], "TemporaryDirectory", lambda: _FakeTempDir(tmp_path)
    )
    monkeypatch.setattr(module["time"], "monotonic", lambda: 0.0)

    # Case 1: remote error + delete failure preserves RuntimeError and prints manual command.
    def fail_delete(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["kernels", "delete"]:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="kernel still running"
            )
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(module["subprocess"], "run", fail_delete)
    monkeypatch.setattr(
        module["subprocess"], "check_output", lambda *_a, **_kw: "error"
    )
    with pytest.raises(RuntimeError, match="error"):
        module["main"]()
    err_text = capsys.readouterr().err
    assert "test-user/offload-smoke-" in err_text
    assert "kaggle kernels delete -y test-user/offload-smoke-" in err_text
    assert "kernel still running" in err_text

    # Case 2: delete TimeoutExpired after clean execution warns without raising.
    def timeout_delete(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["kernels", "output"]:
            (tmp_path / "result.json").write_text('{"job": 55}', encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0)
        if argv[1:3] == ["kernels", "delete"]:
            raw = kwargs.get("timeout")
            timeout = float(raw) if isinstance(raw, (int, float)) else 0.0
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(module["subprocess"], "run", timeout_delete)
    monkeypatch.setattr(
        module["subprocess"],
        "check_output",
        lambda argv, **_kw: _status_line(argv, "COMPLETE"),
    )
    assert module["main"]() == 0
    timeout_err = capsys.readouterr().err
    assert "kaggle kernels delete -y test-user/offload-smoke-" in timeout_err

    # Case 3: a nonzero push exit (e.g. transport error after the server saved the
    # kernel) still attempts the exact-ID delete, and the push error propagates.
    called_commands: list[list[str]] = []

    def fail_push(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        called_commands.append(argv)
        if argv[1:3] == ["kernels", "push"]:
            raise subprocess.CalledProcessError(1, argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(module["subprocess"], "run", fail_push)
    with pytest.raises(subprocess.CalledProcessError):
        module["main"]()
    assert [c[1:3] for c in called_commands] == [
        ["kernels", "push"],
        ["kernels", "delete"],
    ]
    assert called_commands[1][4] == called_commands[1][4].strip()
    assert called_commands[1][4].startswith("test-user/offload-smoke-")


def test_kaggle_smoke_generated_job_executes_probe_with_future_import(
    tmp_path: Path,
) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    build_job = module["_build_job_script"]

    future_dir = tmp_path / "future"
    future_dir.mkdir()
    future_probe = (
        '"""Synthetic probe using future annotations."""\n'
        "from __future__ import annotations\n\n"
        "def probe() -> dict[str, int]:\n"
        '    return {"job": 55}\n\n'
        'if __name__ == "__main__":\n'
        '    raise AssertionError("probe should not run as __main__")\n'
    )
    future_job = future_dir / "job.py"
    future_job.write_text(build_job(future_probe), encoding="utf-8")
    subprocess.run([sys.executable, str(future_job)], cwd=future_dir, check=True)
    assert (future_dir / "result.json").read_text(encoding="utf-8") == '{"job": 55}'

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_probe = (ROOT / "tools/offload/probe.py").read_text(encoding="utf-8")
    real_job = real_dir / "job.py"
    real_job.write_text(build_job(real_probe), encoding="utf-8")
    subprocess.run([sys.executable, str(real_job)], cwd=real_dir, check=True)
    assert '"job": 55' in (real_dir / "result.json").read_text(encoding="utf-8")


class _FakeTempDir:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> str:
        return str(self.path)

    def __exit__(self, *_args: object) -> None:
        return None


def test_colab_smoke_stops_named_session_and_fails_closed_on_stop_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = runpy.run_path(str(COLAB_SMOKE))
    counter = iter(
        ["ok", "runfail", "stopfail", "notfound", "stoptimeout", "sigterm", "missing"]
    )
    created: dict[str, Path] = {}

    def fake_mkdtemp(prefix: str = "") -> str:
        d = tmp_path / f"{prefix}{next(counter)}"
        d.mkdir(parents=True)
        created[d.name] = d
        return str(d)

    monkeypatch.setattr(module["tempfile"], "mkdtemp", fake_mkdtemp)
    probe_json = '{"job": 55, "architecture": "x86_64", "counters": "perf_missing"}\n'

    def run_ok(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text("{}", encoding="utf-8")
        return probe_json

    def run_fail(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text("{}", encoding="utf-8")
        raise subprocess.CalledProcessError(1, argv)

    stops: list[list[str]] = []
    terminated = "[colab] Stopping session 'x'...\n[colab] Session terminated.\n"

    def stop_rc(rc: int, stdout: str = terminated):
        def fake(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
            stops.append(argv)
            return subprocess.CompletedProcess(argv, rc, stdout=stdout, stderr="")

        return fake

    # Case A: success runs a named --keep session, stops it, removes the temp dir.
    monkeypatch.setattr(module["subprocess"], "check_output", run_ok)
    monkeypatch.setattr(module["subprocess"], "run", stop_rc(0))
    assert module["main"]() == 0
    assert not created["colab-smoke-ok"].exists()
    assert len(stops) == 1
    stop_name = stops[0][stops[0].index("-s") + 1]
    assert stops[0][5:7] == ["stop", "-s"]
    assert stop_name.startswith("smoke-")

    # Case B: a failed probe still stops the session and cleans up.
    stops.clear()
    monkeypatch.setattr(module["subprocess"], "check_output", run_fail)
    with pytest.raises(subprocess.CalledProcessError):
        module["main"]()
    assert len(stops) == 1
    assert not created["colab-smoke-runfail"].exists()

    # Case C: a successful probe with a failing stop fails closed and keeps config.
    capsys.readouterr()
    monkeypatch.setattr(module["subprocess"], "check_output", run_ok)
    monkeypatch.setattr(module["subprocess"], "run", stop_rc(1))
    with pytest.raises(RuntimeError, match="did not confirm teardown"):
        module["main"]()
    saved = created["colab-smoke-stopfail"] / "sessions.json"
    assert saved.is_file()
    err_text = capsys.readouterr().err
    assert f"--config {saved} sessions" in err_text
    assert f"--config {saved} stop -s smoke-" in err_text

    # Case C2: `stop` exits 0 on "not found" without unassigning; that is not proof.
    monkeypatch.setattr(
        module["subprocess"],
        "run",
        stop_rc(0, stdout="[colab] Session 'smoke-x' not found.\n"),
    )
    with pytest.raises(RuntimeError, match="did not confirm teardown"):
        module["main"]()
    assert (created["colab-smoke-notfound"] / "sessions.json").is_file()

    # Case D: a stop timeout also keeps config and fails.
    def stop_timeout(
        argv: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(argv, 300.0)

    monkeypatch.setattr(module["subprocess"], "run", stop_timeout)
    with pytest.raises(subprocess.TimeoutExpired):
        module["main"]()
    assert (created["colab-smoke-stoptimeout"] / "sessions.json").is_file()

    # Case D2: SIGTERM is turned into SystemExit, and the session is still stopped.
    assert (
        module["signal"].getsignal(module["signal"].SIGTERM)
        is module["_raise_on_sigterm"]
    )
    stops.clear()
    monkeypatch.setattr(module["subprocess"], "run", stop_rc(0))

    def run_sigterm(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text("{}", encoding="utf-8")
        module["_raise_on_sigterm"](module["signal"].SIGTERM, None)
        return ""

    monkeypatch.setattr(module["subprocess"], "check_output", run_sigterm)
    with pytest.raises(SystemExit) as exc:
        module["main"]()
    assert exc.value.code == 128 + module["signal"].SIGTERM
    assert len(stops) == 1
    assert not created["colab-smoke-sigterm"].exists()

    # Case E: failure before sessions.json exists skips stop and removes the temp dir.
    stops.clear()
    monkeypatch.setattr(module["subprocess"], "run", stop_rc(0))

    def fail_before_create(argv: list[str], **_kw: object) -> str:
        raise subprocess.CalledProcessError(1, argv)

    capsys.readouterr()
    monkeypatch.setattr(module["subprocess"], "check_output", fail_before_create)
    with pytest.raises(subprocess.CalledProcessError):
        module["main"]()
    assert stops == []
    assert not created["colab-smoke-missing"].exists()
    # The runtime may be assigned before sessions.json is written: warn, never claim success.
    missing_err = capsys.readouterr().err
    assert "teardown of smoke-" in missing_err
    assert "unconfirmed" in missing_err
    assert "colab --auth adc sessions" in missing_err


def _status_line(argv: list[str], state: str) -> str:
    return f'{argv[3]} has status "KernelWorkerStatus.{state}"\n'


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ('{k} has status "KernelWorkerStatus.COMPLETE"\n', "COMPLETE"),
        ('{k} has status "RUNNING"\n', "RUNNING"),
        (
            '{k} has status "KernelWorkerStatus.ERROR"\nFailure message: "boom"\n',
            "ERROR",
        ),
    ],
)
def test_kaggle_kernel_state_parses_exact_status(output: str, expected: str) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    kernel = "complete-user/offload-smoke-abc"
    assert module["_kernel_state"](output.format(k=kernel), kernel) == expected


def test_kaggle_kernel_state_rejects_unreadable_or_foreign_status() -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    kernel = "complete-user/offload-smoke-abc"
    for output in (
        f"{kernel} is complete",
        'other/kernel has status "KernelWorkerStatus.COMPLETE"',
        "",
    ):
        with pytest.raises(RuntimeError, match="unreadable Kaggle status"):
            module["_kernel_state"](output, kernel)


def test_kaggle_smoke_running_owner_named_complete_keeps_polling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    monkeypatch.setenv("KAGGLE_USERNAME", "complete-user")
    monkeypatch.setattr(
        module["tempfile"], "TemporaryDirectory", lambda: _FakeTempDir(tmp_path)
    )
    states = iter(["QUEUED", "RUNNING", "ERROR"])
    monkeypatch.setattr(
        module["subprocess"],
        "check_output",
        lambda argv, **_kw: _status_line(argv, next(states)),
    )
    monkeypatch.setattr(
        module["subprocess"],
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(module["time"], "sleep", lambda _s: None)
    with pytest.raises(RuntimeError, match="ended with ERROR"):
        module["main"]()


def _run_gwscli(home: Path, **extra_env: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
    }
    env.update(extra_env)
    return subprocess.run(
        ["bash", str(GWSCLI_TASK)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_bootstrap_gwscli_fails_closed_offline_and_on_mismatch(tmp_path: Path) -> None:
    # 1. Offline mode with missing binary fails nonzero.
    missing = _run_gwscli(tmp_path, MISE_OFFLINE="1")
    assert missing.returncode != 0
    assert "offline mode requires" in missing.stderr

    # 2. Offline mode with non-executable binary fails nonzero.
    gwscli_path = tmp_path / ".local/bin/gwscli"
    gwscli_path.parent.mkdir(parents=True)
    gwscli_path.write_text("#!/bin/sh\necho SHOULD_NOT_RUN\n", encoding="utf-8")
    gwscli_path.chmod(0o644)
    non_exec = _run_gwscli(tmp_path, MISE_OFFLINE="1")
    assert non_exec.returncode != 0
    assert "SHOULD_NOT_RUN" not in non_exec.stdout + non_exec.stderr

    # 3. Offline mode with mismatched executable fails closed and never runs binary.
    gwscli_path.chmod(0o755)
    offline_bad = _run_gwscli(tmp_path, MISE_OFFLINE="1")
    assert offline_bad.returncode != 0
    assert "checksum mismatch in offline mode" in offline_bad.stderr
    assert "SHOULD_NOT_RUN" not in offline_bad.stdout + offline_bad.stderr

    # 4. Online mode without --upgrade fails closed on mismatch and never runs binary.
    online_bad = _run_gwscli(tmp_path)
    assert online_bad.returncode != 0
    assert "rerun with --upgrade to replace it" in online_bad.stderr
    assert "SHOULD_NOT_RUN" not in online_bad.stdout + online_bad.stderr

    # 5. Dry-run without --upgrade fails closed on mismatch; with --upgrade reports upgrade.
    dry_bad = _run_gwscli(tmp_path, usage_dry_run="true")
    assert dry_bad.returncode != 0
    assert "checksum mismatch" in dry_bad.stderr
    dry_upgrade = _run_gwscli(tmp_path, usage_dry_run="true", usage_upgrade="true")
    assert dry_upgrade.returncode == 0
    assert "would upgrade" in dry_upgrade.stdout

    # 6. Dry-run with missing binary reports install.
    empty_home = tmp_path / "empty"
    empty_home.mkdir()
    dry_install = _run_gwscli(empty_home, usage_dry_run="true")
    assert dry_install.returncode == 0
    assert "would install" in dry_install.stdout


def test_bootstrap_gwscli_rejects_directory_destination(tmp_path: Path) -> None:
    real_dir_home = tmp_path / "real_dir_home"
    real_dir_dest = real_dir_home / ".local/bin/gwscli"
    real_dir_dest.mkdir(parents=True)

    symlink_home = tmp_path / "symlink_home"
    target_dir = symlink_home / "target_dir"
    target_dir.mkdir(parents=True)
    symlink_dest = symlink_home / ".local/bin/gwscli"
    symlink_dest.parent.mkdir(parents=True)
    symlink_dest.symlink_to(target_dir)

    for home, dest, extra in (
        (real_dir_home, real_dir_dest, {}),
        (real_dir_home, real_dir_dest, {"usage_dry_run": "true"}),
        (real_dir_home, real_dir_dest, {"MISE_OFFLINE": "1"}),
        (symlink_home, symlink_dest, {}),
        (symlink_home, symlink_dest, {"usage_dry_run": "true"}),
        (symlink_home, symlink_dest, {"MISE_OFFLINE": "1"}),
    ):
        proc = _run_gwscli(home, **extra)
        assert proc.returncode != 0
        assert str(dest) in proc.stderr
        assert "directory" in proc.stderr
        assert list(dest.iterdir()) == []


def test_kaggle_smoke_cleans_up_when_sigterm_interrupts_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = runpy.run_path(str(KAGGLE_SMOKE))
    monkeypatch.setenv("KAGGLE_USERNAME", "test-user")
    monkeypatch.setattr(
        module["tempfile"], "TemporaryDirectory", lambda: _FakeTempDir(tmp_path)
    )
    deletes: list[list[str]] = []

    def fake_run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        if argv[1:3] == ["kernels", "push"]:
            module["_raise_on_sigterm"](module["signal"].SIGTERM, None)
        if argv[1:3] == ["kernels", "delete"]:
            deletes.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(module["subprocess"], "run", fake_run)
    with pytest.raises(SystemExit):
        module["main"]()
    assert (
        module["signal"].getsignal(module["signal"].SIGTERM)
        is module["_raise_on_sigterm"]
    )
    assert len(deletes) == 1
    assert deletes[0][:4] == ["kaggle", "kernels", "delete", "-y"]


def test_bootstrap_gwscli_refuses_to_replace_non_executable_file(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    dest = home / ".local/bin/gwscli"
    dest.parent.mkdir(parents=True)
    dest.write_text("#!/bin/sh\necho local wrapper\n", encoding="utf-8")
    dest.chmod(0o644)
    for extra in ({"usage_dry_run": "true"}, {}):
        proc = _run_gwscli(home, **extra)
        assert proc.returncode != 0
        assert "checksum mismatch" in proc.stderr
        assert "--upgrade" in proc.stderr
        assert dest.read_text(encoding="utf-8") == "#!/bin/sh\necho local wrapper\n"


def test_colab_skill_example_stops_session_under_errexit(tmp_path: Path) -> None:
    skill = ROOT / "unix/home/.agents/skills/colab-operator/SKILL.md"
    text = skill.read_text(encoding="utf-8")
    start = text.index("```sh\ndir=")
    body = text[start + len("```sh\n") : text.index("```", start + 6)]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    fake = bin_dir / "colab"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{log}"\n'
        'case "$*" in *" run "*) exit 3 ;; *" stop "*) echo "[colab] Session terminated." ;; esac\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    script = tmp_path / "example.sh"
    script.write_text("set -e\n" + body, encoding="utf-8")
    proc = subprocess.run(
        ["bash", str(script)],
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    assert any(" run " in f" {c} " for c in calls)
    assert any(" stop " in f" {c} " for c in calls)
    assert proc.returncode == 3
