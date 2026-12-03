"""Registry loading, target access, inventory collection and drift for the fleet tasks.

Every probe goes through an injectable runner so tests never touch Docker, Tart or ssh.
"""

from __future__ import annotations

import fnmatch
import math
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import orjson

from dotfiles_py.generated.fleet_registry_schema import (
    FleetHost,
    FleetKind,
    FleetLifecycle,
    FleetRegistry,
    FleetRetention,
    FleetWorkload,
)
from dotfiles_py.generated.fleet_status_schema import (
    FleetDiskLevel,
    FleetDiskReading,
    FleetDrift,
    FleetObservation,
    FleetReclaimable,
)

DEFAULT_REGISTRY = (
    Path(__file__).resolve().parents[2] / "assets" / "fleet-registry.json"
)
VM_NAME = "dotfiles-v2-macos"
MAC_DOCKER_CONTEXT = "desktop-linux"
# pc runs the engine on its own `default` context and builder; pinning both keeps a stray
# DOCKER_HOST/DOCKER_CONTEXT or `docker buildx use` from steering inventory or prunes elsewhere.
PC_DOCKER_CONTEXT = "default"
# `--context` alone does not pin the engine: DOCKER_HOST (and the TLS variables) override the
# default context's endpoint, so every docker call runs with them cleared.
DOCKER_ENV_CLEAR = (
    "env",
    "-u",
    "DOCKER_HOST",
    "-u",
    "DOCKER_CONTEXT",
    "-u",
    "DOCKER_TLS_VERIFY",
    "-u",
    "DOCKER_CERT_PATH",
    # A context name resolves through DOCKER_CONFIG, and buildx through its own overrides.
    "-u",
    "DOCKER_CONFIG",
    "-u",
    "BUILDX_CONFIG",
    "-u",
    "BUILDX_BUILDER",
)
PC_DOCKER_ENDPOINT = "unix:///var/run/docker.sock"
# Batch size for ID lists passed on one docker command line (stays far below ARG_MAX).
ID_BATCH = 100
# Provisioned by the VM and pc bootstraps; a guest or Linux box without one is not a fleet host.
VM_MARKER = Path(".config/dotfiles-v2/vm-env.sh")
PC_MARKER = Path(".config/dotfiles-v2/pc-env.sh")
MAC_DATA_PATH = "/System/Volumes/Data"
RUNNING_STATES = frozenset({"running", "restarting", "paused"})

type Runner = Callable[[Sequence[str], float], tuple[int, str, str]]


def default_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    """Run *argv* with stdin closed and return `(rc, stdout, stderr)`; never raises."""
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return 127, "", f"command not found: {argv[0]}"
    except subprocess.TimeoutExpired as expired:
        # Keep what the command printed before it stalled; the timeout line goes last on stderr.
        def text(raw: str | bytes | None) -> str:
            return (
                raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw or ""
            )

        err = text(expired.stderr)
        note = f"timed out after {timeout:.0f}s: {shlex.join(argv)}"
        return (
            124,
            text(expired.stdout),
            f"{err.rstrip()}\n{note}" if err.strip() else note,
        )
    except OSError as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def load_registry(path: Path | None = None) -> FleetRegistry:
    """Load and validate the registry; raises ValueError with the reason on any defect."""
    target = path or DEFAULT_REGISTRY
    try:
        raw = orjson.loads(target.read_bytes())
    except (OSError, orjson.JSONDecodeError) as exc:
        raise ValueError(f"cannot read {target}: {exc}") from exc
    try:
        registry = FleetRegistry.model_validate(raw)
    except ValueError as exc:
        raise ValueError(
            f"{target} does not match fleet_registry.schema.json: {exc}"
        ) from exc
    retention = registry.retention
    if retention.disk_warn_percent >= retention.disk_fail_percent:
        raise ValueError(f"{target}: disk_warn_percent must be below disk_fail_percent")
    return registry


class Target:
    """How to reach one fleet host from the machine running the task."""

    def __init__(self, host: FleetHost, prefix: Sequence[str], *, local: bool) -> None:
        self.host = host
        self.prefix = list(prefix)
        self.local = local

    def argv(self, cmd: Sequence[str]) -> list[str]:
        """Wrap *cmd* for this target; remote commands are passed as one shell-quoted string."""
        if self.local:
            return list(cmd)
        return [*self.prefix, shlex.join(cmd)]

    def docker(self) -> list[str]:
        return [*DOCKER_ENV_CLEAR, "docker", "--context", self.builder()]

    def builder(self) -> str:
        """Docker context and BuildKit builder of this target (they share a name)."""
        return MAC_DOCKER_CONTEXT if self.host is FleetHost.MAC else PC_DOCKER_CONTEXT

    def data_path(self) -> str:
        return "/" if self.host is FleetHost.PC else MAC_DATA_PATH


class HostProbeError(RuntimeError):
    """The machine identity probe itself failed (distinct from a proven non-fleet host)."""


def detect_local_host(
    runner: Runner,
    platform: str | None = None,
    home: Path | None = None,
    root: Path | None = None,
) -> FleetHost | None:
    """Return the fleet host this machine provably is, else None (never guess).

    The Mac is bare metal (`kern.hv_vmm_present` 0). The VM and pc must also carry the marker
    their bootstrap provisions, so any other macOS guest or Linux box never qualifies.
    """
    plat = platform or sys.platform
    base = home if home is not None else Path.home()
    if plat == "darwin":
        rc, out, err = runner(["sysctl", "-n", "kern.hv_vmm_present"], 10.0)
        value = out.strip()
        if rc != 0 or value not in ("0", "1"):
            # A broken probe is not a verdict: on the real Mac it must not read as "not a fleet
            # host" and silently disable the schedule.
            raise HostProbeError(
                f"kern.hv_vmm_present probe failed (rc={rc}, value={value!r}): {err.strip()[:120]}"
            )
        if value == "0":
            return FleetHost.MAC
        return FleetHost.VM if (base / VM_MARKER).is_file() else None
    if plat.startswith("linux"):
        fs = root if root is not None else Path("/")
        if (fs / ".dockerenv").exists() or (fs / "run/.containerenv").exists():
            return None
        return FleetHost.PC if (base / PC_MARKER).is_file() else None
    return None


def resolve_target(
    host: FleetHost, local: FleetHost | None, ssh_host: str = "pc"
) -> Target:
    """Local when *host* is this machine; pc over ssh; the VM through `tart exec` from the Mac."""
    if host is local:
        return Target(host, [], local=True)
    if host is FleetHost.PC:
        return Target(
            host,
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host],
            local=False,
        )
    if host is FleetHost.VM and local is FleetHost.MAC:
        return Target(host, ["tart", "exec", VM_NAME, "/bin/sh", "-c"], local=False)
    raise ValueError(
        f"{host.value} is not reachable from {local.value if local else 'this machine'}"
    )


def json_lines(text: str) -> list[dict[str, Any]]:
    """Parse `--format json` output: one JSON object per line, or one JSON array."""
    stripped = text.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        values = orjson.loads(stripped)
    else:
        values = [orjson.loads(line) for line in stripped.splitlines() if line.strip()]
    if not isinstance(values, list) or not all(isinstance(v, dict) for v in values):
        # A wrong shape must not read as an empty inventory (drift would call workloads missing).
        raise ValueError("expected JSON objects, one per row")
    return values


def parse_docker_time(value: str) -> datetime | None:
    """Parse Docker's `2026-12-01 15:28:02 -0600 CST` CreatedAt into an aware datetime."""
    parts = value.split()
    if len(parts) < 3:
        return None
    try:
        return datetime.strptime(" ".join(parts[:3]), "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        return None


def older_than(created: str, days: int, now: datetime) -> bool:
    stamp = parse_docker_time(created)
    return stamp is not None and now - stamp > timedelta(days=days)


def parse_rfc3339(value: str) -> datetime | None:
    """Parse Docker inspect times (`2026-10-01T16:00:00.123456789Z`); nanoseconds are cut to µs."""
    text = value.strip().replace("Z", "+00:00")
    if "." in text:
        head, frac = text.split(".", 1)
        digits = frac[: len(frac) - len(frac.lstrip("0123456789"))]
        text = f"{head}.{digits[:6]}{frac[len(digits) :]}"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    # Docker reports 0001-01-01 for a container that never ran.
    return stamp if stamp.year > 1 and stamp.tzinfo is not None else None


_UNITS = {"B": 1, "KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12}


def size_bytes(text: str) -> int:
    """Bytes in a Docker size like `25.96GB` or `13.6GB (50%)`; 0 when unparsable."""
    head = text.split("(", 1)[0].strip().upper()
    for unit in sorted(_UNITS, key=len, reverse=True):
        if head.endswith(unit):
            try:
                return int(float(head[: -len(unit)]) * _UNITS[unit])
            except ValueError:
                return 0
    return 0


def image_ref(row: dict[str, Any]) -> str | None:
    """`repo:tag` for a tagged image, None for a dangling one."""
    repo = str(row.get("Repository", ""))
    tag = str(row.get("Tag", ""))
    if not repo or repo == "<none>":
        return None
    return repo if not tag or tag == "<none>" else f"{repo}:{tag}"


def matches(workload: FleetWorkload, name: str) -> bool:
    """fnmatch the workload name; image names also match on the repository alone."""
    if fnmatch.fnmatchcase(name, workload.name):
        return True
    if workload.kind is FleetKind.IMAGE and ":" in name:
        repo, tag = name.rsplit(":", 1)
        return "/" not in tag and fnmatch.fnmatchcase(repo, workload.name)
    return False


def declared(
    registry: FleetRegistry, host: FleetHost, kind: FleetKind, name: str
) -> FleetWorkload | None:
    """The declaration for *name*; a shielding (persistent/protected) match beats any other."""
    hits = [
        w
        for w in registry.workloads
        if w.host is host and w.kind is kind and matches(w, name)
    ]
    rank = {FleetLifecycle.PROTECTED: 0, FleetLifecycle.PERSISTENT: 1}
    return min(hits, key=lambda w: rank.get(w.lifecycle, 2)) if hits else None


def shields(workload: FleetWorkload | None) -> bool:
    """Persistent and protected declarations shield an object from reclaim; ephemeral ones do not."""
    return workload is not None and workload.lifecycle is not FleetLifecycle.EPHEMERAL


def expects_docker(registry: FleetRegistry, host: FleetHost) -> bool:
    """True when the registry declares a non-ephemeral Docker workload on *host*."""
    return any(
        w.host is host
        and w.kind is not FleetKind.TART_VM
        and w.lifecycle is not FleetLifecycle.EPHEMERAL
        for w in registry.workloads
    )


def container_names(row: dict[str, Any]) -> list[str]:
    """`Names` may list legacy link aliases (`db,web/db`); keep the real names, primary first."""
    names = [n.strip() for n in str(row.get("Names", "")).split(",")]
    return [n for n in names if n and "/" not in n] or ["?"]


def disk_level(used_percent: int, retention: FleetRetention) -> FleetDiskLevel:
    if used_percent >= retention.disk_fail_percent:
        return FleetDiskLevel.FAIL
    if used_percent >= retention.disk_warn_percent:
        return FleetDiskLevel.WARN
    return FleetDiskLevel.OK


def _reading(
    path: str, total: int, used: int, free: int, retention: FleetRetention
) -> FleetDiskReading:
    """Use% the way df reports it: used / (used + available), rounded up."""
    used = max(used, 0)
    percent = math.ceil(100 * used / (used + free)) if used + free else 0
    return FleetDiskReading(
        path=path,
        total_bytes=total,
        free_bytes=free,
        used_percent=min(percent, 100),
        level=disk_level(percent, retention),
    )


def disk_full_refusal(
    registry: FleetRegistry | None = None,
    usage: Callable[[str], Any] = shutil.disk_usage,
    platform: str | None = None,
) -> str | None:
    """A refusal message when this machine's data volume is at or above the fail threshold, else None.

    Launchers that start agents (`roll:start --apply`) call this so a full disk refuses before anything
    writes; `gate:slot` applies the same rule in stdlib-only code (tasks/py/gate_slot.py).
    """
    registry = registry or load_registry()
    plat = platform or sys.platform
    host = FleetHost.MAC if plat == "darwin" else FleetHost.PC
    seen: list[Any] = []

    def measured(path: str) -> Any:
        seen.append(usage(path))
        return seen[-1]

    reading = read_disk(
        Target(host, [], local=True), _no_runner, registry.retention, measured
    )
    # used + available is the df denominator; zero means no usable capacity, never 0% used.
    if reading.total_bytes <= 0 or (
        seen and max(int(seen[-1].used), 0) + int(seen[-1].free) <= 0
    ):
        raise RuntimeError(
            f"{reading.path} reports no capacity; cannot judge free space"
        )
    if reading.level is not FleetDiskLevel.FAIL:
        return None
    return (
        f"{reading.path} is {reading.used_percent}% used ({reading.free_bytes / 1024**3:.1f} GiB free), "
        f"at or above the fleet fail threshold {registry.retention.disk_fail_percent}%. Nothing was started. "
        "Remediation: preview `mise run host:reclaim`, then `mise run host:reclaim --apply`, then retry "
        "(docs/fleet-registry.md)."
    )


def _no_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    raise RuntimeError(
        f"local disk read must not run commands: {list(argv)} ({timeout}s)"
    )


def read_disk(
    target: Target,
    runner: Runner,
    retention: FleetRetention,
    usage: Callable[[str], Any] = shutil.disk_usage,
) -> FleetDiskReading:
    """Disk use of the target's data volume; raises RuntimeError when it cannot be read."""
    path = target.data_path()
    if target.local:
        try:
            stat = usage(path)
        except OSError as exc:
            raise RuntimeError(f"cannot stat {path}: {exc}") from exc
        return _reading(
            path, int(stat.total), int(stat.used), int(stat.free), retention
        )
    rc, out, err = runner(target.argv(["df", "-Pk", path]), 30.0)
    lines = out.strip().splitlines()
    if rc != 0 or len(lines) < 2:
        raise RuntimeError(
            f"df on {target.host.value} failed (rc={rc}): {err.strip()[:200]}"
        )
    fields = lines[-1].split()
    try:
        total_kb, used_kb, avail_kb = int(fields[1]), int(fields[2]), int(fields[3])
    except (IndexError, ValueError) as exc:
        raise RuntimeError(
            f"unparsable df output on {target.host.value}: {lines[-1]!r}"
        ) from exc
    return _reading(path, total_kb * 1024, used_kb * 1024, avail_kb * 1024, retention)


def docker_json(
    target: Target, runner: Runner, args: Sequence[str]
) -> list[dict[str, Any]]:
    """Run a `docker ... --format json` listing; raises RuntimeError on failure."""
    rc, out, err = runner(
        target.argv([*target.docker(), *args, "--format", "json"]), 60.0
    )
    if rc != 0:
        raise RuntimeError(
            f"docker {' '.join(args)} on {target.host.value} failed (rc={rc}): {err.strip()[:200]}"
        )
    try:
        return json_lines(out)
    except ValueError as exc:
        raise RuntimeError(
            f"docker {' '.join(args)} on {target.host.value}: bad JSON"
        ) from exc


def docker_available(target: Target, runner: Runner) -> bool:
    if target.host is FleetHost.VM:
        return False
    rc, _, _ = runner(
        target.argv([*target.docker(), "version", "--format", "json"]), 30.0
    )
    return rc == 0


def expected_docker_endpoint(target: Target) -> str:
    """The engine socket each host's pinned context must resolve to."""
    if target.host is FleetHost.MAC:
        return f"unix://{Path.home()}/.docker/run/docker.sock"
    return PC_DOCKER_ENDPOINT


def verify_docker_endpoint(target: Target, runner: Runner) -> None:
    """Raise unless the pinned context reaches the expected local engine and the pinned builder
    is that context's own `docker`-driver builder (so BuildKit prunes hit the same engine)."""
    ctx = target.builder()
    want = expected_docker_endpoint(target)
    rc, out, err = runner(
        target.argv(
            [
                *DOCKER_ENV_CLEAR,
                "docker",
                "context",
                "inspect",
                ctx,
                "--format",
                "{{.Endpoints.docker.Host}}",
            ]
        ),
        30.0,
    )
    got = out.strip()
    if rc != 0 or got != want:
        raise RuntimeError(
            f"docker context {ctx} on {target.host.value} resolves to {got!r}, not {want}"
            if rc == 0
            else f"docker context {ctx} on {target.host.value} cannot be inspected (rc={rc}): "
            f"{err.strip()[:120]}"
        )
    rc, out, err = runner(
        target.argv([*target.docker(), "buildx", "inspect", ctx]), 30.0
    )
    driver = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in out.splitlines()
            if ln.startswith("Driver:")
        ),
        "",
    )
    if rc != 0 or driver != "docker":
        raise RuntimeError(
            f"buildx builder {ctx} on {target.host.value} has driver {driver or err.strip()[:120]!r},"
            " not the context's own docker driver"
        )


def used_image_ids(target: Target, runner: Runner) -> set[str]:
    """Full `sha256:` IDs of the images every container (any state) was created from."""
    rc, out, err = runner(
        target.argv([*target.docker(), "ps", "-a", "-q", "--no-trunc"]), 60.0
    )
    if rc != 0:
        raise RuntimeError(
            f"docker ps -q on {target.host.value} failed (rc={rc}): {err.strip()[:200]}"
        )
    ids = out.split()
    if not ids:
        return set()
    lines = inspect_lines(
        target, runner, ids, ["--type", "container", "--format", "{{.Image}}"]
    )
    return {line.strip() for line in lines if line.strip()}


def batches(items: Sequence[str], size: int = ID_BATCH) -> list[list[str]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


def inspect_lines(
    target: Target, runner: Runner, ids: Sequence[str], args: Sequence[str]
) -> list[str]:
    """`docker inspect` in bounded batches. Objects that vanished since listing (every error
    line says `No such ...`) are dropped; any other failure raises, so a daemon lost mid-run never
    passes for a complete answer."""
    lines: list[str] = []
    for chunk in batches(ids):
        rc, out, err = runner(
            target.argv([*target.docker(), "inspect", *args, *chunk]), 60.0
        )
        if rc != 0:
            problems = [ln for ln in err.splitlines() if ln.strip()]
            if not problems or not all("No such" in ln for ln in problems):
                raise RuntimeError(
                    f"docker inspect on {target.host.value} failed (rc={rc}): {err.strip()[:200]}"
                )
        lines.extend(out.splitlines())
    return lines


def tart_vms(target: Target, runner: Runner) -> list[dict[str, Any]] | None:
    """Local Tart VMs on the Mac host; [] elsewhere; None when tart is not on PATH (unknown)."""
    if target.host is not FleetHost.MAC or not target.local:
        return []
    if shutil.which("tart") is None:
        return None
    rc, out, err = runner(
        ["tart", "list", "--source", "local", "--format", "json"], 30.0
    )
    if rc != 0:
        raise RuntimeError(f"tart list failed (rc={rc}): {err.strip()[:200]}")
    try:
        return json_lines(out)
    except ValueError as exc:
        raise RuntimeError("tart list: bad JSON") from exc


def reclaimable(target: Target, runner: Runner) -> list[FleetReclaimable]:
    rows = docker_json(target, runner, ["system", "df"])
    return [
        FleetReclaimable(
            source=str(row.get("Type", "?")),
            size=str(row.get("Size", "?")),
            reclaimable=str(row.get("Reclaimable", "?")),
        )
        for row in rows
    ]


def _observe(
    registry: FleetRegistry,
    host: FleetHost,
    kind: FleetKind,
    name: str,
    state: str,
    *,
    running: bool,
) -> FleetObservation:
    workload = declared(registry, host, kind, name)
    if workload is not None:
        drift = FleetDrift.OK
    elif kind is FleetKind.CONTAINER and not running:
        drift = FleetDrift.STOPPED_UNDECLARED
    else:
        drift = FleetDrift.UNDECLARED
    return FleetObservation(
        kind=kind,
        name=name,
        state=state,
        drift=drift,
        lifecycle=workload.lifecycle if workload else None,
    )


def observe(
    registry: FleetRegistry, target: Target, runner: Runner, *, with_docker: bool
) -> list[FleetObservation]:
    """Observed workloads with drift verdicts, plus `missing` rows for absent declarations."""
    host = target.host
    rows: list[FleetObservation] = []
    if with_docker:
        for c in docker_json(target, runner, ["ps", "-a"]):
            state = str(c.get("State", "unknown"))
            names = container_names(c)
            hit = next(
                (n for n in names if declared(registry, host, FleetKind.CONTAINER, n)),
                names[0],
            )
            rows.append(
                _observe(
                    registry,
                    host,
                    FleetKind.CONTAINER,
                    hit,
                    state,
                    running=state in RUNNING_STATES,
                )
            )
        for v in docker_json(target, runner, ["volume", "ls"]):
            rows.append(
                _observe(
                    registry,
                    host,
                    FleetKind.VOLUME,
                    str(v.get("Name", "?")),
                    "present",
                    running=True,
                )
            )
        for i in docker_json(target, runner, ["image", "ls"]):
            ref = image_ref(i)
            if ref is not None:
                rows.append(
                    _observe(
                        registry, host, FleetKind.IMAGE, ref, "present", running=True
                    )
                )
    vms = tart_vms(target, runner)
    for vm in vms or []:
        rows.append(
            _observe(
                registry,
                host,
                FleetKind.TART_VM,
                str(vm.get("Name", "?")),
                str(vm.get("State", "unknown")),
                running=True,
            )
        )
    seen = {(r.kind, r.name) for r in rows}
    checked = {FleetKind.TART_VM} if not with_docker else set(FleetKind)
    if not (host is FleetHost.MAC and target.local) or vms is None:
        # Without a Tart listing, VM presence is unknown, not absent.
        checked.discard(FleetKind.TART_VM)
    for workload in registry.workloads:
        if workload.host is not host or workload.kind not in checked:
            continue
        if workload.lifecycle is FleetLifecycle.EPHEMERAL or workload.optional:
            continue
        if not any(
            kind is workload.kind and matches(workload, name) for kind, name in seen
        ):
            rows.append(
                FleetObservation(
                    kind=workload.kind,
                    name=workload.name,
                    state="absent",
                    drift=FleetDrift.MISSING,
                    lifecycle=workload.lifecycle,
                )
            )
    return rows


def utcnow() -> datetime:
    return datetime.now(UTC)
