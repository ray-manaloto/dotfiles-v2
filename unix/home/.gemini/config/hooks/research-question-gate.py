#!/usr/bin/env python3
"""Cross-harness PreToolUse guard requiring research before owner questions (#1706).

Blocks Claude Code ``AskUserQuestion``, Codex ``request_user_input`` /
``request_user_input_async``, and Antigravity ``ask_question`` until the current
session holds an unconsumed, topic-matched research receipt (covering Route 0
``decisions`` plus every canonical route from ``agy-code-review-guard.py``) or a
narrowly scoped urgent exception (``security``, ``data-loss``, ``owner-only``)
with a written reason.

On allow, Claude Code and Codex receive ``{}`` (never ``permissionDecision: "allow"``),
so existing approval prompts are untouched. Broken/corrupt receipt files are
refused with a recovery command. Hook self-failures (missing script, broken
sibling guard, unexpected exception) fail open so a session is never trapped
permanently. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shlex
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "dotfiles-v2/research-question-receipt/1"
EVENT_SCHEMA_VERSION = "dotfiles-v2/research-question-event/1"
EXCEPTION_CATEGORIES = frozenset({"security", "data-loss", "owner-only"})
VALID_RESULTS = frozenset({"used", "no-hit", "failed", "not-applicable"})
ALLOWED_RESEARCH_KEYS = frozenset({"route", "query", "result", "note"})
ALLOWED_RECEIPT_KEYS = frozenset(
    {
        "schema",
        "mode",
        "harness",
        "session_key",
        "topic",
        "created_at",
        "research",
        "category",
        "reason",
        "question_sha256",
        "consumed",
        "consumed_at",
        "consumed_question_sha256",
        "retry_count",
    }
)
SAFE_FIELD_KEYS = ALLOWED_RECEIPT_KEYS | ALLOWED_RESEARCH_KEYS | frozenset({"session"})
ROUTE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
TOKEN_RE = re.compile(r"[a-z0-9]+")
PROS_CONS_SPLIT_RE = re.compile(r"\s+(?:—|--|-|\|)\s+Pros\s*:", re.IGNORECASE)

MIN_EXCEPTION_REASON_LEN = 15
MIN_TOPIC_LEN = 5
RETRY_WINDOW_SEC = 120
MAX_SAME_QUESTION_RETRIES = 2
HOOK_CMD_LABEL = "python3 -I -B ~/.gemini/config/hooks/research-question-gate.py"

QUESTION_TOOLS: dict[str, frozenset[str]] = {
    "claude": frozenset({"AskUserQuestion"}),
    "codex": frozenset(
        {
            "request_user_input",
            "request_user_input_async",
            "message_user__request_user_input",
            "message_user__request_user_input_async",
        }
    ),
    "agy": frozenset({"ask_question"}),
}

STOPWORDS = frozenset(
    {
        "about",
        "after",
        "again",
        "also",
        "and",
        "any",
        "are",
        "before",
        "both",
        "can",
        "could",
        "does",
        "for",
        "from",
        "have",
        "how",
        "into",
        "its",
        "may",
        "more",
        "must",
        "not",
        "now",
        "off",
        "one",
        "only",
        "our",
        "out",
        "over",
        "please",
        "should",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "use",
        "using",
        "want",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

# Patterns built carefully to avoid literal secret prefixes triggering scanners.
PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("home_path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")),
    (
        "private_hostname",
        re.compile(
            r"\b(?:nzxth1desktop|[A-Za-z0-9-]+\.(?:ts\.net|local|internal))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "secret_token",
        re.compile(
            r"(?:\bgh"
            r"[pousr]_[A-Za-z0-9]{10,}\b"
            r"|\bsk"
            r"-[A-Za-z0-9_-]{12,}\b"
            r"|\bxox"
            r"[baprs]-[A-Za-z0-9-]{10,}\b"
            r"|\bAI"
            r"za[A-Za-z0-9_-]{20,}\b"
            r"|\bAK"
            r"IA[0-9A-Z]{16}\b"
            r"|\bdp\."
            r"(?:pt|st)\.[A-Za-z0-9_-]{10,}\b"
            r"|fnox-place"
            r"holder-"
            r"|-----BEGIN [A-Z ]*PRIVATE "
            r"KEY-----)"
        ),
    ),
)

_REVIEW_GUARD_CACHE: Any | None = None


def _load_review_guard() -> Any:
    """Lazily load sibling agy-code-review-guard.py to reuse routes and validator."""
    global _REVIEW_GUARD_CACHE
    if _REVIEW_GUARD_CACHE is not None:
        return _REVIEW_GUARD_CACHE
    guard_path = Path(__file__).resolve().parent / "agy-code-review-guard.py"
    if not guard_path.is_file():
        raise RuntimeError(f"missing sibling guard: {guard_path.name}")
    spec = importlib.util.spec_from_file_location("agy_code_review_guard", guard_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load sibling guard: {guard_path.name}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _REVIEW_GUARD_CACHE = mod
    return mod


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _state_dir() -> Path:
    override = os.environ.get("RESEARCH_GATE_STATE_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local" / "state"
    return base / "dotfiles-v2" / "research-gate"


def _safe_session_key(session_id: str) -> str:
    if session_id not in (".", "..") and SAFE_SESSION_RE.fullmatch(session_id):
        return session_id
    return hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:24]


def _receipt_path(state_dir: Path, harness: str, session_id: str) -> Path:
    return state_dir / "sessions" / f"{harness}-{_safe_session_key(session_id)}.json"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


@contextmanager
def _file_lock(lock_path: Path) -> Generator[None, None, None]:
    _ensure_private_dir(lock_path.parent)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _append_event(
    state_dir: Path,
    *,
    harness: str,
    action: str,
    reason_code: str,
    category: str | None = None,
) -> None:
    """Append one privacy-clean telemetry row to events.jsonl under flock."""
    entry: dict[str, Any] = {
        "schema": EVENT_SCHEMA_VERSION,
        "timestamp": _utc_now_iso(),
        "harness": harness,
        "action": action,
        "reason_code": reason_code,
    }
    if category:
        entry["category"] = category
    line = json.dumps(entry, sort_keys=True) + "\n"
    events_path = state_dir / "events.jsonl"
    lock_path = state_dir / ".events.lock"
    try:
        with _file_lock(lock_path):
            fd = os.open(
                str(events_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600
            )
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
    except OSError:
        return


def _privacy_violations(value: Any, *, field: str = "") -> list[str]:
    violations: list[str] = []
    if isinstance(value, str):
        for label, pattern in PRIVACY_PATTERNS:
            if pattern.search(value):
                where = f"{field}: " if field else ""
                violations.append(
                    f"privacy check refused {where}contains disallowed {label}"
                )
    elif isinstance(value, dict):
        for idx, (k, v) in enumerate(value.items()):
            key_field = f"{field}.<key[{idx}]>" if field else f"<key[{idx}]>"
            violations.extend(_privacy_violations(str(k), field=key_field))
            val_field = f"{field}.[{idx}]" if field else f"[{idx}]"
            if isinstance(k, str) and k in SAFE_FIELD_KEYS:
                val_field = f"{field}.{k}" if field else k
            violations.extend(_privacy_violations(v, field=val_field))
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            violations.extend(_privacy_violations(item, field=f"{field}[{idx}]"))
    return violations


def _is_todo_placeholder(text: str) -> bool:
    stripped = text.strip().upper().rstrip(".:!")
    return stripped == "TODO" or stripped.startswith(("TODO ", "TODO:"))


def _stem(word: str) -> str:
    if len(word) >= 5 and word.endswith("es"):
        return word[:-2]
    if len(word) >= 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in TOKEN_RE.findall(text.lower()):
        if len(raw) < 3 or raw in STOPWORDS:
            continue
        tokens.add(_stem(raw))
    return tokens


def question_text_sha256(question_text: str) -> str:
    normalized = " ".join(question_text.lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _extract_tool_call(harness: str, payload: dict[str, Any]) -> tuple[str, Any]:
    if harness == "agy":
        tc = payload.get("toolCall")
        if isinstance(tc, dict):
            name = tc.get("name")
            args = tc.get("args")
            return (name if isinstance(name, str) else ""), args
        name = payload.get("tool_name")
        return (name if isinstance(name, str) else ""), payload.get("tool_input")
    name = payload.get("tool_name")
    return (name if isinstance(name, str) else ""), payload.get("tool_input")


def _extract_session_id(harness: str, payload: dict[str, Any]) -> str:
    if harness in ("claude", "codex"):
        raw = payload.get("session_id")
        return raw.strip() if isinstance(raw, str) and raw.strip() else ""
    for key in ("conversationId", "conversation_id"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    art = payload.get("artifactDirectoryPath")
    if isinstance(art, str) and art.strip():
        name = Path(os.path.expanduser(art.strip())).name
        if name and name not in (".", ".."):
            return name
    tr = payload.get("transcriptPath")
    if isinstance(tr, str) and tr.strip():
        parts = Path(os.path.expanduser(tr.strip())).parts
        if ".system_generated" in parts:
            idx = parts.index(".system_generated")
            if idx >= 1:
                candidate = parts[idx - 1]
                if candidate and candidate not in ("/", ".", ".."):
                    return candidate
    return ""


def _extract_questions_text(args: Any) -> tuple[str, str]:
    """Return (normalized_prompt_text_for_hash, full_text_for_topic_matching)."""
    if not isinstance(args, dict):
        return "", ""
    questions = args.get("questions")
    if not isinstance(questions, list):
        return "", ""
    prompt_parts: list[str] = []
    topic_parts: list[str] = []
    for item in questions:
        if not isinstance(item, dict):
            continue
        for key in ("question", "prompt", "title"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                prompt_parts.append(val.strip())
                topic_parts.append(val.strip())
        header = item.get("header")
        if isinstance(header, str) and header.strip():
            topic_parts.append(header.strip())
        opts = item.get("options")
        if isinstance(opts, list):
            for opt in opts:
                if isinstance(opt, str) and opt.strip():
                    label = PROS_CONS_SPLIT_RE.split(opt, maxsplit=1)[0].strip()
                    if label:
                        topic_parts.append(label)
                elif isinstance(opt, dict):
                    for okey in ("label", "text", "description"):
                        oval = opt.get(okey)
                        if isinstance(oval, str) and oval.strip():
                            topic_parts.append(oval.strip())
    return "\n".join(prompt_parts), " ".join(topic_parts)


def _topic_matches(topic: str, question_text: str) -> tuple[bool, str]:
    topic_tokens = _tokenize(topic)
    if not topic_tokens:
        return False, "receipt topic contains no searchable keywords"
    q_tokens = _tokenize(question_text)
    overlap = topic_tokens & q_tokens
    needed = 1 if len(topic_tokens) == 1 else min(2, len(topic_tokens))
    if len(overlap) < needed:
        return (
            False,
            f"receipt topic '{topic}' does not match this question "
            f"(matched {len(overlap)}/{needed} required keywords)",
        )
    return True, ""


def _validate_research_entries(research: Any) -> list[str]:
    if not isinstance(research, list) or not research:
        return ["research must be a non-empty list of route entries"]
    crg = _load_review_guard()
    todo_problems = crg._research_todo_problems(research)
    if todo_problems:
        return list(todo_problems)
    problems: list[str] = []
    clean_entries: list[dict[str, Any]] = []
    seen_decisions = False
    for idx, entry in enumerate(research):
        where = f"$.research[{idx}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: entry must be an object")
            continue
        extra_keys = sorted(set(entry) - ALLOWED_RESEARCH_KEYS)
        if extra_keys:
            problems.append(f"{where}: unexpected key(s) {', '.join(extra_keys)}")
            continue
        route = entry.get("route")
        result = entry.get("result")
        if not isinstance(route, str) or not ROUTE_NAME_RE.fullmatch(route):
            problems.append(f"{where}.route: invalid route name")
            continue
        if not isinstance(result, str) or result not in VALID_RESULTS:
            problems.append(
                f"{where}.result: must be one of used, no-hit, failed, not-applicable"
            )
            continue
        query = entry.get("query", "")
        note = entry.get("note", "")
        if not isinstance(query, str) or not isinstance(note, str):
            problems.append(f"{where}: query and note must be strings")
            continue
        if route == "decisions":
            seen_decisions = True
        clean_entries.append(
            {"route": route, "query": query, "result": result, "note": note}
        )
    if problems:
        return problems
    if not seen_decisions:
        problems.append(
            "$.research: missing Route 0 'decisions' (grep docs/decisions/ first)"
        )
    problems.extend(crg._research_problems(clean_entries))
    return problems


def _validate_exception_fields(*, category: str, topic: str, reason: str) -> list[str]:
    problems: list[str] = []
    if category not in EXCEPTION_CATEGORIES:
        allowed = ", ".join(sorted(EXCEPTION_CATEGORIES))
        problems.append(f"invalid exception category '{category}'; allowed: {allowed}")
    if len(topic.strip()) < MIN_TOPIC_LEN or not _tokenize(topic):
        problems.append(
            f"topic must be at least {MIN_TOPIC_LEN} chars with searchable keywords"
        )
    stripped_reason = reason.strip()
    if len(stripped_reason) < MIN_EXCEPTION_REASON_LEN:
        problems.append(
            f"exception reason must be at least {MIN_EXCEPTION_REASON_LEN} characters"
        )
    elif _is_todo_placeholder(stripped_reason):
        problems.append("exception reason cannot be a TODO placeholder")
    return problems


def _allow_output(harness: str) -> dict[str, Any]:
    return {"decision": "allow"} if harness == "agy" else {}


def _deny_output(harness: str, reason: str) -> dict[str, Any]:
    if harness == "agy":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _fix_hint(harness: str, session_id: str) -> str:
    sid = session_id or "<session-id>"
    return (
        f"Record research: `{HOOK_CMD_LABEL} --record --harness {harness} "
        f'--session {sid} --topic "<topic>" --file <receipt.json>`. '
        f"Template: `{HOOK_CMD_LABEL} --print-template`. "
        f"Urgent exception (security, data-loss, or owner-only only): "
        f"`{HOOK_CMD_LABEL} --exception --harness {harness} --session {sid} "
        f'--category <security|data-loss|owner-only> --topic "<topic>" '
        f'--reason "<why>"`.'
    )


def _evaluate_question(
    *,
    harness: str,
    session_id: str,
    prompt_text: str,
    topic_text: str,
    state_dir: Path,
) -> tuple[bool, str, str, str | None]:
    """Return (allowed, reason_text, reason_code, exception_category)."""
    q_hash = question_text_sha256(prompt_text or topic_text)
    rpath = _receipt_path(state_dir, harness, session_id)
    lock_path = state_dir / ".sessions.lock"

    with _file_lock(lock_path):
        if rpath.is_symlink():
            return (
                False,
                "Research gate refused this owner question: session receipt path is "
                f"a symlink (corrupt or unsafe target). Overwrite it with a valid receipt. "
                f"{_fix_hint(harness, session_id)}",
                "corrupt_receipt",
                None,
            )
        if not rpath.exists():
            return (
                False,
                "Research gate refused this owner question: no research receipt found "
                f"for this session. {_fix_hint(harness, session_id)}",
                "missing_receipt",
                None,
            )
        try:
            raw = rpath.read_text(encoding="utf-8")
            receipt = json.loads(raw)
        except (OSError, ValueError):
            return (
                False,
                "Research gate refused this owner question: session receipt file is "
                f"corrupt or unreadable. Overwrite it with a valid receipt. "
                f"{_fix_hint(harness, session_id)}",
                "corrupt_receipt",
                None,
            )

        if not isinstance(receipt, dict) or receipt.get("schema") != SCHEMA_VERSION:
            return (
                False,
                "Research gate refused this owner question: session receipt has an "
                f"invalid schema. Overwrite it with a valid receipt. "
                f"{_fix_hint(harness, session_id)}",
                "invalid_schema",
                None,
            )

        extra_top = sorted(set(receipt) - ALLOWED_RECEIPT_KEYS)
        if extra_top:
            return (
                False,
                "Research gate refused this owner question: session receipt has "
                f"{len(extra_top)} unexpected top-level key(s). Overwrite it with a "
                f"valid receipt. {_fix_hint(harness, session_id)}",
                "invalid_schema",
                None,
            )

        expected_key = _safe_session_key(session_id)
        if (
            receipt.get("harness") != harness
            or receipt.get("session_key") != expected_key
        ):
            return (
                False,
                "Research gate refused this owner question: receipt ownership "
                "(harness/session_key) does not match this session. Record a receipt "
                f"for this session. {_fix_hint(harness, session_id)}",
                "receipt_owner_mismatch",
                None,
            )

        mode = receipt.get("mode")
        if mode not in ("research", "exception"):
            return (
                False,
                "Research gate refused this owner question: receipt mode is invalid. "
                f"{_fix_hint(harness, session_id)}",
                "invalid_mode",
                None,
            )

        topic = receipt.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            return (
                False,
                "Research gate refused this owner question: receipt topic is missing. "
                f"{_fix_hint(harness, session_id)}",
                "invalid_topic",
                None,
            )

        # Validate receipt contents BEFORE checking consumption/topic so bad data is always flagged.
        category: str | None = None
        if mode == "research":
            problems = _validate_research_entries(receipt.get("research"))
            if problems:
                return (
                    False,
                    "Research gate refused this owner question: incomplete research "
                    f"receipt ({'; '.join(problems[:6])}). "
                    f"{_fix_hint(harness, session_id)}",
                    "incomplete_research",
                    None,
                )
        else:
            raw_cat = receipt.get("category")
            raw_reason = receipt.get("reason")
            category = raw_cat if isinstance(raw_cat, str) else ""
            reason_str = raw_reason if isinstance(raw_reason, str) else ""
            exc_problems = _validate_exception_fields(
                category=category, topic=topic, reason=reason_str
            )
            if exc_problems:
                return (
                    False,
                    "Research gate refused this owner question: invalid exception "
                    f"receipt ({'; '.join(exc_problems)}). "
                    f"{_fix_hint(harness, session_id)}",
                    "invalid_exception",
                    None,
                )

        # Privacy check on loaded receipt (covers tampered on-disk receipts).
        priv = _privacy_violations(receipt)
        if priv:
            return (
                False,
                "Research gate refused this owner question: receipt failed privacy "
                f"check ({priv[0]}). Overwrite it without secrets, private hostnames, "
                f"or home paths. {_fix_hint(harness, session_id)}",
                "privacy_violation",
                None,
            )

        # Single-use consumption check, allowing formatting-only retries of the same question.
        raw_consumed = receipt.get("consumed", False)
        if not isinstance(raw_consumed, bool):
            return (
                False,
                "Research gate refused this owner question: corrupt receipt "
                f"('consumed' must be boolean). {_fix_hint(harness, session_id)}",
                "corrupt_receipt",
                None,
            )
        if raw_consumed:
            prev_hash = receipt.get("consumed_question_sha256")
            consumed_at = _parse_iso_ts(receipt.get("consumed_at"))
            retries = receipt.get("retry_count", 0)
            if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
                return (
                    False,
                    "Research gate refused this owner question: corrupt receipt "
                    f"('retry_count' must be a non-negative integer). "
                    f"{_fix_hint(harness, session_id)}",
                    "corrupt_receipt",
                    None,
                )
            elapsed = (
                (datetime.now(timezone.utc) - consumed_at).total_seconds()
                if consumed_at is not None
                else -1.0
            )
            within_window = 0.0 <= elapsed <= RETRY_WINDOW_SEC
            if (
                prev_hash == q_hash
                and within_window
                and retries < MAX_SAME_QUESTION_RETRIES
            ):
                receipt["retry_count"] = retries + 1
                _atomic_write_json(rpath, receipt)
                return (
                    True,
                    "",
                    "same_question_retry",
                    category if mode == "exception" else None,
                )
            return (
                False,
                "Research gate refused this owner question: the session receipt was "
                "already consumed by an earlier question. Record fresh research (or a "
                f"new urgent exception) for this question. {_fix_hint(harness, session_id)}",
                "receipt_consumed",
                None,
            )

        # Exact question sha256 binding when supplied.
        pinned_sha = receipt.get("question_sha256")
        if pinned_sha is not None:
            if not isinstance(pinned_sha, str) or not SHA256_RE.fullmatch(pinned_sha):
                return (
                    False,
                    "Research gate refused this owner question: receipt question_sha256 "
                    f"is invalid. {_fix_hint(harness, session_id)}",
                    "invalid_question_sha256",
                    None,
                )
            if pinned_sha != q_hash:
                return (
                    False,
                    "Research gate refused this owner question: receipt question_sha256 "
                    "does not match this question text. Record a receipt for this "
                    f"question. {_fix_hint(harness, session_id)}",
                    "question_sha256_mismatch",
                    None,
                )
        else:
            ok, why = _topic_matches(topic, topic_text or prompt_text)
            if not ok:
                return (
                    False,
                    f"Research gate refused this owner question: {why}. "
                    f"{_fix_hint(harness, session_id)}",
                    "topic_mismatch",
                    None,
                )

        # Mark receipt consumed atomically before allowing.
        receipt["consumed"] = True
        receipt["consumed_at"] = _utc_now_iso()
        receipt["consumed_question_sha256"] = q_hash
        receipt["retry_count"] = 0
        _atomic_write_json(rpath, receipt)

    if mode == "exception":
        return True, "", "exception_allowed", category
    return True, "", "research_allowed", None


def _run_hook(raw_stdin: str, harness: str) -> dict[str, Any]:
    state_dir = _state_dir()
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except ValueError:
        sys.stderr.write("research-question-gate: invalid stdin JSON (failing open)\n")
        _append_event(
            state_dir,
            harness=harness,
            action="hook_error",
            reason_code="invalid_stdin_json",
        )
        return _allow_output(harness)

    if not isinstance(payload, dict):
        return _allow_output(harness)

    tool_name, args = _extract_tool_call(harness, payload)
    if tool_name not in QUESTION_TOOLS.get(harness, frozenset()):
        return _allow_output(harness)

    session_id = _extract_session_id(harness, payload)
    if not session_id:
        sys.stderr.write(
            "research-question-gate: missing session id in hook payload (failing open)\n"
        )
        _append_event(
            state_dir,
            harness=harness,
            action="hook_error",
            reason_code="missing_session_id",
        )
        return _allow_output(harness)

    prompt_text, topic_text = _extract_questions_text(args)
    allowed, reason, reason_code, category = _evaluate_question(
        harness=harness,
        session_id=session_id,
        prompt_text=prompt_text,
        topic_text=topic_text,
        state_dir=state_dir,
    )
    if allowed:
        if reason_code == "same_question_retry":
            action = "allow_retry"
        elif reason_code == "exception_allowed":
            action = "allow_exception"
        else:
            action = "allow_research"
        _append_event(
            state_dir,
            harness=harness,
            action=action,
            reason_code=reason_code,
            category=category,
        )
        return _allow_output(harness)

    _append_event(
        state_dir,
        harness=harness,
        action="refuse",
        reason_code=reason_code,
    )
    return _deny_output(harness, reason)


def _cmd_print_template() -> int:
    crg = _load_review_guard()
    routes = ("decisions", *crg.STAGE1_RESEARCH_ROUTES)
    template = {
        "research": [
            {"route": route, "query": "TODO", "result": "TODO", "note": ""}
            for route in routes
        ]
    }
    sys.stdout.write(json.dumps(template, indent=2) + "\n")
    return 0


def _cmd_record(args: argparse.Namespace) -> int:
    session = args.session.strip()
    topic = args.topic.strip()
    if len(topic) < MIN_TOPIC_LEN or not _tokenize(topic):
        sys.stderr.write(
            f"error: --topic must be at least {MIN_TOPIC_LEN} chars with searchable keywords\n"
        )
        return 1
    if args.question_sha256 is not None and not SHA256_RE.fullmatch(
        args.question_sha256
    ):
        sys.stderr.write("error: --question-sha256 must be 64 lowercase hex chars\n")
        return 1

    if args.file == "-":
        raw = sys.stdin.read()
    else:
        try:
            raw = Path(os.path.expanduser(args.file)).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            sys.stderr.write(f"error: cannot read receipt file: {exc}\n")
            return 1
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        sys.stderr.write(f"error: invalid JSON receipt input: {exc}\n")
        return 1

    if isinstance(parsed, dict) and "research" in parsed:
        research = parsed["research"]
    elif isinstance(parsed, list):
        research = parsed
    else:
        sys.stderr.write(
            "error: receipt input must be a JSON object with 'research' or a JSON array\n"
        )
        return 1

    priv = _privacy_violations(
        {"topic": topic, "research": research, "session": session}
    )
    if priv:
        sys.stderr.write("error: " + "; ".join(priv) + "\n")
        return 1

    problems = _validate_research_entries(research)
    if problems:
        sys.stderr.write("error: incomplete research: " + "; ".join(problems) + "\n")
        return 1

    session_key = _safe_session_key(session)
    receipt: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "mode": "research",
        "harness": args.harness,
        "session_key": session_key,
        "topic": topic,
        "created_at": _utc_now_iso(),
        "research": research,
        "consumed": False,
    }
    if args.question_sha256 is not None:
        receipt["question_sha256"] = args.question_sha256

    state_dir = _state_dir()
    rpath = _receipt_path(state_dir, args.harness, session)
    with _file_lock(state_dir / ".sessions.lock"):
        _atomic_write_json(rpath, receipt)

    sys.stdout.write(
        json.dumps(
            {
                "ok": True,
                "mode": "research",
                "harness": args.harness,
                "session_key": session_key,
                "topic": topic,
                "routes": len(research),
            }
        )
        + "\n"
    )
    return 0


def _cmd_exception(args: argparse.Namespace) -> int:
    session = args.session.strip()
    topic = args.topic.strip()
    reason = args.reason.strip()
    if args.question_sha256 is not None and not SHA256_RE.fullmatch(
        args.question_sha256
    ):
        sys.stderr.write("error: --question-sha256 must be 64 lowercase hex chars\n")
        return 1

    problems = _validate_exception_fields(
        category=args.category, topic=topic, reason=reason
    )
    if problems:
        sys.stderr.write("error: " + "; ".join(problems) + "\n")
        return 1

    priv = _privacy_violations(
        {
            "topic": topic,
            "reason": reason,
            "session": session,
        }
    )
    if priv:
        sys.stderr.write("error: " + "; ".join(priv) + "\n")
        return 1

    session_key = _safe_session_key(session)
    receipt: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "mode": "exception",
        "harness": args.harness,
        "session_key": session_key,
        "category": args.category,
        "topic": topic,
        "reason": reason,
        "created_at": _utc_now_iso(),
        "consumed": False,
    }
    if args.question_sha256 is not None:
        receipt["question_sha256"] = args.question_sha256

    state_dir = _state_dir()
    rpath = _receipt_path(state_dir, args.harness, session)
    with _file_lock(state_dir / ".sessions.lock"):
        _atomic_write_json(rpath, receipt)

    sys.stdout.write(
        json.dumps(
            {
                "ok": True,
                "mode": "exception",
                "harness": args.harness,
                "session_key": session_key,
                "category": args.category,
                "topic": topic,
            }
        )
        + "\n"
    )
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    state_dir = _state_dir()
    events_path = state_dir / "events.jsonl"
    days = max(0, args.days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    refusals = 0
    allows_research = 0
    allows_exception = 0
    allows_retry = 0
    hook_errors = 0
    corrupt_events = 0
    by_harness: dict[str, int] = {}
    by_reason_code: dict[str, int] = {}
    exceptions_by_category: dict[str, int] = {}

    if events_path.is_file():
        for raw_line in events_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            if not raw_line.strip():
                continue
            try:
                rec = json.loads(raw_line)
            except ValueError:
                corrupt_events += 1
                continue
            if not isinstance(rec, dict):
                corrupt_events += 1
                continue
            ts = _parse_iso_ts(rec.get("timestamp"))
            if days > 0 and (ts is None or ts < cutoff):
                continue
            action = rec.get("action")
            harness = rec.get("harness")
            reason_code = rec.get("reason_code")
            if isinstance(harness, str) and harness:
                by_harness[harness] = by_harness.get(harness, 0) + 1
            if isinstance(reason_code, str) and reason_code:
                by_reason_code[reason_code] = by_reason_code.get(reason_code, 0) + 1
            if action == "refuse":
                refusals += 1
            elif action == "allow_research":
                allows_research += 1
            elif action == "allow_exception":
                allows_exception += 1
                cat = rec.get("category")
                if isinstance(cat, str) and cat:
                    exceptions_by_category[cat] = exceptions_by_category.get(cat, 0) + 1
            elif action == "allow_retry":
                allows_retry += 1
            elif action == "hook_error":
                hook_errors += 1

    summary = {
        "days": days,
        "refusals": refusals,
        "allows_research": allows_research,
        "allows_exception": allows_exception,
        "allows_retry": allows_retry,
        "hook_errors": hook_errors,
        "corrupt_events": corrupt_events,
        "by_harness": by_harness,
        "by_reason_code": by_reason_code,
        "exceptions_by_category": exceptions_by_category,
    }
    if args.json:
        sys.stdout.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(
            f"Research gate stats (last {days}d): "
            f"refusals={refusals} allows_research={allows_research} "
            f"allows_exception={allows_exception} allows_retry={allows_retry} "
            f"hook_errors={hook_errors} corrupt_events={corrupt_events}\n"
        )
        if exceptions_by_category:
            cats = ", ".join(
                f"{k}={v}" for k, v in sorted(exceptions_by_category.items())
            )
            sys.stdout.write(f"Exceptions by category: {cats}\n")
    return 0


def _check_hooks_json(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "research-question-gate" not in data:
        raise AssertionError(f"missing 'research-question-gate' in {path}")
    block = data["research-question-gate"]
    pre_handlers = block.get("PreToolUse") if isinstance(block, dict) else None
    if not isinstance(pre_handlers, list) or len(pre_handlers) != 1:
        raise AssertionError(f"expected exactly 1 PreToolUse handler in {path}")
    first = pre_handlers[0]
    matcher = first.get("matcher", "") if isinstance(first, dict) else ""
    if matcher != "ask_question":
        raise AssertionError(f"unexpected PreToolUse matcher: {matcher!r}")
    inner = first.get("hooks") if isinstance(first, dict) else None
    if not isinstance(inner, list) or len(inner) != 1:
        raise AssertionError(f"expected exactly 1 PreToolUse inner hook in {path}")
    cmd = inner[0].get("command", "") if isinstance(inner[0], dict) else ""
    if (
        not isinstance(cmd, str)
        or "research-question-gate.py" not in cmd
        or "--harness agy" not in cmd
    ):
        raise AssertionError(f"unexpected hook command: {cmd!r}")
    try:
        tokens = shlex.split(cmd)
    except ValueError as exc:
        raise AssertionError(f"hook command could not be parsed: {cmd!r}") from exc
    script_tok = next(
        (t for t in tokens if "research-question-gate.py" in t),
        "",
    )
    if (
        script_tok != "./hooks/research-question-gate.py"
        or "/Users/" in cmd
        or "/home/" in cmd
    ):
        raise AssertionError(f"hook command must be portable relative path: {cmd!r}")


def _run_self_check(hooks_json_path: Path | None) -> list[str]:
    checks: list[str] = []
    crg = _load_review_guard()
    if "local" not in crg.STAGE1_RESEARCH_ROUTES:
        raise AssertionError("sibling review guard missing canonical routes")
    checks.append("sibling_review_guard_loaded")

    old_env = os.environ.get("RESEARCH_GATE_STATE_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["RESEARCH_GATE_STATE_DIR"] = tmp
        try:
            # Missing receipt refused across all 3 harnesses.
            for h, t, key, inner in (
                ("claude", "AskUserQuestion", "tool_name", "tool_input"),
                ("codex", "request_user_input", "tool_name", "tool_input"),
            ):
                p = json.dumps(
                    {
                        "session_id": f"sc-{h}",
                        key: t,
                        inner: {"questions": [{"question": "Use LRU cache policy?"}]},
                    }
                )
                out = _run_hook(p, h)
                dec = out.get("hookSpecificOutput", {}).get("permissionDecision")
                if dec != "deny":
                    raise AssertionError(f"{h} missing receipt must deny: {out}")
            agy_p = json.dumps(
                {
                    "conversationId": "sc-agy",
                    "toolCall": {
                        "name": "ask_question",
                        "args": {"questions": [{"question": "Use LRU cache policy?"}]},
                    },
                }
            )
            agy_out = _run_hook(agy_p, "agy")
            if agy_out.get("decision") != "deny":
                raise AssertionError(f"agy missing receipt must deny: {agy_out}")
            checks.append("missing_receipt_refused_all_harnesses")

            # Non-question tool passes silently.
            bash_out = _run_hook(
                json.dumps(
                    {"session_id": "sc-b", "tool_name": "Bash", "tool_input": {}}
                ),
                "claude",
            )
            if bash_out != {}:
                raise AssertionError(f"non-question tool must pass: {bash_out}")
            checks.append("non_question_tool_allowed")
        finally:
            if old_env is None:
                os.environ.pop("RESEARCH_GATE_STATE_DIR", None)
            else:
                os.environ["RESEARCH_GATE_STATE_DIR"] = old_env

    if hooks_json_path is not None:
        _check_hooks_json(hooks_json_path)
        checks.append("hooks_json_registered")
    return checks


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Gate owner questions on a session research receipt (#1706)."
    )
    parser.add_argument(
        "--harness",
        choices=("agy", "claude", "codex"),
        default="agy",
        help="Harness payload format (default: agy).",
    )
    parser.add_argument("--print-template", action="store_true")
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--exception", action="store_true")
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--check-hooks-json", type=Path, default=None)
    parser.add_argument("--session", default="")
    parser.add_argument("--topic", default="")
    parser.add_argument("--category", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--file", default="-")
    parser.add_argument("--question-sha256", default=None)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.self_check:
        try:
            checks = _run_self_check(args.check_hooks_json)
        except Exception as exc:
            sys.stderr.write(f"research-question-gate self-check failed: {exc}\n")
            return 1
        crg = _load_review_guard()
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "verified_at": crg._format_ns_timestamp(),
                    "checks": checks,
                }
            )
            + "\n"
        )
        return 0

    if args.print_template:
        return _cmd_print_template()

    if args.record:
        if not args.session.strip() or not args.topic.strip():
            sys.stderr.write("error: --record requires --session and --topic\n")
            return 1
        return _cmd_record(args)

    if args.exception:
        if (
            not args.session.strip()
            or not args.topic.strip()
            or not args.category.strip()
        ):
            sys.stderr.write(
                "error: --exception requires --session, --topic, and --category\n"
            )
            return 1
        return _cmd_exception(args)

    if args.stats:
        return _cmd_stats(args)

    # Hook mode: fail open on any unexpected internal failure so sessions are never trapped.
    try:
        raw = sys.stdin.read()
        result = _run_hook(raw, args.harness)
    except Exception as exc:
        sys.stderr.write(
            f"research-question-gate: internal error ({exc.__class__.__name__}); failing open\n"
        )
        try:
            _append_event(
                _state_dir(),
                harness=args.harness,
                action="hook_error",
                reason_code=f"exception:{exc.__class__.__name__}",
            )
        except Exception:
            pass
        result = _allow_output(args.harness)

    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
