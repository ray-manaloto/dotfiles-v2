"""Read-only detectors for the shepherd's live screen and review queue."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path

from dotfiles_py.generated.fleet_watch_event_schema import WatchEventKind as Kind
from fleet.tab_health import (
    AGY_WATCHER_CONTEXT_USED,
    CODEX_CONTEXT_LEFT,
    HOOK_FAILURE,
    context,
)
from fleet.watch_queue_files import REQUEST, queue_entries

Signal = tuple[Kind, str]
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
_UUID_TAIL = re.compile(r"-[0-9a-f]{12}\b", re.I)
_DIGEST = re.compile(r"\b(?:sha-?256|digest|checksum)\b", re.I)
_FOOTER = re.compile(
    r"window ·|^\s*(?:Context \d+% left|GPT-\S+\s+·)|\| ctx \d|[▓░]{8} \d+%", re.I
)
MERGED = re.compile(
    r"^[ \t]*(?:[•●][ \t]*)?(?:PR[ \t]+)?#(\d+)[ \t]+(?:has[ \t]+)?"
    r"merged(?:[ \t]+and[ \t]+landed)?[.!]?[ \t]*$",
    re.I | re.M,
)
LANDING = re.compile(
    r"(?:[•●]\s*)?(?:PR\s+)?(?:#(\d+)\s+)?merged and landed[.!]?", re.I
)
BACKGROUND = re.compile(
    r"^[ \t]*(?:[•●⎿✻][ \t]*)?(?:waiting for background (?:terminal|task)|"
    r"watching (?:CI|checks)|running (?:mise run (?:py:test|pr:ship-gates)|pytest|ctest|hk check))\b",
    re.M | re.I,
)
_QUESTION = re.compile(
    r"(?:Do you want to (?:proceed|allow this (?:command|action|edit|tool))|"
    r"Would you like to run the following command|Accept this file edit|"
    r"Do you trust (?:the contents of this project|this (?:project|folder|workspace))|"
    r"Allow this (?:command|action|edit|tool)|Run this command)\?"
)
_ALLOW = re.compile(
    r"(?:[❯>]\s*)?(?:\d+\.\s*)?(?:Allow once|Yes, allow once|Requesting permission)"
)
_APPROVAL = re.compile(
    r"┃ [\w-]+: .{1,120} (needs approval for (?:Read|Write|Edit|Bash|Shell))"
)
_LIMIT = re.compile(r"(?:Out of AI credits|Quota limit reached) +\([^)]+\)")
_CLOSE = re.compile(r"Keyboard: ↑/↓ Navigate +enter Select +esc Close")
_AGY_PROMPT_KEYS = re.compile(r"↑/↓ Navigate · tab Amend\b.*")
_CODEX_LIMIT = re.compile(r"■ You['\u2019]ve hit your usage limit\b.*")
_CODEX_MODEL_MENU = re.compile(r"Switch to \S+ for lower credit usage\?")
_GUARD = re.compile(r"(?:[└⎿⚠] *)?dcg unavailable: guard fails closed(?:;|$)")
_TRUST = "└ plugin contents changed; hook approval required"
_DEPRECATED = re.compile(
    r"^[ \t]*(?:⚠ *)?`?-c/--config`? is deprecated for `?model_reasoning_effort\b", re.M
)
_STOP = re.compile(
    r"^[ \t]*■ (?:Your|This|The) request (?:was|has been) flagged for (?:possible |potential )?"
    r"(?:cybersecurity risk|violating (?:our |OpenAI['\u2019]s )?usage polic(?:y|ies))\b",
    re.M | re.I,
)


def codex_limits(tail: list[str]) -> list[Signal]:
    """Report a usage limit that is still the last thing Codex said, and its menu."""
    limits: list[Signal] = []
    notice = max(
        (i for i, s in enumerate(tail) if _CODEX_LIMIT.fullmatch(s)), default=-1
    )
    after = tail[notice + 1 :]
    # Codex marks its output with a bullet, except that a failed hook can still
    # report after the turn ended. One row with a caret is the composer or a
    # menu choice. A second one is a message that the user sent since.
    resumed = (
        any(
            s.startswith(("■ ", "• ", "◦ ")) and not HOOK_FAILURE.match(s)
            for s in after
        )
        or sum(s.startswith("›") for s in after) > 1
    )
    if notice >= 0 and not resumed:
        limits.append((Kind.USAGE_LIMIT, "Codex usage limit reached"))
    if (
        tail
        and tail[-1].startswith("enter select")
        and any(_CODEX_MODEL_MENU.fullmatch(s) for s in tail)
    ):
        limits.append((Kind.QUOTA_MENU, "Codex model menu open"))
    return limits


def dialogs(agent: str, status: str | None, screen: str) -> list[Signal]:
    """Use the live tail for dialogs. Never copy a command, file or free-form label."""
    tail = [
        s
        for line in screen.splitlines()
        if (s := line.strip()) and not s.startswith("[hc] incomplete:")
    ][-28:]
    if agent == "antigravity" and tail:
        if context(agent, tail[-1]) is not None:
            tail.pop()
        # Herdr can still call this tab working or failed after a quota message.
        # Its footer can wrap or lack a context value, so allow a few rows below.
        panel = []
        for i in range(len(tail) - 1, max(-1, len(tail) - 7), -1):
            line = tail[i]
            if line.startswith(("●", "○", ">", "┃")):
                panel = tail[: i + 1]  # Keep the approval box, omit the footer.
                break
            if _CLOSE.fullmatch(line) and any(_LIMIT.fullmatch(s) for s in tail[:i]):
                return [(Kind.QUOTA_MENU, "Antigravity limit menu open")]
            if _AGY_PROMPT_KEYS.fullmatch(line):
                question = next(
                    (s for s in reversed(tail[:i]) if _QUESTION.fullmatch(s)),
                    "Requesting permission",
                )
                return [(Kind.PERMISSION_REQUEST, question)]
        control = "┃ ctrl+k approve · alt+j manage"
        for i, line in enumerate(panel):
            if line == control and all(
                s.startswith(("┃", "─", "● ", "> Auto mode")) for s in panel[i + 1 :]
            ):
                for header in reversed(panel[:i]):
                    if request := _APPROVAL.fullmatch(header):
                        return [(Kind.PERMISSION_REQUEST, request[1])]
    if agent == "codex" and (limits := codex_limits(tail)):
        return limits
    if agent == "codex" and _STOP.search("\n".join(tail)):
        return [(Kind.CONTENT_CHECK_STOP, "OpenAI content check stopped the request")]
    if status == "blocked":
        for line in reversed(tail):
            if _QUESTION.fullmatch(line):
                return [(Kind.PERMISSION_REQUEST, line)]
        if any(_ALLOW.fullmatch(s) for s in tail):
            return [(Kind.PERMISSION_REQUEST, "Requesting permission")]
        return [(Kind.WAITING_ON_DECISION, "Waiting for input")]
    return []


def diagnostics(agent: str, recent: str) -> list[Signal]:
    """Recognize harness reports in recent output, once per kind and tab."""
    found: dict[Kind, str] = {}
    if agent == "codex" and _DEPRECATED.search(recent):
        found[Kind.CODEX_CONFIG_DEPRECATED] = (
            "-c/--config is deprecated for model_reasoning_effort"
        )
    if agent == "antigravity" and re.search(
        r"^[ \t]*(?:⎿[ \t]+)?⚠ Statusline error:?[ \t]*$", recent, re.M | re.I
    ):
        found[Kind.STATUSLINE_ERROR] = "Statusline error"
    claude = agent in {"claude", "claude-code"}
    rows = [s.strip() for s in recent.splitlines()]
    for i, row in enumerate(rows):
        # Claude transcripts sometimes reproduce the entire output of another tool.
        if claude and not row.startswith("⎿"):
            continue
        if _GUARD.match(row):
            found[Kind.GUARD_UNAVAILABLE] = "dcg unavailable: guard fails closed"
        elif row == _TRUST and agent == "codex":
            found[Kind.HOOK_APPROVAL_REQUIRED] = (
                "Plugin contents changed, hook approval required"
            )
        elif re.fullmatch(r"└ hook exited with code [1-9]\d*", row):
            found[Kind.HOOK_FAILED] = "Hook failed"
        elif (hook := HOOK_FAILURE.match(row)) and (
            hook[0] == row or row.startswith(hook[0] + ":")
        ):
            detail = (
                rows[i + 1] if i + 1 < len(rows) and rows[i + 1].startswith("└") else ""
            )
            if detail == _TRUST or _GUARD.match(detail):
                # The detail row names the specific action, suppress the generic alert.
                continue
            if re.search(r"\bos error 2\b", row + " " + detail, re.I):
                found[Kind.HOOK_FAILED_ERR2] = "Hook failed with os error 2"
            elif hook[0] != "Hook failed" or detail:
                found[Kind.HOOK_FAILED] = "Hook failed"
    return list(found.items())


def elapsed_screen(history: dict, key: tuple, screen: str, now: float) -> float:
    body = "\n".join(line for line in screen.splitlines() if not _FOOTER.search(line))
    digest = hashlib.sha256(body.encode()).digest()
    previous, since = history.get(key, (None, now))
    if previous != digest:
        since = now
    history[key] = digest, since
    return now - since


def screen_signals(
    agent: str,
    status: str | None,
    screen: str,
    age: float,
    status_age: float,
    inputs: str | None,
    commit_exists: Callable[[str], bool | None],
    pr_state: Callable[[int], str | None],
    recent: str | None = None,
) -> list[Signal]:
    signals = dialogs(agent, status, screen)
    signals.extend(diagnostics(agent, recent + "\n" + screen if recent else screen))
    if (
        status == "working"
        and age >= 1200
        and not BACKGROUND.search("\n".join(screen.rstrip().splitlines()[-6:]))
    ):
        signals.append((Kind.STALL, "Working screen unchanged for 20 minutes"))
    if status == "done" and status_age > 600:
        if any(line.rstrip().endswith("?") for line in screen.splitlines()):
            signals.append(
                (Kind.WAITING_ON_DECISION, "Done over 10 minutes with a question")
            )
        else:
            signals.append((Kind.RESULT_UNCOLLECTED, "Done over 10 minutes"))
    pct = context(agent, screen)
    if pct is not None and (
        (agent == "codex" and pct <= CODEX_CONTEXT_LEFT)
        or (agent != "codex" and pct >= AGY_WATCHER_CONTEXT_USED)
    ):
        signals.append((Kind.CONTEXT_HIGH, "Context threshold reached"))
    if agent == "antigravity" and inputs:
        for block in re.findall(
            r"<USER_REQUEST>((?:(?!<USER_REQUEST>).)*?)</USER_REQUEST>", screen, re.S
        ):
            if (request := " ".join(block.split())) and request not in inputs:
                signals.append(
                    (
                        Kind.FABRICATED_INPUT,
                        "Displayed request absent from the active CLI input log",
                    )
                )
                break
    prose = "\n".join(
        _UUID_TAIL.sub("", _UUID.sub("", line))
        for line in screen.splitlines()
        if not _FOOTER.search(line) and not _DIGEST.search(line)
    )
    for value in sorted(set(re.findall(r"\b[0-9a-fA-F]{7,40}\b", prose))):
        if not value.isdecimal() and commit_exists(value) is False:
            signals.append((Kind.UNKNOWN_SHA, value))
    for number in sorted({int(n) for n in MERGED.findall(screen)}):
        if (state := pr_state(number)) in {"OPEN", "CLOSED"}:
            signals.append((Kind.FALSE_CLAIM, f"#{number} is {state}"))
    return signals


def green(pr: dict) -> bool:
    checks = pr["statusCheckRollup"] or []
    return (
        bool(checks)
        and all(
            (
                c.get("status") == "COMPLETED"
                and c.get("conclusion") in {"SUCCESS", "NEUTRAL", "SKIPPED"}
            )
            or c.get("state") == "SUCCESS"
            for c in checks
        )
        and not pr["isDraft"]
        and pr["mergeStateStatus"] == "CLEAN"
        and pr["headRefName"].startswith("wt/")
    )


Idle = dict[str, tuple[str, int]]


def queue_signals(
    queue: Path, reviewers: int, now: float, idle: Idle | None = None
) -> list[Signal]:
    queue.stat()  # Distinguish an absent host queue from a failed listing below.
    return read_queue(lambda: queue_entries(queue), reviewers, now, idle)


def read_queue(
    read: Callable[[], dict[str, tuple[int, int, str]]],
    reviewers: int | None,
    now: float,
    idle: Idle | None = None,
) -> list[Signal]:
    """Claims rename entries. Compare two listings of this queue before reporting."""
    for _attempt in range(3):
        try:
            files = read()
            if files == read():
                break
        except FileNotFoundError:
            continue
    else:
        raise OSError("Review queue changed during collection")
    claimed, unclaimed = [], []
    seen = set()
    completed: dict[str, str] = {}
    requests: list[Signal] = []
    recent = 0
    oldest = 0.0
    # Compare request times, even for a newer claimed or completed head. A
    # slow result for an older head never supersedes a newer request.
    newest: dict[str, int] = {}
    for name, (_, modified, _) in files.items():
        if match := REQUEST.fullmatch(name[:-5].partition(".claimed-")[0]):
            newest[match[1]] = max(newest.get(match[1], 0), modified)
    for name, (_inode, mtime_ns, tab) in sorted(files.items()):
        age = max(0.0, now - mtime_ns / 1e9)
        if name.endswith(".result.json"):
            recent += int(age < 3600)
            continue
        base, _, who = name[:-5].partition(".claimed-")
        if result := files.get(base + ".result.json"):
            if base in completed:
                if completed[base] != tab:
                    raise OSError("Conflicting requesters in review queue")
                continue
            completed[base] = tab
            if tab and idle and tab in idle:
                address, since = idle[tab]
                if since * 1_000_000 < result[1] <= now * 1e9:
                    requests.append((Kind.REVIEW_RESULT_UNREAD, f"{base} {address}"))
            continue
        match = REQUEST.fullmatch(base)
        if match and newest[match[1]] > mtime_ns:
            continue
        if base in seen:
            raise OSError("Conflicting claims in review queue")
        seen.add(base)
        if not who:
            oldest = max(oldest, age)
            requests.append((Kind.NEW_REVIEW_REQUEST, base))
            if age >= 1800:
                requests.append((Kind.REVIEW_UNCLAIMED, base))
        (claimed if who else unclaimed).append(f"{name[:-5]} {int(age // 60)}m")
    signals = [
        (
            Kind.REVIEW_QUEUE,
            f"unclaimed={unclaimed} claimed={claimed} reviewers={reviewers if reviewers is not None else 'unknown'} results/hour={recent}",
        )
    ]
    signals.extend(requests)
    if oldest >= 1800 or (
        reviewers is not None and len(unclaimed) + len(claimed) > 3 * reviewers
    ):
        signals.append(
            (Kind.REVIEW_QUEUE_SLO_BREACH, "Review queue exceeds age or depth target")
        )
    return signals
