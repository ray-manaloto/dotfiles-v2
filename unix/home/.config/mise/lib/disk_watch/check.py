"""disk:check, the host-scope `mise doctor` check for the disk (docs/disk-watch.md).

Four findings, each from a read that needs no root:
- disk_pressure: the fleet registry's warn/fail rule on the data volume (fleet.core, the same reading
  `fleet:status` and `gate:slot` use). The only finding that can fail the doctor.
- content_cache_limit: warns when macOS Content Caching is on with no CacheLimit. On 2026-12-02 it held 156 GB
  and counted all free space as its own; Apple evicts only at very low free space.
- docker_raw: reports Docker Desktop's Docker.raw allocated against logical size (`ls -ls`). The file is
  sparse and only grows; deleted images come back to macOS only after Docker Desktop trims it.
- monit: warns when the monit disk watch is not answering, when the live monitrc differs from the
  declaration, or when monit has not reloaded it since it changed (it was stopped on 2026-11-23 and
  nothing noticed).
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import subprocess
import time
import tomllib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from dotfiles_py.generated.disk_watch_schema import (
    DiskCheckFinding,
    DiskCheckLevel,
    DiskCheckName,
)
from dotfiles_py.generated.fleet_registry_schema import FleetHost, FleetRegistry
from dotfiles_py.generated.fleet_status_schema import FleetDiskLevel
from fleet import core

GIB = 1 << 30
ASSET_CACHE_UTIL = "/usr/bin/AssetCacheManagerUtil"
DOCKER_RAW = "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
MONIT = "/opt/homebrew/bin/monit"
# The monitrc services that make up the disk watch (config.macos.toml).
WATCHED = ("data", "disk-log")
# Healthy monit summary statuses; anything else (Initializing, Not monitored, Status failed, ...) warns. On data,
# a matched space limit is the watch doing its job.
# Each disk-watch service's monit type and its healthy summary statuses (monit 6.0); anything else warns, including
# Initializing, Not monitored, Status failed and a service of the wrong type. A matched space limit on data is the
# watch doing its job.
EXPECTED = {
    "data": ("filesystem", {"ok", "accessible", "resource limit matched"}),
    # monit 6.0's summary shows a healthy program as OK (Status ok in some states).
    "disk-log": ("program", {"ok", "status ok"}),
}
MISE_DIR = Path(__file__).resolve().parents[2]
MONIT_STARTED = re.compile(
    r"^\[(\S+)\] info\s+: '[^']*' Monit (?:reloaded|\S+ started)\s*$"
)
CACHE_LIMIT = re.compile(r"^\s*CacheLimit:\s*(.+?)\s*$", re.MULTILINE)
Run = Callable[[list[str], float], tuple[int, str, str]]


def run(argv: list[str], timeout: float) -> tuple[int, str, str]:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", f"{argv[0]}: {type(exc).__name__}"
    return done.returncode, done.stdout, done.stderr


def _finding(
    name: DiskCheckName, level: DiskCheckLevel, message: str
) -> DiskCheckFinding:
    return DiskCheckFinding(name=name, level=level, message=message)


def disk_pressure(
    registry: FleetRegistry, host: FleetHost, usage: Callable | None = None
) -> DiskCheckFinding:
    kw = {"usage": usage} if usage else {}
    try:
        d = core.read_disk(
            core.Target(host, [], local=True),
            core.default_runner,
            registry.retention,
            **kw,
        )
    except RuntimeError as exc:
        return _finding(DiskCheckName.DISK_PRESSURE, DiskCheckLevel.FAIL, str(exc))
    level = {
        FleetDiskLevel.OK: DiskCheckLevel.OK,
        FleetDiskLevel.WARN: DiskCheckLevel.WARN,
        FleetDiskLevel.FAIL: DiskCheckLevel.FAIL,
    }[d.level]
    r = registry.retention
    msg = (
        f"{d.path} {d.used_percent}% used, {d.free_bytes / GIB:.1f} GiB free "
        f"(warn at {r.disk_warn_percent}%, fail at {r.disk_fail_percent}%)"
    )
    if level is not DiskCheckLevel.OK:
        msg += "; preview `mise run host:reclaim`, then add --apply"
    return _finding(DiskCheckName.DISK_PRESSURE, level, msg)


def content_cache_limit(
    runner: Run = run, util: str = ASSET_CACHE_UTIL
) -> DiskCheckFinding:
    name = DiskCheckName.CONTENT_CACHE_LIMIT
    if not Path(util).exists():
        return _finding(name, DiskCheckLevel.SKIP, "AssetCacheManagerUtil not present")
    # Only a readable answer of "not activated" means off; a failed or odd probe is a warning, never OK.
    rc, out, err = runner([util, "-j", "isActivated"], 15.0)
    try:
        active = json.loads(out)["result"]
    except (ValueError, KeyError, TypeError):
        active = None
    if active is False and rc == 0:
        return _finding(name, DiskCheckLevel.OK, "Content Caching is off")
    if active is not True or rc != 0:
        return _finding(
            name,
            DiskCheckLevel.WARN,
            f"cannot tell whether Content Caching is on (rc={rc}): {(err or out).strip()[:160]}",
        )
    rc, out, err = runner([util, "settings"], 15.0)
    found = CACHE_LIMIT.search(out)
    if rc != 0 or not found:
        return _finding(
            name,
            DiskCheckLevel.WARN,
            f"cannot read Content Caching settings (rc={rc}): {(err or out).strip()[:200]}",
        )
    limit = found.group(1)
    if limit.lower() in {"0", "0 bytes", "unlimited", "none"}:
        return _finding(
            name,
            DiskCheckLevel.WARN,
            "Content Caching is on with no CacheLimit, so it treats all free space as its own (156 GB on "
            "2026-12-02). Cap it in System Settings > General > Sharing > Content Caching > Options.",
        )
    return _finding(name, DiskCheckLevel.OK, f"Content Caching CacheLimit {limit}")


def docker_raw(home: Path | None = None) -> DiskCheckFinding:
    name = DiskCheckName.DOCKER_RAW
    path = (home or Path.home()) / DOCKER_RAW
    try:
        st = path.stat()
    except FileNotFoundError:
        return _finding(name, DiskCheckLevel.SKIP, "no Docker Desktop Docker.raw")
    except OSError as exc:
        return _finding(
            name, DiskCheckLevel.WARN, f"cannot stat Docker.raw: {exc.strerror}"
        )
    allocated = st.st_blocks * 512
    return _finding(
        name,
        DiskCheckLevel.OK,
        f"Docker.raw allocated {allocated / GIB:.1f} GiB of {st.st_size / GIB:.0f} GiB logical "
        "(sparse, only grows; see `docker system df` and docs/fleet-registry.md)",
    )


def monit(
    runner: Run = run, binary: str = MONIT, home: Path | None = None
) -> DiskCheckFinding:
    name = DiskCheckName.MONIT
    rc_file = (home or Path.home()) / ".config/monit/monitrc"
    exe = binary if Path(binary).exists() else shutil.which("monit")
    if not exe:
        return _finding(
            name,
            DiskCheckLevel.WARN,
            "monit is not installed; run `mise run host:services --apply-files` (docs/disk-watch.md)",
        )
    rc, out, err = runner([exe, "-c", str(rc_file), "summary"], 15.0)
    if rc != 0:
        return _finding(
            name,
            DiskCheckLevel.WARN,
            f"monit is not answering ({(err or out).strip()[:160]}); run `mise run host:services --apply-files`",
        )
    # A daemon that answers is not enough: both disk services must be listed and monitored.
    rows = {line.split()[0]: line for line in out.splitlines() if line.strip()}
    missing = [s for s in WATCHED if s not in rows]
    # Any failing status (a logger that keeps exiting non-zero, a missing filesystem) counts as not watching;
    # "Resource limit matched" on data is the watch working, so it passes.
    idle = [s for s in WATCHED if s in rows and not _healthy(s, rows[s])]
    if missing or idle:
        what = "; ".join(
            ([f"missing {', '.join(missing)}"] if missing else [])
            + ([f"not healthy: {', '.join(idle)}"] if idle else [])
        )
        return _finding(
            name,
            DiskCheckLevel.WARN,
            f"monit runs but is not watching the disk ({what}); check ~/.config/monit/monitrc and "
            "`monit -c ~/.config/monit/monitrc monitor all`",
        )
    problem = monitrc_problem(runner, home)
    if problem:
        return _finding(name, DiskCheckLevel.WARN, problem)
    return _finding(name, DiskCheckLevel.OK, "monit is watching data and disk-log")


def rendered_monitrc(home: Path) -> str | None:
    """The monitrc `mise bootstrap files` writes: the declared content with its template variables, HOME and
    mise_bin (the mise that renders it: the one on PATH, else the sanctioned /usr/local/bin/mise)."""
    cfg = tomllib.loads((MISE_DIR / "config.macos.toml").read_text())
    content = cfg["bootstrap"]["files"]["~/.config/monit/monitrc"]["content"]
    mise_bin = shutil.which("mise") or "/usr/local/bin/mise"
    out = content.replace("{{ env.HOME }}", str(home)).replace(
        "{{ mise_bin }}", mise_bin
    )
    return None if "{{" in out else out


def monit_loaded_at(runner: Run, home: Path) -> float | None:
    """Epoch seconds of monit's last read of monitrc: its last start or `reload`, whichever is later."""
    state = home / ".local/state/monit"
    stamps: list[float] = []
    try:
        pid = (state / "pid").read_text().strip()
    except OSError:
        pid = ""
    if pid.isdigit():
        rc, out, _ = runner(["ps", "-o", "lstart=", "-p", pid], 5.0)
        if rc == 0 and out.strip():
            with contextlib.suppress(ValueError):
                stamps.append(
                    time.mktime(time.strptime(out.strip(), "%a %b %d %H:%M:%S %Y"))
                )
    try:
        # Read only the end: monit.log is append-only and can be large.
        with open(state / "monit.log", "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 512 * 1024))
            tail = fh.read().decode("utf-8", "replace").splitlines()[-2000:]
    except OSError:
        tail = []
    for line in tail:
        if (m := MONIT_STARTED.match(line)) is not None:
            with contextlib.suppress(ValueError):
                stamps.append(datetime.fromisoformat(m.group(1)).timestamp())
    return max(stamps) if stamps else None


def monitrc_problem(runner: Run, home: Path | None) -> str | None:
    """A message when the live monitrc is not the declared one, or monit has not read it since it changed."""
    home = home or Path.home()
    live = home / ".config/monit/monitrc"
    try:
        text, written = live.read_text(), live.stat().st_mtime
    except OSError:
        return None
    try:
        want = rendered_monitrc(home)
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        return f"cannot read the monitrc declaration from config.macos.toml: {exc}"
    if want is not None and text.strip() != want.strip():
        return (
            "~/.config/monit/monitrc differs from the declaration in config.macos.toml (a fix that was "
            "never applied); run `mise run host:services --apply-files`"
        )
    loaded = monit_loaded_at(runner, home)
    if loaded is not None and loaded + 1 < written:
        return (
            "monit has not read ~/.config/monit/monitrc since it changed; run "
            "`monit -c ~/.config/monit/monitrc reload`"
        )
    return None


def _healthy(service: str, row: str) -> bool:
    """A summary row is `name  status  type`, columns two or more spaces apart."""
    columns = re.split(r"\s{2,}", row.strip())
    if len(columns) < 3:
        return False
    kind, good = EXPECTED[service]
    return columns[2].strip().lower() == kind and columns[1].strip().lower() in good


def is_vm(home: Path | None = None) -> bool:
    return ((home or Path.home()) / ".config/dotfiles-v2/vm-env.sh").exists()


def findings(
    registry: FleetRegistry,
    host: FleetHost,
    *,
    runner: Run = run,
    home: Path | None = None,
) -> list[DiskCheckFinding]:
    out = [disk_pressure(registry, host)]
    if host is FleetHost.MAC and not is_vm(home):
        out += [content_cache_limit(runner), docker_raw(home), monit(runner, home=home)]
    return out
