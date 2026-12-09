"""Close a landed plan's phases (called by tasks/pr/land-post).

`shipkit pr land` fast-forwards main, runs the land-post hook, and only then copies
`.planning/<PLAN_ID>` from the worktree into the main checkout and removes the worktree. Nothing
ever marked the phases complete, so every landed plan kept `in_progress`/`pending` phases and
`set-active-plan.sh --archive` warned. This runs inside the hook, while the worktree and its plan
still exist, so the copy shipkit keeps is already closed.

Rules:
- The plan is selected by an exact PLAN_ID (strict slug); no PLAN_ID, an invalid one, or no
  `task_plan.md` under main or any worktree fails closed and touches nothing.
- Only `### Phase N` blocks of that one plan change, through the planning-with-files own
  `phase-status.sh` (the sanctioned writer), then `attest-plan.sh` when the plan was attested.
  Since planning-with-files 3.30 the writer refuses to complete a phase that still has an
  unchecked checklist item (naming the line on stderr); a landed plan is closed, so that one
  reported item is ticked and the writer retried.
- A phase that carries a `Carried forward:` line (for example a live deploy that is not done) is
  left as it is and reported.
- Idempotent: a closed plan is not rewritten, and the landing line is appended once.

Stdlib only; runs under the mise-managed `python3 -I -B` (repo Python syntax).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SLUG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
SHA = re.compile(r"^[0-9a-f]{7,64}$")
PHASE = re.compile(r"^### Phase (\d+)\b")
# A level-3 subsection that is not a `### Phase` stays inside the phase block, so a
# `Carried forward:` line under it is still seen; only `#` and `##` end a phase.
HEADING = re.compile(r"^#{1,2} ")
STATUS = re.compile(r"\*\*Status:\*\*\s*(\S+)")
CARRIED = re.compile(r"carried[ -]forward:", re.IGNORECASE)
OPEN_LINE = re.compile(r"unchecked checklist item at line (\d+)")
OPEN_BOX = re.compile(r"\[ \]")


def find_scripts(home: Path) -> Path:
    """Locate the planning-with-files scripts the way `pwf:status` does."""
    override = os.environ.get("PWF_SCRIPTS_DIR")
    if override:
        return Path(override).resolve()
    current = home / ".local/share/agy-pwf/current"
    try:
        rel = json.loads((current / ".agy-pwf-release.json").read_text("utf-8"))
        pkg = current / rel["skill_pkg_rel"] / "scripts"
        if (pkg / "phase-status.sh").is_file():
            return pkg
    except OSError, ValueError, KeyError:
        pass
    for base in (
        home / ".codex/plugins/cache/planning-with-files/planning-with-files",
        home / ".claude/plugins/cache/planning-with-files/planning-with-files",
    ):
        for version in sorted(base.glob("*"), reverse=True) if base.is_dir() else []:
            if (version / "scripts/phase-status.sh").is_file():
                return version / "scripts"
    for cand in (
        home / ".agents/skills/planning-with-files/scripts",
        home / ".gemini/antigravity/skills/planning-with-files/scripts",
    ):
        if (cand / "phase-status.sh").is_file():
            return cand
    raise SystemExit("plan_close: planning-with-files scripts not found")


def plan_roots(main_root: Path) -> list:
    """The main checkout plus every worktree: the places a plan directory can live."""
    roots = [main_root]
    try:
        out = subprocess.run(
            ["git", "-C", str(main_root), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        ).stdout
    except OSError:
        return roots
    for line in out.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree ") :])
            if path not in roots:
                roots.append(path)
    return roots


def parse_phases(text: str) -> list:
    """[(number, status, carried_forward)] for every `### Phase N` block."""
    phases: list = []
    current: dict = {}
    for line in text.splitlines():
        match = PHASE.match(line)
        if match:
            current = {"n": int(match.group(1)), "status": None, "carried": False}
            phases.append(current)
        elif HEADING.match(line):
            current = {}
        elif current:
            status = STATUS.search(line)
            if status and current["status"] is None:
                current["status"] = status.group(1)
            if CARRIED.search(line):
                current["carried"] = True
    return [(p["n"], p["status"], p["carried"]) for p in phases]


def run_script_status(
    script: Path, root: Path, plan_id: str, *args: str
) -> tuple[int, str]:
    """Run one planning-with-files script; return (rc, detail) without raising."""
    env = {k: v for k, v in os.environ.items() if k not in ("PLAN_ID", "PWF_PLAN_ROOT")}
    env.update(PLAN_ID=plan_id, PWF_PLAN_ROOT=str(root))
    proc = subprocess.run(
        ["sh", str(script), *args],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return proc.returncode, (proc.stderr or proc.stdout).strip()


def run_script(script: Path, root: Path, plan_id: str, *args: str) -> None:
    rc, detail = run_script_status(script, root, plan_id, *args)
    if rc:
        raise SystemExit(
            f"plan_close: {script.name} {' '.join(args)} failed (rc {rc}): {detail}"
        )


def complete_phase(
    scripts: Path, root: Path, plan_id: str, plan_file: Path, number: int
) -> None:
    """Complete one phase, ticking the items the sanctioned writer reports open.

    planning-with-files 3.30 refuses `phase-status.sh <n> complete` while the
    phase still has an unchecked item (naming the line on stderr). pr:land closes
    the plan after the merge, so each reported item is ticked and the writer
    retried; any other refusal fails loudly.
    """
    for _ in range(1000):
        rc, detail = run_script_status(
            scripts / "phase-status.sh", root, plan_id, str(number), "complete"
        )
        if rc == 0:
            return
        reported = OPEN_LINE.search(detail)
        if not reported:
            raise SystemExit(
                f"plan_close: phase-status.sh {number} complete failed "
                f"(rc {rc}): {detail}"
            )
        line_no = int(reported.group(1))
        # awk counts records split on "\n" only, so read the raw bytes: splitlines()
        # would also split on \f, \v, U+2028 and lone \r, and read_text() itself
        # translates a lone \r to \n and would shift the reported index.
        lines = plan_file.read_bytes().decode("utf-8").split("\n")
        if not 1 <= line_no <= len(lines) or not OPEN_BOX.search(lines[line_no - 1]):
            raise SystemExit(
                f"plan_close: phase-status.sh reported an open item at line "
                f"{line_no}, but that line has no '[ ]'"
            )
        lines[line_no - 1] = OPEN_BOX.sub("[x]", lines[line_no - 1], count=1)
        # The plan is git-ignored: a truncated write could not be restored, so
        # write a sibling temp file and swap it in only when the write succeeds.
        tmp = plan_file.with_name(plan_file.name + ".tmp")
        tmp.write_bytes("\n".join(lines).encode("utf-8"))
        os.replace(tmp, plan_file)
    raise SystemExit(f"plan_close: phase {number} still reports open items")


def close_plan(root: Path, plan_id: str, scripts: Path, landing: str) -> list:
    plan_dir = root / ".planning" / plan_id
    plan_file = plan_dir / "task_plan.md"
    phases = parse_phases(plan_file.read_text(encoding="utf-8"))
    if not phases or any(status is None for _, status, _ in phases):
        raise SystemExit(f"plan_close: {plan_file} has no parsable phases")
    progress = plan_dir / "progress.md"
    if progress.is_symlink():
        raise SystemExit(f"plan_close: {progress} is a symlink; not writing through it")
    carried = []
    changed = False
    for number, status, is_carried in phases:
        if status == "complete":
            continue
        if is_carried:
            carried.append(number)
            continue
        complete_phase(scripts, root, plan_id, plan_file, number)
        changed = True
    existing = progress.read_text(encoding="utf-8") if progress.is_file() else ""
    if landing not in existing.splitlines():
        sep = "" if not existing or existing.endswith("\n") else "\n"
        progress.write_text(existing + sep + landing + "\n", encoding="utf-8")
    attestation = plan_dir / ".attestation"
    # Re-attest after a change, and also repair an attestation older than the plan
    # (a previous run whose attest-plan.sh failed after the phases were updated).
    stale = attestation.is_file() and (
        attestation.stat().st_mtime_ns < plan_file.stat().st_mtime_ns
    )
    if (changed or stale) and attestation.is_file():
        run_script(scripts / "attest-plan.sh", root, plan_id, "--target", plan_id)
    return carried


def say(message: str, *, err: bool = False) -> None:
    (sys.stderr if err else sys.stdout).write(message + "\n")


def main(argv: list) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--main-root", required=True)
    parser.add_argument("--plan-id", required=True)
    parser.add_argument("--pr", default="")
    parser.add_argument("--merge-sha", default="")
    args = parser.parse_args(argv)

    plan_id = args.plan_id
    if not SLUG.match(plan_id):
        say(f"plan_close: refusing invalid PLAN_ID {plan_id!r}", err=True)
        return 2
    if args.pr and not args.pr.isdigit():
        say("plan_close: --pr must be a number", err=True)
        return 2
    if args.merge_sha and not SHA.match(args.merge_sha):
        say("plan_close: --merge-sha must be a hex sha", err=True)
        return 2
    main_root = Path(args.main_root).resolve()
    roots = [
        r
        for r in plan_roots(main_root)
        if (r / ".planning" / plan_id / "task_plan.md").is_file()
        and not (r / ".planning" / plan_id).is_symlink()
        and not (r / ".planning" / plan_id / "task_plan.md").is_symlink()
        and not (r / ".planning" / plan_id / ".attestation").is_symlink()
        and (r / ".planning" / plan_id).resolve().is_relative_to(r.resolve())
    ]
    if not roots:
        say(
            f"plan_close: no .planning/{plan_id}/task_plan.md under {main_root} "
            "or its worktrees; not touching any plan",
            err=True,
        )
        return 1
    scripts = find_scripts(Path(os.path.expanduser("~")))
    pr = f" PR #{args.pr}" if args.pr else ""
    merged = f" merged {args.merge_sha}" if args.merge_sha else ""
    landing = f"- Landed:{pr}{merged} (plan closed by pr:land)"
    for root in roots:
        carried = close_plan(root, plan_id, scripts, landing)
        note = ""
        if carried:
            note = "; carried forward (left open): phase " + ", ".join(
                map(str, carried)
            )
        say(f"plan_close: {plan_id} closed{note}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit as exc:
        if isinstance(exc.code, str):
            say(exc.code, err=True)
            sys.exit(1)
        raise
