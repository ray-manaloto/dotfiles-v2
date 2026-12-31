"""Collect a read-only shepherd snapshot. Keep screen text only in memory."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import cache
from pathlib import Path

from dotfiles_py.generated.common.envelope_schema import (
    CommonErrorCode,
    CommonReturnCode,
    ErrorEntry,
    ReturnEntry,
)
from dotfiles_py.generated.fleet_watch_event_schema import FleetWatchEvent
from dotfiles_py.generated.fleet_watch_event_schema import WatchEventKind as Kind
from dotfiles_py.generated.fleet_watch_snapshot_schema import (
    FleetWatchSnapshot,
    WatchTab,
)
from dotfiles_py.time_ns import now_ns_pair
from fleet import core, watch_still
from fleet.tab_health import HARNESSES, context
from fleet.watch_queue_files import review_queue
from fleet.watch_queues import guest_queues, idle_requesters
from fleet.watch_rules import (
    LANDING,
    elapsed_screen,
    green,
    queue_signals,
    screen_signals,
)
from herdr_roll.adapters import claude_record_for_tree
from herdr_roll.graph import build_terminal
from herdr_roll.herdr import LiveClient, hc_read, inspect_agy_cli_log

PR_FIELDS = "number,headRefName,headRefOid,state,mergeStateStatus,isDraft,statusCheckRollup,isCrossRepository"
WATCHED = HARNESSES.keys() | {"opencode", "zcode"}


def tab_status(row, info):
    """Resolve both the flat hc ls row and the latest hc get status."""
    status = info.get("status") or row.get("status")
    agent = row.get("agent")
    if isinstance(status, dict):
        agent = status.get("app") or status.get("agent") or agent
        status = status.get("state")
    return agent, status


def output(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=True,
    ).stdout.strip()


def common_git_directory(marker: Path) -> Path | None:
    """Resolve an ordinary Git directory or a linked checkout's gitfile."""
    directory = marker
    with suppress(FileNotFoundError, NotADirectoryError):
        if stat.S_ISREG(marker.stat().st_mode):
            prefix = b"gitdir: "
            pointer = marker.read_bytes().rstrip(b"\r\n")
            if not pointer.startswith(prefix):
                return None
            directory = marker.parent / os.fsdecode(pointer[len(prefix) :])
        if not stat.S_ISREG((directory / "HEAD").stat().st_mode):
            return None
        with suppress(FileNotFoundError):
            common = (directory / "commondir").read_bytes().rstrip(b"\r\n")
            directory = directory / os.fsdecode(common)
        if stat.S_ISDIR((directory / "objects").stat().st_mode):
            return directory.resolve(strict=True)
    return None


def valid_pr_identity(row) -> bool:
    return (
        isinstance(row, dict)
        and type(row.get("number")) is int
        and row["number"] > 0
        and isinstance(row.get("headRefOid"), str)
        and bool(re.fullmatch(r"[a-fA-F0-9]{7,40}", row["headRefOid"]))
        and isinstance(row.get("isCrossRepository"), bool)
    )


def agy_inputs(live, term) -> str | None:
    proof = inspect_agy_cli_log(
        live.tree(term.address), term.session_id, fg_argv=term.fg_argv
    )
    if (
        not proof.pid_matched
        or not proof.log_path
        or not term.session_id
        or not proof.conversation_matched
    ):
        return None
    with Path(proof.log_path).open(errors="replace") as stream:
        lines = (
            line.partition("HandleUserInput")[2]
            for line in stream
            if "HandleUserInput" in line
        )
        return (
            " ".join(" ".join(lines).replace(r"\n", " ").replace(r"\"", '"').split())
            or None
        )


class Sources:
    """Keep expensive metadata for one reconciliation interval."""

    def __init__(self, live=None):
        self.live = live if live is not None else LiveClient()
        self.command = cache(output)
        self.screens: dict[str, str] = {}
        self.recent: dict[str, str] = {}
        self.terminal = cache(lambda address: build_terminal(self.live, address, None))
        self.claude_name = cache(self._claude_name)

    @classmethod
    def local(cls):
        return cls(LiveClient(local_only=True))

    @property
    def inventory_valid(self) -> bool:
        return self.live.listed and self.live.inventory_valid

    def _claude_name(self, address):
        term = self.terminal(address)
        record = claude_record_for_tree(term.fg_pid, self.live.tree(address))
        return (record or {}).get("name")

    def screen(self, address):
        if address not in self.screens:
            self.screens[address] = hc_read(address)
        return self.screens[address]

    def read_screens(self, selected):
        """Bound concurrent readers as in LiveClient. Keep both views of each tab separate."""

        def read(address):
            screen = self.screen(address)
            if screen and selected[address][0] in {"codex", "antigravity"}:
                self.recent[address] = hc_read(address, lines=160)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(read, selected))


def collect(
    history: dict,
    sources: Sources | None = None,
    changed: set[str] | None = None,
    *,
    scheduled_host: core.FleetHost | None = None,
) -> FleetWatchSnapshot:
    stamp, ns = now_ns_pair()
    now = ns / 1e9
    sources = sources or (Sources.local() if scheduled_host else Sources())
    live = sources.live
    command = sources.command
    errors: list[ErrorEntry] = []
    events: list[FleetWatchEvent] = []
    tabs: list[WatchTab] = []
    active: set[tuple] = set()
    waiters: dict[int, list[str]] = {}

    def error(message: str, address: str | None = None) -> None:
        if address is not None:
            if scheduled_host and not re.fullmatch(r"t[a-z0-9]+", address):
                address = "unknown tab"
            message += f" for {address}"
        errors.append(
            ErrorEntry(code=CommonErrorCode.ERR_SUBPROCESS_FAILED, message=message)
        )

    def emit(kind: Kind, subject: str, message: str) -> None:
        events.append(
            FleetWatchEvent(
                timestamp=stamp, kind=kind, subject=subject, message=message
            )
        )

    @cache
    def pr_state(number: int) -> str | None:
        try:
            state = output(
                "gh", "pr", "view", str(number), "--json", "state", "-q", ".state"
            )
            if state not in {"OPEN", "CLOSED", "MERGED"}:
                error(f"Invalid state for PR #{number}")
                return None
            return state
        except (OSError, subprocess.SubprocessError):
            error(f"Could not resolve PR #{number}")
            return None

    def snapshot() -> FleetWatchSnapshot:
        return FleetWatchSnapshot(
            timestamp=stamp,
            timestamp_unix_ns=ns,
            tabs=tabs,
            events=events,
            errors=errors,
            returns=[
                ReturnEntry(
                    code=CommonReturnCode.RET_PARTIAL
                    if errors
                    else CommonReturnCode.RET_OK
                )
            ],
        )

    if not sources.inventory_valid:
        error("hc ls unavailable or malformed")
        return snapshot()
    open_prs_complete = True
    try:
        prs = (
            []
            if scheduled_host
            else json.loads(
                command(
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "open",
                    "--limit",
                    "1000",
                    "--json",
                    PR_FIELDS,
                )
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        error("Open PR inventory unavailable")
        open_prs_complete = False
        prs = []
    required = set(PR_FIELDS.split(","))
    if not isinstance(prs, list) or not all(
        valid_pr_identity(pr)
        and required <= pr.keys()
        and pr["state"] == "OPEN"
        and isinstance(pr["isDraft"], bool)
        and isinstance(pr["mergeStateStatus"], str)
        and isinstance(pr["headRefName"], str)
        and isinstance(pr["statusCheckRollup"], list)
        and all(isinstance(check, dict) for check in pr["statusCheckRollup"])
        for pr in prs
    ):
        error("Malformed open PR inventory")
        open_prs_complete = False
        prs = []
    if len(prs) == 1000:
        error("Open PR inventory reached the 1000-row limit")
        open_prs_complete = False
    branches = defaultdict(list)
    for candidate in prs:
        if not candidate["isCrossRepository"]:
            branches[candidate["headRefName"]].append(candidate)
    try:
        repo = (
            None
            if scheduled_host
            else command(
                "git", "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
        )
    except (OSError, subprocess.SubprocessError):
        repo = None
        error("Watcher Git repository unavailable")

    @cache
    def sibling_repos() -> tuple[set[str], bool]:
        if repo is None:
            return set(), False
        parent = Path(repo).parent.parent
        directories = set()
        complete = True
        try:
            children = list(parent.iterdir())
        except OSError as exc:
            error(f"Sibling checkout inventory unavailable: {exc}")
            return set(), False
        for child in children:
            marker = child / ".git"
            try:
                common = common_git_directory(marker)
            except (OSError, ValueError) as exc:
                error(f"Git directory unavailable for {marker.parent}: {exc}")
                complete = False
                continue
            if common is not None:
                directories.add(str(common))
        return directories, complete

    @cache
    def in_repo(value: str, directory: str) -> bool | None:
        try:
            command(
                "git",
                f"--git-dir={directory}",
                "rev-parse",
                "--verify",
                "--quiet",
                value + "^{commit}",
            )
            return True
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1 and not exc.stderr:
                return False
            if "ambiguous" not in (exc.stderr or ""):
                error(f"Git object lookup failed for {value} in {directory}")
            return None
        except (OSError, subprocess.TimeoutExpired):
            error(f"Git object lookup unavailable for {value} in {directory}")
            return None

    selected = {}
    for address, row in live.terminals.items():
        if changed is not None and address not in changed:
            continue
        if scheduled_host and not live.info.get(address):
            error("Tab metadata unavailable", address)
        agent, status = tab_status(row, live.info.get(address, {}))
        if not isinstance(agent, str) or agent not in WATCHED:
            continue
        if status is not None and not isinstance(status, str):
            error("Malformed status", address)
            status = None
        selected[address] = agent, status
    if changed is None:
        sources.read_screens(selected)

    reviewers = 0
    for address, (agent, status) in selected.items():
        row = live.terminals[address]
        info = live.info.get(address, {})
        name = row.get("name") or info.get("name")
        if not isinstance(name, str) or not name:
            name = (row.get("where") or "").rsplit(" / ", 1)[-1] or address
        reviewers += int(
            agent == "antigravity" and name.startswith("agy-prepush-reviewer")
        )
        local = "/" not in address
        term = sources.terminal(address) if local else None
        session = term.session_id if term else None
        if local and term and agent in {"claude", "claude-code"}:
            session = sources.claude_name(address)
        cwd = term.cwd if term else row.get("cwd")
        exists = Path(cwd).is_dir() if cwd and local else None
        if exists is False:
            emit(Kind.CWD_GONE, address, "Working directory disappeared")
        screen = sources.screen(address)
        key: tuple = (address, session, status)
        if scheduled_host:
            # Include the foreground process so a replacement at this address
            # cannot inherit the previous session's unchanged-screen age.
            identity = json.dumps([*key, agent, term.fg_pid if term else None])
            key = (hashlib.sha256(identity.encode()).hexdigest(),)
        if screen:
            active.add(key)
            if changed is None and sources.recent.get(address) == "":
                error("Recent output unavailable", address)
        else:
            error("Screen unavailable", address)
        clock = ns // 10**9 if scheduled_host else time.monotonic()
        age = elapsed_screen(history, key, screen, clock) if screen else 0
        since = info.get("status_ms")
        if since is not None and (type(since) is not int or since < 0):
            error("Invalid status time", address)
            since = None
        status_age = max(0, now - since / 1000) if since else age
        head = branch = local_repo = None
        ours = False
        if exists and not scheduled_host:
            try:
                head = command("git", "rev-parse", "HEAD", cwd=cwd)
                local_repo = command(
                    "git",
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                    cwd=cwd,
                )
                ours = local_repo == repo
                branch = command("git", "branch", "--show-current", cwd=cwd)
            except (subprocess.SubprocessError, OSError):
                pass
        candidates = branches.get(branch, []) if ours else []
        pr = candidates[0] if len(candidates) == 1 else None
        if len(candidates) > 1:
            error(f"Multiple open PRs for {branch} at {address}")
        if (
            open_prs_complete
            and ours
            and branch
            and branch.startswith("wt/")
            and not candidates
        ):
            try:
                previous = json.loads(
                    command(
                        "gh",
                        "pr",
                        "list",
                        "--head",
                        branch,
                        "--state",
                        "merged",
                        "--limit",
                        "1000",
                        "--json",
                        "number,headRefOid,isCrossRepository",
                    )
                )
                if not isinstance(previous, list) or not all(
                    valid_pr_identity(row) for row in previous
                ):
                    raise ValueError("Malformed merged PR inventory")
                pr = next(
                    (
                        p
                        for p in previous
                        if not p["isCrossRepository"] and p["headRefOid"] == head
                    ),
                    None,
                )
                if pr is None and len(previous) == 1000:
                    error(
                        f"Merged PR inventory reached the 1000-row limit for {address}"
                    )
                if pr and any(
                    (match := LANDING.fullmatch(line.strip()))
                    and match[1] in {None, str(pr["number"])}
                    for line in screen.splitlines()
                ):
                    emit(
                        Kind.LANDED,
                        address,
                        f"Landing reported for merged #{pr['number']} at the worktree HEAD",
                    )
            except (ValueError, OSError, subprocess.SubprocessError):
                error(f"Merged PR lookup unavailable for {address}")
        if ours:
            for number in re.findall(
                r"\bwait(?:s|ing)?\s+(?:on|for)\s+(?:PR\s*)?#(\d+)", screen, re.I
            ):
                waiters.setdefault(int(number), []).append(address)

        def commit_exists(value: str, head=head, local_repo=local_repo) -> bool | None:
            if not head or not local_repo:
                return None
            local_result = in_repo(value, local_repo)
            if local_result is not False:
                return local_result
            siblings, complete = sibling_repos()
            uncertain = not complete
            for sibling in siblings:
                result = in_repo(value, sibling)
                if result:
                    return True
                uncertain |= result is None
            return None if uncertain else False

        inputs = None
        if (
            not scheduled_host
            and term
            and agent == "antigravity"
            and "<USER_REQUEST>" in screen
        ):
            with suppress(OSError):
                inputs = agy_inputs(live, term)
            if inputs is None:
                error(f"Input log unavailable for {address}")
        for kind, detail in screen_signals(
            agent,
            status,
            screen,
            age,
            status_age,
            inputs,
            commit_exists,
            pr_state if ours else lambda _: None,
            recent=sources.recent.get(address),
        ):
            emit(kind, address, detail)
        tabs.append(
            WatchTab(
                address=address,
                name=name,
                agent=agent,
                status=status,
                session=session,
                context_percent=context(agent, screen),
                wait_seconds=max(0, ns - since * 1_000_000) // 10**9 if since else None,
                cwd=cwd,
                cwd_exists=exists,
                head=head,
                pr=pr["number"] if pr else None,
                pr_head=pr["headRefOid"] if pr else None,
            )
        )
    for key in history.keys() - active:
        if changed is None or key[0] in changed:
            del history[key]
    for pr in prs if changed is None else ():
        if not pr["isCrossRepository"] and green(pr):
            owners = [t for t in tabs if t.pr == pr["number"]]
            behind = [t.address for t in owners if t.head != pr["headRefOid"]]
            emit(
                Kind.MERGEABLE_NOW,
                f"#{pr['number']}",
                f"worktrees={[t.address for t in owners]} waiting={waiters.get(pr['number'], [])} differing_heads={behind}",
            )
    if changed is None:
        host = scheduled_host
        if host is None:
            try:
                host = core.detect_local_host(core.default_runner)
            except core.HostProbeError:
                error("Could not identify host for review queues")
        idle = idle_requesters(tabs, live.info, host)
        try:
            for kind, detail in queue_signals(
                review_queue(), reviewers, now, idle.get("")
            ):
                emit(kind, "reviewers", detail)
        except FileNotFoundError:
            if not scheduled_host:
                error("Review queue unavailable")
        except OSError as exc:
            error(
                "Local review queue unavailable"
                if scheduled_host
                else f"Review queue unavailable: {exc}"
            )
        guest_queues(now, emit, error, host, idle, scheduled_host is not None)
        if scheduled_host:
            watch_still.findings(tabs, scheduled_host, now, command, emit, error)
            return snapshot()
        inbox = Path.home() / ".local/state/dotfiles-v2/agent-inbox"
        for path in sorted(inbox.glob("*/*.md")):
            emit(Kind.DELIVERY_DEFERRED, path.parent.name, path.name)
    return snapshot()


def main(
    once: bool,
    follow_mode: bool = False,
    scheduled: bool = False,
    check: bool = False,
    listen: bool = False,
    listen_pc: bool = False,
    listen_confirmed: bool = False,
) -> int:
    service = (scheduled, check, listen, listen_pc, listen_confirmed)
    if sum((once, follow_mode, *service)) > 1:
        sys.stderr.write(
            "Choose one of --once, --follow, --scheduled, --check, --listen, "
            "--listen-pc or --listen-confirmed\n"
        )
        return 2
    if any(service):
        from fleet.watch_run import run

        return run(check=check, listen=listen, pc=listen_pc, confirm=listen_confirmed)
    if once:
        snapshot = collect({})
        sys.stdout.write(snapshot.model_dump_json() + "\n")
        return 2 if snapshot.errors else 0
    from fleet.watch_stream import follow

    return follow()
