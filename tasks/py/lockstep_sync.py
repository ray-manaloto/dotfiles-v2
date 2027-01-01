"""D20 lock-step sync: after every land, sync and verify all targets, with a receipt (stdlib only).

Sub-commands (`python3 -I -B lockstep_sync.py <cmd>`; the tasks `sync:all` and `sync:hold` are thin shims):

* `run`     Sync and verify every target now, concurrently, and write a receipt. Exit 1 when any target
            failed (fail closed: a leaf that dies without a result counts as failed), else 0.
* `target`  One target's chain (internal leaf of `run`): up-if-needed, sync steps with the rc-5 up-and-retry,
            then that target's doctor. `lib/fanout/report.sh` (PR #349) keys each leaf on a `--target` task arg
            and one passed/failed status; a leaf here is a multi-step chain with its own receipt entry, so the
            dispatcher keeps the same contract directly (all leaves always run, per-target buffered logs, exact
            per-target rc, a leaf with no result counts as failed) rather than going through `report.sh`.
* `trigger` Called by `pr:land`. Writes the dirty marker and starts a detached runner unless one is already
            running. The runner skips a repeat when the last full sync already covers that sha.
* `runner`  Internal: the detached loop holds `runner.lock`, runs `run` for uncovered markers, and
            requests a gate slot for ctr-mac up. Main CI gate: it syncs a sha only
            when `ci.yml`'s push run for exactly that head sha concluded `success` (read-only `gh api`).
            Queued, running, cancelled (superseded) or missing runs are waited on against the newest
            origin/main sha; a red run or a wait timeout writes a `skipped` receipt ("main CI red at <sha>")
            that `doctor` and the next land show. Knobs: `DOTFILES_LOCKSTEP_REQUIRE_CI=0` (bypass),
            `DOTFILES_LOCKSTEP_CI_POLL` (30 s), `DOTFILES_LOCKSTEP_CI_TIMEOUT` (6 h).
* `hold`    Set, clear or show the pause switch that holds `pc:sync` (everything else still proceeds).
* `status`  Print the last receipt and the last fully successful one.
* `doctor`  Check: FAILS when the last all-target sync is too many merges or hours behind origin/main (not while a runner is live); WARNS on a failed target, a held target or a pending sync.

Targets (each runs: optional `*:up`, the sync steps, then its own `env:doctor --target <t>`; the union of the
five per-target doctors is `env:doctor --target all`, and a held pc is never touched by it):
mac (reviewer plugins sync, strict `land-dotfiles --apply`: fails while a declared dotfile is missing or drifted,
then Claude mirrors, `bootstrap:skills`, `bootstrap:apm`, `bootstrap:zsh-completions` and `host:compose`), pc (`pc:sync`), ctr-pc and ctr-mac (`container:sync`),
vm (`vm:sync`).
proj-<repo> (a dynamic class: every running `proj-*` guest on pc, discovered per run and synced in place with
`container:sync --project`, then `mise doctor project` inside it; never recreated, volumes never touched; one failing
guest never blocks the others; a pc hold holds them). A run is `ok` when its only non-ok targets are held (receipt
`held`); a target that failed only on the doctor's drift row because origin/<ref> moved is retried once at the new tip.

Each target gets two verdicts (docs/shipping/lockstep-sync.md): rollout (up, the sync steps, then `rollout-verify`:
checkout HEAD is the synced sha, strict dotfiles, locked tools installed) blocks merges and is the target's `status`;
health (the doctors, staging prune, image housekeeping) is shown and never blocks. At most GUEST_DOCTOR_SLOTS guest
doctors run at once, and each failing doctor check is re-run through `doctor:explain` into the leaf log (#946).

`*:up` runs first when the mise pin fingerprint (Dockerfile mise FROM line and `min_version`) differs from the
one recorded at the target's last successful sync, and after any sync step that exits 5 (the existing
guest-mise floor guard or a development container with a stale runtime policy), once, followed by one retry.

State (`$XDG_STATE_HOME/dotfiles-v2/lockstep`, default `~/.local/state/dotfiles-v2/lockstep`): `receipts/<run>.json`,
`last.json`, `last-success.json`, `targets.json`, `dirty`, `hold`, `runner.lock`, `runs/<run>/<target>.log`.
Receipts follow `schemas/lockstep_receipt.schema.json`.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main_checkout_ff
import sync_watch
from image_inputs import copy_sources

RECEIPT_VERSION = 1
TARGETS = ("mac", "pc", "ctr-pc", "ctr-mac", "vm")
# Project guests (`proj-<repo>` on pc, docs/project-containers.md) are a dynamic target class: discovered at
# run time, synced in place with `container:sync --project`, never recreated and never given volumes to lose.
PROJ_RE = re.compile(r"^proj-[a-z0-9][a-z0-9-]*$")
# What container:up calls a project's other containers: `proj-<repo>` plus one of these.
PROJ_EXTRA_RE = re.compile(
    r"-(?:(?P<candidate>candidate-[A-Za-z0-9]+)(?:-previous)?|failed-[0-9a-f]{12})"
)
# The refusal tasks/lib/project-lock.sh prints for a held lock, and the holder line inside it.
LOCK_BUSY_RE = re.compile(r"a live run holds it \((?P<holder>.*)\); see it with ps")
LOCK_HOLDER_RE = re.compile(
    r"\S+ since (?P<since>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}) (?P<task>\S+) pid "
)
# Longer than any rebuild takes: a container:up that holds a guest beyond this is stuck, and the run turns red.
REBUILD_LIMIT_SECONDS = 3 * 3600
PROJ_OWNER = "ray-manaloto"
DEFAULT_HOLD = (
    "pc",
    "ctr-pc",
)  # ctr-pc drives docker over ssh on the pc host, so a pc hold covers it
EX_NEEDS_UP = 5  # guest mise floor or development container runtime policy drift
EX_LEAF_LOST = 70
EX_BUSY = 75  # another lock-step sync or runner holds runner.lock
EX_MOVED = 76  # `run --sha`: origin/<ref> moved after its CI was verified
STEP_TIMEOUT_S = 3600
# Owner decision 2026-12-19: at most two guest `mise doctor project` runs at once; each run's guest doctors share
# these flock slots in the run dir (leaves are separate processes).
GUEST_DOCTOR_SLOTS = 2
# A failing health check is re-run once through `doctor:explain` so its real output reaches the leaf log (#946).
RERUN_TIMEOUT_S = 300
RERUN_CAP = 8
# All re-runs of one target share this budget, so health detail never stretches the run that gates merges.
RERUN_BUDGET_S = 180
# How long the target itself gets to stop a re-run that hit its limit, before the local client is killed.
RERUN_STOP_S = 20
# A guest doctor that waits longer than this for a slot is a health failure, not an endless wait.
GUEST_DOCTOR_SLOT_WAIT_S = 1800
VM_NAME = "dotfiles-v2-macos"
CTR_NAME = "dotfiles-v2"
STOP_TIMEOUT_S = 10.0
KEEP_RECEIPTS = 30
KEEP_RUNS = 10
DEFAULT_MAX_MERGES = 3
DEFAULT_MAX_HOURS = 24.0
CI_WORKFLOW = "ci.yml"
CI_POLL_S = 30.0
CI_TIMEOUT_S = 6 * 3600.0
PIN_SOURCES = (
    ("docker/ubuntu/Dockerfile", re.compile(r"^FROM ghcr\.io/jdx/mise\b")),
    ("mise.toml", re.compile(r"^min_version\b")),
    ("unix/home/.config/mise/config.toml", re.compile(r"^min_version\b")),
)
HERE = Path(__file__).resolve()
# The pc apt cache fallback endpoint (tasks/lib/apt-cache.sh owns the shell copy): the SSH
# alias can resolve to a MagicDNS name another host does not resolve, while this address answers.
PC_APT_CACHE_FALLBACK = "http://100.123.126.7:3142"


def die(msg: str, code: int = 1) -> NoReturn:
    sys.stderr.write(f"sync:all: {msg}\n")
    sys.exit(code)


def ns_stamp(ns: int | None = None) -> str:
    """`YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` with nine zero-padded fractional digits."""
    ns = time.time_ns() if ns is None else ns
    sec, rem = divmod(ns, 1_000_000_000)
    dt = datetime.fromtimestamp(sec, tz=UTC).astimezone()
    return f"{dt:%Y%m%dT%H%M%S}.{rem:09d}{dt:%z}"


GUEST_OWNER_LINE = (
    "the lead host owns the lock-step sync; nothing is marked or started inside a guest"
)


def guest_signal(
    environ: dict[str, str] | None = None, home: Path | None = None
) -> str:
    """Why this machine is a dotfiles-v2 guest, or "" on the lead host. The doctor's `_is_guest` signals minus
    `/.dockerenv`: `container=docker` (set on every guest container by the launchers, D46) or the VM's `vm-env.sh`
    marker. `/.dockerenv` is left out so a gate run inside a guest can still exercise the lead-host path. The lead host owns the lock-step sync; a guest never marks it dirty or runs a runner."""
    env = os.environ if environ is None else environ
    if env.get("container") == "docker":
        return "container=docker"
    home = Path.home() if home is None else home
    if (home / ".config" / "dotfiles-v2" / "vm-env.sh").is_file():
        return "vm-env.sh"
    return ""


def refuse_in_guest(what: str) -> None:
    signal_name = guest_signal()
    if signal_name:
        die(f"refusing to {what} in a guest ({signal_name}): {GUEST_OWNER_LINE}", 2)


def state_dir(create: bool = True) -> Path:
    """The state directory. Read-only callers pass create=False: the doctor treats a missing directory as
    "sync:all never ran here", so a status or doctor read must not be what creates it."""
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    path = Path(base) / "dotfiles-v2" / "lockstep"
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def git(root: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            stdin=subprocess.DEVNULL,
            # A `git status` probe of the main checkout never takes the optional index.lock, which would fail a commit
            # or fast-forward the owner runs there meanwhile (as rollout_verify and main_checkout_ff).
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() if res.returncode == 0 else None


# --- pin fingerprint -------------------------------------------------------------------------------------


def pin_fingerprint(root: Path, sha: str) -> str:
    lines: list[str] = []
    for rel, pattern in PIN_SOURCES:
        text = git(root, "show", f"{sha}:{rel}") or ""
        lines += [f"{rel}:{ln}" for ln in text.splitlines() if pattern.search(ln)]
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()[:16]


# --- hold switch -----------------------------------------------------------------------------------------


def on_pc_host() -> bool:
    """True when this process runs on the pc host (the pc profile's MISE_ENV carries a `pc` token).

    Python twin of `pc_on_host` in tasks/lib/pc-host.sh: transport only, so a command that must run
    on pc runs locally there and over ssh from anywhere else."""
    return "pc" in os.environ.get("MISE_ENV", "").split(",")


def pc_without_history() -> bool:
    """A doctor probe can create an empty state directory without publishing a sync."""
    state = state_dir(False)
    return (
        on_pc_host()
        and not any(
            (state / name).exists() for name in ("last.json", "last-success.json")
        )
        and not any((state / "receipts").glob("*.json"))
    )


def pc_docker() -> list[str]:
    """argv prefix for the docker engine on pc: the local engine on pc, the ssh engine elsewhere."""
    # --host wins over DOCKER_HOST and DOCKER_CONTEXT, so on pc the probe cannot reach another daemon.
    if on_pc_host():
        return ["docker", "--host", "unix:///var/run/docker.sock"]
    return ["docker", "--host", "ssh://pc"]


def is_proj(name: str) -> bool:
    return bool(PROJ_RE.fullmatch(name))


def known_target(name: str) -> bool:
    return name in TARGETS or is_proj(name)


def discover_proj() -> tuple[list[str], str]:
    """Running `proj-*` guests on pc: (sorted names, error). An error means discovery itself failed.

    A project's guest in service is `proj-<repo>`, after its own project label. container:up's other containers
    of that project are named and left out; a replacement also counts its project in, so the sync of
    `proj-<repo>` says whether a rebuild holds it.
    """
    out = probe(
        [
            *pc_docker(),
            "ps",
            "--filter",
            "name=^proj-",
            "--format",
            '{{.Names}}|{{.Label "io.dotfiles-v2.project"}}',
        ]
    )
    if out is None:
        return (
            [],
            "could not list running proj-* guests on pc (docker ps over ssh failed)",
        )
    names: set[str] = set()
    odd: list[str] = []
    for line in out.splitlines():
        name, _, project = line.strip().partition("|")
        if not name.startswith("proj-"):
            continue
        owner, _, repo = project.partition("/")
        base = f"proj-{repo}" if owner == PROJ_OWNER and repo else ""
        extra = (
            PROJ_EXTRA_RE.fullmatch(name.removeprefix(base))
            if base and name.startswith(base) and is_proj(base)
            else None
        )
        if extra:
            why = "a failed replacement, kept for recovery"
            if extra["candidate"]:
                names.add(base)
                why = "a replacement that is not in service yet"
            # stderr: `ready:table --json` calls this and prints its own JSON on stdout.
            sys.stderr.write(f"sync:all: left out {name} of {project}: {why}\n")
        elif is_proj(name) and base in ("", name):
            names.add(name)
        else:
            odd.append(name)
    if odd:  # never silently out of lock-step
        return sorted(names), (
            f"running guest(s) {', '.join(sorted(odd))} have names lock-step cannot sync "
            "(proj-<repo> after the project label; letters, digits and - only)"
        )
    return sorted(names), ""


REBUILT = "being rebuilt"


def rebuild_hold(log_text: str, now: float) -> tuple[str, str]:
    """(why a busy guest is held, who holds it otherwise), from the project lock's refusal in a leaf's log.

    Held only for a container:up that has had the lock for no longer than a rebuild takes; a sync, a removal,
    a holder that does not say what it is and a stuck rebuild all stay failures.
    """
    busy = list(LOCK_BUSY_RE.finditer(log_text))
    if not busy:
        return "", ""
    holder = busy[-1]["holder"]
    said = LOCK_HOLDER_RE.match(holder)
    if said and said["task"] == "container:up":
        since = datetime.strptime(said["since"], "%Y-%m-%d %H:%M:%S %z")
        age = now - since.timestamp()
        if age <= REBUILD_LIMIT_SECONDS:
            return f"{REBUILT}: container:up holds the project lock ({holder})", ""
        return (
            "",
            f"container:up has held the project lock for {format_age(age)}: {holder}",
        )
    return "", f"the project lock is held by: {holder}"


def held_targets() -> tuple[dict[str, str], str]:
    """Return ({target: reason}, source) for the current holds.

    For a merge, use `mise run sync:hold --on`. Sanctioned commands honour only the hold file.
    `dotfiles-sanctioned` drops `DOTFILES_LOCKSTEP_HOLD`. The variable affects only a sync
    process that receives it directly.

    The file may be empty (a bare `touch`), free text (the reason) or JSON {"targets": [...], "reason": "..."}.
    The variable accepts `1` or `true` for the default targets (`pc` and `ctr-pc`) or a comma-separated list.
    """
    held: dict[str, str] = {}
    source = ""
    env = os.environ.get("DOTFILES_LOCKSTEP_HOLD", "").strip()
    if env and env.lower() not in {"0", "false", "no"}:
        names = (
            [t.strip() for t in env.split(",") if t.strip() in TARGETS]
            if env.lower() not in {"1", "true", "yes"}
            else list(DEFAULT_HOLD)
        )
        for name in names or DEFAULT_HOLD:
            held[name] = "DOTFILES_LOCKSTEP_HOLD"
        source = "env DOTFILES_LOCKSTEP_HOLD"
    hold_file = state_dir(False) / "hold"
    if hold_file.exists():
        try:
            raw = hold_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            raw = "unreadable hold file"
        names, reason = list(DEFAULT_HOLD), raw[:200]
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            targets = obj.get("targets")
            listed = (
                [t for t in targets if t in TARGETS]
                if isinstance(targets, list)
                else []
            )
            names = listed or names
            reason = str(obj.get("reason", ""))[:200]
        for name in names:
            held.setdefault(name, reason or "hold file")
        source = f"{source} + {hold_file}" if source else str(hold_file)
    if "pc" in held:
        held.setdefault("ctr-pc", held["pc"])
    return held, source


def target_name(value: str) -> str:
    if not known_target(value):
        raise argparse.ArgumentTypeError(
            f"unknown target {value!r}; known: {', '.join(TARGETS)}, proj-<repo>"
        )
    return value


def cmd_hold(args: argparse.Namespace) -> int:
    hold_file = state_dir() / "hold"
    if args.off:
        had_hold = hold_file.exists()
        hold_file.unlink(missing_ok=True)
        sys.stdout.write("sync:hold: cleared (the next sync includes pc again)\n")
        if had_hold:
            # A run counts ok while targets are held, so last-success already sits at the tip: nothing else
            # would sync them until the next land. Start one catch-up run (CI-gated, coalesced) now.
            return cmd_trigger(argparse.Namespace(root=args.root, ref="main", sha=""))
        return 0
    if args.on:
        targets = [t for t in args.targets.split(",") if t] or list(DEFAULT_HOLD)
        bad = [t for t in targets if t not in TARGETS]
        if bad:
            die(f"unknown target(s) {bad}; known: {', '.join(TARGETS)}", 2)
        owner = os.environ.get("USER", "unknown")
        write_json(
            hold_file,
            {
                "targets": targets,
                "reason": args.reason,
                "owner": owner,
                "since": ns_stamp(),
            },
        )
        sys.stdout.write(
            f"sync:hold: holding {','.join(targets)} until `mise run sync:hold --off`\n"
        )
        return 0
    held, source = held_targets()
    if held:
        sys.stdout.write(f"sync:hold: HELD {held} via {source}\n")
    else:
        sys.stdout.write("sync:hold: not held\n")
    return 0


# --- deferred recreates ------------------------------------------------------------------------------
# container:up writes pending-recreate-<key>.json instead of killing a guest that has live sessions.
PENDING_KEYS = {"ctr-pc": "pc", "ctr-mac": "mac"}


def pending_recreates() -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(state_dir(False).glob("pending-recreate-*.json")):
        data = read_json(path)
        if isinstance(data, dict):
            found[path.stem.removeprefix("pending-recreate-")] = data
    return found


def _deferrals_covered(state: Path, last: dict) -> bool:
    for name, key in PENDING_KEYS.items():
        path = state / f"pending-recreate-{key}.json"
        try:
            if not stat.S_ISREG(path.lstat().st_mode) or not (data := read_json(path)):
                return False
            written = path.lstat().st_mtime_ns
            target = last["targets"][name]
            start = max(last["started_unix_ns"], target["started_unix_ns"])
            end = min(last["finished_unix_ns"], target["finished_unix_ns"])
            since, updated = data["since_unix"], data["updated_unix"]
            execs, ssh = data["exec_sessions"], data["ssh_logins"]
        except FileNotFoundError:
            continue
        except (OSError, KeyError, TypeError, RecursionError):
            return False
        # container:up preserves since_unix. Stat after reading to catch same-second rewrites.
        if (
            target.get("up_ran") is not True
            or data.get("key") != key
            or not (isinstance(data.get("image"), str) and data["image"].strip())
            or not all(type(n) is int for n in (start, end, since, updated, execs, ssh))
            or not 0 < since <= updated
            or min(execs, ssh) < 0
            or execs + ssh == 0
            or not start // 1_000_000_000 <= updated <= end // 1_000_000_000
            or not start <= written <= end
        ):
            return False
    return True


def format_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"
    return f"{seconds // 86400}d{seconds % 86400 // 3600}h"


# --- one target ------------------------------------------------------------------------------------------


def explain_argv(
    check: str, limit: int, mise: tuple[str, ...] = ("mise",)
) -> list[str]:
    """`doctor:explain <check>`, stopped after `limit` seconds on the machine it runs on.

    Killing the local docker, tart or ssh client leaves the command running in the target. mise's own time limit
    stops the check with all its children, also one that ignores SIGTERM (`timeout` alone leaves that one behind);
    the outer `timeout` covers a mise that hangs before the task starts.
    """
    limited = ["run", "-q", "--timeout", f"{limit}s", "doctor:explain", check]
    return ["timeout", "-k", "5", str(limit + 10), *mise, *limited]


def target_plan(
    name: str, root: Path, ref: str, sha: str = "", expect_sha: str = ""
) -> dict[str, Any]:
    """One target's steps. Rollout: `up`, `sync`, `verify`. Health: `prune`, `project`, `doctor`."""
    mise = ["mise", "-C", str(root), "run"]
    pin = (
        ["--sha", sha] if sha else []
    )  # leaves check out exactly the CI-verified commit
    plugins = root / "unix/home/.config/mise/lib/reviewer_plugins.py"
    # Dotfiles deploy from the main checkout, so a run launched from a worktree still verifies that one.
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    main_root = Path(common).parent if common else root
    plans: dict[str, dict[str, Any]] = {
        "mac": {
            "up": None,
            "sync": [
                # First: ~/.config/mise resolves into the main checkout, so a fast-forward outside pr:land and pr:finish
                # can already have made the new min_version live. `mise --version` still answers on a refused host, so
                # this moves the binary forward (or stops with the command for a human) before any `mise run` below.
                (
                    "mise-floor",
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(HERE.parent / "mise_host_floor.py"),
                        "ensure",
                        "--repo",
                        str(main_root),
                        "--ref",
                        "HEAD",  # what the dotfiles apply below renders from
                    ],
                ),
                ("host:trust", ["mise", "-C", str(Path.home()), "run", "host:trust"]),
                (
                    "reviewer-plugins",
                    [sys.executable, "-I", "-B", str(plugins), "sync"],
                ),
                # Apply (never just report) the declared dotfiles, then fail unless none is missing or drifted.
                (
                    "dotfiles",
                    [
                        "bash",
                        str(root / "tasks/pr/land-dotfiles"),
                        "--apply",
                        "--strict",
                        str(main_root),
                    ],
                ),
                # Reconcile from the deployed checkout even if no postinstall runs. A refusal must
                # fail rollout before the warning-only skill refresh below can change the sources.
                (
                    "claude-mirrors",
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(main_root / "unix/home/.config/mise/lib/claude_mirrors.py"),
                        "apply",
                    ],
                ),
                # This target runs no `mise bootstrap`, and a config that only loses a tool installs nothing, so no
                # postinstall runs either: without this step the removed tool's skill link, its Claude mirror and its
                # manifest entry stay, and the doctor check mise-skill-links fails once the tool is pruned (#1283, #1447).
                # A failure only warns, as below; that check and skills-6harness-parity report it.
                (
                    "skills",
                    [
                        "bash",
                        "-c",
                        'mise -C "$HOME" run -q bootstrap:skills </dev/null'
                        " || echo 'WARN bootstrap:skills failed' >&2",
                    ],
                ),
                # The bootstrap task that installs apm's plugins, for the same reason (#1610). It writes Claude's settings,
                # so it runs after the dotfiles apply. A failure only warns; the doctor check apm-plugins reports it.
                (
                    "apm-plugins",
                    [
                        "bash",
                        "-c",
                        'mise -C "$HOME" run -q bootstrap:apm </dev/null'
                        " || echo 'WARN bootstrap:apm failed' >&2",
                    ],
                ),
                # This target runs no `mise bootstrap`, so the bootstrap task that installs mise's zsh completion stubs
                # (the other targets get it from `--only ...,task`) runs here after the dotfiles apply, which renders the
                # zsh config that loads them (#1131). Idempotent. A failure only warns, as in land-after: missing tab
                # completions must not skip the steps below, and the doctor check zsh-completion-stubs reports them.
                (
                    "zsh-completions",
                    [
                        "bash",
                        "-c",
                        'mise -C "$HOME" run -q bootstrap:zsh-completions </dev/null'
                        " || echo 'WARN bootstrap:zsh-completions failed' >&2",
                    ],
                ),
                # Restart the pitchfork supervisor only when it runs another pitchfork than the installed one (this target
                # runs no `mise bootstrap`, so the post-tools hook the other targets use never fires here). After the
                # dotfiles apply (the pitchfork config), before codex-hook-trust, whose verdict must not skip it (a failed
                # refresh skips codex-hook-trust instead; the target is red either way, and the refresh is a no-op when
                # the versions match). It stops supervised daemons first and kickstarts the launchd job; this runner is in
                # its own session, so it survives even when a sync-watch cron run started it (measured 2026-12-19,
                # docs/mise-services.md).
                (
                    "pitchfork-supervisor",
                    [
                        "mise",
                        "-C",
                        str(Path.home()),
                        "run",
                        "-q",
                        "host:pitchfork-refresh",
                    ],
                ),
                # Apply the Mac's compose services (#1821): a merged image update reaches the running container here. The
                # task puts the old image back when the new one is not healthy. A failure only warns, as above: a red
                # rollout would block the merge that repairs it, and the doctor check mac-compose-current reports it.
                (
                    "compose-services",
                    [
                        "bash",
                        "-c",
                        'mise -C "$HOME" run -q host:compose </dev/null'
                        " || echo 'WARN host:compose failed' >&2",
                    ],
                ),
                # Trust is recorded only after the apply above renders hooks.json (land-after repairs before it).
                (
                    "codex-hook-trust",
                    [
                        "bash",
                        "-c",
                        'mise -C "$HOME" run -q codex:hook-trust --repair --managed-plugins-only </dev/null'
                        " || echo 'WARN codex:hook-trust --repair failed' >&2;"
                        # The verdict is the read-only check: it fails the Mac target on an untrusted declared hook.
                        ' mise -C "$HOME" run -q codex:hook-trust --check </dev/null',
                    ],
                ),
            ],
            "doctor": "mac-host",
        },
        "pc": {
            "up": ["pc:up"],
            "sync": [("pc:sync", [*mise, "pc:sync", *pin])],
            "doctor": "pc-host",
        },
        "ctr-pc": {
            "up": ["container:up", "--target", "pc", "--ref", ref],
            "sync": [
                (
                    "container:sync",
                    [*mise, "container:sync", "--target", "pc", "--ref", ref, *pin],
                )
            ],
            "doctor": "pc-ctr",
        },
        "ctr-mac": {
            "up": ["container:up", "--target", "mac", "--ref", ref],
            "sync": [
                (
                    "container:sync",
                    [*mise, "container:sync", "--target", "mac", "--ref", ref, *pin],
                )
            ],
            "doctor": "mac-ctr",
        },
        "vm": {
            "up": ["vm:up", "--ref", ref],
            "sync": [("vm:sync", [*mise, "vm:sync", "--ref", ref, *pin])],
            "doctor": "vm",
        },
    }
    if is_proj(name):
        # In place only: no `up` (a guest with a live agent is never recreated and its volumes are never
        # touched). container:sync pauses/unpauses the guest and holds its own project lock.
        repo = name.removeprefix("proj-")
        plans[name] = {
            "up": None,
            "sync": [
                (
                    "container:sync",
                    [
                        *mise,
                        "container:sync",
                        "--project",
                        f"{PROJ_OWNER}/{repo}",
                        "--target",
                        "pc",
                        "--ref",
                        ref,
                        *pin,
                    ],
                )
            ],
            "doctor": None,
        }
    plan = plans[name]
    if plan["up"]:
        plan["up"] = [*mise, *plan["up"]]
    if is_proj(name):
        plan["doctor"] = (
            "mise doctor project",
            [
                *pc_docker(),
                "exec",
                "-w",
                "/workspace",
                name,
                "mise",
                "doctor",
                "project",
                "--json",
            ],
        )
        plan["explain"] = lambda check, limit: [
            *pc_docker(),
            "exec",
            "-w",
            "/workspace",
            name,
            *explain_argv(check, limit),
        ]
    else:
        plan["doctor"] = (
            "env:doctor",
            [*mise, "env:doctor", "--target", plan["doctor"]],
        )
    if name == "mac":
        plan["prune"] = (
            "staging prune",
            [
                "env",
                "usage_staging_only=true",
                "usage_apply=true",
                "bash",
                str(root / "unix/home/.config/mise/tasks/host/prune"),
            ],
        )
        # The mac commands run on the main checkout; a run launched from a worktree must not leak its project
        # env into them (mise would resolve the worktree's config).
        mac_unset = [
            "env",
            "-u",
            "PLAN_ID",
            "-u",
            "SHIPKIT_PLAN_ID",
            "-u",
            "VIRTUAL_ENV",
            "-u",
            "DOTFILES_DOCTOR_SCOPE",
            "-u",
            "MISE_PROJECT_ROOT",
            "-u",
            "MISE_CONFIG_ROOT",
        ]
        mac_env = [*mac_unset, "MISE_YES=1"]
        mac_mise = ("mise", "-C", str(main_root))
        plan["project"] = [*mac_env, *mac_mise, "doctor", "project", "--json"]
        plan["explain"] = lambda check, limit: [
            *mac_env,
            *explain_argv(check, limit, mac_mise),
        ]
        plan["verify"] = [
            *mac_unset,
            sys.executable,
            "-I",
            "-B",
            str(HERE.parent / "rollout_verify.py"),
            "--root",
            str(main_root),
            "--sha",
            expect_sha,
        ]
    elif name == "pc":
        transport = (
            []
            if on_pc_host()
            else [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "pc",
            ]
        )
        in_checkout = (
            'co=$(git -C "$HOME/.config/mise" rev-parse --show-toplevel) && '
            'cd "$co" && MISE_ENV=linux,pc MISE_YES=1 '
        )

        def on_pc(tail: str) -> list[str]:
            command = ["bash", "-lc", in_checkout + tail]
            return [*transport, shlex.join(command)] if transport else command

        plan["project"] = on_pc("mise doctor project --json")
        plan["explain"] = lambda check, limit: on_pc(
            "exec " + shlex.join(explain_argv(check, limit))
        )
        plan["verify"] = on_pc(
            'python3 -I -B tasks/py/rollout_verify.py --root "$co" --sha '
            + shlex.quote(expect_sha)
        )
    verify_tail = [
        "python3",
        "-I",
        "-B",
        "tasks/py/rollout_verify.py",
        "--root",
        "/workspace",
        "--sha",
        expect_sha,
    ]
    if is_proj(name):
        plan["verify"] = [*pc_docker(), "exec", "-w", "/workspace", name, *verify_tail]
    elif name in {"ctr-pc", "ctr-mac"}:
        plan["verify"] = [
            *docker_target(name),
            "exec",
            "-w",
            "/workspace",
            CTR_NAME,
            *verify_tail,
        ]
        plan["explain"] = lambda check, limit: [
            *docker_target(name),
            "exec",
            "-w",
            "/workspace",
            CTR_NAME,
            *explain_argv(check, limit),
        ]
    elif name == "vm":

        def in_vm(tail: str, shell: str = "-lc") -> list[str]:
            # The VM guest's fixed checkout, cloned by tasks/vm/up; trust it as tasks/vm/sync does.
            return [
                "tart",
                "exec",
                VM_NAME,
                "/bin/bash",
                shell,
                'export PATH="/usr/local/bin:$PATH" co="$HOME/dev/dotfiles-v2" && '  # dev-root: ok
                'export MISE_TRUSTED_CONFIG_PATHS="$co:$HOME/.config/mise" && cd "$co" && '
                + tail,
            ]

        plan["verify"] = in_vm(
            'python3 -I -B tasks/py/rollout_verify.py --root "$co" --sha '
            + shlex.quote(expect_sha)
        )
        # The environment in which tasks/env/doctor runs the guest's doctor (no login shell), or a check could pass
        # only here.
        doctor_env = (
            'export MISE_ENV=vm PATH="$HOME/.local/share/mise/shims:$HOME/.opencode/bin:$HOME/.local/bin:'
            '/usr/local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:$PATH" && '
        )
        plan["explain"] = lambda check, limit: in_vm(
            doctor_env + shlex.join(explain_argv(check, limit)), shell="-c"
        )
    return plan


# A stopped step gets this long after SIGTERM to clean up before SIGKILL. The pitchfork refresh needs a few seconds
# to start the daemons it stopped again.
STEP_STOP_GRACE_S = 30


def run_step(argv: list[str], log, cwd: Path, stdout=None) -> int:
    """Run one step in its own process group; a timeout or SIGTERM stops the whole group.

    The group gets SIGTERM first and SIGKILL only after STEP_STOP_GRACE_S, so a step can run its own cleanup (the
    pitchfork refresh starts the daemons it stopped again from its EXIT trap). Output goes to the leaf log; with
    `stdout`, standard output goes there instead (a JSON report).
    """
    log.write(f"$ {shlex.join(argv)}\n")
    log.flush()
    try:
        step_timeout = float(
            os.environ.get("DOTFILES_LOCKSTEP_STEP_TIMEOUT", STEP_TIMEOUT_S)
        )
        if (
            not 0 < step_timeout < float("inf")
        ):  # nan, inf, zero and negatives never bound a hung step
            step_timeout = float(STEP_TIMEOUT_S)
    except ValueError:
        step_timeout = float(STEP_TIMEOUT_S)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stdout or log,
            stderr=log if stdout else subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        log.write(f"sync:all: cannot start step: {exc}\n")
        return 127

    def kill(grace: float = float(STEP_STOP_GRACE_S)) -> None:
        # Wait for the whole group, not only its leader: a step's cleanup (the refresh's EXIT trap) can outlive the
        # `mise` process that started it.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and _pgid_alive(proc.pid):
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=0.1)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    def cancel(*_: object) -> None:
        # A cancel ends the grace before the parent's stop deadline (_stop_timeout_s, 10 s by default, so 9 s here),
        # so this target always SIGKILLs its step itself: a target killed mid-grace would leave the step running in its
        # own session. The pitchfork refresh restarts its stopped daemons well within that.
        kill(min(float(STEP_STOP_GRACE_S), max(0.0, _stop_timeout_s() - 1.0)))
        sys.exit(143)

    old = signal.signal(signal.SIGTERM, cancel)
    try:
        return proc.wait(timeout=step_timeout)
    except subprocess.TimeoutExpired:
        kill()
        proc.wait()
        log.write("sync:all: step timed out and was killed\n")
        return 124
    finally:
        signal.signal(signal.SIGTERM, old)


def run_mirrors(argv: list[str], log, root: Path, rollout: dict) -> int:
    """Record only the mirror helper's own result, never arbitrary output from other steps."""
    with (
        tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        ) as messages,
        tempfile.TemporaryFile() as report,
    ):
        code = run_step(argv, messages, root, stdout=report)
        messages.seek(0)
        output = messages.read().replace(str(Path.home()), "~")
        log.write(output)
        if code:
            rollout["reason"] = next(
                (
                    line[:300]
                    for line in output.splitlines()
                    if line.startswith("Claude skills: ")
                ),
                f"claude-mirrors exited {code}, see Mac log",
            )
            return code
        report.seek(0)
        try:
            changes = json.load(report)
        except ValueError:
            changes = None

    def skill_links(value: object) -> bool:
        return isinstance(value, list) and all(
            isinstance(link, str)
            and re.fullmatch(r"skills/[^/]+", link)
            and link not in ("skills/.", "skills/..")
            for link in value
        )

    if not (
        isinstance(changes, dict)
        and changes.keys() == {"add", "remove"}
        and skill_links(changes["add"])
        # The legacy root symlink is replaced as a single unit.
        and (changes["remove"] == ["skills"] or skill_links(changes["remove"]))
    ):
        rollout["reason"] = "claude-mirrors returned no valid add/remove report"
        log.write(rollout["reason"] + "\n")
        return 1
    rollout["claude_mirrors"] = changes
    log.write(json.dumps(changes) + "\n")
    return 0


@contextlib.contextmanager
def guest_doctor_slot(run_dir: Path, log):
    """Hold one of GUEST_DOCTOR_SLOTS flock slots shared by this run's leaves (owner: two guest doctors at once)."""
    slots = [
        run_dir / f".guest-doctor-slot-{i}.lock" for i in range(GUEST_DOCTOR_SLOTS)
    ]
    started = time.monotonic()
    waited = False
    delay = 0.25  # backs off to 5 s: a long wait for a slot is a sleep, not a busy poll
    while time.monotonic() - started < GUEST_DOCTOR_SLOT_WAIT_S:
        for path in slots:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            if waited:
                log.write(
                    f"sync:all: guest doctor slot free after {time.monotonic() - started:.0f}s\n"
                )
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
            return
        if not waited:
            log.write(
                f"sync:all: waiting for a guest doctor slot (at most {GUEST_DOCTOR_SLOTS} run at once)\n"
            )
            log.flush()
            waited = True
        time.sleep(delay)
        delay = min(delay * 2, 5.0)
    raise TimeoutError(f"no guest doctor slot after {GUEST_DOCTOR_SLOT_WAIT_S}s")


def failed_doctor_checks(report: Path) -> dict[str, str] | None:
    """Name and message of each `fail` row in a `mise doctor project --json` report; None when it cannot be read."""
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    checks = data.get("checks") if isinstance(data, dict) else None
    if not isinstance(checks, list):
        return None
    return {
        name: str(message or "no message")
        for name, message in sorted(
            (c["name"], c.get("message") or "")
            for c in checks
            if isinstance(c, dict)
            and c.get("status") in ("fail", "error")
            and isinstance(c.get("name"), str)
        )
    }


# A doctor row inside env:doctor output: `mise doctor project` text (`FAIL name: ...`, `ERROR name: ... timed out`)
# and pc:doctor rows, which env:doctor indents. `FAIL  pc:doctor (pc)` and re-run lines (`rerun| `) never match.
_DOCTOR_ROW = re.compile(r"^\s*(?:FAIL|ERROR)\s+([A-Za-z0-9][\w.-]*):\s")
# env:doctor's own row: `FAIL  <target>  <message>`, unindented.
_ENV_DOCTOR_ROW = re.compile(r"^FAIL {2}(\S+) +(\S.*)$")
# env:doctor rows that only wrap a nested doctor, whose own rows are named instead.
_DOCTOR_WRAPPER = re.compile(r"^(?:mise doctor project|pc:doctor) failed")
# A printed word is a name only when it is one of these (#1764): a row's word can be anything, also a secret.
_UNNAMED = "unnamed check"
# env:doctor's own rows: the targets it takes, and `host` for the smoke run.
_ENV_DOCTOR_LABELS = frozenset(
    {*TARGETS, "mac-host", "pc-host", "mac-ctr", "pc-ctr", "host"}
)
# Where this repo declares doctor checks.
_DOCTOR_CONFIGS = (
    "mise.toml",
    "mise/**/*.toml",
    "unix/home/.config/mise/**/*.toml",
)
# pc:doctor's rows are not declared checks: each file that prints some, and how their names stand in it.
_PC_DOCTOR_ROWS = (
    ("tasks/pc/doctor", r"printf 'FAIL  ([a-z][\w-]*): "),
    (
        "tasks/py/pc_stack_doctor.py",
        r'\(\s*"([a-z][\w-]*)",\s*(?:lambda\b|[a-z_]+\s*,?\s*\))',
    ),
    ("tasks/py/hourly_dispatch.py", r'(?m)^TIMER = "([\w.-]+)"'),
)


def declared_checks(root: Path) -> set[str]:
    """Each `[doctor.checks.*]` name of this repo and each pc:doctor row name; a file that cannot be read adds none."""
    names: set[str] = set()
    for pattern in _DOCTOR_CONFIGS:
        for path in root.glob(pattern):
            try:
                config = tomllib.loads(path.read_text(encoding="utf-8"))
                names.update(config.get("doctor", {}).get("checks", {}))
            except (OSError, ValueError, AttributeError, TypeError):
                continue
    for rel, row in _PC_DOCTOR_ROWS:
        with contextlib.suppress(OSError, ValueError):
            names.update(re.findall(row, (root / rel).read_text(encoding="utf-8")))
    return names


def row_name(word: str, root: Path) -> str:
    """The word of a printed FAIL row as it may be told on: a declared check or a target, else `unnamed check`."""
    known = declared_checks(root) | _ENV_DOCTOR_LABELS
    return word if word in known else _UNNAMED


def env_doctor_failed_rows(text: str, declared: set[str]) -> list[str]:
    """What failed in one env:doctor step's output, in order: each nested doctor row by name, and the target of each
    env:doctor row of its own unless it only wraps a nested doctor whose rows were named. A word that is neither a
    declared check nor a target is `unnamed check`. Never a row's message."""
    names: list[str] = []
    own: list[str] = []
    wrappers: list[str] = []
    for line in text.splitlines():
        if m := _DOCTOR_ROW.match(line):
            names.append(m.group(1) if m.group(1) in declared else _UNNAMED)
        elif m := _ENV_DOCTOR_ROW.match(line):
            label = m.group(1) if m.group(1) in _ENV_DOCTOR_LABELS else _UNNAMED
            (wrappers if _DOCTOR_WRAPPER.match(m.group(2)) else own).append(label)
    found = names + own if names else own + wrappers
    return list(dict.fromkeys(found))


# No text that a check, a doctor or an exception printed goes into the receipt: it can hold a secret in any shape.
# A reason is made of the outcomes below and the place in the leaf log, which keeps the output (folder mode 0700).
_MISE_TIMEOUT = re.compile(r"mise ERROR mise run timed out after ")


def step_outcome(code: int) -> str:
    return "step time limit" if code == 124 else f"exit {code}"


def doctor_outcome(message: str) -> str:
    """mise's message for a failed check, cut down to an exit code or its time limit."""
    if m := re.search(r"exit status: (\d{1,3})\b", message):
        return f"exit {m.group(1)}"
    return "time limit" if "timed out" in message else "failed"


def rerun_outcome(code: int, text: str, limit: int) -> str:
    """What one second run (the `rerun| ` lines of rerun_check) came to."""
    if code == 0:
        return "passed on a second run"
    lines = [line.removeprefix("rerun| ") for line in text.splitlines()]
    if code == 124 or any(map(_MISE_TIMEOUT.match, lines)):
        return f"second run: time limit ({limit}s)"
    # doctor:explain prints `shell: ...` before the check's own output; without it the check never ran.
    if not any(line.startswith("shell: ") for line in lines):
        return f"no second run: exit {code}"
    return f"second run: exit {code}"


def rerun_check(
    argv: list[str], log, cwd: Path, timeout: float = RERUN_TIMEOUT_S
) -> int:
    """Re-run one failing check once and append its real output to the log, every line prefixed `rerun| ` (#946).

    The prefix keeps a re-run line from reading as a doctor `FAIL ` row. A pass here never turns health green.
    Output goes to a temp file, never a pipe: a detached descendant holding a pipe open would hang the read.
    """
    log.write(f"rerun| $ {shlex.join(argv)}\n")
    log.flush()
    with tempfile.TemporaryFile() as buf:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=buf,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            log.write(f"rerun| cannot start: {exc}\n")
            return 127

        def _stopped(signum, _frame):
            raise SystemExit(128 + signum)

        # A stopped leaf takes the re-run's group down too.
        old = signal.signal(signal.SIGTERM, _stopped)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except BaseException as exc:  # a timeout, or the leaf being stopped
            # The leader may have exited already: macOS then answers killpg with EPERM (run_step suppresses it too).
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            timed_out = True
        finally:
            signal.signal(signal.SIGTERM, old)
        buf.seek(0)
        # Undecodable check output never blocks the result.
        lines = buf.read().decode("utf-8", errors="replace").splitlines()
    for line in lines:  # on a timeout: what it printed before it hung
        log.write(f"rerun| {line}\n")
    if timed_out:
        log.write(f"rerun| timed out after {timeout:.0f}s\n")
        return 124
    note = (
        " (passed on the re-run: flaky, for example under load)"
        if proc.returncode == 0
        else ""
    )
    log.write(f"rerun| exit {proc.returncode}{note}\n")
    return proc.returncode


def image_inputs(recipe: str, dockerfile: str) -> list[str] | None:
    """Return conservative repo-root pathspecs. Unknown COPY or context mounts require a build.

    The COPY/ADD sources come from `image_inputs.copy_sources`, the parser CI's path gate
    (`ci_changes.py`) uses too, so lock-step and CI read one set of inputs.
    """
    sources = copy_sources(recipe)
    if sources is None:
        return None
    return [
        dockerfile,
        dockerfile + ".dockerignore",
        ".dockerignore",
        "tasks/container/up",
        # up also reconciles launch-time ports, even if the image ID is unchanged.
        "docker/ubuntu/guest-ports.json",
        "docker/ubuntu/guest-ports.jq",
        *sources,
    ]


def dockerignore_excludes(root: Path, sha: str, dockerfile: str) -> list[str]:
    """Pathspecs for files the build context never contains, so ignored build junk cannot block a skip.

    Docker reads `<Dockerfile>.dockerignore`, else `.dockerignore`; a later line wins. Only patterns after
    the last `!` re-include are certain exclusions, so only those are returned (fewer means stricter).
    """
    text = git(root, "show", f"{sha}:{dockerfile}.dockerignore")
    if text is None:
        text = git(root, "show", f"{sha}:.dockerignore")
    lines = [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    last_include = max(
        (i for i, line in enumerate(lines) if line.startswith("!")), default=-1
    )
    excludes: list[str] = []
    for raw in lines[last_include + 1 :]:
        # Docker anchors leading `/` at the context root; strip it so git pathspecs stay repo-relative.
        pattern = raw.lstrip("/")
        if (
            not pattern
            or not pattern.strip("*/")
            or pattern in {".", ".."}
            or pattern.startswith("./")
            or ".." in Path(pattern).parts
            or not re.fullmatch(r"[\w*./ -]+", pattern)
        ):
            continue
        excludes.append(f":(exclude,glob){pattern}")
    return excludes


def probe(argv: list[str]) -> str | None:
    try:
        return subprocess.check_output(
            argv,
            text=True,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            timeout=15,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def docker_target(name: str) -> list[str]:
    if name == "ctr-mac":
        return ["env", "-u", "DOCKER_HOST", "docker", "--context", "desktop-linux"]
    return pc_docker()


def image_matches(
    root: Path,
    target: str,
    sha: str,
    image_id: str | None,
    record: dict,
    *,
    require_running: bool = True,
) -> bool:
    """Check a lockstep build against the requested inputs and the running container."""
    if not image_id or not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
        return False
    if record.get("git_check_dirty") is not True:
        return False
    meta = record.get("metadata")
    if (
        record.get("target") != target
        or record.get("image_id") != image_id
        or not isinstance(meta, dict)
    ):
        return False
    manifest = meta.get("containerimage.digest")
    if not isinstance(manifest, str) or not re.fullmatch(
        r"sha256:[a-f0-9]{64}", manifest
    ):
        return False
    # The containerd image store reports a manifest/index ID; classic Docker reports the config ID.
    if image_id != manifest and image_id != meta.get("containerimage.config.digest"):
        return False
    try:
        invocation = meta["buildx.build.provenance"]["invocation"]
        args = invocation["parameters"]["root"]["request"]["args"]
        old = args["vcs:revision"]
        if (
            old != record.get("sha")
            or not re.fullmatch(r"[a-f0-9]{40}", old)
            or args["vcs:localdir:context"] != "."
        ):
            return False
        directory = args["vcs:localdir:dockerfile"]
        filename = invocation["configSource"]["entryPoint"]
        dockerfile = str(Path(directory) / filename)
        if dockerfile != "docker/ubuntu/Dockerfile":
            return False
        expected_target = None
        if require_running or target == "ctr-pc":
            live = probe(
                [
                    *docker_target(target),
                    "container",
                    "inspect",
                    "--format",
                    '{{.State.Running}}|{{.Image}}|{{index .Config.Labels "io.dotfiles-v2.cuda"}}',
                    "dotfiles-v2",
                ]
            )
            if not live:
                return False
            running, running_image, cuda = live.split("|")
            if running != "true" or running_image != image_id:
                return False
            expected_target = (
                "pc-cuda" if target == "ctr-pc" and cuda == "true" else None
            )
        if args.get("target") != expected_target:
            return False
        # tasks/lib/apt-cache.sh owns the endpoint: the SSH alias resolves on a host shell but
        # not inside a Docker build network namespace, so only the tailnet address is expected.
        available = probe(
            [
                "curl",
                "-fsS",
                "--noproxy",
                "*",
                "--max-time",
                "2",
                PC_APT_CACHE_FALLBACK + "/healthz",
            ]
        )
        expected = (
            {"build-arg:DOTFILES_APT_CACHE": PC_APT_CACHE_FALLBACK}
            if available is not None
            else {}
        )
        recipe = git(root, "show", f"{sha}:{dockerfile}")
        build_args = {k: v for k, v in args.items() if k.startswith("build-arg:")}
        # G26: container:up passes the recipe's own digest-pinned apt mirror, or `scratch` when the
        # host cannot pull it. Both install the same pinned packages (D87), so either matches; any
        # other mirror image does not.
        mirror = build_args.pop("build-arg:APT_MIRROR_IMAGE", None)
        pinned = re.search(r"^ARG APT_MIRROR_IMAGE=(\S+)$", recipe or "", re.M)
        if mirror is not None and mirror not in {
            "scratch",
            pinned[1] if pinned else "scratch",
        }:
            return False
        if build_args != expected:
            return False
        paths = image_inputs(recipe, dockerfile) if recipe else None
        # ctr-mac (#649): ignored files the build context excludes (__pycache__, *.pyc, .DS_Store) never block a skip.
        excludes = (
            dockerignore_excludes(root, sha, dockerfile) if target == "ctr-mac" else []
        )
        return (
            paths is not None
            and git(
                root,
                "status",
                "--porcelain",
                "--ignored",
                "--untracked-files=all",
                "--",
                *paths,
                *excludes,
            )
            == ""
            and git(root, "diff", "--quiet", old, sha, "--", *paths) == ""
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def cmd_retry_image(args: argparse.Namespace) -> int:
    """Return a proven image from a failed or deferred Mac up. An empty result requests a fresh build."""
    record = read_json(state_dir() / "build-ctr-mac.json") or {}
    root = Path(args.root)
    sha = git(root, "rev-parse", "HEAD")
    # A build whose up failed later, or whose swap container:up deferred for live sessions, is reused.
    if sha and (record.get("up_failed") is True or record.get("deferred") is True):
        image_id = probe(
            [
                *docker_target("ctr-mac"),
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                "dotfiles-v2:dev",
            ]
        )
        if image_id and image_matches(
            root, "ctr-mac", sha, image_id, record, require_running=False
        ):
            write_json(Path(args.metadata), record["metadata"])
            sys.stdout.write(image_id + "\n")
    return 0


def cmd_target(args: argparse.Namespace) -> int:
    root = Path(args.root)
    run_dir = Path(args.run_dir)
    expect_sha = (
        args.expect_sha
        or args.sha
        or git(root, "rev-parse", f"origin/{args.ref}")
        or ""
    )
    plan = target_plan(args.name, root, args.ref, args.sha, expect_sha)
    log_path = run_dir / f"{args.name}.log"
    started = time.time_ns()
    steps: list[dict] = []
    up_ran = False
    cleanup_rc = 0
    cleanup_reason = cleanup_at = cleanup_place = ""
    swap_deferred = False
    rc = 0
    rollout_details: dict[str, Any] = {}

    with log_path.open("w", encoding="utf-8") as log:

        def log_size() -> int:
            log.flush()
            return log_path.stat().st_size

        def log_since(start: int) -> str:
            log.flush()
            with log_path.open("rb") as fh:
                fh.seek(start)
                return fh.read().decode("utf-8", "replace")

        def log_place(start: int) -> str:
            """`<leaf log>:<line>` of the output that begins at this offset."""
            log.flush()
            with log_path.open("rb") as fh:
                line = fh.read(start).count(b"\n") + 1
            shown = str(log_path).replace(str(Path.home()), "~", 1)
            return f"{shown}:{line}"

        def step(label: str, argv: list[str]) -> int:
            t0 = time.monotonic()
            if label == "claude-mirrors":
                code = run_mirrors(argv, log, root, rollout_details)
            else:
                code = run_step(argv, log, root)
            steps.append(
                {"name": label, "rc": code, "seconds": round(time.monotonic() - t0, 3)}
            )
            return code

        engine = docker_target(args.name) if args.name in {"ctr-mac", "ctr-pc"} else []
        image_query = [
            *engine,
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            "dotfiles-v2:dev",
        ]
        previous = probe(image_query) if engine else None
        record_path = state_dir() / f"build-{args.name}.json"
        eligible = bool(engine) and args.ref == "main" and bool(args.sha)
        clean_main = (
            eligible
            and git(root, "rev-parse", "HEAD") == args.sha
            and git(root, "status", "--porcelain", "--untracked-files=all") == ""
        )

        def clean_build() -> int:
            # #869 ruling 4 step 1: every engine that just built caps its cache and drops the image it replaced.
            # Imported here: only a build needs it, and the land-time `trigger` must not depend on it.
            import build_cache_cleanup

            pc = args.name == "ctr-pc"
            cleanup_start = log_size()

            def fail(label: str) -> int:
                nonlocal cleanup_reason, cleanup_at, cleanup_place
                steps.append({"name": label, "rc": 1, "seconds": 0})
                cleanup_at = ns_stamp()
                cleanup_reason = f"{label}: could not run"
                cleanup_place = log_place(cleanup_start)
                return 1

            def cleanup_step(label: str, argv: list[str]) -> int:
                nonlocal cleanup_reason, cleanup_at, cleanup_place
                start = log_size()
                if code := step(label, argv):
                    cleanup_at = ns_stamp()
                    cleanup_reason = f"{label}: {step_outcome(code)}"
                    cleanup_place = log_place(start)
                return code

            def cleanup_probe(argv: list[str]) -> str | None:
                try:
                    return subprocess.check_output(
                        argv,
                        text=True,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        timeout=build_cache_cleanup.DU_TIMEOUT_S,
                    ).strip()
                except (OSError, subprocess.SubprocessError):
                    return None

            try:
                cap = (
                    build_cache_cleanup.registry_cap_gb(root)
                    if pc
                    else build_cache_cleanup.MAC_CAP_GB
                )
            except ValueError as exc:
                log.write(f"sync:all: {exc}\n")
                return fail("prune build cache")
            return build_cache_cleanup.clean_after_build(
                engine,
                cap_gb=cap,
                keep_cachemounts=pc,
                skip_when_in_use=pc,
                previous=previous,
                keep_previous=swap_deferred  # the old guest still runs the previous image
                or PENDING_KEYS[args.name] in pending_recreates(),
                run=cleanup_step,
                probe=cleanup_probe,
                log=log.write,
                fail=fail,
            )

        def up() -> int:
            nonlocal up_ran, cleanup_rc, swap_deferred
            up_ran = True
            argv = plan["up"]
            if engine:
                argv = ["env", "BUILDX_GIT_CHECK_DIRTY=1", *argv]
            if args.name == "ctr-mac" and args.sha:
                argv.insert(1, f"DOTFILES_LOCKSTEP_EXPECTED_SHA={args.sha}")
            attempt_meta = run_dir / "mac-build.metadata.json"
            if clean_main and args.name == "ctr-mac":
                argv = [
                    "env",
                    f"DOTFILES_LOCKSTEP_BUILD_METADATA={attempt_meta}",
                    *argv,
                ]
            if args.name == "ctr-mac" and args.build_slot:
                argv = [
                    "mise",
                    "-C",
                    str(root),
                    "run",
                    "gate:slot",
                    "--label",
                    "lockstep-sync",
                    "--",
                    *argv,
                ]
            code = step("up", argv)
            if clean_main and (not code or args.name == "ctr-mac"):
                inventory = state_dir().parent / "inventory"
                metadata = read_json(
                    inventory / f"buildx-{args.name.removeprefix('ctr-')}.metadata.json"
                )
                if code or (args.name == "ctr-mac" and attempt_meta.exists()):
                    # Only metadata emitted by this attempt can attest a completed build. container:up writes
                    # it right after the build, before the swap, so a deferred swap still leaves it (#649).
                    metadata = read_json(attempt_meta)
                # #519: container:up returns 0 but keeps the old guest running when live sessions defer the swap.
                deferred = (
                    args.name == "ctr-mac"
                    and not code
                    and PENDING_KEYS[args.name] in pending_recreates()
                )
                swap_deferred = deferred
                image_id = probe(image_query)
                record = {
                    "git_check_dirty": True,
                    "sha": args.sha,
                    "target": args.name,
                    "image_id": image_id,
                    "metadata": metadata,
                    "up_failed": bool(code),
                }
                if args.name == "ctr-mac":
                    record["deferred"] = deferred
                if (prior.get("up_failed") or prior.get("deferred")) and prior.get(
                    "metadata"
                ) == metadata:
                    record["sha"] = prior.get("sha")
                if image_matches(
                    root,
                    args.name,
                    args.sha,
                    image_id,
                    record,
                    require_running=not code and not deferred,
                ):
                    write_json(record_path, record)
                    log.write(
                        f"sync:all: recorded build of {record['sha']} as {image_id}"
                        f"{' (swap deferred)' if deferred else ''}\n"
                    )
                elif args.name == "ctr-mac":
                    log.write(
                        "sync:all: WARN build not recorded: image or metadata does not attest this build\n"
                    )
            if not code and engine:
                cleanup_rc = clean_build()
            return code

        prior = read_json(record_path) or {}
        # A recreate deferred for live sessions must retry, even when the image inputs are unchanged.
        has_pending = PENDING_KEYS.get(args.name) in pending_recreates()
        if (
            clean_main
            and not has_pending
            and not prior.get("up_failed")
            and image_matches(
                root,
                args.name,
                args.sha or f"origin/{args.ref}",
                previous,
                prior,
            )
        ):
            log.write(
                f"sync:all: {args.name} build skipped: build inputs unchanged since the recorded build of "
                f"{prior.get('sha')} ({previous}); in-place sync only\n"
            )
            steps.append(
                {
                    "name": "build skipped: image inputs unchanged since recorded build",
                    "rc": 0,
                    "seconds": 0,
                }
            )
        elif (eligible or args.needs_up or has_pending) and plan["up"]:
            rc = up()
        sync_steps = plan["sync"] if rc == 0 else []
        for index, (label, argv) in enumerate(sync_steps):
            rc = step(label, argv)
            if rc == EX_NEEDS_UP and plan["up"] and not up_ran:
                rc = up() or step(label, argv)
            if rc != 0:
                if skipped := [name for name, _ in sync_steps[index + 1 :]]:
                    rollout_details["not_run"] = skipped
                    log.write(
                        f"sync:all: {label} failed, not run: {', '.join(skipped)}\n"
                    )
                break
        # Rollout verdict (blocks merges): up, the sync steps, then an explicit verify that the target runs the
        # synced sha with strict dotfiles and locked tools installed.
        if rc == 0 and plan.get("verify"):
            rc = step("rollout-verify", plan["verify"])
        # rc is the failing step's (the loop stops there); a recovered EX_NEEDS_UP attempt is not a failure.
        rollout_steps = [steps[-1]["name"]] if rc and steps else []
        first_health_step = len(steps)
        # Health verdict (shown, never blocks): doctors, staging prune and image housekeeping.
        health_failed: list[str] = []
        failed_checks: list[str] = []
        reasons: list[dict[str, str]] = []
        health_ran = rc == 0
        if health_ran:

            def keep_reason(check: str, outcome: str, at: str, place: str) -> None:
                reasons.append(
                    {"check": check, "message": f"{outcome}; log {place}", "at": at}
                )

            def keep_reasons(checks: dict[str, str], rerun: bool, place: str) -> None:
                """Record what became of each failed check (#1654): its outcome, what one second run came to, and
                where the log has the output. `checks` maps a name to the outcome of its first run."""
                failed_at = ns_stamp()
                deadline = time.monotonic() + RERUN_BUDGET_S
                for i, (check, outcome) in enumerate(checks.items()):
                    left = deadline - time.monotonic()
                    where = place
                    if rerun and i < RERUN_CAP and left >= 1:
                        start = log_size()
                        where = log_place(start)
                        limit = int(min(left, RERUN_TIMEOUT_S))
                        code = rerun_check(
                            plan["explain"](check, limit),
                            log,
                            root,
                            limit + RERUN_STOP_S,
                        )
                        again = rerun_outcome(code, log_since(start), limit)
                        outcome = f"{outcome}; {again}"
                    elif rerun:
                        outcome = f"{outcome}; no second run (limit reached)"
                        log.write(
                            f"rerun| {check} not re-run (at most {RERUN_CAP} checks and {RERUN_BUDGET_S}s)\n"
                        )
                    keep_reason(check, outcome, failed_at, where)

            def doctor(label: str, argv: list[str], slot: bool) -> None:
                report = run_dir / f"{args.name}.doctor.json"
                t0 = time.monotonic()
                try:
                    with (
                        guest_doctor_slot(run_dir, log)
                        if slot
                        else contextlib.nullcontext()
                    ):
                        t0 = time.monotonic()
                        start = log_size()  # after the messages about the slot
                        with report.open("w", encoding="utf-8") as out:
                            code = run_step(argv, log, root, stdout=out)
                except TimeoutError as exc:
                    log.write(f"sync:all: {label}: {exc}\n")
                    steps.append(
                        {
                            "name": label,
                            "rc": 124,
                            "seconds": round(time.monotonic() - t0, 3),
                        }
                    )
                    health_failed.append(f"{label} ({exc})")
                    keep_reason(
                        label,
                        "no doctor slot in time",
                        ns_stamp(),
                        log_place(log_size()),
                    )
                    return
                steps.append(
                    {
                        "name": label,
                        "rc": code,
                        "seconds": round(time.monotonic() - t0, 3),
                    }
                )
                if not code:
                    log.write(f"sync:all: {label}: no failed checks\n")
                    return
                health_failed.append(label)
                messages = failed_doctor_checks(report)
                if messages is None:
                    log.write(
                        f"sync:all: {label} exited {code} and left no readable JSON report; its first lines:\n"
                    )
                    try:
                        head = report.read_text(
                            encoding="utf-8", errors="replace"
                        ).splitlines()[:40]
                    except OSError:
                        head = []
                    for line in head:
                        log.write(f"rerun| {line}\n")
                    why = f"no readable report; {step_outcome(code)}"
                    keep_reason(label, why, ns_stamp(), log_place(start))
                    return
                failed_checks.extend(messages)
                log.write(
                    f"sync:all: {label} exited {code}; failed checks: {', '.join(messages) or 'none listed'}\n"
                )
                if not messages:  # mise failed, but not one of its checks
                    keep_reason(label, step_outcome(code), ns_stamp(), log_place(start))
                # Re-run after the slot is released, under one budget for the target.
                outcomes = {n: doctor_outcome(m) for n, m in messages.items()}
                keep_reasons(outcomes, rerun=True, place=log_place(start))

            # Health never changes the rollout verdict: an error here is a health failure, and the result is
            # still written below.
            try:
                if "prune" in plan:
                    start = log_size()
                    if code := step(*plan["prune"]):
                        health_failed.append(plan["prune"][0])
                        keep_reason(
                            plan["prune"][0],
                            step_outcome(code),
                            ns_stamp(),
                            log_place(start),
                        )
                if "project" in plan:
                    doctor("mise doctor project", plan["project"], slot=False)
                label, argv = plan["doctor"]
                if label == "mise doctor project":
                    doctor(
                        label, argv, slot=True
                    )  # a project guest: at most two at once
                else:
                    start = log_size()
                    if code := step(label, argv):
                        failed_at = ns_stamp()
                        health_failed.append(label)
                        text = log_since(start)
                        declared = declared_checks(root)
                        rows = env_doctor_failed_rows(text, declared)
                        failed_checks.extend(rows)
                        log.write(
                            f"sync:all: {label} failed; failed rows: {', '.join(rows) or 'none named in its output'}\n"
                        )
                        checks = {
                            m.group(1): "failed"
                            for m in map(_DOCTOR_ROW.match, text.splitlines())
                            if m and m.group(1) in declared
                        }
                        # The Mac and pc ran their checks a second time above.
                        keep_reasons(
                            checks, rerun="project" not in plan, place=log_place(start)
                        )
                        for row in rows:
                            if row not in checks:  # a target of env:doctor's own rows
                                keep_reason(row, "failed", failed_at, log_place(start))
                        if not rows or code == 124:  # a step out of time may miss rows
                            keep_reason(
                                label, step_outcome(code), failed_at, log_place(start)
                            )
            except (
                Exception
            ) as exc:  # any health error must leave the rollout verdict intact
                log.write(f"sync:all: health stopped by an error: {exc!r}\n")
                health_failed.append(f"health error: {type(exc).__name__}")
                keep_reason(
                    "health error",
                    "stopped by an error",
                    ns_stamp(),
                    log_place(log_size()),
                )
                steps.append(
                    {"name": "health error", "rc": 1, "seconds": 0.0}
                )  # health.rc is never 0 here
        if cleanup_rc and health_ran:
            health_failed.append("image housekeeping")
            keep_reason("image housekeeping", cleanup_reason, cleanup_at, cleanup_place)

    busy_reason = busy_holder = ""
    if rc == EX_BUSY and is_proj(args.name):
        busy_reason, busy_holder = rebuild_hold(
            log_path.read_text(encoding="utf-8", errors="replace"), time.time()
        )
    if busy_reason:
        # Not synced and not a failure: the next run, or container:up itself, brings the guest up to date.
        write_json(
            run_dir / f"{args.name}.json",
            {
                "status": "held",
                "rc": None,
                "reason": busy_reason,
                "pin": args.pin,
                "started": ns_stamp(started),
                "started_unix_ns": started,
                "finished": ns_stamp(),
                "finished_unix_ns": time.time_ns(),
                "steps": steps,
                "log": str(log_path),
            },
        )
        return 0
    health_rcs = [s["rc"] for s in steps[first_health_step:] if s["rc"]]
    result = {
        "status": "ok" if rc == 0 else "failed",
        "rc": rc,
        "rollout": {
            "status": "ok" if rc == 0 else "failed",
            "rc": rc,
            "failed_steps": rollout_steps,
            **rollout_details,
        },
        "health": {
            "status": (
                "not-run" if not health_ran else "failed" if health_failed else "ok"
            ),
            "rc": (
                None
                if not health_ran
                else (health_rcs[0] if health_rcs else cleanup_rc or 0)
            ),
            "failed_steps": health_failed,
            "failed_checks": failed_checks,
            **({"reasons": reasons} if reasons else {}),
        },
        "started": ns_stamp(started),
        "started_unix_ns": started,
        "finished": ns_stamp(),
        "finished_unix_ns": time.time_ns(),
        "up_ran": up_ran,
        "pin": args.pin,
        "steps": steps,
        "log": str(log_path),
    }
    if busy_holder:
        result["error"] = busy_holder
    write_json(run_dir / f"{args.name}.json", result)
    return 0 if rc == 0 else 1  # the leaf's exit is its rollout verdict


# --- dispatcher ------------------------------------------------------------------------------------------


def make_receipt(
    run_id: str,
    sha: str,
    ref: str,
    trigger: str,
    started: int,
    results: dict[str, dict],
    gate: str,
    error: str = "",
    skipped: str = "",
    ci_gate: str = "not-checked (manual run)",
    synced_sha: str = "",
) -> dict:
    states = [r["status"] for r in results.values()]
    held = sorted(n for n, r in results.items() if r["status"] == "held")
    if skipped:
        status = "skipped"
    elif error or "failed" in states:
        status = "failed"
    elif held and "ok" not in states:
        status = "partial"  # everything was held: nothing synced
    else:
        status = "ok"  # a deliberately held target never blocks "ok"; `held` names it
    if synced_sha and status in {"ok", "partial"}:
        status = "synced-unverified"  # never record an unverified tip as verified
    receipt = {
        "version": RECEIPT_VERSION,
        "run_id": run_id,
        "sha": sha,
        "ref": ref,
        "trigger": trigger,
        "gate": gate,
        "ci_gate": ci_gate,
        "status": status,
        "started": ns_stamp(started),
        "started_unix_ns": started,
        "finished": ns_stamp(),
        "finished_unix_ns": time.time_ns(),
        "targets": results,
    }
    if held:
        receipt["held"] = held
    if error:
        receipt["error"] = error
    if skipped:
        receipt["skipped"] = skipped
    if synced_sha:
        receipt["synced_sha"] = synced_sha
    return receipt


def publish_receipt(receipt: dict) -> None:
    state = state_dir()
    write_json(state / "receipts" / f"{receipt['run_id']}.json", receipt)
    write_json(state / "last.json", receipt)
    if (
        receipt["status"] == "ok"
        and receipt["ref"] == "main"
        and receipt.get("explicit_targets", False) is False
        and set(TARGETS) <= set(receipt["targets"])
    ):  # Even a list of all five fixed targets skips project discovery.
        write_json(state / "last-success.json", receipt)
    per_target = read_json(state / "targets.json") or {}
    for name, res in receipt["targets"].items():
        if res["status"] == "ok":
            per_target[name] = {
                "sha": receipt["sha"],
                "pin": res.get("pin", ""),
                "finished": res["finished"],
            }
    write_json(state / "targets.json", per_target)
    for old in sorted((state / "receipts").glob("*.json"))[:-KEEP_RECEIPTS]:
        old.unlink(missing_ok=True)
    runs = sorted(p for p in (state / "runs").glob("*") if p.is_dir())
    for old in runs[:-KEEP_RUNS]:
        shutil.rmtree(old, ignore_errors=True)
    with contextlib.suppress(Exception):  # a failed notice must never fail the run
        import sync_red

        outcome = sync_red.notify_red(receipt, state)
        if outcome not in {"not red", "nothing new"}:
            sys.stderr.write(f"sync:all: owner notice for this sync: {outcome}\n")


def verdicts(res: dict) -> str:
    """`rollout=<s> health=<s>`, naming what failed; a receipt from before the split shows health=unknown."""
    parts = []
    for key in ("rollout", "health"):
        verdict = res.get(key)
        if not isinstance(verdict, dict):
            status = res.get("status") if key == "rollout" else "unknown"
            parts.append(f"{key}={status}")
            continue
        what = list(verdict.get("failed_checks") or []) or list(
            verdict.get("failed_steps") or []
        )
        status = (
            str(verdict.get("status")).upper()
            if verdict.get("status") == "failed"
            else verdict.get("status")
        )
        parts.append(f"{key}={status}" + (f" ({', '.join(what)})" if what else ""))
        if reason := verdict.get("reason"):
            parts.append(reason)
        if skipped := verdict.get("not_run"):
            parts.append(f"not run: {', '.join(skipped)}")
    return " ".join(parts)


def reason_lines(res: dict) -> str:
    """One indented line for each failed health check of a target: its name and why it failed."""
    health = res.get("health")
    reasons = health.get("reasons") if isinstance(health, dict) else None
    return "".join(f"      {r['check']}: {r['message']}\n" for r in reasons or [])


def print_summary(receipt: dict, run_dir: Path | None) -> None:
    out = sys.stdout
    for name, res in receipt["targets"].items():
        out.write(f"=== sync:all [{name}] {res['status']} (rc={res.get('rc')}) ===\n")
        log = res.get("log")
        if log and Path(log).exists():
            out.write(Path(log).read_text(encoding="utf-8", errors="replace"))
        if res["status"] == "held":
            out.write(f"HELD: {res.get('reason', '')}\n")
    for name, res in receipt["targets"].items():
        out.write(
            f"{res['status'].upper():7s} {name}  {verdicts(res)}\n{reason_lines(res)}"
        )
    out.write(
        f"sync:all: {receipt['status'].upper()} sha={receipt['sha'][:12]} run={receipt['run_id']}\n"
    )
    if receipt["status"] == "synced-unverified":
        out.write(
            f"sync:all: WARNING main moved to {receipt['synced_sha'][:12]} during the run; targets may run it "
            "unverified; the runner CI-gates and re-syncs that tip\n"
        )
    if receipt.get("held"):
        set_by_hand = any(
            not str(receipt.get("targets", {}).get(n, {}).get("reason", "")).startswith(
                REBUILT
            )
            for n in receipt["held"]
        )
        clear = "; clear with `mise run sync:hold --off`" if set_by_hand else ""
        out.write(f"sync:all: held: {', '.join(receipt['held'])} (not synced{clear})\n")
    if receipt["status"] == "partial":
        out.write(
            "sync:all: WARNING partial sync: every target was held, nothing synced\n"
        )


def drift_only(res: dict) -> bool:
    """True when the target's rollout passed and its only health failure rows are the doctor's drift row."""
    health = res.get("health") or {}
    if (
        res.get("status") != "ok"
        or health.get("status") != "failed"
        or health.get("failed_steps") != ["env:doctor"]
        or not res.get("steps")
    ):
        return False
    if res["steps"][-1].get("name") != "env:doctor" or res["steps"][-1].get("rc") == 0:
        return False
    try:
        text = Path(res["log"]).read_text(encoding="utf-8", errors="replace")
    except (KeyError, OSError):
        return False
    rows = [ln for ln in text.splitlines() if ln.startswith("FAIL ")]
    return bool(rows) and all(
        "drift: checkout is" in ln and ", origin/" in ln for ln in rows
    )


def runner_meta_path() -> Path:
    return state_dir() / "runner.json"


def _write_runner_meta(sha: str, started: int, trigger: str) -> None:
    write_json(
        runner_meta_path(),
        {
            "pid": os.getpid(),
            "sha": sha or "unknown",
            "started": ns_stamp(started),
            "trigger": trigger,
        },
    )


def _format_runner_holder() -> str:
    meta = read_json(runner_meta_path()) or {}
    pid = meta.get("pid", "unknown")
    sha = str(meta.get("sha") or "unknown")[:12]
    started = meta.get("started") or "unknown"
    trigger = meta.get("trigger") or "unknown"
    return f"pid={pid} sha={sha} started={started} trigger={trigger}"


def _try_lock_ex(fd: int, attempts: int = 6, delay: float = 0.05) -> bool:
    """Acquire non-blocking exclusive flock with bounded retries past brief shared probes."""
    for attempt in range(attempts):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if attempt + 1 < attempts:
                time.sleep(delay)
    return False


def acquire_run_lock(lock_fd: int | None, wait: bool) -> tuple[int | None, int]:
    """Acquire `runner.lock` for foreground `cmd_run`, or verify the parent runner's inherited lock fd."""
    lock_path = state_dir() / "runner.lock"
    if lock_fd is not None:
        try:
            st_fd = os.fstat(lock_fd)
            st_path = os.stat(lock_path)
        except OSError as exc:
            die(f"invalid --lock-fd: {exc}", 2)
        if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
            die("invalid --lock-fd: descriptor is not runner.lock", 2)
        try:
            probe = os.open(lock_path, os.O_RDWR)
        except OSError as exc:
            die(f"invalid --lock-fd: {exc}", 2)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(probe, fcntl.LOCK_UN)
                die("invalid --lock-fd: runner.lock is not held", 2)
        finally:
            os.close(probe)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stderr.write(
                f"sync:all: refused: another lock-step sync is running ({_format_runner_holder()})\n"
            )
            return None, EX_BUSY
        return None, 0

    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    if wait:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.stderr.write(
                f"sync:all: waiting for active lock-step sync ({_format_runner_holder()})\n"
            )
            sys.stderr.flush()
            fcntl.flock(fd, fcntl.LOCK_EX)
        runner_meta_path().unlink(missing_ok=True)
        return fd, 0
    if _try_lock_ex(fd):
        runner_meta_path().unlink(missing_ok=True)
        return fd, 0
    os.close(fd)
    sys.stderr.write(
        f"sync:all: refused: another lock-step sync is running ({_format_runner_holder()})\n"
        "sync:all: watch with `mise run sync:all --status`, coalesce one more run with "
        "`mise run sync:all --trigger`, or wait with `mise run sync:all --wait`\n"
    )
    return None, EX_BUSY


def _stop_timeout_s() -> float:
    raw = os.environ.get("DOTFILES_LOCKSTEP_STOP_TIMEOUT")
    if raw is not None:
        try:
            val = float(raw)
            if math.isfinite(val) and 0.0 < val < 3600.0:
                return val
        except ValueError:
            pass
    return STOP_TIMEOUT_S


def _child_stop_timeout_s() -> float:
    """Parent wait budget for child `run` teardown: covers up to two sequential `_stop_leaf_groups` drains (collect + finally) plus SIGKILL drain and exit overhead."""
    return 2.0 * (_stop_timeout_s() + 1.0) + 5.0


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _stop_leaf_groups(procs: list[subprocess.Popen]) -> None:
    """Terminate and reap all live leaf process groups (including surviving descendants) before releasing runner.lock."""
    targets = [
        proc
        for proc in procs
        if proc.pid > 0 and (proc.poll() is None or _pgid_alive(proc.pid))
    ]
    if not targets:
        return
    old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    try:
        for proc in targets:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + _stop_timeout_s()
        for proc in targets:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
        while time.monotonic() < deadline and any(
            _pgid_alive(proc.pid) for proc in targets
        ):
            time.sleep(0.05)
        survivors = [proc for proc in targets if _pgid_alive(proc.pid)]
        if survivors:
            for proc in survivors:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
            kill_deadline = time.monotonic() + 1.0
            while time.monotonic() < kill_deadline and any(
                _pgid_alive(proc.pid) for proc in survivors
            ):
                time.sleep(0.02)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)


def repair_floor_before_targets(
    wanted: list[str], held: dict, root: Path, floor_ref: str = "HEAD"
) -> str:
    """Check the host mise binary once before the targets start; returns an error text, "" when fine or skipped.

    Every target (mac, pc, vm, ctr-*, proj-*) runs `mise -C ... run` on this host, in parallel with the mac target, so a
    binary below the floor would fail all of them with the same version error: the caller stops the run instead. The
    binary is moved only when the mac target runs (a hold also holds the binary update); otherwise a too-old binary
    stops the run with the command for a person. `floor_ref` is the incoming sha when the main checkout is about to be
    fast-forwarded to it (the order `pr:finish` uses, #1004 B3), else its HEAD."""
    runnable = [
        name
        for name in wanted
        if not (held.get(name) or (held.get("pc") if is_proj(name) else None))
    ]
    if not runnable:
        return ""
    rc, text = run_floor_repair(
        main_checkout(root), update="mac" in runnable, ref=floor_ref
    )
    if rc == 0:
        return ""
    return f"host mise does not meet the checkout's min_version and was not moved (rc={rc}): {text}"[
        :900
    ]


def fetch_tip(root: Path, ref: str) -> str:
    """Fetch origin/<ref> the way a scheduled run can: anonymously over https (the pitchfork runner has no ssh agent;
    the repo is public), as `sync:watch` reads it. "" on success, else the reason."""
    try:
        url = sync_watch.public_url(root)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"cannot read the origin URL: {exc}"
    if not url:
        # `git config --get` exits 1 only when the key is absent: no origin remote, so the tracking ref is all there
        # is to read. Any other failure is a read error, never taken as "no remote" (fail closed).
        probe = main_checkout_ff._git(root, "config", "--get", "remote.origin.url")
        if probe.returncode == 1 and not probe.stderr.strip():
            return ""
        return f"cannot read the origin URL (rc={probe.returncode}): {probe.stderr.strip()[-200:]}"
    return main_checkout_ff.fetch(root, ref, url=url)


def main_checkout(root: Path) -> Path:
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent if common else root


def main_checkout_plan(
    wanted: list[str], held: dict, root: Path, ref: str, sha: str
) -> tuple[bool, str]:
    """(move, refusal) for the main checkout this run (#1073).

    A merge that no `pr:land` followed (Renovate automerge, `mise upgrade --pr`) leaves the Mac main checkout behind,
    and `container:up` and every rollout-verify read its HEAD. It moves only when the mac target runs (selected, not
    held) and is behind `sha`. `refusal` names why it cannot (not on <ref>, dirty, or holding commits origin lacks): the
    caller fails only the mac target with it, because pc, the VM and the guests do not read the Mac checkout."""
    if not sha or "mac" not in wanted or held.get("mac"):
        return False, ""
    top = main_checkout(root)
    if (git(top, "rev-parse", "HEAD") or "") == sha:
        return False, ""
    reason = main_checkout_ff.refusal(top, ref, sha)
    if reason:
        return (
            False,
            f"main checkout not fast-forwarded to origin/{ref} {sha[:12]}: {reason}"[
                :900
            ],
        )
    return True, ""


def move_main_checkout(root: Path, ref: str, sha: str) -> str:
    """Fast-forward the main checkout to `sha`, then refresh its Python and Bun dependencies as `pr:finish` does
    (bounded, warn-only); returns the refusal text ("" when moved). Never raises."""
    top = main_checkout(root)
    before = git(top, "rev-parse", "HEAD") or ""
    reason = main_checkout_ff.fast_forward(top, ref, sha)
    if reason:
        return f"main checkout not fast-forwarded to origin/{ref} {sha[:12]}: {reason}"[
            :900
        ]
    sys.stderr.write(
        f"sync:all: fast-forwarded the main checkout {top} {before[:12]} -> {sha[:12]}\n"
    )
    return ""


def refresh_main_deps(root: Path) -> None:
    """`mise deps uv` and `mise deps bun` in the main checkout, as `pr:finish` does after its fast-forward (bounded,
    warn-only). Run on every sync the mac target runs, not only after a move, so a refresh that failed once is retried
    by the next sync even though the checkout is then already current; each is a quick no-op when nothing changed."""
    top = main_checkout(root)
    for provider in ("uv", "bun"):
        # Its own process group, stopped in `finally`, so a cancelled run never leaves an installer behind.
        proc = None
        with tempfile.TemporaryFile("w+") as out:
            try:
                proc = subprocess.Popen(
                    ["mise", "-C", str(top), "deps", provider],
                    cwd=top,
                    env={**os.environ, "MISE_YES": "1"},
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                failed = proc.wait(timeout=300) != 0
            except (OSError, subprocess.SubprocessError) as exc:
                failed = True
                out.write(f"\n{exc}")
            finally:
                if proc is not None:
                    _stop_leaf_groups([proc])
            out.seek(0)
            detail = out.read().strip()[-300:]
        if failed:
            sys.stderr.write(
                f"sync:all: WARNING: mise deps {provider} in the main checkout failed ({detail}); "
                f"run `mise deps {provider}` in {top}\n"
            )


def run_floor_repair(
    repo: Path, script: Path | None = None, update: bool = True, ref: str = "HEAD"
) -> tuple[int, str]:
    """Run `mise_host_floor.py ensure` for `ref` (default the main checkout HEAD) in its own process group; (rc, stderr tail).

    Its own group, so a cancellation (SIGTERM raises SystemExit here) kills the self-update and anything it started
    instead of leaving them running after the runner lock is released. stderr goes to a file so a grandchild that
    holds the descriptor can never block the read."""
    with tempfile.TemporaryFile("w+") as err:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(script or HERE.parent / "mise_host_floor.py"),
                "ensure",
                "--repo",
                str(repo),
                "--ref",
                ref,
                *([] if update else ["--no-update"]),
            ],
            stdin=subprocess.DEVNULL,
            stderr=err,
            start_new_session=True,
        )
        text = ""
        try:
            rc = proc.wait()
        finally:
            _stop_leaf_groups([proc])
            err.seek(0)
            text = err.read().strip()
            if (
                text
            ):  # also on cancellation, so a killed repair still says what it was doing
                sys.stderr.write(text + "\n")
    return rc, text[-600:]


def _require_ci_flag(val: str | None = None) -> str:
    raw = (
        val if val is not None else os.environ.get("DOTFILES_LOCKSTEP_REQUIRE_CI", "1")
    )
    return "0" if raw == "0" else "1"


def _dirty_context(
    raw: str | dict | None, fallback_root: Path, fallback_ref: str
) -> tuple[Path, str, str | None]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return fallback_root, fallback_ref, None
    if not isinstance(data, dict):
        return fallback_root, fallback_ref, None
    r, ref, ci = data.get("root"), data.get("ref"), data.get("require_ci")
    return (
        Path(r) if isinstance(r, str) and r else fallback_root,
        ref if isinstance(ref, str) and ref else fallback_ref,
        ci if ci in {"0", "1"} else None,
    )


def _dirty_payload(
    sha: str,
    root: Path,
    ref: str,
    require_ci: str | None = None,
    *,
    force: bool = False,
) -> str:
    return (
        json.dumps(
            {
                "ts": time.time_ns(),
                "sha": sha,
                "force": force or not sha,
                "root": str(root),
                "ref": ref,
                "require_ci": _require_ci_flag(require_ci),
            }
        )
        + "\n"
    )


@contextlib.contextmanager
def _marker_lock():
    # runner.lock spans the whole sync. Writers must be able to queue work during it.
    with (state_dir() / "dirty.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _forced(marker: dict) -> bool:
    return marker.get("sha") == "" or bool(marker.get("force"))


def _mark_dirty(sha: str, root: Path, ref: str) -> None:
    with _marker_lock():
        force = _forced(read_json(dirty_path()) or {})
        tmp = state_dir() / f".dirty.{os.getpid()}"
        tmp.write_text(_dirty_payload(sha, root, ref, force=force), encoding="utf-8")
        os.replace(tmp, dirty_path())


def _handoff_runner(raw: str, fallback_root: Path, fallback_ref: str, fd: int) -> None:
    ctx_root, ctx_ref, req_ci = _dirty_context(raw, fallback_root, fallback_ref)
    kw = {"require_ci": req_ci} if req_ci is not None else {}
    for attempt in range(2):
        if _spawn_runner_with_fd(ctx_root, ctx_ref, fd, **kw):
            return
        if attempt == 0:
            time.sleep(0.05)
    sys.stderr.write(
        "sync:all: WARNING runner handoff failed; pending dirty marker preserved — run 'mise run sync:all'\n"
    )


def _release_run_lock(owned_fd: int, root: Path, ref: str) -> None:
    try:
        runner_meta_path().unlink(missing_ok=True)
        raw = read_dirty()
        if raw is not None:
            _handoff_runner(raw, root, ref, owned_fd)
        else:
            fcntl.flock(owned_fd, fcntl.LOCK_UN)
            if (
                read_dirty() is not None
                and _try_lock_ex(owned_fd)
                and (raw := read_dirty()) is not None
            ):
                _handoff_runner(raw, root, ref, owned_fd)
    finally:
        os.close(owned_fd)


# Targets whose cpp:smoke receipt `ready:table` keeps (the Mac host, the VM, the singleton container).
SMOKE_RECEIPT_TARGETS = ("mac", "vm", "ctr-pc")


def venv_python(root: Path) -> Path | None:
    """The repo venv's python (it has pydantic, which the ready:table receipt model needs), as tasks/ready/table finds it."""
    candidates = [root / ".venv/bin/python"]
    common = git(root, "rev-parse", "--git-common-dir")
    if common:
        base = Path(common) if Path(common).is_absolute() else root / common
        candidates.append(base.resolve().parent / ".venv/bin/python")
    return next((c for c in candidates if c.is_file() and os.access(c, os.X_OK)), None)


def refresh_ready_receipts(
    root: Path, results: dict[str, dict], launch=subprocess.Popen
) -> dict[str, str]:
    """After a converge, refresh a synced smoke target's ready:table receipt only when its smoke inputs changed.

    Advisory: a refresh that fails or times out is printed and recorded here, never a sync failure. Targets that
    were not synced (held, failed, not requested) are skipped, so a held target stays untouched.
    """
    targets = [
        name
        for name in SMOKE_RECEIPT_TARGETS
        if results.get(name, {}).get("status") == "ok"
    ]
    if not targets:
        return {}
    script = root / "tasks/py/ready_table.py"
    python = venv_python(root)
    if python is None:
        sys.stdout.write("ready:table receipts: no .venv python; refresh skipped\n")
        return {}
    # target_plan() deploys mac dotfiles from the main checkout even when launched from a linked worktree.
    top = git(root, "rev-parse", "--show-toplevel")
    common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    mac_root = root
    if top and Path(top).resolve() == root.resolve() and common:
        common_path = Path(common)
        candidate = common_path.parent
        if (
            common_path.name == ".git"
            and common_path.is_dir()
            and candidate.resolve() != root.resolve()
            and git(candidate, "rev-parse", "--is-inside-work-tree") == "true"
        ):
            mac_root = candidate
    started: dict[str, Any] = {}
    outcome: dict[str, str] = {}
    undrained: list[Any] = []
    is_main = threading.current_thread() is threading.main_thread()
    spawning = False
    pending_sigterm: tuple[int, Any] | None = None
    prev_handler = signal.getsignal(signal.SIGTERM) if is_main else None
    installed_handler = False

    def _dispatch_sigterm(signum: int, frame: Any) -> None:
        if prev_handler == signal.SIG_IGN:
            return
        if callable(prev_handler):
            prev_handler(signum, frame)
            return
        sys.exit(143)

    def _on_sigterm(signum: int, frame: Any) -> None:
        nonlocal pending_sigterm
        if spawning:
            pending_sigterm = (signum, frame)
            return
        _dispatch_sigterm(signum, frame)

    if is_main and prev_handler != signal.SIG_IGN:
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed_handler = True

    try:
        for name in targets:
            try:
                target_root = mac_root if name == "mac" else root
                spawning = True
                try:
                    proc = launch(
                        [
                            str(python),
                            "-I",
                            "-B",
                            str(script),
                            "table",
                            "--root",
                            str(target_root),
                            "--refresh-if-changed",
                            name,
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        start_new_session=True,
                    )
                    started[name] = proc
                    undrained.append(proc)
                finally:
                    spawning = False
            except OSError as error:
                outcome[name] = f"not started ({type(error).__name__})"
                sys.stdout.write(f"ready:table receipt {name}: {outcome[name]}\n")
            if pending_sigterm is not None:
                sig, frm = pending_sigterm
                pending_sigterm = None
                _dispatch_sigterm(sig, frm)
        deadline = time.monotonic() + 1800.0
        for name, proc in started.items():
            remaining = deadline - time.monotonic()
            already_exited = hasattr(proc, "poll") and proc.poll() is not None
            try:
                out, _ = proc.communicate(
                    timeout=max(5.0, remaining)
                    if already_exited
                    else max(0.0, remaining)
                )
            except subprocess.TimeoutExpired:
                if hasattr(proc, "pid") and hasattr(proc, "poll"):
                    _stop_leaf_groups([proc])
                elif hasattr(proc, "pid"):
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(proc.pid, signal.SIGKILL)
                try:
                    out, _ = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    out = ""
                if proc in undrained:
                    undrained.remove(proc)
                outcome[name] = "timed out"
            else:
                if (
                    hasattr(proc, "pid")
                    and hasattr(proc, "poll")
                    and _pgid_alive(proc.pid)
                ):
                    _stop_leaf_groups([proc])
                if proc in undrained:
                    undrained.remove(proc)
                outcome[name] = f"rc {proc.returncode}"
            lines = (out or "").strip().splitlines()
            shown = lines if proc.returncode else lines[-1:]
            sys.stdout.write(
                f"ready:table receipt {name}: {outcome[name]}; {' | '.join(shown)}\n"
            )
    finally:
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
        try:
            real_undrained = [
                p for p in undrained if hasattr(p, "pid") and hasattr(p, "poll")
            ]
            if real_undrained:
                _stop_leaf_groups(real_undrained)
        finally:
            if installed_handler:
                signal.signal(signal.SIGTERM, prev_handler)
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    return outcome


LOCK_REAPER_TIMEOUT_S = 90


def reap_locks(root: Path) -> None:
    """Kernel-proven lock cleanup (owner ruling 2026-12-20, #1117) before a sync starts git: at the start of every
    foreground `run` and of every background runner (started by sync:all --trigger, pr:land and the sync-watch cron),
    on the lead host; a guest never gets here. Any failure only warns: the sync continues."""
    reaper = root / "unix/home/.config/mise/lib/lock_reaper.py"
    # DOTFILES_LOCK_REAPER=0 turns it off (the test suite does, so a test runner never reaps the real checkout).
    if os.environ.get("DOTFILES_LOCK_REAPER") == "0" or not reaper.is_file():
        return
    try:
        rc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(reaper),
                "--caller",
                "sync:all",
                "--repo",
                str(root),
            ],
            stdin=subprocess.DEVNULL,
            timeout=LOCK_REAPER_TIMEOUT_S,
            check=False,
        ).returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(
            f"sync:all: WARNING the lock reaper did not finish ({exc}); the sync continues\n"
        )
        return
    if rc != 0:
        sys.stderr.write(
            "sync:all: WARNING the lock reaper failed (see above); the sync continues\n"
        )


def cmd_run(args: argparse.Namespace) -> int:
    refuse_in_guest("run the lock-step sync")
    root = Path(args.root)
    ref = args.ref
    explicit = bool(args.targets)
    wanted = [t for t in args.targets.split(",") if t] if explicit else list(TARGETS)
    bad = [t for t in wanted if not known_target(t)]
    if not wanted:
        die("no targets selected", 2)
    if bad:
        die(
            f"unknown target(s) {bad}; known: {', '.join(TARGETS)}, proj-<repo>",
            2,
        )
    if args.lock_fd is None:
        reap_locks(root)
    owned_fd, lock_rc = acquire_run_lock(args.lock_fd, args.wait)
    if lock_rc != 0:
        return lock_rc
    try:
        return _cmd_run_locked(args, root, ref, explicit, wanted)
    finally:
        if owned_fd is not None:
            _release_run_lock(owned_fd, root, ref)


def _cmd_run_locked(
    args: argparse.Namespace,
    root: Path,
    ref: str,
    explicit: bool,
    wanted: list[str],
) -> int:
    started = time.time_ns()
    # Resolve the real tip, not a stale tracking ref: `sync:watch` sees a merge with `git ls-remote` only, and a merge no
    # `pr:land` followed was never fetched here. A failed fetch stops the run below with a receipt that names it (fail
    # closed): syncing the cached tip could report an old commit as the synced one.
    fetch_error = fetch_tip(root, ref)
    sha = git(root, "rev-parse", f"origin/{ref}")
    if args.sha and sha and sha != args.sha:
        # The sha main CI verified is no longer the tip (a newer land moved it while this run queued): sync
        # nothing and let the runner gate the new tip.
        sys.stderr.write(
            f"sync:all: origin/{ref} moved {args.sha[:12]} -> {sha[:12]} after CI was verified; not syncing\n"
        )
        return EX_MOVED
    _write_runner_meta(sha or "unknown", started, args.trigger)
    spawning = False
    term_pending = False

    def _on_sigterm(*_: object) -> None:
        nonlocal term_pending
        if spawning:
            term_pending = True
            return
        sys.exit(143)

    signal.signal(signal.SIGTERM, _on_sigterm)
    run_id = f"{started}-{(sha or 'unknown')[:12]}"
    if not sha or fetch_error:
        receipt = make_receipt(
            run_id,
            sha or "unknown",
            ref,
            args.trigger,
            started,
            {},
            args.gate,
            error=f"{fetch_error}; not syncing a possibly stale origin/{ref}"
            if fetch_error
            else f"cannot resolve origin/{ref} in {root}",
            ci_gate=args.ci_gate,
        )
        publish_receipt(receipt)
        die(receipt["error"])
    held, _ = held_targets()
    discovery_error = ""
    if not explicit and "pc" not in held:
        # Project guests live on pc: a pc hold holds them too, so there is nothing to discover then.
        found, discovery_error = discover_proj()
        wanted += found
    wanted = list(dict.fromkeys(wanted))
    # A checkout that cannot fast-forward fails the mac target alone, with the reason; the rest still sync (#1073).
    move, ff_refused = main_checkout_plan(wanted, held, root, ref, sha)
    repair_error = repair_floor_before_targets(
        wanted, held, root, sha if move else "HEAD"
    )
    if repair_error:
        # Every target runs mise on this host and would fail on the same version error: stop before spawning any.
        receipt = make_receipt(
            run_id,
            sha,
            ref,
            args.trigger,
            started,
            {},
            args.gate,
            error=repair_error,
            ci_gate=args.ci_gate,
        )
        publish_receipt(receipt)
        die(receipt["error"])

    if move:
        ff_refused = move_main_checkout(root, ref, sha)
    if ff_refused:
        sys.stderr.write(f"sync:all: {ff_refused}\n")
    elif "mac" in wanted and not held.get("mac"):
        refresh_main_deps(root)

    def hold_reason(name: str) -> str | None:
        return held.get(name) or (held.get("pc") if is_proj(name) else None)

    pin = pin_fingerprint(root, sha)
    recorded = read_json(state_dir() / "targets.json") or {}
    run_dir = state_dir() / "runs" / run_id
    run_dir.mkdir(parents=True)

    results: dict[str, dict] = {}
    procs: dict[str, subprocess.Popen] = {}
    undrained: list[subprocess.Popen] = []

    def spawn(name: str, sha_arg: str, retry: bool = False) -> subprocess.Popen:
        nonlocal spawning
        before = (recorded.get(name) or {}).get("pin")
        needs_up = bool(before) and before != pin and not retry  # `up` already ran once
        spawning = True
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(HERE),
                    "target",
                    "--name",
                    name,
                    "--root",
                    str(root),
                    "--ref",
                    ref,
                    "--run-dir",
                    str(run_dir),
                    "--pin",
                    pin,
                    "--sha",
                    (sha_arg or sha) if name in {"ctr-mac", "ctr-pc"} else sha_arg,
                    "--expect-sha",
                    sha_arg
                    or sha,  # rollout-verify always checks the sha this run resolved
                    *(["--needs-up"] if needs_up else []),
                    *(
                        ["--build-slot"]
                        if name == "ctr-mac" and args.gate == "slot"
                        else []
                    ),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            undrained.append(proc)
        finally:
            spawning = False
        if term_pending:
            sys.exit(143)
        return proc

    def collect(name: str, proc: subprocess.Popen) -> dict:
        _, err = proc.communicate()
        if _pgid_alive(proc.pid):
            _stop_leaf_groups([proc])
        if proc in undrained:
            undrained.remove(proc)
        res = read_json(run_dir / f"{name}.json")
        if res is None:  # fail closed: a leaf that left no result failed
            res = {
                "status": "failed",
                "rc": proc.returncode or EX_LEAF_LOST,
                "pin": pin,
                "started": ns_stamp(started),
                "finished": ns_stamp(),
                "steps": [],
                "log": str(run_dir / f"{name}.log"),
                "error": (err or "leaf produced no result")[-500:],
            }
        return res

    try:
        for name in wanted:
            reason = hold_reason(name)
            if reason is not None:
                results[name] = {
                    "status": "held",
                    "rc": None,
                    "reason": reason,
                    "pin": pin,
                    "started": ns_stamp(),
                    "finished": ns_stamp(),
                }
                continue
            if name == "mac" and ff_refused:
                results[name] = {
                    "status": "failed",
                    "rc": 1,
                    "pin": pin,
                    "started": ns_stamp(),
                    "finished": ns_stamp(),
                    "steps": [],
                    "log": str(run_dir / f"{name}.log"),
                    "error": ff_refused[-500:],
                }
                continue
            procs[name] = spawn(name, args.sha)
        for name, proc in procs.items():
            results[name] = collect(name, proc)
        # A target that failed ONLY because origin/<ref> moved while it synced (the doctor's drift row) is
        # retried once at the re-resolved tip; any other failure is real and is never retried.
        failed = [n for n, r in results.items() if drift_only(r)]
        if failed:
            fetch_tip(
                root, ref
            )  # anonymous, as `run`; on a failure the cached tip stays
            tip = git(root, "rev-parse", f"origin/{ref}")
            # A sha-pinned (CI-verified) run only follows the new tip once CI verified it; otherwise the
            # re-dirty marker below makes the runner gate and sync it. `ci_state` reads the tip's push run once here
            # (a blocking job refuses the retry). This run's verdict re-reads the push run of `sha` only: the moved
            # tip always re-dirties the marker, so the next run gates the tip and re-reads its push run at its verdict.
            if (
                tip
                and tip != sha
                and (not args.sha or ci_state(root, tip, ref)[0] == "success")
            ):
                # The mac target syncs from the main checkout: move it (floor first) to the tip it is retried at, or
                # keep its first attempt with the reason.
                retry_move, moved_error = main_checkout_plan(
                    failed, held, root, ref, tip
                )
                if retry_move:
                    moved_error = repair_floor_before_targets(
                        failed, held, root, tip
                    ) or move_main_checkout(root, ref, tip)
                    if not moved_error:
                        refresh_main_deps(root)
                if moved_error:
                    sys.stderr.write(f"sync:all: drift retry: {moved_error}\n")
                    failed = [n for n in failed if n != "mac"]
                for n in (
                    failed
                ):  # keep the first attempt's output; the leaf rewrites <name>.log
                    old_log = Path(results[n]["log"])
                    old_log.replace(old_log.with_suffix(".first.log"))
                    (run_dir / f"{n}.json").unlink(missing_ok=True)
                retry = {n: spawn(n, tip, retry=True) for n in failed}
                procs.update(retry)
                for name, proc in retry.items():
                    res = collect(name, proc)
                    if res.get("status") != "ok":
                        # Drift is health-only: a retry that fails rollout never replaces a rollout that
                        # passed at the verified sha. Keep the first attempt and name the failed retry.
                        first = results[name]
                        first["log"] = str(Path(first["log"]).with_suffix(".first.log"))
                        first["retried"] = (
                            f"drift: origin/{ref} moved to {tip[:12]}; the retry failed rollout "
                            f"({', '.join(res.get('rollout', {}).get('failed_steps') or []) or 'see its log'}, "
                            f"log {res.get('log')}); kept the first attempt"
                        )
                        continue
                    res["retried"] = f"drift: origin/{ref} moved to {tip[:12]}"
                    results[name] = res
    finally:
        _stop_leaf_groups(undrained)
    ordered = {name: results[name] for name in wanted if name in results}
    # The leaves are pinned to the verified sha (`--sha`), so the targets run it even when `origin/<ref>` moved on.
    # Defensive check: the mac target syncs from the main checkout, which can differ from the verified sha. Remote
    # HEADs are not probed. A moved origin tip only re-dirties the marker, so the runner CI-gates and syncs it next.
    synced_sha = ""
    if args.sha:
        origin_tip = git(root, "rev-parse", f"origin/{ref}")
        head_tip = git(root, "rev-parse", "HEAD")
        if head_tip and head_tip != sha:
            synced_sha = head_tip  # receipt-only note: a HEAD that differs never converges by re-syncing
        if origin_tip and origin_tip != sha:
            _mark_dirty("unverified", root, ref)
    ci_gate, ci_error = args.ci_gate, ""
    if args.sha and "merge_group" in ci_gate:
        # The push run was not awaited: read it once more at the verdict. A shared job still going then is named in
        # a WARNING and not waited for (the merge_group run passed the same job on the same sha); an unreadable
        # push run is a WARNING that says so, never a clean receipt.
        blocking, warnings = push_run_report(root, sha, ref)
        if blocking:
            ci_error = f"main push CI failed after the merge_group run passed: {'; '.join(blocking)}"
        ci_gate = " ".join([ci_gate, *warnings])
    receipt = make_receipt(
        run_id,
        sha,
        ref,
        args.trigger,
        started,
        ordered,
        args.gate,
        error="; ".join(e for e in (discovery_error, ci_error) if e),
        ci_gate=ci_gate,
        synced_sha=synced_sha,
    )
    if explicit:
        receipt["explicit_targets"] = (
            True  # discovery of project guests did not run (sync_red clears a discovery error only by a default run)
        )
    publish_receipt(receipt)
    print_summary(receipt, run_dir)
    # Publish the completed sync before advisory receipt refreshes so SIGTERM during a long smoke cannot lose it.
    refresh_ready_receipts(root, ordered)
    return 1 if receipt["status"] == "failed" else 0


# --- main CI gate ----------------------------------------------------------------------------------------


def _gh_json(root: Path, query: str) -> dict | None:
    """One read-only `gh api` GET; None when gh fails or answers nonsense."""
    try:
        proc = subprocess.run(
            ["gh", "api", "-X", "GET", query],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        data = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _run_id(run: dict) -> int:
    try:
        return int(run.get("id", 0))
    except (TypeError, ValueError):
        return 0


# The jobs API names jobs by display name only; it carries no workflow job id. On an `event=push` run of main the
# `if:` conditions of `image-build` and `image-build-export` in ci.yml exclude each other, so on that run these exact
# names are the export legs and nothing else (doctor `image-build-cache` pins the names, the condition and this
# tuple). D155: a failed or unfinished export is advisory. Every other job blocks, `Image Build Health` included.
CI_EXPORT_JOB_NAMES = ("Image Build (linux/amd64)", "Image Build (linux/arm64)")
# The aggregate required check over the legs and the compose check: advisory only when an export leg is not green
# AND the other jobs it reads concluded success, so the export is the only thing that can explain its failure.
CI_IMAGE_GATE_JOB = "Image Build"
CI_IMAGE_GATE_OTHER_NEEDS = ("Changes", "Compose Config")
CI_JOB_OK = ("success", "skipped", "neutral")
_PUSH_RUNS = "repos/{{owner}}/{{repo}}/actions/workflows/{wf}/runs?head_sha={sha}&event=push&branch={ref}&per_page=30"


def merge_group_success(root: Path, sha: str) -> str:
    """The id of a completed successful `ci.yml` merge_group run whose head_sha is exactly `sha`, else "".

    The merge queue runs CI on the commit that becomes main, so this run proves the same tree. Fails closed:
    a failed, cancelled, unfinished, other-sha, id-less or unreadable run returns "" and the caller waits for the
    push run."""
    data = _gh_json(
        root,
        f"repos/{{owner}}/{{repo}}/actions/workflows/{CI_WORKFLOW}/runs?head_sha={sha}&event=merge_group&per_page=30",
    )
    runs = data.get("workflow_runs") if data else None
    if not isinstance(runs, list):
        return ""
    ok = [
        _run_id(r)
        for r in runs
        if isinstance(r, dict)
        and r.get("head_sha") == sha
        and r.get("status") == "completed"
        and r.get("conclusion") == "success"
        and _run_id(r) > 0
    ]
    return str(max(ok)) if ok else ""


def push_run_report(root: Path, sha: str, ref: str) -> tuple[list[str], list[str]]:
    """Read main's push run for `sha` once: (blocking reasons, warnings). Called only after a merge_group pass.

    Blocking: a job other than an export leg ended in anything but success, skipped or neutral (failure, timed_out,
    cancelled, startup_failure, any unknown conclusion); the aggregate `Image Build` check ended that way with no
    export leg to explain it; or the run ended without success and no such job can be named (jobs unreadable
    included). Warning, never silent: an export leg ended badly; the run list or the jobs cannot be read
    ("unreadable"); the run is not visible yet; the run is not finished (the jobs still going are named: a shared job
    among them is not waited for, because the merge_group run passed the same job on the same sha)."""
    data = _gh_json(root, _PUSH_RUNS.format(wf=CI_WORKFLOW, sha=sha, ref=ref))
    listed = data.get("workflow_runs") if data else None
    if not isinstance(listed, list):
        return [], [
            "WARNING: main push CI run unreadable (gh api failed); its jobs and image cache export are unproven"
        ]
    runs = [r for r in listed if isinstance(r, dict) and r.get("head_sha") == sha]
    if not runs:
        return [], [
            "WARNING: main push CI run not visible yet; its jobs and image cache export are unproven"
        ]
    run = max(runs, key=_run_id)
    rid, conclusion = run.get("id"), run.get("conclusion")
    done = run.get("status") == "completed"
    if done and conclusion == "success":
        return [], []
    unfinished = (
        []
        if done
        else [f"WARNING: main push CI run {rid} is {run.get('status')}, not finished"]
    )
    jobs_data = _gh_json(
        root, f"repos/{{owner}}/{{repo}}/actions/runs/{rid}/jobs?per_page=100"
    )
    jobs = jobs_data.get("jobs") if jobs_data else None
    if not isinstance(jobs, list):
        if done:
            return [f"push run {rid} {conclusion} (jobs unreadable)"], []
        return [], [
            *unfinished,
            f"WARNING: main push CI run {rid} jobs unreadable; its jobs and image cache export are unproven",
        ]
    rows = [
        (str(j.get("name")), j.get("conclusion")) for j in jobs if isinstance(j, dict)
    ]
    bad = [(n, str(c)) for n, c in rows if c is not None and c not in CI_JOB_OK]
    # Only main's push run has the export job; on any other ref the same names are the real build: they block.
    export_names = CI_EXPORT_JOB_NAMES if ref == "main" else ()
    conclusions = dict(rows)
    export_bad = any(n in export_names for n, _ in bad) and all(
        conclusions.get(n) == "success" for n in CI_IMAGE_GATE_OTHER_NEEDS
    )
    blocking, warnings = [], []
    for n, c in bad:
        if n in export_names:
            warnings.append(
                f"WARNING: main push CI job {n} {c} (image cache export, advisory)"
            )
        elif n == CI_IMAGE_GATE_JOB and export_bad:
            warnings.append(
                f"WARNING: main push CI job {n} {c} (follows the image cache export, advisory)"
            )
        else:
            blocking.append(f"{n} {c}")
    if done and not bad:
        blocking.append(f"push run {rid} {conclusion} (no failed job named)")
    if unfinished:
        going = [n for n, c in rows if c is None]
        warnings.append(
            f"{unfinished[0]}: {'; '.join(going) or 'no job listed'} still going and not seen"
            " (the merge_group run passed the shared jobs on this sha)"
        )
    return blocking, warnings


def ci_state(root: Path, sha: str, ref: str = "main") -> tuple[str, str]:
    """Read-only `gh api` look at `ci.yml` for exactly `sha`.

    A successful merge_group run for the sha satisfies the wait (the merge queue tested this commit), unless the
    push run already shows a blocking job (`push_run_report`). Otherwise main's push run decides.

    Returns (state, detail): success | red | pending (no run yet, queued or running) | cancelled | unknown
    (gh failed or answered nonsense). Only `success` lets a sync proceed; every other state fails closed.
    """
    mg = merge_group_success(root, sha)
    if mg:
        blocking, warnings = push_run_report(root, sha, ref)
        if blocking:
            return (
                "red",
                f"merge_group run {mg} passed but main push CI failed: {'; '.join(blocking)}",
            )
        for w in warnings:
            sys.stderr.write(f"sync:all: {w}\n")
        return "success", f"merge_group ci run {mg}"
    data = _gh_json(root, _PUSH_RUNS.format(wf=CI_WORKFLOW, sha=sha, ref=ref))
    runs = data.get("workflow_runs") if data else None
    if not isinstance(runs, list):
        return "unknown", "gh api failed or returned no workflow_runs"
    runs = [r for r in runs if isinstance(r, dict) and r.get("head_sha") == sha]
    if not runs:
        return "pending", "no ci.yml push run for this sha yet"
    run = max(runs, key=_run_id)
    if run.get("status") != "completed":
        return "pending", f"ci run {run.get('id')} is {run.get('status')}"
    conclusion = run.get("conclusion")
    if conclusion == "success":
        return "success", f"ci run {run.get('id')}"
    if conclusion == "cancelled":
        return "cancelled", f"ci run {run.get('id')} was cancelled"
    return "red", f"ci run {run.get('id')} concluded {conclusion}"


def ci_wait(root: Path, ref: str, watch_dirty: bool) -> tuple[str, str, str]:
    """Wait until origin/<ref>'s CI is green. Returns (verdict, sha, detail).

    verdict: go (green), superseded (a newer land marked dirty: the caller reruns for the newest sha),
    defer (recheck a prior success on fallback), or skip (red or timeout).
    A cancelled run is treated as superseded by a newer merge: keep waiting on the newest sha.
    """
    poll = float(os.environ.get("DOTFILES_LOCKSTEP_CI_POLL", CI_POLL_S))
    deadline = time.monotonic() + float(
        os.environ.get("DOTFILES_LOCKSTEP_CI_TIMEOUT", CI_TIMEOUT_S)
    )
    sha, state, detail = "unknown", "unknown", ""
    while True:
        if (
            watch_dirty and read_dirty() is not None
        ):  # the claimed marker is gone: anything here is newer
            return "superseded", sha, "a newer land arrived while waiting for CI"
        # sync:watch sees a merge with `git ls-remote` only: fetch so the gate reads the real tip, not a stale
        # tracking ref (a red stale sha would otherwise skip the new tip). A failed fetch is retried next poll and
        # named in any skip verdict, so a verdict on a stale tip says so.
        fetch_error = fetch_tip(root, ref)
        stale = (
            f"; the fetch of origin/{ref} failed, so this tip may be stale ({fetch_error})"
            if fetch_error
            else ""
        )
        sha = git(root, "rev-parse", f"origin/{ref}") or "unknown"
        if (
            fetch_error
        ):  # fail closed: never a verdict on a tip that could not be refreshed
            state, detail = "unknown", f"cannot fetch origin/{ref}"
        else:
            state, detail = (
                ci_state(root, sha, ref)
                if sha != "unknown"
                else ("unknown", f"cannot resolve origin/{ref}")
            )
        if state == "success":
            return "go", sha, detail
        if state == "red":
            return "skip", sha, f"main CI red at {sha[:12]}: {detail}{stale}"
        # A fallback rechecks the saved success even after a skip or a targeted run.
        if watch_dirty and not fetch_error and ref == "main":
            marker = read_json(claimed_path()) or {}
            saved = read_json(state_dir() / "last-success.json") or {}
            if (
                not _forced(marker)
                and marker.get("sha") == sha
                and sync_watch.covered_sha(saved, require_ci=False) == sha
                and not sync_watch.covered_sha(saved, require_ci=True)
            ):
                return "defer", sha, f"main CI {state} at {sha[:12]}: {detail}"
        if time.monotonic() >= deadline:
            return (
                "skip",
                sha,
                f"main CI not green at {sha[:12]} before the wait timed out ({state}: {detail}){stale}",
            )
        time.sleep(poll)


# --- trigger and runner ----------------------------------------------------------------------------------


def dirty_path() -> Path:
    return state_dir() / "dirty"


def read_dirty() -> str | None:
    try:
        return dirty_path().read_text(encoding="utf-8")
    except OSError:
        return None


def gate_note(root: Path) -> tuple[bool, str]:
    """(use the gate slot, note): `mise run gate:slot` (PR #351) when this checkout has the task."""
    if not (root / "tasks/gate/slot").exists():
        return False, "ungated: tasks/gate/slot absent"
    return True, "gate:slot"


RUNNER_LOG_MAX_BYTES = 8 * 1024 * 1024


def rotate_runner_log(path: Path, limit: int = RUNNER_LOG_MAX_BYTES) -> None:
    """Keep `runner.log` bounded: past `limit` bytes it becomes `runner.log.1` (replacing the older one). Called with
    runner.lock held, so no live runner opens the file meanwhile; the per-run logs under runs/ keep the details."""
    try:
        if path.stat().st_size > limit:
            os.replace(path, path.with_name(path.name + ".1"))
    except FileNotFoundError:
        return
    except OSError as exc:
        sys.stderr.write(f"sync:all: WARNING could not rotate {path}: {exc}\n")


def _spawn_runner_with_fd(
    root: Path, ref: str, fd: int, require_ci: str | None = None
) -> bool:
    log = None
    try:
        path = state_dir() / "runner.log"
        rotate_runner_log(path)
        log = path.open("a", encoding="utf-8")
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(HERE),
                "runner",
                "--root",
                str(root),
                "--ref",
                ref,
                "--lock-fd",
                str(fd),
            ],
            env={**os.environ, "DOTFILES_LOCKSTEP_REQUIRE_CI": require_ci}
            if require_ci is not None
            else None,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            pass_fds=(fd,),
        )
    except OSError as exc:
        sys.stderr.write(
            f"sync:all: WARNING could not start the lock-step runner: {exc}\n"
        )
        return False
    finally:
        if log is not None:
            log.close()
    return True


def cmd_trigger(args: argparse.Namespace) -> int:
    if guest_signal():
        # Before any state is written: no dirty marker, no runner.lock, no sync warnings.
        sys.stdout.write(f"sync:all: {GUEST_OWNER_LINE}\n")
        return 0
    state = state_dir()
    _mark_dirty(args.sha, Path(args.root), args.ref)
    try:
        warn_last(Path(args.root), sys.stderr)
    except Exception as exc:
        sys.stderr.write(f"sync:all: WARNING behind-check failed: {exc}\n")
    fd = os.open(state / "runner.lock", os.O_RDWR | os.O_CREAT, 0o600)
    if not _try_lock_ex(fd):
        os.close(fd)
        sys.stdout.write(
            "sync:all: a lock-step sync is running. The runner will sync the latest main "
            "unless the last sync already covers that sha.\n"
        )
        return 0
    runner_meta_path().unlink(missing_ok=True)
    ok = False
    try:
        ok = _spawn_runner_with_fd(Path(args.root), args.ref, fd)
    finally:
        os.close(fd)
    if ok:
        sys.stdout.write(
            f"sync:all: lock-step runner started in the background (log: {state / 'runner.log'}, "
            "status: mise run sync:all --status)\n"
        )
    return 0


def run_once(
    root: Path,
    ref: str,
    watch_dirty: bool = False,
    lock_fd: int | None = None,
    require_ci: str | None = None,
) -> bool:
    """One gated sync attempt. Returns True when the caller must go round again (superseded or moved)."""
    ci_gate = "bypassed (DOTFILES_LOCKSTEP_REQUIRE_CI=0): main CI was NOT checked"
    verified_sha = ""
    req_ci = (
        require_ci
        if require_ci is not None
        else os.environ.get("DOTFILES_LOCKSTEP_REQUIRE_CI", "1")
    )
    if req_ci != "0":
        verdict, sha, detail = ci_wait(root, ref, watch_dirty)
        ci_gate = f"verified: {detail} concluded success at {sha[:12]}"
        verified_sha = sha
        if verdict == "superseded":
            return True  # a newer land is pending: the runner loop gates the newest sha
        if verdict == "defer":
            sys.stderr.write(
                f"sync:all: {detail}. Retry on fallback or run `mise run sync:now`\n"
            )
            return False
        if verdict == "skip":
            started = time.time_ns()
            sys.stderr.write(f"sync:all: WARNING skipped: {detail}\n")
            publish_receipt(
                make_receipt(
                    f"{started}-skip",
                    sha,
                    ref,
                    "land",
                    started,
                    {},
                    "none",
                    skipped=detail,
                    ci_gate=f"failed: {detail}",
                )
            )
            return False
    use_gate, note = gate_note(root)
    inner = [
        sys.executable,
        "-I",
        "-B",
        str(HERE),
        "run",
        "--root",
        str(root),
        "--ref",
        ref,
        "--trigger",
        "land",
        "--gate",
        "slot" if use_gate else note,
        "--ci-gate",
        ci_gate,
        "--sha",
        verified_sha,
        *(["--lock-fd", str(lock_fd)] if lock_fd is not None else []),
    ]
    before = (read_json(state_dir() / "last.json") or {}).get("run_id")
    started = time.time_ns()
    proc = subprocess.Popen(
        inner,
        env={**os.environ, "DOTFILES_LOCKSTEP_REQUIRE_CI": require_ci}
        if require_ci is not None
        else None,
        stdin=subprocess.DEVNULL,
        pass_fds=(lock_fd,) if lock_fd is not None else (),
    )
    try:
        rc = proc.wait()
    finally:
        if proc.poll() is None:
            old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            try:
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=_child_stop_timeout_s())
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    proc.wait()
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    if rc == EX_MOVED:
        return True
    after = (read_json(state_dir() / "last.json") or {}).get("run_id")
    if (
        after == before
    ):  # the sync never produced a receipt (gate refused, crash): record it loudly
        publish_receipt(
            make_receipt(
                f"{started}-norun",
                git(root, "rev-parse", f"origin/{ref}") or "unknown",
                ref,
                "land",
                started,
                {},
                note,
                error=f"sync did not run (rc={rc})",
            )
        )
    return False


def claimed_path() -> Path:
    return state_dir() / "dirty.claimed"


def claim_dirty() -> bool:
    """Atomically take the dirty marker. A trigger landing later recreates `dirty`: no wakeup is lost."""
    with _marker_lock():
        try:
            os.replace(dirty_path(), claimed_path())
        except FileNotFoundError:
            return False
        return True


def recover_claim() -> None:
    """Retry a crashed or superseded claim, keeping any newer context and any unserved force."""
    with _marker_lock():
        if not claimed_path().exists():
            return
        if not dirty_path().exists():
            os.replace(claimed_path(), dirty_path())
            return
        if _forced(read_json(claimed_path()) or {}):
            newer = read_json(dirty_path())
            if newer is not None:
                write_json(dirty_path(), {**newer, "force": True})
        claimed_path().unlink()


def _covered_by_last_sync(marker: dict, tip: str) -> bool:
    """Only a repeat land at the same main tip can reuse a completed rollout."""
    if (
        _forced(marker)
        or marker.get("ref") != "main"
        or marker.get("sha") != tip
        or not sync_watch.SHA_RE.fullmatch(tip)
    ):
        return False
    state = state_dir()
    last = read_json(state / "last.json") or {}
    require_ci = marker.get("require_ci") != "0"
    # A deliberate hold counts for last-success, but a repeat must catch up held targets.
    return (
        last.get("status") == "ok"
        and last.get("ref") == "main"
        and sync_watch.covered_sha(last, require_ci=require_ci) == tip
        and isinstance(last.get("run_id"), str)
        and bool(last["run_id"])
        and last.get("held", []) == []
        and last == read_json(state / "last-success.json")
        and _deferrals_covered(state, last)
    )


def cmd_runner(args: argparse.Namespace) -> int:
    refuse_in_guest("start a lock-step runner")
    fd = args.lock_fd
    root = Path(args.root)
    recover_claim()
    # In the detached runner, before its first sync starts git: the trigger itself stays fast.
    reap_locks(root)
    signal.signal(
        signal.SIGTERM, lambda *_: sys.exit(143)
    )  # run finally to unlink runner.json and terminate child run
    locked = True
    try:
        while True:
            while claim_dirty():
                marker = read_json(claimed_path()) or {}
                run_root, run_ref, run_req_ci = _dirty_context(marker, root, args.ref)
                fetch_error = fetch_tip(run_root, run_ref)
                tip = git(run_root, "rev-parse", f"origin/{run_ref}") or "unknown"
                if not fetch_error and _covered_by_last_sync(marker, tip):
                    sys.stderr.write(
                        f"sync:all: skipped repeat trigger for {tip[:12]} already covered by the last sync\n"
                    )
                    claimed_path().unlink(missing_ok=True)
                    continue
                _write_runner_meta(tip, time.time_ns(), "land")
                try:
                    again = run_once(
                        run_root,
                        run_ref,
                        watch_dirty=True,
                        lock_fd=fd,
                        require_ci=run_req_ci,
                    )
                except Exception as exc:
                    again = False
                    sys.stderr.write(f"sync:all: runner error: {exc!r}\n")
                    with contextlib.suppress(Exception):
                        started = time.time_ns()
                        publish_receipt(
                            make_receipt(
                                f"{started}-error", "unknown", run_ref, "land", started, {},
                                "none", error=f"lock-step runner crashed: {exc!r}"[:500],
                            )
                        )  # fmt: skip
                finally:
                    runner_meta_path().unlink(missing_ok=True)
                if again:
                    recover_claim()
                else:
                    claimed_path().unlink(missing_ok=True)
            claimed_path().unlink(missing_ok=True)
            runner_meta_path().unlink(missing_ok=True)
            locked = False
            fcntl.flock(fd, fcntl.LOCK_UN)
            if read_dirty() is None:
                return 0
            locked = _try_lock_ex(fd)
            if not locked:
                return 0  # a newer trigger started its own runner
    finally:
        if locked:
            runner_meta_path().unlink(missing_ok=True)


# --- status and doctor -----------------------------------------------------------------------------------


class RunnerStateUnknown(OSError):
    """`runner.lock` exists or may exist but cannot be probed: callers must not report "no runner is alive"."""


def runner_active() -> bool:
    """True while a lock-step runner holds `runner.lock`; False only when the kernel says nobody holds it or the lock
    file does not exist (no sync ever started here). Any other error raises RunnerStateUnknown (fail closed)."""
    lock = state_dir(False) / "runner.lock"
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise RunnerStateUnknown(
            exc.errno, f"cannot open {lock}: {exc.strerror or exc}"
        ) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    except OSError as exc:
        raise RunnerStateUnknown(
            exc.errno, f"cannot probe {lock}: {exc.strerror or exc}"
        ) from exc
    finally:
        os.close(fd)


def runner_unknown_line(exc: OSError) -> str:
    return (
        f"cannot tell whether a lock-step runner is alive ({exc.strerror or exc}); "
        f"fix the permissions of {state_dir(False)}, then rerun"
    )


NO_SUCCESS_LINE = (
    "no successful all-target lock-step sync recorded; run `mise run sync:all`"
)


def lag_lines(root: Path, good: dict) -> list[str]:
    """Why the last all-target success is too far behind origin/main (merges or hours); empty when current."""
    lines: list[str] = []
    max_merges = int(os.environ.get("DOTFILES_LOCKSTEP_MAX_MERGES", DEFAULT_MAX_MERGES))
    max_hours = float(os.environ.get("DOTFILES_LOCKSTEP_MAX_HOURS", DEFAULT_MAX_HOURS))
    age_h = (time.time_ns() - int(good.get("finished_unix_ns", 0))) / 3.6e12
    behind = git(
        root, "rev-list", "--count", "--first-parent", f"{good.get('sha')}..origin/main"
    )
    if behind is None:
        # Fail closed: a lag that cannot be measured must not read as current.
        lines.append(
            f"cannot measure how far {str(good.get('sha'))[:12]} is behind origin/main (ref or sha unreadable)"
        )
    elif int(behind) > max_merges:
        lines.append(
            f"last all-target sync ({str(good.get('sha'))[:12]}) is {behind} merges behind origin/main (max {max_merges})"
        )
    if age_h > max_hours and behind not in (None, "0"):
        lines.append(
            f"last all-target sync is {age_h:.1f}h old and origin/main moved (max {max_hours:g}h)"
        )
    return lines


def warn_lines(root: Path, lag: list[str] | None = None) -> list[str]:
    state = state_dir(False)
    lines: list[str] = []
    held, source = held_targets()
    if held:
        lines.append(
            f"HELD {sorted(held)} via {source}; clear with `mise run sync:hold --off`"
        )
    try:
        active: bool | None = runner_active()
    except RunnerStateUnknown as exc:
        active = None
        lines.append(runner_unknown_line(exc))
    if active is False and (dirty_path().exists() or claimed_path().exists()):
        lines.append(
            "a lock-step sync is pending but no runner is alive; run `mise run sync:all`"
        )
    now = time.time()
    for key, data in pending_recreates().items():
        try:
            sessions = int(data.get("exec_sessions") or 0) + int(
                data.get("ssh_logins") or 0
            )
            since = float(data.get("since_unix") or now)
        except (TypeError, ValueError):
            sessions, since = 0, now
        if key in PENDING_KEYS.values():
            retry = "the next lock-step run retries it once no session is live"
        else:
            retry = (
                "lock-step does not retry project guests: re-run "
                "`mise run container:up --project <owner>/<repo>` once no session is live"
            )
        lines.append(
            f"recreate deferred: {key} pending {format_age(now - since)} "
            f"({sessions} live sessions at the last attempt); {retry}, "
            "or `mise run container:up --allow-active-sessions` forces it"
        )
    last = read_json(state / "last.json")
    if last and last.get("status") == "failed":
        bad = [
            n for n, r in last.get("targets", {}).items() if r.get("status") == "failed"
        ]
        lines.append(
            f"last lock-step sync for sha {str(last.get('sha'))[:12]} failed on "
            f"{', '.join(bad) or 'the dispatcher: ' + str(last.get('error', ''))} "
            f"(run {last.get('run_id')}); see `mise run sync:all --status`"
        )
    if last and last.get("status") == "skipped":
        lines.append(
            f"last lock-step sync was SKIPPED: {last.get('skipped')} (run {last.get('run_id')})"
        )
    good = read_json(state / "last-success.json")
    if not good:
        lines.append(NO_SUCCESS_LINE)
        return lines
    lines.extend(lag_lines(root, good) if lag is None else lag)
    if good.get("held"):
        lines.append(
            f"last all-target sync counted held target(s) {', '.join(good['held'])} as skipped, not synced"
        )
    return lines


def warn_last(root: Path, stream) -> None:
    if guest_signal():
        return
    for line in warn_lines(root):
        stream.write(f"sync:all: WARNING {line}\n")


def cmd_doctor(args: argparse.Namespace) -> int:
    if os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo" or os.environ.get("CI"):
        sys.stdout.write("lockstep-sync: skipped (repo scope or CI)\n")
        return 0
    if pc_without_history():
        sys.stdout.write(
            "lockstep-sync: not applicable (pc host has no lead sync history)\n"
        )
        return 0
    if guest_signal():
        sys.stdout.write(f"lockstep-sync: not applicable (guest: {GUEST_OWNER_LINE})\n")
        return 0
    # The same resolver the runner uses (state_dir), so the doctor and the runner always read one directory.
    state = state_dir(False)
    try:
        os.stat(state)
    except FileNotFoundError:
        sys.stdout.write(
            "lockstep-sync: not applicable (this host never ran sync:all)\n"
        )
        return 0
    except OSError as exc:
        sys.stderr.write(
            f"FAIL  lockstep-sync: cannot read {state} ({exc.strerror or exc})\n"
        )
        return 1
    good = read_json(state_dir(False) / "last-success.json")
    lag = lag_lines(Path(args.root), good) if good else [NO_SUCCESS_LINE]
    lines = warn_lines(Path(args.root), lag)
    # The lag FAILS the check: a sync that keeps failing must stop the doctor, not scroll by as a WARN. Not while a
    # runner is live: env:doctor runs this check inside the run, and the success that clears the lag is recorded
    # only after every target's doctor, so failing then would make every recovery run fail itself.
    try:
        active: bool | None = runner_active()
        unknown = ""
    except RunnerStateUnknown as exc:
        active, unknown = None, runner_unknown_line(exc)
    # Unknown fails closed: the doctor never reads an unprobeable runner.lock as "no runner".
    failing = (bool(lag) and active is False) or active is None
    for line in lines:
        level = "FAIL" if failing and (line in lag or line == unknown) else "WARN"
        out = sys.stderr if level == "FAIL" else sys.stdout
        out.write(f"{level}  lockstep-sync: {line}\n")
    if not lines:
        sys.stdout.write("lockstep-sync: last all-target sync is current\n")
    return 1 if failing else 0


def held_crash_loop_lines(held: dict[str, str]) -> list[str]:
    """A held container target whose guest is crash-looping, read with `docker inspect` (no exec).

    A hold skips the target, so nothing else looks at it: the Mac guest crash-looped for three days under a
    hold (#1051). Only `sync:all --status` probes (it may ssh to pc); the doctor's guest-mise-not-below-pin row
    covers each Docker host itself. An unreadable state says so instead of reading as healthy.
    """
    lines: list[str] = []
    for name in ("ctr-mac", "ctr-pc"):
        if name not in held:
            continue
        out = probe(
            [
                *docker_target(name),
                "container",
                "inspect",
                "--format",
                "{{.State.Restarting}} {{.RestartCount}} {{.State.Status}}",
                CTR_NAME,
            ]
        )
        parts = (out or "").split()
        if (
            len(parts) != 3
            or parts[0] not in ("true", "false")
            or not parts[1].isdigit()
        ):
            lines.append(
                f"held {name}: could not read the {CTR_NAME} guest's restart state (docker unreachable or no guest)"
            )
            continue
        if parts[0] == "true":
            target = name.removeprefix("ctr-")
            # The same Docker target the probe used, so the logs come from this guest, not the local default.
            logs = shlex.join([*docker_target(name), "logs", CTR_NAME])
            lines.append(
                f"held {name} is CRASH-LOOPING (status {parts[2]}, RestartCount {parts[1]}): the hold hides it; "
                f"read `{logs}`, then `mise run container:up --target {target}`"
            )
    return lines


def cmd_status(args: argparse.Namespace) -> int:
    state = state_dir(False)
    try:
        if runner_active():
            sys.stdout.write(f"RUNNING: {_format_runner_holder()}\n")
    except RunnerStateUnknown as exc:
        sys.stdout.write(f"RUNNER UNKNOWN: {runner_unknown_line(exc)}\n")
    for name in ("last", "last-success"):
        data = read_json(state / f"{name}.json")
        sys.stdout.write(f"--- {name} ---\n")
        if not data:
            sys.stdout.write("none\n")
            continue
        sys.stdout.write(
            f"{data['status']} sha={data['sha'][:12]} finished={data['finished']} trigger={data['trigger']}\n"
        )
        for t, res in data["targets"].items():
            sys.stdout.write(
                f"  {t:8s} {res['status']:7s} rc={res.get('rc')}  {verdicts(res)}\n{reason_lines(res)}"
            )
        if data.get("held"):
            sys.stdout.write(f"  held: {', '.join(data['held'])}\n")
        for w in str(data.get("ci_gate", "")).split("WARNING: ")[1:]:
            sys.stdout.write(f"  WARNING: {w.strip()}\n")
    warn_last(Path(args.root), sys.stdout)
    if not guest_signal():
        for line in held_crash_loop_lines(held_targets()[0]):
            sys.stdout.write(f"sync:all: WARNING {line}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    root_default = str(HERE.parents[2])
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.set_defaults(func=func)
        p.add_argument("--root", default=root_default)
        return p

    p = add("run", cmd_run)
    p.add_argument("--ref", default="main")
    p.add_argument(
        "--targets",
        default="",
        help="comma list; default the five base targets plus every running proj-<repo>",
    )
    p.add_argument("--trigger", default="manual")
    p.add_argument("--gate", default="none")
    p.add_argument("--ci-gate", default="not-checked (manual run)")
    p.add_argument(
        "--sha",
        default="",
        help="refuse to run unless origin/<ref> is exactly this sha",
    )
    p.add_argument(
        "--wait",
        action="store_true",
        help="wait for an active lock-step runner to release runner.lock instead of exiting 75",
    )
    p.add_argument("--lock-fd", type=int, default=None, help=argparse.SUPPRESS)
    p = add("target", cmd_target)
    p.add_argument("--build-slot", action="store_true")
    p.add_argument("--name", required=True, type=target_name)
    p.add_argument("--ref", default="main")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--pin", default="")
    p.add_argument("--sha", default="")
    p.add_argument(
        "--expect-sha",
        default="",
        help="the sha rollout-verify requires (default --sha, else origin/<ref>)",
    )
    p.add_argument("--needs-up", action="store_true")
    add("retry-image", cmd_retry_image).add_argument("--metadata", required=True)
    p = add("trigger", cmd_trigger)
    p.add_argument("--ref", default="main")
    p.add_argument("--sha", default="")
    p = add("runner", cmd_runner)
    p.add_argument("--ref", default="main")
    p.add_argument("--lock-fd", type=int, required=True)
    p = add("hold", cmd_hold)
    p.add_argument("--on", action="store_true")
    p.add_argument("--off", action="store_true")
    p.add_argument("--targets", default="")
    p.add_argument("--reason", default="")
    add("status", cmd_status)
    add("doctor", cmd_doctor)
    args = parser.parse_args(argv)
    # Releasing a hold triggers catch-up. Check before unlinking it or replacing
    # a pending main sync's marker, even when another runner already has the lock.
    releasing_hold = args.cmd == "hold" and args.off
    if releasing_hold or (args.cmd == "trigger" and not guest_signal()):
        root = Path(args.root).resolve()
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if not common or Path(common).resolve().parent != root:
            die("run sync:hold --off and sync:all --trigger from the main checkout", 2)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
