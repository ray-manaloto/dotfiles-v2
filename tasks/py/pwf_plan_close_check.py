"""Doctor check: `plan_close` honors the installed planning-with-files writer contract.

`tasks/py/plan_close.py` closes a landed plan's phases through planning-with-files'
own `phase-status.sh` and re-attests with `attest-plan.sh`. The scripts are installed on
the host (Codex/Claude plugin cache mirrored to `~/.local/share/agy-pwf/current`), so
this is a host fact no hermetic unit test can see: run the real helper against the
installed scripts in a scratch plan and require

- checked phases close (`complete`), a `Carried forward:` phase stays `pending`,
- a second run changes nothing (idempotent) and appends the landing line once,
- a stale `.attestation` is repaired to the final plan digest.

Passes with a note when planning-with-files is not installed. Under
`DOTFILES_DOCTOR_CANARY=1` it uses the fixture tree's `scripts/` instead of the host
install, so the known-bad canary proves the check can fail.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PLAN_ID = "2026-12-01-fixture-plan"
MERGE_SHA = "a" * 40
CARRIED = (
    "### Phase 4: Deploy\n"
    "- [ ] Live deploy tracked in issue 123\n"
    "- **Carried forward:** live deploy tracked in issue 123\n"
    "- **Status:** pending\n"
)
PLAN = f"""# Task Plan: Fixture

## Goal
Fixture goal

## Phases

### Phase 1: Discovery
- [x] Done
- **Status:** complete

### Phase 2: Implementation
- [x] Execute
- **Status:** in_progress

### Phase 3: Delivery
- [x] Deliver
- **Status:** pending

{CARRIED}
## Errors Encountered
| Error | Resolution |
|-------|------------|
"""


def _load_plan_close():
    path = Path(__file__).resolve().with_name("plan_close.py")
    spec = importlib.util.spec_from_file_location("plan_close", path)
    if spec is None or spec.loader is None:
        raise SystemExit("pwf-plan-close: cannot load plan_close.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def say(message: str, *, err: bool = False) -> None:
    (sys.stderr if err else sys.stdout).write(message + "\n")


def scripts_dir(plan_close) -> Path | None:
    """The installed scripts, or the canary tree's scripts under DOTFILES_DOCTOR_CANARY."""
    if os.environ.get("DOTFILES_DOCTOR_CANARY") == "1":
        canary = Path.cwd() / "scripts"
        return canary if (canary / "phase-status.sh").is_file() else None
    try:
        return plan_close.find_scripts(Path.home())
    except SystemExit:
        return None


def statuses(plan: Path) -> list:
    return [
        line.split("**Status:**")[1].strip()
        for line in plan.read_text(encoding="utf-8").splitlines()
        if "**Status:**" in line
    ]


def run_helper(root: Path, scripts: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PLAN")}
    env["PWF_SCRIPTS_DIR"] = str(scripts)
    return subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve().with_name("plan_close.py")),
            "--main-root",
            str(root),
            "--plan-id",
            PLAN_ID,
            "--pr",
            "7",
            "--merge-sha",
            MERGE_SHA,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )


def fail(problem: str, proc: subprocess.CompletedProcess | None = None) -> int:
    detail = ""
    if proc is not None:
        detail = (proc.stdout + proc.stderr).strip()
    say(f"pwf-plan-close: {problem}" + (f" ({detail})" if detail else ""), err=True)
    return 1


def main() -> int:
    plan_close = _load_plan_close()
    scripts = scripts_dir(plan_close)
    if scripts is None:
        say("pwf-plan-close: planning-with-files scripts not installed; skipped")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan_dir = root / ".planning" / PLAN_ID
        plan_dir.mkdir(parents=True)
        plan_file = plan_dir / "task_plan.md"
        plan_file.write_text(PLAN, encoding="utf-8")
        (plan_dir / "progress.md").write_text("# Progress\n", encoding="utf-8")
        # Deliberately stale: a previous run's hash, older than the plan.
        (plan_dir / ".attestation").write_text("0" * 64 + "\n", encoding="utf-8")
        os.utime(plan_dir / ".attestation", ns=(1, 1))

        first = run_helper(root, scripts)
        if first.returncode != 0:
            return fail("plan_close failed on the installed scripts", first)
        got = statuses(plan_file)
        want = ["complete", "complete", "complete", "pending"]
        if got != want:
            return fail(f"phase statuses {got} != {want}", first)
        if "carried forward" not in (first.stdout + first.stderr).lower():
            return fail("the carried-forward phase was not reported", first)
        snapshot = {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}

        second = run_helper(root, scripts)
        if second.returncode != 0:
            return fail("plan_close is not idempotent", second)
        if snapshot != {
            p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()
        }:
            return fail("a second run changed the closed plan", second)
        progress = (plan_dir / "progress.md").read_text(encoding="utf-8")
        if progress.count(MERGE_SHA) != 1:
            return fail("the landing line was not appended exactly once", second)
        attested = (plan_dir / ".attestation").read_text(encoding="utf-8").strip()
        digest = hashlib.sha256(plan_file.read_bytes()).hexdigest()
        if attested != digest:
            return fail("the stale attestation was not repaired", second)
    say(f"pwf-plan-close: plan_close honors the installed writer at {scripts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
