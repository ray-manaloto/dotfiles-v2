"""Exercise the project doctor command with a disposable terminal inventory."""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PS = shutil.which("ps") or "/bin/ps"
sys.path.insert(0, str(ROOT / "unix/home/.config/mise/lib"))

from tasks_py_loader import load_module  # noqa: E402

from fleet import tab_health  # noqa: E402


def _quota(windows: dict[str, list[dict]]) -> dict:
    return {
        "readings": [
            {"harness": name, "quota": {"probe_ok": True, "windows": rows}}
            for name, rows in windows.items()
        ]
    }


def _claude_usage(home: Path, *, weekly_used: float = 20, age: float = 0) -> None:
    now = time.time()
    (home / ".cache").mkdir(parents=True, exist_ok=True)
    (home / ".cache" / "claude-usage.json").write_text(
        json.dumps(
            {
                "five_hour": {"used_percentage": 5, "resets_at": int(now + 3600)},
                "seven_day": {
                    "used_percentage": weekly_used,
                    "resets_at": int(now + 86400),
                },
                "written_at": "20261203T120000.000000000+0000",
                "written_at_unix_ns": int((now - age) * 1e9),
            }
        ),
        encoding="utf-8",
    )


def _run_doctor(
    tmp_path: Path,
    *,
    terminals: list | None = None,
    screen: str = "",
    quota: dict | None = None,
    with_hc: bool = True,
    hc_script: str = '#!/bin/sh\ncd "$FIXTURE" && /bin/cat "$1"\n',
    cmd: tuple[str, ...] = ("agent-tab-health",),
    cwd: Path = ROOT,
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "ls").write_text(json.dumps({"terminals": terminals or []}))
    (tmp_path / "read").write_text(screen)
    (tmp_path / "quota").write_text(json.dumps(quota or _quota({})))
    stubs = {"mise": '#!/bin/sh\ncd "$FIXTURE" && /bin/cat quota\n'}
    if with_hc:
        stubs["hc"] = hc_script
    for name, body in stubs.items():
        binary = tmp_path / name
        binary.write_text(body)
        binary.chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(tmp_path),
        FIXTURE=str(tmp_path),
        HOME=str(tmp_path),
        CI="",
        DOTFILES_DOCTOR_SCOPE="",
    )
    return subprocess.run(
        [sys.executable, "-I", "-B", str(ROOT / "tasks/py/doctor_checks.py"), *cmd],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _gone(pid: int, wait: float = 5.0) -> bool:
    """True once pid no longer runs; an unreaped zombie counts as gone."""
    end = time.monotonic() + wait
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        state = subprocess.run(
            [PS, "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def _row(tmp_path: Path, agent: str = "codex", cwd_exists: bool = True) -> dict:
    return {
        "state": "live",
        "agent": agent,
        "address": "t1",
        "where": "space / reviewer",
        "cwd": str(tmp_path if cwd_exists else tmp_path / "landed"),
    }


@pytest.mark.parametrize(
    ("agent", "screen", "cwd_exists", "rc", "finding"),
    [
        ("codex", "ready", True, 0, ""),
        (
            "codex",
            "• Hook failed\n  └ No such file or directory (os error 2)",
            False,
            1,
            "hook failed",
        ),
        ("codex", "ready", False, 1, "close the landed tab"),
        (
            "codex",
            "• Hook failed: plugin contents changed",
            True,
            1,
            "restart this tab",
        ),
        ("claude-code", "  ⎿ PreToolUse:Bash hook error", True, 1, "hook failed"),
        ("codex", "Context 15% left", True, 0, "context 15% left"),
        ("codex", "Context 16% left", True, 0, ""),
        ("antigravity", "Neon | ctx 450k/~500k (90% · 50k left)", True, 0, "90% used"),
        ("antigravity", "Neon | ctx 1.2M/~2.0M (92% · 160k left)", True, 0, "92% used"),
        ("antigravity", "Neon | ctx 89% | q:5%", True, 0, ""),
        ("antigravity", "Context 1% left", True, 0, ""),
        ("codex", "Neon | ctx 99%", True, 0, ""),
        ("codex", "Investigate the text 'Hook failed' in this report", True, 0, ""),
        ("codex", "", True, 1, "screen unavailable"),
    ],
)
def test_doctor_tab(tmp_path, agent, screen, cwd_exists, rc, finding):
    _claude_usage(tmp_path)
    quota = _quota(
        {
            "agy": [{"label": "Gemini · Weekly", "remaining_percent": 50}],
            "codex": [{"label": "codex · Weekly", "remaining_percent": 9}],
        }
    )
    result = _run_doctor(
        tmp_path,
        terminals=[_row(tmp_path, agent, cwd_exists)],
        screen=screen,
        quota=quota,
    )
    output = result.stdout + result.stderr
    assert result.returncode == rc, output
    assert "WARN agent-tab-health: codex codex · Weekly quota 9.0% left" in output
    if finding:
        assert "reviewer (t1)" in output and finding in output
    else:
        assert "reviewer (t1)" not in output


def test_doctor_tab_missing_hc_still_reports_quota(tmp_path: Path) -> None:
    _claude_usage(tmp_path, weekly_used=95)
    quota = _quota({"codex": [{"label": "codex · Weekly", "remaining_percent": 4}]})
    result = _run_doctor(tmp_path, quota=quota, with_hc=False)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "WARN agent-tab-health: Herdr hc unavailable" in output
    assert "Herdr hc unavailable; skipped live tab inspection" in output
    assert "WARN agent-tab-health: codex codex · Weekly quota 4.0% left" in output
    assert "WARN agent-tab-health: claude Weekly quota 5.0% left" in output


def test_malformed_terminal_row_does_not_hide_later_tabs(tmp_path: Path) -> None:
    _claude_usage(tmp_path)
    terminals = [
        "junk",
        {"state": "live", "agent": "codex", "address": 7, "where": "x"},
        {"state": "live", "agent": ["codex"], "address": "t9", "where": "x"},
        _row(tmp_path, cwd_exists=False),
    ]
    result = _run_doctor(tmp_path, terminals=terminals, screen="ready")
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "terminal 0: terminal entry is not an object" in output
    assert "terminal 1: invalid terminal address" in output
    assert "terminal 2: terminal has a malformed agent" in output
    assert "reviewer (t1): working directory disappeared" in output
    assert "inspected 1 live agent tabs" not in output  # errors go to stderr only


@pytest.mark.parametrize(
    ("fields", "screen", "rc", "finding"),
    [
        (
            {"where": None, "name": "resume-1"},
            "• Hook failed",
            1,
            "resume-1 (t1): hook",
        ),
        ({"where": None}, "• Hook failed", 1, "t1 (t1): hook failed"),
        (
            {"where": None, "name": "resume-1"},
            "ready",
            0,
            "inspected 1 live agent tabs",
        ),
        ({"where": 7, "name": "resume-1"}, "ready", 1, "t1 has a malformed where"),
        ({"where": ["x"], "name": "resume-1"}, "ready", 1, "t1 has a malformed where"),
    ],
)
def test_tab_without_place_label_is_inspected(tmp_path, fields, screen, rc, finding):
    """Herdr's window app sets `where`; a container tab has only a name (#1862)."""
    _claude_usage(tmp_path)
    result = _run_doctor(tmp_path, terminals=[_row(tmp_path) | fields], screen=screen)
    output = result.stdout + result.stderr
    assert result.returncode == rc, output
    assert finding in output


def test_weekly_quota_skips_malformed_remaining_percent(tmp_path: Path) -> None:
    _claude_usage(tmp_path)
    quota = _quota(
        {
            "codex": [{"label": "Weekly", "remaining_percent": None}],
            "agy": [
                {"label": "Gemini · Weekly", "remaining_percent": 8},
                {"label": "Gemini · 5-hour", "remaining_percent": 2},
            ],
        }
    )
    result = _run_doctor(tmp_path, quota=quota)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert (
        "WARN agent-tab-health: codex Weekly quota unavailable; inspect env:quota"
        in output
    )
    assert "WARN agent-tab-health: agy Gemini · Weekly quota 8.0% left" in output
    # 5-hour windows are shown in the table but never warn.
    assert "QUOTA agent-tab-health: agy    Gemini · 5-hour" in output
    assert "5-hour quota" not in output


def test_quota_table_covers_all_three_harnesses(tmp_path: Path) -> None:
    _claude_usage(tmp_path)
    quota = _quota(
        {
            "agy": [{"label": "Gemini · Weekly", "remaining_percent": 60}],
            "codex": [{"label": "codex · Weekly", "remaining_percent": 70}],
        }
    )
    result = _run_doctor(tmp_path, quota=quota)
    assert result.returncode == 0, result.stderr
    table = [line for line in result.stdout.splitlines() if line.startswith("QUOTA ")]
    assert [line.split()[2] for line in table[1:]] == [
        "agy",
        "codex",
        "claude",
        "claude",
    ]
    assert "WARN" not in result.stdout


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        (lambda _home: None, "claude-usage.json missing"),
        (lambda home: _claude_usage(home, age=16 * 60), "claude quota stale"),
        (lambda home: _claude_usage(home, weekly_used=90), "claude Weekly quota 10.0%"),
        (lambda home: _claude_usage(home, weekly_used=89), None),
    ],
)
def test_claude_quota_file(monkeypatch, tmp_path, setup, expected) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    setup(tmp_path)
    rows, warnings = tab_health.claude_quota()
    if expected is None:
        assert warnings == []
        assert len(rows) == 2
    else:
        assert any(expected in warning for warning in warnings), warnings


def test_claude_quota_stale_when_window_reset_passed(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _claude_usage(tmp_path)
    future = time.time() + 2 * 86400
    _, warnings = tab_health.claude_quota(now=future)
    assert any("claude quota stale" in warning for warning in warnings), warnings


def test_claude_quota_out_of_range_reset_and_missing_weekly(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "claude-usage.json").write_text(
        json.dumps(
            {
                "five_hour": {"used_percentage": 50, "resets_at": 1e30},
                "seven_day": None,
                "written_at_unix_ns": time.time_ns(),
            }
        ),
        encoding="utf-8",
    )
    rows, warnings = tab_health.claude_quota()
    assert rows and rows[0].endswith("resets unknown")
    assert any("claude weekly quota unavailable" in w for w in warnings), warnings


def test_claude_quota_malformed_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "claude-usage.json").write_text("[1]", encoding="utf-8")
    assert tab_health.claude_quota() == (
        [],
        ["claude quota unreadable: ~/.cache/claude-usage.json is malformed"],
    )


def test_read_kills_probe_process_group_on_timeout(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild.pid"
    script = tmp_path / "probe.sh"
    script.write_text(f'#!/bin/sh\nsleep 30 &\necho $! > "{marker}"\nwait\n')
    script.chmod(0o755)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        tab_health._read(str(script), timeout=1)
    assert time.monotonic() - started < 10
    assert _gone(int(marker.read_text()))


def test_run_advisory_enforces_configured_timeout(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "unix").symlink_to(ROOT / "unix")
    (repo / "mise.toml").write_text(
        '[doctor.checks.agent-tab-health]\nrun = "x"\ntimeout = "2s"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    started = time.monotonic()
    result = _run_doctor(
        bin_dir,
        hc_script="#!/bin/sh\nexec /bin/sleep 60\n",
        cmd=("run-advisory", "agent-tab-health"),
        cwd=repo,
    )
    assert time.monotonic() - started < 30
    assert result.returncode == 124, result.stdout + result.stderr
    assert "exceeded its 2s doctor timeout" in result.stderr


def test_run_advisory_timeout_reaps_in_flight_probe(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "unix").symlink_to(ROOT / "unix")
    (repo / "mise.toml").write_text(
        '[doctor.checks.agent-tab-health]\nrun = "x"\ntimeout = "2s"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "probe.pid"
    # `hc ls` runs in its own session; its pid is the probe's process group.
    result = _run_doctor(
        bin_dir,
        hc_script=f'#!/bin/sh\necho $$ > "{marker}"\nexec /bin/sleep 60\n',
        cmd=("run-advisory", "agent-tab-health"),
        cwd=repo,
    )
    assert result.returncode == 124, result.stdout + result.stderr
    assert _gone(int(marker.read_text()))


def test_run_advisory_kills_term_resistant_descendant(
    tmp_path: Path, monkeypatch
) -> None:
    """A group member that ignores SIGTERM dies even after the check exits."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "unix").symlink_to(ROOT / "unix")
    (repo / "mise.toml").write_text(
        '[doctor.checks.agent-tab-health]\nrun = "x"\ntimeout = "2s"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hc").write_text("#!/bin/sh\nexec /bin/sleep 60\n")
    (bin_dir / "hc").chmod(0o755)
    marker = tmp_path / "stubborn.pid"
    # Stands in for the interpreter run-advisory launches: it leaves a
    # TERM-ignoring sleeper in the check's process group, then runs the check.
    wrapper = tmp_path / "python-wrapper"
    wrapper.write_text(
        "#!/bin/sh\n"
        "(trap '' TERM; exec /bin/sleep 60) &\n"
        f'echo $! > "{marker}"\n'
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    doctor_checks = load_module("doctor_checks")
    monkeypatch.setattr(doctor_checks.sys, "executable", str(wrapper))
    for key, value in (
        ("PATH", str(bin_dir)),
        ("HOME", str(tmp_path)),
        ("CI", ""),
        ("DOTFILES_DOCTOR_SCOPE", ""),
    ):
        monkeypatch.setenv(key, value)
    started = time.monotonic()
    assert doctor_checks._run_advisory(repo, "agent-tab-health") == 124
    assert time.monotonic() - started < 30
    assert _gone(int(marker.read_text()))


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_run_advisory_cancellation_reaps_the_check(tmp_path: Path, signum) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "unix").symlink_to(ROOT / "unix")
    (repo / "mise.toml").write_text(
        '[doctor.checks.agent-tab-health]\nrun = "x"\ntimeout = "120s"\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "probe.pid"
    (bin_dir / "hc").write_text(
        f'#!/bin/sh\necho $$ > "{marker}"\nexec /bin/sleep 60\n'
    )
    (bin_dir / "hc").chmod(0o755)
    env = dict(
        os.environ,
        PATH=str(bin_dir),
        HOME=str(tmp_path),
        CI="",
        DOTFILES_DOCTOR_SCOPE="",
    )
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(ROOT / "tasks/py/doctor_checks.py"),
            "run-advisory",
            "agent-tab-health",
        ],
        cwd=repo,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 20
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert marker.exists(), "the check never started its hc probe"
        started = time.monotonic()
        wrapper.send_signal(signum)
        assert wrapper.wait(timeout=30) == 128 + signum
        assert time.monotonic() - started < 15
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
            wrapper.wait()
    assert _gone(int(marker.read_text()))


def test_doctor_tab_survives_invalid_utf8_screen(tmp_path: Path) -> None:
    _claude_usage(tmp_path)
    result = _run_doctor(
        tmp_path,
        terminals=[_row(tmp_path)],
        hc_script='#!/bin/sh\nif [ "$1" = read ]; then printf "\\377\\376 garbage\\nContext 9%% left\\n"; '
        'else cd "$FIXTURE" && /bin/cat "$1"; fi\n',
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "reviewer (t1): Codex context 9% left" in output


def test_run_advisory_rejects_unknown_check(tmp_path: Path) -> None:
    result = _run_doctor(tmp_path, cmd=("run-advisory", "codex-hook-trust"))
    assert result.returncode == 2
    assert "is not an advisory check" in result.stderr


def test_doctor_timeout_covers_the_check_budget() -> None:
    doctor_checks = load_module("doctor_checks")
    configured = doctor_checks._doctor_timeout_seconds(ROOT, "agent-tab-health")
    assert configured > tab_health.CHECK_BUDGET_SECONDS + 10
    for name in (*doctor_checks.ADVISORY_CHECKS, *doctor_checks.MIXED_ADVISORY_CHECKS):
        assert doctor_checks._doctor_timeout_seconds(ROOT, name) > 0


@pytest.mark.parametrize(
    ("env_var", "value"),
    [("CI", "1"), ("DOTFILES_DOCTOR_SCOPE", "repo")],
)
def test_doctor_tab_skips_under_ci_and_repo_scope(
    tmp_path: Path, env_var: str, value: str
) -> None:
    env = dict(os.environ, PATH=str(tmp_path), HOME=str(tmp_path))
    env.pop("CI", None)
    env.pop("DOTFILES_DOCTOR_SCOPE", None)
    env[env_var] = value
    result = subprocess.run(
        [sys.executable, "-I", "-B", "tasks/py/doctor_checks.py", "agent-tab-health"],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "WARN" not in output
    assert "live agent tabs not probed" in output
