#!/usr/bin/env python3
"""PR gate over `mise doctor project --json` plus the D126 severity ledger.

Contract (pinned by tests/test_doctor_json_contract.py against
tests/fixtures/doctor/project.json; verified on mise 2026.12.5):

    {"errors": [str], "checks": [{"name": str, "description": str|null,
     "source": str|null, "status": "pass"|"fail"|"error"|"skipped"|"blocked",
     "message": str|null, "hint": str|null}]}

Every field except `name` is treated as nullable, unknown statuses degrade to
"error", and `description` is NEVER parsed for severity (warn-only prose in
descriptions is exactly the trap this gate exists to replace). Severity comes
only from unix/home/.config/mise/assets/doctor-severity.json.

Gate semantics (D126):
- blocks ONLY on status "fail" for a check ledgered at level "fail";
- status "error" is retried once with --retry-errors, then advisory;
- status "blocked" reports its root cause once (the failing dependency's own
  entry), advisory;
- status "skipped" is info; a fail at level "warn" (or no ledger entry) is
  advisory;
- a ledger `bypass` entry (owner-approved, reason + D-id + future expiry)
  downgrades a failure but is always printed, never silent.

One-line agent contract (no code):  jq '.checks[] | select(.status=="fail")'
Repo-scope PR runs set DOTFILES_DOCTOR_SCOPE=repo, under which host-wrapped
checks self-skip via tasks/py/host_check.sh before this gate ever sees them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

LEDGER_REL = Path("unix/home/.config/mise/assets/doctor-severity.json")
STATUSES = frozenset({"pass", "fail", "error", "skipped", "blocked"})


@dataclass  # schema-first-ignore: runtime handle only
class DoctorCheck:
    name: str
    status: str
    description: str | None = None
    source: str | None = None
    message: str | None = None
    hint: str | None = None


@dataclass  # schema-first-ignore: runtime handle only
class DoctorReport:
    checks: list[DoctorCheck]
    errors: list[str] = field(default_factory=list)


@dataclass  # schema-first-ignore: runtime handle only
class GateVerdict:
    blocking: list[str] = field(default_factory=list)
    advisory: list[str] = field(default_factory=list)
    info: list[str] = field(default_factory=list)
    retry: list[str] = field(default_factory=list)
    bypassed: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return 1 if self.blocking else 0


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def parse_doctor_json(payload: object) -> DoctorReport:
    """Parse the `mise doctor project --json` shape; raise ValueError off-contract."""
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("doctor JSON top level must be an object")
    raw_checks = payload.get("checks")
    if not isinstance(raw_checks, list):
        raise ValueError("doctor JSON needs a checks list")
    raw_errors = payload.get("errors")
    errors = (
        [e for e in raw_errors if isinstance(e, str)]
        if isinstance(raw_errors, list)
        else []
    )
    checks: list[DoctorCheck] = []
    for entry in raw_checks:
        if not isinstance(entry, dict):
            raise ValueError("doctor JSON check entries must be objects")
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("doctor JSON check entry needs a non-empty name")
        status = entry.get("status")
        if status not in STATUSES:
            status = "error"
        checks.append(
            DoctorCheck(
                name=name,
                status=status,
                description=_opt_str(entry.get("description")),
                source=_opt_str(entry.get("source")),
                message=_opt_str(entry.get("message")),
                hint=_opt_str(entry.get("hint")),
            )
        )
    return DoctorReport(checks=checks, errors=errors)


@dataclass  # schema-first-ignore: runtime handle only
class Ledger:
    levels: dict[str, str] = field(default_factory=dict)
    bypass: dict[str, dict] = field(default_factory=dict)


def load_ledger(path: Path) -> Ledger:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("checks"), dict):
        raise ValueError("severity ledger needs a top-level checks object")
    levels: dict[str, str] = {}
    for name, entry in data["checks"].items():
        if isinstance(entry, dict) and isinstance(entry.get("level"), str):
            levels[str(name)] = entry["level"]
    raw_bypass = data.get("bypass", {})
    bypass = (
        {str(k): v for k, v in raw_bypass.items() if isinstance(v, dict)}
        if isinstance(raw_bypass, dict)
        else {}
    )
    return Ledger(levels=levels, bypass=bypass)


def _bypass_valid(entry: dict, today: date) -> bool:
    if entry.get("approved_by") != "owner":
        return False
    if not str(entry.get("reason") or "").strip():
        return False
    d_id = entry.get("d_id")
    if not isinstance(d_id, str) or not re.fullmatch(r"D[0-9]+", d_id):
        return False
    try:
        expiry = datetime.strptime(str(entry.get("expiry")), "%Y-%m-%d").date()
    except TypeError, ValueError:
        return False
    return expiry >= today


def evaluate(
    report: DoctorReport, ledger: Ledger, today: date | None = None
) -> GateVerdict:
    """Classify report checks against the ledger. Pure; description never read."""
    if today is None:
        today = datetime.now(UTC).date()
    verdict = GateVerdict()
    blocked: list[str] = []
    for check in report.checks:
        name, status = check.name, check.status
        if status == "pass":
            continue
        if status == "skipped":
            verdict.info.append(f"SKIP {name}: skipped (info)")
            continue
        if status == "blocked":
            blocked.append(name)
            continue
        if status == "error":
            verdict.retry.append(name)
            verdict.advisory.append(
                f"ADVISORY {name}: error (timeout); retry once with"
                " --retry-errors, then advisory"
            )
            continue
        # status == "fail"
        bypass = ledger.bypass.get(name)
        if bypass is not None and _bypass_valid(bypass, today):
            verdict.bypassed.append(name)
            verdict.advisory.append(
                f"BYPASS {name}: owner bypass ({bypass.get('d_id')}, expiry"
                f" {bypass.get('expiry')}): {bypass.get('reason')}"
            )
            continue
        level = ledger.levels.get(name)
        detail = check.message or check.hint or ""
        suffix = f" -- {detail}" if detail else ""
        if level == "fail":
            verdict.blocking.append(f"BLOCK {name}: fail at level fail{suffix}")
        elif level == "warn":
            verdict.advisory.append(f"ADVISORY {name}: fail at level warn{suffix}")
        else:
            verdict.advisory.append(
                f"ADVISORY {name}: fail with no ledger entry (advisory;"
                f" run doctor-config){suffix}"
            )
    if blocked:
        verdict.advisory.append(
            "ADVISORY blocked: "
            + ", ".join(blocked)
            + " blocked on a failed dependency; root cause reported once by"
            " that dependency's own entry above"
        )
    if report.errors:
        verdict.advisory.append(
            "ADVISORY doctor-json errors: " + "; ".join(report.errors)
        )
    return verdict


def verdict_lines(verdict: GateVerdict) -> list[str]:
    lines = [*verdict.blocking, *verdict.advisory, *verdict.info]
    lines.append(
        f"doctor-gate: {len(verdict.blocking)} blocking,"
        f" {len(verdict.advisory)} advisory, {len(verdict.info)} skipped"
    )
    return lines


def find_check_run(repo_root: Path, name: str) -> tuple[str, float] | None:
    """Return (run command, timeout seconds) for a declared check, or None."""
    candidates: list[Path] = [repo_root / "mise.toml"]
    candidates += sorted((repo_root / "mise" / "conf.d").rglob("*.toml"))
    mise_dir = repo_root / "unix/home/.config/mise"
    if mise_dir.is_dir():
        candidates += sorted(mise_dir.glob("config*.toml"))
        candidates += sorted((mise_dir / "conf.d").rglob("*.toml"))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
            continue
        spec = data.get("doctor", {}).get("checks", {}).get(name)
        if not isinstance(spec, dict) or not isinstance(spec.get("run"), str):
            continue
        timeout = 60.0
        raw = spec.get("timeout")
        match = (
            re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m)", raw)
            if isinstance(raw, str)
            else None
        )
        if match:
            value, unit = float(match[1]), match[2]
            timeout = (
                value / 1000 if unit == "ms" else value * 60 if unit == "m" else value
            )
        return spec["run"], timeout
    return None


def retry_errors(repo_root: Path, verdict: GateVerdict) -> list[str]:
    """Re-run each errored check once; return advisory lines for the retries."""
    lines: list[str] = []
    for name in verdict.retry:
        found = find_check_run(repo_root, name)
        if found is None:
            lines.append(f"ADVISORY {name}: error, no run command found to retry")
            continue
        run, timeout = found
        try:
            proc = subprocess.run(
                ["sh", "-c", run],
                cwd=repo_root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            ok = proc.returncode == 0
        except OSError, subprocess.TimeoutExpired:
            ok = False
        lines.append(
            f"ADVISORY {name}: error retried once -> {'pass' if ok else 'still error'}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="D126 doctor severity gate")
    parser.add_argument("--json", default="-", help="doctor JSON file ('-' = stdin)")
    parser.add_argument(
        "--ledger", default=str(LEDGER_REL), help="severity ledger path"
    )
    parser.add_argument("--repo-root", default=".", help="checkout root")
    parser.add_argument(
        "--retry-errors",
        action="store_true",
        help="re-run each status=error check once before grading it advisory",
    )
    parser.add_argument(
        "--scope",
        choices=("repo", "full"),
        default=None,
        help="default: DOTFILES_DOCTOR_SCOPE or full",
    )
    args = parser.parse_args(argv)
    repo_root = Path(args.repo_root).resolve()
    scope = args.scope or ("repo" if _scope_repo() else "full")

    raw = (
        sys.stdin.read()
        if args.json == "-"
        else Path(args.json).read_text(encoding="utf-8")
    )
    try:
        report = parse_doctor_json(raw)
        ledger_path = Path(args.ledger)
        if not ledger_path.is_absolute():
            ledger_path = repo_root / ledger_path
        ledger = load_ledger(ledger_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:  # fmt: skip
        sys.stderr.write(f"doctor-gate: cannot read contract or ledger: {exc}\n")
        return 2

    verdict = evaluate(report, ledger)
    if scope == "repo":
        sys.stdout.write(
            "doctor-gate: scope=repo (DOTFILES_DOCTOR_SCOPE=repo; host-wrapped"
            " checks self-skip via host_check.sh)\n"
        )
    if args.retry_errors and verdict.retry:
        verdict.advisory.extend(retry_errors(repo_root, verdict))
        verdict.retry = []
        verdict.advisory = [
            line
            for line in verdict.advisory
            if "error (timeout); retry once" not in line
        ]
    for line in verdict_lines(verdict):
        sys.stdout.write(line + "\n")
    return verdict.exit_code


def _scope_repo() -> bool:
    return os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo"


if __name__ == "__main__":
    raise SystemExit(main())
