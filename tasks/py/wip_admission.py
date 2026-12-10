"""Resource-based WIP admission: may a new mutating piece of work start on this host?

This replaces the agent-count "WIP cap 3" (D109, amended by D137): the number of
mutating pieces in flight is decided by live host resources, not by counting agents.
Read-only research always admits and fans out uncapped.

One source of truth: every pressure signal and threshold here comes from
`gate_slot.py` (the `gate:slot` pressure model) — PSI cpu/memory on Linux, the
macOS memory-pressure level and idle+nice CPU ticks on macOS, and the fleet
disk guard. This module adds only the load-per-core rule for *starting* new
mutating work (gate:slot itself stays load-advisory for work already admitted)
and the ADMIT/HOLD verdict that enumerates every tripped threshold.

Thresholds (HOLD when tripped):
* 1-minute load average > `LOAD_PER_CORE_MAX` (2.0) x cores — the same factor the
  warn-only `host-load` doctor check uses.
* Linux PSI `some avg10` cpu >= `gate_slot.PSI_CPU_MAX` (90%), memory >=
  `gate_slot.PSI_MEM_MAX` (25%) — memory headroom.
* macOS `kern.memorystatus_vm_pressure_level` >= `gate_slot.MEM_LEVEL_MAX` (4 =
  critical) — memory headroom; macOS idle+nice CPU < 8% (`DOTFILES_GATE_CPU_AVAILABLE_MIN`).
* Disk at or above the fleet registry fail threshold (`gate_slot.disk_full_reason`).

`evaluate()` is pure: it takes a signals dict (the `gate_slot.signals()` shape),
a core count, and explicit thresholds, so tests use fixtures with no real
`/proc`, sysctl, or Mach dependency. `live_evaluate()` gathers the real signals
through gate_slot and fails closed (gate_slot exit 70) when they cannot be read.

CLI: `wip_admission.py [--kind mutating|readonly] [--json]` prints ADMIT/HOLD,
exits 0 on ADMIT and 75 on HOLD. The keep-CI-green lane is exempt by policy
(ROADMAP.md): fixing red main never waits for admission.
Runs under the mise-managed python3 (`python3 -I -B`): stdlib plus the sibling
gate_slot module, imported after an explicit sys.path bootstrap.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_slot

LOAD_PER_CORE_MAX = 2.0


class Thresholds:
    """Admission limits; pressure defaults are gate_slot's constants, not copies."""

    __slots__ = (
        "cpu_available_min",
        "load_per_core_max",
        "mem_level_max",
        "psi_cpu_max",
        "psi_mem_max",
    )

    def __init__(
        self,
        load_per_core_max: float = LOAD_PER_CORE_MAX,
        psi_cpu_max: float = gate_slot.PSI_CPU_MAX,
        psi_mem_max: float = gate_slot.PSI_MEM_MAX,
        mem_level_max: float = gate_slot.MEM_LEVEL_MAX,
        cpu_available_min: float = 8.0,
    ) -> None:
        self.load_per_core_max = load_per_core_max
        self.psi_cpu_max = psi_cpu_max
        self.psi_mem_max = psi_mem_max
        self.mem_level_max = mem_level_max
        self.cpu_available_min = cpu_available_min


class Admission:
    """One admission verdict; `reasons` names every tripped threshold."""

    __slots__ = ("kind", "reasons", "verdict")

    def __init__(self, verdict: str, kind: str, reasons: tuple[str, ...]) -> None:
        self.verdict = verdict  # ADMIT or HOLD
        self.kind = kind  # mutating or readonly
        self.reasons = reasons  # advisory notes when readonly

    @property
    def admitted(self) -> bool:
        return self.verdict == "ADMIT"


def evaluate(
    signals: dict[str, float | None],
    cores: int,
    *,
    kind: str = "mutating",
    thresholds: Thresholds | None = None,
    disk_reason: str | None = None,
) -> Admission:
    """ADMIT/HOLD for one mutating (or read-only) start from one signals sample.

    Pure: `signals` is the `gate_slot.signals()` shape (`load`, `psi_cpu`,
    `psi_mem`, `mem_level`, `cpu_available`; None for a pressure signal means
    unavailable on this platform and never blocks on its own. Load is the one
    exception: getloadavg exists on both supported platforms, so an unreadable
    load fails closed for mutating work and names itself in the reasons.
    Read-only work always admits; its tripped thresholds ride along as notes.
    """
    if kind not in ("mutating", "readonly"):
        raise ValueError(f"kind must be mutating or readonly, got {kind!r}")
    limits = thresholds or Thresholds()
    cores = max(1, int(cores))
    reasons: list[str] = []
    load = signals.get("load")
    if load is None:
        if kind == "mutating":
            reasons.append(
                "load average unreadable (fail-closed: cannot measure load/core)"
            )
    elif load > limits.load_per_core_max * cores:
        reasons.append(
            f"load {load:.1f} = {load / cores:.1f}/core > {limits.load_per_core_max:g}/core "
            f"(limit {limits.load_per_core_max * cores:.1f} on {cores} cores)"
        )
    psi_cpu = signals.get("psi_cpu")
    if psi_cpu is not None and psi_cpu >= limits.psi_cpu_max:
        reasons.append(
            f"cpu pressure {psi_cpu:.1f}% >= {limits.psi_cpu_max:g}% (Linux PSI)"
        )
    psi_mem = signals.get("psi_mem")
    if psi_mem is not None and psi_mem >= limits.psi_mem_max:
        reasons.append(
            f"memory pressure {psi_mem:.1f}% >= {limits.psi_mem_max:g}% (Linux PSI, memory headroom)"
        )
    mem_level = signals.get("mem_level")
    if mem_level is not None and mem_level >= limits.mem_level_max:
        reasons.append(
            f"macOS memory pressure level {int(mem_level)} >= {limits.mem_level_max:g} "
            "(4 = critical, memory headroom)"
        )
    available = signals.get("cpu_available")
    if available is not None and available < limits.cpu_available_min:
        reasons.append(
            f"macOS CPU idle+nice {available:.1f}% < {limits.cpu_available_min:g}%"
        )
    if disk_reason:
        reasons.append(disk_reason)
    if kind == "readonly":
        return Admission("ADMIT", kind, tuple(reasons))
    return Admission("HOLD" if reasons else "ADMIT", kind, tuple(reasons))


def live_thresholds() -> Thresholds:
    """Thresholds with gate_slot's runtime env overrides, read the same way `blocked_reason` reads them."""

    def pick(env_name: str, default: float) -> float:
        value = gate_slot.env_float(env_name, default)
        return default if value is None else value

    return Thresholds(
        psi_cpu_max=pick("DOTFILES_GATE_PSI_CPU_MAX", gate_slot.PSI_CPU_MAX),
        psi_mem_max=pick("DOTFILES_GATE_PSI_MEM_MAX", gate_slot.PSI_MEM_MAX),
        mem_level_max=pick("DOTFILES_GATE_MEMLEVEL_MAX", gate_slot.MEM_LEVEL_MAX),
        cpu_available_min=pick("DOTFILES_GATE_CPU_AVAILABLE_MIN", 8.0),
    )


def live_evaluate(*, kind: str = "mutating") -> Admission:
    """Evaluate admission from the live host via gate_slot.

    Mutating work fails closed when gate_slot cannot read its signals (its
    exit 70 propagates). Read-only research is policy-uncapped, so degraded
    reads admit with a note instead of failing.
    """
    if kind not in ("mutating", "readonly"):
        raise ValueError(f"kind must be mutating or readonly, got {kind!r}")
    try:
        signals = gate_slot.signals()
        disk_reason = gate_slot.disk_full_reason()
        thresholds = live_thresholds()
    except SystemExit as exc:
        if kind == "readonly":
            return Admission(
                "ADMIT",
                kind,
                (
                    f"host signals unavailable (gate:slot exit {exc.code}); "
                    "read-only research is uncapped",
                ),
            )
        raise
    return evaluate(
        signals,
        gate_slot.ncpu(),
        kind=kind,
        thresholds=thresholds,
        disk_reason=disk_reason,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wip_admission.py",
        description="Resource-based WIP admission (ADMIT/HOLD) from live gate:slot pressure signals",
    )
    parser.add_argument(
        "--kind",
        choices=("mutating", "readonly"),
        default="mutating",
        help="mutating work is resource-gated; readonly research always admits",
    )
    parser.add_argument("--json", action="store_true", help="Print the verdict as JSON")
    args = parser.parse_args(argv)
    admission = live_evaluate(kind=args.kind)
    if args.json:
        sys.stdout.write(
            json.dumps(
                {
                    "verdict": admission.verdict,
                    "kind": admission.kind,
                    "reasons": list(admission.reasons),
                }
            )
            + "\n"
        )
    elif admission.admitted:
        line = f"wip-admission: ADMIT (kind={admission.kind}): host has headroom for a new piece"
        if admission.reasons:
            line += "; read-only research is uncapped, resource notes: " + "; ".join(
                admission.reasons
            )
        sys.stdout.write(line + "\n")
    else:
        sys.stdout.write(
            f"wip-admission: HOLD (kind={admission.kind}): new mutating work waits for "
            "headroom; read-only research remains uncapped. Tripped: "
            + "; ".join(admission.reasons)
            + ". See `mise run gate:slot --status` for lanes and holders.\n"
        )
    return 0 if admission.admitted else 75


if __name__ == "__main__":
    sys.exit(main())
