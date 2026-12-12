#!/usr/bin/env python3
"""Ephemeral SubQ Savant review wrapper: probe, spawn one headless pass, classify.

Replaces the D136 standing Herdr tab. Each pass spawns a fresh
`opencode --standalone run --archived --agent savant` (model pinned in the
agent file), captures JSONL, appends one structured entry to the scratch
`reviews/savant-verdicts.md`, and exits with a classification code. All
non-delivered outcomes are fail-open skips (never retried): the caller logs
the skip and proceeds. Savant output is advisory only and never feeds
Stage 1/2 machine receipts.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

MODEL_ID = "opencode/subq-savant-1.4-free"
MODEL_VARIANT = "opencode/subq-savant-1.4-free#max"
AGENT = "savant"
PROBE_TIMEOUT_SECONDS = 30.0
PASS_TIMEOUT_SECONDS = 900.0

EXIT_DELIVERED = 0
EXIT_RETIRED = 3
EXIT_RATE_LIMITED = 4
EXIT_TIMEOUT = 5
EXIT_ERROR = 6

_RATE_RE = re.compile(r"429|free usage limit|\brate\b", re.IGNORECASE)
_VERDICT_LINE_RE = re.compile(r"^verdict:\s*(approve|reject|unable)\b", re.IGNORECASE)


def _egm_skill_present(home: Path | None = None) -> bool:
    base = home if home is not None else Path.home()
    return (base / ".agents/skills/egm-adversarial-review/SKILL.md").is_file()


def parse_models_output(stdout: str) -> list[str]:
    """Return non-empty trimmed model IDs printed by `opencode models`."""
    return [line.strip() for line in stdout.splitlines() if line.strip()]


def probe_model(
    *, timeout: float = PROBE_TIMEOUT_SECONDS, home: Path | None = None
) -> tuple[int, dict[str, Any]]:
    """Probe `opencode models` for the bare model ID.

    Exit 0 when listed, 3 when `opencode models` succeeded but the ID is
    absent (retirement evidence), 6 on any temporary failure (missing
    binary, nonzero exit, timeout) which is NOT retirement evidence.
    """
    base: dict[str, Any] = {
        "model_id": MODEL_ID,
        "model": MODEL_VARIANT,
        "agent": AGENT,
        "egm_skill_present": _egm_skill_present(home),
    }
    binary = shutil.which("opencode")
    if binary is None:
        return EXIT_ERROR, {
            **base,
            "available": False,
            "status": "temp-failure",
            "reason": "opencode binary not found on PATH",
        }
    try:
        proc = subprocess.run(
            [binary, "models"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return EXIT_ERROR, {
            **base,
            "available": False,
            "status": "temp-failure",
            "reason": f"opencode models failed ({exc})",
        }
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"opencode models exited {proc.returncode}"
        return EXIT_ERROR, {
            **base,
            "available": False,
            "status": "temp-failure",
            "reason": f"probe failed ({detail})",
        }
    if MODEL_ID not in parse_models_output(proc.stdout):
        return EXIT_RETIRED, {
            **base,
            "available": False,
            "status": "retired",
            "reason": f"{MODEL_ID} not listed in opencode models (retired or unavailable)",
        }
    return EXIT_DELIVERED, {
        **base,
        "available": True,
        "status": "listed",
        "reason": "listed in opencode models",
    }


def extract_jsonl_text(stdout: str) -> str:
    """Extract assistant `text` parts from OpenCode `--format json` JSONL.

    Only top-level `text` events contribute: tool-result payloads also carry
    nested `text` values, and collecting those would glue tool output in
    front of the verdict envelope or mistake tool text for a delivered
    verdict. No fallback: shape drift yields no text and a fail-open
    skip-error, never a false delivery. Parts are newline-guarded so a
    part not ending in a newline cannot glue the next part's `verdict:`
    off its line start.
    """
    parts: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "text":
            part = event.get("part")
            if (
                isinstance(part, dict)
                and isinstance(part.get("text"), str)
                and part["text"]
            ):
                parts.append(part["text"])
    joined = ""
    for part in parts:
        if joined and not joined.endswith("\n"):
            joined += "\n"
        joined += part
    return joined


def parse_verdict(text: str) -> str | None:
    """Return the opening envelope's verdict (`approve`/`reject`/`unable`) or None.

    The envelope must open the response: only its first non-empty line is
    considered, so a verdict-like line later in the review body or pasted
    tool output is never mistaken for the envelope (issue #767 item 3).
    """
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _VERDICT_LINE_RE.match(stripped)
        return match.group(1).lower() if match else None
    return None


def classify_result(
    *, timed_out: bool, returncode: int | None, stderr: str, text: str
) -> tuple[str, int, str | None]:
    """Classify one spawn outcome into (status, wrapper exit code, verdict).

    The rate-limit check reads stderr only, and only on a non-zero exit:
    stdout carries the review text, tool output and JSONL metadata, all of
    which can legitimately mention "429" or "rate" (Stage 1 F1 on
    b927b366). A delivered verdict is never discarded over review content.
    """
    verdict = parse_verdict(text)
    if timed_out:
        return "skip-timeout", EXIT_TIMEOUT, verdict
    if returncode != 0 and _RATE_RE.search(stderr):
        return "skip-429", EXIT_RATE_LIMITED, verdict
    if returncode != 0:
        return "skip-error", EXIT_ERROR, verdict
    if verdict == "unable":
        return "skip-unable", EXIT_ERROR, verdict
    if verdict is None:
        return "skip-error", EXIT_ERROR, verdict
    return "delivered", EXIT_DELIVERED, verdict


def build_pass1_prompt(*, plan: str, slug: str) -> str:
    """Pass 1 envelope prompt: pass tag + repo-relative plan path only."""
    del slug  # slug labels wrapper artifacts, never enters the free-tier prompt
    return (
        "PASS1-EGM\n"
        f"plan: {plan}\n"
        "Run the read-only EGM adversarial review on this plan."
    )


def build_pass2_prompt(*, patch: str, base: str, head: str, slug: str) -> str:
    """Pass 2 envelope prompt: pass tag + saved patch path + full BASE/HEAD SHAs."""
    del slug  # slug labels wrapper artifacts, never enters the free-tier prompt
    return (
        "PASS2-REVIEW\n"
        f"patch: {patch}\n"
        f"base: {base}\n"
        f"head: {head}\n"
        "Read-only review of the exact saved patch against "
        "~/.agents/review-standards.md. Never recompute a diff."
    )


def resolve_plan_id(worktree: Path, explicit: str | None, *rel_paths: str) -> str:
    """Resolve PLAN_ID: explicit arg, then `.planning/<id>/...` path, env, sole plan dir."""
    if explicit:
        return explicit
    for rel in rel_paths:
        parts = PurePosixPath(rel).parts
        if ".planning" in parts:
            idx = parts.index(".planning")
            # A plan ID needs a component after it that is a real
            # directory: `.planning/plan.md` is a file, not a plan (issue
            # #767 item 2).
            if idx + 2 < len(parts) and parts[idx + 1]:
                candidate = parts[idx + 1]
                if (worktree / ".planning" / candidate).is_dir():
                    return candidate
    from_env = os.environ.get("PLAN_ID", "").strip()
    if from_env:
        return from_env
    planning = worktree / ".planning"
    if planning.is_dir():
        dirs = sorted(p.name for p in planning.iterdir() if p.is_dir())
        if len(dirs) == 1:
            return dirs[0]
    raise ValueError(
        "cannot resolve PLAN_ID (pass --plan-id, a .planning/<id>/ path, or set PLAN_ID)"
    )


def _spawn_with_timeout(
    argv: list[str], *, cwd: Path, timeout: float
) -> tuple[bool, int | None, str, str]:
    """Run one spawn bounded by `timeout`; return (timed_out, rc, stdout, stderr).

    The child starts its own session and a timeout SIGKILLs the whole
    process group: killing only the direct child leaves grandchildren
    holding the output pipes, and the follow-up communicate() would block
    past the budget (Stage 1 F4 on b927b366). If a process outside the
    killed group still holds the pipes after a grace communicate, the
    pipes are abandoned instead of overrunning the caller's budget.
    """
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return False, proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdout, proc.stderr):
                with contextlib.suppress(OSError):
                    if stream is not None:
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            return True, None, "", ""
        return True, None, stdout or "", stderr or ""


def _append_verdict_entry(
    reviews_dir: Path,
    *,
    pass_name: str,
    slug: str,
    head: str | None,
    status: str,
    verdict: str | None,
    exit_code: int,
    text: str,
    reason: str,
) -> None:
    reviews_dir.mkdir(parents=True, exist_ok=True)
    head8 = head[:8] if head else "-"
    verdict_part = f" verdict={verdict}" if verdict else ""
    header = (
        f"## {pass_name} {slug} {head8} — {status}{verdict_part} (exit {exit_code})"
    )
    body = text.strip() or reason.strip()
    entry = f"{header}\n"
    if body:
        entry += f"{body}\n"
    path = reviews_dir / "savant-verdicts.md"
    # Binary mode: text-mode seeks are cookie-based, and a byte seek to
    # size-1 can land mid-multibyte-character (Stage 1 F10 on 06859f0b).
    with path.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size > 0:
                fh.seek(size - 1)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
            fh.seek(0, os.SEEK_END)
            fh.write(entry.encode("utf-8"))
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _emit(payload: dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(payload) + "\n")
    return int(payload["exit_code"])


def _run_pass(
    *,
    pass_name: str,
    prompt: str,
    slug: str,
    worktree: Path,
    plan_id: str | None,
    rel_paths: tuple[str, ...],
    head: str | None,
    timeout: float,
) -> int:
    try:
        resolved_plan_id = resolve_plan_id(worktree, plan_id, *rel_paths)
    except ValueError as exc:
        return _emit(
            {
                "pass": pass_name,
                "slug": slug,
                "status": "skip-error",
                "verdict": None,
                "exit_code": EXIT_ERROR,
                "model_id": MODEL_ID,
                "model": MODEL_VARIANT,
                "reason": str(exc),
            }
        )
    reviews_dir = worktree / ".planning" / resolved_plan_id / "reviews"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    prefix = reviews_dir / pass_name

    probe_rc, probe_info = probe_model()
    if probe_rc != 0:
        status = "skip-retired" if probe_rc == EXIT_RETIRED else "skip-error"
        reason = str(probe_info.get("reason", "probe failed"))
        prefix.with_suffix(".jsonl").write_text("", encoding="utf-8")
        prefix.with_suffix(".err").write_text(reason + "\n", encoding="utf-8")
        prefix.with_suffix(".exit").write_text(f"{probe_rc}\n", encoding="utf-8")
        _append_verdict_entry(
            reviews_dir,
            pass_name=pass_name,
            slug=slug,
            head=head,
            status=status,
            verdict=None,
            exit_code=probe_rc,
            text="",
            reason=reason,
        )
        return _emit(
            {
                "pass": pass_name,
                "slug": slug,
                "status": status,
                "verdict": None,
                "exit_code": probe_rc,
                "model_id": MODEL_ID,
                "model": MODEL_VARIANT,
                "plan_id": resolved_plan_id,
                "reason": reason,
            }
        )

    binary = shutil.which("opencode") or "opencode"
    argv = [
        binary,
        "--standalone",
        "run",
        "--archived",
        "--agent",
        AGENT,
        "--format",
        "json",
        prompt,
    ]
    timed_out = False
    returncode: int | None = None
    stdout = ""
    stderr = ""
    try:
        timed_out, returncode, stdout, stderr = _spawn_with_timeout(
            argv, cwd=worktree, timeout=timeout
        )
    except UnicodeDecodeError as exc:
        # A non-decodable byte in the child output is a ValueError, not an
        # OSError: classify it as a fail-open skip instead of crashing
        # (issue #767 item 1).
        stdout = ""
        stderr = f"savant output is not decodable text ({exc})"
        returncode = 127
    except OSError as exc:
        stderr = str(exc)
        returncode = 127

    prefix.with_suffix(".jsonl").write_text(stdout, encoding="utf-8")
    prefix.with_suffix(".err").write_text(stderr, encoding="utf-8")
    prefix.with_suffix(".exit").write_text(
        "timeout\n" if timed_out else f"{returncode}\n", encoding="utf-8"
    )

    text = extract_jsonl_text(stdout)
    status, exit_code, verdict = classify_result(
        timed_out=timed_out,
        returncode=returncode,
        stderr=stderr,
        text=text,
    )
    reason = ""
    if status == "skip-error" and verdict is None and returncode == 0 and not timed_out:
        reason = "no verdict envelope in savant output"
    _append_verdict_entry(
        reviews_dir,
        pass_name=pass_name,
        slug=slug,
        head=head,
        status=status,
        verdict=verdict,
        exit_code=exit_code,
        text=text,
        reason=reason or stderr.strip(),
    )
    return _emit(
        {
            "pass": pass_name,
            "slug": slug,
            "status": status,
            "verdict": verdict,
            "exit_code": exit_code,
            "model_id": MODEL_ID,
            "model": MODEL_VARIANT,
            "plan_id": resolved_plan_id,
            **({"head": head} if head else {}),
            **({"reason": reason} if reason else {}),
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("probe", help="Check whether SubQ Savant 1.4 Free is listed")

    p1 = sub.add_parser("pass1", help="Pass 1: EGM adversarial review of a plan")
    p1.add_argument("--plan", required=True, help="Repo-relative plan path")
    p1.add_argument("--slug", required=True, help="Worktree slug label for artifacts")
    p1.add_argument("--cwd", default=".", help="Worktree directory (spawn cwd)")
    p1.add_argument("--plan-id", default=None, help="Override PLAN_ID resolution")
    p1.add_argument("--timeout-seconds", type=float, default=PASS_TIMEOUT_SECONDS)

    p2 = sub.add_parser("pass2", help="Pass 2: code review of a saved patch")
    p2.add_argument("--patch", required=True, help="Repo-relative saved patch path")
    p2.add_argument("--base", required=True, help="Full base SHA of the saved patch")
    p2.add_argument("--head", required=True, help="Full head SHA of the saved patch")
    p2.add_argument("--slug", required=True, help="Worktree slug label for artifacts")
    p2.add_argument("--cwd", default=".", help="Worktree directory (spawn cwd)")
    p2.add_argument("--plan-id", default=None, help="Override PLAN_ID resolution")
    p2.add_argument("--timeout-seconds", type=float, default=PASS_TIMEOUT_SECONDS)

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.cmd == "probe":
        code, payload = probe_model()
        sys.stdout.write(json.dumps(payload) + "\n")
        return code

    worktree = Path(args.cwd).expanduser().resolve()
    if args.cmd == "pass1":
        return _run_pass(
            pass_name="pass1",
            prompt=build_pass1_prompt(plan=args.plan, slug=args.slug),
            slug=args.slug,
            worktree=worktree,
            plan_id=args.plan_id,
            rel_paths=(args.plan,),
            head=None,
            timeout=args.timeout_seconds,
        )
    return _run_pass(
        pass_name="pass2",
        prompt=build_pass2_prompt(
            patch=args.patch, base=args.base, head=args.head, slug=args.slug
        ),
        slug=args.slug,
        worktree=worktree,
        plan_id=args.plan_id,
        rel_paths=(args.patch,),
        head=args.head,
        timeout=args.timeout_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
