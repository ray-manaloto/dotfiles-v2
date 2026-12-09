"""Lost-message reconciliation for owner requests: `intake:reconcile`.

Scans recent user-role messages in AgentsView (the pc hub server first, the
local SQLite/daemon path as a named [U] degrade when the server is
unreachable), keeps the request-like ones, hashes each with
``<!-- intake:<sha12> -->``, and matches it against open+closed GitHub issues
in ray-manaloto/dotfiles-v2, active PLAN_IDs from worktree mise.local.toml
files, and board messages when `vb` answers. Check mode always exits 0 and
produces a schema-validated report; ``--create-issues`` (never with the
default ``--dry-run``) opens one ``intake``-labelled issue per unmatched
request, carrying the marker so repeat runs dedupe. See
docs/request-intake.md for the protocol.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

_IMPLEMENTATION_ROOT = Path(__file__).resolve().parents[2]
_GENERATED_LIB = _IMPLEMENTATION_ROOT / "unix/home/.config/mise/lib"
if str(_GENERATED_LIB) not in sys.path:
    sys.path.insert(0, str(_GENERATED_LIB))

from dotfiles_py.generated.common.envelope_schema import (  # noqa: E402
    CommonReturnCode,
    ReturnEntry,
)
from dotfiles_py.generated.request_intake_schema import (  # noqa: E402
    IntakeErrorCode,
    IntakeErrorEntry,
    IntakeMatchKind,
    IntakeReconcileResponse,
    IntakeRequest,
    IntakeRequestStatus,
    IntakeSource,
)

REPO = "ray-manaloto/dotfiles-v2"
DEFAULT_SERVER = "https://nzxth1desktop.tail7ab6eb.ts.net/agentsview"
COMMAND_TIMEOUT_S = 30
REPO_ROOT = _IMPLEMENTATION_ROOT

_MARKER = re.compile(r"<!-- intake:([0-9a-f]{12}) -->")
_WS = re.compile(r"\s+")
_SYNTHETIC_PREFIXES = (
    "<background-result",
    "<system-update",
    "<system-reminder",
    "<tool_result",
    "<tool-result",
    "[tool_result",
    "result of dev.",
    "tool ran without output",
    # Agent-to-agent reports injected as user-role messages are not owner
    # requests (live-run noise, 2026-12-08).
    "you are a subagent spawned by another session",
    "you are a subagent spawned",
    "you are the builder",
    "lander verified",
    "subq review of your",
)
_IMPERATIVE_VERBS = frozenset(
    {
        "add",
        "build",
        "check",
        "change",
        "create",
        "deploy",
        "ensure",
        "fix",
        "implement",
        "investigate",
        "make",
        "please",
        "remove",
        "review",
        "run",
        "set",
        "update",
        "write",
    }
)

Runner = Callable[[Sequence[str]], tuple[int, str, str]]


def normalize_text(text: str) -> str:
    return _WS.sub(" ", text).strip()


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode()).hexdigest()[:12]


def marker_for(content_hash_value: str) -> str:
    return f"<!-- intake:{content_hash_value} -->"


def extract_marker(text: str) -> str | None:
    match = _MARKER.search(text)
    return match.group(1) if match else None


def is_request_like(text: str) -> bool:
    """Heuristic gate: imperative or long user messages are requests.

    Synthetic harness context (background results, system updates, tool
    results), already-marked messages, and short chatter never qualify.
    """
    normalized = normalize_text(text)
    lowered = normalized.lower()
    if lowered.startswith(_SYNTHETIC_PREFIXES):
        return False
    if "<background-result" in lowered[:300] or extract_marker(normalized):
        return False
    if len(normalized) < 20:
        return False
    first_word = re.split(r"[^a-z]", lowered, maxsplit=1)[0]
    if first_word in _IMPERATIVE_VERBS:
        return True
    if len(normalized) >= 120:
        return True
    return "?" in normalized and len(normalized) >= 60


def _parse_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)


def extract_requests(
    messages: Sequence[dict[str, Any]], cutoff: dt.datetime
) -> tuple[list[dict[str, Any]], int, int]:
    """Filter raw AgentsView messages down to deduped request rows."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    scanned = 0
    skipped = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        scanned += 1
        content = message.get("content")
        stamp = _parse_timestamp(message.get("timestamp"))
        if (
            not isinstance(content, str)
            or message.get("is_system")
            or stamp is None
            or stamp < cutoff
            or not is_request_like(content)
        ):
            skipped += 1
            continue
        digest = content_hash(content)
        if digest in seen:
            skipped += 1
            continue
        seen.add(digest)
        normalized = normalize_text(content)
        rows.append(
            {
                "content_hash": digest,
                "marker": marker_for(digest),
                "session_id": str(message.get("session_id") or "unknown"),
                "ordinal": int(message["ordinal"])
                if isinstance(message.get("ordinal"), int)
                else 0,
                "timestamp": str(message.get("timestamp")),
                "snippet": normalized[:200],
                "text": normalized[:4000],
            }
        )
    return rows, scanned, skipped


def _default_runner(argv: Sequence[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def _run(runner: Runner, argv: Sequence[str]) -> tuple[int, str, str]:
    try:
        return runner(argv)
    except Exception as exc:  # a dead CLI must degrade, never crash check mode
        return 127, "", str(exc)


def _server_args(server_url: str | None, token_file: Path | None) -> list[str] | None:
    if not server_url or token_file is None or not token_file.is_file():
        return None
    return ["--server", server_url, "--server-token-file", str(token_file)]


def fetch_sessions(
    runner: Runner,
    hours: int,
    server_args: list[str] | None,
    errors: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], IntakeSource]:
    """List recent sessions on the server, falling back to local on any failure."""
    since = f"{hours}h"
    attempts: list[tuple[IntakeSource, list[str]]] = []
    if server_args:
        attempts.append(
            (
                IntakeSource.AGENTSVIEW_SERVER,
                [
                    "agentsview",
                    "session",
                    "list",
                    "--since",
                    since,
                    "--json",
                    "--limit",
                    "50",
                    *server_args,
                ],
            )
        )
    attempts.append(
        (
            IntakeSource.AGENTSVIEW_LOCAL,
            [
                "agentsview",
                "session",
                "list",
                "--since",
                since,
                "--json",
                "--limit",
                "50",
            ],
        )
    )
    for index, (source, argv) in enumerate(attempts):
        rc, stdout, stderr = _run(runner, argv)
        if rc == 0:
            try:
                payload = json.loads(stdout)
            except ValueError:
                payload = None
            sessions = payload.get("sessions") if isinstance(payload, dict) else None
            if isinstance(sessions, list):
                if source is IntakeSource.AGENTSVIEW_LOCAL and server_args:
                    errors.append(
                        {
                            "code": IntakeErrorCode.ERR_AGENTS_VIEW_DEGRADED,
                            "message": (
                                "[U] agentsview server unreachable; local "
                                "SQLite/daemon fallback answered"
                            ),
                            "detail": {"stderr_tail": stderr.strip()[-300:]},
                        }
                    )
                elif source is IntakeSource.AGENTSVIEW_LOCAL and index:
                    errors.append(
                        {
                            "code": IntakeErrorCode.ERR_AGENTS_VIEW_DEGRADED,
                            "message": "[U] agentsview server attempt failed; local fallback answered",
                            "detail": {"stderr_tail": stderr.strip()[-300:]},
                        }
                    )
                return [s for s in sessions if isinstance(s, dict)], source
        if source is IntakeSource.AGENTSVIEW_SERVER:
            continue
    errors.append(
        {
            "code": IntakeErrorCode.ERR_AGENTS_VIEW_UNAVAILABLE,
            "message": "[U] agentsview server and local fallback both failed",
            "detail": None,
        }
    )
    return [], IntakeSource.AGENTSVIEW_LOCAL


def fetch_messages(
    runner: Runner,
    session_id: str,
    server_args: list[str] | None,
    max_messages: int,
) -> list[dict[str, Any]]:
    argv = [
        "agentsview",
        "session",
        "messages",
        session_id,
        "--role",
        "user",
        "--direction",
        "desc",
        "--limit",
        str(max_messages),
        "--json",
    ]
    if server_args:
        argv.extend(server_args)
    rc, stdout, _stderr = _run(runner, argv)
    if rc != 0:
        # Retry once without the server flags: a server-mode session list can
        # still degrade per-call.
        rc, stdout, _stderr = _run(
            runner,
            [
                "agentsview",
                "session",
                "messages",
                session_id,
                "--role",
                "user",
                "--direction",
                "desc",
                "--limit",
                str(max_messages),
                "--json",
            ],
        )
    if rc != 0:
        return []
    try:
        payload = json.loads(stdout)
    except ValueError:
        return []
    messages = payload.get("messages") if isinstance(payload, dict) else None
    return (
        [m for m in messages if isinstance(m, dict)]
        if isinstance(messages, list)
        else []
    )


def fetch_issues(
    runner: Runner,
    errors: list[dict[str, Any]],
    issues_cache: Path | None = None,
) -> list[dict[str, Any]]:
    argv = [
        "gh",
        "issue",
        "list",
        "--repo",
        REPO,
        "--state",
        "all",
        "--limit",
        "200",
        "--json",
        "number,title,body,state,url",
    ]
    rc, stdout, stderr = _run(runner, argv)
    if rc == 0:
        try:
            payload = json.loads(stdout)
        except ValueError:
            payload = None
        if isinstance(payload, list):
            return [i for i in payload if isinstance(i, dict)]
    if issues_cache is not None and issues_cache.is_file():
        try:
            payload = json.loads(issues_cache.read_text(encoding="utf-8"))
        except OSError, ValueError:
            payload = None
        if isinstance(payload, list):
            return [i for i in payload if isinstance(i, dict)]
    errors.append(
        {
            "code": IntakeErrorCode.ERR_GH_UNAVAILABLE,
            "message": "[U] gh issue list failed; matching ran without issue data",
            "detail": {"stderr_tail": stderr.strip()[-300:]},
        }
    )
    return []


def active_plan_texts(repo_root: Path) -> dict[str, str]:
    """PLAN_ID -> bounded plan-markdown text, from sibling worktree pins."""
    plan_ids: dict[str, Path] = {}
    roots = [repo_root, *sorted(repo_root.parent.glob("dotfiles-v2*"))]
    for root in roots:
        pin = root / "mise.local.toml"
        if not pin.is_file():
            continue
        try:
            text = pin.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r'PLAN_ID\s*=\s*"([^"]+)"', text)
        if match:
            plan_ids.setdefault(match.group(1), root)
    texts: dict[str, str] = {}
    for plan_id, root in plan_ids.items():
        chunks: list[str] = []
        plan_dir = root / ".planning" / plan_id
        if plan_dir.is_dir():
            for md in sorted(plan_dir.glob("*.md"))[:10]:
                try:
                    chunks.append(
                        md.read_text(encoding="utf-8", errors="replace")[:50000]
                    )
                except OSError:
                    continue
        texts[plan_id] = "\n".join(chunks)
    return texts


def fetch_board_text(runner: Runner, errors: list[dict[str, Any]]) -> str:
    rc, stdout, _stderr = _run(runner, ["vb", "read"])
    if rc != 0:
        errors.append(
            {
                "code": IntakeErrorCode.ERR_BOARD_UNAVAILABLE,
                "message": "[U] vb read failed; board matching skipped",
                "detail": None,
            }
        )
        return ""
    return stdout


def match_request(
    row: dict[str, Any],
    issues: Sequence[dict[str, Any]],
    plan_texts: dict[str, str],
    board_text: str,
) -> tuple[IntakeRequestStatus, IntakeMatchKind, str | None]:
    marker = row["marker"]
    digest = row["content_hash"]
    for issue in issues:
        haystack = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
        if marker in haystack or digest in haystack:
            number = issue.get("number")
            return (
                IntakeRequestStatus.TRACKED,
                IntakeMatchKind.ISSUE,
                str(number) if isinstance(number, int) else None,
            )
    for plan_id, plan_text in plan_texts.items():
        if plan_id in row["text"] or marker in plan_text or digest in plan_text:
            return IntakeRequestStatus.TRACKED, IntakeMatchKind.PLAN, plan_id
    if marker in board_text or digest in board_text:
        return IntakeRequestStatus.TRACKED, IntakeMatchKind.BOARD, "board"
    return IntakeRequestStatus.UNMATCHED, IntakeMatchKind.NONE, None


def create_issue(
    runner: Runner, row: dict[str, Any], errors: list[dict[str, Any]]
) -> int | None:
    body = (
        f"{row['marker']}\n\n"
        f"Source: agentsview session `{row['session_id']}` ordinal "
        f"{row['ordinal']} at {row['timestamp']}.\n\n"
        f"> {row['text'][:2000]}"
    )
    rc, stdout, stderr = _run(
        runner,
        [
            "gh",
            "issue",
            "create",
            "--repo",
            REPO,
            "--title",
            row["snippet"][:80],
            "--body",
            body,
            "--label",
            "intake",
        ],
    )
    match = re.search(r"/issues/(\d+)", stdout)
    if rc != 0 or not match:
        errors.append(
            {
                "code": IntakeErrorCode.ERR_GH_UNAVAILABLE,
                "message": f"[U] gh issue create failed for {row['content_hash']}",
                "detail": {"stderr_tail": stderr.strip()[-300:]},
            }
        )
        return None
    return int(match.group(1))


def _envelope() -> tuple[str, int]:
    ns = time.time_ns()
    stamp = dt.datetime.fromtimestamp(ns / 1_000_000_000).astimezone()
    offset = stamp.strftime("%z") or "+0000"
    text = stamp.strftime("%Y%m%dT%H%M%S") + f".{ns % 1_000_000_000:09d}" + offset
    return text, ns


def reconcile(
    *,
    hours: int = 24,
    runner: Runner | None = None,
    now: dt.datetime | None = None,
    repo_root: Path | None = None,
    server_url: str | None = DEFAULT_SERVER,
    token_file: Path | None = None,
    create_issues: bool = False,
    dry_run: bool = True,
    no_board: bool = False,
    issues_cache: Path | None = None,
    max_sessions: int = 25,
    max_messages: int = 100,
    plan_texts: dict[str, str] | None = None,
) -> IntakeReconcileResponse:
    run = runner or _default_runner
    root = repo_root or REPO_ROOT
    moment = now or dt.datetime.now(dt.UTC)
    cutoff = moment - dt.timedelta(hours=hours)
    token = token_file
    if token is None:
        token = Path.home() / ".config" / "agentsview" / "server-token"
    server_args = _server_args(server_url, token)

    errors: list[dict[str, Any]] = []
    sessions, source = fetch_sessions(run, hours, server_args, errors)
    scanned_messages = 0
    skipped_count = 0
    rows: list[dict[str, Any]] = []
    seen_digests: set[str] = set()
    for session in sessions[:max_sessions]:
        session_id = session.get("id")
        if not isinstance(session_id, str) or not session_id:
            continue
        messages = fetch_messages(
            run,
            session_id,
            server_args if source is IntakeSource.AGENTSVIEW_SERVER else None,
            max_messages,
        )
        found, scanned, skipped = extract_requests(messages, cutoff)
        scanned_messages += scanned
        skipped_count += skipped
        for row in found:
            if row["content_hash"] in seen_digests:
                skipped_count += 1
                continue
            seen_digests.add(row["content_hash"])
            rows.append(row)

    issues = fetch_issues(run, errors, issues_cache)
    plans = plan_texts if plan_texts is not None else active_plan_texts(root)
    board_text = "" if no_board else fetch_board_text(run, errors)

    requests: list[IntakeRequest] = []
    would_create = 0
    for row in rows:
        status, kind, ref = match_request(row, issues, plans, board_text)
        created: int | None = None
        if status is IntakeRequestStatus.UNMATCHED:
            if create_issues and not dry_run:
                created = create_issue(run, row, errors)
                if created is not None:
                    status = IntakeRequestStatus.TRACKED
                    kind = IntakeMatchKind.ISSUE
                    ref = str(created)
            elif create_issues:
                would_create += 1
        requests.append(
            IntakeRequest(
                content_hash=row["content_hash"],
                marker=row["marker"],
                session_id=row["session_id"],
                ordinal=row["ordinal"],
                timestamp=row["timestamp"],
                snippet=row["snippet"],
                status=status,
                matched_kind=kind,
                matched_ref=ref,
                created_issue_number=created,
            )
        )

    unmatched = sum(1 for r in requests if r.status is IntakeRequestStatus.UNMATCHED)
    tracked = len(requests) - unmatched
    stamp, ns = _envelope()
    message = (
        f"intake:reconcile scanned {scanned_messages} user messages in "
        f"{len(sessions[:max_sessions])} sessions; {tracked} tracked, "
        f"{unmatched} unmatched"
    )
    if would_create:
        message += f"; --dry-run would create {would_create} issue(s)"
    return IntakeReconcileResponse(
        window_hours=hours,
        source=source,
        scanned_sessions=min(len(sessions), max_sessions),
        scanned_messages=scanned_messages,
        skipped_count=skipped_count,
        requests=requests,
        unmatched_count=unmatched,
        tracked_count=tracked,
        timestamp=stamp,
        timestamp_unix_ns=ns,
        errors=[IntakeErrorEntry(**e) for e in errors],
        returns=[
            ReturnEntry(
                code=CommonReturnCode.RET_DRY_RUN
                if create_issues and dry_run
                else CommonReturnCode.RET_OK,
                message=message,
                detail=None,
            )
        ],
    )


def format_table(response: IntakeReconcileResponse) -> str:
    lines = [
        f"intake:reconcile window={response.window_hours}h "
        f"source={response.source.value} scanned={response.scanned_sessions} "
        f"sessions/{response.scanned_messages} messages "
        f"skipped={response.skipped_count} tracked={response.tracked_count} "
        f"unmatched={response.unmatched_count}"
    ]
    for entry in response.errors:
        lines.append(f"  [U] {entry.code.value}: {entry.message or ''}".rstrip())
    for request in response.requests:
        ref = request.matched_ref or "-"
        created = (
            f" created=#{request.created_issue_number}"
            if request.created_issue_number
            else ""
        )
        lines.append(
            f"  {request.content_hash} {request.status.value:9s} "
            f"{request.matched_kind.value:6s} {ref:24s}{created}  "
            f"{request.snippet[:90]}"
        )
    return "\n".join(lines) + "\n"


def _fallback_response(message: str) -> IntakeReconcileResponse:
    stamp, ns = _envelope()
    return IntakeReconcileResponse(
        window_hours=24,
        source=IntakeSource.AGENTSVIEW_LOCAL,
        scanned_sessions=0,
        scanned_messages=0,
        skipped_count=0,
        requests=[],
        unmatched_count=0,
        tracked_count=0,
        timestamp=stamp,
        timestamp_unix_ns=ns,
        errors=[
            IntakeErrorEntry(
                code=IntakeErrorCode.ERR_UNKNOWN, message=message, detail=None
            )
        ],
        returns=[
            ReturnEntry(code=CommonReturnCode.RET_OK, message=message, detail=None)
        ],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--create-issues", action="store_true")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--no-dry-run", dest="dry_run", action="store_false")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--no-board", action="store_true")
    parser.add_argument("--issues-cache", type=Path, default=None)
    parser.add_argument("--server-url", default=DEFAULT_SERVER)
    parser.add_argument("--token-file", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.hours < 1:
        parser.error("--hours must be >= 1")
    try:
        response = reconcile(
            hours=args.hours,
            create_issues=args.create_issues,
            dry_run=args.dry_run,
            no_board=args.no_board,
            issues_cache=args.issues_cache,
            server_url=args.server_url,
            token_file=args.token_file,
        )
    except Exception as exc:  # check mode never crashes
        response = _fallback_response(f"[U] intake:reconcile failed: {exc}")
    payload = response.model_dump(mode="json", exclude_none=False)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if args.json:
        sys.stdout.write(json.dumps(payload) + "\n")
    else:
        sys.stdout.write(format_table(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
