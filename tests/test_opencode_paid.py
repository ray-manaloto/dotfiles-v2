"""Drive the opencode:paid task with stub fnox/opencode/ps/pitchfork: never restarts a real server."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "unix/home/.config/mise/tasks/opencode/paid"
FLOCK_EXEC = ROOT / "unix/home/.config/mise/lib/flock_exec.py"

OPENCODE_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >>"${CALLS}/opencode.calls"
printf '%s\\n' "$*" >>"${CALLS}/order"
if [[ ${1:-} == --server ]]; then
	printf 'password=%s\\n' "${OPENCODE_PASSWORD:+set}" >>"${CALLS}/opencode.password"
	shift 2
	if [[ ${REQUIRE_SERVER_PASSWORD:-0} == 1 && -z ${OPENCODE_PASSWORD:-} ]]; then
		printf 'unauthorized\\n' >&2
		exit 1
	fi
fi
case "$*" in
"service status")
	if [[ ${SERVICE_STATUS_HANG:-0} == 1 ]]; then exec sleep 30; fi
	if [[ ${SERVICE_STATUS_TERM_EXIT0:-0} == 1 ]]; then trap 'exit 0' TERM; sleep 30 & wait $!; exit 0; fi
	if [[ ${STATUS_DELAY:-0} == 1 && -f ${FIXTURE}/restarted ]]; then sleep 5; printf 'http://127.0.0.1:1\\n'; exit 0; fi
	if [[ -f ${FIXTURE}/restarted ]]; then printf 'http://127.0.0.1:1\\n'; exit 0; fi
	if [[ ${REGISTERED_STOPPED:-0} == 1 ]]; then printf 'stopped\\n'; exit 1; fi
	if [[ ${SERVER_DOWN:-0} == 1 ]]; then printf 'not running\\n'; exit 1; fi
	printf 'http://127.0.0.1:1\\n'
	;;
"api get /api/session/active")
	if [[ ${ACTIVE_HANG:-0} == 1 ]]; then printf '%s\\n' "$$" >"${FIXTURE}/active_stub_pid"; exec sleep 30; fi
	if [[ ${SERVER_DOWN:-0} == 1 || ${ACTIVE_FAIL:-0} == 1 ]]; then exit 1; fi
	if [[ ${ACTIVE_GARBAGE:-0} == 1 ]]; then printf 'not json\\n'; exit 0; fi
	if [[ ${ACTIVE_NO_DATA:-0} == 1 ]]; then printf '{"sessions": []}\\n'; exit 0; fi
	count_file="${FIXTURE}/active_count"
	count=0
	[[ -f ${count_file} ]] && count="$(cat "${count_file}")"
	count=$((count + 1))
	printf '%s\\n' "${count}" >"${count_file}"
	if [[ ${ACTIVE_REBUSY:-0} == 1 && ${count} -gt 1 ]]; then
		printf '{"data": {"ses_2": {"type": "running"}}}\\n'
		exit 0
	fi
	cat "${FIXTURE}/active.json"
	;;
"api get /api/info")
	if [[ ${INFO_IGNORE_TERM:-0} == 1 ]]; then trap '' TERM; exec sleep 30; fi
	if [[ ${INFO_FAIL:-0} == 1 ]]; then exit 1; fi
	if [[ ${INFO_SLOW_ONCE:-0} == 1 && -f ${FIXTURE}/restarted && ! -f ${FIXTURE}/slow_once ]]; then
		touch "${FIXTURE}/slow_once"
		exec sleep 5
	fi
	if [[ ${INFO_HANG:-0} == 1 ]]; then exec sleep 30; fi
	if [[ -f ${FIXTURE}/restarted ]]; then
		if [[ -n ${PID_AFTER:-} ]]; then printf '{"pid": %s}\\n' "${PID_AFTER}"; else printf '{}\\n'; fi
	elif [[ ${SERVER_DOWN:-0} == 1 ]]; then
		exit 1
	else
		info_count_file="${FIXTURE}/info_count"
		info_count=0
		[[ -f ${info_count_file} ]] && info_count="$(cat "${info_count_file}")"
		info_count=$((info_count + 1))
		printf '%s\\n' "${info_count}" >"${info_count_file}"
		if [[ ${INFO_BEFORE2_EMPTY:-0} == 1 && ${info_count} -ge 2 ]]; then
			printf '{}\\n'
		elif [[ ${PID_BEFORE2_SET:-0} == 1 && ${info_count} -ge 2 ]]; then
			printf '{"pid": %s}\\n' "${PID_BEFORE2}"
		else
			printf '{"pid": %s}\\n' "${PID_BEFORE:-100}"
		fi
	fi
	;;
"service restart")
	if [[ ${DETACHED_GC:-0} == 1 ]]; then python3 -c 'import os,sys,time; os.setsid(); open(sys.argv[1],"w").write(str(os.getpid())); time.sleep(30)' "${FIXTURE}/detached_gc_pid" & fi
	if [[ ${RESTART_HANG:-0} == 1 ]]; then printf '%s\\n' "$$" >"${FIXTURE}/restart_stub_pid"; trap '' TERM; exec sleep 30; fi
	if [[ ${RESTART_FAIL:-0} == 1 ]]; then exit 7; fi
	touch "${FIXTURE}/restarted"
	;;
"service stop")
	touch "${FIXTURE}/service_stopped"
	;;
*)
	printf 'unexpected opencode args: %s\\n' "$*" >&2
	exit 1
	;;
esac
"""

FNOX_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >>"${CALLS}/fnox.calls"
sub="${7:-}"
case "${sub}" in
check)
	if [[ ${FNOX_CHECK_HANG:-0} == 1 ]]; then exec sleep 30; fi
	exit "${FNOX_CHECK_RC:-0}"
	;;
exec)
	shift 7
	if [[ ${1:-} == -- ]]; then shift; fi
	if [[ ${FNOX_SPAWN:-0} == 1 ]]; then "$@" & child=$!; printf '%s\\n' "${child}" >"${FIXTURE}/fnox_child_pid"; wait "${child}"; exit $?; fi
	exec "$@"
	;;
proxy)
	shift 7
	if [[ ${1:-} == run ]]; then shift; fi
	if [[ ${1:-} == -- ]]; then shift; fi
	exec "$@"
	;;
*)
	printf 'unexpected fnox args: %s\\n' "$*" >&2
	exit 1
	;;
esac
"""

PS_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"${CALLS}/ps.calls"
if [[ ${PS_HANG:-0} == 1 ]]; then exec sleep 30; fi
if [[ $* == *"command="* ]]; then
	printf '%s\\n' "${PS_COMMAND:-}"
else
	printf '%s\\n' "${PS_EWW:-}"
fi
"""

PITCHFORK_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >>"${CALLS}/pitchfork.calls"
printf '%s\\n' "$*" >>"${CALLS}/order"
case "$*" in
"status opencode")
	exit "${PITCHFORK_CONFIGURED_RC:-0}"
	;;
"status opencode --json")
	printf '{"name": "opencode", "status": "%s"}\\n' "${PITCHFORK_STATUS:-running}"
	;;
"supervisor status --json")
	printf '{"status": "%s"}\\n' "${PITCHFORK_SUPERVISOR:-up}"
	;;
"restart opencode")
	if [[ ${PITCHFORK_CREATES_PASSWORD:-0} == 1 ]]; then
		mkdir -p "$HOME/.local/state/dotfiles-v2/opencode-launch"
		printf 'late-password\n' >"$HOME/.local/state/dotfiles-v2/opencode-launch/server-password"
	fi
	if [[ ${PITCHFORK_RESTART_HANG:-0} == 1 ]]; then printf '%s\\n' "$$" >"${FIXTURE}/pitchfork_stub_pid"; trap '' TERM; exec sleep 30; fi
	if [[ ${PITCHFORK_RESTART_RC:-0} != 0 ]]; then exit "${PITCHFORK_RESTART_RC}"; fi
	touch "${FIXTURE}/restarted"
	;;
*)
	printf 'unexpected pitchfork args: %s\\n' "$*" >&2
	exit 1
	;;
esac
"""


def prepare(
    tmp_path: Path,
    monkeypatch,
    *,
    active: dict | None = None,
    pid_before: int = 100,
    # A pid that cannot exist, so the Linux /proc/<pid>/environ read in
    # muse_key_for is absent and the stubbed ps fallback is what tests
    # exercise (the real /proc path has its own test below).
    pid_after: str = "987654",
    ps_eww: str = "",
    ps_command: str | None = None,
    pid_before2: str | None = None,
    info_before2_empty: bool = False,
    fnox_check_rc: int = 0,
    server_down: bool = False,
    active_fail: bool = False,
    active_garbage: bool = False,
    active_no_data: bool = False,
    active_rebusy: bool = False,
    restart_fail: bool = False,
    restart_hang: bool = False,
    fnox_check_hang: bool = False,
    ps_hang: bool = False,
    fnox_spawn: bool = False,
    detached_gc: bool = False,
    registered_fifo: bool = False,
    ledger_blocked: bool = False,
    info_hang: bool = False,
    info_slow_once: bool = False,
    info_fail: bool = False,
    info_ignore_term: bool = False,
    status_delay: bool = False,
    registered_stopped: bool = False,
    registered_pid: int | None = None,
    registered_corrupt: bool = False,
    service_status_hang: bool = False,
    service_status_term_exit0: bool = False,
    active_hang: bool = False,
    verify_timeout: str = "2",
    # Supervision fixtures: a pitchfork stub is only on PATH when supervised (or
    # explicitly requested), so the host's real pitchfork never leaks in.
    supervised: bool = False,
    pitchfork_supervisor: str = "up",
    pitchfork_status: str = "running",
    pitchfork_restart_hang: bool = False,
    pitchfork_restart_rc: int = 0,
    password_file: bool | None = None,
) -> tuple[Path, Path]:
    if password_file is None:
        password_file = supervised
    # Keep the caller's real HOME out of it even if the suite's isolation changes.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    (home / ".config" / "fnox").mkdir(parents=True)
    (home / ".config" / "fnox" / "opencode-paid.toml").write_text("# fixture\n")
    opencode = home / ".opencode" / "bin" / "opencode"
    opencode.parent.mkdir(parents=True)
    opencode.write_text(OPENCODE_STUB)
    opencode.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = [("fnox", FNOX_STUB), ("ps", PS_STUB)]
    if supervised:
        stubs.append(("pitchfork", PITCHFORK_STUB))
    for name, body in stubs:
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "active.json").write_text(json.dumps({"data": active or {}}))
    calls = tmp_path / "calls"
    calls.mkdir()
    if ledger_blocked:
        # The ledger path itself is a directory, so appending fails and the
        # task warns; the state directory (and the lock inside it) stays usable.
        blocked = (
            home
            / ".local"
            / "state"
            / "dotfiles-v2"
            / "opencode-launch"
            / "launches.jsonl"
        )
        blocked.mkdir(parents=True)
    if password_file:
        pw = (
            home
            / ".local"
            / "state"
            / "dotfiles-v2"
            / "opencode-launch"
            / "server-password"
        )
        pw.parent.mkdir(parents=True, exist_ok=True)
        pw.write_text("fixture" + "-password\n")
    # Deliberately not the host PATH: the real pitchfork (and its live global
    # config) must never leak into these tests. Only the stubs plus the tools
    # the task needs are reachable, and each needed tool is linked individually
    # into bin_dir: adding its whole directory could expose a real pitchfork
    # that shares it (e.g. /opt/homebrew/bin on macOS).
    (bin_dir / "python3").symlink_to(sys.executable)
    jq = shutil.which("jq")
    if jq:
        (bin_dir / "jq").symlink_to(jq)
    path = os.pathsep.join([str(bin_dir), "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    monkeypatch.setenv("PATH", path)
    monkeypatch.setenv("CALLS", str(calls))
    monkeypatch.setenv("FIXTURE", str(fixture))
    monkeypatch.setenv("PID_BEFORE2_SET", "1" if pid_before2 is not None else "0")
    monkeypatch.setenv("PID_BEFORE2", pid_before2 or "")
    monkeypatch.setenv("INFO_BEFORE2_EMPTY", "1" if info_before2_empty else "0")
    monkeypatch.setenv("PID_BEFORE", str(pid_before))
    monkeypatch.setenv("PID_AFTER", pid_after)
    # Honest stub contract: real `ps eww` output starts with the argv that
    # `ps -o command=` reports. Derive that argv from the fixture unless a
    # test passes ps_command explicitly (e.g. an unidentifiable argv). The
    # task fails closed when argv is absent from the eww output, so
    # fixtures must not rely on a whole-output fallback.
    if ps_command is None:
        if ps_eww.startswith("MUSE_API_KEY="):
            ps_eww = f"opencode serve {ps_eww}"
            ps_command = "opencode serve"
        elif " MUSE_API_KEY=" in ps_eww:
            ps_command = ps_eww.split(" MUSE_API_KEY=", 1)[0]
        elif ps_eww:
            ps_command = ps_eww
        else:
            ps_command = ""
    monkeypatch.setenv("PS_EWW", ps_eww)
    monkeypatch.setenv("PS_COMMAND", ps_command)
    monkeypatch.setenv("FNOX_CHECK_RC", str(fnox_check_rc))
    monkeypatch.setenv("SERVER_DOWN", "1" if server_down else "0")
    monkeypatch.setenv("ACTIVE_FAIL", "1" if active_fail else "0")
    monkeypatch.setenv("ACTIVE_GARBAGE", "1" if active_garbage else "0")
    monkeypatch.setenv("ACTIVE_NO_DATA", "1" if active_no_data else "0")
    monkeypatch.setenv("ACTIVE_REBUSY", "1" if active_rebusy else "0")
    monkeypatch.setenv("RESTART_FAIL", "1" if restart_fail else "0")
    monkeypatch.setenv("PS_HANG", "1" if ps_hang else "0")
    monkeypatch.setenv("RESTART_HANG", "1" if restart_hang else "0")
    monkeypatch.setenv("FNOX_CHECK_HANG", "1" if fnox_check_hang else "0")
    monkeypatch.setenv("FNOX_SPAWN", "1" if fnox_spawn else "0")
    monkeypatch.setenv("DETACHED_GC", "1" if detached_gc else "0")
    monkeypatch.setenv("INFO_HANG", "1" if info_hang else "0")
    monkeypatch.setenv("INFO_SLOW_ONCE", "1" if info_slow_once else "0")
    monkeypatch.setenv("INFO_FAIL", "1" if info_fail else "0")
    monkeypatch.setenv("INFO_IGNORE_TERM", "1" if info_ignore_term else "0")
    monkeypatch.setenv("STATUS_DELAY", "1" if status_delay else "0")
    monkeypatch.setenv("REGISTERED_STOPPED", "1" if registered_stopped else "0")
    monkeypatch.setenv("PITCHFORK_SUPERVISOR", pitchfork_supervisor)
    monkeypatch.setenv("REQUIRE_SERVER_PASSWORD", "1" if supervised else "0")
    monkeypatch.setenv("PITCHFORK_STATUS", pitchfork_status)
    monkeypatch.setenv("PITCHFORK_RESTART_HANG", "1" if pitchfork_restart_hang else "0")
    monkeypatch.setenv("PITCHFORK_RESTART_RC", str(pitchfork_restart_rc))
    # Registration fixture at the path the task resolves from XDG_STATE_HOME
    # (set above to home/.local/state): <state>/opencode/service.json.
    reg_dir = home / ".local" / "state" / "opencode"
    if registered_fifo:
        reg_dir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(reg_dir / "service.json")
    elif registered_corrupt:
        reg_dir.mkdir(parents=True, exist_ok=True)
        (reg_dir / "service.json").write_text("not json\n")
    elif registered_pid is not None:
        reg_dir.mkdir(parents=True, exist_ok=True)
        (reg_dir / "service.json").write_text(
            json.dumps(
                {
                    "id": "fixture-service",
                    "version": "0.0.0-fixture",
                    "url": "http://127.0.0.1:1",
                    "pid": registered_pid,
                    "password": "not" + "-a-real-one",
                }
            )
            + "\n"
        )
    monkeypatch.setenv("SERVICE_STATUS_HANG", "1" if service_status_hang else "0")
    monkeypatch.setenv(
        "SERVICE_STATUS_TERM_EXIT0", "1" if service_status_term_exit0 else "0"
    )
    monkeypatch.setenv("ACTIVE_HANG", "1" if active_hang else "0")
    monkeypatch.setenv("OPENCODE_PAID_VERIFY_TIMEOUT", verify_timeout)
    return home, calls


def state_dir(home: Path) -> Path:
    return home / ".local" / "state" / "dotfiles-v2" / "opencode-launch"


def lock_path(home: Path) -> Path:
    return home / ".local" / "state" / "dotfiles-v2" / "opencode-paid-restart.lock"


def ledger_path(home: Path) -> Path:
    return state_dir(home) / "launches.jsonl"


def last_ledger(home: Path) -> dict:
    lines = ledger_path(home).read_text().splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def run_task(
    usage: dict[str, str], *, timeout: float = 60, input: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update({f"usage_{key}": value for key, value in usage.items()})
    return subprocess.run(
        ["bash", str(TASK)],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        input=input,
    )


def assert_gone(pid: int, timeout: float = 5.0) -> None:
    """The process is gone within timeout (a killed child can linger as a zombie
    until its reparented reap; a surviving process still fails)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # kill(pid, 0) succeeds on an exited process nobody has reaped yet (state Z), which is
        # dead for this assertion; only a live survivor may fail it. `ps -p` exits 1 with no
        # output for a pid that no longer exists; an unusable ps (missing, other failure) proves
        # nothing, so it never counts as gone.
        try:
            probe = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
            )
        except OSError:
            probe = None
        if probe is not None:
            state = probe.stdout.strip()
            if state.startswith("Z") or (probe.returncode == 1 and not state):
                return
        time.sleep(0.05)
    raise AssertionError(f"pid {pid} still exists after {timeout}s")


def hold_lock(home: Path, tmp_path: Path) -> tuple[subprocess.Popen, Path]:
    """Hold the kernel flock in another process until returned handle is killed."""
    holder = tmp_path / "holder.py"
    holder.write_text(
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "open(sys.argv[2], 'w').write('locked')\n"
        "time.sleep(120)\n"
    )
    ready = tmp_path / "holder-ready"
    path = lock_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, str(holder), str(path), str(ready)])
    deadline = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < deadline, "lock holder never started"
        time.sleep(0.05)
    return proc, path


def test_restart_success_records_ledger(tmp_path, monkeypatch):
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        ps_eww="opencode 987654 ... MUSE_API_KEY=not-a-real-secret",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    # Presence is checked, never printed.
    assert "not-a-real-secret" not in proc.stdout + proc.stderr
    fnox_calls = (calls / "fnox.calls").read_text().splitlines()
    assert len(fnox_calls) == 2
    assert "-P opencode-paid --no-defaults check --all --strict" in fnox_calls[0]
    assert fnox_calls[1].endswith(
        f"exec -- {home}/.opencode/bin/opencode service restart"
    )
    assert "--standalone" not in "\n".join(fnox_calls)
    assert (calls / "ps.calls").read_text().strip().splitlines() == [
        "eww -p 987654",
        "-ww -o command= -p 987654",
    ]
    entry = last_ledger(home)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", entry["ts"])
    assert entry == {
        "ts": entry["ts"],
        "action": "restart",
        "profile": "opencode-paid",
        "env_mode": "exec",
        "pid_before": "100",
        "pid_after": "987654",
        "muse_key": True,
        "info_ok": True,
        "result": "ok",
    }


def test_running_session_refuses(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch, active={"ses_1": {"type": "running"}})
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "refusing to restart: 1 active OpenCode session(s)" in proc.stderr
    assert "exec" not in (calls / "fnox.calls").read_text()
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_busy_session_refuses(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, active={"ses_1": {"type": "busy"}})
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "refusing to restart: 1 active OpenCode session(s)" in proc.stderr
    assert not ledger_path(home).exists()


def test_unreadable_active_sessions_refuses(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch, active_fail=True)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_malformed_active_sessions_refuses(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, active_garbage=True)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert not ledger_path(home).exists()


def test_missing_data_field_refuses(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, active_no_data=True)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert not ledger_path(home).exists()


def test_session_started_while_confirming_refuses(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch, active_rebusy=True)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "refusing to restart: 1 active OpenCode session(s)" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_no_running_server_proceeds(tmp_path, monkeypatch):
    prepare(
        tmp_path, monkeypatch, server_down=True, ps_eww="MUSE_API_KEY=x", pid_before=0
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    # Probes are gated on `service status`: a stopped server is never
    # `api`-probed, so the task cannot autostart it before the restart.
    assert not (tmp_path / "fixture" / "autostarted").exists()


def test_idle_session_does_not_block(tmp_path, monkeypatch):
    prepare(
        tmp_path,
        monkeypatch,
        active={"ses_1": {"type": "idle"}},
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr


def test_fnox_check_failure_stops_before_restart(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch, fnox_check_rc=1)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "fnox check failed for profile opencode-paid" in proc.stderr
    assert "exec" not in (calls / "fnox.calls").read_text()
    assert not ledger_path(home).exists()


def test_restart_failure_records_ledger(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, restart_fail=True)
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 7
    assert "OpenCode restart failed (exit 7)" in proc.stderr
    entry = last_ledger(home)
    assert entry["result"] == "restart-failed"
    assert entry["muse_key"] is False
    assert entry["info_ok"] is False


def test_restart_without_muse_key_fails_and_records(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, ps_eww="opencode 987654 ...")
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "did not inherit MUSE_API_KEY" in proc.stderr
    entry = last_ledger(home)
    assert entry["muse_key"] is False
    assert entry["info_ok"] is True
    assert entry["result"] == "muse-key-missing"


def test_muse_suffix_variable_is_not_a_key(tmp_path, monkeypatch):
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        ps_eww="opencode 987654 OLD_MUSE_API_KEY=not-a-real-secret",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "not-a-real-secret" not in proc.stdout + proc.stderr
    assert last_ledger(home)["result"] == "muse-key-missing"


def test_ledger_write_failure_is_a_warning(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, ledger_blocked=True, ps_eww="MUSE_API_KEY=x")
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "warning: could not append to" in proc.stderr


def test_unchanged_pid_times_out_and_records(tmp_path, monkeypatch):
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        pid_after="100",
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="1",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "did not produce a new server pid" in proc.stderr
    assert last_ledger(home)["result"] == "pid-unchanged"


def test_unreachable_info_times_out_and_records(tmp_path, monkeypatch):
    home, _ = prepare(tmp_path, monkeypatch, pid_after="", verify_timeout="1")
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "no answer from /api/info" in proc.stderr
    entry = last_ledger(home)
    assert entry["info_ok"] is False
    assert entry["result"] == "info-unavailable"


def test_hung_info_probe_is_bounded(tmp_path, monkeypatch):
    # The stub hangs every /api/info call, so the pre-restart baseline probe
    # is the one that must give up: bounded by the 1s budget, then the
    # baseline refusal fires before any restart is attempted.
    home, calls = prepare(tmp_path, monkeypatch, info_hang=True, verify_timeout="1")
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()
    assert time.monotonic() - started < 20


def test_fast_probe_does_not_wait_the_budget(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x", verify_timeout="60")
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - started < 60


def test_late_answer_gets_no_second_verification_budget(tmp_path, monkeypatch):
    # The first post-restart probe hangs past the 1s deadline; a fallback probe
    # must not spend a second budget and rescue the verification.
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        info_slow_once=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="1",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 1
    assert "no answer from /api/info" in proc.stderr
    entry = last_ledger(home)
    assert entry["pid_after"] == ""
    assert entry["info_ok"] is False
    assert entry["result"] == "info-unavailable"


def test_restart_dry_run_prints_exec_without_standalone(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch)
    proc = run_task({"restart": "true", "dry_run": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "exec --" in proc.stdout
    assert "service restart" in proc.stdout
    assert "--standalone" not in proc.stdout
    # Dry-run exits before any probe: the opencode stub is never invoked.
    opencode_calls = calls / "opencode.calls"
    assert not opencode_calls.exists() or opencode_calls.read_text() == ""
    assert not ledger_path(home).exists()


def test_restart_dry_run_with_stopped_server_never_probes(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch, server_down=True)
    proc = run_task({"restart": "true", "dry_run": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "service restart" in proc.stdout
    opencode_calls = calls / "opencode.calls"
    assert not opencode_calls.exists() or opencode_calls.read_text() == ""
    assert not (tmp_path / "fixture" / "autostarted").exists()
    assert not ledger_path(home).exists()


def test_zero_prefixed_timeout_is_decimal(tmp_path, monkeypatch):
    # Bash reads 08 as an invalid octal literal in arithmetic; the task must
    # normalize the validated timeout to decimal before any probe.
    prepare(
        tmp_path,
        monkeypatch,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="08",
    )
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr


def test_tui_dry_run_prints_proxy_run_with_standalone(tmp_path, monkeypatch):
    home, calls = prepare(tmp_path, monkeypatch)
    proc = run_task({"dry_run": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "proxy run --" in proc.stdout
    assert "--standalone" in proc.stdout
    assert "exec --" not in proc.stdout
    assert (calls / "fnox.calls").read_text().count("check --all --strict") == 1
    assert not ledger_path(home).exists()


def test_info_probe_ignoring_term_is_killed_within_budget(tmp_path, monkeypatch):
    # After SIGTERM at the deadline the probe must be escalated to SIGKILL after
    # a short grace, not waited on indefinitely. The stub ignores TERM (trap ''
    # TERM, inherited across exec) and sleeps 30s; the bounded probe must still
    # give up within budget + grace and, with the service registered but no
    # baseline pid, refuse before any restart.
    home, calls = prepare(
        tmp_path, monkeypatch, info_ignore_term=True, verify_timeout="1"
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert time.monotonic() - started < 10
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_hanging_service_status_is_bounded(tmp_path, monkeypatch):
    # Discovery (`service status`) is bounded too, so a hanging status command
    # cannot hang the drain forever; a discovery timeout is an unknown state
    # and the drain refuses.
    home, calls = prepare(
        tmp_path, monkeypatch, service_status_hang=True, verify_timeout="1"
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=12)
    assert time.monotonic() - started < 12
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_service_status_term_exit_is_still_a_timeout(tmp_path, monkeypatch):
    # A status command that hangs, catches the SIGTERM sent at the deadline and
    # exits 0 within the grace must still be reported as a timed-out discovery
    # (unknown state), not read as a positively stopped service.
    home, calls = prepare(
        tmp_path, monkeypatch, service_status_term_exit0=True, verify_timeout="1"
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=12)
    assert time.monotonic() - started < 12
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_registered_service_without_baseline_pid_refuses(tmp_path, monkeypatch):
    # A registered service whose /api/info fails leaves no baseline pid; any
    # later pid would look "new", so refuse before prompting or restarting
    # instead of recording an unchanged daemon as a restart.
    home, calls = prepare(tmp_path, monkeypatch, info_fail=True)
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_hanging_active_sessions_refuses_within_bound(tmp_path, monkeypatch):
    # The /api/session/active call is time-bounded; a hanging daemon is an
    # unknown drain state and must refuse (fail closed) within the bound
    # instead of hanging the drain forever.
    home, calls = prepare(tmp_path, monkeypatch, active_hang=True)
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=12)
    assert time.monotonic() - started < 12
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_stopped_status_with_live_registration_refuses(tmp_path, monkeypatch):
    # `service status` prints "stopped" both for "no registration" and for a
    # registered server whose health probe fails. The stub prints stopped+exit
    # 1 while service.json registers a live pid (this test process): the
    # no-URL result is NOT proof of idleness and the drain must refuse.
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        registered_stopped=True,
        registered_pid=os.getpid(),
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_stopped_status_with_dead_registration_counts_idle(tmp_path, monkeypatch):
    # Positive stopped proof: status prints stopped+exit 1 and service.json
    # registers a pid that no longer exists. No server can hold sessions, so
    # the restart proceeds (and revives the service).
    child = subprocess.Popen(["true"])
    child.wait()
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        registered_stopped=True,
        registered_pid=child.pid,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert "service restart" in (calls / "opencode.calls").read_text()
    entry = last_ledger(home)
    assert entry["pid_before"] == ""
    assert entry["pid_after"] == "987654"
    assert entry["result"] == "ok"


def test_corrupt_registration_refuses(tmp_path, monkeypatch):
    # A registration file exists but yields no pid: stopped cannot be proven
    # (upstream read() also maps corrupt -> no info -> "stopped"), so the
    # drain refuses instead of treating no-URL as idle.
    home, calls = prepare(
        tmp_path, monkeypatch, registered_stopped=True, registered_corrupt=True
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_post_restart_discovery_timeout_is_not_a_success(tmp_path, monkeypatch):
    # A restart whose post-restart discovery outlasts the verification budget is
    # never recorded as a success. The status stub sleeps 5 against a 1s budget,
    # so discovery is cut off at the deadline and the verification records
    # info-unavailable. (The stub used to sleep exactly the budget, which made
    # the verdict a race between `timeout 1` and `sleep 1`; a late /api/info
    # answer is covered by test_late_answer_gets_no_second_verification_budget.)
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        status_delay=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="1",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    assert proc.returncode == 1
    assert "no answer from /api/info" in proc.stderr
    entry = last_ledger(home)
    assert entry["result"] == "info-unavailable"
    assert entry["info_ok"] is False


def test_pid_changed_during_confirmation_refuses(tmp_path, monkeypatch):
    # The baseline captured before the prompt goes stale if another invocation
    # replaces the daemon while the prompt is open; the replacement pid would
    # then satisfy the new-pid check even though this invocation's restart
    # changed nothing. The recaptured baseline must refuse (exit 2) before any
    # restart is invoked. Stub: first /api/info 100, second 150.
    home, calls = prepare(
        tmp_path, monkeypatch, pid_before2="150", ps_eww="MUSE_API_KEY=x"
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "service pid changed during confirmation (100 -> 150)" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_recapture_empty_registered_refuses(tmp_path, monkeypatch):
    # The recaptured baseline gets the same empty validation as the original:
    # a registered service whose recapture yields no pid refuses exit 2
    # before restarting. Stub: first info 100, second {}.
    home, calls = prepare(
        tmp_path, monkeypatch, info_before2_empty=True, ps_eww="MUSE_API_KEY=x"
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_restart_lock_held_refuses(tmp_path, monkeypatch):
    # A second invocation must refuse quickly while another restart holds the
    # kernel lock, naming the lock, and must not steal it or invoke a restart.
    home, calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    holder, _path = hold_lock(home, tmp_path)
    try:
        started = time.monotonic()
        proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
        assert time.monotonic() - started < 10
        assert proc.returncode == 2
        assert "opencode-paid-restart.lock" in proc.stderr
        assert "service restart" not in (calls / "opencode.calls").read_text()
        assert not ledger_path(home).exists()
    finally:
        holder.kill()
        holder.wait(timeout=5)


def test_restart_lock_is_released_on_exit(tmp_path, monkeypatch):
    # The kernel releases the flock when the holder dies: after a normal run
    # the lock is free, and a stale lock file with a dead recorded pid cannot
    # block the next run (no reclaim guard is needed at all).
    home, _calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    path = lock_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("999999999\n")
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    holder, _ = hold_lock(home, tmp_path)
    holder.kill()
    holder.wait(timeout=5)


def test_muse_key_argv_token_is_not_env(tmp_path, monkeypatch):
    # `ps eww` appends the environment after argv with no delimiter, so a
    # MUSE_API_KEY=... argv token alone must not count as the key being in the
    # environment. The stub reports the same token as argv (ps -o command=)
    # and in eww output; only the env suffix after argv may match.
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        ps_eww="opencode serve MUSE_API_KEY=argv-fake",
        ps_command="opencode serve MUSE_API_KEY=argv-fake",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 1
    assert "did not inherit MUSE_API_KEY" in proc.stderr
    assert "argv-fake" not in proc.stdout + proc.stderr
    assert last_ledger(home)["result"] == "muse-key-missing"


def test_muse_key_env_after_argv_token_matches(tmp_path, monkeypatch):
    # Separation must not over-strip: a real env entry after an argv token
    # still counts.
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        ps_eww="opencode serve MUSE_API_KEY=argv-fake MUSE_API_KEY=env-real",
        ps_command="opencode serve MUSE_API_KEY=argv-fake",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert "argv-fake" not in proc.stdout + proc.stderr
    assert "env-real" not in proc.stdout + proc.stderr
    assert last_ledger(home)["result"] == "ok"


def test_muse_key_from_proc_environ(tmp_path, monkeypatch):
    # Linux preferred read: /proc/<pid>/environ exact entry. The ps stub
    # reports nothing, so success can only come from the environ file.
    # Skipped where /proc is absent (macOS), which uses the ps fallback.
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={"MUSE_API_KEY": "proc-secret", "PATH": os.environ.get("PATH", "")},
    )
    try:
        if not Path(f"/proc/{child.pid}/environ").exists():
            pytest.skip("no /proc/<pid>/environ on this platform")
        home, _ = prepare(
            tmp_path,
            monkeypatch,
            pid_after=str(child.pid),
            ps_eww="",
        )
        proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
        assert proc.returncode == 0, proc.stderr
        assert "proc-secret" not in proc.stdout + proc.stderr
        assert last_ledger(home)["result"] == "ok"
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_restart_invoked_immediately_after_final_drain(tmp_path, monkeypatch):
    # OpenCode has no server-side drain/pause-new-sessions operation, so the
    # window between the final drain check and the restart invocation must be
    # structurally minimized: the restart is the very next opencode call after
    # the final drain's /api/session/active probe, with no intervening probe.
    _home, calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    opencode_calls = (calls / "opencode.calls").read_text().splitlines()
    assert opencode_calls.count("service restart") == 1
    idx = opencode_calls.index("service restart")
    assert idx > 0
    assert opencode_calls[idx - 1].endswith("api get /api/session/active")


def test_drain_best_effort_is_documented(tmp_path, monkeypatch):
    # The drain is best-effort, not a guarantee. Both the task and the
    # harness-config docs must say so (and that operators must not start
    # sessions during a restart), and the old overclaim must be gone.
    task_text = TASK.read_text()
    docs_text = (ROOT / "docs" / "harness-config.md").read_text()

    # Phrases may wrap across comment/prose lines; flatten before checking.
    def flattened(text: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"\n# ?", "\n", text))

    for text in (task_text, docs_text):
        flat = flattened(text)
        assert "best-effort" in flat
        assert "must not start new sessions during a restart" in flat
        assert "no server-side drain" in flat
    assert "positively confirms no running session" not in task_text
    assert "confirms no running session" not in task_text


def test_hanging_restart_times_out_records_and_releases_lock(tmp_path, monkeypatch):
    # The restart is bounded (TERM -> grace -> KILL -> reap); a timeout records
    # restart-timeout, exits 124, the timed-out child is gone, and the lock is
    # free for an immediate second invocation.
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        restart_hang=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="2",
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    elapsed = time.monotonic() - started
    assert elapsed < 15
    assert proc.returncode == 124, proc.stderr
    assert "restart timed out" in proc.stderr
    entry = last_ledger(home)
    assert entry["result"] == "restart-timeout"
    assert entry["muse_key"] is False
    assert entry["info_ok"] is False
    assert entry["pid_before"] == "100"
    assert entry["pid_after"] == ""
    # The TERM-ignoring child was KILLed and reaped before lock release.
    stub_pid = int((tmp_path / "fixture" / "restart_stub_pid").read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(stub_pid, 0)
    # Lock released: an immediate second invocation can acquire it and
    # complete a normal restart.
    monkeypatch.setenv("RESTART_HANG", "0")
    proc2 = run_task({"restart": "true", "yes": "true"})
    assert proc2.returncode == 0, proc2.stderr
    lines = ledger_path(home).read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["result"] == "restart-timeout"
    assert json.loads(lines[1])["result"] == "ok"


def test_hanging_fnox_check_is_bounded(tmp_path, monkeypatch):
    # The pre-flight `fnox check` is bounded too: a hung check must fail
    # within the verify budget instead of hanging forever.
    home, calls = prepare(
        tmp_path, monkeypatch, fnox_check_hang=True, verify_timeout="1"
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    assert time.monotonic() - started < 15
    assert proc.returncode == 124, proc.stderr
    assert "fnox check timed out" in proc.stderr
    opencode_calls = calls / "opencode.calls"
    assert not opencode_calls.exists() or opencode_calls.read_text() == ""
    assert not ledger_path(home).exists()


def test_muse_key_argv_token_unidentifiable_prefix_no_match(tmp_path, monkeypatch):
    # When the separately sampled argv string is absent from the `ps eww`
    # output, a whole-output fallback would match a MUSE_API_KEY
    # appendage-like argv token as if it were environment. The argv is
    # unidentifiable here, so verification must fail closed.
    home, _ = prepare(
        tmp_path,
        monkeypatch,
        ps_eww="opencode serve MUSE_API_KEY=argv-fake",
        ps_command="unrelated argv prefix",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 1
    assert "did not inherit MUSE_API_KEY" in proc.stderr
    assert "argv-fake" not in proc.stdout + proc.stderr
    assert last_ledger(home)["result"] == "muse-key-missing"


def test_hanging_ps_fails_closed_within_bound(tmp_path, monkeypatch):
    # Both ps probes in muse_key_for are bounded; a hung ps fails closed
    # (muse-key-missing) within the bound, never hangs.
    home, _ = prepare(tmp_path, monkeypatch, ps_hang=True, ps_eww="MUSE_API_KEY=x")
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    assert time.monotonic() - started < 15
    assert proc.returncode == 1
    assert "did not inherit MUSE_API_KEY" in proc.stderr
    assert last_ledger(home)["result"] == "muse-key-missing"


def test_fifo_registration_refuses_without_blocking(tmp_path, monkeypatch):
    # A non-regular registration file would block jq's open; it is treated as
    # unknown (fail closed) instead.
    home, calls = prepare(
        tmp_path, monkeypatch, registered_stopped=True, registered_fifo=True
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_eof_on_confirmation_prompt_cancels(tmp_path, monkeypatch):
    # EOF on the confirmation read cancels (rc1) before any restart; the
    # prompt runs before the lock is acquired, so nothing is held while
    # waiting for an operator.
    home, calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    proc = run_task({"restart": "true"}, timeout=10, input="")
    assert proc.returncode == 1
    assert "restart cancelled" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()
    assert not lock_path(home).exists()


def test_restart_timeout_kills_spawned_descendants(tmp_path, monkeypatch):
    # Real `fnox exec` spawns its command as a child (fnox forwards TERM but a
    # TERM-ignoring command survives a KILL of fnox alone). With a spawn-mode
    # fnox stub and a TERM-ignoring restart stub, the timeout must kill the
    # whole process group, not just fnox.
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        restart_hang=True,
        fnox_spawn=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="1",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    assert proc.returncode == 124, proc.stderr
    assert last_ledger(home)["result"] == "restart-timeout"
    for pid_file in ("restart_stub_pid", "fnox_child_pid"):
        stub_pid = int((tmp_path / "fixture" / pid_file).read_text().strip())
        with pytest.raises(ProcessLookupError):
            os.kill(stub_pid, 0)


def test_interrupt_kills_bounded_restart_before_releasing_lock(tmp_path, monkeypatch):
    # The restart runs as a background job, so the INT trap fires immediately
    # instead of after a foreground child. The handler must TERM/KILL and reap
    # the restart's process group (TERM is ignored by this stub, so KILL after
    # the grace) before the lock is released; the child must not outlive the task.
    # The interrupt is a terminal-style group SIGINT (Ctrl-C): flock_exec forwards
    # the signal it receives to the task holding the lock.
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        restart_hang=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="30",
    )
    env = os.environ.copy()
    env.update({"usage_restart": "true", "usage_yes": "true"})
    proc = subprocess.Popen(
        ["bash", str(TASK)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        pid_file = tmp_path / "fixture" / "restart_stub_pid"
        deadline = time.monotonic() + 30
        while not pid_file.exists():
            assert time.monotonic() < deadline, "restart stub never started"
            if proc.poll() is not None:
                raise AssertionError(f"task exited early rc={proc.returncode}")
            time.sleep(0.05)
        stub_pid = int(pid_file.read_text().strip())
        os.killpg(proc.pid, signal.SIGINT)
        # A terminal Ctrl-C reaches the task twice: directly (it is in the foreground group) and
        # forwarded by flock_exec. The second one lands while the handler waits out the KILL grace
        # (the stub ignores TERM); it must not abort the handler before the group is killed. Sent
        # inside that window on purpose, so the test does not depend on machine load for the race.
        time.sleep(0.3)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 130, err
    assert_gone(stub_pid)
    assert not ledger_path(home).exists()


def test_restart_timeout_spares_detached_grandchild(tmp_path, monkeypatch):
    # Descendants in a different process group (a setsid-detached daemon such
    # as Node detached:true) must survive the timeout's group kill; same-group
    # spawned children do not (see test_restart_timeout_kills_spawned_descendants).
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        restart_hang=True,
        detached_gc=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="1",
    )
    gc_pid = None
    try:
        proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
        assert proc.returncode == 124, proc.stderr
        assert last_ledger(home)["result"] == "restart-timeout"
        stub_pid = int((tmp_path / "fixture" / "restart_stub_pid").read_text().strip())
        with pytest.raises(ProcessLookupError):
            os.kill(stub_pid, 0)
        gc_pid = int((tmp_path / "fixture" / "detached_gc_pid").read_text().strip())
        os.kill(gc_pid, 0)  # must still be alive (any exception fails)
    finally:
        if gc_pid is None:
            pid_file = tmp_path / "fixture" / "detached_gc_pid"
            if pid_file.exists():
                gc_pid = int(pid_file.read_text().strip())
        if gc_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(gc_pid, signal.SIGKILL)


def test_group_interrupt_kills_subshell_probe(tmp_path, monkeypatch):
    # Drain/info probes run inside $(...) subshells under a group SIGINT
    # (Ctrl-C). Each probe is wrapped in `timeout`, which enforces its own
    # deadline, so even where the signal cannot reach the probe's process group
    # (GNU timeout setpgid's itself) the orphaned probe dies within its 5s bound:
    # the portable guarantee is boundedness, not instant death. The stub is
    # asserted gone after the task exits, not before its budget.
    _home, _calls = prepare(
        tmp_path,
        monkeypatch,
        active_hang=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="30",
    )
    env = os.environ.copy()
    env.update({"usage_restart": "true", "usage_yes": "true"})
    proc = subprocess.Popen(
        ["bash", str(TASK)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    stub_pid = None
    try:
        pid_file = tmp_path / "fixture" / "active_stub_pid"
        deadline = time.monotonic() + 10
        while not pid_file.exists():
            assert time.monotonic() < deadline, "active stub never started"
            if proc.poll() is not None:
                raise AssertionError(f"task exited early rc={proc.returncode}")
            time.sleep(0.05)
        stub_pid = int(pid_file.read_text().strip())
        os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if stub_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(stub_pid, signal.SIGKILL)
    assert proc.returncode == 130, err
    with pytest.raises(ProcessLookupError):
        os.kill(stub_pid, 0)


# ---------------------------------------------------------------------------
# Supervised mode: the pitchfork daemon owns the server (config.toml)
# ---------------------------------------------------------------------------


def test_supervised_dry_run_prints_pitchfork_restart(tmp_path, monkeypatch):
    _home, calls = prepare(tmp_path, monkeypatch, supervised=True)
    proc = run_task({"restart": "true", "dry_run": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "pitchfork restart opencode" in proc.stdout
    assert "service restart" not in proc.stdout
    opencode_calls = calls / "opencode.calls"
    assert not opencode_calls.exists() or opencode_calls.read_text() == ""


def test_supervised_restart_success(tmp_path, monkeypatch):
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        registered_stopped=True,
        ps_eww="MUSE_API_KEY=proxy-placeholder",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 0, proc.stderr
    opencode_calls = (calls / "opencode.calls").read_text()
    # Every server probe went through --server against the supervised URL.
    assert "--server http://127.0.0.1:49375 api get /api/info" in opencode_calls
    assert "restart opencode" in (calls / "pitchfork.calls").read_text()
    assert "service restart" not in opencode_calls
    # The client password came from the 0600 password file, never printed.
    assert "password=set" in (calls / "opencode.password").read_text()
    assert "fixture-password" not in proc.stdout + proc.stderr
    entry = last_ledger(home)
    assert entry["env_mode"] == "proxy"
    assert entry["result"] == "ok"
    assert entry["muse_key"] is True


def test_supervised_tui_connects_to_server(tmp_path, monkeypatch):
    _home, calls = prepare(tmp_path, monkeypatch, supervised=True)
    proc = run_task({"dry_run": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "--server http://127.0.0.1:49375" in proc.stdout
    assert "proxy run" not in proc.stdout
    assert "password=set" in (calls / "opencode.password").read_text()


def test_resume_requires_the_supervised_server(tmp_path, monkeypatch):
    _home, _calls = prepare(tmp_path, monkeypatch, supervised=True)
    flags = {"dry_run": "true", "session": "ses_saved"}
    proc = run_task(flags)
    assert proc.returncode == 0
    assert "--server http://127.0.0.1:49375 --session ses_saved" in proc.stdout
    assert run_task({**flags, "restart": "true"}).returncode == 2
    monkeypatch.setenv("INFO_FAIL", "1")
    proc = run_task(flags)
    assert proc.returncode != 0
    assert "standalone" not in proc.stdout


def test_supervised_tui_without_password_falls_back_to_standalone(
    tmp_path, monkeypatch
):
    _home, _calls = prepare(tmp_path, monkeypatch, supervised=True, password_file=False)
    proc = run_task({"dry_run": "true"})
    assert proc.returncode == 0, proc.stderr
    assert "proxy run --" in proc.stdout
    assert "--standalone" in proc.stdout


def test_supervised_migrates_running_managed_service(tmp_path, monkeypatch):
    # The CLI-managed service is still running when the supervised daemon takes
    # over: it is drained and stopped before the pitchfork restart, never left
    # to compete for the same clients.
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 0, proc.stderr
    opencode_calls = (calls / "opencode.calls").read_text().splitlines()
    assert "service stop" in opencode_calls
    order = (calls / "order").read_text().splitlines()
    assert order.index("service stop") < order.index("restart opencode")
    assert (tmp_path / "fixture" / "service_stopped").exists()
    assert "restart opencode" in (calls / "pitchfork.calls").read_text()
    assert "stopped the CLI-managed service" in proc.stdout
    assert last_ledger(home)["result"] == "ok"


def test_supervised_running_without_password_refuses(tmp_path, monkeypatch):
    # The daemon is up but its password file is gone: /api/info is unreadable,
    # and a running daemon is not a stopped one - fail closed.
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        password_file=False,
        registered_stopped=True,
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 2
    assert "supervised server is 'running' but /api/info gave no pid" in proc.stderr
    assert "restart opencode" not in (calls / "pitchfork.calls").read_text()
    assert not ledger_path(home).exists()


def test_supervised_running_session_refuses(tmp_path, monkeypatch):
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        registered_stopped=True,
        active={"ses_1": {"type": "running"}},
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 2
    assert "refusing to restart: 1 active OpenCode session(s)" in proc.stderr
    assert "restart opencode" not in (calls / "pitchfork.calls").read_text()
    assert not ledger_path(home).exists()


def test_supervised_stopped_daemon_proceeds_without_baseline(tmp_path, monkeypatch):
    _home, calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        server_down=True,
        pitchfork_status="stopped",
        registered_stopped=True,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 0, proc.stderr
    assert "restart opencode" in (calls / "pitchfork.calls").read_text()


def test_supervised_restart_failure_records(tmp_path, monkeypatch):
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        registered_stopped=True,
        pitchfork_restart_rc=3,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=20)
    assert proc.returncode == 3
    assert last_ledger(home)["result"] == "restart-failed"


def test_supervised_first_start_reads_password_created_by_daemon(tmp_path, monkeypatch):
    # The daemon was stopped and no password file existed: the restarted daemon
    # creates it, and the task must re-read it before verifying. Otherwise every
    # /api/info probe would be unauthorized and a good restart would record
    # info-unavailable (the server stub enforces the password here).
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        supervised=True,
        password_file=False,
        server_down=True,
        pitchfork_status="stopped",
        registered_stopped=True,
        ps_eww="MUSE_API_KEY=x",
    )
    monkeypatch.setenv("PITCHFORK_CREATES_PASSWORD", "1")
    proc = run_task({"restart": "true", "yes": "true"}, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert last_ledger(home)["result"] == "ok"
