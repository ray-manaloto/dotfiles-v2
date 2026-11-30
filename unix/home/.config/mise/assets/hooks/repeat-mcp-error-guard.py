"""Claude Code PostToolUse guard: stop an agent that repeats the same failing MCP call.

TokenEconomizer's loop guard only redirects after a judge call and many tool calls, and it never
stops a turn. Subagents looped 9-12 times on one identical repowise `get_change_risk` result before
it noticed. This hook counts identical error-like MCP results per session and agent (same tool,
same input, same result) and, from the 3rd one, returns `decision: block` with a reason that tells
the agent to change its approach or report the blocker instead of calling again.

Only MCP tools (`mcp__*`) are watched. It fails open: any parse or state error prints `{}`.
Stdlib-only and Python 3.9 compatible (it may run under /usr/bin/python3).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

THRESHOLD = 3
MAX_TEXT = 4_000
STATE_TTL_SECONDS = 86_400
WINDOW_SECONDS = 1_800
# Specific non-answers that carry no isError flag, plus a plain-text error at the start of a result.
MARKER_RE = re.compile(
    r"\bno indexed repository\b|\bnothing_to_score\b|\bRepository not found\b",
    re.IGNORECASE,
)
LEADING_ERROR_RE = re.compile(r"\s*(?:Error:|Traceback \(most recent call last\))")
MARKER_MAX_CHARS = (
    2_000  # a marker inside a long result is quoted code or docs, not a non-answer
)


def _has_error_key(value: Any, depth: int = 0) -> bool:
    """True for a non-empty error key or isError flag, also inside JSON text and content blocks."""
    if depth > 3:
        return False
    if isinstance(value, str):
        stripped = value.lstrip()
        if stripped[:1] in ("{", "["):
            try:
                return _has_error_key(json.loads(stripped), depth + 1)
            except ValueError:
                return False
        return False
    if isinstance(value, list):
        return any(_has_error_key(v, depth + 1) for v in value)
    if not isinstance(value, dict):
        return False
    if value.get("error") or value.get("is_error") or value.get("isError"):
        return True
    return any(_has_error_key(v, depth + 1) for v in value.values())


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _is_error(response: Any, text: str) -> bool:
    if _has_error_key(response):
        return True
    head = text[:MAX_TEXT]
    if LEADING_ERROR_RE.match(head):
        return True
    return len(text) <= MARKER_MAX_CHARS and bool(MARKER_RE.search(head))


def _signature(tool: str, tool_input: Any, text: str) -> str:
    blob = "\x00".join((tool, _text(tool_input), re.sub(r"\s+", " ", text)))
    return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:10]


def _state_dir() -> Path:
    override = os.environ.get("REPEAT_MCP_ERROR_GUARD_STATE_DIR")
    if override:
        return Path(override)
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "dotfiles-v2" / "repeat-mcp-error-guard"


def _bump(session: str, agent: str, tool: str, sig: str | None) -> int:
    """Count one identical error (sig) or, with sig None, clear this tool's runs after a success."""
    root = _state_dir()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    for old in root.glob("*.json"):
        try:
            if now - old.stat().st_mtime > STATE_TTL_SECONDS:
                old.unlink()
        except OSError:
            pass
    key = hashlib.sha256(f"{session}\x00{agent}".encode()).hexdigest()[:24]
    path = root / f"{key}.json"
    with open(path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        try:
            counts = json.loads(fh.read() or "{}")
        except ValueError:
            counts = {}
        if not isinstance(counts, dict):
            counts = {}
        # Only recent repeats count, and a success of the same tool ends that tool's runs.
        kept: dict[str, tuple[int, float, str]] = {}
        for k, v in counts.items():
            try:
                if now - float(v[1]) <= WINDOW_SECONDS:
                    kept[k] = (int(v[0]), float(v[1]), str(v[2]))
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        counts = kept
        n = 0
        if sig is None:
            counts = {k: v for k, v in counts.items() if v[2] != tool}
        else:
            n = counts[sig][0] + 1 if sig in counts else 1
            counts[sig] = (n, now, tool)
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(counts))
        return n


def decide(payload: dict[str, Any]) -> dict[str, Any]:
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool.startswith("mcp__"):
        return {}
    response = payload.get("tool_response")
    text = _text(response)
    session, agent = (
        str(payload.get("session_id", "")),
        str(payload.get("agent_id", "")),
    )
    if not _is_error(response, text):
        _bump(session, agent, tool, None)
        return {}
    sig = _signature(tool, payload.get("tool_input"), text)
    count = _bump(session, agent, tool, sig)
    if count < THRESHOLD:
        return {}
    reason = (
        f"[repeat-mcp-error-guard] {tool} returned the identical error-like result {count} times "
        f"(signature {sig}). Repeating the call will not change it. Stop calling it with these "
        "arguments: change the arguments or the approach, use the equivalent CLI, or report the "
        "exact blocker to the lead."
    )
    return {
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": reason,
        },
    }


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        out = decide(payload) if isinstance(payload, dict) else {}
    except Exception:  # a guard must never break the tool call
        out = {}
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
