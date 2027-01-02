"""Stale Codex session detection for hook trust.

Codex loads hook trust once, when a process starts, and re-hashes each plugin
bundle at every hook run. After a plugin pin bump or a re-trust, every already
running Codex process therefore compares the new bundle against the old trust
and reports untrusted hooks until it is restarted. This module records when
trust last changed and lists running Codex TUI, exec and app-server processes
that started before that moment.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from dotfiles_py.generated.codex_trust_schema import (
    CodexSessionKind,
    CodexStaleSession,
)
from dotfiles_py.logging import get_logger

_LOG = get_logger(__name__)

PsRunner = Callable[[], str]
_PROC = Path("/proc")


class SessionScanError(RuntimeError):
    """The stale-session scan could not complete (ps failed or the cutoff marker is invalid)."""


_TUI_SUBCOMMANDS = frozenset({"resume", "fork"})
_EXEC_SUBCOMMANDS = frozenset({"exec", "e"})
_OTHER_SUBCOMMANDS = frozenset(
    {
        "login",
        "logout",
        "mcp",
        "mcp-server",
        "plugin",
        "proto",
        "completion",
        "debug",
        "apply",
        "a",
        "cloud",
        "sandbox",
        "features",
        "help",
        "review",
    }
)
_VALUE_FLAGS = frozenset(
    {
        "-m",
        "--model",
        "-c",
        "--config",
        "-p",
        "--profile",
        "-C",
        "--cd",
        "-s",
        "--sandbox",
        "-a",
        "--ask-for-approval",
        "-i",
        "--image",
        "--add-dir",
        "--local-provider",
    }
)
_NODE_LAUNCHERS = frozenset({"node", "nodejs", "bun", "deno"})


def overrides_thread_model(flag: str, value: str) -> bool:
    """Resume restores both saved choices unless we replay stale launch overrides."""
    return flag in {"-m", "--model"} or (
        flag in {"-c", "--config"}
        and value.partition("=")[0].strip() in {"model", "model_reasoning_effort"}
    )


def state_dir() -> Path:
    """Return the codex-trust state directory (`$XDG_STATE_HOME/codex-trust`)."""
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "codex-trust"


def trust_changed_path(codex_home: Path | None = None) -> Path:
    """Return the cutoff marker path; each Codex home has its own marker."""
    if codex_home is None:
        return state_dir() / "trust-changed-at.json"
    digest = hashlib.sha256(str(codex_home).encode("utf-8")).hexdigest()[:12]
    return state_dir() / f"trust-changed-at-{digest}.json"


def record_trust_change(
    reason: str, *, now_ns: int | None = None, codex_home: Path | None = None
) -> None:
    """Persist the moment hook trust changed so running sessions can be flagged stale.

    The stored cutoff only moves forward: overlapping trust-changing commands run
    the read-compare-replace under an exclusive lock and keep the later timestamp,
    so an earlier command finishing last cannot hide sessions from the restart list.
    """
    ns = now_ns if now_ns is not None else time.time_ns()
    path = trust_changed_path(codex_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / ".trust-changed.lock", "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        stored = read_trust_changed_ns(codex_home)
        if stored is not None and stored >= ns:
            return
        payload = {"trust_changed_at_ns": ns, "reason": reason}
        fd, tmp_name = tempfile.mkstemp(
            dir=path.parent, prefix=".trust-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload) + "\n")
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise


def read_trust_changed_ns(
    codex_home: Path | None = None, *, strict: bool = False
) -> int | None:
    """Return the recorded trust-change time in epoch ns, or None when never recorded.

    With *strict*, an existing but unreadable or malformed marker raises
    `SessionScanError` instead of reading as "never recorded".
    """
    path = trust_changed_path(codex_home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get("trust_changed_at_ns")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        if strict:
            raise SessionScanError(
                f"trust-change marker {path.name} is unreadable"
            ) from None
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    if strict:
        raise SessionScanError(f"trust-change marker {path.name} is malformed")
    return None


def iso_local(epoch_ns: int) -> str:
    return (
        datetime.fromtimestamp(epoch_ns / 1e9)
        .astimezone()
        .isoformat(timespec="seconds")
    )


def _default_ps() -> str:
    proc = subprocess.run(
        ["ps", "-xww", "-o", "pid,ppid,lstart,command"],  # own-user processes only
        env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        raise SessionScanError(f"ps exited {proc.returncode}")
    return proc.stdout


def _codex_args(command: str) -> list[str] | None:
    """The arguments of a Codex command line, None for any other program."""
    tokens = command.split()
    if not tokens:
        return None
    idx = 0
    if os.path.basename(tokens[0]) in _NODE_LAUNCHERS and len(tokens) > 1:
        idx = 1
        while idx < len(tokens) and tokens[idx].startswith("-"):
            idx += 1
    if idx >= len(tokens):
        return None
    prog = os.path.basename(tokens[idx])
    return tokens[idx + 1 :] if prog in {"codex", "codex.js"} else None


def _classify(command: str) -> CodexSessionKind | None:
    rest = _codex_args(command)
    if rest is None:
        return None
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("-"):
            if tok in _VALUE_FLAGS:
                i += 1
            i += 1
            continue
        if tok in _EXEC_SUBCOMMANDS:
            return CodexSessionKind.EXEC
        if tok == "app-server":
            return CodexSessionKind.APP_SERVER
        if tok in _TUI_SUBCOMMANDS:
            return CodexSessionKind.TUI
        if tok in _OTHER_SUBCOMMANDS:
            return None
        return CodexSessionKind.TUI
    return CodexSessionKind.TUI


def parse_ps(
    output: str, *, own_pid: int
) -> list[tuple[int, int, CodexSessionKind, str]]:
    """Parse `ps -axo pid,ppid,lstart,command` into `(pid, started_epoch_ns, kind, command)`."""
    rows: list[tuple[int, int, CodexSessionKind, str]] = []
    for line in output.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        if pid == own_pid or ppid == own_pid:
            continue
        try:
            started = time.mktime(
                time.strptime(" ".join(parts[2:7]), "%a %b %d %H:%M:%S %Y")
            )
        except ValueError:
            continue
        kind = _classify(parts[7])
        if kind is None:
            continue
        rows.append((pid, int(started * 1e9), kind, parts[7]))
    return rows


def find_stale_sessions(
    changed_ns: int | None,
    *,
    ps_runner: PsRunner | None = None,
    own_pid: int | None = None,
) -> list[CodexStaleSession]:
    """List running Codex processes that started before *changed_ns*.

    Returns an empty list when no trust change is recorded; raises `SessionScanError`
    when `ps` fails, so an incomplete scan is never reported as "no stale sessions".
    Process home provenance is not visible to `ps`, so every own-user Codex process
    that predates the change is listed.
    """
    if changed_ns is None:
        return []
    runner = ps_runner or _default_ps
    try:
        output = runner()
    except SessionScanError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:  # fmt: skip
        raise SessionScanError(f"ps failed: {type(exc).__name__}") from exc
    stale: list[CodexStaleSession] = []
    # `ps` lstart has one-second resolution; a process started in the same second is not stale.
    for pid, started_ns, kind, _command in parse_ps(
        output, own_pid=own_pid or os.getpid()
    ):
        if started_ns + 1_000_000_000 <= changed_ns:
            stale.append(
                CodexStaleSession(
                    pid=pid,
                    kind=kind,
                    started_at=iso_local(started_ns),
                    command="codex",  # never expose argv: prompts and config can be inline
                )
            )
    return sorted(stale, key=lambda s: s.pid)


def _in_another_guest(pid: int) -> bool:
    """True when *pid* provably runs in another mount namespace. Guests share the host's process list (D46)."""
    try:
        own = os.readlink(_PROC / "self/ns/mnt")
        return os.readlink(_PROC / str(pid) / "ns/mnt") != own
    except OSError:  # no /proc (macOS), or not readable
        return False


def codex_is_running(ps_runner: PsRunner | None = None) -> bool:
    """True when a Codex process of this user may run in this guest or host, besides our own.

    Unlike the restart list it counts every subcommand: `codex review` and `codex mcp-server` run hooks too.
    """
    try:
        output = (ps_runner or _default_ps)()
    except (SessionScanError, OSError, subprocess.SubprocessError):  # fmt: skip
        return True
    rows = [p for line in output.splitlines() if len(p := line.split(None, 7)) == 8]
    rows = [p for p in rows if p[0].isdigit() and p[1].isdigit()]
    own = str(os.getpid())
    return not rows or any(  # `ps` always lists at least itself
        own not in (pid, ppid)
        and _codex_args(command) is not None
        and not _in_another_guest(int(pid))
        for pid, ppid, *_started, command in rows
    )


def restart_message(stale: list[CodexStaleSession]) -> str:
    """Return the owner-facing restart instruction for *stale* sessions."""
    pids = " ".join(str(s.pid) for s in stale)
    return f"restart these Codex sessions: {pids}"
