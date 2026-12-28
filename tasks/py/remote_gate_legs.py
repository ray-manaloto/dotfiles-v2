"""Remote gate legs: run hk (all but private-paths) and repo doctor for an exact HEAD in the Linux guest.

tasks/py/local_gate_receipt.py `remote` calls run_remote_legs() and writes the receipt itself only when every
leg passed for the same HEAD. Nothing here writes a receipt. The guest half is libexec/gate/remote-legs-guest.sh.
Fail closed: an unreachable guest, a prep failure, a missing or unparsable result is a failed gate with a reason.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from xml.etree import ElementTree

GUEST_ENV = "DOTFILES_GATE_REMOTE_GUEST"
GUEST_SCRIPT = (
    Path(__file__).resolve().parents[2] / "libexec" / "gate" / "remote-legs-guest.sh"
)
# hk steps that judge the machine they run on (its home paths, live hook trust, installed plugins and
# catalog warmer, the shared .git/config and git-ignored plan or harness files of this worktree). They stay on
# the shipping machine; every other step runs in the guest. The hk plan evidence must exclude exactly this set.
MAC_ONLY_STEPS = (
    "codex-catalog-warmer",
    "codex-hooks-live",
    "no-core-worktree",
    "plugin-load-health",
    "private-paths",
    "project-harness-overrides",
    "pwf-worktree-plan",
)
PROBE_TIMEOUT = 5
REQUIRED_DOCTOR_PASS = "dev-root-literals"
SSH_OPTS = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=3",
)
SCRATCH_RE = re.compile(r"^\.cache/gate-remote\.[a-zA-Z0-9]{8}$")
EXCLUDING_REASONS = {
    "cli_exclude",
    "env_exclude",
    "config_exclude",
    "profile_exclude",
    "missing_required_env",
}
DOCTOR_SUMMARY = re.compile(r"(\d+) passed, (\d+) failed")

Run = Callable[..., subprocess.CompletedProcess]


class RemoteLegsError(Exception):
    """A leg could not run or its result is unusable; the message is the gate failure reason."""


def guest_from_env(env: dict[str, str] | None = None) -> str:
    guest = (os.environ if env is None else env).get(GUEST_ENV, "").strip()
    if not guest:
        raise RemoteLegsError(
            f"{GUEST_ENV} is not set (exported by tasks/pr/ship-gates); cannot reach the remote Linux guest"
        )
    if guest.startswith("-") or any(c.isspace() for c in guest):
        raise RemoteLegsError(f"{GUEST_ENV} must be a plain ssh target, got {guest!r}")
    return guest


def parse_result(text: str) -> dict[str, str]:
    """`key=value` lines written by the guest script's note()."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key:
            result[key] = value
    return result


def excluded_steps(plan: object) -> list[str]:
    """Steps the hk plan drops by exclusion (the same reasons local_gate_receipt.validate_hk_plan refuses)."""
    if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list):
        raise RemoteLegsError("guest hk plan is not a plan document")
    excluded = []
    for step in plan["steps"]:
        reasons = step.get("reasons", []) if isinstance(step, dict) else None
        if (
            not isinstance(reasons, list)
            or not isinstance(step.get("name"), str)
            or not all(isinstance(reason, dict) for reason in reasons)
        ):
            raise RemoteLegsError("guest hk plan has a malformed step record")
        if step.get("status") == "skipped" and any(
            reason.get("kind") in EXCLUDING_REASONS for reason in reasons
        ):
            excluded.append(step["name"])
    return sorted(excluded)


def pytest_case_error(junit: Path) -> str:
    """Empty when hk's junit holds exactly one passing `pytest` step."""
    cases = ElementTree.parse(junit).findall(
        ".//testcase[@classname='hk.check'][@name='pytest']"
    )
    if len(cases) != 1 or any(
        cases[0].find(tag) is not None for tag in ("skipped", "error", "failure")
    ):
        return "hk did not record a passing pytest step"
    return ""


def doctor_summary_error(doctor_rc: str, log: str) -> str:
    summaries = DOCTOR_SUMMARY.findall(log)
    if doctor_rc != "0":
        return f"repo doctor exited {doctor_rc}"
    if not summaries or any(
        failed != "0" or passed == "0" for passed, failed in summaries
    ):
        return "repo doctor summary is missing or reports failures"
    return ""


def evaluate(results: Path, head: str, focus: str = "") -> list[str]:
    """Every reason the downloaded results do not qualify `head`; empty means all remote legs passed."""
    try:
        result = parse_result((results / "result.txt").read_text())
    except OSError as exc:
        return [f"missing remote result.txt ({exc.strerror})"]
    if result.get("head") != head:
        return [f"remote ran {result.get('head')!r}, not {head}"]
    if result.get("prep_rc") != "0":
        return [f"remote prep failed (rc {result.get('prep_rc')}); see prep.log"]
    reasons: list[str] = []
    if "plan_rc" in result:
        reasons.append(f"remote hk plan command exited {result['plan_rc']}")
    try:
        plan = json.loads((results / "plan.json").read_text())
        excluded = excluded_steps(plan)
        if excluded != sorted(MAC_ONLY_STEPS):
            reasons.append(
                f"remote hk plan excludes {excluded}, expected exactly {sorted(MAC_ONLY_STEPS)}"
            )
    except (OSError, ValueError, RemoteLegsError) as exc:
        reasons.append(f"remote hk plan unusable ({exc})")
    try:
        exclude = json.loads((results / "exclude.json").read_text())
        skip_hooks = json.loads((results / "skip_hooks.json").read_text())
        if exclude != [] or not isinstance(skip_hooks, list) or "check" in skip_hooks:
            reasons.append("remote hk config filters files or skips the check hook")
    except (OSError, ValueError):
        reasons.append("remote hk config settings missing")
    if result.get("hk_rc") != "0":
        reasons.append(f"remote hk check exited {result.get('hk_rc')}; see hk.log")
    else:
        try:
            error = pytest_case_error(results / "hk.xml")
        except (OSError, ElementTree.ParseError):
            error = "remote hk junit missing or unparsable"
        if error:
            reasons.append(error)
        focused = focus and result.get("pytest_focused") == focus.strip()
        if result.get("pytest_receipt") != head and not focused:
            kind = "focused" if focus else "full"
            reasons.append(f"remote {kind} pytest did not qualify this commit")
    try:
        log = (results / "doctor.log").read_text(errors="replace")
    except OSError:
        log = ""
    error = doctor_summary_error(result.get("doctor_rc", "?"), log)
    if error:
        reasons.append(error)
    # A doctor check that exits 0 without comparing anything (dev-root-literals with no origin/main) would
    # otherwise be credited: require the baseline and that the check really ran and passed.
    if result.get("baseline") != "1":
        reasons.append("remote scratch has no origin/main merge base for doctor")
    if f"PASS {REQUIRED_DOCTOR_PASS}:" not in log:
        reasons.append(f"remote doctor did not pass {REQUIRED_DOCTOR_PASS}")
    if result.get("clean") != "1":
        reasons.append("remote checkout changed during the legs (see dirty.txt)")
    return reasons


def timings(results: Path) -> str:
    result = parse_result((results / "result.txt").read_text())
    return ", ".join(
        f"{leg} {result.get(leg + '_secs', '?')}s" for leg in ("prep", "hk", "doctor")
    )


def ssh(
    guest: str, args: list[str], run: Run, stdin: str | None = None, timeout: int = 600
) -> subprocess.CompletedProcess:
    """One ssh call to the guest; a failure to launch or a timeout is a RemoteLegsError."""
    try:
        return run(
            ["ssh", *SSH_OPTS, guest, *args],
            input=stdin,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemoteLegsError(f"ssh to {guest} failed: {exc}") from exc


def scp(args: list[str], run: Run, what: str, timeout: int) -> None:
    """One scp call; a failure, a launch error or a timeout is a RemoteLegsError."""
    try:
        proc = run(
            ["scp", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemoteLegsError(f"{what} failed: {exc}") from exc
    if proc.returncode != 0:
        raise RemoteLegsError(f"{what} failed: {proc.stderr.strip()[-300:]}")


def probe_guest(guest: str, run: Run = subprocess.run) -> None:
    """One bounded reachability probe, so an unreachable guest fails fast with a precise reason."""
    try:
        proc = run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={PROBE_TIMEOUT}",
                guest,
                "true",
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT + 3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemoteLegsError(
            f"guest {guest} not reachable within {PROBE_TIMEOUT}s: {exc}"
        ) from exc
    if proc.returncode != 0:
        raise RemoteLegsError(
            f"guest {guest} not reachable within {PROBE_TIMEOUT}s (rc {proc.returncode}): "
            f"{proc.stderr.strip()[-200:]}"
        )


def guest_step(
    guest: str, sub: str, args: list[str], run: Run, timeout: int
) -> subprocess.CompletedProcess:
    script = GUEST_SCRIPT.read_text()
    proc = ssh(
        guest, ["bash", "-se", "--", sub, *args], run, stdin=script, timeout=timeout
    )
    if proc.returncode != 0:
        raise RemoteLegsError(
            f"guest {sub} failed (rc {proc.returncode}): {proc.stderr.strip()[-400:]}"
        )
    return proc


def run_remote_legs(
    repo_root: Path,
    head: str,
    guest: str,
    workdir: Path,
    run: Run = subprocess.run,
    out=print,
    focus: str = "",
) -> tuple[list[str], str]:
    """Transfer exactly `head`, run the legs in a per-run guest scratch, download the results.

    Returns (failure reasons, scratch path or ""). The scratch is removed on success and kept on failure;
    `workdir` receives the downloaded results either way."""
    proc = ssh(
        guest,
        [
            'test "$(uname -s)" = Linux && test -f /.dockerenv && mkdir -p .cache && '
            "mktemp -d .cache/gate-remote.XXXXXXXX"
        ],
        run,
        timeout=60,
    )
    scratch = proc.stdout.strip()
    if proc.returncode != 0 or not SCRATCH_RE.match(scratch):
        raise RemoteLegsError(
            f"cannot start a scratch directory in the guest {guest} (rc {proc.returncode}): "
            f"{proc.stderr.strip()[-300:] or 'not the Linux container'}"
        )
    out(f"remote legs: guest={guest} scratch={scratch}")
    try:
        return legs_in_scratch(
            repo_root, head, guest, scratch, workdir, run, out, focus
        )
    except RemoteLegsError as exc:
        raise RemoteLegsError(f"{exc} (guest scratch kept: {guest}:{scratch})") from exc


def legs_in_scratch(
    repo_root: Path,
    head: str,
    guest: str,
    scratch: str,
    workdir: Path,
    run: Run,
    out,
    focus: str = "",
) -> tuple[list[str], str]:
    basis = "none"
    main = run(
        [
            "git",
            "rev-parse",
            "--verify",
            "--quiet",
            "refs/remotes/origin/main^{commit}",
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=False,
    )
    if main.returncode == 0:
        common = run(
            ["git", "merge-base", main.stdout.strip(), head],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=False,
        )
        if common.returncode == 0:
            basis = common.stdout.strip()
    transfer = guest_step(guest, "prepare", [scratch, head, basis], run, 300).stdout
    transfer = transfer.strip().splitlines()[-1] if transfer.strip() else ""
    if transfer not in ("cached", "range", "full"):
        raise RemoteLegsError(f"guest prepare reported {transfer!r}")
    out(f"remote legs: transfer={transfer} basis={basis}")
    if transfer != "cached":
        bundle = workdir / "head.bundle"
        revisions = [f"{basis}..HEAD"] if transfer == "range" else ["HEAD"]
        made = run(
            ["git", "bundle", "create", str(bundle), *revisions],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if made.returncode != 0:
            raise RemoteLegsError(f"git bundle failed: {made.stderr.strip()[-300:]}")
        heads = run(
            ["git", "bundle", "list-heads", str(bundle), "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if heads.returncode != 0:
            raise RemoteLegsError(
                f"git bundle list-heads failed: {heads.stderr.strip()[-300:]}"
            )
        if heads.stdout.strip() != f"{head} HEAD":
            raise RemoteLegsError("bundle does not carry the exact HEAD (HEAD moved)")
        try:
            scp(
                [*SSH_OPTS, str(bundle), f"{guest}:{scratch}/head.bundle"],
                run,
                "bundle transfer",
                600,
            )
        finally:
            bundle.unlink(missing_ok=True)
    ran = ssh(
        guest,
        [
            "bash",
            "-se",
            "--",
            "run",
            scratch,
            head,
            ",".join(MAC_ONLY_STEPS),
            basis,
            focus.split()[1] if focus else "none",
        ],
        run,
        stdin=GUEST_SCRIPT.read_text(),
        timeout=3000,
    )
    results = workdir / "results"
    scp(
        ["-r", *SSH_OPTS, f"{guest}:{scratch}/results", str(results)],
        run,
        f"results download (guest run rc {ran.returncode})",
        300,
    )
    reasons = evaluate(results, head, focus)
    if ran.returncode != 0:
        reasons.append(
            f"guest run script exited {ran.returncode}: {ran.stderr.strip()[-300:]}"
        )
    if not reasons:
        out(f"remote legs passed ({timings(results)})")
        try:
            guest_step(guest, "clean", [scratch], run, 120)
        except RemoteLegsError as exc:
            # Every leg passed for this HEAD; a stale scratch must not fail the gate.
            out(f"remote legs: warning, scratch {guest}:{scratch} not removed: {exc}")
        return [], ""
    return reasons, scratch


def make_workdir(parent: Path, head: str) -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"{head[:12]}.", dir=parent))
