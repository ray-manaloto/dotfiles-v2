"""Exercise the gha-slot stop path (run loop and round cleanup) with local stubs."""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets/pc"
LAUNCHER = ASSETS / "gha-slot"
UNIT = ASSETS / "gha-slot@.service"


def _slice(start_marker: str, end_marker: str) -> str:
    source = LAUNCHER.read_text()
    start = source.index(start_marker)
    return source[start : source.index(end_marker, start) + len(end_marker)]


def _once() -> str:
    return _slice("once() {", "\n}\n\ntest_run()")[: -len("\n\ntest_run()")]


def _wait_for(path: Path, text: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and text in path.read_text():
            return
        time.sleep(0.05)
    pytest.fail(f"{text!r} never appeared in {path}")


def _number(pattern: str, text: str) -> int:
    match = re.search(pattern, text, re.M)
    assert match is not None, pattern
    return int(match.group(1))


def test_unit_signals_only_the_run_loop_and_leaves_time_to_drain() -> None:
    unit = UNIT.read_text()
    timeout = _number(r"^TimeoutStopSec=(\d+)$", unit)
    drain = _number(
        r"^DRAIN_SECONDS=\$\{GHA_SLOT_DRAIN_SECONDS:-(\d+)\}$", LAUNCHER.read_text()
    )

    assert re.search(r"^KillMode=mixed$", unit, re.M)
    assert timeout >= drain + 120


def test_run_loop_lets_the_round_finish_its_cleanup_after_a_double_sigterm(
    tmp_path: Path,
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise the run loop")
    log = tmp_path / "round.log"
    round_stub = tmp_path / "round"
    round_stub.write_text(
        f"""#!{bash}
# Write the readiness marker only after the trap, so seeing "started" means the handler is installed.
trap 'echo term >> {log}; sleep 1; echo cleaned >> {log}; exit 143' TERM
echo started >> {log}
while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.1; done
kill $PPID  # pytest is gone: stop the run loop too, or it starts the next round
"""
    )
    round_stub.chmod(0o755)
    loop = _slice("  run)\n", "    esac ;;\n").removeprefix("  run)\n")
    loop = loop.removesuffix(" ;;\n") + "\n"
    script = f"set -euo pipefail\nset -- run demo\nSELF={round_stub}\n{loop}"
    proc = subprocess.Popen(
        [bash, "-c", script], stderr=subprocess.PIPE, text=True, cwd=tmp_path
    )
    _wait_for(log, "started")
    proc.terminate()
    time.sleep(0.2)
    proc.terminate()  # systemd's second SIGTERM must not cut the round short
    assert proc.wait(timeout=20) == 143
    assert log.read_text().splitlines() == ["started", "term", "cleaned"]


def _run_round(
    tmp_path: Path,
    *,
    runner_busy: bool,
    stop: bool = True,
    drain_expires: bool = False,
    busy_until_removed: bool = False,
    transient_first: bool = False,
    never_deregisters: bool = False,
    sleep_cost: int = 0,
    real_delay: str = "0",
    expected_rc: int | None = None,
) -> tuple[list[str], str]:
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    if bash is None or jq is None:
        pytest.skip("Bash and jq are required to exercise the round cleanup")
    hook = tmp_path / "toolchains-admit.sh"
    hook.write_text("fixture")
    events = tmp_path / "events.txt"
    deletes = tmp_path / "deletes"
    script = f"""\
set -euo pipefail
# Bash's SECONDS follows the real clock; unset, it is a plain variable that only the faked sleep advances,
# so the budget arithmetic cannot drift by a real second under load.
unset SECONDS
SECONDS=0
EVENTS={json.dumps(str(events))}
DELETES={json.dumps(str(deletes))}
MAXTIMES={json.dumps(str(tmp_path / "maxtimes"))}
RUNNER_BUSY={1 if runner_busy else 0}
DRAIN_EXPIRES={1 if drain_expires else 0}
UNTIL_REMOVED={1 if busy_until_removed else 0}
TRANSIENT={1 if transient_first else 0}
NEVER={1 if never_deregisters else 0}
STOPPED={json.dumps(str(tmp_path / "container-removed"))}
OWNER=ray-manaloto REPO=toolchains SCOPE=org RUNNERS=/orgs/ray-manaloto/actions/runners
SLOT=toolchains GROUP_ID=42 LABELS=self-hosted,linux,x64,toolchains-build-v1
TOOLCHAINS_HOOK={json.dumps(str(hook))}
TOKEN=fixture IMAGE=fixture SEED=true MAXMIN=25
DRAIN_SECONDS=7 STOPPING=0 BG_PID= BG_OUT= WARM_NAME=
exec 7<>/dev/null
die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
record() {{ printf '%s\\n' "$*" >> "$EVENTS"; }}
systemctl() {{ :; }}
iptables() {{ :; }}
ip6tables() {{ :; }}
load_slot() {{ SLOT=$1; }}
slot_runtime_lock() {{ :; }}
qualification_lock() {{ :; }}
require_toolchains_service_disabled() {{ :; }}
check_toolchains_memory_budget() {{ :; }}
check_service_fence() {{ :; }}
maybe_wipe() {{ :; }}
ensure_volumes() {{ :; }}
check_toolchains_group() {{ :; }}
app_token() {{ printf fixture-token; }}
cfg() {{ printf 'https://api.example.test'; }}
stat() {{ printf '0:555'; }}
flock() {{ :; }}
timeout() {{ shift 2; "$@"; (( ! DRAIN_EXPIRES )) || return 124; }}
SLEEP_COST={sleep_cost}
sleep() {{ command sleep {real_delay}; SECONDS=$((SECONDS + SLEEP_COST)); }}
owner_args() {{ OWNER_ARGS=(--label gha-slot.owner-pid=1); }}
mapfile() {{ args=(run -d --name runner); }}
job_args() {{ printf '%s\\n' run -d --name "$1"; }}
docker() {{
  case "$1" in
    run) printf 'cid-123\\n' ;;
    rm) record "docker-rm $*"; : > "$STOPPED" ;;
    wait) record "docker-wait $2" ;;
    inspect) return 1 ;;
    *) return 2 ;;
  esac
}}
curl() {{
  local n a prev=
  for a in "$@"; do [[ "$prev" != --max-time ]] || echo "$a" >> "$MAXTIMES"; prev=$a; done
  n=$(($(cat "$DELETES" 2>/dev/null || echo 0) + 1))
  echo "$n" > "$DELETES"
  if (( NEVER )); then record DELETE-422; printf 422
  elif (( TRANSIENT && n == 1 )); then record DELETE-502; printf 502
  elif (( UNTIL_REMOVED )) && [[ ! -e "$STOPPED" ]]; then record DELETE-422; printf 422
  elif (( RUNNER_BUSY && n == 1 )); then record DELETE-422; printf 422
  elif (( RUNNER_BUSY )); then record DELETE-404; printf 404
  else record DELETE-204; printf 204; fi
}}
api() {{ printf '%s\\n' '{{"runner":{{"id":321}},"encoded_jit_config":"opaque"}}'; }}
wait_for_runner() {{
  if [[ {1 if stop else 0} == 1 ]]; then
    # The background waiter must have exec'd before the test may send SIGTERM. A forked child that has not yet exec'd
    # still runs this shell's traps: killed by the cleanup's kill "$BG_PID" in that window, it ran the EXIT cleanup
    # itself with STOPPING=0, a second round of DELETE and docker rm (the "20 == 19" flake under CPU contention).
    # The freshly exec'd bash (default traps, nothing inherited) writes the marker, so "waiting" is recorded only once
    # the child can no longer run this shell's traps.
    READY={json.dumps(str(tmp_path / "waiter-ready"))}
    rm -f "$READY"
    "$BASH" -c ': > "$1"; exec sleep 30' _ "$READY" &
    BG_PID=$!
    i=0
    while [[ ! -e "$READY" ]] && (( i++ < 2000 )); do command sleep 0.01; done
    [[ -e "$READY" ]] || die "the waiter never started"
    record waiting
    wait "$BG_PID"
  else
    record waiting; die "round failed without a stop request"
  fi
}}
{_once()}
once toolchains manual
"""
    proc = subprocess.Popen(
        [bash, "-c", script],
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
        env={"PATH": f"{Path(jq).parent}:/usr/bin:/bin"},
    )
    _wait_for(events, "waiting")
    if stop:
        proc.terminate()
    stderr = proc.communicate(timeout=20)[1]
    want = expected_rc if expected_rc is not None else (143 if stop else 1)
    assert proc.returncode == want, stderr
    return events.read_text().splitlines(), stderr


def test_stop_deregisters_an_idle_runner_before_removing_its_container(
    tmp_path: Path,
) -> None:
    events, _ = _run_round(tmp_path, runner_busy=False)

    assert events[0] == "waiting"
    assert events[1:] == ["DELETE-204", "docker-rm rm -f cid-123"]


def test_stop_waits_for_a_running_job_before_removing_its_container(
    tmp_path: Path,
) -> None:
    events, _ = _run_round(tmp_path, runner_busy=True)

    assert events[1:] == [
        "DELETE-422",
        "docker-wait cid-123",
        "DELETE-404",
        "docker-rm rm -f cid-123",
    ]


def test_busy_runner_without_a_stop_request_is_logged_not_drained(
    tmp_path: Path,
) -> None:
    events, stderr = _run_round(tmp_path, runner_busy=True, stop=False)

    assert "docker-wait cid-123" not in events
    assert "busy but the round is ending without a stop request" in stderr


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ("60", "60"),
        ("99999", "330"),
        ("soon", "300"),
        ("0500", "330"),  # a leading zero is decimal, not octal 320
        ("0060", "60"),
        ("08", "8"),  # not a valid octal digit
        ("0", "1"),
        ("0000000500", "300"),  # over-long digit strings are rejected, not parsed
        ("", "300"),
    ],
)
def test_drain_override_is_capped_below_the_unit_stop_timeout(
    override: str, expected: str
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to evaluate the drain setting")
    lines = LAUNCHER.read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("DRAIN_SECONDS="))
    end = lines.index("STOPPING=0")
    script = "\n".join(lines[start:end]) + '\nprintf %s "$DRAIN_SECONDS"'
    done = subprocess.run(
        [bash, "-c", script],
        env={"GHA_SLOT_DRAIN_SECONDS": override, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout == expected
    assert int(expected) + 150 <= _number(r"^TimeoutStopSec=(\d+)$", UNIT.read_text())


def test_expired_drain_stops_the_container_before_retrying_the_delete(
    tmp_path: Path,
) -> None:
    # GitHub answers 422 for a runner that is still running a job, so a delete retried while the
    # job container lives can never succeed: the container must be gone first.
    events, stderr = _run_round(
        tmp_path, runner_busy=False, drain_expires=True, busy_until_removed=True
    )

    assert events[1:] == [
        "DELETE-422",
        "docker-wait cid-123",
        "docker-rm rm -f cid-123",
        "DELETE-204",
    ]
    assert "still registered" not in stderr


def test_expired_drain_that_never_deregisters_is_bounded_and_reported(
    tmp_path: Path,
) -> None:
    events, stderr = _run_round(
        tmp_path,
        runner_busy=False,
        drain_expires=True,
        never_deregisters=True,
        expected_rc=1,
    )

    assert events.index("docker-rm rm -f cid-123") < len(events) - 1
    # one delete before the drain, then the bounded post-stop retries
    assert events.count("DELETE-422") == 19
    assert "still registered after the drain wait" in stderr


def test_post_drain_delete_retries_are_bounded_by_the_clock_not_the_count(
    tmp_path: Path,
) -> None:
    # Each attempt can take 30 s (token plus DELETE); a slow clock must stop the loop at the 100 s budget.
    events, stderr = _run_round(
        tmp_path,
        runner_busy=False,
        drain_expires=True,
        never_deregisters=True,
        sleep_cost=30,
        expected_rc=1,
    )

    assert (
        events.count("DELETE-422") == 5
    )  # one before the drain, four within the budget; none starts after the 100 s deadline
    assert "still registered after the drain wait" in stderr


def test_post_drain_delete_attempts_are_capped_to_the_remaining_budget(
    tmp_path: Path,
) -> None:
    # Attempts start at 0, 30, 60 and 90 s of the 100 s budget: the last one may use at most the 10 s left.
    _run_round(
        tmp_path,
        runner_busy=False,
        drain_expires=True,
        never_deregisters=True,
        sleep_cost=30,
        real_delay="0.4",  # real time burnt per sleep must not leak into the budget clock
        expected_rc=1,
    )

    caps = [int(x) for x in (tmp_path / "maxtimes").read_text().split()]
    assert caps[0] == 15  # the pre-drain delete is not budgeted
    assert caps[1:] == [15, 15, 15, 10]


def test_idle_runner_delete_is_retried_after_a_transient_failure(
    tmp_path: Path,
) -> None:
    events, _ = _run_round(tmp_path, runner_busy=False, transient_first=True)

    assert events[1:] == ["DELETE-502", "DELETE-204", "docker-rm rm -f cid-123"]


def test_run_loop_exit_status_reports_a_failed_cleanup_during_stop(
    tmp_path: Path,
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to exercise the run loop")
    loop = _slice("  run)\n", "    esac ;;\n").removeprefix("  run)\n")
    loop = loop.removesuffix(" ;;\n") + "\n"
    for term_status, expected in ((143, 143), (130, 143), (1, 1)):
        log = tmp_path / f"round{term_status}.log"
        round_stub = tmp_path / f"round{term_status}"
        round_stub.write_text(
            f"""#!{bash}
# Write the readiness marker only after the trap, so seeing "started" means the handler is installed.
trap 'echo trapped-{term_status} >> {log}; exit {term_status}' TERM
echo started >> {log}
while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.1; done
kill $PPID  # pytest is gone: stop the run loop too, or it starts the next round
"""
        )
        round_stub.chmod(0o755)
        script = f"set -euo pipefail\nset -- run demo\nSELF={round_stub}\n{loop}"
        proc = subprocess.Popen([bash, "-c", script], stderr=subprocess.PIPE, text=True)
        _wait_for(log, "started")
        proc.terminate()
        assert proc.wait(timeout=20) == expected, term_status
        assert log.read_text().splitlines() == [
            "started",
            f"trapped-{term_status}",
        ], term_status


def test_owner_labels_bind_containers_to_this_process_instance(
    tmp_path: Path,
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is required to evaluate the owner labels")
    body = _slice("owner_args() {", "\n}\n")
    fake = tmp_path / "proc"
    (fake / "sys/kernel/random").mkdir(parents=True)
    (fake / "sys/kernel/random/boot_id").write_text("0b0f-boot\n")
    script = f"""\
set -euo pipefail
die() {{ echo "$*" >&2; exit 1; }}
PROC_ROOT={fake} SLOT=glaze
mkdir -p "$PROC_ROOT/$$"
# comm may hold spaces and parentheses; field 22 is the 20th after the closing parenthesis
printf '%s\\n' "$$ (a (b) c) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 987654 23 24" > "$PROC_ROOT/$$/stat"
{body}
owner_args
printf '%s\\n' "${{OWNER_ARGS[@]}}" "pid=$$"
"""
    done = subprocess.run(
        [bash, "-c", script], capture_output=True, text=True, check=True
    )
    lines = done.stdout.splitlines()
    pid = lines[-1].removeprefix("pid=")
    assert lines[:-1] == [
        "--label",
        "gha-slot.slot=glaze",
        "--label",
        f"gha-slot.owner-pid={pid}",
        "--label",
        "gha-slot.owner-start=987654",
        "--label",
        "gha-slot.boot-id=0b0f-boot",
    ]


def test_job_and_warm_containers_carry_the_owner_labels() -> None:
    assert '"${OWNER_ARGS[@]}"' in _slice("warm() {", "\n}\n")
    assert '"${OWNER_ARGS[@]}"' in _once()
