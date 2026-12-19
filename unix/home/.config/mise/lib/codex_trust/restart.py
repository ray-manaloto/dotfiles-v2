"""Restart stale interactive Codex sessions owned by a local Herdr tab."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import UUID

from codex_trust.sessions import record_trust_change
from codex_trust.trust import default_codex_home
from dotfiles_py.generated.codex_trust_schema import RestartStatus, RestartTab
from fleet.core import FleetHost, default_runner, detect_local_host

PROMPT = "Session restarted to reload trusted plugin hooks; re-read your plan's progress.md and continue."
HOOK_ERROR = "Hook failed: plugin contents changed"
FLAGS = {"-m", "--model", "-C", "--cd", "-c", "--config"}


def _run(*args: str, timeout: float = 10) -> str:
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if proc.returncode:
        # Neither terminal contents nor command arguments belong in a report.
        raise RuntimeError(f"{Path(args[0]).name} {args[1]} exited {proc.returncode}")
    return proc.stdout


# Repair errors that only say "trust findings remain": the read-only check reports those.
TRUST_FINDINGS = {
    "ERR_UNTRUSTED_OR_MODIFIED",
    "ERR_UNMIGRATED_STATE",
    "ERR_LEGACY_BASELINE_DRIFT",
}
REPAIR = ["codex:hook-trust", "--repair", "--managed-plugins-only"]


def _managed_repair_failure() -> str:
    """Run the managed repair; name its failure unless that is only trust findings it left for review."""
    proc = subprocess.run(
        ["mise", "run", "-q", *REPAIR, "--json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=900,
        check=False,
    )
    if proc.returncode == 0:
        return ""
    try:
        codes = {str(error["code"]) for error in json.loads(proc.stdout)["errors"]}
    except (ValueError, KeyError, TypeError):
        return f"exit {proc.returncode} with no readable result"
    if codes and codes <= TRUST_FINDINGS:
        return ""
    return ", ".join(sorted(codes)) or f"exit {proc.returncode} with no error code"


def _json(*args: str) -> Any:
    return json.loads(_run(*args))


def _get(address: str) -> dict:
    return _json("hc", "get", address, "--json")


def _layout(address: str) -> tuple[str, str, str] | None:
    for space in _json("herdr-app", "ls")["spaces"]:
        for tab in space["tabs"]:
            terms = tab["terminals"]
            if (
                len(space["tabs"]) > 1
                and len(terms) == 1
                and terms[0]["terminal"] == address
                and not terms[0].get("sub_agents")
            ):
                return space["id"], tab["id"], tab.get("name") or ""
    return None


def _uuid(value: str) -> str | None:
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _rollout(pid: int, home: Path, folder: Path, session: str | None) -> str | None:
    # Several sessions may share a worktree. Only consider this process's open rollout.
    files = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), "-Fn"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=5,
        text=True,
        check=False,
    )
    if files.returncode:
        return None
    ids = set()
    for line in files.stdout.splitlines():
        path = Path(line[1:])
        if not (
            line.startswith("n/")
            and path.name.startswith("rollout-")
            and path.suffix == ".jsonl"
            and path.is_relative_to(home / "sessions")
        ):
            continue
        with path.open() as stream:
            row = json.loads(stream.readline(1024 * 1024))
        meta = row.get("payload", {})
        if row.get("type") == "session_meta" and meta.get("cwd") == str(folder):
            ids.add(_uuid(meta.get("id", "")))
    if session:
        return session if session in ids else None
    return ids.pop() if len(ids) == 1 else None


def _resume(fg: dict, home: Path, folder: Path) -> list[str] | None:
    args = iter(fg["argv"])
    if Path(next(args, "")).name != "codex":
        return None
    flags = []
    session = None
    for arg in args:
        if arg in FLAGS:
            value = next(args, None)
            if value is None:
                return None
            flags.extend([arg, value])
        elif arg == "resume":
            session = _uuid(next(args, ""))
            if not session:
                return None
        elif arg == "--no-daemon":
            continue
        elif arg.startswith("-"):
            return None
        else:
            break  # An original prompt is data, never parse it as configuration.
    session = _rollout(fg["pid"], home, folder, session)
    return (
        ["codex", "resume", session, "--no-daemon", *flags, PROMPT] if session else None
    )


def _tab(row: dict, stale: set[int], home: Path, dry: bool, wait: float) -> RestartTab:
    address = row["address"]
    name = row.get("name") or address

    def result(
        status: RestartStatus, reason: str, replacement: str | None = None
    ) -> RestartTab:
        return RestartTab(
            address=address,
            name=name,
            status=status,
            reason=reason,
            replacement=replacement,
        )

    try:
        if row.get("agent") != "codex" or not re.fullmatch(r"t[0-9a-z]+", address):
            return result(RestartStatus.SKIPPED, "not a local Codex tab")
        info = _get(address)
        fg = info.get("foreground") or {}
        if (
            fg.get("pid") not in stale
            or (info.get("status") or {}).get("app") != "codex"
        ):
            return result(RestartStatus.SKIPPED, "not a stale Codex foreground process")
        layout = _layout(address)
        if not layout or address == os.environ.get("HC_TERMINAL_ID"):
            return result(
                RestartStatus.PENDING,
                "self, shared tab, last tab in space, or missing layout",
            )
        space, tab, name = layout
        folder = Path(info["cwd"])
        args = _resume(fg, home, Path(fg.get("cwd") or folder))
        if not args:
            return result(
                RestartStatus.SKIPPED,
                "resume identity or launch options could not be preserved",
            )
        if dry:
            return result(RestartStatus.SKIPPED, "dry run")
        deadline = time.monotonic() + wait
        if info["status"]["state"] == "working":
            try:
                _run(
                    "hc",
                    "wait",
                    address,
                    "--timeout",
                    str(int(wait)),
                    timeout=max(0.01, wait),
                )
            except (subprocess.TimeoutExpired, RuntimeError):
                return result(RestartStatus.PENDING, "turn did not finish within wait")
        info = _get(address)
        if (
            (info.get("foreground") or {}) != fg
            or (info.get("status") or {}).get("state") not in {"idle", "done"}
            or _layout(address) != layout
        ):
            return result(RestartStatus.PENDING, "session or safe point changed")
        try:
            _run(
                "hc",
                "send",
                address,
                "--if",
                "idle",
                "/quit",
                timeout=max(0.01, deadline - time.monotonic()),
            )
        except (RuntimeError, subprocess.TimeoutExpired):
            return result(
                RestartStatus.PENDING, "guarded quit refused or delivery timed out"
            )
        while _get(address).get("state") != "finished":
            if time.monotonic() >= deadline:
                return result(RestartStatus.PENDING, "terminal has not exited")
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        if _layout(address) != layout:
            return result(RestartStatus.PENDING, "tab layout changed after exit")
        _run("herdr-app", "do", "tab.close", "--id", tab)
        new = _json(
            "herdr-app",
            "do",
            "tab.new",
            "--space",
            space,
            "--name",
            name,
            "--folder",
            str(folder),
            "--argv",
            json.dumps(
                args
                if home == (Path.home() / ".codex").resolve()
                else ["/usr/bin/env", f"CODEX_HOME={home}", *args]
            ),
        )["terminal"]
        deadline = time.monotonic() + wait
        while True:
            screen = _json("hc", "read", new, "--lines", "80", "--json")["text"]
            normalized = " ".join(screen.split())
            if HOOK_ERROR in normalized:
                return result(
                    RestartStatus.FAILED,
                    "replacement reported a plugin hook failure",
                    new,
                )
            if (
                PROMPT in normalized
                and (_get(new).get("status") or {}).get("app") == "codex"
            ):
                return result(RestartStatus.RESTARTED, "resume prompt observed", new)
            if time.monotonic() >= deadline:
                return result(RestartStatus.FAILED, "resume prompt unverified", new)
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.TimeoutExpired,
    ) as exc:
        return result(
            RestartStatus.FAILED,
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
        )


def _duration(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("expected seconds or a duration in s, m or h")
    return float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wait", type=_duration, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--plugin-changed", action="store_true")
    options = parser.parse_args()
    dry = (
        options.dry_run
        or bool(os.getenv("CI"))
        or os.getenv("DOTFILES_DOCTOR_SCOPE") == "repo"
        or (detect_local_host(default_runner) != FleetHost.MAC)
    )
    repair_failure = ""
    if options.plugin_changed and not dry:
        record_trust_change(
            "bootstrap:reviewer-plugins", codex_home=default_codex_home().resolve()
        )
        # A pinned-plugin bump changes the plugin's hook hashes. Approve the declared plugins that match their
        # pinned commits before the check below, or every bump fails it; anything else stays for review and
        # still fails. A repair that changed trust restarts the stale tabs itself, so the scan then finds none.
        try:
            repair_failure = _managed_repair_failure()
        except subprocess.TimeoutExpired:
            # Its own tab restart may still be running: scanning now could restart the same tabs twice.
            sys.stderr.write(
                f"codex:restart-stale: `mise run {' '.join(REPAIR)}` timed out; rerun it, then this task\n"
            )
            if options.json:
                sys.stdout.write("[]\n")
            return 1
        if repair_failure:
            # The repair restarts tabs itself, so its failure can be a failed restart: keep it in the exit status.
            sys.stderr.write(
                f"codex:restart-stale: `mise run {' '.join(REPAIR)}` failed: {repair_failure}\n"
            )
    scan = _json("mise", "run", "-q", "codex:hook-trust", "--stale-sessions", "--json")
    stale = {entry["pid"] for entry in scan["stale_sessions"] if entry["kind"] == "tui"}
    rows = _json("hc", "ls", "--json")["terminals"] if stale else []
    # Only a restart needs this verdict. With no stale tab the lock-step `codex-hook-trust` step and the doctor check
    # report trust, after the dotfiles apply has rendered hooks.json (this task runs before it).
    if stale and not dry:
        try:
            check = ["codex:hook-trust", "--check", "--json"]
            _run("mise", "run", "-q", *check, timeout=120)
        except (RuntimeError, subprocess.TimeoutExpired):
            sys.stderr.write(
                "codex:restart-stale: Codex hook trust has blocking findings (or the check did not finish), so no "
                "tab was restarted. Review them with `mise run codex:hook-trust --check`, then "
                "`mise run codex:hook-trust --repair`\n"
            )
            if options.json:
                sys.stdout.write("[]\n")
            return 1
    results = [
        _tab(row, stale, Path(scan["codex_home"]), dry, options.wait) for row in rows
    ]
    summary = ", ".join(
        f"{r.name} ({r.address}) {r.status.value}"
        for r in results
        if r.reason
        not in {"not a local Codex tab", "not a stale Codex foreground process"}
    )
    if options.json:
        sys.stdout.write(
            json.dumps([r.model_dump(mode="json") for r in results]) + "\n"
        )
    else:
        sys.stdout.write((summary or "No stale Codex tabs") + "\n")
    if summary and not dry:
        try:
            lead = _get("t45n")
        except RuntimeError:
            lead = {}  # no lead tab at that address: the restarts above stand, nobody to tell
        if (lead.get("status") or {}).get("app") == "claude-code" and _layout(
            "t45n"
        ) == (
            lead["labels"]["herdr.space"],
            lead["labels"]["herdr.tab"],
            "dotfiles-v2-lead-claude",
        ):
            _run("hc", "send", "t45n", f"codex-restart: {summary}")
    return int(
        bool(repair_failure) or any(r.status == RestartStatus.FAILED for r in results)
    )
