#!/usr/bin/env python3
"""Cross-harness PreToolUse guard requiring research before owner questions (#1706).

Refuses Claude Code AskUserQuestion, Codex request_user_input /
request_user_input_async, and Antigravity ask_question until the session holds
an unconsumed, topic-matched research receipt (Route 0 ``decisions`` plus the
routes from ``agy-code-review-guard.py``) or a single-use urgent exception
(security, data-loss, owner-only) with a written reason.

Allow emits ``{}`` in Claude/Codex so approval prompts stay untouched. Corrupt
receipts are refused; hook self-failures fail open. Stdlib; Python 3.9.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = "dotfiles-v2/research-question-receipt/1"
EVENT_SCHEMA = "dotfiles-v2/research-question-event/1"
EXCEPTION_CATEGORIES = frozenset({"security", "data-loss", "owner-only"})
QUESTION_TOOLS = {
    "claude": frozenset({"AskUserQuestion"}),
    "codex": frozenset({"request_user_input", "request_user_input_async"}),
    "agy": frozenset({"ask_question"}),
}
STOPWORDS = frozenset(
    {
        "and",
        "are",
        "can",
        "for",
        "from",
        "have",
        "how",
        "into",
        "not",
        "our",
        "should",
        "that",
        "the",
        "this",
        "use",
        "using",
        "what",
        "when",
        "where",
        "which",
        "with",
        "would",
        "you",
        "your",
    }
)
SAFE_SESSION_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
TOKEN_RE = re.compile(r"[a-z0-9]+")
PROS_CONS_RE = re.compile(r"(?:^|\s+(?:—|--|-|\|)\s+)Pros\s*:", re.I)
# Split prefixes so secret scanners never flag this file itself.
PRIVACY_PATTERNS = (
    ("home_path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")),
    (
        "private_hostname",
        re.compile(r"\b[\w-]+\.(?:ts\.net|local|internal)\b", re.I),
    ),
    (
        "secret_token",
        re.compile(
            r"(?:\bgh[pousr]_\w{10,}|\bgithub_"
            r"pat_\w{20,}|\bsk-[\w-]{12,}|\bxox[baprs]-[\w-]{10,}|\bAIza[\w-]{20,}|\bAKIA[0-9A-Z]{16}\b|\bdp\.(?:pt|st)\.[\w-]{10,}|fnox-placeholder-|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
        ),
    ),
)
HOOK_CMD = "python3 -I -B ~/.gemini/config/hooks/research-question-gate.py"
_CRG: Any = None


def _load_crg() -> Any:
    global _CRG
    if _CRG is None:
        path = Path(__file__).resolve().parent / "agy-code-review-guard.py"
        spec = importlib.util.spec_from_file_location("agy_code_review_guard", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {path.name}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CRG = mod
    return _CRG


def _state_dir() -> Path:
    raw = os.environ.get("RESEARCH_GATE_STATE_DIR", "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    return (
        Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local/state"
    ) / "dotfiles-v2/research-gate"


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(
        timezone.utc
    )


def _session_key(sid: str) -> str:
    if sid not in (".", "..") and SAFE_SESSION_RE.fullmatch(sid):
        return sid
    return hashlib.sha256(sid.encode("utf-8", errors="replace")).hexdigest()[:24]


@contextmanager
def _lock(path: Path, timeout: float = 5.0) -> Generator[None, None, None]:
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise TimeoutError("lock timeout") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_json(path: Path, data: dict[str, Any]) -> None:
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _log_event(
    state: Path, harness: str, action: str, code: str, cat: str | None = None
) -> None:
    row: dict[str, Any] = {
        "schema": EVENT_SCHEMA,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "harness": harness,
        "action": action,
        "reason_code": code,
    }
    if cat:
        row["category"] = cat
    data = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    try:
        with _lock(state / ".events.lock"):
            fd = os.open(
                str(state / "events.jsonl"),
                os.O_CREAT | os.O_WRONLY | os.O_APPEND,
                0o600,
            )
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
    except OSError:
        pass


def _privacy_errors(val: Any, field: str = "") -> list[str]:
    if isinstance(val, str):
        where = f"{field}: " if field else ""
        return [
            f"privacy check refused {where}disallowed {k}"
            for k, p in PRIVACY_PATTERNS
            if p.search(val)
        ]
    if isinstance(val, dict):
        return [
            e
            for i, (k, v) in enumerate(val.items())
            for e in _privacy_errors(str(k), f"{field}.<key[{i}]>")
            + _privacy_errors(v, f"{field}.[{i}]")
        ]
    if isinstance(val, list):
        return [
            e for i, v in enumerate(val) for e in _privacy_errors(v, f"{field}[{i}]")
        ]
    return []


def _tokenize(text: str) -> set[str]:
    return {
        w[:-2]
        if len(w) >= 5 and w.endswith("es")
        else (w[:-1] if len(w) >= 4 and w.endswith("s") and not w.endswith("ss") else w)
        for w in TOKEN_RE.findall(text.lower())
        if len(w) >= 3 and w not in STOPWORDS
    }


def _extract_questions(args: Any) -> list[tuple[str, str, str]]:
    items = args.get("questions") if isinstance(args, dict) else None
    extracted: list[tuple[str, str, str]] = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        prompts = [
            item[k].strip()
            for k in ("question", "prompt", "title")
            if isinstance(item.get(k), str) and item[k].strip()
        ]
        topics = list(prompts)
        ident = list(prompts)
        if isinstance(item.get("header"), str) and item["header"].strip():
            h = item["header"].strip()
            topics.append(h)
            ident.append(h)
        opts = item.get("options")
        for opt in opts if isinstance(opts, list) else ():
            if isinstance(opt, str) and opt.strip():
                label = PROS_CONS_RE.split(opt, maxsplit=1)[0].strip()
                if label:
                    topics.append(label)
                    ident.append(label)
            elif isinstance(opt, dict):
                for k in ("label", "text"):
                    if isinstance(opt.get(k), str) and opt[k].strip():
                        label = PROS_CONS_RE.split(opt[k], maxsplit=1)[0].strip()
                        if label:
                            topics.append(label)
                            ident.append(label)
        extracted.append(("\n".join(prompts), " ".join(topics), " | ".join(ident)))
    return extracted or [("", "", "")]


def _topic_ok(topic: str, q_text: str) -> bool:
    t = _tokenize(topic)
    return bool(t) and len(t & _tokenize(q_text)) >= (
        1 if len(t) == 1 else min(2, len(t))
    )


def _validate_research(research: Any) -> list[str]:
    crg = _load_crg()
    todo = crg._research_todo_problems(research)
    if todo:
        return list(todo)
    errs = crg._schema_errors(
        research,
        crg.STAGE1_SCHEMA["properties"]["research"],
        "$.research",
        crg.STAGE1_SCHEMA,
    )
    if errs:
        return list(errs)
    problems = list(crg._research_problems(research))
    if not research or research[0].get("route") != "decisions":
        problems.insert(0, "Route 0 'decisions' must be searched first")
    elif (
        research[0].get("result") not in ("used", "no-hit", "failed")
        or not str(research[0].get("query") or "").strip()
    ):
        problems.insert(
            0,
            "Route 0 'decisions' must use result used/no-hit/failed with a non-empty query",
        )
    return problems


def _validate_exception(cat: str, topic: str, reason: str) -> list[str]:
    errs = []
    if cat not in EXCEPTION_CATEGORIES:
        errs.append("invalid category; allowed: data-loss, owner-only, security")
    if len(topic.strip()) < 5 or not _tokenize(topic):
        errs.append("topic must be >= 5 chars with searchable keywords")
    if len(reason.strip()) < 15 or reason.strip().upper().startswith("TODO"):
        errs.append("reason must be >= 15 non-TODO characters")
    return errs


def _hint(harness: str, sid: str) -> str:
    safe_sid = (
        sid
        if SAFE_SESSION_RE.fullmatch(sid) and not _privacy_errors(sid)
        else "<session-id>"
    )
    return (
        f'Record research: `{HOOK_CMD} --record --harness {harness} --session {safe_sid} --topic "<topic>" --file <receipt.json>`. '
        f"Template: `{HOOK_CMD} --print-template`. "
        f'Urgent exception: `{HOOK_CMD} --exception --harness {harness} --session {safe_sid} --category <security|data-loss|owner-only> --topic "<topic>" --reason "<why>"`.'
    )


def _evaluate(
    harness: str,
    sid: str,
    questions: list[tuple[str, str, str]],
    state: Path,
) -> tuple[bool, str, str, str | None]:
    ident_text = "\n".join(
        ident or prompt or topic for prompt, topic, ident in questions
    )
    q_hash = hashlib.sha256(
        " ".join(ident_text.lower().split()).encode("utf-8", errors="replace")
    ).hexdigest()
    rpath = state / "sessions" / f"{harness}-{_session_key(sid)}.json"
    hint = _hint(harness, sid)
    with _lock(state / ".sessions.lock"):
        if not rpath.exists():
            return (
                False,
                f"no receipt for this session. {hint}",
                "missing_receipt",
                None,
            )
        try:
            rec = json.loads(rpath.read_text("utf-8"))
        except (OSError, ValueError):
            return False, f"receipt file is corrupt. {hint}", "corrupt_receipt", None
        mode, topic = (
            (rec.get("mode"), rec.get("topic"))
            if isinstance(rec, dict)
            else (None, None)
        )
        if (
            not isinstance(rec, dict)
            or rec.get("schema") != SCHEMA
            or mode not in ("research", "exception")
            or not isinstance(topic, str)
            or not topic.strip()
        ):
            return (
                False,
                f"invalid receipt schema or topic. {hint}",
                "invalid_schema",
                None,
            )
        cat = str(rec.get("category") or "") if mode == "exception" else None
        errs = (
            _validate_research(rec.get("research"))
            if mode == "research"
            else _validate_exception(cat or "", topic, str(rec.get("reason") or ""))
        )
        if errs:
            code = "incomplete_research" if mode == "research" else "invalid_exception"
            return (
                False,
                f"{code.replace('_', ' ')} ({'; '.join(errs[:6])}). {hint}",
                code,
                None,
            )
        if not all(_topic_ok(topic, t or p) for p, t, _ in questions):
            return (
                False,
                f"receipt topic '{topic}' does not match all questions. {hint}",
                "topic_mismatch",
                None,
            )
        if rec.get("consumed"):
            ts = _parse_ts(rec.get("consumed_at"))
            retries = rec.get("retry_count", 0)
            elapsed = (datetime.now(timezone.utc) - ts).total_seconds() if ts else -1.0
            if (
                rec.get("consumed_question_sha256") == q_hash
                and isinstance(retries, int)
                and 0.0 <= elapsed <= 120
                and retries < 2
            ):
                rec["retry_count"] = retries + 1
                _write_json(rpath, rec)
                return True, "", "same_question_retry", cat
            return False, f"receipt already consumed. {hint}", "receipt_consumed", None
        rec.update(
            consumed=True,
            consumed_at=datetime.now(timezone.utc).isoformat(),
            consumed_question_sha256=q_hash,
            retry_count=0,
        )
        _write_json(rpath, rec)
    return (
        True,
        "",
        "exception_allowed" if mode == "exception" else "research_allowed",
        cat,
    )


def _run_hook(raw: str, harness: str) -> dict[str, Any]:
    allow: dict[str, Any] = {"decision": "allow"} if harness == "agy" else {}
    state = _state_dir()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        sys.stderr.write("research-question-gate: invalid stdin JSON (failing open)\n")
        _log_event(state, harness, "hook_error", "invalid_stdin_json")
        return allow
    if not isinstance(payload, dict):
        return allow
    if harness == "agy" and isinstance(payload.get("toolCall"), dict):
        tool, args = (
            payload["toolCall"].get("name", ""),
            payload["toolCall"].get("args"),
        )
        sid = str(
            payload.get("conversationId") or payload.get("conversation_id") or ""
        ).strip()
    else:
        tool, args = payload.get("tool_name", ""), payload.get("tool_input")
        sid = str(payload.get("session_id") or "").strip()
    if not isinstance(tool, str) or tool not in QUESTION_TOOLS[harness]:
        return allow
    if not sid:
        sys.stderr.write("research-question-gate: missing session id (failing open)\n")
        _log_event(state, harness, "hook_error", "missing_session_id")
        return allow
    ok, msg, code, cat = _evaluate(harness, sid, _extract_questions(args), state)
    if ok:
        act = {
            "same_question_retry": "allow_retry",
            "exception_allowed": "allow_exception",
        }.get(code, "allow_research")
        _log_event(state, harness, act, code, cat)
        return allow
    _log_event(state, harness, "refuse", code)
    reason = f"Research gate refused this question: {msg}"
    return (
        {"decision": "deny", "reason": reason}
        if harness == "agy"
        else {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


def _cmd_save(args: argparse.Namespace, mode: str) -> int:
    sid, topic = args.session.strip(), args.topic.strip()
    rec: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "harness": args.harness,
        "topic": topic,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "consumed": False,
    }
    if mode == "research":
        if not sid or len(topic) < 5 or not _tokenize(topic):
            sys.stderr.write("error: --session and --topic (>= 5 chars) required\n")
            return 1
        if args.file == "-" and sys.stdin.isatty():
            sys.stderr.write(
                "error: stdin is a terminal; pass --file <path> or pipe receipt JSON\n"
            )
            return 1
        try:
            raw = (
                sys.stdin.read()
                if args.file == "-"
                else Path(args.file).read_text("utf-8")
            )
            parsed = json.loads(raw)
        except (OSError, ValueError) as exc:
            detail = (
                (exc.strerror or type(exc).__name__)
                if isinstance(exc, OSError)
                else str(exc)
            )
            sys.stderr.write(f"error: cannot read receipt JSON: {detail}\n")
            return 1
        research = parsed.get("research") if isinstance(parsed, dict) else parsed
        errs = _privacy_errors(
            {"topic": topic, "research": research, "session": sid}
        ) or _validate_research(research)
        rec["research"] = research
    else:
        reason = args.reason.strip()
        errs = (
            ([] if sid else ["--session is required"])
            + _validate_exception(args.category, topic, reason)
            + _privacy_errors({"topic": topic, "reason": reason, "session": sid})
        )
        rec.update(category=args.category, reason=reason)
    if errs:
        sys.stderr.write("error: " + "; ".join(errs) + "\n")
        return 1
    state = _state_dir()
    with _lock(state / ".sessions.lock"):
        _write_json(
            state / "sessions" / f"{args.harness}-{_session_key(sid)}.json", rec
        )
    sys.stdout.write(
        json.dumps(
            {
                "ok": True,
                "mode": mode,
                "harness": args.harness,
                **({"category": args.category} if mode == "exception" else {}),
            }
        )
        + "\n"
    )
    return 0


def _cmd_stats(days: int, as_json: bool) -> int:
    days = max(0, days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    actions, by_harness, by_reason, exc_cats = (
        Counter(),
        Counter(),
        Counter(),
        Counter(),
    )
    events = _state_dir() / "events.jsonl"
    if events.is_file():
        for line in events.read_text("utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = _parse_ts(rec.get("timestamp"))
            if days > 0 and (ts is None or ts < cutoff):
                continue
            if isinstance(rec.get("harness"), str) and rec["harness"]:
                by_harness[rec["harness"]] += 1
            if isinstance(rec.get("reason_code"), str) and rec["reason_code"]:
                by_reason[rec["reason_code"]] += 1
            if isinstance(rec.get("action"), str):
                actions[rec["action"]] += 1
                if rec["action"] == "allow_exception" and isinstance(
                    rec.get("category"), str
                ):
                    exc_cats[rec["category"]] += 1
    counts = {
        k: actions[v]
        for k, v in (
            ("refusals", "refuse"),
            ("allows_research", "allow_research"),
            ("allows_exception", "allow_exception"),
            ("allows_retry", "allow_retry"),
            ("hook_errors", "hook_error"),
        )
    }
    if as_json:
        sys.stdout.write(
            json.dumps(
                {
                    "days": days,
                    **counts,
                    "by_harness": dict(by_harness),
                    "by_reason_code": dict(by_reason),
                    "exceptions_by_category": dict(exc_cats),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    else:
        sys.stdout.write(
            f"Research gate stats ({days}d): "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + "\n"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Gate owner questions on research (#1706).")
    p.add_argument("--harness", choices=("agy", "claude", "codex"), default="agy")
    for flag in ("print-template", "record", "exception", "stats", "json"):
        p.add_argument(f"--{flag}", action="store_true")
    for flag, default in (
        ("session", ""),
        ("topic", ""),
        ("category", ""),
        ("reason", ""),
        ("file", "-"),
    ):
        p.add_argument(f"--{flag}", default=default)
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args(argv)
    if args.print_template:
        routes = ("decisions", *_load_crg().STAGE1_RESEARCH_ROUTES)
        sys.stdout.write(
            json.dumps(
                {
                    "research": [
                        {"route": r, "query": "TODO", "result": "TODO", "note": ""}
                        for r in routes
                    ]
                },
                indent=2,
            )
            + "\n"
        )
        return 0
    if args.record or args.exception:
        return _cmd_save(args, "research" if args.record else "exception")
    if args.stats:
        return _cmd_stats(args.days, args.json)
    if sys.stdin.isatty():
        sys.stderr.write("research-question-gate: stdin is a terminal (failing open)\n")
        _log_event(_state_dir(), args.harness, "hook_error", "stdin_is_tty")
        result: dict[str, Any] = {"decision": "allow"} if args.harness == "agy" else {}
        sys.stdout.write(json.dumps(result) + "\n")
        return 0
    try:
        result = _run_hook(sys.stdin.read(), args.harness)
    except Exception as exc:
        sys.stderr.write(
            f"research-question-gate: {exc.__class__.__name__} (failing open)\n"
        )
        _log_event(
            _state_dir(),
            args.harness,
            "hook_error",
            f"exception:{exc.__class__.__name__}",
        )
        result = {"decision": "allow"} if args.harness == "agy" else {}
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
