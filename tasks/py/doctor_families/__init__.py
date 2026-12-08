"""Family registry for logic-heavy doctor checks (D126 hybrid modularization).

Command-only checks stay declarative `[doctor.checks.*]` entries (root
mise.toml or mise/conf.d fragments). Logic-heavy checks register here as a
family: one callable `(repo_root) -> CheckResult` per check name. doctor_checks.py
keeps its CLI and its per-check wrapper functions (backward compat for tests
and hk steps); the implementation moves into the family module.

Named future families (Phase 2, not yet moved): guest-path-order,
stdlib-only, config-hygiene. This phase moves pin-parity
(the mise-version-parity check) as proof.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path


@dataclass  # schema-first-ignore: runtime handle only
class CheckResult:
    """Normalized result of one family check."""

    name: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    message: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def exit_code(self) -> int:
        return 1 if self.errors else 0


FamilyFn = Callable[[Path], CheckResult]
FAMILIES: dict[str, FamilyFn] = {}


def register(name: str):
    """Decorator: register a family callable under its doctor check name."""

    def wrap(fn: FamilyFn) -> FamilyFn:
        FAMILIES[name] = fn
        return fn

    return wrap


def run_family(name: str, repo_root: Path) -> CheckResult:
    fn = FAMILIES.get(name)
    if fn is None:
        return CheckResult(
            name=name,
            errors=[f"{name}: no doctor family registered under that name"],
        )
    return fn(repo_root)


# Family modules register themselves on import.
from . import pin_parity as _pin_parity  # noqa: E402,F401
