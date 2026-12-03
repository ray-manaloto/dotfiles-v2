"""Regression tests for Kaggle deadline polling, Colab config recovery, and gwscli fail-closed checks."""

from __future__ import annotations

import os
import runpy
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
KAGGLE_SMOKE = ROOT / "tools/offload/kaggle_smoke.py"
COLAB_SMOKE = ROOT / "tools/offload/colab_smoke.py"
GWSCLI_TASK = ROOT / "unix/home/.config/mise/tasks/bootstrap/gwscli"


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
    statuses = iter(["running", "complete"])

    def fake_check_output(argv: list[str], **kwargs: object) -> str:
        status_timeouts.append(kwargs.get("timeout"))
        return next(statuses)

    monkeypatch.setattr(module["subprocess"], "run", fake_run)
    monkeypatch.setattr(module["subprocess"], "check_output", fake_check_output)
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock))
    monkeypatch.setattr(module["time"], "sleep", lambda s: sleep_calls.append(s))

    assert module["main"]() == 0
    assert run_timeouts == [120.0, 120.0]
    assert status_timeouts == [900.0, 890.0]
    assert sleep_calls == [10.0]

    # TimeoutExpired during status polling raises TimeoutError rather than looping.
    clock_timeout = iter([0.0, 0.0])
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock_timeout))

    def raise_timeout(argv: list[str], **kwargs: object) -> str:
        raw = kwargs.get("timeout")
        timeout = float(raw) if isinstance(raw, (int, float)) else 0.0
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(module["subprocess"], "check_output", raise_timeout)
    with pytest.raises(TimeoutError):
        module["main"]()

    # Exceeding the 900s deadline raises TimeoutError immediately without sleeping past deadline.
    clock_expired = iter([0.0, 0.0, 905.0])
    sleep_after_expiry: list[float] = []
    monkeypatch.setattr(module["time"], "monotonic", lambda: next(clock_expired))
    monkeypatch.setattr(
        module["subprocess"], "check_output", lambda *_a, **_kw: "running"
    )
    monkeypatch.setattr(module["time"], "sleep", lambda s: sleep_after_expiry.append(s))
    with pytest.raises(TimeoutError):
        module["main"]()
    assert sleep_after_expiry == []


class _FakeTempDir:
    def __init__(self, path: Path) -> None:
        self.path = path

    def __enter__(self) -> str:
        return str(self.path)

    def __exit__(self, *_args: object) -> None:
        return None


def test_colab_smoke_cleans_up_on_success_and_preserves_config_on_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = runpy.run_path(str(COLAB_SMOKE))
    counter = iter(["ok", "err", "kbd", "missing"])
    created: dict[str, Path] = {}

    def fake_mkdtemp(prefix: str = "") -> str:
        d = tmp_path / f"{prefix}{next(counter)}"
        d.mkdir(parents=True)
        created[d.name] = d
        return str(d)

    monkeypatch.setattr(module["tempfile"], "mkdtemp", fake_mkdtemp)

    # Case A: clean completion removes temp dir.
    def ok_output(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text("{}", encoding="utf-8")
        return '{"job": 55, "architecture": "x86_64", "counters": "perf_missing"}\n'

    monkeypatch.setattr(module["subprocess"], "check_output", ok_output)
    assert module["main"]() == 0
    assert not created["colab-smoke-ok"].exists()

    # Case B1: failure after sessions.json creation preserves file and prints --config recovery.
    def fail_after_create(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text(
            '{"active": 1}', encoding="utf-8"
        )
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(module["subprocess"], "check_output", fail_after_create)
    with pytest.raises(subprocess.CalledProcessError):
        module["main"]()
    saved_err = created["colab-smoke-err"] / "sessions.json"
    assert saved_err.is_file()
    err_text = capsys.readouterr().err
    assert f"--config {saved_err} sessions" in err_text
    assert f"--config {saved_err} stop -s <name>" in err_text

    # Case B2: KeyboardInterrupt also preserves sessions.json and prints recovery.
    def interrupt_after_create(argv: list[str], **_kw: object) -> str:
        Path(argv[argv.index("--config") + 1]).write_text(
            '{"active": 1}', encoding="utf-8"
        )
        raise KeyboardInterrupt

    monkeypatch.setattr(module["subprocess"], "check_output", interrupt_after_create)
    with pytest.raises(KeyboardInterrupt):
        module["main"]()
    saved_kbd = created["colab-smoke-kbd"] / "sessions.json"
    assert saved_kbd.is_file()
    assert f"--config {saved_kbd} sessions" in capsys.readouterr().err

    # Case C: failure before sessions.json exists removes empty temp dir.
    def fail_before_create(argv: list[str], **_kw: object) -> str:
        raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(module["subprocess"], "check_output", fail_before_create)
    with pytest.raises(subprocess.CalledProcessError):
        module["main"]()
    assert not created["colab-smoke-missing"].exists()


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
