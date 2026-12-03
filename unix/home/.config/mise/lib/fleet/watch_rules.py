"""Read-only detectors for the shepherd's live screen and review queue."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from pathlib import Path

from dotfiles_py.generated.fleet_watch_event_schema import WatchEventKind as Kind

Signal = tuple[Kind, str]
_UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
_UUID_TAIL = re.compile(r"-[0-9a-f]{12}\b", re.I)
_DIGEST = re.compile(r"\b(?:sha-?256|digest|checksum)\b", re.I)
_FOOTER = re.compile(r"window ·|^\s*(?:Context \d+% left|GPT-\S+\s+·)", re.I)
_CONTEXT = {
    "codex": re.compile(r"\bContext\s+(\d{1,3})%\s+left\b", re.I),
    "antigravity": re.compile(
        r"\bctx\s+(?:[\d.]+k/~?[\d.]+k\s*\()?([0-9]{1,3})%", re.I
    ),
}
MERGED = re.compile(r"#(\d+)\s+(?:has\s+)?merged\b", re.I)
BACKGROUND = re.compile(
    r"waiting for background (?:terminal|task)|watching (?:CI|checks)", re.I
)


def context(agent: str, screen: str) -> int | None:
    pattern = _CONTEXT.get(agent)
    matches = pattern.findall(screen) if pattern else []
    return int(matches[-1]) if matches and int(matches[-1]) <= 100 else None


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
) -> list[Signal]:
    signals: list[Signal] = []
    if re.search(r"\bHook failed\b[\s\S]{0,160}?\bos error 2\b", screen, re.I):
        signals.append((Kind.HOOK_FAILED_ERR2, "Hook failed with os error 2"))
    if status == "working" and age >= 1200 and not BACKGROUND.search(screen):
        signals.append((Kind.STALL, "Working screen unchanged for 20 minutes"))
    if (
        status == "done"
        and status_age > 600
        and any(line.rstrip().endswith("?") for line in screen.splitlines())
    ):
        signals.append(
            (Kind.WAITING_ON_DECISION, "Done over 10 minutes with a question")
        )
    pct = context(agent, screen)
    if pct is not None and (
        (agent == "codex" and pct <= 15) or (agent == "antigravity" and pct >= 85)
    ):
        signals.append((Kind.CONTEXT_HIGH, "Context threshold reached"))
    if agent == "antigravity" and inputs is not None:
        for block in re.findall(
            r"<USER_REQUEST>(.*?)(?:</USER_REQUEST>|\Z)", screen, re.S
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


def queue_signals(queue: Path, reviewers: int, now: float) -> list[Signal]:
    files = {p.name: p for p in queue.iterdir() if p.name.endswith(".json")}
    claimed, unclaimed = [], []
    requests: list[Signal] = []
    recent = 0
    oldest = 0.0
    for name, path in sorted(files.items()):
        age = max(0.0, now - path.stat().st_mtime)
        if name.endswith(".result.json"):
            recent += int(age < 3600)
            continue
        base, _, who = name[:-5].partition(".claimed-")
        if base + ".result.json" in files:
            continue
        if not who:
            oldest = max(oldest, age)
            requests.append((Kind.NEW_REVIEW_REQUEST, base))
        (claimed if who else unclaimed).append(f"{name[:-5]} {int(age // 60)}m")
    signals = [
        (
            Kind.REVIEW_QUEUE,
            f"unclaimed={unclaimed} claimed={claimed} reviewers={reviewers} results/hour={recent}",
        )
    ]
    signals.extend(requests)
    if oldest >= 1800 or len(unclaimed) + len(claimed) > 3 * reviewers:
        signals.append(
            (Kind.REVIEW_QUEUE_SLO_BREACH, "Review queue exceeds age or depth target")
        )
    return signals
