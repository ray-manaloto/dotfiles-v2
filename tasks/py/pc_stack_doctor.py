"""Read-only inventory of pc's bootstrap resources and runtime guards."""

import datetime
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from urllib.request import urlopen

# Where the runner-orphans check reads process identity (a test points it at a fixture).
PROC = Path("/proc")
CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
# Where timer-health reads the declared units and the lease writer (tests point both at fixtures).
MISE_CONFIG_DIR = Path.home() / ".config/mise"
AGENT_SECRETS_STATE = Path.home() / ".local/state/agent-secrets"
NEVER_FIRED_GRACE_S = 3600  # a timer active longer than this with no trigger is stuck
UNIT_PREFIX = (
    "dev.mise."  # mise bootstrap installs every declared user unit under this prefix
)
RECURRING_TIMER_KEYS = ("on_calendar", "on_unit_active_sec", "on_unit_inactive_sec")
# Deployed from assets/pc/disk-health.conf; hw-watch and scrutiny.service read the same file.
DISK_HEALTH_CONF = Path("/etc/disk-health.conf")
CPU_ROOT = Path("/sys/devices/system/cpu")
# Source: cpp-standard python/pctools/src/pctools/data/pc-kernel.json.
KERNEL = {
    "kernel.kptr_restrict": "0",
    "kernel.perf_event_paranoid": "-1",
    "kernel.yama.ptrace_scope": "0",
    "kernel.io_uring_disabled": "0",
    "kernel.sysrq": "16",
    "kernel.printk": "0\t4\t1\t4",
    "kernel.core_pattern": "|/usr/lib/systemd/systemd-coredump %P %u %g %s %t %c %h %d %F %I",
    "fs.protected_regular": "1",
    "net.bridge.bridge-nf-call-iptables": "1",
}
FENCE = {
    "iptables": (
        "-A INPUT -i br-gha -m conntrack --ctstate NEW -j DROP",
        "-A FORWARD -i br-gha -o tailscale0 -j DROP",
    ),
    "ip6tables": (
        "-A INPUT -i br-gha ! -p ipv6-icmp -m conntrack --ctstate NEW -j DROP",
    ),
}
RUNNER_BUDGET_CHECKER = "/usr/local/sbin/gha-slot"
# Match the names in config.pc.toml. Keep an independent baseline so removing
# a declaration itself still fails the doctor.
PC_BOOTSTRAP_REQUIRED = {
    "file:/etc/systemd/system/gha-slot@.service",
    "file:/etc/systemd/system/ghajobs.slice",
    "file:/etc/gha-runner/runner.json",
    "file:/etc/gha-runner/Dockerfile",
    "file:/etc/gha-runner/toolchains-admit.sh",
    "file:/etc/systemd/system/gha-fence.service",
    "file:/etc/gha-runner/fence.rules",
    "file:/etc/gha-runner/fence6.rules",
    "file:/etc/ufw/before.rules",
    "file:/etc/ufw/after.rules",
    "file:/etc/docker/daemon.json",
    "file:/etc/systemd/system/acu-trial.service",
    "file:/etc/modules-load.d/nct6775.conf",
    "file:/etc/modules-load.d/br_netfilter.conf",
    "file:/etc/default/cpupower-service.conf",
    "service:cpupower.service",
    "file:/etc/snapper/configs/root",
    "file:/etc/systemd/system/h1-pump-full.service",
    "file:/etc/systemd/system/h1-radfan-curve.service",
    "file:/etc/systemd/system/hw-heartbeat.service",
    "file:/etc/systemd/system/hw-heartbeat.timer",
    "file:/etc/systemd/system/pc-silent.service",
    "file:/etc/systemd/system/pc-silent.timer",
    "file:/etc/systemd/system/pc-silent-cancel.service",
    "file:/etc/systemd/system/hw-watch.service",
    "file:/etc/systemd/system/hw-watch.timer",
    "file:/usr/local/sbin/gha-slot",
    "file:/usr/local/sbin/h1-pump-full",
    "file:/usr/local/sbin/h1-radfan-curve",
    "file:/usr/local/sbin/hw-watch",
    "file:/usr/local/sbin/pc-silent",
    "file:/etc/systemd/system/rr-zen.service",
    "file:/usr/lib/systemd/system-sleep/rr-zen",
    "file:/usr/local/lib/rr/zen_workaround.py",
    "service:rr-zen.service",
    "file:/etc/disk-health.conf",
    "file:/etc/sysctl.d/90-dotfiles-dev.conf",
    "file:/etc/smartd.conf",
    "file:/usr/local/sbin/smartd-notify",
    "file:/etc/systemd/system/scrutiny.service",
    "service:smartd.service",
    "service:scrutiny.service",
    "service:btrfs-scrub@-.timer",
    "file:~/.local/bin/agent-secrets",
    "file:/etc/cdi/nvidia.yaml",
    "file:/etc/nvidia-container-toolkit/nvidia-cdi-refresh.env",
    "service:gha-fence.service",
    "service:ufw",
    "service:gha-slot@glaze",
    "service:gha-slot@cpp-utilities",
    "service:gha-slot@hft-challenges-prototype",
    "service:gha-slot@knowledge-base-v2",
    "service:gha-slot@toolchains",
    "service:acu-trial.service",
    "service:h1-pump-full.service",
    "service:h1-radfan-curve.service",
    "service:hw-heartbeat.timer",
    "service:pc-silent.timer",
    "service:hw-watch.timer",
    "service:nvidia-cdi-refresh.path",
    "service:nvidia-cdi-refresh.service",
}
PC_BOOTSTRAP_PACKAGES = {
    "package:pacman:lm_sensors",
    "package:pacman:nvme-cli",
    "package:pacman:smartmontools",
    "package:pacman:btrfs-progs",
    "package:pacman:zsh",
    "package:pacman:nvidia-container-toolkit",
}
# Mirrors manifest claude.plugins in unix/home/.config/mise/assets/reviewer-plugins.json. This script runs on pc
# from stdin and cannot read the manifest; tests/test_pc_host.py asserts the two stay equal.
REVIEWER_CLAUDE_PLUGINS = (
    "astral@astral-sh",
    "clangd-lsp@claude-plugins-official",
    "code-modernization@claude-plugins-official",
    "coderabbit@claude-plugins-official",
    "codex@openai-codex",
    "egm@egm",
    "fleet-agents@ray-manaloto-skills",
    "gemini-skills@gemini-skills",
    "graphify@graphify",
    "greptile@claude-plugins-official",
    "hyperresearch@hyperresearch",
    "last30days@last30days-skill",
    "mattpocock-skills@mattpocock",
    "next-steps@claude-community",
    "planning-with-files@planning-with-files",
    "plugin-dev@claude-plugins-official",
    "repowise@repowise",
    "skills@ray-manaloto-skills",
    "tokeneconomizer@tokeneconomizer",
)
MISE = "/usr/local/bin/mise"
# pc:sync applies only dotfiles, tools and task; declared files, services and firewall need this task.
APPLY_HINT = "preview with `mise run pc:apply-system`, apply with `mise run pc:apply-system --apply` (protected changes require idle slots and --allow-runner-change)"
UPDATE = re.compile(r"\S+ \S+ -> \S+(?: \[(?:-?\d+[dhm]){1,2}\])?")


def run(
    *args: str, accepted: tuple[int, ...] = (0,), timeout: int = 20, **env: str
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ | env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"{args[0]}: {type(error).__name__}") from error
    if result.returncode not in accepted:
        detail = " ".join(result.stderr.split())[-300:]
        raise ValueError(
            f"{' '.join(args[:3])} exited {result.returncode}"
            + (f": {detail}" if detail else "")
        )
    return result


def bootstrap(check: str) -> str:
    flag, drift_exit = (
        ("--missing", 1) if check == "status" else ("--detailed-exitcode", 2)
    )
    try:
        result = run(
            "/usr/local/bin/mise",
            "bootstrap",
            check,
            "--json",
            flag,
            accepted=(0, drift_exit),
        )
    except ValueError as error:
        raise ValueError(f"{error}; {APPLY_HINT}") from error
    report = json.loads(result.stdout)
    if check == "status":
        entries = report["files"] + report["services"]
    else:
        entries = report["resources"]
    required = PC_BOOTSTRAP_REQUIRED
    if check == "plan":
        required = required | PC_BOOTSTRAP_PACKAGES
    home = f":{Path.home()}/"
    resources = {}
    for entry in entries:
        resource = entry["id"]
        key = f"{resource['kind']}:{resource['name']}".replace(home, ":~/")
        if (
            "pc" in (entry.get("origin") or {}).get("environment", [])
            or key in PC_BOOTSTRAP_PACKAGES
        ):
            resources[key] = entry["action"]
    missing = required - resources.keys()
    if missing:
        raise ValueError("missing pc declarations: " + ", ".join(sorted(missing)))
    drift = [
        f"{name} ({action})" for name, action in resources.items() if action != "noop"
    ]
    if drift:
        raise ValueError("pc resources differ: " + ", ".join(drift) + f"; {APPLY_HINT}")
    return f"{len(resources)} pc resources match"


def dead_shims() -> str:
    """Shims whose tool is gone: `mise which` fails for them (only suspects are probed one by one)."""
    data = Path(os.environ.get("MISE_DATA_DIR") or Path.home() / ".local/share/mise")
    try:
        shims = sorted(p.name for p in (data / "shims").iterdir())
    except OSError as error:
        raise ValueError(f"cannot list {data}/shims") from error
    # One call resolves every live tool's bin dir; a shim with a file there is alive.
    live: set[str] = set()
    for line in run(MISE, "bin-paths", timeout=60).stdout.splitlines():
        try:
            live.update(entry.name for entry in Path(line.strip()).iterdir())
        except OSError:
            continue
    dead, inactive = [], []
    for name in shims:
        if name in live or name == "mise":
            continue
        # accepted=(0, 1): read mise's own verdict instead of only its exit code.
        out = run(MISE, "which", name, accepted=(0, 1), timeout=15)
        if out.returncode == 0:
            continue
        # "is a mise bin however it is not currently active": the tool is installed but not in
        # the active config (e.g. hub:up's pinned ollama, or an older python). Not broken.
        (inactive if "not currently active" in out.stderr else dead).append(name)
    note = (
        f" ({len(inactive)} installed but inactive: {', '.join(inactive[:3])})"
        if inactive
        else ""
    )
    if dead:
        first = ", ".join(dead[:5]) + (", ..." if len(dead) > 5 else "")
        raise ValueError(
            f"{len(dead)} of {len(shims)} mise shims are dead (no installed tool provides them): "
            f"{first}; run `mise reshim`{note}"
        )
    return f"no dead mise shims among {len(shims)}{note}"


def reviewer_plugins() -> str:
    """Declared Claude reviewer plugins are installed and enabled (the Mac-only live check, via the host CLI)."""
    claude = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    try:
        rows = json.loads(run(claude, "plugin", "list", "--json", timeout=60).stdout)
    except (ValueError, TypeError) as error:
        raise ValueError(f"claude plugin list --json failed: {error}") from error
    have = {
        str(row.get("id"))
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("enabled") is not False
        and row.get("scope") in (None, "user")
    }
    missing = [p for p in REVIEWER_CLAUDE_PLUGINS if p not in have]
    if missing:
        raise ValueError(
            f"{len(missing)} claude plugins missing/disabled: {', '.join(missing)}; "
            "run `mise run bootstrap:reviewer-plugins`"
        )
    return f"{len(REVIEWER_CLAUDE_PLUGINS)} claude reviewer plugins installed"


def kernel_watch() -> str:
    # sysctl exits 1 when a key does not exist and still prints the others; every missing key is reported below.
    values = dict(
        line.split(" = ", 1)
        for line in run("sysctl", *KERNEL, accepted=(0, 1)).stdout.splitlines()
    )
    changed = [
        f"{key} is {values[key]}, expected {expected}"
        if key in values
        else f"{key} is missing"
        + (" (br_netfilter is not loaded)" if key.startswith("net.bridge.") else "")
        for key, expected in KERNEL.items()
        if values.get(key) != expected
    ]
    if changed:
        raise ValueError("kernel settings differ: " + ", ".join(changed))
    return f"{len(KERNEL)} kernel settings match"


def cpu_limit() -> str:
    # is-enabled also exits zero for enabled-runtime, which does not survive boot.
    state = run("systemctl", "is-enabled", "cpupower.service", accepted=(0, 1))
    if state.returncode or state.stdout.strip() != "enabled":
        raise ValueError("cpupower.service is not enabled at boot")

    # Compare with the managed source even if the deployed file has drifted.
    config = MISE_CONFIG_DIR / "assets/pc/cpupower-service.conf"
    try:
        setting = re.fullmatch(r"MAX_FREQ=([1-9][0-9]*)\n?", config.read_text())
        if not setting:
            raise ValueError(f"expected only MAX_FREQ in kHz in {config}")
        limit = int(setting[1])
        cpus = list(CPU_ROOT.glob("cpu[0-9]*"))
        if not cpus:
            raise ValueError(f"no CPUs found under {CPU_ROOT}")
        for cpu in cpus:
            path = cpu / "cpufreq/scaling_max_freq"
            value = path.read_text().strip()
            if not re.fullmatch(r"[1-9][0-9]*", value):
                raise ValueError(f"invalid frequency in {path}")
            if int(value) > limit:
                raise ValueError(
                    f"{cpu.name} scaling_max_freq {value} kHz exceeds MAX_FREQ={limit} kHz"
                )
    except OSError as error:
        raise ValueError(f"cannot read CPU frequency limit: {error}") from error
    return f"cpupower.service enabled, {len(cpus)} CPUs at or below {limit} kHz"


def rr_zen() -> str:
    run("systemctl", "is-enabled", "--quiet", "rr-zen.service")
    run("systemctl", "is-active", "--quiet", "rr-zen.service")
    if not os.access("/usr/lib/systemd/system-sleep/rr-zen", os.X_OK):
        raise ValueError("rr Zen resume hook missing or not executable")
    return (
        "rr-zen.service passed its last MSR readback and the resume hook is installed"
    )


# D46: development guests (container:up, project guests and their candidates,
# cpp:cert throwaways) run --privileged by design; every other container must not.
DEV_GUEST_NAME = re.compile(
    r"/(?:dotfiles-v2|dotfiles-v2-cpp-cert-[A-Za-z0-9_.-]+"
    r"|proj-[a-z0-9][a-z0-9-]*(?:-candidate-[A-Za-z0-9]+)?)"
)


def privileged() -> str:
    ids = run("docker", "ps", "--no-trunc", "--quiet").stdout.split()
    guests = 0
    checked = 0
    if ids:
        id_set = set(ids)
        # An ephemeral container (e.g. a concurrent project-workspace git helper) can exit between `docker ps`
        # and `docker inspect`; exit 1 is tolerated ONLY when a fresh `docker ps` confirms missing IDs vanished.
        values = run(
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            "{{.Id}} {{.Name}} {{.HostConfig.Privileged}}",
            *ids,
            accepted=(0, 1),
        )
        rows: list[tuple[str, str, str]] = []
        seen_ids: set[str] = set()
        for line in values.stdout.splitlines():
            if not line:
                continue
            parts = line.split(" ")
            if (
                len(parts) != 3
                or not parts[1].startswith("/")
                or len(parts[1]) < 2
                or parts[2] not in {"true", "false"}
                or parts[0] in seen_ids
                or parts[0] not in id_set
            ):
                raise ValueError(
                    "could not determine the --privileged flag for every running container"
                )
            seen_ids.add(parts[0])
            rows.append((parts[0], parts[1], parts[2]))
        missing = id_set - seen_ids
        if missing:
            still_running = set(
                run("docker", "ps", "--no-trunc", "--quiet").stdout.split()
            )
            if missing & still_running:
                raise ValueError(
                    "could not determine the --privileged flag for every running container"
                )
        elif values.returncode != 0:
            raise ValueError(
                "could not determine the --privileged flag for every running container"
            )
        checked = len(rows)
        others = [
            name.lstrip("/")
            for _, name, flag in rows
            if flag == "true" and not DEV_GUEST_NAME.fullmatch(name)
        ]
        if others:
            raise ValueError(
                f"{len(others)} running non-guest containers use --privileged: "
                + ", ".join(sorted(others))
            )
        guests = sum(
            flag == "true" and bool(DEV_GUEST_NAME.fullmatch(name))
            for _, name, flag in rows
        )
    return (
        f"{checked} running containers checked for --privileged "
        f"({guests} D46 development guests allowed)"
    )


def _check_cdi_refresh_unit() -> None:
    show = (
        "systemctl",
        "show",
        "--property=LoadState,UnitFileState,ActiveState,Result",
        "nvidia-cdi-refresh.service",
    )
    values = dict(line.split("=", 1) for line in run(*show).stdout.splitlines())
    if values.get("ActiveState") == "activating":
        time.sleep(2)
        values = dict(line.split("=", 1) for line in run(*show).stdout.splitlines())
    state = values.pop("ActiveState", None)
    if state not in {"inactive", "activating"} or values != {
        "LoadState": "loaded",
        "UnitFileState": "enabled",
        "Result": "success",
    }:
        raise ValueError("CDI refresh service is outside its successful oneshot state")


def gpu_cdi() -> str:
    run(
        "pacman",
        "-Q",
        "nvidia-container-toolkit",
        "libnvidia-container",
        "nvidia-utils",
    )
    run("systemctl", "is-enabled", "--quiet", "nvidia-cdi-refresh.path")
    run("systemctl", "is-active", "--quiet", "nvidia-cdi-refresh.path")
    _check_cdi_refresh_unit()
    cdi_spec = Path("/run/cdi/nvidia.yaml")
    if os.path.lexists("/etc/cdi/nvidia.yaml") or not cdi_spec.is_file():
        raise ValueError("expected the NVIDIA CDI spec in /run/cdi only")
    try:
        raw_spec = cdi_spec.read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError("cannot read /run/cdi/nvidia.yaml") from error
    uncommented = "\n".join(
        re.sub(r"(?:^|\s)#.*$", "", line) for line in raw_spec.splitlines()
    )
    if re.search(r"\bdisable-device-node-modification\b", uncommented):
        raise ValueError(
            "CDI spec includes disable-device-node-modification "
            "(overmounts /proc/driver/nvidia/params and breaks unprivileged userns mount proc); "
            "run mise run pc:sync, mise run pc:apply-system --apply --allow-runner-change, "
            "sudo systemctl start nvidia-cdi-refresh.service, and recreate any running --cuda containers (dotfiles-v2)"
        )
    devices = run("nvidia-ctk", "cdi", "list").stdout.splitlines()
    if devices.count("nvidia.com/gpu=all") != 1:
        raise ValueError("nvidia.com/gpu=all does not resolve exactly once")
    return "refresh units and generated device spec match"


def cooling() -> str:
    for unit in ("h1-pump-full.service", "h1-radfan-curve.service"):
        run("systemctl", "is-active", "--quiet", unit)

    try:
        chips = [
            name.parent
            for name in Path("/sys/class/hwmon").glob("hwmon*/name")
            if name.read_text().strip() == "nct6798"
        ]
        if len(chips) != 1:
            raise ValueError("expected one nct6798 cooling controller")
        pump = int((chips[0] / "fan2_input").read_text())
        fan = int((chips[0] / "fan5_input").read_text())
    except OSError as error:
        raise ValueError("could not read cooling speeds from hwmon") from error

    if pump < 1500 or fan < 400:
        raise ValueError(
            f"cooling speeds below threshold: pump {pump} RPM, fan {fan} RPM"
        )
    return f"both units active, pump {pump} RPM, radiator fan {fan} RPM"


def disk_health_conf() -> dict[str, int]:
    """Integer settings from the deployed disk-health.conf, parsed like hw-watch.

    hw-watch runs sed 's/^KEY=//p' and keeps the last match, so match only
    unpadded `KEY=value` lines split on newline, last one wins, no CR strip.
    """
    try:
        lines = DISK_HEALTH_CONF.read_bytes().decode().split("\n")
        out: dict[str, int] = {}
        for key in ("NVME_MEDIA_ERRORS_BASELINE", "SCRUTINY_PORT"):
            values = [ln[len(key) + 1 :] for ln in lines if ln.startswith(key + "=")]
            if not values:
                raise KeyError(key)
            # Same rule as hw-watch: 1 to 18 ASCII digits, so both consumers agree.
            if not re.fullmatch(r"[0-9]{1,18}", values[-1]):
                raise ValueError(f"{key} must be 1 to 18 ASCII digits: {values[-1]!r}")
            out[key] = int(values[-1])
        if not 1 <= out["SCRUTINY_PORT"] <= 65535:
            raise ValueError(f"SCRUTINY_PORT out of range: {out['SCRUTINY_PORT']}")
        return out
    except (OSError, ValueError, KeyError) as error:
        raise ValueError(f"cannot read {DISK_HEALTH_CONF}: {error!r}") from error


def smartd() -> str:
    try:
        run("systemctl", "is-active", "--quiet", "smartd.service")
    except ValueError as error:
        raise ValueError(f"smartd.service is not active ({error})") from error
    return "smartd is active"


def scrub_timer() -> str:
    unit = "btrfs-scrub@-.timer"  # upstream monthly scrub of /
    try:
        run("systemctl", "is-enabled", "--quiet", unit)
        run("systemctl", "is-active", "--quiet", unit)
    except ValueError as error:
        raise ValueError(f"{unit} (monthly btrfs scrub) is off ({error})") from error
    return "monthly btrfs scrub timer is enabled and active"


PC_SILENT_RENEWED = Path("/var/lib/pc-silent/renewed")


def pc_silent_renewed(now: float | None = None) -> str:
    """An active timer alone cannot prove that ntfy accepted a scheduled message."""
    try:
        run("sudo", "-n", "grep", "-q", "[^[:space:]]", "/etc/hw-watch/ntfy-topic")
    except ValueError:
        raise ValueError("phone topic missing, unreadable or empty") from None
    try:
        stamp = PC_SILENT_RENEWED.lstat()
    except OSError as error:
        raise ValueError(
            "no readable pc-silent renewal stamp, check journalctl -t pc-silent"
        ) from error
    age = (time.time() if now is None else now) - stamp.st_mtime
    if not S_ISREG(stamp.st_mode) or not 0 <= age <= 86400:
        raise ValueError(
            "no valid pc-silent renewal in the last 24 hours, check journalctl -t pc-silent"
        )
    return f"pc-silent renewed {age / 60:.0f} minutes ago"


# agents:secrets-write (systemd timer every 10 min) rewrites a guest's 1-hour GitHub App lease once it is 30 minutes
# old. A lease past 45 minutes means the writer stopped (2026-12-06: a leaked fnox daemon held its lock) and guests
# start failing with 401 when it expires, so this row turns red with about 15 minutes to spare.
AGENT_SECRETS = Path.home() / ".local/state/agent-secrets"
LEASE_MAX_AGE = 45 * 60


def guest_lease_age(root: Path = AGENT_SECRETS, now: float | None = None) -> str:
    """Every registered guest (a folder holding `repo`) has a gh-token younger than LEASE_MAX_AGE.

    The writer fails its run when a registered guest gets no lease, so a registered guest without one is red too.
    Only mtimes are read; no token is opened. Explicit stat calls, not Path.is_dir()/is_file() (which swallow a
    PermissionError), so an unreadable root or guest folder is a red row rather than "no guests" or a skipped guest.
    """
    now = time.time() if now is None else now
    checked, stale = 0, []
    try:
        try:
            root.stat()
        except FileNotFoundError:
            return "no guest registrations"
        for reg in sorted(root.iterdir()):
            # A dot folder is a pending --register; a symlink is refused by the writer itself.
            if reg.name.startswith(".") or not S_ISDIR(reg.lstat().st_mode):
                continue
            try:
                (reg / "repo").stat()
            except FileNotFoundError:
                continue  # not a registered guest
            checked += 1
            try:
                age = now - (reg / "gh-token").stat().st_mtime
            except FileNotFoundError:
                stale.append(f"{reg.name} (no gh-token)")
                continue
            if age >= LEASE_MAX_AGE:
                stale.append(f"{reg.name} ({int(age // 60)} min)")
    except OSError as error:
        # Fail closed as a row (main() reports ValueError) instead of aborting the remaining rows.
        raise ValueError(
            f"cannot read guest registrations ({type(error).__name__})"
        ) from error
    if stale:
        raise ValueError(
            f"guest leases older than {LEASE_MAX_AGE // 60} min: {', '.join(stale)}; check "
            "`systemctl --user status dev.mise.agents-secrets` and for an fnox `daemon serve` holding "
            "~/.local/state/agent-secrets open (`ls -l /proc/<pid>/fd`)"
        )
    return f"{checked} guest lease(s) younger than {LEASE_MAX_AGE // 60} min"


def scrutiny() -> str:
    port = disk_health_conf()["SCRUTINY_PORT"]
    addresses = run("tailscale", "ip", "-4").stdout.split()
    if not addresses:
        raise ValueError("scrutiny cannot be checked: no Tailscale IPv4 address")
    address = addresses[0]
    url = f"http://{address}:{port}/api/health"
    try:
        with urlopen(url, timeout=10) as response:
            payload = json.loads(response.read()) if response.status == 200 else None
    except (OSError, http.client.HTTPException) as error:
        raise ValueError(f"scrutiny is not answering on {address}:{port}") from error
    except ValueError:
        payload = None
    healthy = isinstance(payload, dict) and payload.get("success")
    if healthy is not True:
        raise ValueError(f"scrutiny on {address}:{port} is not healthy")
    return f"scrutiny answers on {address}:{port}"


def nvme_media_errors() -> str:
    baseline = disk_health_conf()["NVME_MEDIA_ERRORS_BASELINE"]
    out = run("sudo", "-n", "nvme", "smart-log", "/dev/nvme0", "-o", "json").stdout
    errors = json.loads(out)["media_errors"]
    if errors > baseline:
        raise ValueError(
            f"NVMe media_errors {errors} exceed the baseline {baseline}: "
            "see docs/pc-machine-bootstrap.md (Disk health)"
        )
    return f"media_errors {errors} within baseline {baseline}"


def pending_updates() -> str:
    summaries = []
    with tempfile.TemporaryDirectory(prefix="pc-doctor-") as directory:
        for source, args, empty_exit in (
            ("official", ("checkupdates",), 2),
            ("AUR", ("yay", "-Qua"), 1),
        ):
            try:
                result = run(
                    *args,
                    accepted=(0, empty_exit),
                    timeout=45,
                    CHECKUPDATES_DB=f"{directory}/checkupdates",
                    XDG_CACHE_HOME=directory,
                )
                lines = result.stdout.splitlines()
                if result.returncode == empty_exit:
                    if lines or result.stderr.strip():
                        raise ValueError("unexpected output from empty result")
                elif not lines or any(not UPDATE.fullmatch(line) for line in lines):
                    raise ValueError("unexpected update listing")
                summaries.append(f"{source}: {len(lines)} waiting")
                for line in lines:
                    sys.stdout.write(f"      {source} {line}\n")
            except ValueError as error:
                summaries.append(f"{source}: unknown ({error})")
    summary = ", ".join(summaries)
    if "unknown" in summary:
        raise ValueError(summary)
    return summary


def declared_timers() -> dict[str, tuple[str, bool]]:
    """Declared systemd user timers as {timer unit: (service unit, recurring)}, read from config.pc.toml."""
    try:
        with (MISE_CONFIG_DIR / "config.pc.toml").open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise ValueError(
            f"cannot read config.pc.toml ({type(error).__name__})"
        ) from error
    units: object = config
    for key in ("bootstrap", "linux", "systemd", "units"):
        units = units.get(key, {}) if isinstance(units, dict) else None
        if not isinstance(units, dict):
            raise ValueError(f"config.pc.toml: `{key}` is not a table")
    timers: dict[str, tuple[str, bool]] = {}
    for name, body in units.items():
        if not name.endswith("-timer"):
            continue
        if isinstance(body, dict) and body.get("state") == "absent":
            continue
        unit = body.get("unit") if isinstance(body, dict) else None
        if not (isinstance(unit, str) and unit.strip()):
            raise ValueError(f"declared timer {name} has no `unit` to start")
        recurring = any(bool(body.get(key)) for key in RECURRING_TIMER_KEYS)
        timers[f"{UNIT_PREFIX}{name}.timer"] = (
            f"{UNIT_PREFIX}{unit.strip()}.service",
            recurring,
        )
    if not timers:
        raise ValueError("config.pc.toml declares no systemd user timers")
    return timers


def lease_refresh_seconds() -> int:
    """The writer's own refresh interval (its max_age), so the doctor never hard-codes it."""
    script = MISE_CONFIG_DIR / "tasks/agents/secrets-write"
    try:
        match = re.search(
            r"^max_age=(\d+)\s*(?:#.*)?$", script.read_text(), re.MULTILINE
        )
    except OSError as error:
        raise ValueError(
            f"cannot read {script.name} ({type(error).__name__})"
        ) from error
    if not match:
        raise ValueError("secrets-write declares no max_age")
    return int(match.group(1))


def unit_facts(unit: str, *props: str) -> dict[str, str]:
    """`systemctl --user show` properties of one unit as a dict; any unreadable manager is a failure."""
    args = [item for prop in props for item in ("-p", prop)]
    out = run("systemctl", "--user", "show", unit, *args, "--timestamp=unix").stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


_SPAN_UNITS = {
    "y": 31557600.0,
    "month": 2629800.0,
    "w": 604800.0,
    "d": 86400.0,
    "h": 3600.0,
    "min": 60.0,
    "s": 1.0,
    "ms": 1e-3,
    "us": 1e-6,
}


def timer_next_elapse(facts: dict[str, str], now: float, mono: float) -> float | None:
    """Seconds until the timer's next elapse (negative: overdue), or None when nothing is scheduled.

    NextElapseUSecRealtime is an `@epoch` stamp (calendar timers, `--timestamp=unix`); NextElapseUSecMonotonic is
    a systemd span since boot (`1d 28min 37.08s`, `infinity` or `0` when unset).
    """
    candidates: list[float] = []
    real = facts.get("NextElapseUSecRealtime", "")
    if (
        real.startswith("@")
        and real[1:].isascii()
        and real[1:].isdigit()
        and int(real[1:]) > 0
    ):
        candidates.append(int(real[1:]) - now)
    span = facts.get("NextElapseUSecMonotonic", "")
    parts = re.findall(r"(\d+(?:\.\d+)?)(y|month|w|d|h|min|ms|us|s)(?![a-z])", span)
    if parts and "".join(n + u for n, u in parts) == span.replace(" ", ""):
        candidates.append(sum(float(n) * _SPAN_UNITS[u] for n, u in parts) - mono)
    return min(candidates) if candidates else None


def timer_health() -> str:
    """Every declared user timer is active with a successful last run, and no guest lease is over 2x its refresh."""
    problems: list[str] = []
    timers = declared_timers()
    for timer, (service, recurring) in sorted(timers.items()):
        try:
            timer_facts = unit_facts(
                timer,
                "LoadState",
                "ActiveState",
                "SubState",
                "LastTriggerUSec",
                "NextElapseUSecRealtime",
                "NextElapseUSecMonotonic",
                "ActiveEnterTimestampMonotonic",
            )
            service_facts = unit_facts(service, "LoadState", "ActiveState", "Result")
        except ValueError as error:
            problems.append(f"{timer}: {error}")
            continue
        for unit, facts in ((timer, timer_facts), (service, service_facts)):
            if facts.get("LoadState") != "loaded":
                problems.append(
                    f"{unit} is not loaded (LoadState={facts.get('LoadState')})"
                )
        if timer_facts.get("ActiveState") != "active":
            problems.append(f"{timer} is not active")
        elif timer_facts.get("LoadState") == "loaded":
            never_fired = timer_facts.get("LastTriggerUSec", "") in (
                "",
                "n/a",
                "0",
                "@0",
            )
            waiting_for_service = timer_facts.get(
                "SubState"
            ) == "running" or service_facts.get("ActiveState") in (
                "active",
                "activating",
                "reloading",
            )
            if not waiting_for_service:
                mono = time.clock_gettime(time.CLOCK_MONOTONIC)
                raw_enter = timer_facts.get("ActiveEnterTimestampMonotonic", "")
                enter_s = (
                    int(raw_enter) / 1e6
                    if raw_enter.isascii() and raw_enter.isdigit()
                    else 0.0
                )
                active_s = mono - enter_s
                ahead = timer_next_elapse(timer_facts, time.time(), mono)
                if never_fired:
                    # Never fired since the manager started: fine while a next elapse is still ahead (a calendar timer
                    # waiting for its window), red only when nothing is scheduled or the elapse is overdue past the grace.
                    if active_s > NEVER_FIRED_GRACE_S and (
                        ahead is None or ahead < -NEVER_FIRED_GRACE_S
                    ):
                        why = "has nothing scheduled" if ahead is None else "is overdue"
                        problems.append(
                            f"{timer} has been active {int(active_s) // 60} min, never fired and {why}"
                        )
                elif recurring:
                    if ahead is None:
                        problems.append(f"{timer} has nothing scheduled")
                    elif ahead < -NEVER_FIRED_GRACE_S:
                        problems.append(
                            f"{timer} next elapse is overdue ({int(-ahead) // 60} min)"
                        )
        if (
            service_facts.get("LoadState") == "loaded"
            and service_facts.get("Result") != "success"
        ):
            problems.append(
                f"{service} last run failed (Result={service_facts.get('Result')}; journalctl --user -u {service})"
            )
    limit: int | None = None
    try:
        limit = 2 * lease_refresh_seconds()
    except ValueError as error:
        problems.append(str(error))
    now = time.time()
    leases = 0
    try:
        try:
            AGENT_SECRETS_STATE.stat()
            entries = sorted(AGENT_SECRETS_STATE.iterdir())
        except FileNotFoundError:
            entries = []
    except OSError as error:
        problems.append(f"cannot read guest registrations ({type(error).__name__})")
        entries = []
    for reg in entries:
        if reg.name.startswith("."):
            continue
        try:
            if not S_ISDIR(reg.lstat().st_mode):
                continue
            (reg / "repo").stat()
        except FileNotFoundError:
            continue
        except OSError as error:
            problems.append(
                f"{reg.name}: cannot read guest registration ({type(error).__name__})"
            )
            continue
        leases += 1
        try:
            age = now - (reg / "gh-token").stat().st_mtime
        except FileNotFoundError:
            problems.append(f"{reg.name}: no gh-token lease")
            continue
        except OSError as error:
            problems.append(
                f"{reg.name}: cannot read gh-token lease ({type(error).__name__})"
            )
            continue
        if limit is not None and age > limit:
            problems.append(
                f"{reg.name}: lease is {int(age) // 60} min old (limit {limit // 60}, 2x the {limit // 120} min refresh)"
            )
    if problems:
        raise ValueError("; ".join(problems))
    assert limit is not None
    return f"{len(timers)} declared timers ran clean and {leases} guest leases are within {limit // 60} min"


def fence_drops() -> str:
    mismatches = []
    for program, rules in FENCE.items():
        listed = run("sudo", "-n", program, "-t", "mangle", "-S").stdout.splitlines()
        if not any(line.startswith("-P INPUT ") for line in listed):
            raise ValueError(f"{program} did not list the mangle INPUT chain")
        mismatches.extend(
            f"{program} {rule}" for rule in rules if listed.count(rule) != 1
        )
    if mismatches:
        raise ValueError("missing or duplicate drops: " + ", ".join(mismatches))
    return "each of the 3 fence drops is present once"


def runner_config() -> str:
    installed = "/etc/gha-runner/runner.json"
    declared = Path.home() / ".config/mise/assets/pc/runner.json"
    rows = ["slot  memory  cpus  state"]
    problems = []
    drift = False
    try:
        hashes = run("sudo", "-n", "sha256sum", installed, str(declared)).stdout
        installed_hash, declared_hash = hashes.splitlines()
        drift = installed_hash.split(" ", 1)[0] != declared_hash.split(" ", 1)[0]
    except ValueError as error:
        problems.append(
            f"cannot compare runner configs ({error}); fix the comparison probe"
        )
    try:
        inventory = run(
            "sudo",
            "-n",
            "jq",
            "-er",
            ".defaults as $d | .slots | to_entries[] | "
            "[.key, (.value.memory // $d.memory), (.value.cpus // $d.cpus)] | @tsv",
            installed,
        )
        if not inventory.stdout.strip():
            raise ValueError("empty installed slot inventory")
        for line in inventory.stdout.splitlines():
            name, memory, cpus = line.split("\t")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name):
                raise ValueError("invalid installed slot name")
            unit = f"gha-slot@{name}.service"
            state = run(
                "systemctl", "show", "--property=UnitFileState", "--value", unit
            ).stdout.strip()
            active = run(
                "systemctl", "show", "--property=ActiveState", "--value", unit
            ).stdout.strip()
            rows.append(
                f"{name}  {memory}  {cpus}  {state or 'unknown'}/{active or 'unknown'}"
            )
            if state != "enabled" or active != "active":
                problems.append(
                    f"{unit} is not enabled/active; inspect the unit and fix or re-qualify the slot"
                )
    except ValueError as error:
        problems.append(
            f"cannot inspect installed slots ({error}); fix the inventory or service probe and re-check the candidate"
        )
    table = "\n" + "\n".join(rows)
    if drift:
        message = "installed runner config differs from source"
        if not problems:
            message += "; run mise run pc:apply-system --apply --allow-runner-change"
        problems.insert(0, message)
    if problems:
        raise ValueError(", ".join(problems) + table)
    return table


def runner_image_fresh() -> str:
    """The image the runners start was built from the installed Dockerfile, digests included (#1150)."""
    want = run("sha256sum", "/etc/gha-runner/Dockerfile").stdout.split()[0]
    image = run(
        "sudo", "-n", "jq", "-er", ".image", "/etc/gha-runner/runner.json"
    ).stdout.strip()
    label = '{{index .Config.Labels "gha-slot.dockerfile"}}'
    have = run("docker", "image", "inspect", "-f", label, image).stdout.strip()
    if have != want:
        raise ValueError(
            f"{image} was not built from the installed Dockerfile; pc:apply-merged builds it, and "
            "`journalctl --user -u dev.mise.pc-apply-merged` says why it did not"
        )
    return f"{image} matches its Dockerfile"


def runner_memory_budget() -> str:
    report = run("sudo", "-n", RUNNER_BUDGET_CHECKER, "budget-check").stdout.strip()
    if not report:
        raise ValueError("gha-slot budget check returned no report")
    return report


def _process_identity(pid: str) -> tuple[str, int, float] | None:
    """(boot id, start ticks, start epoch seconds) of a live process, or None.

    The start time is /proc/<pid>/stat field 22 (clock ticks after boot); the command name
    (field 2) may contain spaces and parentheses, so parse after its closing parenthesis.
    """
    try:
        stat = (PROC / pid / "stat").read_text()
        boot_id = (PROC / "sys/kernel/random/boot_id").read_text().strip()
        btime = next(
            int(line.split()[1])
            for line in (PROC / "stat").read_text().splitlines()
            if line.startswith("btime ")
        )
        ticks = int(stat.rpartition(")")[2].split()[19])
    except (OSError, ValueError, StopIteration, IndexError):
        return None
    return boot_id, ticks, btime + ticks / CLOCK_TICKS


def _slot_process_alive(pid: str, slot: str = "") -> bool:
    try:
        cmdline = (PROC / pid / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    if not any(part.endswith(b"gha-slot") for part in cmdline[:3]):
        return False
    return not slot or slot.encode() in cmdline


def _created_epoch(created: str) -> float | None:
    """Docker's RFC 3339 `Created` (nanosecond fraction, trailing Z) as epoch seconds."""
    match = re.fullmatch(
        r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z", str(created or "")
    )
    if not match:
        return None
    moment = datetime.datetime.fromisoformat(match.group(1) + "+00:00")
    return moment.timestamp() + float("0." + (match.group(2) or "0"))


def _owner_kind(container: dict) -> str:
    """ "labelled", "legacy" or "" for a running container's owning gha-slot process.

    A PID alone proves nothing: Linux reuses PIDs, so a stale container could match a later
    round (or, for a warm step, another slot's process). Containers started by a launcher
    that records the owner carry its boot id and process start time as labels, and both
    must match the live process; the slot must match its command line. Containers created
    before those labels existed are accepted only when their owner process started no
    later than the container was created.
    """
    labels = container.get("Config", {}).get("Labels") or {}
    name = str(container.get("Name", "")).lstrip("/")
    job = re.fullmatch(r"pc-x86-(.+)-\d{14}", name)
    warm = re.fullmatch(r"pc-x86-(.+)-warm-(\d+)", name)
    named = job or warm
    named_slot = named.group(1) if named else ""
    slot = labels.get("gha-slot.slot", "")
    if slot and named_slot and slot != named_slot:
        return ""
    slot = slot or named_slot
    parts = labels.get("gha-slot.round", "").split("-")
    pid = labels.get("gha-slot.owner-pid", "")
    if not pid:
        if job:
            pid = parts[1] if len(parts) == 3 else ""
        elif warm:
            pid = warm.group(2)
        else:
            tail = re.fullmatch(r"pc-x86-.+-(\d+)", name)
            pid = tail.group(1) if tail else ""
    if not pid.isdigit() or not _slot_process_alive(pid, slot):
        return ""
    identity = _process_identity(pid)
    if identity is None:
        return ""
    boot_id, ticks, started = identity
    recorded_boot = labels.get("gha-slot.boot-id", "")
    recorded_start = labels.get("gha-slot.owner-start", "")
    # Legacy matching only when ALL owner-label keys are absent: a container with any of them is
    # labelled, and a partial set (e.g. only owner-pid) can never pass as one.
    if any(
        key in labels
        for key in ("gha-slot.owner-pid", "gha-slot.boot-id", "gha-slot.owner-start")
    ):
        matches = recorded_boot == boot_id and recorded_start == str(ticks)
        return "labelled" if matches else ""
    created = _created_epoch(str(container.get("Created", "")))
    return "legacy" if created is not None and started <= created + 2 else ""


def runner_orphans() -> str:
    """Flag pc-x86-* containers that no live gha-slot process instance owns."""
    ids = run(
        "docker", "ps", "-a", "--filter", "name=^pc-x86-", "--format", "{{.ID}}"
    ).stdout.split()
    containers: list[dict] = []
    if ids:
        # `docker ps --format` flattens .Labels into one string; inspect keeps the label map.
        # Exit 1 only means a container vanished between the two calls.
        inspected = run("docker", "inspect", *ids, accepted=(0, 1)).stdout
        containers = json.loads(inspected or "[]")
        if not containers:
            # Every listed container may have finished (a --rm job) before inspect ran: that is zero
            # containers only when a fresh listing agrees; otherwise inspect itself failed.
            again = run(
                "docker", "ps", "-a", "--filter", "name=^pc-x86-", "--format", "{{.ID}}"
            ).stdout.split()
            if again:
                raise ValueError(
                    "docker inspect returned nothing for existing pc-x86 containers"
                )
    orphans: list[str] = []
    kinds = {"labelled": 0, "legacy": 0}
    for container in containers:
        state = container.get("State", {}).get("Status", "")
        kind = _owner_kind(container) if state == "running" else ""
        if kind:
            kinds[kind] += 1
        else:
            orphans.append(f"{str(container.get('Name', '')).lstrip('/')} ({state})")
    if orphans:
        raise ValueError(
            "pc-x86 containers without a live gha-slot owner: "
            + ", ".join(orphans)
            + "; verify the runner is idle and unregistered, then remove each by hand"
        )
    owned = kinds["labelled"] + kinds["legacy"]
    note = (
        f" ({kinds['legacy']} predate the owner labels; matched by start order)"
        if kinds["legacy"]
        else ""
    )
    return f"{owned} pc-x86 container(s), all owned by a live gha-slot process{note}"


def apt_cache_route() -> str:
    destination = run(
        "docker",
        "inspect",
        "--type",
        "container",
        "--format",
        '{{with index .NetworkSettings.Networks "apt-cache"}}{{.IPAddress}}{{end}}',
        "acu-trial",
    ).stdout.strip()
    ipaddress.IPv4Address(destination)
    rules = run("sudo", "-n", "ufw", "show", "added").stdout.splitlines()
    expected_tail = [
        "to",
        destination,
        "port",
        "3142",
        "proto",
        "tcp",
        "comment",
        "apt-cache",
    ]
    routes = [
        shlex.split(line)
        for line in rules
        if line.startswith("ufw route ") and "apt-cache" in line
    ]
    if len(routes) != 1:
        raise ValueError("expected exactly one apt-cache route")
    route = routes[0]
    if (
        route[:7] != ["ufw", "route", "allow", "in", "on", "tailscale0", "from"]
        or route[8:] != expected_tail
    ):
        raise ValueError(
            "apt-cache route differs from the running cache destination or policy"
        )
    source = ipaddress.IPv4Address(route[7])
    if source not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise ValueError("apt-cache route source is outside the tailnet address range")
    return "TCP 3142 route is limited to one tailnet source and the running cache"


def main() -> int:
    os.environ.update(
        MISE_AUTO_INSTALL="0",
        MISE_NOT_FOUND_AUTO_INSTALL="0",
        MISE_ENV="linux,pc",
        MISE_SYSTEM_CONFIG_DIR="/nonexistent",
        MISE_YES="1",
    )
    checks = (
        ("bootstrap-status", lambda: bootstrap("status")),
        ("bootstrap-plan", lambda: bootstrap("plan")),
        ("dead-mise-shims", dead_shims),
        ("reviewer-plugins", reviewer_plugins),
        ("kernel-watch", kernel_watch),
        ("cpu-limit", cpu_limit),
        ("rr-zen", rr_zen),
        ("docker-privileged-flag", privileged),
        ("gpu-cdi", gpu_cdi),
        ("cooling", cooling),
        ("smartd", smartd),
        ("btrfs-scrub-timer", scrub_timer),
        ("pc-silent-renewed", pc_silent_renewed),
        ("guest-lease-age", guest_lease_age),
        ("scrutiny", scrutiny),
        ("nvme-media-errors", nvme_media_errors),
        ("pending-updates", pending_updates),
        ("timer-health", timer_health),
        ("fence-drops", fence_drops),
        ("runner-memory-budget", runner_memory_budget),
        ("runner-orphans", runner_orphans),
        ("runner-config", runner_config),
        ("runner-image-fresh", runner_image_fresh),
        ("apt-cache-route", apt_cache_route),
    )
    ok = True
    for name, check in checks:
        try:
            message = check()
            sys.stdout.write(f"PASS  {name}: {message}\n")
        except (ValueError, KeyError, TypeError) as error:
            ok = False
            sys.stdout.write(f"FAIL  {name}: {error}\n")
        sys.stdout.flush()
    return int(not ok)


if __name__ == "__main__":
    raise SystemExit(main())
