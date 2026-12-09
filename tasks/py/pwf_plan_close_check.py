"""Doctor check: `plan_close` honors the installed planning-with-files writer contract.

`tasks/py/plan_close.py` closes a landed plan's phases through planning-with-files'
own `phase-status.sh` and re-attests with `attest-plan.sh`. The scripts are installed on
the host (Codex/Claude plugin cache mirrored to `~/.local/share/agy-pwf/current`), so
this is a host fact no hermetic unit test can see: run the real helper against the
installed scripts in a scratch plan and require

- checked phases close (`complete`), a `Carried forward:` phase stays `pending`,
- a stale-only `.attestation` is repaired without rewriting the closed plan, a further
  run changes nothing (idempotent) and the landing line is written once,

and it pins the `tasks/pr/land-post` wiring that passes shipkit's plan, PR and merge sha to
the helper. Passes with a note when planning-with-files is not installed. Under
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

# Phase 2 has an unchecked item: planning-with-files refuses to mark such a phase
# complete ("Verify it before marking the phase complete"), so plan_close leaves it open.
UNCHECKED = """# Task Plan: Fixture

## Phases

### Phase 1: Discovery
- [x] Done
- **Status:** complete

### Phase 2: Implementation
- [ ] Execute
- **Status:** in_progress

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


def land_post_problems() -> list:
    """The land-post wiring that feeds plan_close from shipkit's env vars (repo fact)."""
    land_post = Path(__file__).resolve().parents[2] / "tasks/pr/land-post"
    try:
        text = land_post.read_text(encoding="utf-8")
    except OSError as exc:
        return [f"cannot read {land_post}: {exc}"]
    wanted = {
        "the helper": "tasks/py/plan_close.py",
        "--main-root": '--main-root "${main_root}"',
        "--plan-id": '--plan-id "${SHIPKIT_PLAN_ID:-${PLAN_ID:-}}"',
        "--pr": '--pr "${SHIPKIT_PR_NUMBER:-}"',
        "--merge-sha": '--merge-sha "${SHIPKIT_MERGE_COMMIT:-}"',
    }
    return [
        f"tasks/pr/land-post does not pass {label} ({needle})"
        for label, needle in wanted.items()
        if needle not in text
    ]


def main() -> int:
    wiring = land_post_problems()
    if wiring:
        return fail("; ".join(wiring))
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
        digest = hashlib.sha256(PLAN.encode()).hexdigest()
        (plan_dir / ".attestation").write_text(digest + "\n", encoding="utf-8")

        first = run_helper(root, scripts)
        if first.returncode != 0:
            return fail("plan_close failed on the installed scripts", first)
        got = statuses(plan_file)
        want = ["complete", "complete", "complete", "pending"]
        if got != want:
            return fail(f"phase statuses {got} != {want}", first)
        if "carried forward" not in (first.stdout + first.stderr).lower():
            return fail("the carried-forward phase was not reported", first)
        progress = (plan_dir / "progress.md").read_text(encoding="utf-8")
        if progress.count(MERGE_SHA) != 1:
            return fail("the landing line was not appended exactly once", first)
        attestation = plan_dir / ".attestation"
        digest = hashlib.sha256(plan_file.read_bytes()).hexdigest()
        if attestation.read_text(encoding="utf-8").strip() != digest:
            return fail("the first run did not re-attest the closed plan", first)
        snapshot = {p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()}
        mtimes = {
            p.name: p.stat().st_mtime_ns for p in plan_dir.iterdir() if p.is_file()
        }

        # Stale-only repair: after the close every phase is complete, so this run takes
        # changed=False, stale=True and must repair the attestation without touching the plan.
        attestation.write_text("0" * 64 + "\n", encoding="utf-8")
        os.utime(attestation, ns=(1, 1))
        stale = run_helper(root, scripts)
        if stale.returncode != 0:
            return fail("plan_close failed repairing a stale attestation", stale)
        if attestation.read_text(encoding="utf-8").strip() != digest:
            return fail("the stale-only attestation was not repaired", stale)
        after_stale = {
            p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()
        }
        if snapshot["task_plan.md"] != after_stale["task_plan.md"]:
            return fail("stale repair rewrote the already-closed plan", stale)
        if snapshot["progress.md"] != after_stale["progress.md"]:
            return fail("stale repair rewrote progress.md", stale)
        for name in ("task_plan.md", "progress.md"):
            if (plan_dir / name).stat().st_mtime_ns != mtimes[name]:
                return fail(f"stale repair rewrote {name} with identical bytes", stale)

        third = run_helper(root, scripts)
        if third.returncode != 0:
            return fail("plan_close is not idempotent", third)
        if after_stale != {
            p.name: p.read_bytes() for p in plan_dir.iterdir() if p.is_file()
        }:
            return fail("a further run changed the closed plan", third)
        for name, mtime in mtimes.items():
            if name != ".attestation" and (plan_dir / name).stat().st_mtime_ns != mtime:
                return fail(f"a further run rewrote {name} with identical bytes", third)

        # A phase with unchecked checklist items stays open and is reported, never closed.
        open_root = root / "open-items"
        open_dir = open_root / ".planning" / PLAN_ID
        open_dir.mkdir(parents=True)
        (open_dir / "task_plan.md").write_text(UNCHECKED, encoding="utf-8")
        (open_dir / "progress.md").write_text("# Progress\n", encoding="utf-8")
        left = run_helper(open_root, scripts)
        if left.returncode != 0:
            return fail("plan_close failed on a phase with unchecked items", left)
        got = statuses(open_dir / "task_plan.md")
        want = ["complete", "in_progress"]
        if got != want:
            return fail(f"unchecked phase statuses {got} != {want}", left)
        if (
            "unchecked items (left open): phase 2"
            not in (left.stdout + left.stderr).lower()
        ):
            return fail("the unchecked phase was not reported", left)
    say(f"pwf-plan-close: plan_close honors the installed writer at {scripts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
