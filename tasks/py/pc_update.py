"""pc:update detector and orchestrator. Stdlib only; runs on pc (shipped by tasks/pc/update).

Owner decisions D121-D125 (docs/decisions/decisions-log.md): pc only needs the latest drivers and updates so its
containers and GitHub self-hosted runners run optimally; the update is automatic in a nightly window with a report
afterwards; the host drains first and reboots only when required.

Subcommands (every one prints one JSON document that matches schemas/pc_update.schema.json):

* detect: sync a temporary pacman database, classify the pending updates against the relevant set, add the
  arch-audit advisories, the newest Omarchy tag and the newest actions/runner release, and write
  ~/.local/state/dotfiles-v2/pc-update/detect.json (the file the `pc-updates-current` doctor row reads).
* plan: non-mutating. Print what a run would do right now (busy slots, containers, live agents).
* run: lock, apply declared system-file drift through `pc:apply-system` (which drains and restores the slots
  itself; the declared firewall files are checked, applied and their units restarted, D157), rebuild the runner image when the Dockerfile on pc has no
  recorded build (build first, then restart the idle slots onto it), drain the gha-slot runners, stop the
  containers, `omarchy update -y`, reboot only when required. A scheduled run with only system-file or image
  work stops no container and runs no update.
  `--dry-run` takes the same lock and runs the same preflight, detector and checks, but applies nothing, builds
  nothing, stops nothing, updates nothing and reboots nothing: it reports the system-file changes and the image
  rebuild it would do, which slots are idle or busy, which containers it would stop and which of those hold a
  live agent.
* resume: after the reboot, bring the host back, run the verification commands and write the report.

The update itself is always `omarchy update -y`; this module never calls pacman to change the system.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

SCHEMA_VERSION = 1
OMARCHY_PATH = "/usr/share/omarchy"
STATE_DIR = os.path.expanduser("~/.local/state/dotfiles-v2/pc-update")
OMARCHY_STATE = os.path.expanduser("~/.local/state/omarchy")
MODULES_DIR = "/usr/lib/modules"
NOTIFY = "/usr/local/sbin/hw-notify"
RUNNER_DOCKERFILE = "/etc/gha-runner/Dockerfile"

# Nightly window 02:00-05:30 local; a pending relevant update is stale one window plus a grace period after it appeared.
WINDOW_SECONDS = 24 * 3600
GRACE_SECONDS = 6 * 3600
REBOOT_MAX_AGE_SECONDS = 24 * 3600
DETECT_STALE_SECONDS = 3 * 3600  # the detector runs hourly
DEFAULT_DRAIN_CAP_MINUTES = 30
UPDATE_TIMEOUT_SECONDS = 3 * 3600
REBOOT_WAIT_SECONDS = 15 * 60
FAILURE_BACKOFF_SECONDS = 20 * 3600
STALE_RUN_SECONDS = 4 * 3600
RUNNER_CONFIG = "/etc/gha-runner/runner.json"
GHA_SLOT = "/usr/local/sbin/gha-slot"
APPLY_TIMEOUT_SECONDS = 30 * 60
SETTLE_SECONDS = (
    10 * 60
)  # after SIGTERM: the task's exit trap starts each drained slot (90 s cap each)
REAP_SECONDS = (
    10  # an exited member of the step's group stays visible until init has reaped it
)
BUILD_TIMEOUT_SECONDS = 45 * 60
# pc:apply-system exits that mean "not now", not "broken": the next window slot tries again, with no backoff.
APPLY_DEFER_EXITS = {
    3: "the pc checkout is not a clean main contained in origin/main",
    5: "a runner slot is busy or its state is unknown",
    75: "a pc:sync or pc:apply-system, or a gha-slot config edit, holds its lock",
}

# Exit codes (the pc:apply-system convention): 3 refused, 5 busy, 75 another update holds the lock.
EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_BUSY, EXIT_LOCKED = 0, 1, 3, 5, 75

# Relevant set, in the owner's words: kernel, firmware and drivers; the container runtime; the tailscale, mise
# and jdx tooling; Omarchy. Security advisories are added by the arch-audit pass.
CLASS_RULES = (
    (
        "container-runtime",
        re.compile(
            r"^(docker|docker-compose|docker-buildx|containerd|runc|crun|"
            r"(lib)?nvidia-container-toolkit|libnvidia-container.*|tailscale)$"
        ),
    ),
    (
        "kernel-firmware-driver",
        re.compile(
            r"^(linux(-omarchy|-lts|-zen|-hardened)?(-headers)?|linux-firmware(-.+)?|.+-ucode|"
            r"(lib32-)?nvidia(-.+)?|(lib32-)?mesa|(lib32-)?vulkan-.+|libdrm|xf86-video-.+|.+-dkms|"
            r"amdgpu.*|rocm-.+|hip-.+)$"
        ),
    ),
    ("tooling", re.compile(r"^(mise(-bin)?|hk|pitchfork|usage|fnox|aube)$")),
    ("omarchy", re.compile(r"^omarchy(-.+)?$")),
)
UPDATE_LINE = re.compile(r"^(?P<name>\S+) (?P<old>\S+) -> (?P<new>\S+)$")
AGENT_PROCESS = re.compile(r"(^|/)(claude|codex|agy|opencode)(\s|$)")
SLOT_UNIT = re.compile(r"^gha-slot@[a-z0-9_-]+\.service$")
ACTIVE_STATES = {"active", "activating", "reloading", "deactivating"}
CONTAINER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def classify(name: str) -> str | None:
    """Return the relevance class of a pending package name, or None when it is not relevant."""
    for label, pattern in CLASS_RULES:
        if pattern.fullmatch(name):
            return label
    return None


def ts_ns(now_ns: int | None = None) -> str:
    """YYYYmmddTHHMMSS.NNNNNNNNN+HHMM with a 9-digit zero-padded nanosecond field."""
    n = time.time_ns() if now_ns is None else now_ns
    moment = datetime.datetime.fromtimestamp(n // 10**9).astimezone()
    return f"{moment:%Y%m%dT%H%M%S}.{n % 10**9:09d}{moment:%z}"


def sh(argv, timeout=60, env=None, pass_fds=(), stdin_null=True):
    """Run argv; return (returncode, stdout). A missing binary or a timeout returns (127 | 124, message)."""
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL if stdin_null else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            pass_fds=pass_fds,
            check=False,
        )
    except FileNotFoundError as exc:
        return 127, str(exc)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s: {' '.join(argv[:3])}"
    return proc.returncode, proc.stdout + (proc.stderr if proc.returncode else "")


def read_json(path: str):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def write_json(path: str, document) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------------------------------------- detector


def parse_updates(text: str) -> list[dict]:
    items = []
    for line in text.splitlines():
        match = UPDATE_LINE.match(line.strip())
        if match:
            items.append(match.groupdict())
    return items


def parse_build_dates(text: str) -> dict:
    """`pacman -Si` (LC_ALL=C) blocks to {name: epoch seconds of the repository Build Date}."""
    dates, name = {}, None
    for line in text.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "Name":
            name = value
        elif key == "Build Date" and name:
            try:
                parsed = datetime.datetime.strptime(
                    " ".join(value.split()), "%a %b %d %H:%M:%S %Y"
                )
                dates[name] = int(parsed.timestamp())
            except ValueError:
                pass
    return dates


def seed_first_seen(
    items: list[dict], previous: dict, build_dates: dict, now_s: int
) -> dict:
    """Keep the first time each pending version was seen. A version never seen before starts at the repository build
    date (the update is at least that old), so a host that was never checked is not rated as freshly pending."""
    first_seen = {}
    for item in items:
        key = f"{item['name']}={item['new']}"
        seen = previous.get(key)
        if not isinstance(seen, int):
            seen = min(now_s, build_dates.get(item["name"], now_s))
        first_seen[key] = seen
    return first_seen


def kernel_mismatch() -> bool:
    """Omarchy's own test: the running kernel's module tree is gone once the kernel package was replaced."""
    return not os.path.isfile(
        os.path.join(MODULES_DIR, os.uname().release, "modules.builtin")
    )


def reboot_state(now_s: int, previous: dict | None = None) -> dict:
    """Omarchy's marker or a replaced kernel. `since` is the earliest evidence; a kernel mismatch has no file, so its
    start is carried over from the previous detector run."""
    marker = os.path.join(OMARCHY_STATE, "reboot-required")
    marker_since = int(os.stat(marker).st_mtime) if os.path.isfile(marker) else None
    mismatch = kernel_mismatch()
    carried = (previous or {}).get("mismatch_since_epoch_s")
    mismatch_since = (
        (carried if isinstance(carried, int) else now_s) if mismatch else None
    )
    starts = [t for t in (marker_since, mismatch_since) if t is not None]
    return {
        "marker": marker_since is not None,
        "kernel_mismatch": mismatch,
        "mismatch_since_epoch_s": mismatch_since,
        "pending_since_epoch_s": min(starts) if starts else None,
        "required": bool(starts),
    }


def advisories() -> dict:
    """Vulnerable installed packages that already have a fix (arch-audit -u)."""
    rc, out = sh(["arch-audit", "--upgradable"], timeout=60)
    if rc == 127:
        return {
            "status": "unavailable",
            "items": [],
            "detail": "arch-audit is not installed",
        }
    if rc not in (0, 1):
        return {"status": "failed", "items": [], "detail": out.strip()[:200]}
    items = [line.strip() for line in out.splitlines() if line.strip()]
    return {"status": "ok", "items": items, "detail": f"{len(items)} advisory line(s)"}


def http_json(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": "dotfiles-pc-update"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)


def version_tuple(text: str) -> tuple:
    """Order 4.6.0rc1 before 4.6.0 and 4.6.0rc2 after rc1; non-numeric junk sorts first."""
    match = re.match(r"^v?(\d+(?:\.\d+)*)(?:[-.]?(rc|beta|alpha)\.?(\d+))?", text)
    if not match:
        return ((-1,), 0, 0)
    core = tuple(int(p) for p in match.group(1).split("."))
    rank = {None: 3, "rc": 2, "beta": 1, "alpha": 0}[match.group(2)]
    return (core, rank, int(match.group(3) or 0))


def omarchy_tags() -> dict:
    """Leading indicator only: a tag newer than the installed package is not installable until Arch carries it."""
    rc, out = sh(["pacman", "-Q", "omarchy"], timeout=15)
    installed = out.split()[1] if rc == 0 and len(out.split()) > 1 else None
    rc, out = sh(
        ["git", "ls-remote", "--tags", "--refs", "https://github.com/omacom/omarchy"],
        timeout=30,
    )
    if rc != 0:
        return {
            "status": "failed",
            "installed": installed,
            "latest": None,
            "newer": False,
        }
    tags = [
        line.split("refs/tags/")[-1]
        for line in out.splitlines()
        if "refs/tags/" in line
    ]
    latest = max(tags, key=version_tuple) if tags else None
    newer = bool(
        latest
        and installed
        and version_tuple(latest) > version_tuple(installed.split("-")[0])
    )
    return {"status": "ok", "installed": installed, "latest": latest, "newer": newer}


def runner_release() -> dict:
    pinned = None
    try:
        with open(RUNNER_DOCKERFILE, encoding="utf-8") as handle:
            found = re.search(r"^ARG RUNNER_VERSION=(\S+)", handle.read(), re.M)
        pinned = found.group(1) if found else None
        latest = http_json(
            "https://api.github.com/repos/actions/runner/releases/latest"
        )["tag_name"].lstrip("v")
    except (OSError, ValueError, KeyError) as exc:
        return {
            "status": "failed",
            "pinned": pinned,
            "latest": None,
            "newer": False,
            "detail": str(exc)[:120],
        }
    newer = bool(pinned and version_tuple(latest) > version_tuple(pinned))
    return {"status": "ok", "pinned": pinned, "latest": latest, "newer": newer}


def detect(now_s: int | None = None) -> dict:
    now_s = int(time.time()) if now_s is None else now_s
    errors, items, build_dates = [], [], {}
    with tempfile.TemporaryDirectory(prefix="pc-update-") as directory:
        env = {**os.environ, "CHECKUPDATES_DB": f"{directory}/db", "LC_ALL": "C"}
        try:
            proc = subprocess.run(
                ["checkupdates"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                env=env,
                check=False,
            )
            if proc.returncode == 0:
                items = parse_updates(proc.stdout)
            elif proc.returncode != 2:
                errors.append(
                    {"code": "checkupdates-failed", "detail": proc.stderr.strip()[:200]}
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append({"code": "checkupdates-failed", "detail": str(exc)[:200]})
        wanted = [i["name"] for i in items if classify(i["name"])]
        if wanted:
            rc, out = sh(
                ["pacman", "--dbpath", f"{directory}/db", "-Si", *wanted],
                timeout=60,
                env=env,
            )
            if rc == 0:
                build_dates = parse_build_dates(out)
            else:
                errors.append(
                    {"code": "build-date-failed", "detail": out.strip()[:200]}
                )
    previous_doc = read_json(os.path.join(STATE_DIR, "detect.json")) or {}
    previous = previous_doc.get("first_seen", {})
    if not isinstance(previous, dict):
        previous = {}
    relevant = [
        {**i, "class": classify(i["name"])} for i in items if classify(i["name"])
    ]
    audit = advisories()
    if audit["status"] in ("unavailable", "failed"):
        errors.append(
            {"code": "advisories-" + audit["status"], "detail": audit["detail"]}
        )
    adv_items = [
        {
            "name": line.split()[1] if len(line.split()) > 1 else line,
            "old": "-",
            "new": "fix",
            "class": "security-advisory",
        }
        for line in audit["items"]
    ]
    if any(e["code"] == "checkupdates-failed" for e in errors) and isinstance(
        previous_doc.get("relevant"), list
    ):
        # The source failed: keep what was known instead of reporting an empty, healthy-looking list.
        relevant = [
            r for r in previous_doc["relevant"] if r.get("class") != "security-advisory"
        ]
    # Only the very first run has no history: it dates a pending version by its build date. Afterwards a version
    # is as old as the first run that saw it, so the doctor never rates an update older than the host knew.
    seed_dates = build_dates if not previous_doc else {}
    first_seen = seed_first_seen(relevant + adv_items, previous, seed_dates, now_s)
    for item in relevant + adv_items:
        item["first_seen_epoch_s"] = first_seen.get(
            f"{item['name']}={item['new']}", now_s
        )
    document = {
        "schema_version": SCHEMA_VERSION,
        "kind": "detect",
        "generated_at": ts_ns(),
        "generated_epoch_s": now_s,
        "total_pending": len(items),
        "relevant": relevant + adv_items,
        "first_seen": first_seen,
        "advisories": audit,
        "omarchy_tag": omarchy_tags(),
        "runner_release": runner_release(),
        "reboot": reboot_state(now_s, previous_doc.get("reboot")),
        "errors": errors,
        "returns": [],
    }
    write_json(os.path.join(STATE_DIR, "detect.json"), document)
    return document


def evaluate_state(state, now_s: int) -> list[str]:
    """Doctor logic: every reason the pc is not current. An empty list is green."""
    if not isinstance(state, dict) or state.get("kind") != "detect":
        return [
            "no detector state: the pc-update detector has never run (apply it with `mise run pc:apply-system --apply`)"
        ]
    problems = []
    age = now_s - int(state.get("generated_epoch_s", 0))
    if age > DETECT_STALE_SECONDS:
        problems.append(
            f"detector state is {age // 3600}h old (hourly detector is not running)"
        )
    broken = sorted(
        {
            e.get("code", "")
            for e in state.get("errors", [])
            if e.get("code") in ("checkupdates-failed", "build-date-failed")
        }
    )
    if broken:
        problems.append(
            f"detector source failed ({', '.join(broken)}): pending updates cannot be seen"
        )
    limit = WINDOW_SECONDS + GRACE_SECONDS
    stale = [
        r
        for r in state.get("relevant", [])
        if now_s - int(r.get("first_seen_epoch_s", 0)) > limit
    ]
    if stale:
        oldest = max(now_s - int(r.get("first_seen_epoch_s", 0)) for r in stale) // 3600
        names = ", ".join(sorted({r["name"] for r in stale})[:6])
        problems.append(
            f"{len(stale)} relevant update(s) pending past one window plus grace (oldest {oldest}h): {names}"
        )
    reboot = state.get("reboot", {})
    since = reboot.get("pending_since_epoch_s")
    if (
        reboot.get("required")
        and since is not None
        and now_s - int(since) > REBOOT_MAX_AGE_SECONDS
    ):
        problems.append(
            f"reboot required for {(now_s - int(since)) // 3600}h (marker or replaced kernel older than 24h)"
        )
    return problems


# ---------------------------------------------------------------------------------------------- run phases


def slot_units() -> list[str] | None:
    rc, out = sh(
        ["systemctl", "list-units", "--plain", "--no-legend", "--all", "gha-slot@*"],
        timeout=30,
    )
    if rc != 0:
        return None
    units = []
    for line in out.splitlines():
        fields = line.split()
        if (
            len(fields) > 3
            and SLOT_UNIT.match(fields[0])
            and fields[2] in ACTIVE_STATES
        ):
            units.append(fields[0])
    return units


def runner_containers() -> list[str] | None:
    rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    return None if rc != 0 else [n for n in out.split() if n.startswith("pc-x86-")]


def slot_busy(unit: str, containers: list[str]) -> bool | None:
    """True when a Runner.Worker runs in the slot's job container, None when the state cannot be told."""
    slot = unit[len("gha-slot@") : -len(".service")]
    prefix = f"pc-x86-{slot}-"
    mine = [
        c
        for c in containers
        if c.startswith(prefix) and re.fullmatch(r"\d{14}", c[len(prefix) :])
    ]
    for container in mine:
        rc, _ = sh(
            ["docker", "exec", container, "pgrep", "-f", "Runner.Worker"], timeout=20
        )
        if rc == 0:
            return True
        if rc not in (1,):
            return None
    return False


def live_agent_containers(names: list[str]) -> list[dict]:
    found = []
    for name in names:
        rc, out = sh(["docker", "top", name, "-eo", "args"], timeout=20)
        agents = (
            sorted(
                {
                    m.group(2)
                    for line in out.splitlines()
                    if (m := AGENT_PROCESS.search(line.strip()))
                }
            )
            if rc == 0
            else []
        )
        if agents:
            found.append({"container": name, "agents": agents})
    return found


def step(report: dict, name: str, status: str, detail: str = "") -> None:
    report["steps"].append(
        {"name": name, "status": status, "detail": detail[:400], "at": ts_ns()}
    )
    sys.stderr.write(f"pc:update {status:7} {name}{': ' + detail if detail else ''}\n")


def new_report(mode: str, run_id: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "report",
        "run_id": run_id,
        "mode": mode,
        "started_at": ts_ns(),
        "finished_at": None,
        "outcome": "running",
        "steps": [],
        "drained_units": [],
        "stopped_containers": [],
        "live_agent_containers": [],
        "reboot": {"required": False, "performed": False, "reason": ""},
        "verification": {},
        "errors": [],
        "returns": [],
    }


def ret(report: dict, code: str, detail: str = "") -> None:
    report["returns"].append({"code": code, "detail": detail[:300]})


def fail(report: dict, code: str, detail: str) -> None:
    report["errors"].append({"code": code, "detail": detail[:300]})
    step(report, code, "failed", detail)


def preflight(report: dict, mode: str) -> bool:
    ok = True
    if (
        not os.path.isfile("/usr/bin/omarchy-update")
        or os.path.realpath(OMARCHY_PATH) != OMARCHY_PATH
    ):
        fail(
            report,
            "omarchy-missing",
            f"/usr/bin/omarchy-update or OMARCHY_PATH={OMARCHY_PATH} is not usable",
        )
        ok = False
    rc, _ = sh(["sudo", "-n", "true"], timeout=15)
    if rc != 0:
        fail(
            report,
            "sudo-unavailable",
            "sudo -n true failed; the unattended window cannot run",
        )
        ok = False
    if "OMARCHY_UPDATE_LOCK_FD" not in os.environ and mode == "run":
        fail(
            report,
            "lock-not-held",
            "run only under `omarchy-update-lock run` (tasks/pc/update wraps it)",
        )
        ok = False
    if ok:
        step(report, "preflight", "ok", f"OMARCHY_PATH={OMARCHY_PATH}, sudo -n ok")
    return ok


def drain(report: dict, cap_s: int, stop: bool) -> bool:
    """Stop idle slots at once; poll busy ones for Runner.Worker until the cap, stopping each the moment it is idle.
    At cap expiry nothing is killed: the caller restores the slots it stopped and reports (exit 5)."""
    units = slot_units()
    if units is None:
        fail(
            report,
            "slot-inventory-failed",
            "systemctl could not list the gha-slot units",
        )
        return False
    deadline = time.monotonic() + cap_s
    remaining = list(units)
    while remaining:
        containers = runner_containers()
        if containers is None:
            fail(report, "docker-unavailable", "docker ps failed while draining")
            return False
        for unit in list(remaining):
            busy = slot_busy(unit, containers)
            if busy is False and (not stop or stop_unit(report, unit)):
                remaining.remove(unit)
            elif busy is None:
                fail(
                    report,
                    "slot-state-unknown",
                    f"{unit}: Runner.Worker state cannot be told",
                )
                return False
        if remaining:
            if time.monotonic() >= deadline:
                fail(
                    report,
                    "drain-cap",
                    f"{', '.join(remaining)} still run a job after {cap_s // 60} min",
                )
                return False
            time.sleep(3)
    step(report, "drain", "ok" if stop else "would", f"{len(units)} slot(s) idle")
    return True


def stop_unit(report: dict, unit: str) -> bool:
    containers = runner_containers()
    if containers is None or slot_busy(unit, containers) is not False:
        # A job arrived between the check and the stop, or Docker did not answer (no container list is
        # not "idle"): keep polling.
        return False
    # Recorded first: a stop that times out half way still leaves the unit for restore().
    report["drained_units"].append(unit)
    rc, out = sh(["sudo", "-n", "systemctl", "stop", unit], timeout=500)
    if rc != 0:
        fail(report, "slot-stop-failed", f"{unit}: {out.strip()[:200]}")
        return False
    return True


def container_unit(name: str) -> str | None:
    """The systemd unit that owns a container: `<name>.service`, loaded, whose ExecStart starts that very
    container (`docker start [-a] <name>` or `docker run ... --name <name>`). None for every other container.
    OSError when systemd cannot be asked: ownership is then unknown, never "unmanaged"."""
    unit = f"{name}.service"
    rc, out = sh(
        ["systemctl", "show", "-p", "LoadState", "-p", "ExecStart", "--", unit],
        timeout=20,
    )
    if rc != 0:
        raise OSError(f"systemctl show {unit} failed: {out.strip()[:150]}")
    if "LoadState=loaded" not in out.splitlines():
        return None
    pattern = (
        rf"docker (?:start (?:-a )?|run [^;]*?--name[= ]){re.escape(name)}(?=[\s;]|$)"
    )
    return unit if re.search(pattern, out) else None


def unit_active(unit: str) -> bool:
    return sh(["systemctl", "is-active", "--quiet", "--", unit], timeout=20)[0] == 0


def container_running(name: str) -> bool | None:
    """True or False as docker says; a removed container (`--rm`) is not running. None when the state
    cannot be read, which callers must not take as stopped."""
    rc, out = sh(["docker", "inspect", "-f", "{{.State.Running}}", name], timeout=20)
    if rc == 0:
        return out.strip() == "true"
    return False if re.search(r"no such (container|object)", out.lower()) else None


def wait_running(name: str, seconds: int = 60) -> bool:
    """A Type=simple unit reports started before docker has started the container: wait for it."""
    deadline = time.monotonic() + seconds
    while True:
        if container_running(name) is True:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def stop_containers(report: dict, dry_run: bool) -> bool:
    rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    if rc != 0:
        fail(report, "docker-unavailable", f"docker ps failed: {out.strip()[:200]}")
        return False
    names = [
        n
        for n in out.split()
        if CONTAINER_NAME.fullmatch(n) and not n.startswith("pc-x86-")
    ]
    agents = live_agent_containers(names)
    report["live_agent_containers"] = agents
    if dry_run:
        report["stopped_containers"] = []
        step(
            report,
            "containers",
            "would",
            f"stop {len(names)} ({', '.join(names) or 'none'}); {len(agents)} hold a live agent",
        )
        return True
    for name in names:
        # Recorded first: a stop that fails half way still leaves the name for restore().
        report["stopped_containers"].append(name)
        try:
            unit = container_unit(name)
        except OSError as exc:
            fail(report, "container-stop-failed", f"{name}: {exc}")
            return False
        if unit and unit_active(unit):
            # A unit-managed container stops through its unit (ExecStop runs docker stop), so the unit
            # is not left active-then-exited and neither restarts it mid-window nor stays inactive after.
            rc, out = sh(["sudo", "-n", "systemctl", "stop", unit], timeout=120)
            if rc == 0 and container_running(name) is not False:
                # systemctl stop succeeds even when ExecStop failed: stop the container itself.
                rc, out = sh(["docker", "stop", "-t", "30", name], timeout=90)
        else:
            rc, out = sh(["docker", "stop", "-t", "30", name], timeout=90)
        if rc != 0:
            fail(report, "container-stop-failed", f"{name}: {out.strip()[:200]}")
            return False
    step(
        report,
        "containers",
        "ok",
        f"stopped {len(names)}; {len(agents)} had a live agent",
    )
    return True


def restore(report: dict) -> bool:
    """Start what this run stopped. Units and containers are restored by name, never by pattern."""
    restored = True
    for unit in report["drained_units"]:
        rc, out = sh(["sudo", "-n", "systemctl", "start", unit], timeout=120)
        step(
            report,
            f"start {unit}",
            "ok" if rc == 0 else "failed",
            "" if rc == 0 else out.strip()[:200],
        )
        if rc != 0:
            restored = False
            fail(report, "restore-failed", f"{unit}: {out.strip()[:200]}")
    for name in report["stopped_containers"]:
        try:
            unit = container_unit(name)
        except OSError as exc:
            restored = False
            fail(report, "restore-failed", f"{name}: {exc}")
            continue
        if unit:
            # Brought back through its unit: `docker start` cannot recreate a --rm container, and a
            # directly started container leaves the declared unit inactive (drift).
            if unit_active(unit) and container_running(name) is True:
                continue
            rc, out = sh(["sudo", "-n", "systemctl", "start", unit], timeout=120)
            if rc == 0 and not (wait_running(name) and unit_active(unit)):
                rc, out = 1, f"{unit} started but it or its container is not running"
        else:
            if container_running(name) is True:
                continue
            rc, out = sh(["docker", "start", name], timeout=60)
        step(
            report,
            f"start {name}",
            "ok" if rc == 0 else "failed",
            "" if rc == 0 else out.strip()[:200],
        )
        if rc != 0:
            restored = False
            fail(report, "restore-failed", f"{name}: {out.strip()[:200]}")
    return restored


def group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # a member runs as root (sudo): it exists
    return True


def sh_settled(argv, timeout, env=None, pass_fds=()):
    """sh() for a step whose every child must be gone before the run goes on (pc:apply-system stops slots
    and runs bootstrap stages below a task runner). The step gets its own process group. At the timeout
    the group gets SIGTERM, which lets the task's exit trap start the drained slots again, and is waited
    for; it is never SIGKILLed, because that would skip the trap.
    Returns sh()'s pair, with 124 for "timed out and ended" and 125 for "timed out and part still runs"."""
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            pass_fds=pass_fds,
            start_new_session=True,
        )
    except FileNotFoundError as exc:
        return 127, str(exc)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out + (err if proc.returncode else "")
    except subprocess.TimeoutExpired:
        pass
    except BaseException:
        # Ctrl-C on a manual run, or any error while waiting: the step is in its own session, so it would
        # run on, detached, with slots stopped and the update lock released. End it before leaving.
        if not end_group(proc):
            sys.stderr.write(
                f"pc:update: {' '.join(argv[:5])} is still running after the interrupt"
                f" (process group {proc.pid}); check the gha-slot units before anything else\n"
            )
        raise
    message = f"timed out after {timeout}s: {' '.join(argv[:3])}"
    if not end_group(proc):
        return 125, message + "; it has not ended"
    return 124, message


def end_group(proc: subprocess.Popen) -> bool:
    """SIGTERM the step's process group and wait for all of it; True when nothing of it is left."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + max(SETTLE_SECONDS, REAP_SECONDS)
    try:
        # The pipes stay open while any descendant lives, so this waits for the whole group.
        proc.communicate(timeout=SETTLE_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    # A member that has exited still counts as alive until its new parent (init, once the step's shell is
    # gone) has reaped it, and one that closed its pipes may still work: ask until the group is empty.
    # Pipes that closed at the very end of the settle time still leave init its time to reap.
    deadline = max(deadline, time.monotonic() + REAP_SECONDS)
    while group_alive(proc.pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def sh_to_completion(argv, timeout, env=None, pass_fds=(), run=None):
    """sh() for a step that must not be cut half way (a pacman transaction, a system-file apply, an image
    build): a termination signal is noted, the child finishes, and the caller raises once it has exited.
    Returns (returncode, output, signals noted)."""
    pending: list[int] = []
    old = {
        sig: signal.signal(sig, lambda signum, frame: pending.append(signum))
        for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        rc, out = (run or sh)(argv, timeout=timeout, env=env, pass_fds=pass_fds)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    return rc, out, pending


# ------------------------------------------------------------------------- system files and runner image


def read_apply_result(rc: int, out: str) -> dict:
    """What one `pc:apply-system` run said, read fail-closed from its exit code and its own closing lines.

    status: `nothing` (plan clean), `changes` (a preview found work), `applied`, `held` (a runner slot,
    user systemd units or firewall content without a check would change), `deferred` (lock, busy slot, checkout not ready: try the next slot) or `failed`. Anything
    not recognised is `failed`, so an unreadable answer never counts as a clean host."""
    lines = [line.strip() for line in out.splitlines()]
    changes = list(
        dict.fromkeys(line[len("CHANGE ") :] for line in lines if line[:7] == "CHANGE ")
    )
    # `FIREWALL kind:name (action)` / `HELD kind:name (reason)`: the name may hold spaces (a firewall rule
    # such as `allow 22/tcp`), so the identity is everything before the first " (".
    held = list(
        dict.fromkeys(
            name
            for name in (
                line.split(" ", 1)[1].split(" (", 1)[0].strip()
                for line in lines
                if line.startswith(("FIREWALL ", "HELD ", "SELF "))
            )
            if name
        )
    )
    result = {
        "status": "failed",
        "changes": changes,
        "held": held,
        "detail": "",
        "rc": rc,
        # The apply itself stops and restarts the idle slots when a protected (RUNNER) resource changes.
        "runner": any(line.startswith("RUNNER ") for line in lines),
        # Declared firewall content this run applies (D157), and the units the task restarted onto
        # changed files (`restart: <unit> (active before, its file changed)`).
        "firewall": any(line.startswith("FWAPPLY ") for line in lines),
        # A restart of ufw or the fence is still queued from an earlier run: it failed then, or was cut.
        "firewall_queued": any(line.startswith("FWAPPLY queue:") for line in lines),
        "restarted": list(
            dict.fromkeys(
                line.split()[1]
                for line in lines
                if line.startswith("restart: ") and "(active before" in line
            )
        ),
    }
    if rc == 0 and "pc:apply-system: nothing to apply" in lines:
        result["status"] = "nothing"
    elif rc == 0 and "pc:apply-system: applied; plan is clean" in lines:
        result["status"] = "applied"
    elif rc == 0 and any(
        line.startswith("pc:apply-system: preview only;") for line in lines
    ):
        result["status"] = "changes"
    elif rc == 6 and held:
        result["status"] = "held"
        result["detail"] = (
            f"firewall content without a check, a runner slot or user systemd units would change ({', '.join(held)}); the whole"
            " system-file apply is held for the owner"
        )
        # A held slot gets no by-hand command: run as is, the manual apply restarts a slot declared stopped
        # and removes a qualification candidate.
        result["remedy"] = (
            "the runner slot procedure in docs/pc-machine-bootstrap.md is followed (stop the slot, or finish"
            " or remove the qualification candidate); do not run pc:apply-system --apply before that"
            if any(line.startswith("HELD ") for line in lines)
            else "it is applied by hand with `mise run pc:apply-system --apply --allow-runner-change`"
        )
    elif rc in APPLY_DEFER_EXITS:
        result["status"] = "deferred"
        result["detail"] = APPLY_DEFER_EXITS[rc]
    else:
        tail = [line for line in lines if line][-2:]
        # A failed apply that carried firewall content says so first: ufw or the fence may be half loaded.
        about = "firewall content was in this apply; " if result["firewall"] else ""
        result["detail"] = f"{about}pc:apply-system rc={rc} {' | '.join(tail)}"[:300]
    return result


def apply_system(checkout: str, apply: bool) -> dict:
    """Preview (or, with `apply`, apply) declared system files through the one guarded path. A runner change
    is allowed because the task itself refuses while a slot is busy and stops the slots for the apply;
    the declared firewall files are applied, too (D157): the task parses them first and restarts ufw or
    the gha-fence onto a changed file. Firewall content it has no check for stays held."""
    argv = ["mise", "-C", checkout, "run", "pc:apply-system"]
    argv += ["--allow-runner-change", "--unattended"]
    # On the host this helper inherits pc:update's own parsed flags (usage_dry_run and friends); the nested
    # task must read only the flags passed here.
    env = {k: v for k, v in os.environ.items() if not k.startswith("usage_")}
    env.update({"MISE_YES": "1", "MISE_ENV": "linux,pc"})
    if not apply:
        return read_apply_result(*sh(argv, timeout=APPLY_TIMEOUT_SECONDS, env=env))
    rc, out, pending = sh_to_completion(
        [*argv, "--apply"], APPLY_TIMEOUT_SECONDS, env=env, run=sh_settled
    )
    result = read_apply_result(rc, out)
    result["signals"] = pending
    # 125: the apply outlived its timeout and the wait after it. Its slots may still be stopped and a
    # bootstrap stage may still be writing, so the run must not go on to stop or update anything.
    result["unsettled"] = rc == 125
    # 7: the task could not start a slot it had drained, or a slot restarted under it. The slots are not in
    # the state this run expects, so it must not stop more of them or update the OS on top.
    result["unrestored"] = rc == 7
    return result


def dockerfile_sha256() -> str:
    with open(RUNNER_DOCKERFILE, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def image_state() -> dict:
    """Is the runner image the recorded build of the Dockerfile on pc? status `current`, `stale` or `unknown`.

    The record (runner-image.json, written only after a successful build) names the Dockerfile's sha256 and the
    image id it produced, so a failed build, a hand-applied Dockerfile and a first run all read as stale."""
    state = {"status": "unknown", "image": None, "image_id": None, "sha256": None}
    try:
        state["sha256"] = dockerfile_sha256()
    except OSError as exc:
        return {**state, "detail": f"cannot read {RUNNER_DOCKERFILE}: {exc}"[:200]}
    rc, out = sh(["sudo", "-n", "jq", "-er", ".image", RUNNER_CONFIG], timeout=20)
    if rc != 0 or not out.strip():
        return {**state, "detail": f"cannot read .image from {RUNNER_CONFIG}"}
    state["image"] = image = out.strip()
    rc, out = sh(["docker", "image", "inspect", "-f", "{{.Id}}", image], timeout=30)
    if rc != 0 and "no such image" not in out.lower():
        return {**state, "detail": f"docker image inspect failed: {out.strip()[:150]}"}
    state["image_id"] = out.strip() if rc == 0 else None
    record = read_json(os.path.join(STATE_DIR, "runner-image.json"))
    if state["image_id"] is None:
        reason = "the image does not exist"
    elif not isinstance(record, dict):
        reason = "no build is recorded for the Dockerfile on pc"
    elif record.get("dockerfile_sha256") != state["sha256"]:
        reason = "the Dockerfile changed since the recorded build"
    elif record.get("image") != image or record.get("image_id") != state["image_id"]:
        reason = "the image is not the recorded build"
    else:
        return {**state, "status": "current", "detail": f"{image} is current"}
    return {**state, "status": "stale", "detail": reason}


def build_image(report: dict, image: dict) -> bool:
    """`gha-slot build` (docker build -t): the tag moves only when the build succeeds, so a failure leaves the
    old image and the running slots as they were. The record is written last."""
    rc, out, pending = sh_to_completion(
        ["sudo", "-n", GHA_SLOT, "build"], BUILD_TIMEOUT_SECONDS
    )
    if pending:
        step(report, "runner-image", "ok" if rc == 0 else "failed", f"rc={rc}")
        raise SystemExit(128 + pending[0])
    if rc != 0:
        tail = " | ".join(out.strip().splitlines()[-2:])
        fail_step(
            report,
            "runner-image",
            "image-build-failed",
            f"build of {image['image']} failed, the old image stays: rc={rc} {tail}",
        )
        return False
    rc, out = sh(
        ["docker", "image", "inspect", "-f", "{{.Id}}", image["image"]], timeout=30
    )
    # No record and no swap unless the build is proven to be of the Dockerfile that was hashed: the image
    # id must be readable, and the Dockerfile must not have been replaced while the build ran.
    unproven = ""
    if rc != 0:
        unproven = f"its image id could not be read (rc={rc})"
    else:
        try:
            same = dockerfile_sha256() == image["sha256"]
        except OSError:
            same = False
        if not same:
            unproven = "the Dockerfile changed while it ran"
    if unproven:
        fail_step(
            report,
            "runner-image",
            "image-build-failed",
            f"build of {image['image']} finished but {unproven}; the tag may have moved,"
            " nothing is recorded, so the next run after the failure backoff builds again",
        )
        return False
    write_json(
        os.path.join(STATE_DIR, "runner-image.json"),
        {
            "dockerfile_sha256": image["sha256"],
            "image": image["image"],
            "image_id": out.strip(),
            "built_at": ts_ns(),
        },
    )
    step(report, "runner-image", "ok", f"rebuilt {image['image']} ({image['detail']})")
    return True


def fail_step(report: dict, name: str, code: str, detail: str) -> None:
    """fail() under the step's own name, so the owner's notice reads it by that name."""
    report["errors"].append({"code": code, "detail": detail[:300]})
    step(report, name, "failed", detail)


def image_would_rebuild(system: dict, image: dict) -> bool:
    return image["status"] == "stale" or (
        system["status"] == "changes"
        and any(c.endswith(f"file:{RUNNER_DOCKERFILE}") for c in system["changes"])
    )


def describe_system(report: dict, system: dict, image: dict) -> None:
    """The two steps a dry run or an idle tick prints: what the system-file apply and the image step would do."""
    status, changes = system["status"], system["changes"]
    if status == "nothing":
        step(report, "system-files", "ok", "nothing to apply")
    elif status == "changes":
        listed = ", ".join(changes) or "queued restarts only"
        step(
            report,
            "system-files",
            "would",
            f"apply {len(changes)} change(s): {listed}"
            + (
                "; pc:apply-system stops the idle runner slots for it and starts them again"
                if system.get("runner")
                else ""
            )
            + (
                "; firewall content: the declared rule files are parsed first (ip[6]tables-restore --test),"
                " then ufw or the gha-fence is restarted onto a changed file"
                if system.get("firewall")
                else ""
            ),
        )
    elif status in ("held", "deferred"):
        step(report, "system-files", "skipped", system["detail"])
    else:
        step(report, "system-files", "failed", system["detail"])
    if image_would_rebuild(system, image):
        why = (
            image["detail"]
            if image["status"] == "stale"
            else "its Dockerfile is among the changes"
        )
        step(
            report,
            "runner-image",
            "would",
            f"rebuild {image['image'] or 'the runner image'} ({why}), then restart the idle slots onto it",
        )
    elif image["status"] == "current":
        step(report, "runner-image", "ok", image["detail"])
    else:
        step(report, "runner-image", "failed", image["detail"])


def run_system(report: dict, system: dict, checkout: str) -> dict:
    """Apply the previewed system-file drift, then rebuild a stale runner image. Nothing here stops a slot:
    pc:apply-system drains and restores its own, and a failed build leaves the old image tagged.
    Returns {ok, applied, rebuilt, system: the last pc:apply-system answer}."""
    done = {"ok": True, "applied": False, "rebuilt": False}
    tried = system["status"] == "changes"
    # Firewall content in play, from the preview as well: an apply that timed out answers with no lines.
    preview = system
    if tried:
        system = apply_system(checkout, apply=True)
        if system.get("signals"):
            step(report, "system-files", "ok", f"interrupted: {system['status']}")
            raise SystemExit(128 + system["signals"][0])
    done["system"] = system
    done["unsettled"] = bool(system.get("unsettled"))
    done["unrestored"] = bool(system.get("unrestored"))
    status, changes = system["status"], system["changes"]
    firewall = bool(preview.get("firewall") or system.get("firewall"))
    queued = bool(preview.get("firewall_queued") or system.get("firewall_queued"))
    # The firewall is in doubt when an answer that involved it is a failure, or when a restart of ufw or
    # the fence is still queued and this run did not get it through. A failed image build is not that.
    done["firewall_doubt"] = (firewall and status == "failed") or (
        queued and status != "applied"
    )
    if status == "applied":
        done["applied"] = True
        listed = ", ".join(changes) or "queued restarts"
        restarted = system.get("restarted") or []
        step(
            report,
            "system-files",
            "ok",
            f"applied {len(changes)} change(s): {listed}"
            + (f"; restarted {', '.join(restarted)}" if restarted else "")
            + (
                "; firewall content was among them, check `mise run pc:doctor`"
                if system.get("firewall")
                else ""
            ),
        )
    elif status == "nothing":
        step(report, "system-files", "ok", "nothing to apply")
    elif status in ("held", "deferred"):
        step(report, "system-files", "skipped", system["detail"])
    else:
        done["ok"] = False
        code = "system-apply-failed" if tried else "system-check-failed"
        fail_step(report, "system-files", code, system["detail"] or status)
    if status not in ("applied", "nothing", "held"):
        step(
            report, "runner-image", "skipped", "not checked: system files did not apply"
        )
        return done
    image = image_state()
    if image["status"] == "current":
        step(report, "runner-image", "ok", image["detail"])
    elif image["status"] == "stale":
        done["rebuilt"] = build_image(report, image)
        done["ok"] = done["ok"] and done["rebuilt"]
    else:
        done["ok"] = False
        fail_step(report, "runner-image", "system-check-failed", image["detail"])
    return done


def system_note(report: dict) -> str:
    """What the owner's notice says about system files and the runner image: applied, rebuilt or not needed."""
    parts = []
    for name, label in (
        ("system-files", "system files"),
        ("runner-image", "runner image"),
    ):
        found = [s for s in report["steps"] if s["name"] == name]
        if found:
            parts.append(f"{label}: {found[-1]['detail'] or found[-1]['status']}")
    return "".join(f"; {part}" for part in parts)


STUCK_TICKS = 3  # 30-minute window slots: a blip is silent, an hour of the same blocker is told once


def notify_stuck(report: dict, key: str, text: str, after: int) -> None:
    """One notice for a blocker that stays the same across `after` consecutive scheduled ticks, never one per
    tick. The streak (system-stuck.json) restarts when the blocker changes and is cleared by a clean tick."""
    path = os.path.join(STATE_DIR, "system-stuck.json")
    record = read_json(path)
    same = isinstance(record, dict) and record.get("key") == key
    count = (record.get("count", 0) if same else 0) + 1
    notified = bool(same and record.get("notified"))
    if not notified and count >= after:
        before = len(report["errors"])
        notify(report, text)
        notified = len(report["errors"]) == before
    write_json(path, {"key": key, "count": count, "notified": notified})


def quiet_exit(
    report: dict, system: dict, image: dict | None = None, count: bool = True
) -> int:
    """A scheduled tick that changed nothing: print the report, write no last-report (so no failure backoff
    that would also block a real update) and send no routine notice. A blocker that persists is told once."""
    status = system["status"]
    by_hand = "`mise run pc:apply-system --apply --allow-runner-change`"
    unknown_image = image is not None and image["status"] == "unknown"
    if status == "held":
        notify_stuck(
            report,
            "held:" + ",".join(sorted(system["held"])),
            f"pc update: {system['detail'][:260]}; no declared system file is applied until "
            + system.get("remedy", f"it is applied by hand with {by_hand}"),
            1,
        )
        report["outcome"] = "deferred"
        ret(report, "deferred", system["detail"])
    elif status == "failed" or unknown_image or system.get("rc") == 3:
        # Not readable or not ready (a dirty checkout, a fetch that failed, Docker not answering).
        from_task = status == "failed" or system.get("rc") == 3
        detail = system["detail"] if from_task or not image else image["detail"]
        notify_stuck(
            report,
            # Keyed by the kind of blocker, not its text: an error tail can differ from tick to tick.
            f"blocked:{status}:{system.get('rc')}:{unknown_image}",
            f"pc update: system files and the runner image are not being applied for"
            f" {STUCK_TICKS} window slots: {detail[:260]}",
            STUCK_TICKS,
        )
        report["outcome"] = "deferred"
        ret(report, "deferred", detail)
    elif status == "deferred":
        if system.get("rc") == 75 and count:
            # A lock is held for seconds or minutes. One that stays across slots (a hung sync, a leaked
            # descriptor) would hold system files and OS updates back for ever without a word. A run by
            # hand (count False) is not a window slot and leaves the streak alone.
            notify_stuck(
                report,
                "locked:75",
                f"pc update has waited {STUCK_TICKS} window slots for a lock: {system['detail'][:260]};"
                " neither system files nor OS updates run until it is released",
                STUCK_TICKS,
            )
        report["outcome"] = "deferred"
        ret(report, "deferred", system["detail"])
    else:
        stuck_path = os.path.join(STATE_DIR, "system-stuck.json")
        if os.path.exists(stuck_path):
            os.unlink(stuck_path)
        report["outcome"] = "ok"
        ret(report, "nothing-relevant")
    report["finished_at"] = ts_ns()
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def run_update(report: dict) -> bool:
    fd = int(os.environ["OMARCHY_UPDATE_LOCK_FD"])
    env = {
        **os.environ,
        "OMARCHY_PATH": OMARCHY_PATH,
        "OMARCHY_UPDATE_UNATTENDED": "1",
        "MISE_YES": "1",
    }
    # A termination signal must not make subprocess.run SIGKILL the update half way through a pacman
    # transaction: note it, let the update finish, then raise once the child has exited.
    rc, out, pending = sh_to_completion(
        ["omarchy-update", "-y"], UPDATE_TIMEOUT_SECONDS, env=env, pass_fds=(fd,)
    )
    if pending:
        step(report, "omarchy-update", "ok" if rc == 0 else "failed", f"rc={rc}")
        raise SystemExit(128 + pending[0])
    tail = " | ".join(out.strip().splitlines()[-3:])
    step(report, "omarchy-update", "ok" if rc == 0 else "failed", f"rc={rc} {tail}")
    if rc != 0:
        report["errors"].append(
            {"code": "update-failed", "detail": f"rc={rc} {tail}"[:300]}
        )
    return rc == 0


def notify(report: dict, text: str) -> None:
    priority = "high" if report["outcome"] != "ok" else "default"
    rc, out = sh(["sudo", "-n", NOTIFY, priority, text], timeout=30)
    if rc != 0:
        report["errors"].append({"code": "notify-failed", "detail": out.strip()[:200]})


def verification(report: dict, checkout: str) -> None:
    """pc:doctor and the pc ready table, the same commands the owner reads."""
    commands = {
        "pc-doctor": ["mise", "-C", checkout, "run", "pc:doctor"],
        "ready-table": [
            "mise",
            "-C",
            checkout,
            "run",
            "ready:table",
            "--targets",
            "pc",
            "--no-save",
        ],
    }
    for name, argv in commands.items():
        rc, out = sh(argv, timeout=900, env={**os.environ, "MISE_YES": "1"})
        report["verification"][name] = {
            "exit": rc,
            "tail": " | ".join(out.strip().splitlines()[-4:])[:400],
        }
        step(report, name, "ok" if rc == 0 else "failed", f"exit {rc}")


def failed_verification_note(report: dict) -> str:
    """Names the verification commands that failed, so the owner's notice says what to look at."""
    names = [n for n, v in report["verification"].items() if v["exit"]]
    return f" (verification failed: {', '.join(names)})" if names else ""


def finish(report: dict, outcome: str, text: str, state_path: str, send: bool) -> int:
    text += system_note(report)
    system_steps = [s for s in report["steps"] if s["name"] == "system-files"]
    if outcome == "ok" and system_steps and system_steps[-1]["status"] == "ok":
        # A run whose system-file step applied or found nothing ends a blocker streak, like a clean idle
        # tick does. Drift that is still held or deferred keeps its record, so it is not told twice.
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(STATE_DIR, "system-stuck.json"))
    report["outcome"] = outcome
    report["finished_at"] = ts_ns()
    ret(
        report,
        {"ok": "updated", "busy": "aborted", "refused": "refused"}.get(
            outcome, "failed"
        ),
        text,
    )
    path = os.path.join(STATE_DIR, "reports", f"{report['run_id']}.json")
    write_json(path, report)
    if outcome != "refused":
        # A refusal changed nothing: it must not erase the last real run, whose failure drives the backoff.
        write_json(os.path.join(STATE_DIR, "last-report.json"), report)
    if os.path.exists(state_path):
        if any(e.get("code") == "restore-failed" for e in report["errors"]):
            # Workloads are still stopped: keep the record so the next resume retries the restore.
            kept = read_json(state_path)
            if isinstance(kept, dict):
                kept["phase"] = "draining"
                # The record on disk predates the drain: carry the units and containers this run stopped.
                for key in ("drained_units", "stopped_containers"):
                    kept["report"][key] = list(report[key])
                write_json(state_path, kept)
        else:
            os.unlink(state_path)
    if send:
        notify(report, text)
        write_json(path, report)
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return {"ok": EXIT_OK, "busy": EXIT_BUSY, "refused": EXIT_REFUSED}.get(
        outcome, EXIT_FAILED
    )


def refresh_detect(report: dict) -> None:
    """Re-read the pending list after the update so verification and the doctor see the new state."""
    try:
        state = detect()
        step(report, "detect", "ok", f"{len(state['relevant'])} relevant pending")
    except Exception as exc:  # the report must still finish
        step(report, "detect", "failed", str(exc)[:200])


def recent_failure(now_s: float) -> bool:
    """A scheduled run does not retry for 20 hours after a failed one: every try interrupts runners and containers."""
    path = os.path.join(STATE_DIR, "last-report.json")
    last = read_json(path)
    if not isinstance(last, dict) or last.get("outcome") != "failed":
        return False
    try:
        return now_s - os.stat(path).st_mtime < FAILURE_BACKOFF_SECONDS
    except OSError:
        return False


def checkout_dir() -> str:
    return os.path.expanduser("~/dev/dotfiles-v2")


def cmd_plan(args) -> int:
    report = new_report("plan", time.strftime("%Y%m%dT%H%M%S"))
    state = detect()
    units = slot_units()
    containers = runner_containers() or []
    busy = [u for u in (units or []) if slot_busy(u, containers) is not False]
    rc, out = sh(["docker", "ps", "--format", "{{.Names}}"], timeout=30)
    names = [n for n in out.split() if rc == 0 and not n.startswith("pc-x86-")]
    report["live_agent_containers"] = live_agent_containers(names)
    report["stopped_containers"] = names
    report["drained_units"] = list(units or [])
    reboot = state["reboot"]
    report["reboot"] = {
        "required": reboot["required"],
        "performed": False,
        "reason": "marker or kernel mismatch now",
    }
    step(
        report,
        "pending",
        "ok",
        f"{state['total_pending']} pending, {len(state['relevant'])} relevant",
    )
    step(
        report,
        "drain",
        "would",
        f"stop {len(units or [])} slot(s); busy now: {', '.join(busy) or 'none'}",
    )
    step(
        report,
        "containers",
        "would",
        f"stop {len(names)}; live agents in {len(report['live_agent_containers'])}",
    )
    step(report, "omarchy-update", "would", "omarchy update -y (not run by a plan)")
    step(
        report,
        "reboot",
        "would",
        "only when the marker or a kernel mismatch says so after the update",
    )
    report["outcome"] = "ok"
    report["finished_at"] = ts_ns()
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def _run_mutating(
    args, report, state, state_path, mode, reboot_owed, system, os_work
) -> int:
    # System files and the image come first, while Docker is known good and before anything is stopped:
    # declared slot services are `running`, so a slot this run had stopped would itself read as drift.
    done = run_system(report, system, args.checkout or checkout_dir())
    if done.get("unsettled"):
        # The apply is still running: stopping slots or containers or updating under it is not safe.
        return finish(
            report,
            "failed",
            "pc update stopped: the system-file apply timed out and has not ended; nothing else was run."
            " Check the gha-slot units and `mise run pc:doctor`",
            state_path,
            True,
        )
    if done.get("unrestored"):
        return finish(
            report,
            "failed",
            "pc update stopped: the system-file apply left a runner slot stopped or restarted (exit 7);"
            " nothing else was run. Check the gha-slot units and `mise run pc:doctor`",
            state_path,
            True,
        )
    if done.get("firewall_doubt"):
        # A failed apply or preview that carried firewall content (a rule file the check rejected, a failed
        # or timed-out restart of ufw or the fence), or a firewall restart still queued from an earlier
        # night that this run could not retry: ufw may be half loaded. An OS update could end in a reboot,
        # and the boot would start ufw from the same file with nobody watching, so nothing else runs.
        if done["system"]["status"] in ("held", "deferred"):
            # Not this run's failure (a busy slot, a hold): the next slot retries; the hold is told once.
            quiet_exit(report, done["system"], count=args.scheduled)
            return EXIT_OK if args.scheduled else EXIT_BUSY
        return finish(
            report,
            "failed",
            "pc update stopped: a system-file apply with firewall content failed or a firewall restart is"
            " still queued; no slot or container was stopped and no OS update or reboot was run. Check"
            " `systemctl status ufw gha-fence` on pc and `mise run pc:doctor`",
            state_path,
            True,
        )
    if done["system"].get("rc") == 75 and not done["rebuilt"]:
        # Another pc:sync or pc:apply-system (or a gha-slot config edit) holds its lock right now: stopping
        # slots and containers and updating the OS under it is not safe. Nothing was touched; try the next
        # slot. A run by hand says so with the lock exit code instead of 0.
        quiet_exit(report, done["system"], count=args.scheduled)
        return EXIT_OK if args.scheduled else EXIT_LOCKED
    if not os_work and done["ok"] and not done["applied"] and not done["rebuilt"]:
        # Held, deferred, or the drift went away since the preview: nothing changed.
        return quiet_exit(report, done["system"])
    if not os_work and not done["rebuilt"]:
        # Nothing was stopped and nothing needs a restart: verify and tell the owner what was applied.
        verification(report, checkout_dir())
        ok = done["ok"] and not any(v["exit"] for v in report["verification"].values())
        return finish(
            report,
            "ok" if ok else "failed",
            f"pc update {'ok' if ok else 'FAILED'}: {len(report['steps'])} steps"
            f"{failed_verification_note(report)}",
            state_path,
            True,
        )
    write_json(
        state_path,
        {
            "phase": "draining",
            "run_id": report["run_id"],
            "mode": mode,
            "report": report,
            "since": int(time.time()),
        },
    )
    # With only a rebuilt image this drain is the swap: the build already succeeded, so the idle slots are
    # stopped and started again to take the new image (a slot that stays busy keeps running and takes it
    # at its next job).
    if not drain(report, args.drain_cap_minutes * 60, stop=True):
        restore(report)
        capped = bool(report["errors"]) and report["errors"][-1]["code"] == "drain-cap"
        return finish(
            report,
            "busy" if capped else "failed",
            "pc update aborted: runners did not drain; slots restored"
            if capped
            else "pc update failed while draining; slots restored",
            state_path,
            True,
        )
    if os_work and not stop_containers(report, False):
        restore(report)
        return finish(
            report,
            "failed",
            "pc update aborted: containers did not stop; everything restored",
            state_path,
            True,
        )
    if not os_work:
        updated = True  # image swap only: no container stop, no update, no reboot
    elif state["relevant"] or not reboot_owed:
        updated = run_update(report)
    else:
        step(
            report,
            "omarchy-update",
            "skipped",
            "nothing pending; only a reboot is owed",
        )
        updated = True
    reboot = reboot_state(int(time.time()), state["reboot"])
    report["reboot"] = {
        "required": reboot["required"],
        "performed": False,
        "reason": "marker"
        if reboot["marker"]
        else "kernel mismatch"
        if reboot["kernel_mismatch"]
        else "",
    }
    if os_work and updated and reboot["required"]:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            boot_id = handle.read().strip()
        # The state file says the reboot happened (resume reads it); the live report only says so once
        # systemctl accepted the command, so a crash before that still restores.
        saved = json.loads(json.dumps(report))
        saved["reboot"]["performed"] = True
        saved["steps"].append(
            {
                "name": "reboot",
                "status": "ok",
                "detail": "rebooting; pc-update-resume finishes the run",
                "at": ts_ns(),
            }
        )
        write_json(
            state_path,
            {
                "phase": "rebooting",
                "run_id": report["run_id"],
                "mode": mode,
                "boot_id": boot_id,
                "report": saved,
                "since": int(time.time()),
            },
        )
        rc, out = sh(["sudo", "-n", "systemctl", "reboot"], timeout=60)
        if rc == 0:
            report["reboot"]["performed"] = True
        else:
            fail(report, "reboot-failed", out.strip()[:200])
            restore(report)
            return finish(
                report, "failed", "pc update: reboot command failed", state_path, True
            )
        return EXIT_OK
    restored = restore(report)
    if os_work:
        refresh_detect(report)
    verification(report, checkout_dir())
    ok = (
        restored
        and updated
        and done["ok"]
        and not any(v["exit"] for v in report["verification"].values())
    )
    return finish(
        report,
        "ok" if ok else "failed",
        f"pc update {'ok' if ok else 'FAILED'}: {len(report['steps'])} steps"
        f"{failed_verification_note(report)}",
        state_path,
        True,
    )


def cmd_run(args) -> int:
    mode = "dry-run" if args.dry_run else "run"
    report = new_report(mode, time.strftime("%Y%m%dT%H%M%S"))
    state_path = os.path.join(STATE_DIR, "run.json")
    if not preflight(report, "run"):
        return finish(
            report,
            "refused",
            "pc update refused at preflight",
            state_path,
            send=not args.dry_run,
        )
    prior = read_json(state_path)
    if isinstance(prior, dict) and not args.dry_run:
        # This run holds Omarchy's lock, so no other run is alive: a leftover run.json is a dead run. Only a
        # reboot that was just issued is still in flight.
        in_flight = (
            prior.get("phase") == "rebooting"
            and read_boot_id() == prior.get("boot_id")
            and time.time() - float(prior.get("since", 0)) < REBOOT_WAIT_SECONDS
        )
        if in_flight:
            fail(report, "reboot-pending", "a reboot was just issued; refusing")
            return finish(
                report, "refused", "pc update refused: a reboot is pending", "", False
            )
        return cmd_resume(args)
    state = detect()
    reboot_owed = state["reboot"]["required"]
    # A manual run always updates; a scheduled one only when the detector or a owed reboot says so.
    os_work = bool(state["relevant"]) or reboot_owed or not args.scheduled
    # The backoff comes before the system check, so a check that keeps failing sends one notice a night.
    if args.scheduled and recent_failure(time.time()):
        step(report, "scheduled", "skipped", "backing off after a failed run")
        report["outcome"] = "deferred"
        ret(report, "deferred", "backoff")
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK
    # Non-mutating: the pc:apply-system preview and the image record. Both run before any slot is touched.
    system = apply_system(args.checkout or checkout_dir(), apply=False)
    image = image_state()
    system_work = system["status"] == "changes" or image["status"] == "stale"
    # An unreadable preview with no update pending is not a run: it waits for the next slot (told once when it
    # persists) and writes no failed report, whose backoff would also hold a real update back for 20 hours.
    unreadable = system["status"] == "failed"
    if args.scheduled and not os_work and (not system_work or unreadable):
        step(report, "scheduled", "skipped", "nothing relevant is pending")
        describe_system(report, system, image)
        if args.dry_run:
            # A dry run only describes: no notice, no streak, no state.
            ret(report, "dry-run")
            report["outcome"] = "ok"
            report["finished_at"] = ts_ns()
            sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            return EXIT_OK
        return quiet_exit(report, system, image)
    if args.scheduled:
        containers = runner_containers() or []
        busy = [
            u for u in (slot_units() or []) if slot_busy(u, containers) is not False
        ]
        if busy:
            step(
                report,
                "scheduled",
                "skipped",
                f"runner job active on {', '.join(busy)}; retried at the next slot",
            )
            report["outcome"] = "deferred"
            ret(report, "deferred", ", ".join(busy))
            sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
            return EXIT_OK
    if args.dry_run:
        describe_system(report, system, image)
        busy = [
            u
            for u in (slot_units() or [])
            if slot_busy(u, runner_containers() or []) is not False
        ]
        if os_work or image_would_rebuild(system, image):
            step(
                report,
                "drain",
                "would",
                f"stop {len(slot_units() or [])} slot(s); busy now: {', '.join(busy) or 'none'}"
                f" (a real run waits up to {args.drain_cap_minutes} min)",
            )
        if os_work:
            stop_containers(report, True)
            step(
                report,
                "omarchy-update",
                "would",
                "omarchy update -y; skipped by --dry-run",
            )
            step(
                report,
                "reboot",
                "would",
                "only if the marker or a kernel mismatch says so; skipped by --dry-run",
            )
        ret(report, "dry-run")
        report["outcome"] = "ok"
        report["finished_at"] = ts_ns()
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK

    def on_term(signum, frame):
        raise SystemExit(128 + signum)

    saved = {
        sig: signal.signal(sig, on_term) for sig in (signal.SIGTERM, signal.SIGHUP)
    }
    try:
        return _run_mutating(
            args, report, state, state_path, mode, reboot_owed, system, os_work
        )
    except (
        BaseException
    ) as exc:  # SystemExit from a signal included: never leave slots stopped
        if report["reboot"]["performed"]:
            raise  # the host is going down; resume restores after the boot
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        fail(report, "update-failed", f"interrupted: {exc!r}")
        restore(report)
        return finish(
            report,
            "failed",
            "pc update failed unexpectedly; restored",
            state_path,
            True,
        )
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def read_boot_id() -> str:
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def wait_docker(report: dict, quiet: bool = False) -> bool:
    """After a boot Docker needs a moment: restoring containers before it answers loses them."""
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if sh(["docker", "info"], timeout=20)[0] == 0:
            return True
        time.sleep(5)
    if not quiet:
        fail(report, "docker-unavailable", "docker did not answer within 5 minutes")
    return False


def cmd_resume(args) -> int:
    state_path = os.path.join(STATE_DIR, "run.json")
    state = read_json(state_path)
    if isinstance(state, dict) and state.get("phase") == "draining":
        # A run that died before the reboot step (power loss, kill -9): put back what it stopped.
        report = state["report"]
        fail(report, "update-failed", "a previous run stopped without finishing")
        wait_docker(report)
        restore(report)
        return finish(
            report, "failed", "pc update: recovered an unfinished run", state_path, True
        )
    if not isinstance(state, dict) or state.get("phase") != "rebooting":
        report = new_report("run", time.strftime("%Y%m%dT%H%M%S"))
        step(report, "resume", "skipped", "nothing to resume")
        ret(report, "nothing-relevant")
        report["outcome"] = "ok"
        report["finished_at"] = ts_ns()
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return EXIT_OK
    report = state["report"]
    boot_id = read_boot_id()
    if boot_id == state.get("boot_id"):
        if time.time() - state.get("since", 0) > REBOOT_WAIT_SECONDS:
            fail(report, "reboot-missing", "the host did not reboot within 15 minutes")
            restore(report)
            return finish(
                report,
                "failed",
                "pc update: the reboot never happened; slots restored",
                state_path,
                True,
            )
        return EXIT_OK
    docker_up = wait_docker(report, quiet=True)
    if os.path.isfile(os.path.join(OMARCHY_STATE, "reboot-required")):
        sh(["omarchy-state", "clear", "reboot-required"], timeout=15)
    if docker_up:
        step(report, "boot", "ok", "new boot id; docker answers")
    else:
        fail(report, "docker-unavailable", "docker did not answer within 5 minutes")
    restore(report)
    refresh_detect(report)
    verification(report, checkout_dir())
    ok = not report["errors"] and not any(
        v["exit"] for v in report["verification"].values()
    )
    return finish(
        report,
        "ok" if ok else "failed",
        f"pc update {'ok' if ok else 'FAILED'} after reboot"
        f"{failed_verification_note(report)}",
        state_path,
        True,
    )


def cmd_detect(args) -> int:
    document = detect()
    sys.stdout.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
    return EXIT_OK


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="pc_update", description=__doc__.split("\n")[0]
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("detect")
    sub.add_parser("plan")
    sub.add_parser("resume")
    run = sub.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--scheduled", action="store_true")
    run.add_argument("--drain-cap-minutes", type=int, default=DEFAULT_DRAIN_CAP_MINUTES)
    run.add_argument(
        "--checkout",
        default="",
        help="checkout whose pc:apply-system task is run (default: pc's own checkout)",
    )
    args = parser.parse_args(argv)
    return {
        "detect": cmd_detect,
        "plan": cmd_plan,
        "run": cmd_run,
        "resume": cmd_resume,
    }[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
