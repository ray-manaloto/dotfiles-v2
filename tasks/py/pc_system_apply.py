"""Classify `mise bootstrap plan -J` for pc:apply-system.

Streamed to pc over ssh, stdlib only. Reads a plan report and decides what a system apply
(`files`, `services`, `firewall`, `linux-systemd-units`) may do:

* exit 0: nothing to apply
* exit 10: changes, all safe to apply
* exit 11: refused (runner-affecting change without --allow-runner-change, firewall content with
  --hold-firewall, or a resource whose state is unknown and is not created by the same plan)

Output lines are `CHANGE`, `RUNNER`, `MANUAL`, `FIREWALL`, `REFUSE` and `RESTART <unit>`; the task greps them.
"""

import json
import sys

# Allowlist: only these resources may change without --allow-runner-change. Every other file, directory,
# service or firewall resource (gha-*, ufw, docker, sysctl, CDI, any new declaration) counts as runner
# affecting, because it can end a running job or open the fence. Fail closed on anything unlisted.
SAFE_FILES = frozenset(
    {
        "/etc/smartd.conf",
        "/etc/disk-health.conf",
        "/usr/local/sbin/smartd-notify",
        "/usr/local/sbin/hw-watch",
        "/etc/systemd/system/scrutiny.service",
        "/etc/systemd/system/hw-watch.service",
        "/etc/systemd/system/hw-watch.timer",
        "/etc/systemd/system/hw-heartbeat.service",
        "/etc/systemd/system/hw-heartbeat.timer",
        "/etc/systemd/system/h1-pump-full.service",
        "/etc/systemd/system/h1-radfan-curve.service",
        "/usr/local/sbin/h1-pump-full",
        "/usr/local/sbin/h1-radfan-curve",
        "/etc/modules-load.d/nct6775.conf",
    }
)
SAFE_DIRECTORIES = frozenset({"/var/lib/scrutiny"})
SAFE_SERVICES = frozenset(
    {
        "smartd.service",
        "scrutiny.service",
        "hw-watch.timer",
        "hw-heartbeat.timer",
        "btrfs-scrub@-.timer",
        "agent-secrets",
    }
)
# config.pc.toml: "Keep cooling restarts explicit"; the task never restarts these.
COOLING_MARKERS = ("h1-pump-full", "h1-radfan-curve")
# Changed file -> units that keep running with the old content until restarted. Files do not notify
# services in mise (no `notify` declared), so the task restarts exactly these when they were already
# active. Oneshot services and scripts are picked up by their next run and are not listed.
RESTART_MAP = {
    "/etc/smartd.conf": ("smartd.service",),
    "/etc/disk-health.conf": ("scrutiny.service",),
    "/etc/systemd/system/scrutiny.service": ("scrutiny.service",),
    "/etc/systemd/system/hw-watch.timer": ("hw-watch.timer",),
    "/etc/systemd/system/hw-heartbeat.timer": ("hw-heartbeat.timer",),
}
SYSTEM_UNIT_DIR = "/etc/systemd/system/"
# User-scope systemd units pc:apply-system may create or change (config.pc.toml).
USER_SYSTEMD_UNITS = frozenset(
    {
        "agents-secrets",
        "agents-secrets-timer",
        "drive-offload",
        "drive-offload-timer",
        "harness-upgrade",
        "harness-upgrade-timer",
        "host-reclaim",
        "host-reclaim-timer",
        "maintenance-daily",
        "maintenance-daily-timer",
        "pc-update-detect",
        "pc-update-detect-timer",
        "pc-update-resume",
        "pc-update-window",
        "pc-update-window-timer",
    }
)
# Firewall content, by resource kind or a marker in its name: the ufw rule files and service, the gha-fence
# unit and its rules. --hold-firewall (the unattended nightly pc:update) refuses a plan that changes any of it;
# an unlisted new firewall name is still runner content, so it is never applied without --allow-runner-change.
FIREWALL_MARKERS = ("ufw", "fence", "netguard", "iptables", "nftables", "firewall")
APPLIED_KINDS = {
    "file",
    "directory",
    "service",
    "user-service",
    "firewall",
    "linux-systemd-unit",
}


def is_protected(kind: str, name: str) -> bool:
    if kind == "linux-systemd-unit":
        return name not in USER_SYSTEMD_UNITS
    if kind == "file":
        return name not in SAFE_FILES
    if kind == "directory":
        return name not in SAFE_DIRECTORIES
    if kind in ("service", "user-service"):
        return name not in SAFE_SERVICES
    return True


def is_firewall(kind: str, name: str) -> bool:
    return kind == "firewall" or any(
        marker in name.lower() for marker in FIREWALL_MARKERS
    )


def is_cooling(name: str) -> bool:
    return any(marker in name for marker in COOLING_MARKERS)


def unit_file(name: str, created: set[str]) -> str:
    """Unit file that provides `name`; prefer a created instance file to its template (`gha-slot@.service`)."""
    base = name if "." in name.split("@")[-1] else name + ".service"
    if "@" in base and SYSTEM_UNIT_DIR + base not in created:
        head, tail = base.split("@", 1)
        base = head + "@." + tail.rsplit(".", 1)[-1]
    return SYSTEM_UNIT_DIR + base


def decide(
    plan: dict, allow_runner: bool, hold_firewall: bool = False
) -> tuple[int, list[str]]:
    resources = plan["resources"]
    created = {
        r["id"]["name"]
        for r in resources
        if r["id"]["kind"] == "file" and r["action"] == "create"
    }
    pending = [
        r
        for r in resources
        if r["id"]["kind"] in APPLIED_KINDS and r["action"] not in ("noop", "run")
    ]
    lines: list[str] = []
    refused = False
    restarts: list[str] = []
    runner = False
    held = False
    for r in pending:
        kind, name, action = r["id"]["kind"], r["id"]["name"], r["action"]
        lines.append(f"CHANGE {action} {kind}:{name}")
        if action == "unknown" and (
            kind != "service" or unit_file(name, created) not in created
        ):
            refused = True
            lines.append(
                f"REFUSE {kind}:{name} has an unknown state the apply cannot resolve"
            )
            continue
        if hold_firewall and is_firewall(kind, name):
            held = True
            lines.append(f"FIREWALL {kind}:{name} ({action})")
        if is_protected(kind, name):
            runner = True
            lines.append(f"RUNNER {kind}:{name} ({action})")
        if is_cooling(name):
            lines.append(
                f"MANUAL {kind}:{name} changed; cooling units are not restarted by the apply"
            )
        if kind == "file":
            for unit in RESTART_MAP.get(name, ()):
                if unit not in restarts:
                    restarts.append(unit)
    if runner and not allow_runner:
        refused = True
        lines.append(
            "REFUSE runner or firewall content would change; rerun with --allow-runner-change after the slots are idle"
        )
    if held:
        refused = True
        lines.append(
            "REFUSE firewall content would change; this unattended run holds it for the owner"
            " (apply by hand: pc:apply-system --apply --allow-runner-change)"
        )
    if refused:
        return 11, lines
    lines.extend(f"RESTART {unit}" for unit in restarts)
    return (10 if pending else 0), lines


def unit_resources(report: dict) -> list[dict]:
    """The bootstrap plan omits user units. Their native status reports desired state."""
    systemd = report["systemd"]
    units = systemd["units"]
    if systemd["available"] is not True or not isinstance(units, list):
        raise ValueError("systemd unit inventory unavailable")
    resources = []
    for unit in units:
        name, desired = unit["name"], unit["desired"]
        if not isinstance(name, str) or not name or not isinstance(desired, bool):
            raise ValueError("invalid systemd unit status")
        resources.append(
            {
                "id": {"kind": "linux-systemd-unit", "name": name},
                "action": "noop" if desired else "update",
            }
        )
    # The native apply has no name filter and acts on every configured unit.
    if any(r["action"] == "update" for r in resources):
        for resource in resources:
            if resource["action"] == "noop":
                resource["action"] = "reapply"
    return resources


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "classify":
        sys.stderr.write(
            "usage: pc_system_apply.py classify PLAN.json [UNITS.json] [--allow-runner-change] [--hold-firewall]\n"
        )
        return 2
    try:
        with open(argv[1], encoding="utf-8") as handle:
            plan = json.load(handle)
        if len(argv) > 2 and not argv[2].startswith("--"):
            with open(argv[2], encoding="utf-8") as handle:
                plan["resources"].extend(unit_resources(json.load(handle)))
        code, lines = decide(
            plan, "--allow-runner-change" in argv[2:], "--hold-firewall" in argv[2:]
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.stderr.write(f"pc_system_apply: unreadable plan ({type(error).__name__})\n")
        return 12
    sys.stdout.write("".join(line + "\n" for line in lines))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
