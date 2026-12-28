"""gate:slot facade: host capacity, pressure, kernel-held lanes, status, nested admission and cancel drain.

Every test uses a temp lock dir and a stubbed load; none touches the real slot dir.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tasks_py_loader import load_module

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "tasks/py/gate_slot.py"
WRAPPER = ROOT / "tasks/gate/slot"
PROBE = ROOT / "tests/gate_slot_kill_probe.py"
MKDIR_FIXTURE = ROOT / "tests/fixtures/gate-slot-mkdir-v1/slot.txt"
GATE = [sys.executable, "-I", "-B", str(PY)]


def env_for(slots: Path, load: float | str = 5, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("usage_", "DOTFILES_GATE", "PLAN_ID"))
    }
    env.update(
        PLAN_ID="test-plan",
        DOTFILES_GATE_SLOTS_DIR=str(slots),
        DOTFILES_GATE_LOAD=str(load),
        DOTFILES_GATE_POLL="0.1",
        DOTFILES_GATE_PSI_CPU="1",
        DOTFILES_GATE_PSI_MEM="1",
        DOTFILES_GATE_MEMPRESSURE="1",
        DOTFILES_GATE_CPU_AVAILABLE="50",
        DOTFILES_GATE_MEM_AVAILABLE="50",
        DOTFILES_GATE_NCPU="10",
        DOTFILES_GATE_DISK_USED="10",
        DOTFILES_GATE_TEST_HOOKS="1",
        # Most cases were written for three lanes; the host-limit tests pass a wider count.
        DOTFILES_GATE_LANE_COUNT="3",
    )
    if str(load) == "45":  # historical: load 45 meant only s1 was eligible
        env["DOTFILES_GATE_LANE_COUNT"] = "1"
    env.update(extra)
    return env


def gate(
    slots: Path, load: float | str, *args: str, **extra: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*GATE, *args],
        env=env_for(slots, load, **extra),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def spawn(
    slots: Path, load: float | str, *args: str, **extra: str
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [*GATE, *args],
        env=env_for(slots, load, **extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def busy(path: Path) -> bool:
    """Independent kernel probe of one lane file."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def wait_for(predicate, what: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def hold_lane(slots: Path, lane: str) -> int:
    """Take a lane as an unrelated holder (no label); the caller closes the fd to release it."""
    slots.mkdir(parents=True, exist_ok=True)
    fd = os.open(slots / f"{lane}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_runs_command_propagates_exit_and_frees_lane(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    res = gate(slots, 5, "--", "sh", "-c", "exit 7")
    assert res.returncode == 7
    assert not busy(slots / "s1.lock")


def test_gate_process_itself_holds_the_lane(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    out = tmp_path / "out"
    res = gate(
        slots,
        5,
        "--label",
        "me",
        "--",
        "sh",
        "-c",
        f"echo $$ > {out}; cat {slots}/s1.lock >> {out}",
    )
    assert res.returncode == 0
    pid, label = out.read_text().split("\n", 1)
    assert (
        f"pid={pid} who=me " in label
    )  # no wrapper: the labelled pid is the gate's own pid


@pytest.mark.parametrize(("load", "lane"), [(10, "s1"), (45, "s1"), (130, "s1")])
def test_first_eligible_lane_is_s1(tmp_path: Path, load: float, lane: str) -> None:
    slots = tmp_path / "slots"
    res = gate(slots, load, "--", "sh", "-c", f"ls {slots}")
    assert res.stdout.split() == [f"{lane}.lock"]


@pytest.mark.parametrize("cores", ["2", "4", "8", "12"])
# One lane per two cores: the stub is the Mac physical core count, or the Linux budget (half of nproc).
def test_hardware_worker_budget(tmp_path: Path, cores: str) -> None:
    slots = tmp_path / "slots"
    env = {
        "DOTFILES_GATE_NCPU": cores,
        "PYTEST_XDIST_AUTO_NUM_WORKERS": "100",
        "DOTFILES_GATE_LANE_COUNT": "5",
    }
    ran = gate(slots, 130, "--", "printenv", "PYTEST_XDIST_AUTO_NUM_WORKERS", **env)
    assert ran.returncode == 0 and ran.stdout.strip() == str(min(6, int(cores)))
    available_lanes = min(
        5, int(cores) // 2 if sys.platform == "darwin" else int(cores)
    )
    assert gate(slots, 130, "--status", **env).stdout.count(": free") == available_lanes


@pytest.mark.parametrize(
    ("gated", "ncpus", "inherited", "expected"),
    [
        (False, "", None, "6"),
        (True, "12", None, "6"),
        (True, "8", None, "6"),
        (True, "12", "2", "2"),
    ],
)
def test_repository_worker_default_gated_and_ungated(
    tmp_path: Path, gated: bool, ncpus: str, inherited: str | None, expected: str
) -> None:
    mise = shutil.which("mise")
    if not mise:
        pytest.skip("mise is not installed")
    # Start clean so a parent pytest/gate worker setting cannot bias the
    # supposedly uncapped repository-default case.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("usage_", "DOTFILES_GATE", "PLAN_ID"))
    }
    env.pop("PYTEST_XDIST_AUTO_NUM_WORKERS", None)
    env.update(MISE_AUTO_INSTALL="0", MISE_NOT_FOUND_AUTO_INSTALL="0")
    if inherited is not None:
        env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = inherited
    command = [
        mise,
        "--cd",
        str(ROOT),
        "exec",
        "--",
        "printenv",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
    ]
    if gated:
        env.update(
            DOTFILES_GATE_SLOTS_DIR=str(tmp_path / "slots"),
            DOTFILES_GATE_LOAD="5",
            DOTFILES_GATE_POLL="0.1",
            DOTFILES_GATE_PSI_CPU="1",
            DOTFILES_GATE_PSI_MEM="1",
            DOTFILES_GATE_MEMPRESSURE="1",
            DOTFILES_GATE_CPU_AVAILABLE="50",
            DOTFILES_GATE_MAX_WAIT="1",
            DOTFILES_GATE_NCPU=ncpus,
            DOTFILES_GATE_LANE_COUNT="3",
            DOTFILES_GATE_DISK_USED="10",
            DOTFILES_GATE_TEST_HOOKS="1",
        )
        command = [*GATE, "--", *command]
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


def fake_mise(path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "print(os.environ.get('DOTFILES_GATE_SHIP_HELD', 'unset'), flush=True)\n"
        "if os.environ.get('NESTED_SHIP') == '1':\n"
        "    env = os.environ.copy()\n"
        "    env.pop('NESTED_SHIP')\n"
        "    fd = int(os.environ['DOTFILES_GATE_HELD'].split(':')[1])\n"
        "    result = subprocess.run([sys.executable, '-I', '-B', os.environ['GATE_SCRIPT'], '--', sys.argv[0], 'run', 'pr:ship'], env=env, capture_output=True, text=True, pass_fds=(fd,))\n"
        "    print('nested=' + result.stdout.strip())\n"
        "    sys.exit(result.returncode)\n"
    )
    path.chmod(0o700)
    return path


def test_ship_release_capability_is_minted_only_for_direct_ship_task(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    mise = fake_mise(tmp_path / "mise")
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}",
        "GATE_SCRIPT": str(PY),
    }
    direct = gate(
        slots, 5, "--", str(mise), "run", "pr:ship", "--title", "review", **env
    )
    assert direct.returncode == 0 and direct.stdout.strip() == "1"
    with_directory = gate(
        slots, 5, "--", str(mise), "-C", str(tmp_path), "run", "pr:ship", **env
    )
    assert with_directory.returncode == 0 and with_directory.stdout.strip() == "1"

    multi = gate(
        slots,
        5,
        "--",
        str(mise),
        "run",
        "pr:ship",
        ":::",
        "run",
        "other-task",
        **env,
    )
    assert multi.returncode == 0 and multi.stdout.strip() == "unset"


def test_nested_ship_task_does_not_inherit_release_capability(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    mise = fake_mise(tmp_path / "mise")
    result = gate(
        slots,
        5,
        "--",
        str(mise),
        "run",
        "pr:ship",
        DOTFILES_GATE_SHIP_HELD="spoofed",
        NESTED_SHIP="1",
        GATE_SCRIPT=str(PY),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["1", "nested=unset"]


def test_spoofed_ship_release_capability_is_stripped(tmp_path: Path) -> None:
    result = gate(
        tmp_path / "slots",
        5,
        "--",
        sys.executable,
        "-c",
        "import os; print(os.environ.get('DOTFILES_GATE_SHIP_HELD', 'unset'))",
        DOTFILES_GATE_SHIP_HELD="spoofed",
    )
    assert result.returncode == 0 and result.stdout.strip() == "unset"


@pytest.mark.parametrize(
    ("held", "expected"),
    [([], "s1"), (["s1"], "s2"), (["s1", "s2"], "s3"), (["s1", "s2", "s3"], None)],
)
def test_lane_admission_is_by_holder_count_even_at_load_130(
    tmp_path: Path, held: list[str], expected: str | None
) -> None:
    """The owner's complaint: a nice'd build keeps the load near 130; that must not starve a gate."""
    slots = tmp_path / "slots"
    fds = [hold_lane(slots, lane) for lane in held]
    try:
        marker = tmp_path / "ran"
        res = gate(
            slots,
            130,
            "--timeout",
            "1",
            "--",
            "sh",
            "-c",
            f"echo $DOTFILES_GATE_HELD > {marker}",
        )
        if expected is None:
            assert res.returncode == 75
            assert not marker.exists()
        else:
            assert res.returncode == 0
            assert marker.read_text().startswith(f"{expected}:")
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.parametrize("free", [True, False])
def test_host_lane_ceiling_with_ten_stubbed_cores(tmp_path: Path, free: bool) -> None:
    """Ten stubbed cores allow five Mac lanes and ten Linux lanes (a budget of ten is twenty threads); the next gate waits."""
    slots = tmp_path / "slots"
    slots.mkdir()
    limit = 5 if sys.platform == "darwin" else 10
    wide = {"DOTFILES_GATE_LANE_COUNT": "12"}
    assert f"; {limit} lanes)" in gate(slots, 5, "--status", **wide).stdout
    held = [f"s{n}" for n in range(1, limit + (0 if free else 1))]
    fds = [hold_lane(slots, lane) for lane in held]
    try:
        res = gate(slots, 5, "--timeout", "0", "--", "true", **wide)
        assert res.returncode == (0 if free else 75)
        assert free or "all lanes busy" in res.stderr
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"DOTFILES_GATE_PSI_CPU": "95"}, "cpu pressure 95.0%"),
        ({"DOTFILES_GATE_PSI_MEM": "30"}, "memory pressure 30.0%"),
        ({"DOTFILES_GATE_MEM_AVAILABLE": "5"}, "available memory 5.0% < 15%"),
        ({"DOTFILES_GATE_MEMPRESSURE": "4"}, "memory pressure level 4"),
        (
            {"DOTFILES_GATE_CPU_AVAILABLE": "2"},
            "CPU idle+nice 2.0%",
        ),
    ],
)
def test_pressure_signals_block_admission_with_a_clear_reason(
    tmp_path: Path, extra: dict[str, str], needle: str
) -> None:
    slots = tmp_path / "slots"
    marker = tmp_path / "ran"
    res = gate(slots, 5, "--timeout", "0", "--", "touch", str(marker), **extra)
    assert res.returncode == 75 and not marker.exists()
    assert needle in res.stderr and "Remediation" in res.stderr
    assert "bg:heavy" in res.stderr
    assert "gate:slot: waiting " not in res.stderr


def test_load_alone_never_blocks_by_default_and_psi_below_limit_admits(
    tmp_path: Path,
) -> None:
    res = gate(tmp_path / "slots", 500, "--", "true", DOTFILES_GATE_PSI_CPU="89.9")
    assert res.returncode == 0, res.stderr


def test_waiter_status_names_signals_and_holders_and_timeout_is_bounded(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    holder = spawn(slots, 5, "--label", "agent-x", "--", "sleep", "60")
    wait_for(
        lambda: busy(slots / "s1.lock") and (slots / "s1.lock").stat().st_size > 0,
        "label",
    )
    fds = [hold_lane(slots, "s2"), hold_lane(slots, "s3")]
    try:
        res = gate(
            slots,
            117,
            "--",
            "true",
            DOTFILES_GATE_MAX_WAIT="1",
            DOTFILES_GATE_STATUS_EVERY="0.2",
        )
        assert res.returncode == 75
        assert "all lanes busy" in res.stderr
        assert "load 117.0 (11.7/core, advisory)" in res.stderr
        assert "s1 held by agent-x" in res.stderr
        assert "s2 held by unknown owner" in res.stderr
        assert res.stderr.count("waiting ") >= 2  # more than one status line
    finally:
        for fd in fds:
            os.close(fd)
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait(timeout=10)


def test_cpu_sample_waits_for_kernel_tick_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = load_module("gate_slot")
    monkeypatch.delenv("DOTFILES_GATE_CPU_AVAILABLE", raising=False)
    monkeypatch.setattr(mod.sys, "platform", "darwin")
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    readings = iter([(100, 0, 100, 0), (100, 0, 100, 0), (101, 0, 103, 0)])
    monkeypatch.setattr(mod, "cpu_ticks", lambda: next(readings))
    assert mod.mac_cpu_available() == 75


def grant_args(
    reason: str = "lead grant: clang build holds the load",
) -> tuple[str, ...]:
    return (
        "--grant",
        reason,
        "--label",
        "test-plan",
        "--max-uses",
        "1",
        "--ttl",
        "900",
    )


def test_grant_keeps_lane_and_memory_limits_and_preserves_its_audit_log(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    args = ("--timeout", "0", "--", "true")
    pressure = {"DOTFILES_GATE_PSI_CPU": "99"}
    assert gate(slots, 5, *args, **pressure).returncode == 75
    res = gate(slots, 5, *grant_args())
    assert res.returncode == 0 and "15m" in res.stdout
    ledger = slots / "bypass-grants.jsonl"
    rec = json.loads(ledger.read_text())
    assert 895 < rec["expires_epoch"] - time.time() <= 900
    assert gate(slots, 5, "--label", "other", *args, **pressure).returncode == 75
    res = gate(slots, 5, *args, **pressure)
    assert res.returncode == 0 and "s1" in res.stderr
    use = json.loads(ledger.read_text().splitlines()[-1])
    assert use["reason"] == rec["reason"] and use["grant_expires"] == rec["expires_at"]
    assert (use["label"], use["lane"], use["cmd"]) == ("test-plan", "s1", "true")
    assert use["consumed_at"] and use["pid"] > 0
    assert "BYPASS GRANT" not in gate(slots, 5, "--status").stdout
    assert gate(slots, 5, *args, **pressure).returncode == 75
    assert gate(slots, 5, *grant_args()).returncode == 0
    for mem in ({"DOTFILES_GATE_PSI_MEM": "30"}, {"DOTFILES_GATE_MEMPRESSURE": "4"}):
        assert gate(slots, 5, *args, **pressure, **mem).returncode == 75
    fds = [hold_lane(slots, lane) for lane in ("s1", "s2", "s3")]
    try:
        assert gate(slots, 5, *args, **pressure).returncode == 75
    finally:
        for fd in fds:
            os.close(fd)
    assert gate(slots, 5, "--revoke").returncode == 0
    assert len(ledger.read_text().splitlines()) == 4
    assert gate(slots, 5, *args, **pressure).returncode == 75
    rec["expires_epoch"] = time.time() - 1
    ledger.write_text(json.dumps(rec) + "\n")
    assert gate(slots, 5, *args, **pressure).returncode == 75


def test_only_one_concurrent_waiter_can_consume_a_grant(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    contenders = [
        spawn(slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_PSI_CPU="99")
        for _ in range(3)
    ]
    for process in contenders:
        process.communicate(timeout=10)
    assert sorted(process.returncode for process in contenders) == [0, 75, 75]
    records = (slots / "bypass-grants.jsonl").read_text().splitlines()
    assert len(records) == 2 and "consumed_at" in json.loads(records[-1])


@pytest.mark.parametrize(
    ("cores", "siblings", "workers"),
    [
        ("1", 0, 1),
        ("2", 1, 2 if sys.platform == "linux" else 1),
        ("10", 0, 6),
        ("10", 1, 4),
        ("10", 2, 2),
        ("10", 3, 2),
        ("10", 4, 2),
        ("12", 5, 2),
        ("12", 6, 2 if sys.platform == "linux" else 1),
        ("12", 11, 2 if sys.platform == "linux" else 1),
    ],
)
def test_new_suite_sized_by_busy_siblings(
    tmp_path: Path, cores: str, siblings: int, workers: int
) -> None:
    """Only Linux floors the per-lane share at two when the host budget permits."""
    slots = tmp_path / "slots"
    slots.mkdir()
    held = [hold_lane(slots, f"s{n}") for n in range(2, 2 + siblings)]
    try:
        result = gate(
            slots,
            5,
            "--",
            "printenv",
            "PYTEST_XDIST_AUTO_NUM_WORKERS",
            DOTFILES_GATE_NCPU=cores,
            DOTFILES_GATE_LANE_COUNT="1",
            PYTEST_XDIST_AUTO_NUM_WORKERS="6",
        )
        assert result.returncode == 0 and result.stdout.strip() == str(workers)
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux CPU PSI and twelve lanes")
@pytest.mark.parametrize(("cap", "expected"), [("6", "2"), ("1", "1")])
def test_linux_queue_advances_at_observed_cpu_pressure(
    tmp_path: Path, cap: str, expected: str
) -> None:
    """A waiter can start as soon as a lane frees at the pressure seen on pc (#1588)."""
    slots = tmp_path / "slots"
    held = [hold_lane(slots, f"s{n}") for n in range(1, 13)]
    try:
        with spawn(
            slots,
            95,
            "--timeout",
            "30",
            "--",
            "printenv",
            "PYTEST_XDIST_AUTO_NUM_WORKERS",
            DOTFILES_GATE_NCPU="12",
            DOTFILES_GATE_LANE_COUNT="12",
            DOTFILES_GATE_PSI_CPU="60.69",
            PYTEST_XDIST_AUTO_NUM_WORKERS=cap,
        ) as waiter:
            assert waiter.stderr is not None
            assert "all lanes busy" in waiter.stderr.readline()
            os.close(held.pop())
            stdout, stderr = waiter.communicate(timeout=60)
            assert waiter.returncode == 0, stderr
            assert stdout.strip() == expected
    finally:
        for fd in held:
            os.close(fd)


def test_grant_needs_a_real_reason(tmp_path: Path) -> None:
    res = gate(tmp_path / "slots", 5, "--grant", "too short")
    assert res.returncode == 65
    assert not (tmp_path / "slots" / "bypass-grants.jsonl").exists()


def test_explicit_empty_grant_conflicts_with_status_and_command(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    status = gate(slots, 5, "--status", "--grant", "")
    assert status.returncode == 64
    assert "--status cannot be combined" in status.stderr

    marker = tmp_path / "command-ran"
    command = (
        sys.executable,
        "-I",
        "-c",
        "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()",
        str(marker),
    )
    result = gate(slots, 5, "--grant", "", "--", *command)
    assert result.returncode == 64
    assert not marker.exists()
    assert not (slots / "bypass-grants.jsonl").exists()


def test_blocked_grant_audit_append_times_out_and_releases_lane(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    audit_path = slots / "bypass-grants.jsonl"
    with audit_path.open("a+b") as audit:
        fcntl.flock(audit.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        proc = spawn(
            slots,
            99,
            "--timeout",
            "1.5",
            "--",
            "true",
            DOTFILES_GATE_PSI_CPU="99",
        )
        wait_for(lambda: busy(slots / "s1.lock"), "grant-audited lane")
        stdout, stderr = proc.communicate(timeout=4)

    assert proc.returncode == 75, (stdout, stderr)
    assert "timed out waiting to append bypass-grants.jsonl" in stderr
    assert not busy(slots / "s1.lock")


class _Clock:
    """The gate module's `time`, with a settable wall clock and a hook that fires on every sleep."""

    def __init__(self, on_sleep) -> None:
        self.offset = 0.0
        self.on_sleep = on_sleep

    def time(self) -> float:
        return time.time() + self.offset

    def sleep(self, seconds: float) -> None:
        self.on_sleep()
        time.sleep(seconds)

    def __getattr__(self, name: str):
        return getattr(time, name)


def test_grant_expiry_while_audit_append_waits_prevents_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expire the grant by moving a fake wall clock, once the writer is provably blocked on the ledger lock.

    The old form raced real time twice: a 2 s grant could expire before a slow child was admitted, and the ledger
    could be rewritten in the few milliseconds between the child taking a lane and re-checking admission."""
    mod = load_module("gate_slot")
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    for key, value in env_for(slots, 5).items():
        if key.startswith("DOTFILES_GATE"):
            monkeypatch.setenv(key, value)
    ledger = slots / "bypass-grants.jsonl"
    granted = mod.active_grant(slots)
    assert granted is not None
    before = ledger.read_bytes()
    blocked = threading.Event()
    clock = _Clock(blocked.set)
    monkeypatch.setattr(mod, "time", clock)
    outcome: list[BaseException] = []

    def append() -> None:
        try:
            mod.append_line(
                ledger,
                {"label": "test-plan"},
                deadline=time.monotonic() + 30,
                expected_grant=granted,
            )
        except BaseException as exc:  # SystemExit from die()
            outcome.append(exc)

    with ledger.open("a+b") as audit:
        fcntl.flock(audit.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        writer = threading.Thread(target=append)
        writer.start()
        assert blocked.wait(15), "the writer never reached the ledger lock wait"
        clock.offset = granted["expires_epoch"] - time.time() + 1.0
        fcntl.flock(audit.fileno(), fcntl.LOCK_UN)
    writer.join(15)
    assert not writer.is_alive()
    assert len(outcome) == 1 and isinstance(outcome[0], SystemExit)
    assert outcome[0].code == 75
    assert "grant expired or changed" in capsys.readouterr().err
    assert ledger.read_bytes() == before  # nothing was audited as consumed


def test_grant_replaced_while_audit_append_waits_prevents_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lane holder whose grant is replaced while it waits on the audit lock never runs its command.

    The replacement is itself a valid grant, so only the re-check under the ledger lock can refuse it. It is written
    from the gate's own wait on that lock, once acquire() has returned: a held lane alone is too early, because
    acquire() reads the grant once more after taking it (#1419)."""
    mod = load_module("gate_slot")
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    for key, value in env_for(slots, 99, DOTFILES_GATE_PSI_CPU="99").items():
        monkeypatch.setenv(key, value)
    ledger = slots / "bypass-grants.jsonl"
    record = json.loads(ledger.read_text().splitlines()[-1])
    record["reason"] = "lead grant: a different but valid reason"
    lane_held: list[bool] = []
    with ledger.open("a+b") as audit:
        fcntl.flock(audit.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def replace_grant() -> None:
            lane_held.append(busy(slots / "s1.lock"))
            audit.write(json.dumps(record).encode() + b"\n")
            audit.flush()
            fcntl.flock(audit.fileno(), fcntl.LOCK_UN)

        acquire = mod.acquire

        def acquire_then_arm(*args, **kwargs):
            result = acquire(*args, **kwargs)
            monkeypatch.setattr(mod, "time", _Clock(replace_grant))
            return result

        monkeypatch.setattr(mod, "acquire", acquire_then_arm)
        monkeypatch.setattr(
            mod, "exec_gate", lambda *a, **kw: pytest.fail("command executed")
        )
        with pytest.raises(SystemExit) as exc:
            mod.main(["--timeout", "20", "--", "true"])

    assert exc.value.code == 75
    assert "grant expired or changed" in capsys.readouterr().err
    assert lane_held == [True]
    assert not busy(slots / "s1.lock")


def test_damaged_latest_record_cancels_older_grant(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    with (slots / "bypass-grants.jsonl").open("a") as ledger:
        ledger.write('{"revoked_at":')
    result = gate(slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_PSI_CPU="99")
    assert result.returncode == 75
    assert (slots / "bypass-grants.jsonl").read_bytes().endswith(b'{"revoked_at":')


def test_new_grant_delimits_a_damaged_trailing_record(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    ledger = slots / "bypass-grants.jsonl"
    with ledger.open("ab") as output:
        output.write(b'{"revoked_at":')

    result = gate(slots, 5, *grant_args("lead grant: recover torn ledger entry safely"))

    assert result.returncode == 0, result.stderr
    records = ledger.read_bytes().splitlines()
    assert len(records) == 3
    assert records[1] == b'{"revoked_at":#'
    assert (
        json.loads(records[2])["reason"]
        == "lead grant: recover torn ledger entry safely"
    )
    admitted = gate(
        slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_PSI_CPU="99"
    )
    assert admitted.returncode == 0 and "grant" in admitted.stderr


def test_repairing_unterminated_grant_never_reauthorizes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    ledger = slots / "bypass-grants.jsonl"
    ledger.write_bytes(ledger.read_bytes()[:-1])
    mod = load_module("gate_slot")
    real_write = os.write

    def interrupt_after_repair(fd: int, data: bytes | memoryview) -> int:
        if data in (b"#", b"\n"):
            return real_write(fd, data)
        raise OSError("simulated stop before successor grant")

    monkeypatch.setattr(mod.os, "write", interrupt_after_repair)
    with pytest.raises(SystemExit) as exc:
        mod.append_line(ledger, {"reason": "successor grant"})
    assert exc.value.code == 70
    assert ledger.read_bytes().endswith(b"#\n")
    assert mod.active_grant(slots) is None


def test_grant_expiry_is_timezone_independent(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    granted = gate(slots, 5, *grant_args(), TZ="UTC")
    assert granted.returncode == 0
    admitted = gate(
        slots,
        5,
        "--timeout",
        "0",
        "--",
        "true",
        DOTFILES_GATE_PSI_CPU="99",
        TZ="America/Chicago",
    )
    assert admitted.returncode == 0 and "grant" in admitted.stderr


def test_waiter_runs_after_holder_exits(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    holder = spawn(slots, 45, "--", "sleep", "1")
    wait_for(lambda: busy(slots / "s1.lock"), "holder lane")
    res = gate(slots, 45, "--timeout", "30", "--", "true")
    assert res.returncode == 0
    holder.wait(timeout=10)


def test_concurrent_gates_never_overlap_on_one_lane(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    log = tmp_path / "log"
    body = f"echo start >> {log}; sleep 0.3; echo end >> {log}"
    procs = [spawn(slots, 45, "--", "sh", "-c", body) for _ in range(4)]
    for proc in procs:
        assert proc.wait(timeout=60) == 0
    assert log.read_text().split() == ["start", "end"] * 4


def test_sigkill_of_holder_frees_lane_immediately(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    holder = spawn(slots, 45, "--", "sleep", "60")
    wait_for(lambda: busy(slots / "s1.lock"), "holder lane")
    os.killpg(holder.pid, signal.SIGKILL)
    holder.wait(timeout=10)
    assert gate(slots, 45, "--timeout", "5", "--", "true").returncode == 0


def test_lane_stays_busy_while_a_child_of_the_killed_gate_lives(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    pidfile = tmp_path / "child.pid"
    holder = spawn(slots, 45, "--", "sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait")
    wait_for(
        lambda: pidfile.exists() and pidfile.read_text().strip() != "", "child pid"
    )
    child = int(pidfile.read_text())
    try:
        holder.kill()
        holder.wait(timeout=10)
        assert gate(slots, 45, "--timeout", "1", "--", "true").returncode == 75
        os.kill(child, signal.SIGKILL)
        assert gate(slots, 45, "--timeout", "10", "--", "true").returncode == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child, signal.SIGKILL)


def test_status_free_and_creates_nothing(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    res = gate(slots, 5, "--status")
    assert res.returncode == 0
    assert [line.split(":")[1].strip() for line in res.stdout.splitlines()[1:]] == [
        "free"
    ] * 3
    assert list(slots.iterdir()) == []


def test_status_reports_label_unlabelled_and_ignores_stale_label(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    holder = spawn(slots, 45, "--label", "agent-x", "--", "sleep", "60")
    wait_for(
        lambda: busy(slots / "s1.lock") and (slots / "s1.lock").stat().st_size > 0,
        "label",
    )
    fd = hold_lane(slots, "s2")  # busy, but no label
    (slots / "s3.lock").write_text("pid=1 who=stale-ghost\n")  # label on a free lane
    try:
        out = gate(slots, 5, "--status").stdout
        assert "agent-x" in out.split("s1")[1].split("s2")[0]
        assert "held, owner unknown" in out.split("s2")[1].split("s3")[0]
        s3 = out.split("s3")[1]
        assert "free" in s3 and "stale-ghost" not in out
    finally:
        os.close(fd)
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait(timeout=10)


def test_nested_call_with_open_lane_fd_is_admitted_without_a_second_lane(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    res = gate(
        slots,
        45,
        "--timeout",
        "3",
        "--",
        *GATE,
        "--timeout",
        "3",
        "--",
        "sh",
        "-c",
        f"ls {slots}",
    )
    assert res.returncode == 0
    assert res.stdout.split() == ["s1.lock"]


def test_marker_alone_never_admits(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    fd = hold_lane(slots, "s1")
    try:
        res = gate(slots, 45, "--timeout", "1", "--", "true", DOTFILES_GATE_HELD="s1:9")
        assert res.returncode == 75
        assert "stale DOTFILES_GATE_HELD" in res.stderr
    finally:
        os.close(fd)


def test_marker_with_fd_on_wrong_inode_is_rejected(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    other = tmp_path / "unrelated"
    other.write_text("x")
    holder_fd = hold_lane(slots, "s1")
    fd = os.open(other, os.O_RDONLY)
    try:
        res = subprocess.run(
            [*GATE, "--timeout", "1", "--", "true"],
            env=env_for(slots, 45, DOTFILES_GATE_HELD=f"s1:{fd}"),
            pass_fds=(fd,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 75
    finally:
        os.close(fd)
        os.close(holder_fd)


def test_marker_with_fd_on_lane_inode_but_lock_held_elsewhere_is_rejected(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    holder_fd = hold_lane(slots, "s1")
    mine = os.open(
        slots / "s1.lock", os.O_RDWR
    )  # same inode, but a different open file description
    try:
        res = subprocess.run(
            [*GATE, "--timeout", "1", "--", "true"],
            env=env_for(slots, 45, DOTFILES_GATE_HELD=f"s1:{mine}"),
            pass_fds=(mine,),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 75
    finally:
        os.close(mine)
        os.close(holder_fd)


def test_timeout_does_not_run_the_command(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    fd = hold_lane(slots, "s1")
    try:
        marker = tmp_path / "ran"
        start = time.monotonic()
        res = gate(slots, 45, "--timeout", "1", "--", "sh", "-c", f"touch {marker}")
        assert res.returncode == 75 and not marker.exists()
        assert time.monotonic() - start < 8
    finally:
        os.close(fd)


@pytest.mark.parametrize("stub", ["garbage", "nan", "inf", "-1"])
def test_unavailable_advisory_load_never_blocks_a_lane(
    tmp_path: Path, stub: str
) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, stub, "--", "true").returncode == 0
    assert "load unavailable" in gate(slots, stub, "--status").stdout


def test_inaccessible_lock_dir_fails_closed(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    res = gate(blocker / "slots", 5, "--", "true")
    assert res.returncode == 70


def test_fresh_home_creates_private_default_dir(tmp_path: Path) -> None:
    env = {
        k: v for k, v in env_for(tmp_path, 5).items() if k != "DOTFILES_GATE_SLOTS_DIR"
    }
    env["HOME"] = str(tmp_path)
    res = subprocess.run(
        [*GATE, "--", "true"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    slots = tmp_path / "dev/tmp/gate-slots"
    assert slots.stat().st_mode & 0o777 == 0o700
    assert (slots / "s1.lock").is_file()


def test_flock_error_other_than_busy_fails_closed(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    (
        slots / "s1.lock"
    ).mkdir()  # a directory where the lane file belongs: open(O_RDWR) fails
    res = gate(slots, 5, "--timeout", "1", "--", "true")
    assert res.returncode == 70


def test_command_not_found_exits_127_before_taking_a_lane(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    res = gate(slots, 5, "--", "no-such-command-gate-slot")
    assert res.returncode == 127
    assert not (slots / "s1.lock").exists()


def test_label_is_one_clean_line(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    res = gate(slots, 5, "--label", "a\nb\x1b[31m", "--", "cat", str(slots / "s1.lock"))
    assert res.returncode == 0
    assert len(res.stdout.strip().splitlines()) == 1 and "\x1b" not in res.stdout


def test_load_rechecked_after_acquire_and_ineligible_lane_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("gate_slot")
    reasons = iter(
        [None, "tripped"]
    )  # open for the first attempt, tripped at the recheck, then stays tripped
    monkeypatch.setattr(
        mod, "blocked_reason", lambda sig=None: next(reasons, "tripped")
    )
    monkeypatch.setattr(
        mod,
        "signals",
        lambda: {"load": 1.0, "psi_cpu": None, "psi_mem": None, "mem_level": None},
    )
    base = tmp_path / "slots"
    base.mkdir()
    with pytest.raises(SystemExit) as exc:
        mod.acquire(base, time.monotonic() + 0.3, 0.05)
    assert exc.value.code == 75
    assert not busy(
        base / "s1.lock"
    )  # the ineligible lane was given back, never held while waiting


def test_positive_timeout_includes_pressure_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = load_module("gate_slot")
    monkeypatch.setattr(
        mod,
        "signals",
        lambda: (
            time.sleep(0.15)
            or {
                "load": 1.0,
                "psi_cpu": None,
                "psi_mem": None,
                "mem_level": None,
                "cpu_available": 50.0,
            }
        ),
    )
    monkeypatch.setattr(mod, "blocked_reason", lambda sig, **kwargs: None)
    base = tmp_path / "slots"
    base.mkdir()
    with pytest.raises(SystemExit) as exc:
        mod.acquire(base, time.monotonic() + 0.1, 0.05)
    assert exc.value.code == 75
    assert "Remediation:" in capsys.readouterr().err
    assert not busy(base / "s1.lock")


def test_zero_timeout_still_allows_one_admission_sample(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("gate_slot")
    monkeypatch.setattr(
        mod,
        "signals",
        lambda: {
            "load": 1.0,
            "psi_cpu": None,
            "psi_mem": None,
            "mem_level": None,
            "cpu_available": 50.0,
        },
    )
    monkeypatch.setattr(mod, "blocked_reason", lambda sig, **kwargs: None)
    base = tmp_path / "slots"
    base.mkdir()
    (lane, fd), _, _ = mod.acquire(
        base, time.monotonic(), 0.05, allow_zero_timeout_attempt=True
    )
    assert lane == "s1"
    os.close(fd)


def test_wrapper_maps_usage_variables(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    out = tmp_path / "out"
    cmd = shlex.join(
        ["sh", "-c", f'printf \'%s|%s\' "$1" "$2" > {out}', "x", "a b", "it's"]
    )
    env = env_for(slots, 5, usage_cmd=cmd, usage_label="wrapped", usage_timeout="5")
    res = subprocess.run(
        ["bash", str(WRAPPER)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert out.read_text() == "a b|it's"
    status = subprocess.run(
        ["bash", str(WRAPPER)],
        env=env_for(slots, 5, usage_status="true"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert status.returncode == 0 and "slots dir:" in status.stdout


def test_wrapper_preserves_an_explicit_empty_grant(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    marker = tmp_path / "command-ran"
    usage_cmd = shlex.join(
        [
            sys.executable,
            "-I",
            "-c",
            "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()",
            str(marker),
        ]
    )
    result = subprocess.run(
        ["bash", str(WRAPPER)],
        env=env_for(slots, 5, usage_grant="", usage_cmd=usage_cmd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 64
    assert not marker.exists()
    assert not (slots / "bypass-grants.jsonl").exists()


@pytest.mark.skipif(shutil.which("mise") is None, reason="mise is not installed")
def test_mise_does_not_erase_an_explicit_empty_grant(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    marker = tmp_path / "command-ran"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("usage_", "DOTFILES_GATE", "PLAN_ID"))
    }
    env.update(
        DOTFILES_GATE_SLOTS_DIR=str(slots),
        DOTFILES_GATE_LOAD="5",
        DOTFILES_GATE_POLL="0.1",
        DOTFILES_GATE_PSI_CPU="1",
        DOTFILES_GATE_PSI_MEM="1",
        DOTFILES_GATE_MEMPRESSURE="1",
        DOTFILES_GATE_CPU_AVAILABLE="50",
        DOTFILES_GATE_MAX_WAIT="1",
        DOTFILES_GATE_NCPU="12",
        DOTFILES_GATE_DISK_USED="10",
        DOTFILES_GATE_TEST_HOOKS="1",
        MISE_AUTO_INSTALL="0",
        MISE_NOT_FOUND_AUTO_INSTALL="0",
    )

    def run_task(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                shutil.which("mise") or "mise",
                "--cd",
                str(ROOT),
                "run",
                "gate:slot",
                *args,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    result = run_task("--grant", "", "--", "touch", str(marker))
    assert result.returncode != 0, result.stdout
    assert not marker.exists()
    assert not (slots / "bypass-grants.jsonl").exists()

    ordinary = run_task("--", "touch", str(marker))
    assert ordinary.returncode == 0, ordinary.stderr
    assert marker.exists()


def test_sigterm_reaches_the_gate_and_lane_frees_only_after_the_family_drains(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    ready = tmp_path / "ready"
    family = (
        "import os, signal, subprocess, sys, time\n"
        "kids = [subprocess.Popen(['sleep', '60']) for _ in range(2)]\n"
        "def drain(*_):\n"
        "    for k in kids: k.terminate()\n"
        "    for k in kids: k.wait()\n"
        "    time.sleep(0.5)\n"
        "    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, drain)\n"
        f"with open({str(ready)!r}, 'w') as f:\n"
        "    f.write('1')\n"
        "time.sleep(60)\n"
    )
    holder = spawn(slots, 45, "--", sys.executable, "-c", family)
    wait_for(ready.exists, "family start")
    lane = slots / "s1.lock"
    holder.send_signal(
        signal.SIGTERM
    )  # to the gate process itself: nothing sits between it and the launcher
    time.sleep(0.2)
    assert busy(lane), "lane freed before the gate family finished draining"
    assert holder.wait(timeout=15) == 143
    assert not busy(lane)


def test_kill_probe_is_green_on_the_flock_facade() -> None:
    res = subprocess.run(
        [sys.executable, "-I", "-B", str(PROBE)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_kill_probe_is_red_on_the_old_mkdir_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The mkdir fixture counts one-second polls itself. Skip just those sleeps,
    # keeping the probe's long-lived child real for both SIGKILL scenarios.
    real_sleep = shutil.which("sleep")
    assert real_sleep is not None
    sleep = tmp_path / "sleep"
    sleep.write_text(
        f'#!/bin/sh\n[ "$1" = 1 ] || exec {shlex.quote(real_sleep)} "$@"\n'
    )
    sleep.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    res = subprocess.run(
        [sys.executable, "-I", "-B", str(PROBE), "--impl", str(MKDIR_FIXTURE)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert res.returncode == 1, (
        "the probe must still fail on the mkdir design it replaced"
    )
    failures = res.stderr.splitlines()
    assert len(failures) == 2, res.stderr
    assert "exited 75, not 0 (stale lane)" in failures[0]
    assert "exited 75, not 0 (lane never freed)" in failures[1]


def test_status_does_not_create_an_explicit_missing_dir(tmp_path: Path) -> None:
    slots = tmp_path / "never"
    res = gate(slots, 5, "--status")
    assert res.returncode == 70
    assert not slots.exists()


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(("--grant", "lead authorized this bypass"), id="grant"),
        pytest.param(("--revoke",), id="revoke"),
    ],
)
def test_status_rejects_mutating_modes_before_dispatch(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    result = gate(slots, 5, "--status", *args)
    assert result.returncode == 64
    assert "--status cannot be combined" in result.stderr
    assert not (slots / "bypass-grants.jsonl").exists()


@pytest.mark.parametrize(
    ("args", "extra"),
    [
        (("--timeout", "-1", "--", "true"), {}),
        (("--timeout", "nan", "--", "true"), {}),
        (("--cmd-string", "'unterminated"), {}),
        (("--", "true"), {"DOTFILES_GATE_POLL": "garbage"}),
        (("--", "true"), {"DOTFILES_GATE_POLL": "0"}),
        (("--", "true"), {"DOTFILES_GATE_POLL": "-3"}),
    ],
)
def test_bad_arguments_exit_64(
    tmp_path: Path, args: tuple[str, ...], extra: dict[str, str]
) -> None:
    res = gate(tmp_path / "slots", 5, *args, **extra)
    assert res.returncode == 64, res.stderr


def test_status_says_when_holder_pids_are_unavailable(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    fd = hold_lane(slots, "s1")
    try:
        res = gate(slots, 5, "--status", PATH="/nonexistent")
        assert res.returncode == 0, res.stderr
        assert "holder pids unavailable" in res.stdout
    finally:
        os.close(fd)


@pytest.mark.skipif(shutil.which("mise") is None, reason="mise not installed")
def test_mise_double_dash_passes_flags_and_quoted_args_end_to_end(
    tmp_path: Path,
) -> None:
    out = tmp_path / "out"
    script = f'printf \'%s|%s\' "$1" "$2" > {out}; exit 3'
    res = subprocess.run(
        [
            "mise",
            "run",
            "gate:slot",
            "--timeout",
            "5",
            "--label",
            "e2e",
            "--",
            "sh",
            "-c",
            script,
            "x",
            "a b",
            "it's",
        ],
        env=env_for(tmp_path / "slots", 5, MISE_YES="1"),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert out.read_text() == "a b|it's", res.stderr
    assert res.returncode == 3, res.stderr


def test_gate_runs_with_default_sigpipe_not_ignored(tmp_path: Path) -> None:
    res = gate(tmp_path / "slots", 5, "--", "sh", "-c", "yes | head -1 >/dev/null")
    assert res.returncode == 0, res.stderr
    assert "Broken pipe" not in res.stderr, res.stderr


@pytest.mark.parametrize(
    "record",
    [
        '{"expires_epoch": 9e12}',
        '{"expires_epoch": Infinity, "expires_at": "x", "reason": "a long enough reason here"}',
        '{"expires_epoch": 9e12, "expires_at": "x", "reason": "a long enough reason here"}',
        '{"expires_epoch": %s, "expires_at": "x", "reason": 5}',
    ],
)
def test_malformed_or_overlong_grant_records_never_bypass(
    tmp_path: Path, record: str
) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    (slots / "bypass-grants.jsonl").write_text(
        record.replace("%s", str(time.time() + 600)) + "\n"
    )
    assert (
        gate(
            slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_CPU_AVAILABLE="0"
        ).returncode
        == 75
    )
    assert gate(slots, 5, "--status").returncode == 0


def test_grant_and_revoke_take_no_command_and_exclude_each_other(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args(), "--", "true").returncode == 64
    assert gate(slots, 5, *grant_args(), "--revoke").returncode == 64
    assert gate(slots, 5, "--revoke", "--", "true").returncode == 64


def test_granted_gate_advertises_its_lane_and_maps_exec_failure(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    gate(slots, 5, *grant_args())
    marker = tmp_path / "held"
    res = gate(
        slots,
        5,
        "--",
        "sh",
        "-c",
        f'echo "[${{DOTFILES_GATE_HELD-unset}}]" > {marker}',
        DOTFILES_GATE_HELD="s1:9",
    )
    assert res.returncode == 0 and marker.read_text().startswith("[s1:")
    not_exec = tmp_path / "noexec"
    not_exec.write_text("#!/missing-interpreter-for-gate-test\n")
    not_exec.chmod(0o755)
    res = gate(slots, 5, "--", str(not_exec), DOTFILES_GATE_CPU_AVAILABLE="0")
    assert res.returncode == 127 and "cannot exec" in res.stderr


def test_string_epoch_record_is_skipped_without_crashing_a_later_valid_grant(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    slots.mkdir()
    (slots / "bypass-grants.jsonl").write_text(
        '{"expires_epoch":"12345","reason":"bad type"}\n'
    )
    assert gate(slots, 5, *grant_args()).returncode == 0
    res = gate(
        slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_CPU_AVAILABLE="0"
    )
    assert res.returncode == 0 and "grant" in res.stderr
    assert gate(slots, 5, "--status").returncode == 0


def test_released_but_open_lane_descriptor_never_skips_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("gate_slot")
    slots = tmp_path / "slots"
    fd = hold_lane(slots, "s1")
    monkeypatch.setenv(mod.HELD_ENV, f"s1:{fd}")
    try:
        assert mod.nested_fd(slots) == ("s1", fd)
        fcntl.flock(fd, fcntl.LOCK_UN)  # released, as after the shipping push
        assert mod.nested_fd(slots) is None
        assert not busy(slots / "s1.lock")  # validation must not re-take the lane
    finally:
        os.close(fd)


@pytest.mark.parametrize("failure", ["pressure", "audit-write", "partial-audit-write"])
def test_refused_grant_remains_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    slots = tmp_path / "slots"
    assert gate(slots, 5, *grant_args()).returncode == 0
    ledger = slots / "bypass-grants.jsonl"
    original = ledger.read_bytes()
    mod = load_module("gate_slot")
    for key, value in env_for(slots, 5, DOTFILES_GATE_PSI_CPU="99").items():
        monkeypatch.setenv(key, value)
    if failure == "pressure":
        acquire = mod.acquire

        def acquire_then_pressure(*args, **kwargs):
            result = acquire(*args, **kwargs)
            monkeypatch.setenv("DOTFILES_GATE_MEMPRESSURE", "4")
            return result

        monkeypatch.setattr(mod, "acquire", acquire_then_pressure)
    else:
        write = os.write

        def partial_write(fd, data):
            if b"cmd" in bytes(data):
                if failure == "audit-write":
                    raise OSError("audit storage full")
                return write(fd, data[:8])
            return write(fd, data)

        monkeypatch.setattr(mod.os, "write", partial_write)
    monkeypatch.setattr(
        mod, "exec_gate", lambda *a, **kw: pytest.fail("command executed")
    )
    with pytest.raises(SystemExit) as exc:
        mod.main(["--timeout", "5", "--", "true"])
    assert exc.value.code == (75 if failure == "pressure" else 70)
    assert not busy(slots / "s1.lock")
    assert ledger.read_bytes() == original
    assert (
        gate(
            slots, 5, "--timeout", "0", "--", "true", DOTFILES_GATE_PSI_CPU="99"
        ).returncode
        == 0
    )


@pytest.mark.parametrize(
    ("platform", "cores", "lanes"),
    [
        ("linux", 12, 12),
        ("linux", 20, 12),
        ("linux", 2, 2),
        ("linux", 1, 1),
        ("darwin", 12, 5),
        ("darwin", 4, 2),
    ],
)
def test_lane_limit_is_one_lane_per_two_cores(
    monkeypatch: pytest.MonkeyPatch, platform: str, cores: int, lanes: int
) -> None:
    """Linux budget = nproc // 2, so the 24-thread host gets twelve lanes; macOS caps at five physical-core pairs."""
    mod = load_module("gate_slot")
    monkeypatch.setattr(mod.sys, "platform", platform)
    monkeypatch.setattr(mod, "cpu_budget", lambda: cores)
    monkeypatch.setattr(mod, "mac_physical_cores", lambda: cores)
    assert mod.lane_limit() == lanes


def test_release_held_frees_only_a_valid_inherited_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("gate_slot")
    slots = tmp_path / "slots"
    slots.mkdir()
    monkeypatch.setenv("DOTFILES_GATE_SLOTS_DIR", str(slots))
    monkeypatch.delenv("DOTFILES_GATE_HELD", raising=False)
    assert mod.release_held() is None
    fd = hold_lane(slots, "s12")
    try:
        monkeypatch.setenv("DOTFILES_GATE_HELD", f"s12:{fd}")
        assert busy(slots / "s12.lock")
        assert mod.release_held() == "s12"
        assert not busy(slots / "s12.lock")
        assert mod.release_held() is None  # already released: never re-taken
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    ("levels", "expected"),
    [
        ({}, 40.0),  # no cgroup files: host meminfo
        ({"": ("max", "1", None)}, 40.0),  # unlimited cgroup
        (
            {"": (str(8 << 30), str(6 << 30), None)},
            25.0,
        ),  # 8 GiB guest, 6 GiB used: tighter than the host
        # 8 GiB guest at 7.5 GiB charged, 2.5 GiB of it inactive page cache: 5 GiB used, 37.5% left.
        ({"": (str(8 << 30), str(15 << 29), str(5 << 29))}, 37.5),
        (
            {"": (str(64 << 30), str(1 << 30), None)},
            40.0,
        ),  # a roomy limit never raises the host share
        # Only an ancestor of this process's cgroup is limited: 2 GiB with 1.9 GiB used.
        ({"a": (str(20 << 30), str(19 << 30), None)}, 5.0),
    ],
)
def test_linux_available_memory_is_the_tightest_of_host_and_cgroups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    levels: dict[str, tuple[str, str, str | None]],
    expected: float,
) -> None:
    mod = load_module("gate_slot")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        f"MemTotal:       {16 << 20} kB\nMemFree: 1 kB\nMemAvailable:   {(16 << 20) * 2 // 5} kB\n"
    )
    mount = tmp_path / "cgroup"
    (mount / "a" / "b").mkdir(parents=True)
    for rel, (limit, current, inactive) in levels.items():
        level = mount / rel
        (level / "memory.max").write_text(limit + "\n")
        (level / "memory.current").write_text(current + "\n")
        if inactive is not None:
            (level / "memory.stat").write_text(
                f"anon 1\ninactive_file {inactive}\nactive_file 1\n"
            )
    own = tmp_path / "self-cgroup"
    own.write_text("0::/a/b\n")
    monkeypatch.delenv("DOTFILES_GATE_MEM_AVAILABLE", raising=False)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setenv("DOTFILES_GATE_PROC_MEMINFO", str(meminfo))
    monkeypatch.setenv("DOTFILES_GATE_CGROUP", str(mount))
    monkeypatch.setenv("DOTFILES_GATE_PROC_SELF_CGROUP", str(own))
    assert mod.mem_available_percent() == pytest.approx(expected)


def test_scarce_host_memory_holds_even_with_a_roomy_cgroup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """4 GiB free on a 64 GiB host is 6.25%, not 50% of an idle 8 GiB cgroup."""
    mod = load_module("gate_slot")
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(f"MemTotal: {64 << 20} kB\nMemAvailable: {4 << 20} kB\n")
    mount = tmp_path / "cgroup"
    mount.mkdir()
    (mount / "memory.max").write_text(str(8 << 30))
    (mount / "memory.current").write_text("0")
    own = tmp_path / "self-cgroup"
    own.write_text("0::/\n")
    monkeypatch.delenv("DOTFILES_GATE_MEM_AVAILABLE", raising=False)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setenv("DOTFILES_GATE_PROC_MEMINFO", str(meminfo))
    monkeypatch.setenv("DOTFILES_GATE_CGROUP", str(mount))
    monkeypatch.setenv("DOTFILES_GATE_PROC_SELF_CGROUP", str(own))
    assert mod.mem_available_percent() == pytest.approx(6.25)


def test_unreadable_meminfo_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = load_module("gate_slot")
    (tmp_path / "meminfo").write_text("MemTotal: 1 kB\n")
    monkeypatch.delenv("DOTFILES_GATE_MEM_AVAILABLE", raising=False)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setenv("DOTFILES_GATE_PROC_MEMINFO", str(tmp_path / "meminfo"))
    with pytest.raises(SystemExit) as exc:
        mod.mem_available_percent()
    assert exc.value.code == 70


def test_linux_cpu_budget_ignores_openmp_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "bin"
    fake.mkdir()
    stub = fake / "nproc"
    stub.write_text(
        '#!/bin/sh\nif [ -n "$OMP_THREAD_LIMIT$OMP_NUM_THREADS" ]; then echo 1; else echo 24; fi\n'
    )
    stub.chmod(0o755)
    mod = load_module("gate_slot")
    mod.cpu_budget.cache_clear()
    monkeypatch.delenv("DOTFILES_GATE_NCPU", raising=False)
    monkeypatch.setattr(mod.sys, "platform", "linux")
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("OMP_THREAD_LIMIT", "1")
    monkeypatch.setenv("OMP_NUM_THREADS", "1")
    try:
        assert mod.cpu_budget() == 12
    finally:
        mod.cpu_budget.cache_clear()


def test_oversized_worker_override_does_not_crash_the_gate(tmp_path: Path) -> None:
    env = {"DOTFILES_GATE_NCPU": "8", "PYTEST_XDIST_AUTO_NUM_WORKERS": "9" * 5000}
    ran = gate(
        tmp_path / "slots",
        130,
        "--",
        "printenv",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
        **env,
    )
    assert ran.returncode == 0 and ran.stdout.strip() == "6"


def heavy_run(
    tmp_path: Path, command: str, systemd: str | None
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uname").write_text("#!/bin/sh\necho Linux\n")
    (bin_dir / "nice").write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    if systemd is not None:
        (bin_dir / "systemd-run").write_text(systemd)
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    path = f"{bin_dir}:/usr/bin:/bin:{Path(sys.executable).parent}"
    return subprocess.run(
        ["bash", str(ROOT / "tasks/bg/heavy")],
        env={"PATH": path, "usage_cmd": command},
        text=True,
        capture_output=True,
        check=False,
    )


def test_heavy_falls_back_when_systemd_rejects_the_resource_properties(
    tmp_path: Path,
) -> None:
    # A plain scope starts, but the CPU/IO/memory properties are rejected.
    stub = '#!/bin/sh\nfor a; do [ "$a" = "-p" ] && exit 1; done\nexit 0\n'
    ran = heavy_run(tmp_path, "echo ran", stub)
    assert ran.returncode == 0 and ran.stdout.strip() == "ran"


def test_heavy_reports_an_unparsable_command(tmp_path: Path) -> None:
    ran = heavy_run(tmp_path, "echo 'unterminated", None)
    assert ran.returncode != 0 and "unbound" not in ran.stderr
    assert "bg:heavy" in ran.stderr


# ------------------------------------------------------------------ disk guard (2026-12-02 disk-full)


def test_disk_at_fail_threshold_refuses_without_running(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    res = gate(
        tmp_path / "slots", 5, "--", "touch", str(marker), DOTFILES_GATE_DISK_USED="95"
    )
    assert res.returncode == 73, res.stderr
    assert "95% used" in res.stderr and "fail threshold 95%" in res.stderr
    assert "host:reclaim" in res.stderr
    assert not marker.exists()


def test_disk_below_fail_threshold_runs(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    res = gate(
        tmp_path / "slots", 5, "--", "touch", str(marker), DOTFILES_GATE_DISK_USED="94"
    )
    assert res.returncode == 0, res.stderr
    assert marker.exists()


def registry_json(disk_fail_percent: int) -> str:
    return json.dumps(
        {
            "retention": {"disk_fail_percent": disk_fail_percent},
            "admission": {
                "linux_full_suite_limit": 2,
                "psi_cpu_max": 90,
                "psi_mem_max": 25,
                "mem_level_max": 4,
                "cpu_available_min": 8,
                "mem_available_min": 15,
                "load_factor": 2,
            },
        }
    )


def test_disk_threshold_comes_from_the_registry(tmp_path: Path) -> None:
    reg = tmp_path / "reg.json"
    reg.write_text(registry_json(50))
    res = gate(
        tmp_path / "slots",
        5,
        "--",
        "true",
        DOTFILES_GATE_DISK_USED="60",
        DOTFILES_GATE_REGISTRY=str(reg),
    )
    assert res.returncode == 73 and "fail threshold 50%" in res.stderr
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    res = gate(tmp_path / "slots", 5, "--", "true", DOTFILES_GATE_REGISTRY=str(bad))
    assert res.returncode == 70 and "disk_fail_percent" in res.stderr


def test_shipped_registry_threshold_is_used_by_default(tmp_path: Path) -> None:
    shipped = json.loads(
        (ROOT / "unix/home/.config/mise/assets/fleet-registry.json").read_text()
    )
    limit = shipped["retention"]["disk_fail_percent"]
    res = gate(tmp_path / "slots", 5, "--", "true", DOTFILES_GATE_DISK_USED=str(limit))
    assert res.returncode == 73 and f"fail threshold {limit}%" in res.stderr


def test_status_shows_disk(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    res = gate(tmp_path / "slots", 5, "--status", DOTFILES_GATE_DISK_USED="96")
    assert res.returncode == 0, res.stderr
    assert (
        "96% used (fail at 95%)" in res.stdout and "admission: DISK FULL" in res.stdout
    )


def test_real_statvfs_reading_is_sane() -> None:
    mod = load_module("gate_slot")
    path, percent, free = mod.disk_reading()
    assert path and 0 <= percent <= 100 and free is not None and free >= 0


def test_disk_stubs_are_ignored_without_the_test_hooks_switch(monkeypatch) -> None:
    # A stale DOTFILES_GATE_DISK_USED in a shell must not disable the guard: without the switch the disk is read.
    mod = load_module("gate_slot")
    monkeypatch.delenv("DOTFILES_GATE_TEST_HOOKS", raising=False)
    monkeypatch.setenv("DOTFILES_GATE_DISK_USED", "10")
    monkeypatch.setenv("DOTFILES_GATE_DISK_PATH", "/nonexistent-stub-path")
    nearly_full = type(
        "S", (), {"f_blocks": 100, "f_bfree": 1, "f_bavail": 1, "f_frsize": 4096}
    )()
    monkeypatch.setattr(mod.os, "statvfs", lambda p: nearly_full)
    path, percent, free = mod.disk_reading()
    assert path != "/nonexistent-stub-path" and percent == 99 and free == 4096


def test_nested_gate_is_refused_on_a_full_disk(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    marker = tmp_path / "inner-ran"
    inner = shlex.join([*GATE, "--", "touch", str(marker)])
    # The outer gate holds a lane; the disk is full by the time the nested call runs.
    script = f"DOTFILES_GATE_DISK_USED=96 {inner}; echo inner=$?"
    res = gate(slots, 5, "--", "sh", "-c", script)
    assert res.returncode == 0, res.stderr
    assert "inner=73" in res.stdout and not marker.exists()


def test_disk_rechecked_after_the_lane_is_acquired(tmp_path: Path, monkeypatch) -> None:
    mod = load_module("gate_slot")
    reg = tmp_path / "registry.json"
    reg.write_text(registry_json(95))
    monkeypatch.setenv("DOTFILES_GATE_TEST_HOOKS", "1")
    monkeypatch.setenv("DOTFILES_GATE_DISK_USED", "10")
    monkeypatch.setenv("DOTFILES_GATE_REGISTRY", str(reg))
    monkeypatch.setattr(mod, "lock_dir", lambda **kwargs: tmp_path)
    monkeypatch.setattr(mod, "nested_fd", lambda _: None)
    acquire = mod.acquire

    def acquire_then_fill(*args, **kwargs):
        held = acquire(*args, **kwargs)
        updated = tmp_path / "updated.json"
        updated.write_text(registry_json(5))
        updated.replace(reg)
        return held

    monkeypatch.setattr(mod, "acquire", acquire_then_fill)
    monkeypatch.setattr(mod, "admission", lambda *_: (None, None))
    monkeypatch.setattr(mod, "signals", lambda: {})
    monkeypatch.setattr(
        mod, "exec_gate", lambda *_a, **_kw: pytest.fail("full disk admitted")
    )
    with pytest.raises(SystemExit) as exc:
        mod.main(["--", "true"])
    assert exc.value.code == 73


def test_zero_capacity_reading_fails_closed(monkeypatch) -> None:
    mod = load_module("gate_slot")
    monkeypatch.delenv("DOTFILES_GATE_TEST_HOOKS", raising=False)
    fake = type(
        "S", (), {"f_blocks": 0, "f_bfree": 0, "f_bavail": 0, "f_frsize": 4096}
    )()
    monkeypatch.setattr(mod.os, "statvfs", lambda p: fake)
    with pytest.raises(SystemExit) as exc:
        mod.disk_reading()
    assert exc.value.code == 70


def test_a_waiting_gate_is_refused_when_the_disk_fills(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    flag = tmp_path / "done"
    reg = tmp_path / "reg.json"
    reg.write_text(registry_json(95))
    holder = spawn(
        slots,
        5,
        "--",
        "sh",
        "-c",
        f"while [ ! -e {flag} ] && kill -0 {os.getpid()} 2>/dev/null; do sleep 0.1; done",
        DOTFILES_GATE_LANE_COUNT="1",
    )
    try:
        deadline = time.monotonic() + 15
        while not any(slots.glob("s1.lock")) and time.monotonic() < deadline:
            time.sleep(0.1)
        waiter = spawn(
            slots,
            5,
            "--",
            "touch",
            str(tmp_path / "late"),
            DOTFILES_GATE_LANE_COUNT="1",
            DOTFILES_GATE_REGISTRY=str(reg),
            DOTFILES_GATE_STATUS_EVERY="0.2",
            DOTFILES_GATE_MAX_WAIT="60",
        )
        # Wait until the waiter is queued (it announces it is waiting), then fill the disk; the lane stays busy.
        assert waiter.stderr is not None
        line = waiter.stderr.readline()
        assert "waiting" in line, line
        updated = tmp_path / "registry-next.json"
        updated.write_text(registry_json(5))
        updated.replace(reg)
        _, err = waiter.communicate(timeout=30)
        assert waiter.returncode == 73, err
        assert not (tmp_path / "late").exists()
    finally:
        flag.touch()
        holder.wait(timeout=30)


def test_disk_full_is_reported_even_when_the_lock_dir_cannot_be_created(
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("")
    # mkdir under a regular file fails, as it would on a full disk; the disk refusal must come first.
    res = gate(blocker / "slots", 5, "--", "true", DOTFILES_GATE_DISK_USED="96")
    assert res.returncode == 73, res.stderr
    assert "host:reclaim" in res.stderr


def test_a_lane_freed_at_the_deadline_still_reports_a_full_disk(
    monkeypatch, tmp_path: Path
) -> None:
    mod = load_module("gate_slot")
    calls = {"disk": 0}

    def disk() -> str | None:
        calls["disk"] += 1
        return None if calls["disk"] == 1 else "disk full"

    ticks = iter([0.0, 10.0, 10.0, 10.0])
    monkeypatch.setattr(mod, "disk_full_reason", disk)
    monkeypatch.setattr(mod, "signals", lambda: {})
    monkeypatch.setattr(mod, "admission", lambda base, sig, label: (None, None))
    monkeypatch.setattr(mod, "lanes", lambda: ["s1"])
    monkeypatch.setattr(mod, "try_lock", lambda path: os.open(os.devnull, os.O_RDONLY))
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(SystemExit) as exc:
        mod.acquire(tmp_path, deadline=5.0, poll=0.1)
    assert exc.value.code == 73


@pytest.mark.parametrize(
    "cmd",
    [
        ["git", "push"],
        ["/usr/bin/git", "-C", "/x", "push", "origin", "topic"],
        ["env", "FOO=1", "git", "-c", "alias.p=!true", "p"],
        ["bash", "-c", "git push"],
        ["sh", "-c", "echo hi && 'git' push"],
        ["git", "send-pack", "origin"],
        ["mise", "x", "--", "git", "http-push", "u"],
        ["gh", "release", "-R", "o/r", "create", "v1"],
        ["gh", "-R", "o/r", "workflow", "run", "w"],
        ["gh", "secret", "set", "X"],
        ["gh", "pr", "-R", "x", "merge", "5", "--admin"],
        ["gh", "api", "repos/o/r/git/refs", "-X", "POST"],
        ["git", "rebase", "--exec", "true", "main"],
        ["git", "submodule", "foreach", "true"],
        ["env", "GIT_CONFIG_COUNT=1", "git", "status"],
        ["gh", "api", "repos/o/r/git/refs", "-XPOST", "-fref=x"],
        ["env", "-S", "git " + "push origin x"],
        ["env", "--split-string=git " + "push origin x"],
        ["bash", "-ce", "git " + "push"],
        ["bash", "--command", "git " + "push"],
        ["gh", "api", "repos/o/r/git/refs", "-X", "GET", "-X", "POST"],
        ["gh", "api", "repos/o/r/git/refs", "--input", "-XGET", "-X", "POST"],
        ["gh", "api", "repos/o/r/git/refs", "--input", "-XGET"],
        ["gh", "api", "repos/o/r/git/refs", "-X", "GET", "-X", "GET"],
        ["gh", "api", "repos/o/r/git/refs", "-X"],
        ["gh", "api", "repos/o/r/git/refs", "-iXPOST"],
        ["gh", "api", "repos/o/r/git/refs", "-ifk=v"],
        ["gh", "api", "repos/o/r/git/refs", "-siXDELETE"],
        ["gh", "api", "repos/o/r/git/refs", "-iX", "POST"],
        ["gh", "api", "repos/o/r/git/refs", "-iw"],
        ["gh", "api", "repos/o/r/git/refs", "-H", "-XGET", "--field=a=b"],
        ["gh", "api", "graphql", "-f", "query=mutation{createRef}"],
        ["gh", "pr", "merge", "5", "--squash"],
        ["git", "--config-env=alias.p=V", "p"],
        ["git", "subtree", "push", "--prefix=a", "o", "b"],
        ["ssh", "pc", "git " + "push origin x"],
        ["ssh", "-p", "22", "-o", "BatchMode=yes", "pc", "cd /r && git " + "push"],
        ["watch", "-n", "5", "git " + "push origin x"],
        ["xargs", "-I", "{}", "sh", "-c", "git " + "push {}"],
        ["xargs", "git " + "push origin x"],
        ["timeout", "30", "git " + "push origin x"],
        ["nice", "-n", "5", "git " + "push origin x"],
        ["nohup", "git " + "push origin x"],
        ["stdbuf", "-oL", "git " + "push origin x"],
        ["time", "git " + "push origin x"],
        ["nice", "timeout", "5", "git " + "push origin x"],
        ["bash", "-c", "--", "git " + "push"],
        ["zsh", "-ec", "git " + "push"],
        ["env", "-Sgit " + "push origin x"],
        ["env", "-iSgit " + "push origin x"],
        ["env", "--split-string", "git " + "push origin x"],
        ["eval", "git " + "push origin x"],
        ["timeout", ".5", "git " + "push origin x"],
        ["timeout", "1e1", "git " + "push origin x"],
        ["timeout", "inf", "git " + "push origin x"],
        ["watch", "-d", "git " + "push origin x"],
        ["bash", "-c", "-x", "git " + "push"],
        ["bash", "-c", "-o", "errexit", "git " + "push"],
        ["sh", "-c", "+e", "git " + "push"],
        ["sh", "-c", "`git " + "push origin x`"],
        ["eval", "`git " + "push origin x`"],
    ],
)
def test_gate_slot_refuses_a_payload_that_publishes_refs(cmd, capsys) -> None:
    mod = load_module("gate_slot")
    assert mod.publish_reason(cmd)
    with pytest.raises(SystemExit) as exc:
        mod.main(["--label", "x", "--timeout", "60", "--", *cmd])
    assert exc.value.code == 2
    assert "publishes refs" in capsys.readouterr().err


@pytest.mark.parametrize(
    "cmd",
    [
        ["mise", "run", "pr:ship", "--title", "git push GH_HOST=x"],
        ["mise", "-C", "/w", "run", "pr:finish", "--body-file", "b.md"],
        ["mise", "run", "pr:ship-gates"],
        ["git", "-C", "/x", "log", "--grep", "push"],
        ["gh", "pr", "view", "5"],
        ["gh", "api", "repos/o/r/pulls/5"],
        ["uv", "run", "pytest", "-q", "tests/test_gate_slot.py"],
        ["git", "-c", "advice.pushUpdateRejected=false", "status"],
        ["gh", "search", "code", "secret"],
        ["git", "commit", "-m", "docs: explain why git " + "push is denied"],
        ["gh", "api", "repos/o/r/git/refs", "--method", "GET"],
        ["gh", "api", "repos/o/r/git/refs", "-XGET"],
        ["gh", "api", "repos/o/r/git/refs", "--method=HEAD"],
        ["gh", "api", "repos/o/r/git/refs", "-iXGET"],
        ["gh", "api", "repos/o/r/pulls/5", "-i", "-q", ".title"],
        ["gh", "api", "repos/o/r/git/refs", "-H", "-XPOST", "-X", "GET"],
        ["grep", "-c", "git " + "push", "f"],
        ["rg", "-c", "git " + "push", "f"],
        ["git", "log", "-S", "git " + "push"],
        ["echo", "git " + "push origin x"],
        ["timeout", "30", "grep", "-c", "git " + "push", "f"],
        ["ssh", "pc", "git status"],
        ["xargs", "-n", "1", "echo"],
        ["bash", "-c", "echo hi"],
    ],
)
def test_gate_slot_keeps_sanctioned_and_unrelated_payloads(cmd) -> None:
    mod = load_module("gate_slot")
    assert mod.publish_reason(cmd) is None


def test_status_json_admits_and_holds_naming_the_signal(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    res = gate(tmp_path / "slots", 5, "--status", "--json")
    verdict = json.loads(res.stdout)
    assert res.returncode == 0 and verdict["admit"] is True and verdict["hold"] is None
    assert verdict["thresholds"]["psi_mem_max"] == 25
    res = gate(tmp_path / "slots", 5, "--status", "--json", DOTFILES_GATE_PSI_MEM="30")
    verdict = json.loads(res.stdout)
    assert res.returncode == 1 and verdict["admit"] is False
    assert "memory pressure 30.0% >= 25%" in verdict["hold"]


def test_status_json_fails_closed_without_the_admission_block(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"retention": {"disk_fail_percent": 95}}))
    res = gate(
        tmp_path / "slots", 5, "--status", "--json", DOTFILES_GATE_REGISTRY=str(reg)
    )
    assert res.returncode == 70 and "admission" in res.stderr and not res.stdout


def test_status_json_holds_on_load_over_the_factor(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    res = gate(tmp_path / "slots", 50, "--status", "--json", DOTFILES_GATE_NCPU="2")
    verdict = json.loads(res.stdout)
    assert res.returncode == 1 and verdict["admit"] is False
    assert "exceeds 2x 2 cores" in verdict["hold"]


def test_status_json_thresholds_reflect_env_overrides(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    res = gate(
        tmp_path / "slots", 5, "--status", "--json", DOTFILES_GATE_PSI_MEM_MAX="40"
    )
    verdict = json.loads(res.stdout)
    assert verdict["thresholds"]["psi_mem_max"] == 40
    assert verdict["admit"] is True and verdict["thresholds"]["psi_cpu_max"] == 90


def test_status_json_fails_closed_on_an_oversized_threshold(tmp_path: Path) -> None:
    (tmp_path / "slots").mkdir()
    reg = tmp_path / "reg.json"
    reg.write_text(
        registry_json(95).replace('"psi_mem_max": 25', '"psi_mem_max": 1' + "0" * 400)
    )
    res = gate(
        tmp_path / "slots", 5, "--status", "--json", DOTFILES_GATE_REGISTRY=str(reg)
    )
    assert res.returncode == 70 and "psi_mem_max" in res.stderr and not res.stdout


@pytest.mark.parametrize(
    ("command", "full"),
    [
        ("pytest", True),
        ("py.test -q -k foo -m slow --junitxml results.xml", True),
        ("python3.15 -I -B -m pytest -n auto -c pyproject.toml --dist worksteal", True),
        ("uv run --offline --locked pytest --ignore tests/foo.py", True),
        ("mise run py:test", True),
        ("sh -c pytest", True),
        ("nice pytest tests/one.py", False),
        ("bash -c 'cd repo && exec python3 -m pytest -q'", True),
        ("env CI= timeout 120 nice -n 5 pytest", True),
        ("pytest tests/test_a.py::TestA -q", False),
        ("uv run pytest -m slow -- tests/unit", False),
        ("mise run py:test tests/test_a.py", False),
        ("pytest --help", False),
        ("echo pytest", False),
        ("mise run pr:ship --title py:test", False),
        ("python tool.py -m pytest", False),
        ("mise run gate:slot --label pytest -- true", False),
        ("pytest tests", True),
        ("pytest tests/ -q", True),
        ("pytest .", True),
        ("pytest -- tests", True),
        ("pytest tests/test_a.py tests", True),
        ("mise run py:test tests", True),
        ("uv run --env-file x pytest", True),
        ("uv run --extra python pytest", True),
        ("uv run --index https://example.invalid/simple pytest -q", True),
        ("uv run --package hk pytest", True),
        ("mise exec --jobs 2 pytest", True),
        ("uv run --offline --locked pytest tests/test_a.py", False),
        ("uv run --locked python -m pytest tests/test_a.py", False),
        ("uv run --locked ruff check", False),
        ("mise exec --yes -- hk check --all --skip-step pytest", False),
        ("hk check --all", True),
        ("hk check -a -S pytest", True),
        ("hk check --all --step=ruff --step pytest", True),
        ("hk check --all --step ruff", False),
        ("hk check --all --skip-step=pytest", False),
        ("hk check --all --plan --json", False),
        ("hk check tests/x.py", False),
    ],
)
def test_full_suite_uses_the_executable_and_paths(
    command: str, full: bool, monkeypatch
) -> None:
    monkeypatch.delenv("HK_SKIP_STEPS", raising=False)
    monkeypatch.chdir(ROOT)
    assert load_module("gate_slot").full_suite(shlex.split(command)) is full


def fake_pytest(tmp_path: Path) -> Path:
    # A Python executable named pytest accepts -c as the script. No test runner or nested suite starts.
    runner = tmp_path / "pytest"
    runner.symlink_to(sys.executable)
    return runner


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
def test_six_full_starts_share_two_locks_across_projects(tmp_path: Path) -> None:
    runner = fake_pytest(tmp_path)
    events = tmp_path / "events"
    release = tmp_path / "release"
    shared = tmp_path / "shared"
    payload = """
import os, time
from pathlib import Path
events = Path(os.environ["EVENTS"])
def log(sign):
    with events.open("a") as stream:
        print(sign + os.environ["PLAN_ID"], file=stream)
log("+")
until = time.monotonic() + 40
while not events.with_name("release").exists():
    assert time.monotonic() < until
    time.sleep(0.05)
log("-")
"""
    processes = []
    with contextlib.ExitStack() as stack:
        try:
            for i in range(6):
                slots = tmp_path / f"project{i}"
                err = stack.enter_context((tmp_path / f"err{i}").open("w"))
                env = env_for(
                    slots,
                    DOTFILES_GATE_FULL_DIR=str(shared),
                    EVENTS=str(events),
                    PLAN_ID=f"p{i}",
                )
                processes.append(
                    subprocess.Popen(
                        [*GATE, "--", str(runner), "-c", payload], env=env, stderr=err
                    )
                )

            def queued() -> int:
                return sum(
                    "waiting" in path.read_text() for path in tmp_path.glob("err*")
                )

            wait_for(
                lambda: (
                    events.exists()
                    and len(events.read_text().splitlines()) + queued() >= 6
                ),
                "six contenders",
                30,
            )
            assert queued() == 4
            assert len(events.read_text().splitlines()) == 2
            assert sum(busy(p) for p in tmp_path.glob("project*/s*.lock")) == 2
            assert all(busy(shared / f"full{n}.lock") for n in (1, 2))
        finally:
            release.touch()
            for proc in processes:
                proc.wait(timeout=60)
    assert [p.returncode for p in processes] == [0] * 6
    active: set[str] = set()
    for event in events.read_text().splitlines():
        (active.add if event[0] == "+" else active.remove)(event[1:])
        assert len(active) <= 2
    assert not active and len(events.read_text().splitlines()) == 12
    assert not any(busy(p) for p in shared.glob("full*.lock"))


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
@pytest.mark.parametrize(
    ("budget", "cap", "expected"),
    [("12", "6", "6"), ("12", "3", "3"), ("6", "6", "3"), ("1", "6", "1")],
)
def test_full_suite_upgrades_a_lane_once_and_gets_its_share(
    tmp_path: Path, budget: str, cap: str, expected: str
) -> None:
    slots = tmp_path / "slots"
    # Stand in for hk and uv with Python. The real receipt helper launches "uv run".
    for tool in ("hk", "uv"):
        (tmp_path / tool).symlink_to(sys.executable)
    (tmp_path / "check").write_text(
        "from pathlib import Path\nimport sys\n"
        f"sys.path.insert(0, {str(PY.parent)!r})\n"
        "from local_gate_receipt import run_suite\n"
        "raise SystemExit(run_suite(Path('receipt'), ['-q'], Path.cwd()))\n"
    )
    (tmp_path / "run").write_text(
        "import os\n"
        "print(os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS'], os.environ['DOTFILES_GATE_FULL_HELD'].split(':')[0])\n"
    )
    env = env_for(
        slots,
        DOTFILES_GATE_LANE_COUNT="1",
        DOTFILES_GATE_NCPU=budget,
        DOTFILES_GATE_MAX_WAIT="0",
        PYTEST_XDIST_AUTO_NUM_WORKERS=cap,
        CI="",
        PATH=f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
    )
    held = [hold_lane(slots, name) for name in ("s2", "s3", "full2")]
    try:
        # A normal outer lane is sized down by two focused jobs. hk and its suite must share full1.
        res = subprocess.run(
            [*GATE, "--", *GATE, "--", "hk", "check", "--all"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"{expected} full1"
        assert not busy(slots / "full1.lock")
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
def test_full_priority_expires_without_affecting_focused_work(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    runner = str(fake_pytest(tmp_path))
    result = subprocess.run(
        ["bash", str(WRAPPER)],
        env=env_for(slots, usage_priority="sync-helper,bundle-1", usage_ttl="600"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    args = ["--timeout", "0", "--", runner, "-c", "print('ran')"]
    late = gate(slots, 5, "--label", "small", *args)
    assert late.returncode == 75 and not late.stdout
    assert "sync-helper" in late.stderr and "bundle-1" in late.stderr
    assert not busy(slots / "s1.lock")
    assert gate(slots, 5, "--label", "full", *args, "tests/test_a.py").returncode == 0
    assert gate(slots, 5, "--label", "bundle-1", *args).returncode == 0
    priority = slots / "full-priority.json"
    prior = json.loads(priority.read_text())
    priority.write_text(json.dumps({**prior, "expires": 1}))
    assert gate(slots, 5, *args).returncode == 0
    priority.write_text("{")
    assert gate(slots, 5, *args).returncode == 70
    assert gate(slots, 5, "--priority", "clear", "--ttl", "0").returncode == 0
    assert gate(slots, 5, *args).returncode == 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
def test_busy_full_locks_report_holders_and_reject_stale_markers(
    tmp_path: Path,
) -> None:
    slots = tmp_path / "slots"
    runner = str(fake_pytest(tmp_path))
    held = [hold_lane(slots, f"full{i}") for i in (1, 2)]
    try:
        for i, fd in enumerate(held, 1):
            os.write(fd, f"who=holder{i}".encode())
        assert gate(slots, 5, *grant_args()).returncode == 0
        result = gate(
            slots,
            5,
            "--timeout",
            "0",
            "--",
            runner,
            "-c",
            "print(1)",
            DOTFILES_GATE_FULL_HELD="full1:900",
            DOTFILES_GATE_PSI_CPU="99",
        )
        assert result.returncode == 75 and not result.stdout
        assert len((slots / "bypass-grants.jsonl").read_text().splitlines()) == 1
        assert "holder1" in result.stderr and "holder2" in result.stderr
        assert "priority" in result.stderr
        assert (
            gate(
                slots, 5, "--timeout", "0", "--", runner, "-c", "print(2)", "tests/a.py"
            ).returncode
            == 0
        )
    finally:
        for fd in held:
            os.close(fd)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
@pytest.mark.parametrize(
    ("focus", "full", "later", "started", "rc"),
    [
        ("basis", "", "", True, "0"),
        ("none", "", "", False, "75"),
        ("f" * 40, "", "", False, "75"),
        ("basis", "1", "", False, "75"),
        # The basis is gone when the pytest step starts: the suite itself then asks for a full lock.
        ("basis", "", "unset DOTFILES_PYTEST_BASIS", True, "75"),
    ],
    ids=["focused", "no-basis", "unreadable-basis", "full-requested", "basis-lost"],
)
def test_remote_gate_takes_a_full_lock_unless_only_fitting_tests_run(
    tmp_path: Path, focus: str, full: str, later: str, started: bool, rc: str
) -> None:
    """Run the guest's own script and skip list with both full locks held. Only mise, hk and uv are stand-ins."""
    scratch = tmp_path / ".cache/gate-remote.abcdefgh"
    repo, tools, slots = scratch / "repo", tmp_path / "tools", tmp_path / "slots"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for name in (*load_module("pytest_scope").GUEST, "tests/test_one.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("one.py\n")
    heads = []
    subprocess.run([*git, "init", "-q"], cwd=repo, check=True)
    for text in ("old\n", "new\n"):
        (repo / "one.py").write_text(text)
        subprocess.run([*git, "add", "."], cwd=repo, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True)
        heads.append(
            subprocess.check_output(
                [*git, "rev-parse", "HEAD"], cwd=repo, text=True
            ).strip()
        )
    tools.mkdir()
    suite = shlex.join(
        [sys.executable, "-I", "-B", str(PY.with_name("local_gate_receipt.py"))]
    )
    for name, body in {
        "mise": 'case "$1 $2" in\n'
        f'"run gate:slot") shift 3; exec {shlex.join(GATE)} -- "$@" ;;\n'
        '"exec --") shift 2; exec "$@" ;;\nesac',
        "hk": 'case " $* " in *" --junit-xml "*)\n'
        f"echo started >&2; {later}\n{suite} suite || exit ;;\nesac",
        "uv": 'echo "$@" >&2',
    }.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    held = [hold_lane(slots, f"full{i}") for i in (1, 2)]
    try:
        done = subprocess.run(
            [
                "bash",
                str(ROOT / "libexec/gate/remote-legs-guest.sh"),
                "run",
                str(scratch.relative_to(tmp_path)),
                heads[1],
                ",".join(load_module("remote_gate_legs").MAC_ONLY_STEPS),
                heads[0],
                heads[0] if focus == "basis" else focus,
            ],
            cwd=tmp_path,
            env=env_for(
                slots,
                HOME=str(tmp_path),
                PATH=f"{tools}{os.pathsep}{os.environ['PATH']}",
                DOTFILES_GATE_MAX_WAIT="0",
                DOTFILES_GATE_FULL=full,
            ),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        for fd in held:
            os.close(fd)
    assert done.returncode == 0, done.stderr
    result = (scratch / "results/result.txt").read_text().splitlines()
    log = (scratch / "results/hk.log").read_text()
    assert f"hk_rc={rc}" in result, log
    assert ("started" in log.splitlines()) is started, log
    assert ("tests/test_one.py" in log) is (rc == "0"), log


@pytest.mark.skipif(sys.platform != "linux", reason="Linux full suite locks")
@pytest.mark.parametrize("count", [0, -1, None, True, 1.5, "2"])
def test_full_suite_requires_a_valid_registry_count(
    tmp_path: Path, count: object
) -> None:
    reg = tmp_path / "reg.json"
    data = json.loads(registry_json(95))
    data["admission"]["linux_full_suite_limit"] = count
    reg.write_text(json.dumps(data))
    res = gate(
        tmp_path / "slots",
        5,
        "--",
        str(fake_pytest(tmp_path)),
        "-c",
        "print(1)",
        DOTFILES_GATE_REGISTRY=str(reg),
    )
    assert (
        res.returncode == 70
        and not res.stdout
        and "linux_full_suite_limit" in res.stderr
    )
