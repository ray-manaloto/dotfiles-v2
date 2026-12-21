#!/usr/bin/env python3
"""Converge Docker Desktop on the Mac host to the declared state (D171, #1212): latest release, declared
`~/.docker/daemon.json`, and an engine running the declared BuildKit GC policy. Stdlib only.

Subcommands:
  converge [--check] [--strict]  guard, then in one window: update Docker Desktop when a release is available,
                                 apply the declared daemon.json with `mise dot apply`, and restart only when the
                                 engine does not already run the declared policy. --check reports and changes
                                 nothing. A refused guard prints DEFERRED and exits 0 (75 with --strict).
  drift                          the daemon.json and engine differences, one per line (empty: none).
  check-update                   doctor row mac-docker-desktop-update: WARN when a release is available.

The guard refuses while a lock-step sync holds `runner.lock` (probed, never held), while a build holds the
`docker-build` lock (held through the window), while any running Desktop container has a live exec or SSH session,
and while a running container has restart policy `no` (the restart would leave it stopped). The sync and session
checks run again right before the update and the restart. An unreadable update check warns and does not update.
"""

from __future__ import annotations

import fcntl
import json
import os
import platform
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

CONTEXT = "desktop-linux"
DAEMON_JSON = Path.home() / ".docker/daemon.json"
LIB = Path(__file__).resolve().parent
ASSET = LIB.parent / "assets/docker/desktop-daemon-gc.json"
# `mise dot apply` resolves the `[dotfiles]` entry from the config that owns this lib (unix/home).
CONFIG_ROOT = LIB.parent.parent.parent
TASK = "mise run docker:desktop-converge"
EX_TEMPFAIL = 75
WAIT_S = int(os.environ.get("DOTFILES_DOCKER_DESKTOP_WAIT_S", "600"))
LATEST_RE = re.compile(r"^Docker Desktop (\S+) is already the latest version\s*$")
AVAILABLE_RE = re.compile(r"^Docker Desktop (\S+) is available")


def say(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def run(
    argv: list[str],
    timeout: int = 120,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd=cwd,
            env={**os.environ, **env} if env else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def docker(*args: str, timeout: int = 120) -> tuple[int, str]:
    return run(["docker", "--context", CONTEXT, *args], timeout=timeout)


def mac_host() -> bool:
    """The Mac host only: not CI, a container, or the Tart VM."""
    if (
        os.environ.get("CI")
        or platform.system() != "Darwin"
        or Path("/.dockerenv").exists()
    ):
        return False
    rc, out = run(["sysctl", "-n", "kern.hv_vmm_present"])
    return rc == 0 and out == "0"


# ---- declared versus engine policy -------------------------------------------------------------------------

SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGT])i?B$", re.IGNORECASE)


def _size(value: str) -> str:
    """daemon.json sizes are binary (`10GB` is 10GiB), as `buildx inspect` prints them."""
    m = SIZE_RE.match(value.strip())
    if not m:
        return value.strip()
    num = m.group(1).rstrip("0").rstrip(".") if "." in m.group(1) else m.group(1)
    return f"{num}{m.group(2).upper()}iB"


_DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0}


def _hours(duration: str) -> float | None:
    """A Go duration (`168h`, `48h0m0s`, `90m`) in hours, or None when it is not one. Whole seconds only: the
    engine reports a declared 48h as `48h0m0.00000125s` (BuildKit stores it with rounding error)."""
    value = duration.strip()
    if not re.fullmatch(r"(?:\d+(?:\.\d+)?[hms])+", value):
        return None
    seconds = sum(
        float(n) * _DURATION_UNITS[unit]
        for n, unit in re.findall(r"(\d+(?:\.\d+)?)([hms])", value)
    )
    return round(seconds) / 3600


def declared_rules(gc: dict) -> list[dict]:
    rules = []
    for rule in gc.get("policy", []):
        filters, keep = [], None
        for f in rule.get("filter", []):
            key, _, value = str(f).partition("=")
            if key == "until":
                keep = _hours(value)
            else:
                filters.append(f"{key}=={value}")
        space = {
            k: _size(rule[k])
            for k in ("maxUsedSpace", "reservedSpace", "minFreeSpace")
            if k in rule
        }
        rules.append(
            {
                "all": bool(rule.get("all", False)),
                "filters": sorted(filters),
                "keep_h": keep,
                **space,
            }
        )
    return rules


INSPECT_KEYS = {
    "Max Used Space": "maxUsedSpace",
    "Reserved Space": "reservedSpace",
    "Min Free Space": "minFreeSpace",
}


def engine_rules(inspect: str) -> list[dict]:
    """Parse the `GC Policy rule#N:` blocks of `docker buildx inspect` (it has no JSON format)."""
    rules: list[dict] = []
    for line in inspect.splitlines():
        if re.match(r"^GC Policy rule#\d+:", line):
            rules.append({"all": False, "filters": [], "keep_h": None})
            continue
        if not rules or not line.startswith(" "):
            if rules and line.strip() and not line.startswith(" "):
                break
            continue
        key, _, value = line.strip().partition(":")
        value = value.strip()
        if key == "All":
            rules[-1]["all"] = value == "true"
        elif key == "Filters":
            rules[-1]["filters"] = sorted(value.split())
        elif key == "Keep Duration":
            rules[-1]["keep_h"] = _hours(value)
        elif key in INSPECT_KEYS:
            rules[-1][INSPECT_KEYS[key]] = _size(value)
    return rules


def file_drift(declared: dict, live: dict) -> list[str]:
    """Keys of the declared daemon.json the live one does not carry (the merge replaces arrays whole)."""
    gc = declared["builder"]["gc"]
    live_builder = live.get("builder")
    live_gc = live_builder.get("gc") if isinstance(live_builder, dict) else None
    live_gc = live_gc if isinstance(live_gc, dict) else {}
    drift = sorted(f"builder.gc.{k}" for k in gc if live_gc.get(k) != gc[k])
    drift += sorted(
        k for k in declared if k != "builder" and live.get(k) != declared[k]
    )
    return drift


def engine_drift(declared: dict, inspect: str) -> list[str]:
    want = declared_rules(declared["builder"]["gc"])
    have = engine_rules(inspect)
    if not have:
        return ["the engine reports no GC policy rules"]
    if len(have) != len(want):
        return [
            f"the engine runs {len(have)} GC rules, the declared policy has {len(want)}"
        ]
    return [
        f"engine GC rule#{i} is {h}, declared {w}"
        for i, (w, h) in enumerate(zip(want, have, strict=True))
        if h != w
    ]


def load_declared() -> dict:
    return json.loads(ASSET.read_text(encoding="utf-8"))


def file_only_drift(declared: dict) -> list[str]:
    """The live ~/.docker/daemon.json against the declared one (no engine needed)."""
    try:
        live = json.loads(DAEMON_JSON.read_text(encoding="utf-8"))
        if not isinstance(live, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        return [f"cannot read ~/.docker/daemon.json: {exc}"]
    return [f"~/.docker/daemon.json {k}" for k in file_drift(declared, live)]


def live_drift(declared: dict) -> list[str]:
    drift = file_only_drift(declared)
    if drift and drift[0].startswith("cannot read"):
        return drift
    rc, inspect = docker("buildx", "inspect", CONTEXT)
    if rc != 0:
        return [
            *drift,
            f"docker buildx inspect failed: {(inspect.splitlines() or ['no output'])[-1]}",
        ]
    return drift + engine_drift(declared, inspect)


# ---- update ------------------------------------------------------------------------------------------------


def parse_update(rc: int, out: str) -> tuple[str, str]:
    """('latest', version), ('available', version) or ('error', text): anything unrecognised fails closed."""
    if rc == 0:
        for line in out.splitlines():
            if m := LATEST_RE.match(line.strip()):
                return "latest", m.group(1)
            if m := AVAILABLE_RE.match(line.strip()):
                return "available", m.group(1).rstrip(":")
    return "error", f"rc={rc}: {out[-300:]}"


def desktop_version() -> str:
    rc, out = docker("version", "--format", "{{.Server.Platform.Name}}")
    return out if rc == 0 else "unknown"


def wait_running(deadline_s: int = WAIT_S) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        rc, out = run(["docker", "desktop", "status", "--format", "json"])
        try:
            running = rc == 0 and json.loads(out).get("Status") == "running"
        except ValueError:
            running = False
        if running and docker("info", "--format", "{{.ServerVersion}}")[0] == 0:
            return True
        time.sleep(3)
    return False


# ---- guard -------------------------------------------------------------------------------------------------


def _state_dir() -> Path:
    return (
        Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "dotfiles-v2"
    )


def _hold(stack: ExitStack, path: Path, what: str) -> str | None:
    """Hold *path* exclusively for the window. Mac builds take the docker-build lock exclusively too,
    and a waiting build prints the line written here (tasks/py/mac_build_guard.py lock_holder)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return f"{what} holds {path.name}"
    stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"pid {os.getpid()} docker:desktop-converge\n".encode(), 0)
    except OSError:
        pass
    return None


def sync_running() -> str | None:
    """Probe the lock-step `runner.lock` without holding it: a held lock would make a `pr:land` trigger skip
    spawning its runner (cmd_trigger), and nothing would pick the dirty marker up afterwards. The probe is a
    shared lock released at once; lockstep's own exclusive lock retries past brief shared probes."""
    path = _state_dir() / "lockstep/runner.lock"
    if not path.exists():
        return None
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return "a lock-step sync holds runner.lock"
    finally:
        os.close(fd)
    return None


def _hold_runner(stack: ExitStack) -> str | None:
    """Hold the lock-step `runner.lock` for the disruptive steps only, so no sync starts against a restarting
    engine. A `pr:land` trigger that fires meanwhile writes the dirty marker and spawns no runner (it sees a sync);
    on release this re-issues it with `sync:all --trigger`, which then wins the lock and starts the runner."""
    path = _state_dir() / "lockstep/runner.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    for _ in range(
        6
    ):  # lockstep's own probes are brief shared locks (_try_lock_ex retries the same way)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(0.05)
    else:
        os.close(fd)
        return "a lock-step sync holds runner.lock"
    stack.callback(_handoff_trigger)
    stack.callback(os.close, fd)
    stack.callback(fcntl.flock, fd, fcntl.LOCK_UN)
    return None


def _handoff_trigger() -> None:
    # A trigger that lands after the unlock wins the lock and spawns its own runner: leave that one alone.
    if sync_running():
        return
    dirty = _state_dir() / "lockstep/dirty"
    try:
        marker = json.loads(dirty.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    repo = str(marker.get("root") or "")
    if not repo:
        say(
            "WARN docker:desktop-converge: a lock-step trigger arrived during the window; run: mise run sync:all --trigger"
        )
        return
    # `trigger --resume` starts a runner for the marker as it stands and never rewrites it, so a newer pr:land
    # trigger written after the read above keeps its sha, ref and CI setting (the runner reads them from it).
    argv = [
        "python3",
        "-I",
        "-B",
        str(Path(repo) / "tasks/py/lockstep_sync.py"),
        "trigger",
        "--root",
        repo,
        "--ref",
        str(marker.get("ref") or "main"),
        "--resume",
    ]
    rc, out = run(argv, timeout=120)
    say(
        f"docker:desktop-converge: handed the lock-step trigger that arrived during the window to sync:all (rc={rc})"
    )
    if rc != 0:
        say(f"WARN docker:desktop-converge: {out[-300:]}")


def blockers_now() -> list[str]:
    """Re-read right before each disruptive step, so a session or sync that started meanwhile defers it."""
    return [b for b in (sync_running(),) if b] + session_blockers()


def session_blockers() -> list[str]:
    """Running Desktop containers a restart would hurt: live exec/SSH sessions, or restart policy `no`."""
    rc, out = docker("ps", "-q")
    if rc != 0:
        return [f"cannot list containers: {out[-200:]}"]
    blockers = []
    for cid in out.split():
        rc, meta = docker(
            "container",
            "inspect",
            "--format",
            "{{.Name}}|{{.HostConfig.RestartPolicy.Name}}|{{len .ExecIDs}}",
            cid,
        )
        name, _, rest = meta.partition("|")
        policy, _, execs = rest.partition("|")
        if rc != 0 or not execs.isdigit():
            blockers.append(
                f"cannot read container {cid}, so live sessions cannot be ruled out"
            )
            continue
        name = name.lstrip("/")
        rc, top = docker("top", cid, "-eo", "pid,args")
        ssh = top.count("tailscaled be-child ssh --login-shell") if rc == 0 else -1
        if ssh < 0:
            blockers.append(
                f"{name}: cannot list its processes, so live SSH logins cannot be ruled out"
            )
        elif int(execs) or ssh:
            blockers.append(f"{name}: {execs} exec and {ssh} SSH sessions are live")
        elif policy not in ("always", "unless-stopped"):
            blockers.append(
                f"{name}: restart policy '{policy or 'no'}', so a restart would leave it stopped"
            )
    return blockers


# ---- commands ----------------------------------------------------------------------------------------------


def cmd_drift() -> int:
    for line in live_drift(load_declared()):
        say(line)
    return 0


def cmd_check_update() -> int:
    if os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" or not mac_host():
        say("OK mac-docker-desktop-update: runs on the Mac host only")
        return 0
    state, detail = parse_update(
        *run(["docker", "desktop", "update", "--check-only"], timeout=120)
    )
    if state == "latest":
        say(
            f"OK mac-docker-desktop-update: Docker Desktop {detail} is the latest release"
        )
    elif state == "available":
        say(
            f"WARN mac-docker-desktop-update: Docker Desktop {detail} is available; run: {TASK}"
        )
    else:
        say(f"WARN mac-docker-desktop-update: cannot read the update check ({detail})")
    return 0


def defer(blockers: list[str], strict: bool) -> int:
    why = "; ".join(blockers)
    say(
        f"DEFERRED docker:desktop-converge: refusing to update or restart Docker Desktop: {why}"
    )
    return EX_TEMPFAIL if strict else 0


def desktop_status() -> str | None:
    """Docker Desktop's status ("running", "stopped", ...), or None when the CLI cannot tell."""
    rc, out = run(["docker", "desktop", "status", "--format", "json"])
    if rc != 0:
        return None
    try:
        status = json.loads(out).get("Status")
    except (ValueError, AttributeError):
        return None
    return status if isinstance(status, str) and status else None


def engine_running() -> bool:
    return desktop_status() == "running"


def converge(check: bool, strict: bool) -> int:
    if not mac_host():
        say("SKIP docker:desktop-converge: runs on the Mac host only")
        return 0
    if run(["docker", "desktop", "version"])[0] != 0:
        say(
            "SKIP docker:desktop-converge: the Docker Desktop CLI plugin is not installed"
        )
        return 0
    declared = load_declared()
    status = desktop_status()
    if status is None:
        # Unknown is not stopped: never apply-and-report-OK on a status the CLI could not read.
        say(
            "FAIL docker:desktop-converge: cannot read `docker desktop status`; changed nothing"
        )
        return 1
    if status != "running":
        drift = file_only_drift(declared)
        if check or not drift:
            say(
                f"SKIP docker:desktop-converge: Docker Desktop is not running ({'; '.join(drift) or 'file declared'})"
            )
            return 0
        rc, out = run(
            ["mise", "dot", "apply", "--yes", str(DAEMON_JSON)],
            cwd=CONFIG_ROOT,
            timeout=300,
        )
        if rc != 0:
            say(f"FAIL docker:desktop-converge: mise dot apply failed: {out[-400:]}")
            return 1
        say(
            "OK docker:desktop-converge: applied ~/.docker/daemon.json; Docker Desktop is not running and reads it at start"
        )
        return 0
    with ExitStack() as stack:
        build = _hold(stack, _state_dir() / "docker-build.lock", "a Docker build")
        blockers = ([build] if build else []) + blockers_now()
        before = desktop_version()
        say(f"docker:desktop-converge: {before}")
        state, detail = parse_update(
            *run(["docker", "desktop", "update", "--check-only"], timeout=120)
        )
        if state == "error":
            # Advisory, like the mac-docker-desktop-update row: offline or a busy backend must not block the
            # GC policy (or the daily maintenance run).
            say(
                f"WARN docker:desktop-converge: cannot read the update check ({detail}); not updating"
            )
            state = "unknown"
        say(f"docker:desktop-converge: update check: {state} ({detail})")
        rc, plan = run(
            ["mise", "dot", "apply", "--dry-run", str(DAEMON_JSON)],
            cwd=CONFIG_ROOT,
            timeout=300,
        )
        file_change = (
            rc != 0
            or f"edit {DAEMON_JSON}" in plan
            or "edit ~/.docker/daemon.json" in plan
        )
        drift = live_drift(declared)
        for line in drift:
            say(f"docker:desktop-converge: drift: {line}")
        for line in blockers:
            say(f"docker:desktop-converge: would defer: {line}")
        if check:
            say("docker:desktop-converge: --check: nothing changed")
            return 0
        if state != "available" and not drift:
            release = (
                "the latest release"
                if state == "latest"
                else "no update applied (check unreadable)"
            )
            say(
                f"OK docker:desktop-converge: {release}; the declared GC policy is live"
            )
            return 0
        if blockers:
            return defer(blockers, strict)
        if file_change:
            rc, out = run(
                ["mise", "dot", "apply", "--yes", str(DAEMON_JSON)],
                cwd=CONFIG_ROOT,
                timeout=300,
            )
            if rc != 0:
                say(
                    f"FAIL docker:desktop-converge: mise dot apply failed: {out[-400:]}"
                )
                return 1
            say("docker:desktop-converge: applied the declared ~/.docker/daemon.json")
        needs_update = state == "available"
        # From here to the verify the engine may restart: hold runner.lock so no sync starts meanwhile.
        rc, inspect = docker("buildx", "inspect", CONTEXT)
        if rc != 0:
            say(
                f"FAIL docker:desktop-converge: docker buildx inspect failed: {inspect[-300:]}"
            )
            return 1
        if (needs_update or engine_drift(declared, inspect)) and (
            late := blockers_now() + [b for b in (_hold_runner(stack),) if b]
        ):
            return defer(late, strict)
        if needs_update:
            # The update installs and restarts Docker Desktop, which then reads the applied daemon.json.
            rc, out = run(["docker", "desktop", "update", "--quiet"], timeout=WAIT_S)
            if rc != 0 or not wait_running():
                say(
                    f"FAIL docker:desktop-converge: update to {detail} did not come back up: {out[-300:]}"
                )
                return 1
            after = desktop_version()
            if after == before:
                say(
                    f"FAIL docker:desktop-converge: still {after} after the update to {detail}"
                )
                return 1
            say(f"docker:desktop-converge: updated {before} -> {after}")
        rc, inspect = docker("buildx", "inspect", CONTEXT)
        if rc != 0:
            say(
                f"FAIL docker:desktop-converge: docker buildx inspect failed: {inspect[-300:]}"
            )
            return 1
        if engine_drift(declared, inspect):
            # Re-read sessions right before every restart: one may have opened since the last check.
            if late := session_blockers():
                return defer(late, strict)
            rc, out = run(
                ["docker", "desktop", "restart", "--timeout", str(WAIT_S)],
                timeout=WAIT_S + 60,
            )
            if rc != 0 or not wait_running():
                say(
                    f"FAIL docker:desktop-converge: docker desktop restart did not come back up: {out[-300:]}"
                )
                return 1
            say("docker:desktop-converge: restarted Docker Desktop")
        left = live_drift(declared)
        if left:
            say(
                "FAIL docker:desktop-converge: still differs after the window: "
                + "; ".join(left)
            )
            return 1
        say(
            f"OK docker:desktop-converge: {desktop_version()} runs the declared GC policy"
        )
        return 0


def main(argv: list[str]) -> int:
    cmd, flags = (argv[0] if argv else "converge"), set(argv[1:])
    if cmd == "converge":
        return converge("--check" in flags, "--strict" in flags)
    if cmd == "drift":
        return cmd_drift()
    if cmd == "check-update":
        return cmd_check_update()
    say(
        f"usage: {Path(__file__).name} converge [--check] [--strict] | drift | check-update"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
