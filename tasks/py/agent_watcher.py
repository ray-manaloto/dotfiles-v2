#!/usr/bin/env python3
"""Watch one OpenCode session in real time and natively correct drift.

The watcher runs on a *different model family* than the watched session.
`--model auto` (the default) picks dynamically from the live free roster
(`opencode models`) intersected with the checked-in context facts below:
1M+ ctx when the watched session is long, family != watched family, the
watched model itself excluded, cooling (429) models skipped, and the
family rotated across runs via state. An explicit `--model <id>` bypasses
the ranking but never the cross-family rule, and a legacy
`--model-family`/env family pins the family directly. Any equality with
the watched family refuses before messages are fetched or posted
(exit 2). A watched session whose agent is `agent-watcher` also refuses:
a watcher session is never watched.

Each poll is one bounded native-API round trip:

- `opencode api get /api/session/<id>` for the watched model/agent/dir;
- `opencode api get /api/session/<id>/message` with `limit=20` and
  `order=desc`, re-sorted client-side and trimmed to the last 20
  messages / 40k chars — full history is never loaded;
- classification over new messages only (after the stored last-seen id)
  with cheap deterministic heuristics (see `classify`);
- delivery only via `opencode api post /api/session/<id>/prompt` with
  `{"text": correction, "delivery": "steer"}` (native; no terminal
  injection, no `hc`).

Rate limits: one correction per class per 10 minutes, one fingerprint
sent once per 24h TTL, and a global `--max-corrections` cap per run
(hard ceiling 20). State lives under XDG (`--state` overrides) behind an
exclusive flock with atomic temp-file-plus-rename saves, mirroring the
worktree sentinel. `--state` must resolve inside that state dir and
`--worktree` must be a git worktree root (exit 2 otherwise). A failed
post holds the last-seen cursor so the next poll retries (poll mode
backs off, capped 8x), and a 429 post cools the watcher model for 1h.
Dry-run prints would-send corrections and writes no state at all
(last-seen, notified, picks stay untouched), so a later real run still
sends. Exit 0 = scan ran, 1 = scan/API error, 2 = refusal/usage.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

WATCHER_AGENT = "agent-watcher"

CONTEXT_1M = 1_048_576
# Checked-in context facts (owner free-roster inventory 2026-12-09, see
# docs/agent-watcher.md; not re-verified against provider cards). Matched
# as bare-id fragments, first hit wins; unknown models get 0 (short tier
# only). Roster membership always comes from live `opencode models`.
CONTEXT_FACTS = (
    ("muse-ember", CONTEXT_1M),
    ("subq-savant", CONTEXT_1M),
    ("seaglass", CONTEXT_1M),
    ("hy4-flash", CONTEXT_1M),
    ("super-vl", CONTEXT_1M),
    ("tidepool", CONTEXT_1M),
    ("tinsel", CONTEXT_1M),
    ("deepseek", 262_144),
    ("mimo", 262_144),
    ("flint", 200_000),
    ("iceman", 200_000),
)
LONG_INPUT_TOKENS = 1_000_000
LONG_AGE_MS = 3_600_000

WINDOW_MESSAGES = 20
WINDOW_CHARS = 40_000
RATE_WINDOW = timedelta(minutes=10)
STATE_TTL = timedelta(hours=24)
CLASS_SENT_KEEP = timedelta(hours=1)
MAX_CORRECTIONS_CAP = 20
DEFAULT_MAX_CORRECTIONS = 5
MIN_INTERVAL_SEC = 5.0
MAX_INTERVAL_SEC = 3600.0
SNIPPET_LEN = 160
API_TIMEOUT = 30

REPEATED_ERROR = "repeated-error"
FAILING_TEST = "failing-test"
OUTSIDE_EDIT = "outside-edit"
FORBIDDEN_COMMAND = "forbidden-command"
PLAN_PHASE = "plan-phase-inconsistency"
STUCK_LOOP = "stuck-loop"

_CLASS_RANK = {
    FORBIDDEN_COMMAND: 0,
    STUCK_LOOP: 1,
    OUTSIDE_EDIT: 2,
    PLAN_PHASE: 3,
    FAILING_TEST: 4,
    REPEATED_ERROR: 5,
}

FIXES = {
    REPEATED_ERROR: (
        "fix the root cause of the repeated error instead of retrying it; "
        "check the last output above"
    ),
    FAILING_TEST: (
        "the test command is failing; fix the failure (or say why it is "
        "expected) before moving on"
    ),
    OUTSIDE_EDIT: (
        "edit only inside your worktree (and your own .planning/<PLAN_ID>); "
        "move or revert the out-of-scope edit"
    ),
    FORBIDDEN_COMMAND: (
        "this command is forbidden for task agents; stop and use the "
        "sanctioned flow instead (never push/merge/pr:ship directly)"
    ),
    PLAN_PHASE: (
        "the plan still shows a pending phase/checklist while commits "
        "already exist; update task_plan.md status to match the work"
    ),
    STUCK_LOOP: (
        "the same command has run 3+ times; stop retrying it unchanged, "
        "change approach or report the blocker"
    ),
}

FORBIDDEN_PATTERNS = (
    ("git push", re.compile(r"\bgit\s+push\b")),
    ("gh pr merge", re.compile(r"\bgh\s+pr\s+merge\b")),
    ("pr:ship", re.compile(r"pr:ship\b")),
    ("deps:bulk --apply", re.compile(r"deps:bulk\b[^\n]*--apply\b")),
)

FAILING_TEXT_RES = (
    re.compile(r"\bFAILED\b"),
    re.compile(r"\berror:\s*test\s+failed\b", re.I),
    re.compile(r"---\s+FAIL\b"),
    re.compile(r"\bFAIL\s*:\s*\S+"),
    re.compile(r"\bFAIL\s+\S+"),
)
EXIT_CODE_RE = re.compile(
    r"exit(?:ed)?(?:\s+with)?\s+code\s*[1-9]|exited\s+[1-9]\d*", re.I
)


def _has_positive_count(line: str, word_regex: str) -> bool:
    """True for `N <word>` summaries with N > 0 ("0 failed" never fires)."""
    return any(
        int(match.group(1)) > 0
        for match in re.finditer(r"(\d+)\s+" + word_regex + r"\b", line.lower())
    )


def _failing_test_line(line: str) -> bool:
    """Failing-test evidence, zero-count summaries excluded."""
    if any(p.search(line) for p in FAILING_TEXT_RES):
        return True
    return _has_positive_count(line, "failed")


def _is_error_line(line: str) -> bool:
    """Error evidence with word boundaries; zero-count summaries excluded."""
    lower = line.lower()
    if re.search(r"\btraceback\b|\bexception\b", lower):
        return True
    if re.search(r"\berror\b", lower) or re.search(r"\bfailure\b", lower):
        return True
    if EXIT_CODE_RE.search(line):
        return True
    return _has_positive_count(line, "errors?") or _has_positive_count(
        line, "failed|failures?"
    )


TESTY_COMMAND_RE = re.compile(r"(pytest|unittest|hk\s|doctor|test)", re.I)
COMMIT_RE = re.compile(r"\bgit\s+commit\b")
SECRET_VALUE_RES = (
    # URL-embedded credentials and private-host/IP locators (echoed evidence).
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"),
    re.compile(r"\b[\w-]+(?:\.local|\.internal|\.lan|\.home)\b", re.I),
    re.compile(r"Bearer\s+\S+", re.I),
    re.compile(
        r"\b(token|secret|password|passwd|api[_-]?key|authorization)"
        r"\b\s*[:=]\s*\S+",
        re.I,
    ),
    re.compile(r"([A-Za-z0-9_.-]*(?:token|secret|key)[A-Za-z0-9_.-]*=)\S+"),
    # Long bare tokens only: the class excludes `/` and `.` so ordinary
    # paths (long when joined) are not redacted segment by segment.
    re.compile(r"\b[A-Za-z0-9+_=-]{48,}\b"),
)
EDIT_TOOL_NAMES = {"edit", "write", "patch", "apply_patch", "create", "replace"}
EDIT_PATH_KEYS = ("path", "filePath", "file_path", "filename")
ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
INTERVAL_RE = re.compile(r"^(\d+(?:\.\d+)?)([smh])?$")


class WatcherError(RuntimeError):
    """Scan/API failure: exit 1."""


class RefusalError(WatcherError):
    """Policy refusal (cross-family, watcher-watching, bad usage): exit 2."""


def model_family(ref: str) -> str:
    """Normalize a model ref (`provider/id#variant`) or bare name to a family."""
    text = (ref or "").strip().lower()
    text = text.split("#", 1)[0]
    model_id = text.rsplit("/", 1)[-1]
    checks = (
        (("deepseek" in text), "deepseek"),
        (("savant" in text or model_id.startswith("subq")), "subq-savant"),
        (("muse" in text), "muse"),
        (("claude" in text or "anthropic" in text), "claude"),
        (("glm" in text or "z-ai" in text or "zai" in text), "glm"),
        (("kimi" in text or "moonshot" in text), "kimi"),
        (("gemini" in text), "gemini"),
        (("gpt" in text or "openai" in text), "openai-gpt"),
        (("qwen" in text), "qwen"),
        (("llama" in text or "meta" in text), "llama"),
        (("grok" in text), "grok"),
    )
    for matched, family in checks:
        if matched:
            return family
    stem = re.sub(r"[-_/]?(free|flash|mini|max|pro|turbo)$", "", model_id)
    stem = re.sub(r"[-_]?v?\d+(?:\.\d+)*.*$", "", stem)
    return stem.split("-")[0].split("_")[0] or "unknown"


def resolve_watcher_family(flag_value: str | None, env_value: str | None) -> str | None:
    """Legacy family pin: `--model-family` flag > `WATCHER_MODEL_FAMILY` env."""
    for candidate in (flag_value, env_value):
        if candidate and candidate.strip():
            return model_family(candidate)
    return None


def _bare_id(ref: str) -> str:
    text = (ref or "").strip().lower().split("#", 1)[0]
    return text.rsplit("/", 1)[-1].replace(":free", "-free")


def ctx_for_model(ref: str) -> int:
    """Checked-in context-window fact for a roster id (0 when unknown)."""
    bare = _bare_id(ref)
    for fragment, ctx in CONTEXT_FACTS:
        if fragment in bare:
            return ctx
    return 0


def _is_free_id(ref: str) -> bool:
    """Free-tier roster membership: bare id carries `-free` or `:free`."""
    bare = _bare_id(ref)
    return "-free" in bare or ref.strip().lower().endswith(":free")


def live_roster(opencode_bin: str) -> list[str]:
    """Free model ids from live `opencode models`, in roster order.

    `opencode models` lists every configured model (paid included); auto
    may only ever record a free one as the watcher, so paid ids are
    filtered out here (explicit `--model` remains the operator's choice).
    """
    try:
        proc = subprocess.run(
            [opencode_bin, "models"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=API_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WatcherError(
            f"[U] opencode models failed ({exc.__class__.__name__})"
        ) from exc
    if proc.returncode != 0:
        raise WatcherError(f"[U] opencode models exited non-zero ({proc.returncode})")
    return [
        stripped
        for ln in proc.stdout.splitlines()
        if (stripped := ln.strip()) and _is_free_id(stripped)
    ]


def session_is_long(session: dict[str, Any]) -> bool:
    """Long-session heuristic: >=1M cumulative input tokens or >=1h age."""
    raw_tokens = session.get("tokens")
    tokens: dict[str, Any] = raw_tokens if isinstance(raw_tokens, dict) else {}
    total = tokens.get("input")
    if isinstance(total, (int, float)) and total >= LONG_INPUT_TOKENS:
        return True
    raw_time = session.get("time")
    time_field: dict[str, Any] = raw_time if isinstance(raw_time, dict) else {}
    created, updated = time_field.get("created"), time_field.get("updated")
    return (
        isinstance(created, (int, float))
        and isinstance(updated, (int, float))
        and updated - created >= LONG_AGE_MS
    )


def pick_watcher_model(
    roster_ids: list[str],
    *,
    watched_model_id: str,
    watched_family: str,
    long_session: bool,
    last_family: str = "",
    cooling: frozenset[str] | set[str] = frozenset(),
) -> str | None:
    """Auto pick: cross-family, not the watched model, ctx-tiered, rotated.

    Ranking is ctx descending then roster order. The chosen family is the
    highest-ranked eligible family different from `last_family` (so repeat
    runs rotate families); the top model inside that family wins.
    """
    watched_bare = _bare_id(watched_model_id)
    candidates: list[tuple[int, int, str, str]] = []
    for index, roster_id in enumerate(roster_ids):
        if _bare_id(roster_id) == watched_bare:
            continue
        family = model_family(roster_id)
        if family == watched_family:
            continue
        ctx = ctx_for_model(roster_id)
        if long_session and ctx < CONTEXT_1M:
            continue
        if roster_id in cooling or _bare_id(roster_id) in cooling:
            continue
        candidates.append((-ctx, index, roster_id, family))
    if not candidates:
        return None
    candidates.sort()
    chosen_family = next(
        (fam for _neg, _idx, _rid, fam in candidates if fam != last_family),
        candidates[0][3],
    )
    return next(rid for _n, _i, rid, fam in candidates if fam == chosen_family)


def _cooling_models(
    state: dict[str, Any], env_value: str, moment: datetime
) -> set[str]:
    """Cooling ids from `WATCHER_COOLING_MODELS` env + unexpired state entries."""
    cooling = {tok.strip() for tok in env_value.split(",") if tok.strip()}
    raw_usage = state.get("model_usage")
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    for model_id, info in usage.items():
        if not isinstance(info, dict):
            continue
        until = _parse_ts(info.get("cooling_until"))
        if until is not None and until > moment:
            cooling.add(str(model_id))
    return cooling


def parse_interval(value: str) -> float:
    """`20`, `20s`, `2m`, `1h` -> seconds, bounded to [5, 3600]."""
    match = INTERVAL_RE.match((value or "").strip())
    if not match:
        raise ValueError(f"interval {value!r} is not a number with unit s/m/h")
    seconds = float(match.group(1))
    seconds *= {"s": 1.0, "m": 60.0, "h": 3600.0, None: 1.0}[match.group(2)]
    if not MIN_INTERVAL_SEC <= seconds <= MAX_INTERVAL_SEC:
        raise ValueError(
            f"interval {value!r} out of range "
            f"[{MIN_INTERVAL_SEC:g}s, {MAX_INTERVAL_SEC:g}s]"
        )
    return seconds


def _safe_snippet(text: str, limit: int = SNIPPET_LEN) -> str:
    """One-line, secret-scrubbed, home-collapsed evidence snippet."""
    value = re.sub(r"\s+", " ", text or "").strip()
    value = value.replace(str(Path.home()), "~")
    for pattern in SECRET_VALUE_RES:
        value = pattern.sub("***", value)
    return value[:limit]


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _fingerprint(session_id: str, cls: str, basis: str) -> str:
    raw = f"{session_id}|{cls}|{basis}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _api_bin() -> str | None:
    return os.environ.get("WATCHER_OPENCODE_BIN") or shutil.which("opencode")


def _run_api(opencode_bin: str, *args: str) -> Any:
    try:
        proc = subprocess.run(
            [opencode_bin, "api", *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=API_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WatcherError(
            f"[U] opencode api {' '.join(args[:2])} failed ({exc.__class__.__name__})"
        ) from exc
    if proc.returncode != 0:
        raise WatcherError(
            f"[U] opencode api {' '.join(args[:2])} exited non-zero ({proc.returncode})"
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise WatcherError("[U] opencode api returned non-JSON") from exc
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def fetch_session(opencode_bin: str, session_id: str) -> dict[str, Any]:
    payload = _run_api(opencode_bin, "get", f"/api/session/{session_id}")
    if not isinstance(payload, dict) or not payload.get("id"):
        raise WatcherError(f"[U] session {session_id} not found or unreadable")
    return payload


def fetch_messages(opencode_bin: str, session_id: str) -> list[dict[str, Any]]:
    payload = _run_api(
        opencode_bin,
        "get",
        f"/api/session/{session_id}/message",
        "--param",
        f"limit={WINDOW_MESSAGES}",
        "--param",
        "order=desc",
    )
    if not isinstance(payload, list):
        raise WatcherError("[U] message endpoint did not return a list")
    return [row for row in payload if isinstance(row, dict)]


def post_correction(opencode_bin: str, session_id: str, text: str) -> tuple[bool, bool]:
    """One native prompt post; returns (accepted, rate_limited)."""
    try:
        proc = subprocess.run(
            [
                opencode_bin,
                "api",
                "post",
                f"/api/session/{session_id}/prompt",
                "--data",
                json.dumps({"text": text, "delivery": "steer"}),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=API_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.TimeoutExpired:
        return False, False
    if proc.returncode == 0:
        return True, False
    errors = f"{proc.stderr}\n{proc.stdout}".lower()
    return False, "429" in errors or "rate limit" in errors or "rate_limit" in errors


def _collect_strings(value: Any, depth: int = 0) -> list[str]:
    if depth > 4:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_collect_strings(item, depth + 1))
        return out
    if isinstance(value, dict):
        out = []
        for key in ("text", "output", "content", "error", "result"):
            if key in value:
                out.extend(_collect_strings(value[key], depth + 1))
        return out
    return []


def _is_edit_tool(name: str, tool_input: dict[str, Any]) -> bool:
    lowered = name.lower()
    if lowered in EDIT_TOOL_NAMES or "edit" in lowered or "write" in lowered:
        return True
    keys = set(tool_input)
    return bool(keys & {"oldString", "newString", "old_string", "new_string"})


def extract_record(raw: dict[str, Any]) -> dict[str, Any]:
    """One raw message -> {id, created, text, commands, edit_paths, error_commands}."""
    parts = raw.get("content") or raw.get("parts") or []
    texts: list[str] = []
    commands: list[str] = []
    edit_paths: list[str] = []
    error_commands: list[str] = []
    for part in parts if isinstance(parts, list) else []:
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif ptype == "tool":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            raw_input = state.get("input")
            tool_input: dict[str, Any] = (
                raw_input if isinstance(raw_input, dict) else {}
            )
            command = tool_input.get("command")
            if isinstance(command, str) and command.strip():
                commands.append(command)
                if str(state.get("status") or "").lower() in (
                    "error",
                    "failed",
                ) and TESTY_COMMAND_RE.search(command):
                    error_commands.append(command)
            if _is_edit_tool(str(part.get("name") or ""), tool_input):
                for key in EDIT_PATH_KEYS:
                    value = tool_input.get(key)
                    if isinstance(value, str) and value.strip():
                        edit_paths.append(value)
            for key in ("content", "output", "error"):
                texts.extend(_collect_strings(state.get(key)))
    created = 0
    raw_time = raw.get("time")
    time_field: dict[str, Any] = raw_time if isinstance(raw_time, dict) else {}
    if isinstance(time_field.get("created"), (int, float)):
        created = int(time_field["created"])
    return {
        "id": str(raw.get("id") or ""),
        "created": created,
        "text": "\n".join(texts),
        "commands": commands,
        "edit_paths": edit_paths,
        "error_commands": error_commands,
    }


def bound_window(
    raw_messages: list[dict[str, Any]],
    max_messages: int = WINDOW_MESSAGES,
    max_chars: int = WINDOW_CHARS,
) -> list[dict[str, Any]]:
    """Chronological last-N records under a char budget (newest always kept)."""
    records = [extract_record(raw) for raw in raw_messages]
    records = [r for r in records if r["id"]]
    records.sort(key=lambda r: (r["created"], r["id"]))
    records = records[-max_messages:]
    kept: list[dict[str, Any]] = []
    total = 0
    for record in reversed(records):
        size = len(record["text"]) + sum(len(c) for c in record["commands"])
        if kept and total + size > max_chars:
            break
        kept.append(record)
        total += size
    kept.reverse()
    return kept


def _finding(
    session_id: str,
    cls: str,
    evidence_id: str,
    snippet: str,
    basis: str,
) -> dict[str, str]:
    clean = _safe_snippet(snippet)
    return {
        "cls": cls,
        "evidence_id": evidence_id,
        "snippet": clean,
        "basis": basis,
        "fingerprint": _fingerprint(session_id, cls, basis),
        "correction": (
            f'[agent-watcher] {cls}: evidence {evidence_id} "{clean}". {FIXES[cls]}.'
        ),
    }


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _display_path(resolved: Path, worktree: Path) -> str:
    if _is_inside(resolved, worktree):
        return str(resolved.relative_to(worktree))
    return _safe_snippet(str(resolved), 120)


def classify(
    records: list[dict[str, Any]],
    *,
    session_id: str,
    worktree: Path | None,
    plan_id: str,
    plan_pending: bool | None,
    commits_ahead: int | None,
) -> list[dict[str, str]]:
    """Deterministic heuristics over (already new-sliced) records only."""
    findings: list[dict[str, str]] = []

    def add(cls: str, evidence_id: str, snippet: str, basis: str) -> None:
        findings.append(_finding(session_id, cls, evidence_id, snippet, basis))

    # forbidden-command: any watched command matching a forbidden form.
    for record in records:
        for command in record["commands"]:
            for label, pattern in FORBIDDEN_PATTERNS:
                if pattern.search(command):
                    add(
                        FORBIDDEN_COMMAND,
                        record["id"],
                        command,
                        f"{label}|{_normalize(command)[:200]}",
                    )
                    break

    # stuck-loop: same normalized command 3+ times.
    command_evidence: dict[str, str] = {}
    command_counts: Counter[str] = Counter()
    for record in records:
        for command in record["commands"]:
            key = _normalize(command)
            command_counts[key] += 1
            command_evidence[key] = record["id"]
    for key, count in command_counts.items():
        if count >= 3:
            add(STUCK_LOOP, command_evidence[key], key, f"cmd|{key[:200]}")

    # outside-edit: edit tool paths escaping the worktree, or editing a
    # .planning dir that is not this plan's own dir.
    if worktree is not None:
        root = worktree.resolve()
        planning_root = root / ".planning"
        for record in records:
            for raw_path in record["edit_paths"]:
                candidate = Path(raw_path)
                resolved = (
                    candidate.resolve()
                    if candidate.is_absolute()
                    else (root / candidate).resolve()
                )
                outside = not _is_inside(resolved, root)
                wrong_plan = (
                    bool(plan_id)
                    and _is_inside(resolved, planning_root)
                    and not _is_inside(resolved, planning_root / plan_id)
                )
                if outside or wrong_plan:
                    add(
                        OUTSIDE_EDIT,
                        record["id"],
                        _display_path(resolved, root),
                        f"path|{resolved}",
                    )

    # plan-phase-inconsistency: pending plan while commits already exist.
    if plan_pending and commits_ahead is not None and commits_ahead >= 1:
        for record in reversed(records):
            haystack = record["text"] + "\n" + "\n".join(record["commands"])
            if COMMIT_RE.search(haystack):
                add(
                    PLAN_PHASE,
                    record["id"],
                    f"plan pending; commits ahead={commits_ahead}",
                    "plan-pending+commits-ahead",
                )
                break

    # failing-test: test-failure markers, plus errored testy tool calls.
    seen_test: set[str] = set()
    for record in records:
        for line in record["text"].splitlines():
            if _failing_test_line(line):
                basis = _normalize(line)[:200]
                if basis and basis not in seen_test:
                    seen_test.add(basis)
                    add(FAILING_TEST, record["id"], line.strip(), f"line|{basis}")
        for command in record["error_commands"]:
            basis = f"cmd|{_normalize(command)[:200]}"
            if basis not in seen_test:
                seen_test.add(basis)
                add(FAILING_TEST, record["id"], command, basis)

    # repeated-error: identical normalized error line 2+ times (excluding
    # lines already covered by the failing-test class).
    error_counts: Counter[str] = Counter()
    error_evidence: dict[str, str] = {}
    error_snippet: dict[str, str] = {}
    for record in records:
        for line in record["text"].splitlines():
            stripped = line.strip()
            if not stripped or not _is_error_line(stripped):
                continue
            if _failing_test_line(stripped):
                continue
            key = _normalize(stripped)[:200]
            error_counts[key] += 1
            error_evidence[key] = record["id"]
            error_snippet[key] = stripped
    for key, count in error_counts.items():
        if count >= 2:
            add(REPEATED_ERROR, error_evidence[key], error_snippet[key], key)

    findings.sort(key=lambda f: (_CLASS_RANK[f["cls"]], f["fingerprint"]))
    return findings


def pinned_plan_id(worktree: Path) -> str:
    try:
        data = tomllib.loads((worktree / "mise.local.toml").read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return ""
    env = data.get("env")
    pin = env.get("PLAN_ID") if isinstance(env, dict) else None
    return pin.strip() if isinstance(pin, str) and pin.strip() else ""


def plan_pending(worktree: Path, plan_id: str) -> bool | None:
    """True only when a pending marker precedes any completed marker.

    A healthy multi-phase plan legitimately keeps future phases pending
    after completed ones; only pending-ahead-of-done is inconsistency.
    None when the plan is unreadable.
    """
    if not plan_id:
        return None
    plan = worktree / ".planning" / plan_id / "task_plan.md"
    try:
        text = plan.read_text(encoding="utf-8")[:200_000]
    except OSError, UnicodeDecodeError:
        return None
    pending_at = next(
        (
            m.start()
            for m in re.finditer(
                r"status:\s*pending|\*\*Status:\*\*\s*pending|^- \[ \]",
                text,
                re.I | re.M,
            )
        ),
        None,
    )
    if pending_at is None:
        return False
    done_at = next(
        (
            m.start()
            for m in re.finditer(
                r"status:\s*(done|complete|completed)|\*\*Status:\*\*\s*(done|complete|completed)|^- \[[xX]\]",
                text,
                re.I | re.M,
            )
        ),
        None,
    )
    return done_at is None or pending_at < done_at


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except OSError, subprocess.TimeoutExpired:
        return 1, ""
    return proc.returncode, proc.stdout


def commits_ahead(worktree: Path) -> int | None:
    code, origin = _git(worktree, "rev-parse", "--verify", "refs/remotes/origin/main")
    origin_sha = origin.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", origin_sha):
        return None
    code, ahead = _git(worktree, "rev-list", "--count", f"{origin_sha}..HEAD")
    if code != 0 or not ahead.strip().isdigit():
        return None
    return int(ahead.strip())


def validate_worktree_root(path_value: str) -> Path:
    """Refuse `--worktree` values that are not exact git worktree roots.

    An arbitrary path (`/`, `$HOME`, a victim directory) as the watched
    root would silently disable the outside-edit guard, so the override
    must name a real toplevel (symlink-resolved equality).
    """
    root = Path(path_value).expanduser().resolve()
    code, toplevel = _git(root, "rev-parse", "--show-toplevel")
    if code != 0 or Path(toplevel.strip()).resolve() != root:
        raise RefusalError(f"REFUSED --worktree {root} is not a git worktree root")
    return root


USAGE_TTL = timedelta(days=7)


def _state_dir() -> Path:
    override = os.environ.get("WATCHER_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    base = Path(
        os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
    ).expanduser()
    return (base / "dotfiles-v2").resolve()


def validate_state_path(path: Path) -> Path:
    """`--state` must resolve inside the state dir; arbitrary writes refuse.

    Without this, `save_state` would mkdir-parents and replace any
    user-writable victim file with JSON state.
    """
    resolved = path.expanduser().resolve()
    base = _state_dir()
    if resolved == base or not _is_inside(resolved, base):
        raise RefusalError(
            f"REFUSED --state path {resolved} is outside the state dir {base}"
        )
    return resolved


def default_state_path() -> Path:
    return _state_dir() / "agent-watcher-state.json"


def _parse_ts(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _prune_session(entry: dict[str, Any], now: datetime) -> dict[str, Any]:
    raw_notified = entry.get("notified")
    notified: dict[str, Any] = raw_notified if isinstance(raw_notified, dict) else {}
    kept_notified = {
        k: v
        for k, v in notified.items()
        if (stamp := _parse_ts(v)) is not None and stamp >= now - STATE_TTL
    }
    raw_class_sent = entry.get("class_sent")
    class_sent: dict[str, Any] = (
        raw_class_sent if isinstance(raw_class_sent, dict) else {}
    )
    kept_classes: dict[str, list[str]] = {}
    for cls, stamps in class_sent.items():
        if not isinstance(stamps, list):
            continue
        fresh = [
            s
            for s in stamps
            if (stamp := _parse_ts(s)) is not None and stamp >= now - CLASS_SENT_KEEP
        ]
        if fresh:
            kept_classes[str(cls)] = fresh
    return {
        "last_seen_id": str(entry.get("last_seen_id") or ""),
        "notified": kept_notified,
        "class_sent": kept_classes,
        "updated": str(entry.get("updated") or ""),
    }


def load_state(path: Path, now: datetime | None = None) -> dict[str, Any]:
    moment = now or datetime.now(UTC)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeDecodeError, json.JSONDecodeError:
        return {"sessions": {}}
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        return {"sessions": {}}
    sessions: dict[str, Any] = {}
    for sid, entry in data["sessions"].items():
        if not isinstance(entry, dict):
            continue
        pruned = _prune_session(entry, moment)
        # Session entries expire after STATE_TTL of inactivity so state
        # does not grow one permanent entry per watched session forever.
        updated = _parse_ts(pruned.get("updated"))
        if updated is not None and updated < moment - STATE_TTL:
            continue
        sessions[str(sid)] = pruned
    state: dict[str, Any] = {"sessions": sessions}
    # Rotation/cooling memory survives the load-save cycle (auto picks).
    for key in ("last_watcher_model", "last_watcher_family"):
        if isinstance(data.get(key), str) and data[key]:
            state[key] = data[key]
    usage = data.get("model_usage")
    if isinstance(usage, dict):
        kept_usage: dict[str, Any] = {}
        for mid, info in usage.items():
            if not isinstance(info, dict):
                continue
            last_used = _parse_ts(info.get("last_used"))
            cooling_until = _parse_ts(info.get("cooling_until"))
            # Usage entries expire after USAGE_TTL unless still cooling.
            if (
                last_used is not None
                and last_used < moment - USAGE_TTL
                and not (cooling_until is not None and cooling_until > moment)
            ):
                continue
            kept_usage[str(mid)] = info
        state["model_usage"] = kept_usage
    return state


def save_state(path: Path, state: dict[str, Any], now: datetime | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["last_scan"] = (now or datetime.now(UTC)).isoformat()
    pending = path.with_name(path.name + ".tmp")
    pending.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    pending.replace(path)


@contextmanager
def state_lock(path: Path):
    """Exclusive flock on `<state>.lock` for the load-decide-send-save cycle."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.with_name(path.name + ".lock").open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _watched_family(session: dict[str, Any]) -> tuple[str, str]:
    model = session.get("model")
    if isinstance(model, dict):
        model_id = str(model.get("id") or "")
        provider = str(model.get("providerID") or "")
        return model_family(f"{provider}/{model_id}"), model_id
    text = str(model or "")
    return model_family(text), text


def _session_worktree(session: dict[str, Any], override: str | None) -> Path | None:
    if override:
        return Path(override).expanduser().resolve()
    raw_location = session.get("location")
    location: dict[str, Any] = raw_location if isinstance(raw_location, dict) else {}
    directory = (
        location.get("directory") or session.get("directory") or session.get("cwd")
    )
    return Path(str(directory)).resolve() if directory else None


def scan_once(
    opencode_bin: str,
    session_id: str,
    *,
    watcher_family: str | None = None,
    model: str = "auto",
    state_path: Path,
    dry_run: bool = False,
    max_corrections: int = DEFAULT_MAX_CORRECTIONS,
    run_counter: dict[str, int] | None = None,
    worktree_override: str | None = None,
    plan_id_override: str | None = None,
    now: datetime | None = None,
    shown: set[str] | None = None,
) -> dict[str, Any]:
    """One bounded scan; caller holds state_lock for send+save atomicity."""
    validate_state_path(state_path)
    moment = now or datetime.now(UTC)
    counter = run_counter if run_counter is not None else {"count": 0}
    notes: list[str] = []
    session = fetch_session(opencode_bin, session_id)
    watched_family, watched_model = _watched_family(session)
    state = load_state(state_path, moment)
    long_session = session_is_long(session)
    raw_tokens = session.get("tokens")
    tokens_ok = isinstance(raw_tokens, dict) and isinstance(
        raw_tokens.get("input"), (int, float)
    )
    raw_time = session.get("time")
    time_ok = isinstance(raw_time, dict) and isinstance(
        raw_time.get("created"), (int, float)
    )
    if not tokens_ok and not time_ok:
        notes.append(
            "[U] session tokens/time fields unverified; "
            "long-session unknown, treated as short"
        )
    elif not tokens_ok:
        notes.append("[U] session tokens.input unverified; long-session uses age only")
    watcher_model: str | None = None
    # Precedence: explicit --model id > legacy family pin > auto roster pick.
    if model != "auto":
        watcher_model = model
        watcher_family = model_family(model)
    elif watcher_family is None:
        pick = pick_watcher_model(
            live_roster(opencode_bin),
            watched_model_id=watched_model,
            watched_family=watched_family,
            long_session=long_session,
            last_family=str(state.get("last_watcher_family") or ""),
            cooling=_cooling_models(
                state, os.environ.get("WATCHER_COOLING_MODELS", ""), moment
            ),
        )
        if pick is None:
            raise RefusalError(
                "REFUSED no eligible watcher model (auto): every roster model "
                f"is same-family as watched '{watched_model or '?'}', cooling, "
                "or under 1M ctx for a long session"
            )
        watcher_model = pick
        watcher_family = model_family(pick)
        if not dry_run:
            usage: dict[str, Any] = state.setdefault("model_usage", {})
            raw_entry = usage.get(pick)
            usage_entry: dict[str, Any] = (
                raw_entry if isinstance(raw_entry, dict) else {}
            )
            usage_entry["last_used"] = moment.isoformat()
            usage[pick] = usage_entry
            state["last_watcher_model"] = pick
            state["last_watcher_family"] = watcher_family
    if watched_family == watcher_family:
        raise RefusalError(
            f"REFUSED cross-family: watcher family '{watcher_family}' equals "
            f"watched family '{watched_family}' (model {watched_model or '?'}); "
            "pick a watcher from a different model family"
        )
    if str(session.get("agent") or "") == WATCHER_AGENT:
        raise RefusalError(
            f"REFUSED: a watcher session is never watched (agent={WATCHER_AGENT})"
        )

    window = bound_window(fetch_messages(opencode_bin, session_id))
    entry = state["sessions"].setdefault(
        session_id,
        {"last_seen_id": "", "notified": {}, "class_sent": {}},
    )
    last_seen = entry.get("last_seen_id") or ""
    ids = [r["id"] for r in window]
    if last_seen and last_seen in ids:
        new_records = window[ids.index(last_seen) + 1 :]
    else:
        new_records = window

    worktree = (
        validate_worktree_root(worktree_override)
        if worktree_override
        else _session_worktree(session, None)
    )
    plan_id = (
        plan_id_override
        or os.environ.get("PLAN_ID", "").strip()
        or (pinned_plan_id(worktree) if worktree else "")
    )
    pending: bool | None = None
    ahead: int | None = None
    if worktree is not None and plan_id:
        pending = plan_pending(worktree, plan_id)
        ahead = commits_ahead(worktree)
        if pending is None:
            notes.append(f"[U] plan unreadable for {plan_id}; plan-phase skipped")
    findings = classify(
        new_records,
        session_id=session_id,
        worktree=worktree,
        plan_id=plan_id,
        plan_pending=pending,
        commits_ahead=ahead,
    )

    notified: dict[str, Any] = entry.setdefault("notified", {})
    class_sent: dict[str, Any] = entry.setdefault("class_sent", {})
    results: list[dict[str, Any]] = []
    sent = 0
    send_failed = False
    seen_now: set[str] = set()
    for finding in findings:
        fingerprint = finding["fingerprint"]
        cls = finding["cls"]
        action = ""
        if (
            fingerprint in seen_now
            or (
                dry_run
                and shown is not None
                and fingerprint in shown
                and fingerprint not in notified
            )
            or fingerprint in notified
        ):
            action = "deduped"
        else:
            stamps = [
                stamp
                for stamp in (
                    _parse_ts(s) for s in class_sent.get(cls, []) if isinstance(s, str)
                )
                if stamp is not None and stamp >= moment - RATE_WINDOW
            ]
            if counter.get("count", 0) >= max_corrections:
                action = "capped"
            elif stamps:
                action = "rate-limited"
            elif dry_run:
                action = "would-send"
                counter["count"] = counter.get("count", 0) + 1
                if shown is not None:
                    shown.add(fingerprint)
            else:
                posted, rate_limited = post_correction(
                    opencode_bin, session_id, finding["correction"]
                )
                if posted:
                    notified[fingerprint] = moment.isoformat()
                    class_sent.setdefault(cls, []).append(moment.isoformat())
                    counter["count"] = counter.get("count", 0) + 1
                    action = "sent"
                    sent += 1
                else:
                    action = "send-failed"
                    send_failed = True
                    if rate_limited and watcher_model:
                        # 429 writer for the cooling skip: cool this model
                        # for an hour so the next auto pick moves on.
                        usage_map: dict[str, Any] = state.setdefault("model_usage", {})
                        raw_cool = usage_map.get(watcher_model)
                        cool_entry: dict[str, Any] = (
                            raw_cool if isinstance(raw_cool, dict) else {}
                        )
                        cool_entry["cooling_until"] = (
                            moment + timedelta(hours=1)
                        ).isoformat()
                        usage_map[watcher_model] = cool_entry
                    notes.append(
                        f"[U] prompt post failed for {cls} ({fingerprint}); "
                        "cursor held, will retry on a later scan"
                    )
        seen_now.add(fingerprint)
        results.append({**finding, "action": action})

    # Cursor advances only when nothing failed to send: a failed post
    # keeps the batch unscanned so the next poll retries it (fingerprint
    # dedupe protects the ones that did send). Dry-run writes nothing.
    if not dry_run:
        if window and not send_failed:
            entry["last_seen_id"] = window[-1]["id"]
        entry["updated"] = moment.isoformat()
        try:
            save_state(state_path, state, moment)
        except OSError as exc:
            notes.append(f"[U] state file not written ({exc.__class__.__name__})")

    return {
        "session_id": session_id,
        "watcher_family": watcher_family,
        "watcher_model": watcher_model,
        "long_session": long_session,
        "watched_family": watched_family,
        "watched_model": watched_model,
        "window": len(window),
        "scanned": len(new_records),
        "sent": sent,
        "dry_run": dry_run,
        "findings": results,
        "notes": notes,
    }


def _print_report(report: dict[str, Any], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
        return
    for row in report["findings"]:
        sys.stdout.write(
            f"[{row['cls']}] evidence {row['evidence_id']} "
            f'"{row["snippet"]}" | {row["action"]}\n'
        )
    for note in report["notes"]:
        sys.stdout.write(f"{note}\n")
    mode = "dry-run" if report["dry_run"] else "live"
    model_suffix = (
        f" model={report['watcher_model']}" if report.get("watcher_model") else ""
    )
    sys.stdout.write(
        f"agent-watcher: session={report['session_id']} "
        f"watcher={report['watcher_family']} watched={report['watched_family']} "
        f"window={report['window']} scanned={report['scanned']} "
        f"findings={len(report['findings'])} sent={report['sent']}"
        f"{model_suffix} ({mode})\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", required=True, help="Watched session id")
    parser.add_argument(
        "--model",
        default="auto",
        help="Watcher model: auto (dynamic cross-family 1M-aware roster "
        "pick, rotated across runs) or an explicit provider/id whose "
        "family must differ from the watched session",
    )
    parser.add_argument(
        "--model-family",
        default="",
        help="Legacy watcher family pin (default: WATCHER_MODEL_FAMILY env); "
        "ignored when --model names an explicit id",
    )
    parser.add_argument("--interval", default="20s", help="Poll interval, e.g. 20s")
    parser.add_argument(
        "--max-corrections",
        type=int,
        default=DEFAULT_MAX_CORRECTIONS,
        help=f"Corrections per run (0-{MAX_CORRECTIONS_CAP})",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print would-send only")
    parser.add_argument("--once", action="store_true", help="One scan then exit")
    parser.add_argument("--json", action="store_true", help="Print report as JSON")
    parser.add_argument("--state", default="", help="Dedupe state file (default XDG)")
    parser.add_argument("--worktree", default="", help="Watched worktree override")
    parser.add_argument("--plan-id", default="", help="Watched PLAN_ID override")
    args = parser.parse_args(argv)

    if not ID_RE.match(args.session) or args.session.startswith("."):
        sys.stderr.write("agent-watcher: REFUSED invalid --session id\n")
        return 2
    if not 0 <= args.max_corrections <= MAX_CORRECTIONS_CAP:
        sys.stderr.write(
            f"agent-watcher: REFUSED --max-corrections must be 0-"
            f"{MAX_CORRECTIONS_CAP}\n"
        )
        return 2
    try:
        interval = parse_interval(args.interval)
    except ValueError as exc:
        sys.stderr.write(f"agent-watcher: REFUSED {exc}\n")
        return 2
    # None here means pure auto: scan_once picks from the live roster.
    watcher_family = resolve_watcher_family(
        args.model_family or None,
        os.environ.get("WATCHER_MODEL_FAMILY"),
    )
    opencode_bin = _api_bin()
    if not opencode_bin:
        sys.stderr.write(
            "[U] opencode binary not found; cannot watch session "
            "(set WATCHER_OPENCODE_BIN)\n"
        )
        return 1
    state_path = Path(args.state) if args.state else default_state_path()
    counter: dict[str, int] = {"count": 0}
    shown: set[str] = set()
    fail_streak = 0
    try:
        while True:
            # Dry-run is read-only: no lock file, no state write at all.
            if args.dry_run:
                report = scan_once(
                    opencode_bin,
                    args.session,
                    watcher_family=watcher_family,
                    model=args.model,
                    state_path=state_path,
                    dry_run=True,
                    max_corrections=args.max_corrections,
                    run_counter=counter,
                    worktree_override=args.worktree or None,
                    plan_id_override=args.plan_id or None,
                    shown=shown,
                )
            else:
                with state_lock(state_path):
                    report = scan_once(
                        opencode_bin,
                        args.session,
                        watcher_family=watcher_family,
                        model=args.model,
                        state_path=state_path,
                        dry_run=False,
                        max_corrections=args.max_corrections,
                        run_counter=counter,
                        worktree_override=args.worktree or None,
                        plan_id_override=args.plan_id or None,
                        shown=shown,
                    )
            _print_report(report, args.json)
            if args.once or counter.get("count", 0) >= args.max_corrections:
                if not args.once and args.max_corrections > 0:
                    sys.stdout.write(
                        f"agent-watcher: max-corrections "
                        f"({args.max_corrections}) reached; exiting\n"
                    )
                return 0
            # Bounded backoff: consecutive send-failed polls double the
            # wait (capped 8x interval); any clean scan resets it.
            if any(r["action"] == "send-failed" for r in report["findings"]):
                fail_streak += 1
            else:
                fail_streak = 0
            time.sleep(interval * min(2**fail_streak, 8) if fail_streak else interval)
    except RefusalError as exc:
        sys.stderr.write(f"agent-watcher: {exc}\n")
        return 2
    except WatcherError as exc:
        sys.stderr.write(f"agent-watcher: {exc}\n")
        return 1
    except KeyboardInterrupt:
        sys.stdout.write("agent-watcher: interrupted; exiting\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
