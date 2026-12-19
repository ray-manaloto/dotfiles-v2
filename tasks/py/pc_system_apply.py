"""Classify `mise bootstrap plan -J` for pc:apply-system.

Streamed to pc over ssh, stdlib only. Reads a plan report and decides what a system apply
(`files`, `services`, `firewall`, `linux-systemd-units`) may do:

* exit 0: nothing to apply
* exit 10: changes, all safe to apply
* exit 11: refused (runner-affecting change without --allow-runner-change, content that --unattended
  holds for the owner, or a resource whose state is unknown and is not created by the same plan)

Output lines are `CHANGE`, `RUNNER`, `MANUAL`, `FIREWALL`, `FWAPPLY`, `HELD`, `SELF`, `REFUSE`,
`CHECK <tool> <asset>` and `RESTART <unit>`; the task greps them.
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
# unit and its rules. An unlisted new firewall name is still runner content, so it is never applied without
# --allow-runner-change.
FIREWALL_MARKERS = ("ufw", "fence", "netguard", "iptables", "nftables", "firewall")
# The firewall content --unattended (the nightly pc:update) applies (D157): these files, each with the
# unit that keeps the old rules loaded until it is restarted, and these two services. Any other firewall
# content (a `firewall` resource, a new file or unit) has no check here and is held for the owner.
FIREWALL_FILES = {
    "/etc/gha-runner/fence.rules": "gha-fence.service",
    "/etc/gha-runner/fence6.rules": "gha-fence.service",
    "/etc/systemd/system/gha-fence.service": "gha-fence.service",
    "/etc/ufw/before.rules": "ufw.service",
    "/etc/ufw/after.rules": "ufw.service",
}
FIREWALL_SERVICES = frozenset({"gha-fence.service", "ufw"})
# What the task parses, without loading, before it stops a slot or writes a file: `CHECK <tool> <asset>`,
# the declared rule file under assets/pc/ through the restore tool's own `--test` mode.
FIREWALL_CHECKS = (
    ("iptables-restore", "fence.rules"),
    ("ip6tables-restore", "fence6.rules"),
    ("iptables-restore", "ufw-before.rules"),
    ("iptables-restore", "ufw-after.rules"),
)
RUNNER_CONFIG = "/etc/gha-runner/runner.json"
SLOT_SERVICE = "gha-slot@"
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


def is_known_firewall(kind: str, name: str) -> bool:
    return (kind == "file" and name in FIREWALL_FILES) or (
        kind == "service" and name in FIREWALL_SERVICES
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


def slot_names(path: str | None) -> set[str] | None:
    """Slot names of a runner config (`{"slots": {...}}`) or of a bare JSON list of names; None when unreadable."""
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    names = document.get("slots") if isinstance(document, dict) else document
    if not isinstance(names, (dict, list)) or not all(
        isinstance(n, str) for n in names
    ):
        return None
    return set(names)


def held_reason(
    resource: dict, live: set[str] | None, declared: set[str] | None
) -> str | None:
    """Why an unattended run must leave this runner change to the owner, or None.

    The manual task restores every slot that was active when its drain began and writes the declared slot
    table over the one on pc, so two changes need the operator's steps (docs/pc-machine-bootstrap.md, the
    slot rollback and the qualification candidate): a slot service not declared `running`, and a runner
    config whose live copy holds a slot the declaration does not."""
    kind, name = resource["id"]["kind"], resource["id"]["name"]
    if kind == "service" and name.startswith(SLOT_SERVICE):
        desired = resource.get("desired")
        if not isinstance(desired, str) or not desired.startswith("running"):
            return "the slot is not declared running; stop it by hand first, the apply starts drained slots again"
    if kind == "file" and name == RUNNER_CONFIG:
        if live is None or declared is None:
            return "the slot table on pc could not be compared with the declared one"
        if live - declared:
            return "pc has a slot that is not declared (a qualification candidate); the apply would remove it"
    return None


def decide(
    plan: dict,
    allow_runner: bool,
    unattended: bool = False,
    live_slots: set[str] | None = None,
    declared_slots: set[str] | None = None,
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
    held_firewall = held_slot = held_units = False
    firewall_units: list[str] = []
    applies_firewall = False
    for r in pending:
        kind, name, action = r["id"]["kind"], r["id"]["name"], r["action"]
        lines.append(f"CHANGE {action} {kind}:{name}")
        # The hold markers come before the unknown-state refusal, so the caller still names the held
        # resource and its remedy when that resource is also unreadable.
        if unattended and is_firewall(kind, name):
            if is_known_firewall(kind, name):
                applies_firewall = True
                lines.append(f"FWAPPLY {kind}:{name} ({action})")
                unit = FIREWALL_FILES.get(name) if kind == "file" else None
                if unit and unit not in firewall_units:
                    firewall_units.append(unit)
            else:
                held_firewall = True
                lines.append(f"FIREWALL {kind}:{name} ({action})")
        reason = held_reason(r, live_slots, declared_slots) if unattended else None
        if reason:
            held_slot = True
            lines.append(f"HELD {kind}:{name} ({reason})")
        if unattended and kind == "linux-systemd-unit":
            # The nightly pc:update is itself one of these user units (pc-update-window), and the units
            # stage has no name filter: applying it from inside the run could stop the run half way.
            held_units = True
            lines.append(f"SELF {kind}:{name} ({action})")
        if action == "unknown" and (
            kind != "service" or unit_file(name, created) not in created
        ):
            refused = True
            lines.append(
                f"REFUSE {kind}:{name} has an unknown state the apply cannot resolve"
            )
            continue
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
    if held_firewall:
        refused = True
        lines.append(
            "REFUSE firewall content this unattended run has no check for would change; it holds it for the owner"
            # With a held slot in the same plan the by-hand apply is not the remedy: it would restart or
            # remove that slot.
            + (
                ""
                if held_slot
                else " (apply by hand: pc:apply-system --apply --allow-runner-change)"
            )
        )
    if held_units:
        refused = True
        lines.append(
            "REFUSE user systemd units would change; the nightly run is one of them and does not apply them"
            " from inside itself"
            + (
                ""
                if held_slot
                else " (apply by hand: pc:apply-system --apply --allow-runner-change)"
            )
        )
    if held_slot:
        # No by-hand command here: run as is, the manual apply would restart or remove the slot.
        refused = True
        lines.append(
            "REFUSE a runner slot would be stopped or removed; this unattended run holds it for the owner"
            " (follow the slot procedure in docs/pc-machine-bootstrap.md before any apply)"
        )
    if refused:
        return 11, lines
    if applies_firewall:
        # Every declared rule file is parsed, whichever of them changed: a start of ufw or the fence (the
        # services stage, a restart below) loads them all. The restarts go through the task's queue like
        # the others: only a unit that was active, and kept queued until the restart succeeds.
        lines.extend(f"CHECK {tool} {asset}" for tool, asset in FIREWALL_CHECKS)
        restarts.extend(unit for unit in firewall_units if unit not in restarts)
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
            "usage: pc_system_apply.py classify PLAN.json [UNITS.json] [--allow-runner-change]"
            " [--unattended [--live-slots=FILE] [--declared-runner=FILE]]\n"
        )
        return 2
    paths = {
        key: arg.split("=", 1)[1]
        for arg in argv[2:]
        for key in ("--live-slots", "--declared-runner")
        if arg.startswith(key + "=")
    }
    try:
        with open(argv[1], encoding="utf-8") as handle:
            plan = json.load(handle)
        if len(argv) > 2 and not argv[2].startswith("--"):
            with open(argv[2], encoding="utf-8") as handle:
                plan["resources"].extend(unit_resources(json.load(handle)))
        code, lines = decide(
            plan,
            "--allow-runner-change" in argv[2:],
            "--unattended" in argv[2:],
            slot_names(paths.get("--live-slots")),
            slot_names(paths.get("--declared-runner")),
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.stderr.write(f"pc_system_apply: unreadable plan ({type(error).__name__})\n")
        return 12
    sys.stdout.write("".join(line + "\n" for line in lines))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
