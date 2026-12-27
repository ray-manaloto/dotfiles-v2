"""Daily harness upgrade and release watcher (stdlib only; run by `mise run bootstrap:upgrade`).

For each natively installed harness (claude, codex, opencode, agy) one pass does two independent things:

1. Announce: when the upstream latest version is newer than the last one announced on this machine, emit
   `dev.dotfiles-v2.release.detected` through `tasks/py/event_source.emit()` with `tool`, `old_version`,
   `new_version` and `notes_url`. Subscribers (the future release-review) tail the event log or drop a hook in
   `~/.config/dotfiles-v2/hooks/dev.dotfiles-v2.release.detected.d/`. This module holds no review logic. A tool seen for
   the first time only records its baseline, so a fresh machine never floods subscribers. Only the Mac host emits
   (`--emit`), so pc and the VM do not duplicate each event.
2. Upgrade: when the installed version is older than the latest, run `mise run bootstrap:<tool> --upgrade`.

A failed lookup or upgrade of one tool never blocks the others; the exit code is 1 when any step failed.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path


def _load_versions():
    """The sibling `harness_versions` module, without importing the `deps_audit` package (its auditor needs the venv)."""
    loaded = sys.modules.get("deps_audit.harness_versions")
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().with_name("harness_versions.py")
    spec = importlib.util.spec_from_file_location("harness_versions", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["harness_versions"] = mod
    spec.loader.exec_module(mod)
    return mod


hv = _load_versions()

EVENT_TYPE = "dev.dotfiles-v2.release.detected"
UPGRADE_TIMEOUT_S = 900


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "dotfiles-v2" / "harness-watch" / "state.json"


def load_state(path: Path, *, quarantine: bool = True) -> dict[str, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        sys.stderr.write(
            f"harness-watch: unreadable state {path}; kept as .corrupt, re-baselining\n"
        )
        if quarantine:
            with contextlib.suppress(OSError):
                os.replace(path, path.with_suffix(".corrupt"))
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def save_state(path: Path, state: dict[str, str]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def load_event_source():
    """Import `tasks/py/event_source.py` from the checkout this config dir is linked to, or None."""
    path = Path(__file__).resolve().parents[6] / "tasks" / "py" / "event_source.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("dotfiles_event_source", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_upgrade(tool: str) -> int:
    env = {**os.environ, "MISE_YES": "1"}
    try:
        return subprocess.run(
            ["mise", "run", f"bootstrap:{tool}", "--upgrade"],
            cwd=Path.home(),
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=UPGRADE_TIMEOUT_S,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"harness-watch: {tool} upgrade failed: {exc}\n")
        return 1


CONTAINER = "dotfiles-v2"
CONTAINER_TIMEOUT_S = 4 * UPGRADE_TIMEOUT_S + 300
# (label, docker argv prefix). `mac` and `pc` are reached from the Mac host, `local` is the docker on this machine.
CONTAINER_TARGETS = {
    "local": ("local", ["docker"]),
    "mac": ("ctr-mac", ["docker", "--context", "desktop-linux"]),
    "pc": ("ctr-pc", ["env", "DOCKER_HOST=ssh://pc", "docker"]),
}


def upgrade_container(
    label: str, docker: list[str], tool: str | None = None
) -> tuple[str, bool]:
    """Run `bootstrap:upgrade` in place inside one running container; never recreates it. Returns (message, failed)."""
    try:
        probe = subprocess.run(
            [
                *docker,
                "container",
                "inspect",
                "--format",
                "{{.State.Running}}",
                CONTAINER,
            ],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return f"{label}: docker unavailable, skipped", False
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        return f"{label}: container not running, skipped", False
    try:
        rc = subprocess.run(
            [
                *docker,
                "exec",
                "-i",
                "-e",
                "container=docker",
                "-u",
                "dev",
                "-w",
                "/workspace",
                CONTAINER,
                "bash",
                "-lc",
                "MISE_YES=1 mise run bootstrap:upgrade"
                + (f" --tool {shlex.quote(tool)}" if tool else ""),
            ],
            stdin=subprocess.DEVNULL,
            timeout=CONTAINER_TIMEOUT_S,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{label}: upgrade failed ({exc})", True
    return (
        (f"{label}: upgraded in place", False)
        if rc == 0
        else (f"{label}: upgrade failed (rc {rc})", True)
    )


def check_tool(
    tool,
    state,
    *,
    emit,
    upgrade,
    dry_run,
    get=hv.http_get,
    installed=hv.installed_version,
    event_source=None,
):
    """One tool: returns (messages, failed). Mutates `state` only when an announce was delivered."""
    msgs: list[str] = []
    announce_failed = False
    latest = hv.fetch_latest(tool, get)
    if latest is None:
        return [f"{tool}: upstream lookup failed"], True
    current = installed(tool)
    announced = state.get(tool)
    if emit:
        if announced is None:
            msgs.append(f"{tool}: baseline {latest[0]}")
            if not dry_run:
                state[tool] = latest[0]
        elif hv.is_newer(latest[0], announced):
            data = {
                "tool": tool,
                "old_version": announced,
                "new_version": latest[0],
                "notes_url": latest[1],
            }
            msgs.append(f"{tool}: release {announced} -> {latest[0]}")
            if not dry_run:
                try:
                    if event_source is None:
                        raise OSError("event_source unavailable")
                    event_source.emit(EVENT_TYPE, tool, data)
                except OSError as exc:
                    msgs.append(f"{tool}: not announced ({exc}); retried next run")
                    announce_failed = True
                else:
                    state[tool] = latest[0]
    failed = announce_failed
    if upgrade and current and hv.is_newer(latest[0], current):
        msgs.append(f"{tool}: upgrade {current} -> {latest[0]}")
        if not dry_run:
            upgrade_failed = run_upgrade(tool) != 0
            after = installed(tool)
            if upgrade_failed or after is None or hv.is_newer(latest[0], after):
                msgs.append(f"{tool}: upgrade failed (still {after})")
                failed = True
    elif current is None:
        msgs.append(f"{tool}: not installed, skipped upgrade")
    else:
        msgs.append(f"{tool}: current {current}")
    return msgs, failed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--emit",
        action="store_true",
        help="announce new upstream releases (Mac host only)",
    )
    ap.add_argument(
        "--no-upgrade", action="store_true", help="only announce, never upgrade"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print decisions; emit, upgrade and record nothing",
    )
    ap.add_argument(
        "--tool",
        action="append",
        choices=hv.HARNESSES,
        help="limit to a tool (repeatable)",
    )
    ap.add_argument(
        "--containers",
        choices=["local", "mac", "pc", "all"],
        help="also upgrade in place inside running dotfiles-v2 container(s); never emits or recreates",
    )
    args = ap.parse_args(argv)
    path = state_path()
    state = load_state(path, quarantine=not args.dry_run)
    es = load_event_source() if args.emit else None
    failed_any = False
    for tool in args.tool or hv.HARNESSES:
        msgs, failed = check_tool(
            tool,
            state,
            emit=args.emit,
            upgrade=not args.no_upgrade,
            dry_run=args.dry_run,
            event_source=es,
        )
        for m in msgs:
            sys.stdout.write(m + "\n")
        failed_any = failed_any or failed
        if args.emit and not args.dry_run:
            try:
                save_state(path, state)
            except OSError as exc:
                sys.stderr.write(f"harness-watch: cannot write state {path}: {exc}\n")
                failed_any = True
    if args.containers and not args.no_upgrade:
        names = ["mac", "pc"] if args.containers == "all" else [args.containers]
        for name in names:
            if args.dry_run:
                sys.stdout.write(
                    f"{CONTAINER_TARGETS[name][0]}: would upgrade in place\n"
                )
                continue
            # The mise task accepts one selector per invocation.
            for tool in args.tool or [None]:
                msg, failed = upgrade_container(*CONTAINER_TARGETS[name], tool)
                sys.stdout.write(msg + "\n")
                failed_any = failed_any or failed
    return 1 if failed_any else 0


if __name__ == "__main__":
    sys.exit(main())
