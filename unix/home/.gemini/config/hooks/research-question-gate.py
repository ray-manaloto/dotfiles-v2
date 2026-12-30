#!/usr/bin/env python3
"""Cross-harness PreToolUse guard requiring research before owner questions (#1706).

Refuses AskUserQuestion, request_user_input(_async), and ask_question until the
session holds an unconsumed, topic-matched research receipt (Route 0 decisions
plus agy-code-review-guard routes) or a single-use urgent exception. Allow emits
{} in Claude/Codex. Corrupt receipts refuse; self-failures fail open. Py 3.9.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import select
import stat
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
EXCEPTIONS = frozenset({"security", "data-loss", "owner-only"})
TOOLS = {
    "claude": frozenset({"AskUserQuestion"}),
    "codex": frozenset({"request_user_input", "request_user_input_async"}),
    "agy": frozenset({"ask_question"}),
}
# fmt: off
STOPWORDS = frozenset({
    "about", "add", "after", "all", "already", "also", "always", "and", "any", "approach",
    "are", "before", "both", "but", "can", "choice", "choices", "choose", "cons", "continue",
    "could", "default", "did", "does", "done", "each", "even", "every", "first", "for",
    "from", "get", "give", "had", "has", "have", "here", "how", "into", "its", "just",
    "keep", "last", "later", "leave", "let", "like", "make", "many", "may", "might",
    "more", "most", "much", "must", "need", "never", "new", "next", "not", "now", "off",
    "once", "one", "only", "option", "options", "other", "our", "out", "over", "own",
    "pick", "preferred", "proceed", "pros", "put", "recommended", "same", "select", "shall",
    "should", "show", "some", "soon", "stay", "still", "such", "take", "than", "that",
    "the", "them", "then", "there", "these", "they", "this", "those", "today", "too", "two",
    "until", "use", "using", "very", "want", "was", "way", "were", "what", "when", "where",
    "which", "while", "who", "why", "will", "with", "would", "yes", "yet", "you", "your",
})
# fmt: on
SAFE_SESSION_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
TOKEN_RE = re.compile(r"[a-z0-9]+")
# Split prefixes so scanners ignore this file. Shared token shapes come from
# ~/.config/mise/lib/project_harness_overrides.py (_TOKEN_SHAPES).
PRIVACY_PATTERNS = (
    ("home_path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")),
    ("private_hostname", re.compile(r"\b[\w-]+\.(?:ts\.net|local|internal)\b", re.I)),
    (
        "tailnet_address",
        re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    ),
    (
        "secret_token",
        re.compile(
            r"(?:\bts" r"key-[\w-]{4,}|\bdp\.(?:pt|st)\.[\w.-]{4,}|fnox-placeholder-)"
        ),
    ),
)
HOOK_CMD = "python3 -I -B ~/.gemini/config/hooks/research-question-gate.py"
_MODS: dict[str, Any] = {}


def _load(name: str, rel: str = "") -> Any:
    if name not in _MODS:
        here = Path(__file__).resolve()
        if rel:
            if len(here.parents) <= 3:
                raise RuntimeError(f"cannot resolve {name}")
            path = here.parents[3] / rel
        else:
            path = here.parent / f"{name}.py"
        spec = (
            importlib.util.spec_from_file_location(name, path)
            if path.is_file()
            else None
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {path.name}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MODS[name] = mod
    return _MODS[name]


def _state_dir() -> Path:
    if raw := os.environ.get("RESEARCH_GATE_STATE_DIR", "").strip():
        return Path(os.path.expanduser(raw))
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".local/state"
    return base / "dotfiles-v2/research-gate"


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    try:
        dt = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
    except ValueError:
        return None
    tz = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return tz.astimezone(timezone.utc)


def _session_key(sid: str) -> str:
    if sid not in (".", "..") and SAFE_SESSION_RE.fullmatch(sid):
        return sid
    return hashlib.sha256(sid.encode("utf-8", errors="replace")).hexdigest()[:24]


def _read_fd(fd: int, timeout: float = 5.0, max_bytes: int = 1_048_576) -> str:
    st = os.fstat(fd)
    if stat.S_ISREG(st.st_mode) and st.st_size > max_bytes:
        raise ValueError("input exceeds size limit")
    chunks, total, deadline = [], 0, time.monotonic() + max(0.0, timeout)
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0 or not select.select([fd], [], [], rem)[0]:
            raise TimeoutError("input read timed out")
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            continue
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("input exceeds size limit")
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _read_stdin(
    timeout: float = 5.0, max_bytes: int = 1_048_576, deadline: float | None = None
) -> str:
    if sys.stdin.isatty():
        raise ValueError("stdin is a terminal")
    fd = sys.stdin.fileno()
    m = os.fstat(fd).st_mode
    if not (stat.S_ISFIFO(m) or stat.S_ISREG(m) or stat.S_ISSOCK(m)):
        raise ValueError("stdin must be a pipe or regular file")
    t = min(2.5, deadline - time.monotonic()) if deadline is not None else timeout
    return _read_fd(fd, t, max_bytes)


def _read_file(path: str, timeout: float = 5.0, max_bytes: int = 1_048_576) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        m = os.fstat(fd).st_mode
        if not (stat.S_ISREG(m) or stat.S_ISFIFO(m)):
            raise ValueError("file must be a regular file or pipe")
        return _read_fd(fd, timeout, max_bytes)
    finally:
        os.close(fd)


@contextmanager
def _lock(path: Path, timeout: float = 5.0) -> Generator[None, None, None]:
    os.makedirs(path.parent, mode=0o700, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("lock timeout") from None
                time.sleep(min(0.05, rem))
    except BaseException:
        os.close(fd)
        raise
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
    state: Path,
    harness: str,
    action: str,
    code: str,
    cat: str | None = None,
    na: int = 0,
    timeout: float = 0.25,
) -> None:
    row: dict[str, Any] = {
        "schema": EVENT_SCHEMA,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "harness": harness,
        "action": action,
        "reason_code": code,
        **({"category": cat} if cat else {}),
        **({"not_applicable_routes": na} if na > 0 else {}),
    }
    data = (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")
    try:
        with _lock(state / ".events.lock", timeout=timeout):
            flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
            with os.fdopen(
                os.open(str(state / "events.jsonl"), flags, 0o600), "wb"
            ) as fh:
                fh.write(data)
    except OSError:
        pass


def _privacy_errors(val: Any, field: str = "") -> list[str]:
    if isinstance(val, str):
        where = f"{field}: " if field else ""
        msg = f"privacy check refused {where}disallowed "
        errs = [msg + k for k, p in PRIVACY_PATTERNS if p.search(val)]
        shapes = _load(
            "project_harness_overrides",
            ".config/mise/lib/project_harness_overrides.py",
        )._TOKEN_SHAPES
        if any(p.search(val) for p in shapes) and msg + "secret_token" not in errs:
            errs.append(msg + "secret_token")
        return errs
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
    out = set()
    for r in TOKEN_RE.findall(text.lower()):
        if len(r) >= 5 and r.endswith("ies"):
            w = r[:-3] + "y"
        elif len(r) >= 5 and r.endswith(
            ("shes", "sses", "xes", "zes", "tches", "nches", "oaches")
        ):
            w = r[:-2]
        else:
            w = (
                r[:-1]
                if len(r) >= 4 and r.endswith("s") and not r.endswith("ss")
                else r
            )
        if len(w) >= 3 and w not in STOPWORDS and r not in STOPWORDS:
            out.add(w)
    return out


def _strip_tradeoffs(text: str) -> str:
    s, iq = text.strip(), _load("agy-interactive-questions")
    cuts = [m.start() for p in (iq.PROS_RE, iq.CONS_RE) if (m := p.search(s))]
    return (s[: min(cuts)] if cuts else s).rstrip(" —-:|")


def _norm(val: Any) -> Any:
    if isinstance(val, str):
        return " ".join(val.lower().split())
    if isinstance(val, dict):
        return {_norm(str(k)): _norm(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_norm(v) for v in val]
    return val


def _payload_hash(research: Any) -> str:
    norm = _norm(research)
    if isinstance(norm, list) and norm:
        cleaned = [
            {k: v for k, v in e.items() if not (k in ("note", "query") and v == "")}
            if isinstance(e, dict)
            else e
            for e in norm
        ]
        rest = sorted(
            cleaned[1:],
            key=lambda e: json.dumps(e, sort_keys=True, ensure_ascii=True),
        )
        norm = [cleaned[0], *rest]
    raw = json.dumps(norm, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def _consumed_hashes(rec: Any) -> list[str]:
    if not isinstance(rec, dict):
        return []
    raw = rec.get("consumed_payload_hashes")
    out = [h for h in (raw if isinstance(raw, list) else ()) if isinstance(h, str)]
    if rec.get("consumed") is True and rec.get("mode") == "research":
        ph = _payload_hash(rec.get("research"))
        if ph not in out:
            out.append(ph)
    return out


def _extract_questions(args: Any) -> list[tuple[str, str, str]]:
    items = args.get("questions") if isinstance(args, dict) else None
    out: list[tuple[str, str, str]] = []
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        head_map = {
            k: item[k].strip()
            for k in ("question", "prompt", "title", "header")
            if isinstance(item.get(k), str) and item[k].strip()
        }
        head = list(head_map.values())
        flags = {
            k: item[k]
            for k in ("multiSelect", "is_multi_select", "multi_select", "is_other")
            if k in item
        }
        labels: list[str] = []
        opts_id: list[Any] = []
        opts = item.get("options")
        for opt in opts if isinstance(opts, list) else ():
            is_d = isinstance(opt, dict)
            raw = (
                [opt]
                if isinstance(opt, str)
                else [opt[k] for k in ("label", "text") if isinstance(opt.get(k), str)]
                if is_d
                else []
            )
            labels.extend(x for x in (_strip_tradeoffs(r) for r in raw) if x)
            if isinstance(opt, str):
                opts_id.append(opt.strip())
            elif is_d:
                entry = {
                    k: opt[k].strip()
                    for k in ("label", "text", "description")
                    if isinstance(opt.get(k), str) and opt[k].strip()
                }
                if "is_other" in opt:
                    entry["is_other"] = opt["is_other"]
                opts_id.append(entry)
        ident = json.dumps(
            _norm({"head": head_map, "flags": flags, "options": opts_id}),
            sort_keys=True,
            ensure_ascii=True,
        )
        h = " ".join(head)
        out.append((h, " ".join(head + labels), ident))
    return out or [("", "", "")]


def _topic_ok(topic: str, head: str, full: str) -> bool:
    t = _tokenize(topic)
    need = (len(t) // 2) + 1
    return bool(t and (t & _tokenize(head))) and len(t & _tokenize(full)) >= need


def _validate_research(research: Any, topic: str = "") -> list[str]:
    crg = _load("agy-code-review-guard")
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
    probs = list(crg._research_problems(research))
    first = research[0] if research else {}
    if first.get("route") != "decisions":
        probs.insert(0, "Route 0 'decisions' must be searched first")
    elif (
        first.get("result") not in ("used", "no-hit", "failed")
        or not str(first.get("query") or "").strip()
    ):
        probs.insert(0, "Route 0 'decisions' requires used/no-hit/failed + query")
    elif topic and (t := _tokenize(topic)):
        need = (len(t) // 2) + 1

        def _hit(e: dict[str, Any]) -> bool:
            return len(t & _tokenize(str(e.get("query") or ""))) >= need

        if not _hit(first):
            probs.append("Route 0 'decisions' query must match topic keywords")
        if not any(
            _hit(e)
            for e in research[1:]
            if e.get("result") == "used"
            and e.get("route") in crg.STAGE1_RESEARCH_ROUTES
        ):
            probs.append("at least one 'used' route query must match topic keywords")
    return probs


def _validate_exception(cat: str, topic: str, reason: str) -> list[str]:
    errs = []
    if cat not in EXCEPTIONS:
        errs.append("invalid category; allowed: data-loss, owner-only, security")
    if len(topic.strip()) < 5 or not _tokenize(topic):
        errs.append("topic must be >= 5 chars with searchable keywords")
    if len(reason.strip()) < 15 or reason.strip().upper().startswith("TODO"):
        errs.append("reason must be >= 15 non-TODO characters")
    return errs


def _hint(harness: str, sid: str) -> str:
    s = (
        sid
        if SAFE_SESSION_RE.fullmatch(sid) and not _privacy_errors(sid)
        else "<session-id>"
    )
    b = f"{HOOK_CMD} --harness {harness} --session {s}"
    return (
        f'Record: `{b} --record --topic "<t>" --file <receipt.json>`. '
        f"Template: `{HOOK_CMD} --print-template`. "
        f'Exception: `{b} --exception --category <security|data-loss|owner-only> --topic "<t>" --reason "<why>"`.'
    )


def _evaluate(
    harness: str,
    sid: str,
    qs: list[tuple[str, str, str]],
    state: Path,
    deadline: float | None = None,
) -> tuple[bool, str, str, str | None, int]:
    ident = "\n".join(i or h or t for h, t, i in qs)
    q_hash = hashlib.sha256(
        " ".join(ident.lower().split()).encode("utf-8", errors="replace")
    ).hexdigest()
    skey = _session_key(sid)
    rpath = state / "sessions" / f"{harness}-{skey}.json"
    lock_to = min(3.0, deadline - time.monotonic()) if deadline is not None else 5.0

    def deny(m: str, c: str) -> tuple[bool, str, str, str | None, int]:
        return False, f"{m} {_hint(harness, sid)}", c, None, 0

    with _lock(state / ".sessions.lock", timeout=lock_to):
        if not rpath.exists():
            return deny("no receipt.", "missing_receipt")
        try:
            rec = json.loads(rpath.read_text("utf-8"))
        except (OSError, ValueError):
            return deny("corrupt receipt.", "corrupt_receipt")
        is_d = isinstance(rec, dict)
        mode, topic = (rec.get("mode"), rec.get("topic")) if is_d else (None, None)
        if (
            not is_d
            or rec.get("schema") != SCHEMA
            or rec.get("harness") != harness
            or rec.get("session_key") != skey
            or not isinstance(rec.get("consumed"), bool)
            or mode not in ("research", "exception")
            or not isinstance(topic, str)
            or not topic.strip()
        ):
            return deny("invalid receipt.", "invalid_schema")
        if mode == "exception":
            cat_r, rsn_r = rec.get("category"), rec.get("reason")
            if not isinstance(cat_r, str) or not isinstance(rsn_r, str):
                return deny(
                    "invalid exception (category and reason must be strings).",
                    "invalid_exception",
                )
            cat, errs = cat_r, _validate_exception(cat_r, topic, rsn_r)
        else:
            cat, errs = None, _validate_research(rec.get("research"), topic)
        if errs:
            c = "incomplete_research" if mode == "research" else "invalid_exception"
            return deny(f"{c.replace('_', ' ')} ({'; '.join(errs[:6])}).", c)
        if not all(_topic_ok(topic, h, f or h) for h, f, _ in qs):
            return deny(f"topic '{topic}' mismatches questions.", "topic_mismatch")
        res = rec.get("research") if mode == "research" else None
        na = sum(
            isinstance(e, dict) and e.get("result") == "not-applicable"
            for e in (res or ())
        )
        if rec["consumed"]:
            ts, r = _parse_ts(rec.get("consumed_at")), rec.get("retry_count", 0)
            dt = (datetime.now(timezone.utc) - ts).total_seconds() if ts else -1.0
            ok_r = isinstance(r, int) and not isinstance(r, bool) and 0 <= r < 2
            if (
                rec.get("consumed_question_sha256") == q_hash
                and ok_r
                and 0 <= dt <= 120
            ):
                rec["retry_count"] = r + 1
                _write_json(rpath, rec)
                return True, "", "same_question_retry", cat, na
            return deny("receipt consumed.", "receipt_consumed")
        if mode == "research" and _payload_hash(res) in _consumed_hashes(rec):
            return deny("research payload already consumed.", "receipt_consumed")
        rec.update(
            consumed=True,
            consumed_at=datetime.now(timezone.utc).isoformat(),
            consumed_question_sha256=q_hash,
            retry_count=0,
        )
        if mode == "research":
            rec["consumed_payload_hashes"] = _consumed_hashes(rec)
        _write_json(rpath, rec)
    code = "exception_allowed" if mode == "exception" else "research_allowed"
    return True, "", code, cat, na


def _run_hook(
    raw: str, harness: str, deadline: float | None = None
) -> tuple[dict[str, Any], tuple[Path, str, str, str, str | None, int] | None]:
    allow: dict[str, Any] = {"decision": "allow"} if harness == "agy" else {}
    state = _state_dir()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        sys.stderr.write("research-question-gate: invalid stdin JSON (failing open)\n")
        return allow, (state, harness, "hook_error", "invalid_stdin_json", None, 0)
    if not isinstance(payload, dict):
        sys.stderr.write("research-question-gate: non-object JSON (failing open)\n")
        return allow, (state, harness, "hook_error", "invalid_stdin_json", None, 0)
    if harness == "agy" and isinstance(payload.get("toolCall"), dict):
        tc = payload["toolCall"]
        tool, args = tc.get("name", ""), tc.get("args")
        sid = str(
            payload.get("conversationId") or payload.get("conversation_id") or ""
        ).strip()
    else:
        tool, args = payload.get("tool_name", ""), payload.get("tool_input")
        sid = str(payload.get("session_id") or "").strip()
    if not isinstance(tool, str) or tool not in TOOLS[harness]:
        return allow, None
    if not sid:
        sys.stderr.write("research-question-gate: missing session id (failing open)\n")
        return allow, (state, harness, "hook_error", "missing_session_id", None, 0)
    ok, msg, code, cat, na = _evaluate(
        harness, sid, _extract_questions(args), state, deadline
    )
    if ok:
        act = {
            "same_question_retry": "allow_retry",
            "exception_allowed": "allow_exception",
        }.get(code, "allow_research")
        return allow, (state, harness, act, code, cat, na)
    reason = f"Research gate refused this question: {msg}"
    out: dict[str, Any] = (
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
    return out, (state, harness, "refuse", code, None, 0)


def _cmd_save(args: argparse.Namespace, mode: str) -> int:
    sid, topic = args.session.strip(), args.topic.strip()
    skey = _session_key(sid)
    rec: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "harness": args.harness,
        "session_key": skey,
        "topic": topic,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "consumed": False,
    }
    if mode == "research":
        if not sid or len(topic) < 5 or not _tokenize(topic):
            sys.stderr.write("error: --session and --topic with keywords required\n")
            return 1
        if not args.file:
            sys.stderr.write("error: --file <path|-> is required\n")
            return 1
        try:
            raw = (
                _read_stdin()
                if args.file in ("-", "/dev/stdin")
                else _read_file(args.file)
            )
            parsed = json.loads(raw)
        except (OSError, ValueError, TimeoutError) as exc:
            err = (
                exc.strerror or type(exc).__name__
                if isinstance(exc, OSError)
                else str(exc)
            )
            sys.stderr.write(f"error: cannot read receipt JSON: {err}\n")
            return 1
        research = parsed.get("research") if isinstance(parsed, dict) else parsed
        errs = _privacy_errors(
            {"topic": topic, "research": research, "session": sid}
        ) or _validate_research(research, topic)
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
    rpath = state / "sessions" / f"{args.harness}-{skey}.json"
    with _lock(state / ".sessions.lock"):
        old_h: list[str] = []
        if rpath.exists():
            try:
                old_h = _consumed_hashes(json.loads(rpath.read_text("utf-8")))
            except (OSError, ValueError):
                sys.stderr.write(
                    "warning: existing session receipt unreadable; resetting replay history\n"
                )
                old_h = []
        if mode == "research" and _payload_hash(rec["research"]) in old_h:
            sys.stderr.write(
                "error: research payload already consumed in this session\n"
            )
            return 1
        if old_h:
            rec["consumed_payload_hashes"] = old_h
        _write_json(rpath, rec)
    out = {"ok": True, "mode": mode, "harness": args.harness}
    if mode == "exception":
        out["category"] = args.category
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def _cmd_stats(days: int, as_json: bool) -> int:
    days = max(0, days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    actions, by_h, by_r, exc_c, na = Counter(), Counter(), Counter(), Counter(), 0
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
            if isinstance(h := rec.get("harness"), str) and h:
                by_h[h] += 1
            if isinstance(rc := rec.get("reason_code"), str) and rc:
                by_r[rc] += 1
            v = rec.get("not_applicable_routes")
            if isinstance(v, int) and not isinstance(v, bool):
                na += v
            act = rec.get("action")
            if isinstance(act, str):
                actions[act] += 1
                if act == "allow_exception" and isinstance(rec.get("category"), str):
                    exc_c[rec["category"]] += 1
    counts = {
        "refusals": actions["refuse"],
        "allows_research": actions["allow_research"],
        "allows_exception": actions["allow_exception"],
        "allows_retry": actions["allow_retry"],
        "hook_errors": actions["hook_error"],
        "not_applicable_routes": na,
    }
    if as_json:
        body = {
            "days": days,
            **counts,
            "by_harness": dict(by_h),
            "by_reason_code": dict(by_r),
            "exceptions_by_category": dict(exc_c),
        }
        sys.stdout.write(json.dumps(body, indent=2, sort_keys=True) + "\n")
    else:
        line = " ".join(f"{k}={v}" for k, v in counts.items())
        sys.stdout.write(f"Research gate stats ({days}d): {line}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Gate owner questions on research (#1706).")
    p.add_argument("--harness", choices=("agy", "claude", "codex"), default="agy")
    for f in ("print-template", "record", "exception", "stats", "json"):
        p.add_argument(f"--{f}", action="store_true")
    for f in ("session", "topic", "category", "reason", "file"):
        p.add_argument(f"--{f}", default="")
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args(argv)
    if args.print_template:
        routes = ("decisions", *_load("agy-code-review-guard").STAGE1_RESEARCH_ROUTES)
        tpl = [
            {"route": r, "query": "TODO", "result": "TODO", "note": ""} for r in routes
        ]
        sys.stdout.write(json.dumps({"research": tpl}, indent=2) + "\n")
        return 0
    if args.record or args.exception:
        return _cmd_save(args, "research" if args.record else "exception")
    if args.stats:
        return _cmd_stats(args.days, args.json)
    deadline = time.monotonic() + 5.0
    event: tuple[Path, str, str, str, str | None, int] | None = None
    try:
        res, event = _run_hook(_read_stdin(deadline=deadline), args.harness, deadline)
    except Exception as exc:
        name = exc.__class__.__name__
        sys.stderr.write(f"research-question-gate: {name} (failing open)\n")
        event = (_state_dir(), args.harness, "hook_error", f"exception:{name}", None, 0)
        res = {"decision": "allow"} if args.harness == "agy" else {}
    sys.stdout.write(json.dumps(res) + "\n")
    sys.stdout.flush()
    if event is not None:
        _log_event(*event, timeout=max(0.0, min(0.25, deadline - time.monotonic())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
