"""Drive the opencode:paid task with stub fnox/opencode/ps: never restarts a real server."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "unix/home/.config/mise/tasks/opencode/paid"

OPENCODE_STUB = """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >>"${CALLS}/opencode.calls"
case "$*" in
"service status")
	if [[ ${SERVICE_STATUS_HANG:-0} == 1 ]]; then exec sleep 30; fi
	if [[ ${SERVICE_STATUS_TERM_EXIT0:-0} == 1 ]]; then trap 'exit 0' TERM; sleep 30 & wait $!; exit 0; fi
	if [[ ${STATUS_DELAY:-0} == 1 && -f ${FIXTURE}/restarted ]]; then sleep 1; printf 'http://127.0.0.1:1\\n'; exit 0; fi
	if [[ -f ${FIXTURE}/restarted ]]; then printf 'http://127.0.0.1:1\\n'; exit 0; fi
	if [[ ${REGISTERED_STOPPED:-0} == 1 ]]; then printf 'stopped\\n'; exit 1; fi
	if [[ ${SERVER_DOWN:-0} == 1 ]]; then printf 'not running\\n'; exit 1; fi
	printf 'http://127.0.0.1:1\\n'
	;;
"api get /api/session/active")
	if [[ ${ACTIVE_HANG:-0} == 1 ]]; then printf '%s\\n' "$$" >"${FIXTURE}/active_stub_pid"; exec sleep 30; fi
	if [[ ${SERVER_DOWN:-0} == 1 && ! -f ${FIXTURE}/restarted ]]; then touch "${FIXTURE}/autostarted"; fi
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
		touch "${FIXTURE}/autostarted"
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
if [[ $* == *"pgid="* ]]; then
	# kill_tree reads process-group ids; answer from the real ps (the
	# task's pgid filter is meaningless against stub garbage, and the
	# hang simulation below targets only the muse_key_for probes).
	if [[ -x /bin/ps ]]; then exec /bin/ps "$@"; fi
	exec /usr/bin/ps "$@"
fi
if [[ ${PS_HANG:-0} == 1 ]]; then exec sleep 30; fi
if [[ $* == *"command="* ]]; then
	printf '%s\\n' "${PS_COMMAND:-}"
else
	printf '%s\\n' "${PS_EWW:-}"
fi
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
    lock_holder_pid: int | None = None,
    lock_reclaim_held: bool = False,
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
) -> tuple[Path, Path]:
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
    for name, body in (("fnox", FNOX_STUB), ("ps", PS_STUB)):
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
        # task warns; the state directory (and restart lock inside it) stays
        # usable, which the lock acquisition relies on.
        blocked = (
            home
            / ".local"
            / "state"
            / "dotfiles-v2"
            / "opencode-launch"
            / "launches.jsonl"
        )
        blocked.mkdir(parents=True)
    if lock_holder_pid is not None:
        lock_dir = restart_lock_path(home)
        lock_dir.mkdir(parents=True)
        (lock_dir / "pid").write_text(f"{lock_holder_pid}\n")
    if lock_reclaim_held:
        reclaim_dir = restart_lock_path(home).parent / "restart.lock.reclaim"
        reclaim_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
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


def restart_lock_path(home: Path) -> Path:
    return (
        home / ".local" / "state" / "dotfiles-v2" / "opencode-launch" / "restart.lock"
    )


def ledger_path(home: Path) -> Path:
    return (
        home / ".local" / "state" / "dotfiles-v2" / "opencode-launch" / "launches.jsonl"
    )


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
    assert "opencode service restart failed (exit 7)" in proc.stderr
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
    # is the one that must give up: bounded by the 1s budget, then the F2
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
    prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x", verify_timeout="5")
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"})
    assert proc.returncode == 0, proc.stderr
    assert time.monotonic() - started < 5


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
    # OpenAI F1: after SIGTERM at the deadline the probe must be escalated to
    # SIGKILL after a short grace, not waited on indefinitely. The stub
    # ignores TERM (trap '' TERM, inherited across exec) and sleeps 30s; the
    # bounded probe must still give up within budget + grace and, with the
    # service registered but no baseline pid, refuse before any restart.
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
    # OpenAI F1: discovery (`service status`) is inside the same deadline as
    # the probe it gates, so a hanging status command cannot hang the drain
    # forever; a discovery timeout is an unknown state and the drain refuses.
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
    # Stage 1 round 10 F12: a status command that hangs, catches the SIGTERM
    # run_bounded sends at the deadline and exits 0 within the grace must
    # still be reported as a timed-out discovery (unknown state), not read
    # as a positively stopped service that lets the drain pass with 0.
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
    # OpenAI F2: a registered service whose /api/info fails leaves no baseline
    # pid; any later pid would look "new", so refuse before prompting or
    # restarting instead of recording an unchanged daemon as a restart.
    home, calls = prepare(tmp_path, monkeypatch, info_fail=True)
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_hanging_active_sessions_refuses_within_bound(tmp_path, monkeypatch):
    # OpenAI F3: the /api/session/active call is time-bounded; a hanging
    # daemon is an unknown drain state and must refuse (fail closed) within
    # the bound instead of hanging the drain forever. The test itself is
    # time-bounded via the subprocess timeout.
    home, calls = prepare(tmp_path, monkeypatch, active_hang=True)
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=12)
    assert time.monotonic() - started < 12
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_stopped_status_with_live_registration_refuses(tmp_path, monkeypatch):
    # CodeRabbit Major 4878713686: upstream `service status` prints
    # "stopped" both for "no registration" and for a registered server
    # whose health probe fails (Service.discover returns undefined unless
    # the registered service is ready). The stub prints stopped+exit 1
    # while service.json registers a live pid (this test process): the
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
    # Positive stopped proof preserved: status prints stopped+exit 1 and
    # service.json registers a pid that no longer exists. No server can
    # hold sessions, so the restart proceeds (and revives the service).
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
    # A registration file exists but yields no pid: stopped cannot be
    # proven (upstream read() also maps corrupt -> no info -> "stopped"),
    # so the drain refuses instead of treating no-URL as idle.
    home, calls = prepare(
        tmp_path, monkeypatch, registered_stopped=True, registered_corrupt=True
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_late_pid_after_deadline_is_not_accepted(tmp_path, monkeypatch):
    # CodeRabbit Minor 4878713664: a new pid first observed after the
    # verification deadline must not be accepted as a successful restart.
    # Here post-restart discovery takes a real 1s (status stub sleeps 1),
    # so with a 1s budget the fast info answer carrying the new pid lands
    # at/after the wait deadline; the wait must time out as
    # info-unavailable even though a pid was eventually seen.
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
    # OpenAI F1 on f55219a2 (comment 7600667847): the baseline captured
    # before the prompt goes stale if another invocation replaces the
    # daemon while the prompt is open; the replacement pid would then
    # satisfy the new-pid check even though this invocation's restart
    # changed nothing. The recaptured baseline must refuse (exit 2)
    # before any restart is invoked. Stub: first /api/info 100, second 150.
    home, calls = prepare(
        tmp_path, monkeypatch, pid_before2="150", ps_eww="MUSE_API_KEY=x"
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "service pid changed during confirmation (100 -> 150)" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_recapture_empty_registered_refuses(tmp_path, monkeypatch):
    # OpenAI F1: the recaptured baseline gets the same empty validation as
    # the original: a registered service (status prints a URL) whose
    # recapture yields no pid refuses exit 2 before restarting, instead
    # of letting any later pid look "new". Stub: first info 100, second {}.
    home, calls = prepare(
        tmp_path, monkeypatch, info_before2_empty=True, ps_eww="MUSE_API_KEY=x"
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "no baseline pid" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_restart_lock_held_by_live_pid_refuses(tmp_path, monkeypatch):
    # OpenAI F1 serialization: a second invocation must refuse quickly
    # while another restart holds the lock, naming the lock path and
    # holder pid, and must not steal the lock or invoke a restart.
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        lock_holder_pid=os.getpid(),
        ps_eww="MUSE_API_KEY=x",
    )
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert time.monotonic() - started < 10
    assert proc.returncode == 2
    assert "restart.lock" in proc.stderr
    assert str(os.getpid()) in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()
    assert (restart_lock_path(home) / "pid").read_text().strip() == str(os.getpid())


def test_restart_lock_stale_is_reclaimed_and_cleaned(tmp_path, monkeypatch):
    # A lock whose recorded holder pid is dead is reclaimed atomically;
    # the restart proceeds and the lock is released on exit.
    child = subprocess.Popen(["true"])
    child.wait()
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        lock_holder_pid=child.pid,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    assert "service restart" in (calls / "opencode.calls").read_text()
    assert last_ledger(home)["result"] == "ok"
    assert not restart_lock_path(home).exists()
    assert not (restart_lock_path(home).parent / "restart.lock.reclaim").exists()


def test_restart_lock_reclaim_held_refuses_without_touching_lock(tmp_path, monkeypatch):
    # Stage 1 round 14 F16: stale reclaim must be serialized by its own
    # atomic guard. With the guard held elsewhere, this invocation
    # refuses (exit 2) instead of renaming the lock path aside — the
    # rename could move a live lock a racing reclaimer just took. The
    # dead lock and the guard are left exactly as placed.
    child = subprocess.Popen(["true"])
    child.wait()
    home, calls = prepare(
        tmp_path,
        monkeypatch,
        lock_holder_pid=child.pid,
        lock_reclaim_held=True,
        ps_eww="MUSE_API_KEY=x",
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "restart.lock" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()
    assert (restart_lock_path(home) / "pid").read_text().strip() == str(child.pid)
    assert (restart_lock_path(home).parent / "restart.lock.reclaim").exists()


def test_muse_key_argv_token_is_not_env(tmp_path, monkeypatch):
    # OpenAI F2 low on f55219a2: `ps eww` appends the environment after
    # argv with no delimiter, so a MUSE_API_KEY=... argv token alone must
    # not count as the key being in the environment. The stub reports
    # the same token as argv (ps -o command=) and in eww output; only the
    # env suffix after argv may match, and there is none.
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
    # Separation must not over-strip: a real env entry after an argv
    # token still counts.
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
    # Skipped where /proc is absent (macOS), which uses the ps fallback
    # covered above.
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
    # OpenAI F1 on 278a4166 (TOCTOU drain->restart): OpenCode has no
    # server-side drain/pause-new-sessions operation, so the window
    # between the final drain check and the restart invocation must be
    # structurally minimized: in the stub call log the restart is the
    # very next opencode call after the final drain's
    # /api/session/active probe, with no intervening probe.
    _home, calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 0, proc.stderr
    opencode_calls = (calls / "opencode.calls").read_text().splitlines()
    assert opencode_calls.count("service restart") == 1
    idx = opencode_calls.index("service restart")
    assert idx > 0
    assert opencode_calls[idx - 1] == "api get /api/session/active"


def test_drain_best_effort_is_documented(tmp_path, monkeypatch):
    # OpenAI F1: the drain is best-effort, not a guarantee. Both the task
    # and the harness-config docs must say so (and that operators must
    # not start sessions during a restart), and the old "positively
    # confirms no running session" overclaim must be gone.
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
    # OpenAI F2 on 278a4166: the restart itself was unbounded, so a hung
    # fnox/opencode client held the restart lock forever and never
    # reached verification or the ledger. The restart is now bounded by
    # verify_timeout (TERM -> grace -> KILL -> reap); a timeout records
    # restart-timeout, exits 124, the timed-out child is gone, and the
    # lock is free for an immediate second invocation.
    home, _calls = prepare(
        tmp_path,
        monkeypatch,
        restart_hang=True,
        ps_eww="MUSE_API_KEY=x",
        # 2 (not 1) so the second invocation's 1s-class probes are not
        # starved by parallel-suite load; bound is still ~2s + grace.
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
    assert not restart_lock_path(home).exists()
    # Lock released: an immediate second invocation can acquire it and
    # complete a normal restart.
    monkeypatch.setenv("RESTART_HANG", "0")
    proc2 = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc2.returncode == 0, proc2.stderr
    lines = ledger_path(home).read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["result"] == "restart-timeout"
    assert json.loads(lines[1])["result"] == "ok"


def test_hanging_fnox_check_is_bounded(tmp_path, monkeypatch):
    # Self-sweep same class as F2: the pre-flight `fnox check` was the
    # other unbounded external command in the task. A hung check must
    # fail within the verify budget instead of hanging forever.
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
    # OpenAI F3 on 278a4166: when the separately sampled argv string is
    # absent from the `ps eww` output, the old whole-output fallback
    # matched a MUSE_API_KEY appendage-like argv token as if it were
    # environment. The argv is unidentifiable here, so verification must
    # fail closed (muse-key-missing) — the old code recorded ok.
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
    # Self-sweep: both ps probes in muse_key_for are bounded; a hung ps
    # fails closed (muse-key-missing) within the bound, never hangs.
    home, _ = prepare(tmp_path, monkeypatch, ps_hang=True, ps_eww="MUSE_API_KEY=x")
    started = time.monotonic()
    proc = run_task({"restart": "true", "yes": "true"}, timeout=15)
    assert time.monotonic() - started < 15
    assert proc.returncode == 1
    assert "did not inherit MUSE_API_KEY" in proc.stderr
    assert last_ledger(home)["result"] == "muse-key-missing"


def test_fifo_registration_refuses_without_blocking(tmp_path, monkeypatch):
    # Self-sweep: a non-regular registration file would block jq's open;
    # it is treated as unknown (fail closed) instead.
    home, calls = prepare(
        tmp_path, monkeypatch, registered_stopped=True, registered_fifo=True
    )
    proc = run_task({"restart": "true", "yes": "true"}, timeout=10)
    assert proc.returncode == 2
    assert "cannot read active sessions" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()


def test_eof_on_confirmation_prompt_cancels(tmp_path, monkeypatch):
    # Self-sweep: EOF on the confirmation read cancels (rc1) before any
    # restart; the prompt runs before the lock is acquired, so nothing
    # is held while waiting for an operator.
    home, calls = prepare(tmp_path, monkeypatch, ps_eww="MUSE_API_KEY=x")
    proc = run_task({"restart": "true"}, timeout=10, input="")
    assert proc.returncode == 1
    assert "restart cancelled" in proc.stderr
    assert "service restart" not in (calls / "opencode.calls").read_text()
    assert not ledger_path(home).exists()
    assert not restart_lock_path(home).exists()


def test_restart_timeout_kills_spawned_descendants(tmp_path, monkeypatch):
    # Stage 1 round 16 F18: real `fnox exec` spawns its command as a
    # child (verified live: sleep pid != fnox pid; fnox forwards TERM
    # but a TERM-ignoring command survives a KILL of fnox alone). With
    # a spawn-mode fnox stub and a TERM-ignoring restart stub, the
    # timeout must kill the whole descendant tree, not just fnox.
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
    assert not restart_lock_path(home).exists()


def test_interrupt_kills_bounded_restart_before_releasing_lock(tmp_path, monkeypatch):
    # Stage 1 round 16 F17: run_bounded backgrounds the restart, so the
    # INT trap fires immediately instead of after a foreground child.
    # The handler must TERM/KILL and reap the bounded child (TERM is
    # ignored by this stub, so KILL after the grace) before the EXIT
    # trap releases the lock; the child must not outlive the task.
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
    )
    try:
        pid_file = tmp_path / "fixture" / "restart_stub_pid"
        deadline = time.monotonic() + 10
        while not pid_file.exists():
            assert time.monotonic() < deadline, "restart stub never started"
            if proc.poll() is not None:
                raise AssertionError(f"task exited early rc={proc.returncode}")
            time.sleep(0.05)
        stub_pid = int(pid_file.read_text().strip())
        proc.send_signal(signal.SIGINT)
        _out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 130, err
    with pytest.raises(ProcessLookupError):
        os.kill(stub_pid, 0)
    assert not restart_lock_path(home).exists()
    assert not ledger_path(home).exists()


def test_restart_timeout_spares_detached_grandchild(tmp_path, monkeypatch):
    # Stage 1 round 17 F21: descendants in a different process group
    # (a setsid-detached daemon such as Node detached:true) must
    # survive the timeout tree-kill; same-group spawned children do
    # not (see test_restart_timeout_kills_spawned_descendants).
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
    # Stage 1 round 18 F24: drain/info probes run inside $(...)
    # subshells, which reset caught traps; on a group SIGINT (Ctrl-C)
    # the subshell dies and its backgrounded probe (SIGINT ignored,
    # deadline loop gone) would be orphaned unbounded. The bounded
    # child pid is published to a file so the main shell's handler
    # can kill the probe's tree even after reparenting.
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


def test_interrupt_ignores_foreign_pidfile(tmp_path, monkeypatch):
    # Stage 1 round 19 F25: the bounded-child pidfile is per-invocation
    # (bounded-child.$$.pid), never the shared per-user name. A stale
    # shared file naming an unrelated process must not cause this
    # run's interrupt handler to kill it, and this run's own pidfile
    # is removed on exit.
    _home, _calls = prepare(
        tmp_path,
        monkeypatch,
        active_hang=True,
        ps_eww="MUSE_API_KEY=x",
        verify_timeout="30",
    )
    innocent = subprocess.Popen(["sleep", "30"])
    stub_pid = None
    try:
        state_dir = (
            tmp_path / "home" / ".local" / "state" / "dotfiles-v2" / "opencode-launch"
        )
        state_dir.mkdir(parents=True, exist_ok=True)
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
            pid_file = tmp_path / "fixture" / "active_stub_pid"
            deadline = time.monotonic() + 10
            while not pid_file.exists():
                assert time.monotonic() < deadline, "active stub never started"
                if proc.poll() is not None:
                    raise AssertionError(f"task exited early rc={proc.returncode}")
                time.sleep(0.05)
            stub_pid = int(pid_file.read_text().strip())
            # Simulate a concurrent run B publishing to the shared
            # per-user pidfile while A's probe is running: writing
            # the innocent pid there is what B's publication would do.
            (state_dir / "bounded-child.pid").write_text(f"{innocent.pid}\n")
            os.killpg(proc.pid, signal.SIGINT)
            _out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        assert proc.returncode == 130, err
        # poll() reaps zombies: innocent is this process's child, so
        # kill(pid, 0) alone would not notice its death.
        assert innocent.poll() is None  # still alive: foreign pidfile ignored
        assert list(state_dir.glob("bounded-child.*.pid")) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            innocent.kill()
        innocent.wait(timeout=5)
        if stub_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(stub_pid, signal.SIGKILL)
