#!/usr/bin/env python3
"""Antigravity PreToolUse & Stop guard enforcing /code-review (--record) -> post-review verification (--verify) -> observed-proof completion."""

from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import json
import os
import pwd
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

NANOSECOND_TIMESTAMP_RE = re.compile(
    r"^([0-9]{8}T[0-9]{6})\.([0-9]{9})(Z|[+-][0-9]{4})$"
)
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
DOC_SUFFIXES = frozenset({".md", ".mdx", ".markdown", ".rst", ".adoc", ".txt"})
# Markdown that steers agents is behavior, not documentation: a change to it needs review.
AGENT_INSTRUCTION_NAMES = frozenset(
    {
        "agents.md",
        "agents.override.md",
        "claude.md",
        "claude.local.md",
        "codex.md",
        "copilot-instructions.md",
        "gemini.md",
        "review.md",
        "skill.md",
        "soul.md",
    }
)
AGENT_INSTRUCTION_NAME_SUFFIXES = (".instructions.md", ".prompt.md")
AGENT_INSTRUCTION_DIRS = frozenset(
    {
        ".agents",
        ".claude",
        ".codex",
        ".cursor",
        ".gemini",
        ".github",
        ".hermes",
        ".opencode",
        ".zcode",
    }
)


def _is_doc_path(path: str | Path) -> bool:
    """True only for plain documentation: a doc suffix, not an agent rule, skill or prompt.

    ``path`` should be repo-relative (git paths, or ``_repo_relative``) so that ancestor
    directories outside the repository never count.
    """
    pp = PurePosixPath(str(path).replace("\\", "/"))
    if pp.suffix.lower() not in DOC_SUFFIXES:
        return False
    name = pp.name.lower()
    if name in AGENT_INSTRUCTION_NAMES or name.endswith(
        AGENT_INSTRUCTION_NAME_SUFFIXES
    ):
        return False
    dirs = [part.lower() for part in pp.parts[:-1]]
    if name.endswith(".txt") and (
        name == "cmakelists.txt"
        or name.startswith(("requirements", "constraints"))
        or any(part in ("requirements", "constraints") for part in dirs)
    ):
        return False
    if any(part in AGENT_INSTRUCTION_DIRS for part in dirs):
        return False
    # A skill lives in skills/<name>/...; a flat docs/skills/*.md page stays a doc.
    return not any(part == "skills" for part in dirs[:-1])


EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)
RECEIPT_FILENAME = "agy-code-review-receipt.json"
VERIFY_STATE_FILENAME = ".agy-verify-gate-state.json"
MAX_STORED_RECEIPTS = 32
RECEIPT_LOCK_TIMEOUT_S = 30.0
RECEIPT_LOCK_POLL_S = 0.05
MAX_OUTPUT_TAIL = 800
MIN_PROOF_LEN = 15
MIN_EVIDENCE_LEN = 20
ZERO_SHA_RE = re.compile(r"^0+$")
OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
PREPUSH_REVIEW_ENV = "DOTFILES_PREPUSH_REVIEW"  # exported by pr:ship only after it ran tasks/py/prepush_review.py
SHIP_PUSH_ENV = "DOTFILES_PR_SHIP"
OWNER_PUSH_ENV = "DOTFILES_OWNER_PUSH"
SEPARATORS = frozenset(
    {";", "&&", "||", "|", "&", "\n", "then", "do", "else", "elif", "{", "}", "(", ")"}
)
MUTATING_GIT_SUBS = frozenset(
    {"commit", "merge", "rebase", "cherry-pick", "am", "revert", "reset"}
)
NON_VERIFY_GIT_SUBS = frozenset(
    {
        "add",
        "status",
        "diff",
        "log",
        "show",
        "branch",
        "rev-parse",
        "commit",
        "merge",
        "push",
        "rebase",
        "cherry-pick",
        "stash",
        "reset",
        "checkout",
        "switch",
        "worktree",
    }
)
NON_VERIFY_UTILS = frozenset(
    {
        "ls",
        "cat",
        "head",
        "tail",
        "rg",
        "grep",
        "find",
        "which",
        "pwd",
        "echo",
        "printf",
        "mkdir",
        "rm",
        "cp",
        "mv",
        "chmod",
        "touch",
        "ln",
        "readlink",
        "stat",
        "wc",
        "sort",
        "uniq",
        "true",
        "false",
        "sleep",
    }
)
COMPLETION_CLAIM_RE = re.compile(
    r"\b(?:done|completed|complete|fixed|shipped|merged|pushed|implemented|resolved|ready|all\s+checks\s+passed|passed\s+all)\b",
    re.IGNORECASE,
)
BLOCKER_OR_QUESTION_RE = re.compile(
    r"(?:\b(?:blocked|failed|failing|still\s+fails|cannot|unable\s+to|waiting\s+on|unresolved\s+errors?)\b|\b[1-9][0-9]*\s+errors?\b)",
    re.IGNORECASE,
)
NONZERO_VERIFY_EXIT_RE = re.compile(
    r"(?:\bCommand\s+exited\s+with\s+code\s+[1-9][0-9]*\b|\bexit\s+code[:\s]+[1-9][0-9]*\b)",
    re.IGNORECASE,
)
ZERO_EXIT_RE = re.compile(r"\bCommand\s+exited\s+with\s+code\s+0\b")
SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh"})
MAX_SHELL_UNWRAP_DEPTH = 4
LEARN_FAST_EXIT_PREFIX = "post-task /learn: no reusable customization updates needed."
PROOF_METRIC_RE = re.compile(
    r"\b(?:\d+/\d+\s+(?:passed|pass|passing|checks?|tests?|ok|green|succeeded)|exit(?:\s+code)?\s+0|0\s+(?:failed|errors?|warnings?|diagnostics?)|old_pid|new_pid|pid\s+\d+|result[=:]\s*\"?ok)\b",
    re.IGNORECASE,
)
PROOF_TOOL_RE = re.compile(
    r"\b(?:unittest|pytest|cargo\s+test|mise\s+doctor|hk\s+check|ruff|ty\s+check|agnix|--self-check|roll:(?:restart|snapshot|self|verify)|shfmt|shellcheck)\b",
    re.IGNORECASE,
)
PROOF_OUTCOME_RE = re.compile(
    r"\b(?:passed|pass|verified|clean|green|succeeded|allowed|denied)\b",
    re.IGNORECASE,
)


def _make_stop_state(
    *,
    last_user_idx: int = -2,
    last_blocked_step_idx: int = -1,
    blocks_in_turn: int = 0,
) -> dict[str, int]:
    return {
        "last_user_idx": last_user_idx,
        "last_blocked_step_idx": last_blocked_step_idx,
        "blocks_in_turn": blocks_in_turn,
    }


def _allow() -> dict[str, Any]:
    return {"decision": "allow"}


def _deny(reason: str) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _strip_inline_code(line: str) -> str:
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            tick_len = j - i
            pos = j
            close_end = -1
            while pos < n:
                if line[pos] == "`":
                    k = pos
                    while k < n and line[k] == "`":
                        k += 1
                    if k - pos == tick_len:
                        close_end = k
                        break
                    pos = k
                else:
                    pos += 1
            if close_end != -1:
                out.append(" ")
                i = close_end
                continue
            out.append(line[i:j])
            i = j
        else:
            out.append(line[i])
            i += 1
    return "".join(out)


def _strip_fenced_code(text: str) -> str:
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = FENCE_RE.match(line.rstrip("\r"))
        if match:
            marker_run, rest = match.group(1), match.group(2)
            marker = marker_run[0]
            if not fence_char:
                if not (marker == "`" and "`" in rest):
                    fence_char = marker
                    fence_len = len(marker_run)
                    continue
            elif (
                marker == fence_char
                and len(marker_run) >= fence_len
                and rest.strip(" \t") == ""
            ):
                fence_char = ""
                fence_len = 0
                continue
        if not fence_char:
            kept.append(_strip_inline_code(line))
    return "\n".join(kept)


def _unwrap_shell_command(segment: list[str]) -> str | None:
    stripped = _strip_env_prefix(segment)
    if not stripped:
        return None
    if Path(stripped[0]).name not in SHELL_WRAPPERS:
        return None
    i = 1
    has_c = False
    while i < len(stripped):
        tok = stripped[i]
        if tok == "--":
            i += 1
            break
        if tok in {"-o", "+o", "--rcfile", "--init-file"}:
            if i + 1 < len(stripped):
                i += 2
                continue
            return None
        if tok.startswith(("--rcfile=", "--init-file=", "-o=", "+o=")):
            i += 1
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            if "c" in tok[1:]:
                has_c = True
            i += 1
            continue
        if tok.startswith("+") and len(tok) > 1:
            i += 1
            continue
        break
    if has_c and i < len(stripped):
        return stripped[i]
    return None


def _split_shell_segments(command: str, *, _depth: int = 0) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";|&()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []

    raw_segments: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok in SEPARATORS:
            if cur:
                raw_segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        raw_segments.append(cur)

    if _depth >= MAX_SHELL_UNWRAP_DEPTH:
        return raw_segments

    segments: list[list[str]] = []
    for seg in raw_segments:
        inner_cmd = _unwrap_shell_command(seg)
        if inner_cmd is not None:
            inner_segs = _split_shell_segments(inner_cmd, _depth=_depth + 1)
            if inner_segs:
                segments.extend(inner_segs)
                continue
        segments.append(seg)
    return segments


def _strip_env_prefix(segment: list[str]) -> list[str]:
    idx = 0
    while idx < len(segment):
        tok = segment[idx]
        if ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        if Path(tok).name == "env":
            idx += 1
            while idx < len(segment) and segment[idx].startswith("-"):
                flag = segment[idx]
                if flag == "--":
                    idx += 1
                    break
                if flag in {"-S", "--split-string"} and idx + 1 < len(segment):
                    try:
                        expanded = shlex.split(segment[idx + 1])
                    except ValueError:
                        expanded = []
                    segment = [*segment[: idx + 2], *expanded, *segment[idx + 2 :]]
                    idx += 2
                    continue
                if flag.startswith("--split-string="):
                    try:
                        expanded = shlex.split(flag.split("=", 1)[1])
                    except ValueError:
                        expanded = []
                    segment = [*segment[: idx + 1], *expanded, *segment[idx + 1 :]]
                    idx += 1
                    continue
                if flag in {
                    "-u",
                    "--unset",
                    "-C",
                    "--chdir",
                } and idx + 1 < len(segment):
                    idx += 2
                    continue
                idx += 1
            continue
        if Path(tok).name == "exec":
            idx += 1
            continue
        break
    return segment[idx:]


def _git_output(cwd: Path, *args: str) -> tuple[int, str]:
    env = dict(os.environ)
    for var_name in _local_git_env_vars():
        env.pop(var_name, None)
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return proc.returncode, proc.stdout.strip()


def _resolve_repo_dirs(candidate: Path) -> tuple[Path, Path] | None:
    if not candidate.exists():
        return None
    start = candidate if candidate.is_dir() else candidate.parent
    rc1, top = _git_output(start, "rev-parse", "--show-toplevel")
    rc2, common = _git_output(start, "rev-parse", "--git-common-dir")
    if rc1 != 0 or rc2 != 0 or not top or not common:
        return None
    top_path = Path(top).resolve(strict=False)
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (start / common_path).resolve(strict=False)
    else:
        common_path = common_path.resolve(strict=False)
    return top_path, common_path


def _resolve_target_commit(repo_root: Path, ref: str) -> tuple[str, str] | None:
    rc1, commit_sha = _git_output(
        repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}"
    )
    rc2, tree_sha = _git_output(repo_root, "rev-parse", "--verify", f"{ref}^{{tree}}")
    if rc1 != 0 or rc2 != 0 or not commit_sha or not tree_sha:
        return None
    return commit_sha, tree_sha


def _changed_files(
    repo_root: Path,
    target_sha: str,
    *,
    base_ref: str | None = None,
    exclude_upstream: bool = False,
) -> list[str] | None:
    bases = (
        [base_ref]
        if base_ref
        else (
            ["origin/HEAD", "origin/main", "origin/master"]
            if exclude_upstream
            else ["@{u}", "origin/HEAD", "origin/main", "origin/master"]
        )
    )
    diff_op = ".." if base_ref is not None else "..."
    for candidate_base in bases:
        if not candidate_base:
            continue
        rc_b, base_sha = _git_output(repo_root, "rev-parse", "--verify", candidate_base)
        if rc_b != 0 or not base_sha:
            continue
        if base_sha == target_sha:
            return []
        rc_d, out = _git_output(
            repo_root,
            "diff",
            "--name-only",
            "--no-renames",
            f"{base_sha}{diff_op}{target_sha}",
        )
        if rc_d == 0:
            return [line for line in out.splitlines() if line.strip()]

    rc_t, out = _git_output(
        repo_root,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "--no-renames",
        "-r",
        "--root",
        target_sha,
    )
    if rc_t != 0:
        return None
    return [line for line in out.splitlines() if line.strip()]


def _receipt_path(common_dir: Path) -> Path:
    return common_dir / RECEIPT_FILENAME


def _format_ns_timestamp(ns: int | None = None, *, utc: bool = False) -> str:
    """Format epoch nanoseconds as `YYYYmmddTHHMMSS.NNNNNNNNN±HHMM` (9 zero-padded digits)."""
    epoch_ns = time.time_ns() if ns is None else int(ns)
    if epoch_ns < 0:
        raise ValueError(f"Epoch nanoseconds must be non-negative, got {epoch_ns}")
    sec, rem_ns = divmod(epoch_ns, 1_000_000_000)
    dt_utc = datetime.fromtimestamp(sec, tz=timezone.utc)
    dt_target = dt_utc if utc else dt_utc.astimezone()
    return f"{dt_target:%Y%m%dT%H%M%S}.{rem_ns:09d}{dt_target:%z}"


def _now_ns_pair(*, utc: bool = False) -> tuple[str, int]:
    """Return `(formatted_ns_timestamp, epoch_ns)` sampled from a single `time.time_ns()` call."""
    epoch_ns = time.time_ns()
    return _format_ns_timestamp(epoch_ns, utc=utc), epoch_ns


def _parse_timestamp_ns(ts: Any) -> int | None:
    """Parse 9-digit ns timestamp or legacy ISO timestamp into integer epoch nanoseconds."""
    if not isinstance(ts, str) or not ts or "\n" in ts or "\r" in ts:
        return None
    match = NANOSECOND_TIMESTAMP_RE.fullmatch(ts)
    if match:
        base, frac, tz_str = match.group(1), match.group(2), match.group(3)
        offset = "+0000" if tz_str == "Z" else tz_str
        try:
            dt_obj = datetime.strptime(f"{base}{offset}", "%Y%m%dT%H%M%S%z")
            delta = dt_obj.astimezone(timezone.utc) - _EPOCH_UTC
            return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + int(frac)
        except ValueError:
            return None
    norm = f"{ts[:-1]}+00:00" if ts.endswith("Z") else ts
    try:
        dt_obj = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt_obj.tzinfo is None:
        dt_obj = dt_obj.replace(tzinfo=timezone.utc)
    delta = dt_obj.astimezone(timezone.utc) - _EPOCH_UTC
    return (
        delta.days * 86_400 + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1_000


@contextmanager
def _receipt_lock(
    common_dir: Path, *, shared: bool = False
) -> Generator[None, None, None]:
    lock_path = common_dir / f".{RECEIPT_FILENAME}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    with lock_path.open("a+", encoding="utf-8") as fh:
        deadline = time.monotonic() + RECEIPT_LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(fh.fileno(), mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    msg = (
                        f"could not take the receipt lock {lock_path} within {RECEIPT_LOCK_TIMEOUT_S}s: "
                        "another worktree is recording receipts (or a hung guard holds it); retry"
                    )
                    raise RuntimeError(msg) from None
                time.sleep(RECEIPT_LOCK_POLL_S)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class _ReceiptStoreError(RuntimeError):
    """A damaged store must not discard other Stop reasons."""


def _load_receipts(
    common_dir: Path, *, locked: bool = True
) -> dict[str, dict[str, Any]]:
    path = _receipt_path(common_dir)
    error = f"Cannot read receipt store {path.name}. Restore read access and a writable lock or restore a valid backup."
    try:
        if locked:
            with _receipt_lock(common_dir, shared=True):
                return _load_receipts(common_dir, locked=False)
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except FileNotFoundError as exc:
        if locked or path.is_symlink():
            raise _ReceiptStoreError(error) from exc
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise _ReceiptStoreError(error) from exc
    if not isinstance(raw, dict):
        raise _ReceiptStoreError(error)
    receipts = raw.get("receipts")
    if not isinstance(receipts, dict):
        raise _ReceiptStoreError(error)
    out: dict[str, dict[str, Any]] = {}
    for k, v in receipts.items():
        if isinstance(k, str) and isinstance(v, dict):
            commit_sha = v.get("commit_sha")
            tree_sha = v.get("tree_sha")
            if k and k == commit_sha and isinstance(tree_sha, str) and tree_sha:
                entry: dict[str, Any] = {
                    **v,
                    "commit_sha": commit_sha,
                    "tree_sha": tree_sha,
                    "recorded_at": str(v.get("recorded_at", "")),
                    "summary": str(v.get("summary", "")),
                }
                rec_ns = v.get("recorded_at_unix_ns")
                if isinstance(rec_ns, int) and not isinstance(rec_ns, bool):
                    entry["recorded_at_unix_ns"] = rec_ns
                for key in ("verification", "merged_verification"):
                    if isinstance(v.get(key), dict):
                        entry[key] = v[key]
                    elif key in v:
                        raise _ReceiptStoreError(error)
                review_report = v.get("review_report")
                if isinstance(review_report, dict):
                    entry["review_report"] = review_report
                elif "review_report" in v:
                    raise _ReceiptStoreError(error)
                out[k] = entry
    if len(out) != len(receipts):
        raise _ReceiptStoreError(error)
    return out


def _protected_wt_receipts(common_dir: Path, receipts: dict) -> set[str] | None:
    """Keep tips and possible sources for unmerged wt/* branches. None means unreadable.

    Without either base every `wt/*` tip counts as unmerged, since merged state cannot be judged.
    Retention grants no approval. The reader still has to prove every hop and validate the report.
    """
    merged_filter: list[str] = []
    for ref in ("refs/remotes/origin/main", "refs/remotes/origin/master"):
        if _git_output(common_dir, "rev-parse", "--verify", "--quiet", ref)[0] == 0:
            merged_filter = ["--no-merged", ref]
            break
    rc, out = _git_output(
        common_dir,
        "--no-replace-objects",
        "for-each-ref",
        "--format=%(objectname) %(parent)",
        *merged_filter,
        "refs/heads/wt",
        "refs/remotes/origin/wt",
    )
    protected: set[str] = set()
    while rc == 0:
        prior: set[str] = set()
        for row in out.splitlines():
            sha, *parents = row.split()
            protected.add(sha)
            if sha not in receipts and len(parents) == 2:
                prior.add(parents[0])
        # Only follow consecutive two-parent merges, and stop at the first receipt.
        prior.difference_update(protected)
        if not prior:
            return protected
        rc, out = _git_output(
            common_dir,
            "--no-replace-objects",
            "rev-list",
            "--parents",
            "--no-walk",
            *prior,
        )
    return None


def _write_receipts(
    common_dir: Path, latest_sha: str, receipts: dict[str, dict[str, Any]]
) -> Path:
    # A READY PR waits for the lead's merge with its receipt in this shared store, so an unmerged `wt/*` tip is
    # never evicted by the count (#1217); the cap applies to the rest. Unreadable branch state evicts nothing.
    keys = list(receipts.keys())
    if len(keys) > MAX_STORED_RECEIPTS:
        protected = _protected_wt_receipts(common_dir, receipts)
        if protected is not None:
            evictable = [k for k in keys if k not in protected and k != latest_sha]
            for old_key in evictable[: max(0, len(keys) - MAX_STORED_RECEIPTS)]:
                receipts.pop(old_key, None)

    path = _receipt_path(common_dir)
    payload = {"latest": latest_sha, "receipts": receipts}
    data = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{RECEIPT_FILENAME}.", dir=common_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def bind_quota_reroute(common_dir: Path, head: str, report: dict, digest: str) -> None:
    """Bind the accepted queue record without overwriting a concurrent Stage 1 or Stage 2."""
    with _receipt_lock(common_dir):
        receipts = _load_receipts(common_dir, locked=False)
        current = receipts.get(head, {}).get("review_report")
        if current != report:
            raise ValueError("Stage 1 receipt changed while binding quota provenance")
        current["quota_reroute_sha256"] = digest
        _write_receipts(common_dir, head, receipts)


def _has_valid_review_receipt(common_dir: Path, commit_sha: str, tree_sha: str) -> bool:
    entry = _load_receipts(common_dir).get(commit_sha)
    if not entry:
        return False
    return entry.get("commit_sha") == commit_sha and entry.get("tree_sha") == tree_sha


def _has_valid_verification_receipt(
    common_dir: Path, commit_sha: str, tree_sha: str
) -> bool:
    entry = _load_receipts(common_dir).get(commit_sha)
    if (
        not entry
        or entry.get("commit_sha") != commit_sha
        or entry.get("tree_sha") != tree_sha
    ):
        return False
    return _valid_verification(entry, entry.get("verification"))


def _valid_verification(entry: dict, ver: Any) -> bool:
    if not isinstance(ver, dict):
        return False
    recorded_at = entry.get("recorded_at")
    verified_at = ver.get("verified_at")
    if not isinstance(verified_at, str) or not verified_at:
        return False
    rec_ns = entry.get("recorded_at_unix_ns")
    ver_ns = ver.get("verified_at_unix_ns")
    effective_rec_ns: int | None = (
        rec_ns
        if isinstance(rec_ns, int) and not isinstance(rec_ns, bool)
        else _parse_timestamp_ns(recorded_at)
    )
    effective_ver_ns: int | None = (
        ver_ns
        if isinstance(ver_ns, int) and not isinstance(ver_ns, bool)
        else _parse_timestamp_ns(verified_at)
    )
    if effective_ver_ns is None:
        return False
    if isinstance(recorded_at, str) and recorded_at and effective_rec_ns is None:
        return False
    if effective_rec_ns is not None and effective_ver_ns < effective_rec_ns:
        return False
    proof = ver.get("proof")
    if not isinstance(proof, str) or len(proof.strip()) < MIN_PROOF_LEN:
        return False
    commands = ver.get("commands")
    has_passing_cmd = isinstance(commands, list) and any(
        isinstance(item, dict) and item.get("exit_code") == 0 for item in commands
    )
    evidence = ver.get("evidence")
    has_evidence = (
        isinstance(evidence, str) and len(evidence.strip()) >= MIN_EVIDENCE_LEN
    )
    return has_passing_cmd or has_evidence


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


PLAN_ID_LINE_RE = re.compile(r'^\s*PLAN_ID\s*=\s*"([^"]+)"\s*$', re.MULTILINE)


def _worktree_plan_id(root: Path) -> str:
    """The worktree's own PLAN_ID (its git-ignored mise.local.toml), else the environment's.

    The caller's shell can carry a stale PLAN_ID from another checkout, so the file wins.
    """
    resolver = _receipt_proof().get("worktree_plan_id")
    if resolver:
        return resolver(root)
    # Standalone copies have no adjacent helper and never inherit a review.
    local = root / "mise.local.toml"
    if local.is_file():
        match = PLAN_ID_LINE_RE.search(
            local.read_text(encoding="utf-8", errors="replace")
        )
        if match:
            return match.group(1)
    return os.environ.get("PLAN_ID", "")


def _commit_exists(repo_root: Path, sha: str, head: str = "") -> bool:
    """True when `sha` names a commit; with `head`, that commit must also be an ancestor of (or be) `head`."""
    code, full = _git_output(
        repo_root, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}"
    )
    if code != 0 or not full:
        return False
    if not head:
        return True
    code, _ = _git_output(repo_root, "merge-base", "--is-ancestor", full, head)
    return code == 0


STAGE1_FORMAT_ID = "dotfiles-v2/stage1-findings/1"
STAGE1_BLOCK_INFO = "json stage1-findings"
STAGE1_BLOCK_TAG = "stage1-findings"
STAGE1_IMPORTANT = frozenset({"critical", "high", "medium"})
STAGE1_CLOSED = frozenset({"fixed", "rejected"})
STAGE1_MAX_REPORT_BYTES = 1_000_000
STAGE1_GUARD_CMD = "python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py"


STAGE1_RESEARCH_ROUTES = (
    "local",
    "history",
    "openwiki",
    "ctx7",
    "exa",
    "firecrawl",
    "last30days",
    "github",
)
STAGE1_RESEARCH_MIGRATION = (
    "Reports in the earlier stage1-findings format have no `research` array. The research gate "
    "(AGENTS.md: run the routes and report `Research checked:`) is now machine-checked: add a top-level "
    '`"research": [{"route", "query", "result": "used|no-hit|failed|not-applicable", "note"}]` with one entry for each '
    f"of {', '.join(STAGE1_RESEARCH_ROUTES)}. Regenerate a skeleton with `{STAGE1_GUARD_CMD} --print-template "
    "--head <sha> --review-report <new file>` and copy your findings over (docs/pr-shipping-protocol.md, Stage 1)"
)
STAGE1_ALTITUDE_MIGRATION = (
    "Reports without the verification-altitude line draw a warning now and will be refused later: the altitude rule (skill verification-altitude) "
    'is now machine-checked. Add a top-level `"verification_altitude": {"result": "checks-only|project-code-tests|both|'
    'reduction-step|no-verification-change", "note": "<what verified this change, or why nothing at this layer changed>"}`. '
    f"Regenerate a skeleton with `{STAGE1_GUARD_CMD} --print-template --head <sha> --review-report <new file>` "
    "and copy your findings over (docs/pr-shipping-protocol.md, Stage 1)"
)
STAGE1_REUSE_MIGRATION = (
    'Add a top-level `"reuse": {"result": "nothing-new"}`, or, when the change adds or grows a script, wrapper, shim or '
    'hook, or uses mise or a jdx tool in a new way, `{"result": "new-code", "needed": "...", "shared": "...", '
    '"tools": "..."}` (docs/shipping/review-and-receipts.md, Reuse)'
)
# D422: a branch whose first commit is older only gets a warning, so that no pull request in flight stops on the item.
STAGE1_REUSE_SINCE = datetime(2026, 12, 30, tzinfo=timezone.utc)
STAGE1_LINE_SLACK = 20
STAGE1_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.MULTILINE)
STAGE1_MIGRATION = (
    "Reports in the earlier stage1-findings format name no location for a fixed finding. Every `fixed` finding now "
    'needs `"file": "<repo-relative path at the reviewed head>"` (or `"files": [...]` for a cross-cutting fix; '
    '`"file": null` plus `"file_reason"` is allowed only on a low/nit finding), optional `"lines": [start, end]`, '
    "and `sha` may be a list of commits. "
    f"Regenerate a skeleton with `{STAGE1_GUARD_CMD} --print-template --head <sha> --review-report <new file>` "
    "and copy your findings over (docs/pr-shipping-protocol.md, Stage 1)"
)


def _research_todo_problems(research: Any) -> list[str]:
    """`TODO` placeholders left by --print-template in `research` (checked before the schema for a clear message)."""
    problems: list[str] = []
    if not isinstance(research, list):
        return problems
    for idx, entry in enumerate(research):
        if not isinstance(entry, dict):
            continue
        left = [
            key
            for key, val in entry.items()
            if isinstance(val, str) and val.strip().upper().rstrip(".:!") == "TODO"
        ]
        if left:
            problems.append(
                f"$.research[{idx}] (route {entry.get('route')}): {', '.join(left)} still the TODO placeholder "
                "from --print-template; fill it in"
            )
    return problems


def _started_before_reuse(repo_root: Path | None, head: str) -> bool:
    """True when the first commit of this branch is older than the `reuse` item; False when git cannot tell."""
    if repo_root is None:
        return False
    base = _branch_base(repo_root, head)
    if not base:
        return False
    code, out = _git_output(
        repo_root,
        "log",
        "--no-show-signature",
        "--reverse",
        "--format=%at",
        f"{base}..{head}",
    )
    first = out.split("\n", 1)[0].strip()
    return code == 0 and first.isdigit() and int(first) < STAGE1_REUSE_SINCE.timestamp()


def _todo_problems(field: str, entry: Any) -> list[str]:
    """`TODO` placeholders left by --print-template in the top-level object `field`."""
    if not isinstance(entry, dict):
        return []
    left = [
        key
        for key, val in entry.items()
        if isinstance(val, str) and val.strip().upper().rstrip(".:!") == "TODO"
    ]
    if not left:
        return []
    return [
        f"$.{field}: {', '.join(left)} still the TODO placeholder from --print-template; fill it in"
    ]


def _research_problems(research: list[dict[str, Any]]) -> list[str]:
    """Semantic research-gate rules the schema cannot express (the entries already passed the schema)."""
    problems: list[str] = []
    seen: set[str] = set()
    for idx, entry in enumerate(research):
        where = f"$.research[{idx}]"
        route, result = entry["route"], entry["result"]
        if route in seen:
            problems.append(f"{where}.route: {route} is listed twice")
        seen.add(route)
        if (
            result in {"used", "no-hit", "failed"}
            and not entry.get("query", "").strip()
        ):
            problems.append(
                f"{where}.query: required when result is {result} (route {route})"
            )
        if result in {"failed", "not-applicable"} and not entry.get("note", "").strip():
            why = (
                "the error and what you did instead"
                if result == "failed"
                else "why the route cannot bear on this change"
            )
            problems.append(
                f"{where}.note: required when result is {result}: say {why} (route {route})"
            )
    degraded = any(
        e["route"] == "last30days"
        and (
            e["result"] == "failed"
            or re.search(r"\bdegraded\b", e.get("note", ""), re.I)
        )
        for e in research
    )
    if degraded:
        browser_entries = [
            e
            for e in research
            if re.fullmatch(r"browser-[a-z0-9][a-z0-9_-]*", e["route"])
        ]
        if not browser_entries or browser_entries[0]["route"] != "browser-browse":
            problems.append(
                "$.research: record browser-browse first, including its load blocker "
                "when unavailable, before listing any fallback browser route"
            )
        else:
            browse = browser_entries[0]
            note = browse.get("note", "").strip()
            if browse["result"] == "not-applicable":
                if not re.match(r"^Load blocker:\s*\S", note, re.I):
                    problems.append(
                        "$.research: unattempted browser-browse requires its own "
                        "'Load blocker: <reason>' note before using a fallback"
                    )
            elif not note:
                problems.append(
                    "$.research: browser-browse requires its own attempt note"
                )
        attempted = [
            e for e in browser_entries if e["result"] in {"used", "no-hit", "failed"}
        ]
        if not attempted or any(not e.get("note", "").strip() for e in attempted):
            problems.append(
                "$.research: degraded last30days requires a browser-<tool> attempt, "
                "with a note recording owner-profile visits and outcomes or the connection blocker"
            )
    missing = [r for r in STAGE1_RESEARCH_ROUTES if r not in seen]
    if missing:
        problems.append(
            f"$.research: missing route(s) {', '.join(missing)}; list every route (use result not-applicable "
            "plus a note when one cannot bear on this change)"
        )
    if not any(
        e["result"] == "used" and e["route"] in STAGE1_RESEARCH_ROUTES for e in research
    ):
        problems.append(
            "$.research: no canonical route has result `used`; at least one route must have informed the work (reading the "
            'files you changed counts: route "local", result "used"). A change that needs no research at all is not '
            "expected to reach a review"
        )
    return problems


def _safe_repo_path(path: str) -> bool:
    parts = path.split("/")
    return (
        not path.startswith("/")
        and "\\" not in path
        and "\0" not in path
        and all(part not in {"", ".", ".."} for part in parts)
    )


def _commit_changes(repo_root: Path, full: str) -> list[tuple[str, str, str]]:
    """(status letter, old path, new path) for each file a non-merge commit changes, renames detected."""
    code, out = _git_output(
        repo_root,
        "diff-tree",
        "--root",
        "-r",
        "-M",
        "--name-status",
        "-z",
        "--no-commit-id",
        full,
    )
    if code != 0:
        return []
    tokens = [tok for tok in out.split("\0") if tok]
    changes: list[tuple[str, str, str]] = []
    idx = 0
    while idx < len(tokens):
        status = tokens[idx][0]
        width = 2 if status in {"R", "C"} else 1
        paths = tokens[idx + 1 : idx + 1 + width]
        if len(paths) == width:
            changes.append((status, paths[0], paths[-1]))
        idx += 1 + width
    return changes


def _lines_overlap(
    repo_root: Path, full: str, old: str, new: str, lines: list[int]
) -> bool:
    """True when the commit's pre-image hunks in the file come within STAGE1_LINE_SLACK of `lines`."""
    code, out = _git_output(
        repo_root, "--literal-pathspecs", "diff-tree", "--root", "-p", "-r", "-M", "--unified=0",
        "--no-commit-id", full, "--", old, new,
    )  # fmt: skip
    if code != 0:
        return False
    low, high = lines[0] - STAGE1_LINE_SLACK, lines[1] + STAGE1_LINE_SLACK
    for match in STAGE1_HUNK_RE.finditer(out):
        start = int(match.group(1))
        count = 1 if match.group(2) is None else int(match.group(2))
        first, last = (start, start + 1) if count == 0 else (start, start + count - 1)
        if first <= high and last >= low:
            return True
    return False


def _branch_base(repo_root: Path, head: str) -> str:
    """merge-base of `head` and origin/main (or origin/master), or "" when there is none or head is on it."""
    for ref in ("origin/main", "origin/master"):
        code, base = _git_output(repo_root, "merge-base", ref, head)
        if code == 0 and base:
            return "" if base == head else base
    return ""


def _fix_binding_problem(
    repo_root: Path,
    shas: list[str],
    file: str | None,
    lines: list[int] | None,
    head: str,
) -> str:
    """ "" when the fixing commit(s) really touch `file` (and, if given, near `lines`); else why not.

    File touch is the hard rule: every commit must be a non-merge ancestor of `head` that changes `file`
    (a rename counts under either name; a commit before a later rename counts via `git log --follow` from
    `head`). `lines` is judged against each commit's pre-image hunks, because the reviewer read the code
    before the fix; at least one commit must come within STAGE1_LINE_SLACK lines of the range. A commit
    that adds the file, or that touches it only through a `--follow` rename chain, has no usable pre-image
    and so never satisfies `lines` by itself.
    A null `file` only demands that each commit changes at least one file.
    """
    followed: set[str] | None = None
    line_ok = lines is None or file is None
    base = _branch_base(repo_root, head)
    for sha in dict.fromkeys(shas):
        _, full = _git_output(
            repo_root, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}"
        )
        if (
            base
            and _git_output(repo_root, "merge-base", "--is-ancestor", full, base)[0]
            == 0
        ):
            return f"{sha} is not on this branch: it is already in origin's main line ({base[:9]}); cite a commit made on the branch"
        _, parents = _git_output(repo_root, "rev-list", "--parents", "-n", "1", full)
        if len(parents.split()) > 2:
            return f"{sha} is a merge commit; cite the non-merge commit(s) that made the change"
        changes = _commit_changes(repo_root, full)
        if file is None:
            if not changes:
                return f"{sha} changes no file"
            continue
        direct = [c for c in changes if file in (c[1], c[2])]
        if not direct:
            if followed is None:
                _, log = _git_output(
                    repo_root,
                    "--literal-pathspecs",
                    "log",
                    "--follow",
                    "--format=%H",
                    head,
                    "--",
                    file,
                )
                followed = set(log.split())
            if full not in followed:
                return f"{sha} does not touch {file}"
            continue
        status, old, new = direct[0]
        if (
            lines is not None
            and status != "A"
            and _lines_overlap(repo_root, full, old, new, lines)
        ):
            line_ok = True
    if not line_ok and lines is not None:
        return (
            f"no cited commit changes {file} within {STAGE1_LINE_SLACK} lines of {lines[0]}-{lines[1]} "
            "(compared with each commit's pre-image); fix `lines`, or omit `lines` when only the file is known"
        )
    return ""


# Byte-for-byte copy of schemas/stage1_findings.schema.json (the canonical Draft 2020-12 schema); a test keeps
# the two equal and checks `_schema_errors` against the real `jsonschema` library. The hook is stdlib-only.
STAGE1_SCHEMA: dict[str, Any] = json.loads(
    r"""{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://dotfiles-v2.local/schemas/stage1_findings.schema.json","title":"Stage1Findings","description":"The machine-checked block of a Stage 1 review report: one fenced `json stage1-findings` block that `agy-code-review-guard.py --record` validates. Prose around it is never parsed. The guard computes the open count itself; it is never written down.","type":"object","additionalProperties":false,"required":["schema","head","reviewer","research","rounds"],"properties":{"schema":{"const":"dotfiles-v2/stage1-findings/1"},"head":{"type":"string","description":"Full 40-hex sha of the reviewed head; must equal the commit being recorded.","pattern":"^[0-9a-f]{40}$"},"reviewer":{"type":"string","minLength":1,"maxLength":200},"research":{"type":"array","description":"The research gate, machine-checked: one entry per route (the eight canonical routes local, history, openwiki, ctx7, exa, firecrawl, last30days, github must each appear exactly once; extra routes are allowed). At least one of the eight canonical routes must be `used`. used, no-hit and failed need a `query`; failed and not-applicable need a `note`; `TODO` placeholders are refused.","minItems":1,"maxItems":40,"items":{"$ref":"#/$defs/ResearchEntry"}},"verification_altitude":{"$ref":"#/$defs/VerificationAltitude"},"reuse":{"$ref":"#/$defs/Reuse"},"rounds":{"type":"array","description":"One entry per review round, `round` strictly increasing. A finding id is stable across rounds; its latest disposition counts.","minItems":1,"maxItems":200,"items":{"$ref":"#/$defs/Round"}}},"$defs":{"VerificationAltitude":{"type":"object","description":"The machine-checked form of the `Verification altitude:` line (skill verification-altitude): which altitude verified this change. `note` says what verified it, or why nothing at this layer changed; `TODO` placeholders are refused.","additionalProperties":false,"required":["result","note"],"properties":{"result":{"type":"string","description":"checks-only: facts about repo files are verified by a doctor check or hk step, no test added. project-code-tests: the added or changed tests exercise logic in our own code. both: each. reduction-step: a step of the planned reduction series (test-reduction-plan), replacement proven first. no-verification-change: nothing at this layer changed (docs, prose).","enum":["checks-only","project-code-tests","both","reduction-step","no-verification-change"]},"note":{"type":"string","minLength":1,"maxLength":1000}}},"Reuse":{"description":"Scripts, wrappers, shims and hooks that this change adds or grows, and its use of mise and the jdx tools. `new-code` needs all three answers; `TODO` placeholders are refused.","oneOf":[{"$ref":"#/$defs/ReuseNothingNew"},{"$ref":"#/$defs/ReuseNewCode"}]},"ReuseNothingNew":{"type":"object","description":"No script, wrapper, shim or hook was added or grown, and nothing uses mise or a jdx tool in a new way.","additionalProperties":false,"required":["result"],"properties":{"result":{"const":"nothing-new"}}},"ReuseNewCode":{"type":"object","description":"Anything else, with all three answers.","additionalProperties":false,"required":["result","needed","shared","tools"],"properties":{"result":{"const":"new-code"},"needed":{"type":"string","description":"Why it cannot go away, and why no doctor check, hk step, hk builtin or existing tool can do it.","minLength":1,"maxLength":1000},"shared":{"type":"string","description":"Which library functions exist already, and where the shared part lives (shipkit; until its move, the Python library).","minLength":1,"maxLength":1000},"tools":{"type":"string","description":"`documented` when mise and the jdx tools are used the documented way or not at all; else the link to the documentation and the reason.","minLength":1,"maxLength":1000}}},"ResearchEntry":{"type":"object","additionalProperties":false,"required":["route","result"],"properties":{"route":{"type":"string","description":"local (repo files/docs), history (session and git history), openwiki, ctx7 (Context7 via the ctx7 CLI), exa, firecrawl, last30days, github (issues/PRs/discussions/code), or an extra route you ran.","pattern":"^[a-z0-9][a-z0-9_-]{0,39}$"},"query":{"type":"string","description":"What was searched or read. Required (non-empty) when result is used, no-hit or failed.","maxLength":500},"result":{"type":"string","description":"used: the route informed the work. no-hit: ran, found nothing relevant. failed: the route errored (note names the error and remediation). not-applicable: the route cannot bear on this change (note says why).","enum":["used","no-hit","failed","not-applicable"]},"note":{"type":"string","description":"Required (non-empty) when result is failed or not-applicable.","maxLength":1000}}},"Severity":{"type":"string","description":"critical, high and medium block a receipt until closed; low and nit never do.","enum":["critical","high","medium","low","nit"]},"Round":{"type":"object","additionalProperties":false,"required":["round","findings"],"properties":{"round":{"type":"integer","minimum":1,"maximum":100000},"findings":{"type":"array","maxItems":1000,"items":{"$ref":"#/$defs/Finding"}}}},"Finding":{"description":"fixed needs file (or files) and sha; a null file (plus file_reason) is allowed only on low/nit; rejected and deferred need reason (deferred does not close critical/high/medium); open takes neither. file and lines are optional on rejected, deferred and open findings.","oneOf":[{"$ref":"#/$defs/FixedBlockingFinding"},{"$ref":"#/$defs/FixedMinorFinding"},{"$ref":"#/$defs/ReasonedFinding"},{"$ref":"#/$defs/OpenFinding"}]},"ReasonedFinding":{"type":"object","additionalProperties":false,"required":["id","severity","title","disposition","reason"],"properties":{"id":{"type":"string","pattern":"^F[0-9]{1,5}$"},"severity":{"$ref":"#/$defs/Severity"},"title":{"type":"string","minLength":1,"maxLength":500},"disposition":{"enum":["rejected","deferred"]},"reason":{"type":"string","minLength":1,"maxLength":1000},"file":{"$ref":"#/$defs/File"},"lines":{"$ref":"#/$defs/Lines"}}},"OpenFinding":{"type":"object","additionalProperties":false,"required":["id","severity","title","disposition"],"properties":{"id":{"type":"string","pattern":"^F[0-9]{1,5}$"},"severity":{"$ref":"#/$defs/Severity"},"title":{"type":"string","minLength":1,"maxLength":500},"disposition":{"const":"open"},"file":{"$ref":"#/$defs/File"},"lines":{"$ref":"#/$defs/Lines"}}},"File":{"description":"Where the finding is: a repo-relative path (forward slashes, no leading slash, no `..`) at the reviewed head, or null for a finding with no single file. A fixed critical/high/medium finding may not be null (use `files`); a fixed low/nit null needs `file_reason`.","oneOf":[{"type":"string","minLength":1,"maxLength":500},{"const":null}]},"Lines":{"type":"array","description":"Optional [start, end] line range (1-based, start <= end) in `file` as the reviewer saw it. When given on a fixed finding, the fix must change lines near it (pre-image, +/-20 lines of slack); omit it when only the file is known.","minItems":2,"maxItems":2,"items":{"type":"integer","minimum":1,"maximum":10000000}},"Sha":{"type":"string","pattern":"^[0-9a-f]{7,40}$"},"FixShas":{"description":"One fixing commit, or a list of commits when the fix is spread over several; each must be a non-merge ancestor of the reviewed head that touches `file`.","oneOf":[{"$ref":"#/$defs/Sha"},{"type":"array","minItems":1,"maxItems":10,"items":{"$ref":"#/$defs/Sha"}}]},"Files":{"type":"array","description":"Cross-cutting fix: every listed repo-relative path (same rules as `file`) must be changed by the cited sha(s), and every cited sha must change at least one of them. Use instead of `file`; not combinable with `file` or `lines`.","minItems":1,"maxItems":20,"items":{"type":"string","minLength":1,"maxLength":500}},"BlockingSeverity":{"type":"string","description":"critical, high and medium: a fixed finding of this severity must name its location.","enum":["critical","high","medium"]},"MinorSeverity":{"type":"string","description":"low and nit: a fixed finding of this severity may use a null file plus file_reason.","enum":["low","nit"]},"FilePath":{"type":"string","description":"A repo-relative path (forward slashes, no leading slash, no `..`) at the reviewed head.","minLength":1,"maxLength":500},"FixedBlockingFinding":{"type":"object","additionalProperties":false,"required":["id","severity","title","disposition","sha"],"properties":{"id":{"type":"string","pattern":"^F[0-9]{1,5}$"},"severity":{"$ref":"#/$defs/BlockingSeverity"},"title":{"type":"string","minLength":1,"maxLength":500},"disposition":{"const":"fixed"},"sha":{"$ref":"#/$defs/FixShas"},"file":{"$ref":"#/$defs/FilePath"},"lines":{"$ref":"#/$defs/Lines"},"file_reason":{"type":"string","description":"Required when `file` is null (low/nit only): why no single file applies. critical/high/medium fixed findings may not use a null file; name `file`, or `files` for a cross-cutting fix.","minLength":1,"maxLength":1000},"files":{"$ref":"#/$defs/Files"}},"allOf":[{"oneOf":[{"required":["file"]},{"required":["files"]}]}],"description":"A fixed critical/high/medium finding: `file` must be a path (never null); use `files` for a cross-cutting fix."},"FixedMinorFinding":{"type":"object","additionalProperties":false,"required":["id","severity","title","disposition","sha"],"properties":{"id":{"type":"string","pattern":"^F[0-9]{1,5}$"},"severity":{"$ref":"#/$defs/MinorSeverity"},"title":{"type":"string","minLength":1,"maxLength":500},"disposition":{"const":"fixed"},"sha":{"$ref":"#/$defs/FixShas"},"file":{"$ref":"#/$defs/File"},"lines":{"$ref":"#/$defs/Lines"},"file_reason":{"type":"string","description":"Required when `file` is null (low/nit only): why no single file applies. critical/high/medium fixed findings may not use a null file; name `file`, or `files` for a cross-cutting fix.","minLength":1,"maxLength":1000},"files":{"$ref":"#/$defs/Files"}},"allOf":[{"oneOf":[{"required":["file"]},{"required":["files"]}]}],"description":"A fixed low/nit finding: `file` may be null when `file_reason` says why no single file applies."}}}"""
)


def _json_type_ok(value: Any, typ: str) -> bool:
    if typ == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, {"string": str, "object": dict, "array": list}[typ])


def _schema_errors(
    value: Any, schema: dict[str, Any], path: str, root: dict[str, Any]
) -> list[str]:
    """Validate `value` against the Draft 2020-12 subset the Stage 1 schema uses; return `path: problem` lines.

    Supported keywords: $ref (local `#/$defs/..`), type, const, enum, pattern, minLength, maxLength, minimum,
    maximum, minItems, maxItems, items, properties, required, additionalProperties (false), allOf, oneOf,
    if/then/else, not. Anything else in the schema raises KeyError so the schema and this checker cannot drift silently.
    """
    known = {
        "$schema", "$id", "$defs", "$ref", "title", "description", "type", "const", "enum", "pattern",
        "minLength", "maxLength", "minimum", "maximum", "minItems", "maxItems", "items", "properties",
        "required", "additionalProperties", "allOf", "oneOf", "if", "then", "else", "not",
    }  # fmt: skip
    unknown = set(schema) - known
    if unknown:
        raise KeyError(f"unsupported schema keyword(s) {sorted(unknown)}")
    errors: list[str] = []
    if "$ref" in schema:
        node: Any = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        errors += _schema_errors(value, node, path, root)
    if "type" in schema and not _json_type_ok(value, schema["type"]):
        return [*errors, f"{path}: must be {schema['type']}"]
    if "const" in schema and (
        type(value) is not type(schema["const"]) or value != schema["const"]
    ):
        errors.append(f"{path}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and (not isinstance(value, str) or value not in schema["enum"]):
        errors.append(f"{path}: must be one of {', '.join(schema['enum'])}")
    if isinstance(value, str):
        if "pattern" in schema and not re.search(
            schema["pattern"].replace("$", r"\Z"), value
        ):
            errors.append(f"{path}: must match {schema['pattern']}")
        if len(value) < schema.get("minLength", 0):
            errors.append(
                f"{path}: must have at least {schema['minLength']} character(s)"
            )
        if len(value) > schema.get("maxLength", len(value)):
            errors.append(f"{path}: must have at most {schema['maxLength']} characters")
    if isinstance(value, int) and not isinstance(value, bool):
        if value < schema.get("minimum", value):
            errors.append(f"{path}: must be >= {schema['minimum']}")
        if value > schema.get("maximum", value):
            errors.append(f"{path}: must be <= {schema['maximum']}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            errors.append(f"{path}: must have at least {schema['minItems']} item(s)")
        if len(value) > schema.get("maxItems", len(value)):
            errors.append(f"{path}: must have at most {schema['maxItems']} items")
        if "items" in schema:
            for idx, item in enumerate(value):
                errors += _schema_errors(item, schema["items"], f"{path}[{idx}]", root)
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: required")
        props = schema.get("properties", {})
        for key, sub in value.items():
            if key in props:
                errors += _schema_errors(sub, props[key], f"{path}.{key}", root)
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}.{key}: unknown property")
    for sub in schema.get("allOf", []):
        errors += _schema_errors(value, sub, path, root)
    if "oneOf" in schema:
        per_branch = [_schema_errors(value, sub, path, root) for sub in schema["oneOf"]]
        passing = [errs for errs in per_branch if not errs]
        if len(passing) > 1:
            errors.append(f"{path}: matches more than one alternative")
        elif not passing:
            # report the alternative the value was aiming at: the one whose discriminator matched
            errors += min(
                per_branch,
                key=lambda errs: (
                    any(
                        e.startswith((f"{path}.disposition:", f"{path}.result:"))
                        for e in errs
                    ),
                    len(errs),
                ),
            )
    if "if" in schema:
        branch = (
            "then" if not _schema_errors(value, schema["if"], path, root) else "else"
        )
        if branch in schema:
            errors += _schema_errors(value, schema[branch], path, root)
    if "not" in schema and not _schema_errors(value, schema["not"], path, root):
        negated = schema["not"].get("required", [])
        if negated and isinstance(value, dict):
            errors += [
                f"{path}.{key}: not allowed for this disposition"
                for key in negated
                if key in value
            ]
        else:
            errors.append(f"{path}: must not match the negated schema")
    return errors


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    seen: set[str] = set()
    dups: set[str] = set()
    for key in keys:
        (dups if key in seen else seen).add(key)
    dup = sorted(dups)
    if dup:
        msg = f"duplicate key(s) {', '.join(dup)}"
        raise ValueError(msg)
    return dict(pairs)


def _reject_json_constant(name: str) -> Any:
    msg = f"{name} is not valid JSON"
    raise ValueError(msg)


def _extract_findings_block(
    rel: str, text: str, commit_sha: str, plan_hint: str
) -> str:
    """The body of the one ```json stage1-findings fence in a report; raise when there are 0, 2+ or it is unterminated.

    Only fence lines are inspected; the prose around the block is never parsed.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    blocks: list[str] = []
    idx = 0
    while idx < len(lines):
        match = FENCE_RE.match(lines[idx].rstrip("\r"))
        idx += 1
        if not match or STAGE1_BLOCK_TAG not in match.group(2):
            continue
        marker_run, info = match.group(1), match.group(2).strip()
        if info != STAGE1_BLOCK_INFO:
            msg = (
                f"--review-report {rel} line {idx}: a fence naming `{STAGE1_BLOCK_TAG}` must be exactly "
                f"```` ```{STAGE1_BLOCK_INFO} ````, got `{info}`"
            )
            raise RuntimeError(msg)
        body: list[str] = []
        opened = idx
        while idx < len(lines):
            line = lines[idx].rstrip("\r")
            idx += 1
            close = FENCE_RE.match(line)
            if (
                close
                and close.group(1)[0] == marker_run[0]
                and len(close.group(1)) >= len(marker_run)
                and not close.group(2).strip(" \t")
            ):
                break
            body.append(line)
        else:
            msg = f"--review-report {rel} line {opened}: the `{STAGE1_BLOCK_INFO}` fence is never closed"
            raise RuntimeError(msg)
        blocks.append("\n".join(body))
    if len(blocks) == 1:
        return blocks[0]
    if blocks:
        msg = (
            f"--review-report {rel} has {len(blocks)} ```{STAGE1_BLOCK_INFO} blocks; it must contain exactly one "
            "(remove the extra block, a later round is another entry in `rounds`)"
        )
        raise RuntimeError(msg)
    msg = (
        f"--review-report {rel} has no ```{STAGE1_BLOCK_INFO} block. Free-text Stage 1 reports (`## Round N` "
        "sections, `Open CRITICAL/HIGH/MEDIUM: 0` lines) are no longer parsed or accepted. Write a valid skeleton "
        f"in one step: `{STAGE1_GUARD_CMD} --print-template --head {commit_sha} --review-report {plan_hint}`, then "
        "list each finding in its `rounds` and record with `--review-report` pointing at that file "
        "(schema: schemas/stage1_findings.schema.json, docs/pr-shipping-protocol.md)"
    )
    raise RuntimeError(msg)


def _files_binding_problem(
    repo_root: Path, shas: list[str], files: list[str], head: str
) -> str:
    """ "" when every path in `files` is changed by at least one cited commit and every commit changes one of them."""
    touched: dict[str, set[str]] = {}
    for sha in dict.fromkeys(shas):
        why = _fix_binding_problem(repo_root, [sha], None, None, head)
        if why:
            return why
        touched[sha] = {
            f
            for f in files
            if not _fix_binding_problem(repo_root, [sha], f, None, head)
        }
        if not touched[sha]:
            return f"{sha} does not touch any of the listed files"
    missing = [f for f in files if not any(f in t for t in touched.values())]
    if missing:
        return f"no cited commit touches {', '.join(missing)}"
    return ""


def _fixed_finding_problems(
    where: str, finding: dict[str, Any], commit_sha: str, repo_root: Path | None
) -> list[str]:
    """Problems with one finding's location and fixing commit(s); `file` paths are checked on any disposition."""
    out: list[str] = []
    file = finding.get("file")
    if isinstance(file, str) and not _safe_repo_path(file):
        return [
            f"{where}.file: {file!r} must be a repo-relative path (no leading /, `..` or empty parts)"
        ]
    files = finding.get("files")
    if isinstance(files, list):
        for idx, item in enumerate(files):
            if not _safe_repo_path(item):
                return [
                    f"{where}.files[{idx}]: {item!r} must be a repo-relative path (no leading /, `..` or empty parts)"
                ]
    if finding["disposition"] != "fixed":
        return out
    lines = finding.get("lines")
    shas = finding["sha"] if isinstance(finding["sha"], list) else [finding["sha"]]
    label = f"{finding['id']} [{finding['severity']}]"
    if files is not None and "file" in finding:
        return [f"{where}: give `file` or `files`, not both ({label})"]
    if files is not None:
        if finding.get("lines") is not None:
            return [
                f"{where}.lines: not allowed with `files`; use `file` for a line range"
            ]
        if len(set(files)) != len(files):
            return [f"{where}.files: lists a path twice ({label})"]
    elif file is None and finding["severity"] in STAGE1_IMPORTANT:
        return [
            f'{where}.file: {label} is a fixed critical/high/medium finding, so `"file": null` is not allowed; '
            'name the `file` it was in, or list every touched path in `"files": [...]` for a cross-cutting fix. '
            f"{STAGE1_MIGRATION}"
        ]
    elif file is None and not finding.get("file_reason"):
        out.append(
            f'{where}.file_reason: required when "file" is null ({label} has no single file; say why)'
        )
    if lines is not None and (file is None or lines[0] > lines[1]):
        return [
            *out,
            f"{where}.lines: needs a file and start <= end, got {lines} with file {file!r}",
        ]
    if repo_root is None:
        return out
    bad = [sha for sha in shas if not _commit_exists(repo_root, sha, commit_sha)]
    for sha in bad:
        out.append(
            f"{where}.sha: {sha} is not a commit that is an ancestor of the reviewed head {commit_sha}"
        )
    if not bad:
        if files is not None:
            why = _files_binding_problem(repo_root, shas, files, commit_sha)
        else:
            why = _fix_binding_problem(repo_root, shas, file, lines, commit_sha)
        if why:
            out.append(
                f"{where}: finding {label} cites fix commit(s) {', '.join(shas)} for {('files ' + ', '.join(files)) if files is not None else 'file ' + str(file)}, but {why}"
            )
    return out


def _check_findings_block(
    rel: str, block: str, commit_sha: str, repo_root: Path | None = None
) -> dict[str, Any]:
    """Validate the JSON block, compute the open count from it, and raise unless nothing important is open.

    Returns {rounds, findings, open}. Closed means `fixed` (sha must be a commit that is an ancestor of the
    reviewed head) or `rejected`; `deferred` and `open` leave a critical/high/medium finding open. Each finding
    id is judged by its latest round, and its severity may not change between rounds.
    """
    try:
        data = json.loads(
            block,
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError) as exc:
        msg = f"--review-report {rel}: $: the stage1-findings block is not valid JSON ({exc})"
        raise RuntimeError(msg) from None
    if isinstance(data, dict) and "research" not in data:
        msg = (
            f"--review-report {rel}: $.research: required. {STAGE1_RESEARCH_MIGRATION}"
        )
        raise RuntimeError(msg)
    if isinstance(data, dict) and "verification_altitude" not in data:
        msg = f"--review-report {rel}: $.verification_altitude: missing (required). {STAGE1_ALTITUDE_MIGRATION}"
        raise RuntimeError(msg)
    if isinstance(data, dict) and "reuse" not in data:
        msg = f"--review-report {rel}: $.reuse: missing (required). {STAGE1_REUSE_MIGRATION}"
        if not _started_before_reuse(repo_root, commit_sha):
            raise RuntimeError(msg)
        sys.stderr.write(f"warning: {msg}. Accepted: this branch is older.\n")
    todo = _research_todo_problems(
        data.get("research") if isinstance(data, dict) else None
    )
    for field in ("verification_altitude", "reuse"):
        todo += _todo_problems(
            field, data.get(field) if isinstance(data, dict) else None
        )
    if todo:
        msg = f"--review-report {rel}: {'; '.join(todo[:8])}"
        raise RuntimeError(msg)
    problems = _schema_errors(data, STAGE1_SCHEMA, "$", STAGE1_SCHEMA)
    if problems:
        shown = "; ".join(problems[:8]) + (
            f"; ... {len(problems) - 8} more" if len(problems) > 8 else ""
        )
        if any(
            p.endswith(".file: required") or p.endswith(".file: must be string")
            for p in problems
        ):
            null_hit = any(p.endswith(".file: must be string") for p in problems)
            lead = (
                'a fixed critical/high/medium finding may not use `"file": null`; name its `file` or list '
                'every touched path in `"files": [...]`. '
                if null_hit
                else ""
            )
            shown = f"{lead}{STAGE1_MIGRATION}. Details: {shown}"
        msg = f"--review-report {rel}: the stage1-findings block violates schemas/stage1_findings.schema.json: {shown}"
        raise RuntimeError(msg)
    if data["head"] != commit_sha:
        msg = (
            f"--review-report {rel}: $.head is {data['head']} but the commit being recorded is {commit_sha}; "
            "review and record the same head"
        )
        raise RuntimeError(msg)
    problems = _research_problems(data["research"])
    if problems:
        msg = f"--review-report {rel}: the research gate is not met: {'; '.join(problems[:8])}"
        raise RuntimeError(msg)
    problems = []
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    previous_round = 0
    total = 0
    for ridx, rnd in enumerate(data["rounds"]):
        if rnd["round"] <= previous_round:
            problems.append(
                f"$.rounds[{ridx}].round: {rnd['round']} must be greater than the previous round {previous_round}"
            )
        previous_round = rnd["round"]
        seen: set[str] = set()
        for fidx, finding in enumerate(rnd["findings"]):
            where = f"$.rounds[{ridx}].findings[{fidx}]"
            total += 1
            if finding["id"] in seen:
                problems.append(
                    f"{where}.id: {finding['id']} is listed twice in round {rnd['round']}"
                )
            seen.add(finding["id"])
            before = latest.get(finding["id"])
            if before and before[1]["severity"] != finding["severity"]:
                problems.append(
                    f"{where}.severity: {finding['id']} was {before[1]['severity']} at {before[0]}; "
                    "close the old finding as rejected with a reason and open a new id instead of re-rating it"
                )
            problems += _fixed_finding_problems(where, finding, commit_sha, repo_root)
            latest[finding["id"]] = (where, finding)
    open_findings = [
        (where, f)
        for where, f in latest.values()
        if f["severity"] in STAGE1_IMPORTANT and f["disposition"] not in STAGE1_CLOSED
    ]
    if problems:
        msg = f"--review-report {rel}: {'; '.join(problems[:8])}"
        raise RuntimeError(msg)
    if open_findings:
        detail = "; ".join(
            f"{where} {f['id']} [{f['severity']}] is {f['disposition']}: {f['title'][:60]}"
            for where, f in open_findings
        )
        msg = (
            f"--review-report {rel} has {len(open_findings)} open critical/high/medium finding(s), computed from "
            f"the JSON block ({detail}). Fix each and re-review (disposition fixed + sha), or reject it with a "
            "reason; deferred does not close a critical/high/medium finding"
        )
        raise RuntimeError(msg)
    metadata = {"rounds": len(data["rounds"]), "findings": total, "open": 0}
    if data["reviewer"] in ("agy", "codex", "claude"):
        metadata["engine"] = data["reviewer"]
    return metadata


def _resolve_report_path(repo_root: Path, report: str) -> tuple[Path, Path, str]:
    """(absolute path, path relative to the root, plan id) for a `.planning/<PLAN_ID>/reviews/<file>` report."""
    root = repo_root.resolve()
    candidate = Path(report)
    path = (candidate if candidate.is_absolute() else root / candidate).resolve()
    try:
        rel = path.relative_to(root)
    except ValueError:
        msg = f"--review-report {report} is not inside {root}"
        raise RuntimeError(msg) from None
    parts = rel.parts
    if len(parts) < 4 or parts[0] != ".planning" or parts[2] != "reviews":
        msg = f"--review-report must be .planning/<PLAN_ID>/reviews/<file>, got {rel}"
        raise RuntimeError(msg)
    plan_id = _worktree_plan_id(root)
    if plan_id and parts[1] != plan_id:
        msg = f"--review-report is under PLAN_ID {parts[1]}, but this worktree's PLAN_ID is {plan_id}"
        raise RuntimeError(msg)
    return path, rel, parts[1]


def _findings_template(head: str) -> str:
    """A valid, empty Stage 1 report skeleton for `head` (prose for humans plus the one JSON block)."""
    block = {
        "schema": STAGE1_FORMAT_ID,
        "head": head,
        "reviewer": "independent read-only reviewer (edit me)",
        "research": [
            {"route": route, "query": "TODO", "result": "TODO", "note": ""}
            for route in STAGE1_RESEARCH_ROUTES
        ],
        "verification_altitude": {"result": "TODO", "note": "TODO"},
        "reuse": {"result": "TODO"},
        "rounds": [{"round": 1, "findings": []}],
    }
    return (
        f"# Stage 1 review\n\nProse for humans; the guard never parses it for findings. Only the block below counts.\n"
        f'Add each finding to `findings` as {{"id": "F1", "severity": "critical|high|medium|low|nit", '
        f'"title": "...", "disposition": "fixed|rejected|deferred|open", '
        f'"file": "<repo-relative path at the reviewed head; or "files": [paths] for a cross-cutting fix>", '
        f'"lines": [10, 20], "file_reason": "<only when file is null: low/nit only>", '
        f'"sha": "<fixed only: commit or [commits] that touch file>", '
        f'"reason": "<rejected/deferred only>"}}; a fixed finding needs `file` or `files` (null only for low/nit), `lines` is optional, '
        f"and a fix commit must touch `file`. Keep the same id in later rounds.\n\n"
        f"Research gate: replace every `TODO` in `research` (the guard refuses a TODO). Per route, `result` is "
        f'"used" (informed the work; needs `query`), "no-hit" (ran, nothing relevant; needs `query`), "failed" (errored; '
        f'needs `note` with the error) or "not-applicable" (needs `note` saying why). At least one route must be '
        f'"used"; reading the files you changed counts as route `local`. Routes: local = repo files/docs, '
        f"history = session/git history, openwiki, ctx7 = Context7 via the ctx7 CLI, exa, firecrawl, last30days, "
        f"github = issues/PRs/discussions/code.\n\n"
        f"Verification altitude: replace the `TODO` in `verification_altitude` (skill verification-altitude). `result` is "
        f'"checks-only" (facts about repo files verified by a doctor check or hk step, no test added), '
        f'"project-code-tests" (tests exercise logic in our own code), "both", "reduction-step" (a step of the planned '
        f'test-reduction series, replacement proven first) or "no-verification-change"; `note` says what verified it.\n\n'
        f'Reuse: "nothing-new" when the change adds or grows no script, wrapper, shim or hook and uses mise and the jdx '
        f'tools as before. Else "new-code" plus `needed` (why it cannot go away, and why no doctor check, hk step, hk '
        f"builtin or existing tool can do it), `shared` (the library functions that exist already, and where the shared "
        f"part lives) and `tools` (`documented`, or the link to the documentation and the reason).\n\n"
        f"```{STAGE1_BLOCK_INFO}\n{json.dumps(block, indent=2)}\n```\n"
    )


def _write_findings_template(repo: Path, head: str, report: str) -> str:
    """Write the skeleton to `report` (refusing to overwrite) and return its repo-relative path."""
    resolved = _resolve_repo_dirs(repo)
    if resolved is None:
        msg = f"Not inside a git repository: {repo}"
        raise RuntimeError(msg)
    path, rel, _ = _resolve_report_path(resolved[0], report)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(_findings_template(head))
    except FileExistsError:
        msg = f"--review-report {rel} already exists; choose a new file name"
        raise RuntimeError(msg) from None
    return str(rel)


def _validate_review_report(
    repo_root: Path, report: str, commit_sha: str
) -> dict[str, Any]:
    """Return {path, sha256, plan_id, ...counts} for a valid independent-review report, else raise.

    The report lives at .planning/<PLAN_ID>/reviews/<name>.md in the worktree (git-ignored, so writing it never
    moves the head) and carries exactly one ```json stage1-findings block naming the full reviewed head. The
    guard computes the open count from that block; a free-text report is refused with the migration command.
    """
    path, rel, plan_id = _resolve_report_path(repo_root, report)
    if not path.is_file():
        msg = f"--review-report {rel} does not exist"
        raise RuntimeError(msg)
    try:
        with path.open("rb") as source:
            raw = source.read(STAGE1_MAX_REPORT_BYTES + 1)
    except OSError as exc:
        raise RuntimeError(
            f"Restore read access to --review-report {rel} and retry --record."
        ) from exc
    if len(raw) > STAGE1_MAX_REPORT_BYTES:
        msg = f"--review-report {rel} is larger than {STAGE1_MAX_REPORT_BYTES} bytes"
        raise RuntimeError(msg)
    text = raw.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    sibling = rel.with_name(f"{rel.stem}.json{rel.suffix or '.md'}")
    block = _extract_findings_block(str(rel), text, commit_sha, str(sibling))
    metadata = _check_findings_block(str(rel), block, commit_sha, repo_root.resolve())
    return {
        "path": str(rel),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "plan_id": plan_id,
        **metadata,
    }


def _record_receipt(
    repo: Path, ref: str, summary: str, review_report: str = ""
) -> dict[str, Any]:
    resolved = _resolve_repo_dirs(repo)
    if resolved is None:
        msg = f"Not inside a git repository: {repo}"
        raise RuntimeError(msg)
    repo_root, common_dir = resolved
    target = _resolve_target_commit(repo_root, ref)
    if target is None:
        msg = f"Could not resolve git commit/tree for ref '{ref}' in {repo_root}"
        raise RuntimeError(msg)
    commit_sha, tree_sha = target
    report_info = (
        _validate_review_report(repo_root, review_report, commit_sha)
        if review_report
        else None
    )

    rec_ts, rec_ns = _now_ns_pair()
    with _receipt_lock(common_dir):
        receipts = _load_receipts(common_dir, locked=False)
        previous_report = receipts.get(commit_sha, {}).get("review_report", {})
        if (
            report_info is not None
            and "quota_reroute_sha256" in previous_report
            and previous_report.get("sha256") == report_info["sha256"]
            and previous_report.get("path") == report_info["path"]
        ):
            report_info["quota_reroute_sha256"] = previous_report[
                "quota_reroute_sha256"
            ]
        # Stage 1 always clears any stale Stage 2 verification so verification must run AFTER review.
        receipts[commit_sha] = {
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
            "recorded_at": rec_ts,
            "recorded_at_unix_ns": rec_ns,
            "summary": summary.strip(),
        }
        if report_info is not None:
            # The reviewer can record the receipt outside the requesting Codex session.
            queue = Path.home() / "dev/tmp/agy-review-queue"
            report_info["pool_requested"] = bool(
                os.environ.get("CODEX_THREAD_ID")
                or os.environ.get("CODEX_SESSION_ID")
                or any(queue.glob(f"*-{commit_sha[:8]}.result.json"))
            )
            receipts[commit_sha]["review_report"] = report_info
        path = _write_receipts(common_dir, commit_sha, receipts)
    return {
        "repo_root": str(repo_root),
        "receipt_file": str(path),
        "commit_sha": commit_sha,
        "tree_sha": tree_sha,
        "recorded_at": rec_ts,
        "recorded_at_unix_ns": rec_ns,
    }


# --- Stage 2: a --run command must be able to fail -------------------------------------------------------
# `--verify` only records a receipt when every --run exits 0, so a command that cannot exit non-zero proves
# nothing. Three tiers, strongest first (docs/pr-shipping-protocol.md, Stage 2):
#   1. refuse commands/scripts with an obvious always-0 shape (heuristic, cheap);
#   2. accept a known verifier (pytest, hk check, ...) or a script with a visible failure channel;
#   3. require every other command to come with `--red-run "<cmd>"`, a known-bad variant that must exit non-zero
#      (the real red/green check: the command was seen to fail at least once).
STAGE2_VERIFIERS = frozenset(
    {
        "pytest", "unittest", "ruff", "ty", "shellcheck", "shfmt", "agnix", "typos", "zizmor", "tombi",
        "actionlint", "arbitre", "betterleaks", "test", "[", "[[", "diff", "cmp", "grep", "rg",
    }
)  # fmt: skip
STAGE2_VERIFIER_PAIRS = frozenset(
    {
        ("hk", "check"), ("hk", "validate"), ("mise", "doctor"), ("cargo", "test"), ("cargo", "clippy"),
        ("go", "test"), ("go", "vet"), ("npm", "test"), ("uv", "pytest"),
    }
)  # fmt: skip
STAGE2_SCRIPT_LAST_SWALLOW_RE = re.compile(
    r"^(?:exit\s+0|return\s+0|true|:|echo\b.*|printf\b.*)$"
)
STAGE2_ERREXIT_OFF_RE = re.compile(
    r"^\s*set\s+\+[a-zA-Z]*e[a-zA-Z]*\b|^\s*set\s+\+o\s+errexit\b", re.MULTILINE
)


def _stage2_words(command: str) -> list[str]:
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        return []
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
        words = words[1:]
    return words


def _stage2_program(words: list[str]) -> tuple[str, str]:
    """(program, subcommand) with `uv run`, `python -m`, `env`, `mise exec --` and path prefixes peeled off."""
    for _ in range(4):
        if not words:
            break
        head = Path(words[0]).name
        if head == "env":
            words = [w for w in words[1:] if "=" not in w or w.startswith("-")]
        elif head in {"uv", "uvx"} and words[1:2] == ["run"]:
            words = [w for w in words[2:] if w != "--offline" and w != "--locked"]
        elif head.startswith("python") and words[1:2] == ["-m"]:
            words = words[2:]
        elif head == "mise" and words[1:2] == ["exec"] and "--" in words:
            words = words[words.index("--") + 1 :]
        else:
            break
    if not words:
        return "", ""
    prog = Path(words[0]).name
    if prog == "python" or (
        prog.startswith("python") and prog[6:].replace(".", "").isdigit()
    ):
        return prog, ""
    return prog, words[1] if len(words) > 1 else ""


def _stage2_script_problem(repo_root: Path, words: list[str]) -> str | None:
    """None when `words` does not invoke a repo script; "" when its source has a failure channel or its last
    command propagates; else the reason the script cannot fail."""
    if not words:
        return None
    interp = Path(words[0]).name
    target = ""
    if interp in SHELL_WRAPPERS and len(words) > 1 and not words[1].startswith("-"):
        target = words[1]
    elif words[0].startswith(("./", "/")) or words[0].endswith(".sh"):
        target = words[0]
    if not target:
        return None
    candidate = Path(target)
    path = candidate if candidate.is_absolute() else repo_root / candidate
    try:
        if not path.is_file() or path.stat().st_size > STAGE1_MAX_REPORT_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    code = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    if not code:
        return f"{target} has no commands"
    body = "\n".join(code)
    on = [
        m.start()
        for m in re.finditer(
            r"^\s*set\s+(?:-[a-zA-Z]*e[a-zA-Z]*|-o\s+errexit)\b", body, re.MULTILINE
        )
    ]
    off = [m.start() for m in STAGE2_ERREXIT_OFF_RE.finditer(body)]
    errexit = bool(on) and (not off or max(on) > max(off))
    nonzero_exit = re.search(
        r"\bexit\s+(?:[1-9]\d*|\$)|\|\|\s*exit\s*(?:$|;|\})|\breturn\s+[1-9]",
        body,
        re.MULTILINE,
    )
    if errexit or nonzero_exit:
        return ""
    if STAGE2_SCRIPT_LAST_SWALLOW_RE.match(code[-1]):
        return (
            f"{target} cannot exit non-zero: it has no active `set -e`, no `exit <non-zero>`/`|| exit`, and ends in "
            f"`{code[-1][:40]}`; propagate the check's status (`set -e`, or `exit $rc`)"
        )
    return None


def _stage2_mask(command: str) -> str:
    """Blank quoted text and `#` comments so operator checks only see real shell syntax (newlines kept)."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == quote:
                quote = ""
                out.append(ch)
            elif ch == "\\" and quote == '"' and i + 1 < len(command):
                out.append("__")
                i += 1
            else:
                out.append("_" if ch != "\n" else ch)
        elif ch == "\\" and i + 1 < len(command):
            out.append("" if command[i + 1] == "\n" else "__")
            i += 1
        elif ch in "'\"":
            if status := re.match(r"""("\$\?"|"[0-9]+"|'[0-9]+')""", command[i:]):
                out.append(status[0][1:-1])
                i += len(status[0])
                continue
            quote = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or command[i - 1] in " \t\n;"):
            while i < len(command) and command[i] != "\n":
                i += 1
            continue
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _stage2_command_class(repo_root: Path, command: str) -> tuple[str, str]:
    """("reject", why) | ("verifier", "") | ("script", "") | ("opaque", "") for one --run command."""
    stripped = command.strip()
    flat = re.sub(r"\s*\n\s*", "; ", _stage2_mask(stripped))
    stmts = [p.strip() for p in re.split(r";", flat) if p.strip()]
    last_stmt = stmts[-1] if stmts else ""
    if re.fullmatch(
        r"(?:true|:|exit\s+0|return\s+0|echo\b.*|printf\b.*)", last_stmt
    ) and not re.search(r"&&|\|", last_stmt):
        return "reject", (
            "its last statement (`true`, `:`, `exit 0`, `echo`) always succeeds, so the check's status is lost; "
            "end with the check itself or `exit $rc`"
        )
    for m in re.finditer(r"\|\|", last_stmt):
        rhs = last_stmt[m.end() :]
        alt, more, _ = rhs.partition("||")
        if more and _stage2_program(_stage2_words(alt))[0] in STAGE2_VERIFIERS:
            continue
        fallback = re.fullmatch(
            r"false|(?:exit|return)(?:[ \t]+(?:\$\?|([1-9][0-9]{0,2})))?",
            alt.partition("&&")[0].strip(" \t)").removeprefix("(").lstrip(),
        )
        if not fallback or (fallback[1] and int(fallback[1]) > 255):
            return "reject", (
                "a `||` fallback that does not fail (`|| true`, `|| echo ...`) hides the check's status; "
                "use `|| exit 1` or drop it"
            )
    if re.search(r"(?<![&])&\s*(?:;|$|wait\b)", last_stmt):
        return "reject", "a backgrounded command's status is not the check's"
    pipe_parts = re.split(r"(?<!\|)\|(?!\|)", last_stmt)
    if len(pipe_parts) > 1 and not re.search(
        r"\bset\s+-[a-zA-Z]*o\s+pipefail\b|\bset\s+-o\s+pipefail\b", flat
    ):
        tail_prog, tail_sub = _stage2_program(_stage2_words(pipe_parts[-1].strip()))
        if not (
            tail_prog in STAGE2_VERIFIERS
            or (tail_prog, tail_sub) in STAGE2_VERIFIER_PAIRS
        ):
            return "reject", (
                "a pipeline reports its last stage's status, not the check's; add `set -o pipefail;` "
                "or end the pipeline in a checking command (grep, test, diff)"
            )
    if re.search(r"\bset\s+\+e\b(?![\s\S]*\bexit\s+(?:\$|[1-9]))", flat):
        return (
            "reject",
            "`set +e` turns off failure detection and nothing propagates the status afterwards",
        )
    words = _stage2_words(stripped)
    script = _stage2_script_problem(repo_root, words)
    if script:
        return "reject", script
    if script == "":
        return "script", ""
    # the last `&&`/`;` segment decides the exit status (`cd x && pytest`, `set -o pipefail; pytest | tee`)
    # `check && echo ok`: with `&&` the check's failure short-circuits, so the echo does not hide it
    segs = [x.strip() for x in re.split(r"&&|;", flat) if x.strip()]
    while (
        len(segs) > 1
        and re.match(r"(?:echo|printf)\b", segs[-1])
        and "&&" in flat.rsplit(segs[-1], 1)[0][-6:]
    ):
        segs.pop()
    last = segs[-1] if segs else ""
    prog, sub = _stage2_program(
        _stage2_words(last.split("|")[0] if "|" in last and "||" not in last else last)
    )
    if prog in STAGE2_VERIFIERS or (prog, sub) in STAGE2_VERIFIER_PAIRS:
        return "verifier", ""
    return "opaque", ""


def _run_syntax_error_hint(returncode: int, output: str) -> str:
    """Return a one-line hint when a --run value failed as a shell syntax error."""
    if returncode == 2 and "syntax error" in output.lower():
        return "Hint: --run executes its value as a shell command; put the description in --proof."
    return ""


def _verify_receipt(
    repo: Path,
    ref: str,
    *,
    runs: list[str],
    evidence: str,
    proof: str,
    timeout: int = 300,
    red_run: str = "",
) -> dict[str, Any]:
    resolved = _resolve_repo_dirs(repo)
    if resolved is None:
        msg = f"Not inside a git repository: {repo}"
        raise RuntimeError(msg)
    repo_root, common_dir = resolved
    target = _resolve_target_commit(repo_root, ref)
    if target is None:
        msg = f"Could not resolve git commit/tree for ref '{ref}' in {repo_root}"
        raise RuntimeError(msg)
    commit_sha, tree_sha = target

    def require_head() -> None:
        if _resolve_target_commit(repo_root, "HEAD") != target:
            raise RuntimeError(
                f"HEAD changed or differs from {commit_sha[:12]}. Run --verify in the worktree at that commit."
            )

    require_head()
    # A proven merge inherits the review, never a run on a different tree.
    reviewed = _review_source(repo_root, common_dir, commit_sha)
    review = (
        target
        if reviewed == commit_sha
        else _resolve_target_commit(repo_root, reviewed)
    )
    if not review or not _has_valid_review_receipt(common_dir, *review):
        msg = (
            f"Stage 1 /code-review receipt missing for {commit_sha[:7]} in {repo_root}; "
            "run /code-review:code-review and --record BEFORE --verify."
        )
        raise RuntimeError(msg)

    rc_st, tracked_dirty = _git_output(
        repo_root, "status", "--porcelain", "--untracked-files=no"
    )
    if rc_st != 0 or tracked_dirty:
        msg = f"Tracked working-tree changes present in {repo_root}; commit clean changes before --verify."
        raise RuntimeError(msg)

    clean_proof = proof.strip()
    if len(clean_proof) < MIN_PROOF_LEN:
        msg = f"--proof must be at least {MIN_PROOF_LEN} non-whitespace characters describing observed results."
        raise RuntimeError(msg)

    clean_runs = [cmd.strip() for cmd in runs if cmd.strip()]
    clean_evidence = evidence.strip()
    if not clean_runs and len(clean_evidence) < MIN_EVIDENCE_LEN:
        msg = (
            f"--verify requires at least one --run command or --evidence (>= {MIN_EVIDENCE_LEN} chars "
            "for live/external proof)."
        )
        raise RuntimeError(msg)

    clean_red = red_run.strip()
    opaque: list[str] = []
    for cmd in clean_runs:
        kind, why = _stage2_command_class(repo_root, cmd)
        if kind == "reject":
            msg = (
                f"--run command cannot detect failure: {cmd!r}: {why}. A Stage 2 run must be able to exit "
                "non-zero when the change is wrong; nothing was recorded."
            )
            raise RuntimeError(msg)
        if kind == "opaque":
            opaque.append(cmd)
    if opaque and not clean_red:
        msg = (
            f"--run command(s) not recognised as failure-capable: {'; '.join(repr(c) for c in opaque)}. Use a "
            "verifier (pytest, hk check, mise doctor, ruff, ...), a script with `set -e` / `exit <non-zero>`, or add "
            '`--red-run "<cmd>"`: the same check against a known-bad input, which must exit non-zero.'
        )
        raise RuntimeError(msg)
    if opaque and clean_red:
        red_prog = _stage2_program(_stage2_words(clean_red))[0]
        if red_prog not in {_stage2_program(_stage2_words(c))[0] for c in opaque}:
            msg = (
                f"--red-run must run the same program as the --run it backs ({red_prog!r} is not one of "
                f"{sorted({_stage2_program(_stage2_words(c))[0] for c in opaque})}); give the same check a known-bad input."
            )
            raise RuntimeError(msg)
    if clean_red and clean_red in clean_runs:
        msg = "--red-run must differ from every --run command (it is the known-bad variant that has to fail)."
        raise RuntimeError(msg)

    initial_receipts = _load_receipts(common_dir)
    initial_recorded_at = str(
        (initial_receipts.get(reviewed) or {}).get("recorded_at", "")
    )

    red_result: dict[str, Any] | None = None
    if clean_red:
        require_head()
        try:
            red = subprocess.run(
                ["bash", "-c", clean_red],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=max(1, timeout),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            msg = f"--red-run timed out after {timeout}s: {clean_red}"
            raise RuntimeError(msg) from exc
        if red.returncode == 0:
            msg = (
                f"--red-run exited 0, so the check cannot tell a bad change from a good one: {clean_red}. "
                "It must be the same check against a known-bad input and exit non-zero."
            )
            raise RuntimeError(msg)
        red_ts, red_ns = _now_ns_pair()
        red_result = {
            "cmd": clean_red,
            "exit_code": red.returncode,
            "ran_at": red_ts,
            "ran_at_unix_ns": red_ns,
        }

    cmd_results: list[dict[str, Any]] = []
    for cmd in clean_runs:
        require_head()
        try:
            proc = subprocess.run(
                ["bash", "-c", cmd],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=max(1, timeout),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            msg = f"Verification command timed out after {timeout}s: {cmd}"
            raise RuntimeError(msg) from exc
        combined = "\n".join(
            part for part in (proc.stdout.strip(), proc.stderr.strip()) if part
        )
        tail = combined[-MAX_OUTPUT_TAIL:]
        if proc.returncode != 0:
            msg = f"Verification command failed (exit {proc.returncode}): {cmd}\n{tail}".strip()
            hint = _run_syntax_error_hint(proc.returncode, combined)
            if hint:
                msg = f"{msg}\n{hint}"
            raise RuntimeError(msg)
        cmd_ts, cmd_ns = _now_ns_pair()
        cmd_results.append(
            {
                "cmd": cmd,
                "exit_code": 0,
                "ran_at": cmd_ts,
                "ran_at_unix_ns": cmd_ns,
                "output": tail,
            }
        )

    rc_st_after, dirty_after = _git_output(
        repo_root, "status", "--porcelain", "--untracked-files=no"
    )
    if rc_st_after != 0 or dirty_after:
        msg = f"Verification modified tracked files in {repo_root}; working tree must stay clean after --run."
        raise RuntimeError(msg)

    with _receipt_lock(common_dir):
        require_head()
        receipts = _load_receipts(common_dir, locked=False)
        cur_entry = receipts.get(reviewed)
        if (
            not cur_entry
            or cur_entry.get("tree_sha") != review[1]
            or str(cur_entry.get("recorded_at", "")) != initial_recorded_at
        ):
            msg = (
                f"Stage 1 review receipt for {commit_sha[:7]} changed while verification ran; "
                "re-run --verify against the updated review receipt."
            )
            raise RuntimeError(msg)
        entry = dict(cur_entry)
        ver_ts, ver_ns = _now_ns_pair()
        recorded_at = str(entry.get("recorded_at", ""))
        rec_ns = entry.get("recorded_at_unix_ns")
        if not (isinstance(rec_ns, int) and not isinstance(rec_ns, bool)):
            rec_ns = _parse_timestamp_ns(recorded_at)
        if isinstance(rec_ns, int) and ver_ns < rec_ns:
            ver_ns = rec_ns
            ver_ts = _format_ns_timestamp(ver_ns)
        verification = {
            "verified_at": ver_ts,
            "verified_at_unix_ns": ver_ns,
            "proof": clean_proof,
            "commands": cmd_results,
            "evidence": clean_evidence,
            **({"red_run": red_result} if red_result else {}),
        }
        if reviewed == commit_sha:
            entry["verification"] = verification
        else:
            # Keep the original run and one bounded proof for the merged tree.
            entry["merged_verification"] = dict(
                verification, commit_sha=commit_sha, tree_sha=tree_sha
            )
        receipts[reviewed] = entry
        path = _write_receipts(common_dir, reviewed, receipts)
    return {
        "repo_root": str(repo_root),
        "receipt_file": str(path),
        "commit_sha": commit_sha,
        "tree_sha": tree_sha,
        "verified": True,
        "verified_at": ver_ts,
        "verified_at_unix_ns": ver_ns,
        "commands": len(cmd_results),
        "proof": clean_proof,
        "evidence": clean_evidence,
    }


def _pushed_paths(repo_root: Path, local_sha: str) -> list[str] | None:
    """Paths the branch changes against origin/main (merge-base), never the working tree.

    None (unknown, so the push is reviewed) when there is no merge base. `--no-renames` lists both
    sides of a rename, so renaming code to a doc suffix is never docs-only.
    """
    rc, base = _git_output(repo_root, "merge-base", local_sha, "origin/main")
    if rc != 0 or not base:
        return None
    rc_d, out = _git_output(
        repo_root, "diff", "--name-only", "--no-renames", f"{base}..{local_sha}"
    )
    if rc_d != 0:
        return None
    return [line for line in out.splitlines() if line.strip()]


@functools.lru_cache(maxsize=1)
def _receipt_proof() -> dict:
    """Only load the proof shipped beside this guard, never from the repo under review."""
    path = Path(__file__).resolve()
    if path.parts[-6:] != (
        "unix",
        "home",
        ".gemini",
        "config",
        "hooks",
        "agy-code-review-guard.py",
    ):
        return {}
    helper = path.parents[5] / "tasks/py/pr_ship_receipts.py"
    return runpy.run_path(str(helper)) if helper.is_file() else {}


def _review_source(root: Path, common: Path, head: str) -> str:
    proof = _receipt_proof()
    if not proof:
        return head
    receipts = proof["load_receipts"](common)
    return proof["stage_source"](
        root, receipts, head, os.environ.get("DOTFILES_PR_BASE") or "main"
    )


# Before a push the open PR still shows the previous commit. Resolve it by its
# two branches and bind the owner's comment to the incoming SHA from Git.
_DISPOSITIONS = """
query($branch: String!, $base: String!, $endCursor: String) {
  repository(owner: "ray-manaloto", name: "dotfiles-v2") {
    ref(qualifiedName: "refs/heads/main") { target { oid } }
    branch: ref(qualifiedName: $branch) {
      associatedPullRequests(first: 2, states: OPEN, baseRefName: $base) {
        nodes {
          number state isCrossRepository headRefName baseRefName
          comments(first: 100, after: $endCursor) {
            nodes {
              author { __typename login ... on User { databaseId } }
              body lastEditedAt includesCreatedEdit isMinimized
            }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    }
  }
}
"""
_DISPOSITION = re.compile(
    r"lead-disposition: ([0-9a-f]{64}) head=([0-9a-f]{40}) pre-existing main-replay=([0-9a-f]{40})\r?\n(.+)",
    re.DOTALL,
)


def _github_json(deadline: float, endpoint: str, *args: str) -> Any:
    """Use the same time budget for comment lookup and all main replay proofs."""
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise TimeoutError
    proc = subprocess.run(
        ["gh", "api", endpoint, "--hostname", "github.com", *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
    )
    return json.loads(
        proc.stdout,
        object_pairs_hook=_strict_json_object,
        parse_constant=_reject_json_constant,
    )


def _lead_dispositions(branch: str, head: str, blockers: dict[str, str]) -> set[str]:
    """Read live owner comments only. Never reuse a disposition after edits or deletion."""
    base = os.environ.get("DOTFILES_PR_BASE") or "main"
    deadline = time.monotonic() + 15
    pages = _github_json(
        deadline,
        "graphql",
        "--paginate",
        "--slurp",
        "-f",
        f"query={_DISPOSITIONS}",
        "-f",
        f"branch=refs/heads/{branch}",
        "-f",
        f"base={base}",
    )
    if not isinstance(pages, list) or not pages:
        raise ValueError
    proofs: dict[str, set[str]] = {}
    identity = None
    for index, page in enumerate(pages):
        repo = page["data"]["repository"]
        main = repo["ref"]["target"]["oid"]
        (pr,) = repo["branch"]["associatedPullRequests"]["nodes"]
        comments = pr["comments"]
        if (
            "errors" in page
            or not re.fullmatch(r"[0-9a-f]{40}", main)
            or type(pr["number"]) is not int
            or (identity is not None and identity != (pr["number"], main))
            or pr["state"] != "OPEN"
            or pr["isCrossRepository"] is not False
            or pr["headRefName"] != branch
            or pr["baseRefName"] != base
            or not isinstance(comments["nodes"], list)
            or comments["pageInfo"]["hasNextPage"] is not (index + 1 < len(pages))
        ):
            raise ValueError
        identity = (pr["number"], main)
        for comment in comments["nodes"]:
            # A shared agents App lease cannot attest which agent made the decision.
            if (
                comment["author"]
                != {"__typename": "User", "login": "sortakool", "databaseId": 1428022}
                or comment["lastEditedAt"] is not None
                or comment["includesCreatedEdit"] is not False
                or comment["isMinimized"] is not False
            ):
                continue
            match = _DISPOSITION.fullmatch(comment["body"])
            if match and match[1] in blockers and match[2] == head and match[4].strip():
                proofs.setdefault(match[3], set()).add(match[1])
    cleared = proofs.pop(main, set())
    for replay, ids in proofs.items():
        if ids <= cleared:
            continue
        # GitHub may have advanced since our last fetch. Ask about the two
        # immutable commits instead of treating a missing local object as a veto.
        comparison = _github_json(
            deadline,
            f"repos/ray-manaloto/dotfiles-v2/compare/{replay}...{main}?per_page=1",
        )
        if "errors" in comparison:
            raise ValueError
        if (
            comparison["base_commit"]["sha"] == replay
            and comparison["merge_base_commit"]["sha"] == replay
            and comparison["status"] == "ahead"
        ):
            cleared.update(ids)
    return cleared


def _prepush_blockers(entry: dict[str, Any]) -> dict[str, str]:
    """Neither writer assigns ids. Bind each decision to the complete recorded finding."""
    findings = entry["findings"]
    if not isinstance(findings, list):
        raise ValueError
    blockers: dict[str, str] = {}
    for index, finding in enumerate(findings, 1):
        if (
            finding["priority"] not in ("P0", "P1", "P2", "P3")
            or not isinstance(finding["file"], str)
            or type(finding["line"]) is not int
            or finding["line"] < 0
            or not isinstance(finding["title"], str)
            or not finding["title"].strip()
        ):
            raise ValueError
        if finding["priority"] in ("P0", "P1"):
            encoded = json.dumps(finding, sort_keys=True, separators=(",", ":"))
            finding_id = hashlib.sha256(encoded.encode()).hexdigest()
            if finding_id in blockers:
                raise ValueError  # indistinguishable findings cannot be waived separately
            blockers[finding_id] = f"{finding['priority']} finding {index}"
    if type(entry.get("partial", False)) is not bool:
        raise ValueError
    if entry["status"] != "reviewed" and (
        entry["status"] not in ("not_reviewed", "cap-reached", "blocked-at-cap")
        or not isinstance(entry.get("reason"), str)
        or not entry["reason"].strip()
        or (entry["status"] == "blocked-at-cap" and not blockers)
    ):
        raise ValueError
    return blockers


def _restored_at_cap(common_dir: Path, base: str, head: str, tree: str) -> bool:
    """A legacy cap may have overwritten T's findings with U's when T returned."""
    if not _commit_exists(common_dir, base, head):
        raise ValueError
    rc, history = _git_output(
        common_dir,
        "log",
        "--ancestry-path",
        "--topo-order",
        "--format=%H %T %P",
        "--no-show-signature",
        f"{base}..{head}",
    )
    if rc or not history:
        raise ValueError
    # Children precede parents, including on merge paths. A parent with this
    # tree and a different child proves T -> U -> T. Adjacent T commits are safe.
    changed_children: set[str] = set()
    for index, row in enumerate(history.splitlines()):
        commit, previous, *parents = row.split()
        if index == 0 and previous != tree:
            raise ValueError
        if previous != tree:
            changed_children.update(parents)
        elif commit in changed_children:
            return True
    return False


def read_prepush_rounds(path: Path, branch: str) -> list:
    """The reviewer must not reuse a receipt that the push guard cannot read."""
    data = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_strict_json_object,
        parse_constant=_reject_json_constant,
    )
    rounds = data["rounds"]
    if (
        data["branch"] != branch
        or data["rounds_unknown"] is not False
        or not isinstance(rounds, list)
    ):
        raise ValueError
    for entry in rounds:
        if (
            not re.fullmatch(r"[0-9a-f]{40}:(?:[0-9a-f]{40}|none)", entry["key"])
            or entry["tree"] != entry["key"][:40]
        ):
            raise ValueError
    return rounds


def _prepush_review_source(
    root: Path,
    head: str,
    tree: str,
    rounds: list,
    target: tuple[str, str] | None = None,
    selected: dict | None = None,
) -> str:
    """Require an exact tree/base pair or the writer's proven original review."""
    if target is None:
        base_ref = "refs/remotes/origin/main"
        rc, base = _git_output(root, "merge-base", "--all", base_ref, head)
        if rc:
            raise ValueError
    else:
        # Use the same merge base the global hook checked for plain docs.
        base_ref, base = target
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError
    current = [r for r in rounds if r["key"] == f"{tree}:{base}"]
    prior = None
    if not any(r["status"] == "reviewed" for r in current):
        # A skipped review never clears a blocker on the original tree.
        lookup = _receipt_proof().get("prior_review")
        prior = lookup(root, head, rounds, base_ref) if lookup else None
    if selected is not None:
        # Use the newest exact attempt, including a retry after REVIEW.md changed.
        selected.update(current[-1] if current else prior or {})
    return prior["tree"] if prior else tree if current else ""


def _prepush_review_problems(
    common_dir: Path,
    remote_ref: str,
    tree_sha: str,
    head: str = "",
    *,
    root: Path | None = None,
    check_dispositions: bool = False,
    target: tuple[str, str] | None = None,
    selected: dict | None = None,
) -> list[str]:
    """No receipt state can clear a known P0/P1 on the pushed tree."""
    branch = remote_ref.removeprefix("refs/heads/")
    path = (
        common_dir
        / "prepush-review"
        / f"{hashlib.sha256(branch.encode()).hexdigest()[:12]}.json"
    )
    missing = f"no pre-push review receipt for tree {tree_sha[:7]} and its merge base"
    if selected is None:
        missing += " after the review step. Commit and run `pr:ship` again"
    refused = f"the pre-push review of tree {tree_sha[:7]} is not clean"
    try:
        rounds = read_prepush_rounds(path, branch)
        source = tree_sha
        if root is not None:
            source = _prepush_review_source(
                root, head, tree_sha, rounds, target, selected
            )
        blockers: dict[str, str] = {}
        capped = set()
        matched = False
        for index, entry in enumerate(rounds, 1):
            tree, base = entry["key"].split(":")
            findings = _prepush_blockers(entry)
            # Reuse qualifies a review, never an exemption. Inspect every
            # record for both trees, even if a later base has a clean review.
            if tree not in (tree_sha, source):
                continue
            if tree == source:
                matched = True
            if entry.get("partial"):
                # The writer counted more finding headers than it could parse.
                # No disposition can name the missing findings.
                return [f"{refused} (partial review needs a complete retry)"]
            for fid, label in findings.items():
                blockers[fid] = f"record {index}, {label}"
            if tree == tree_sha and entry["status"] == "cap-reached":
                capped.add(base)
        if any(
            _restored_at_cap(common_dir, base, head or remote_ref, tree_sha)
            for base in capped
        ):
            return [f"{refused} (unverified restored tree at the round cap)"]
    except FileNotFoundError:
        return [missing]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return [f"{refused} (unreadable or invalid receipt or cap history)"]
    if not matched:
        return [missing]
    if not blockers:
        return []
    if not check_dispositions or not re.fullmatch(r"[0-9a-f]{40}", head):
        return [f"{refused} (open P0/P1)"]
    cleared: set[str] = set()
    try:
        cleared = _lead_dispositions(branch, head, blockers)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ):
        refused += " (cannot verify GitHub PR dispositions)"
    return [
        f"{refused} ({label}). For a pre-existing finding the owner must comment on the open PR with a reason after this first line:\n"
        f"lead-disposition: {finding_id} head={head} pre-existing main-replay=<main sha>"
        for finding_id, label in blockers.items()
        if finding_id not in cleared
    ]


def _push_ref_problems(
    repo_root: Path, common_dir: Path, local_sha: str, outgoing: str = ""
) -> list[str]:
    """Check the original review and Stage 2 on the actual outgoing tree."""
    rc, tree_sha = _git_output(
        repo_root, "rev-parse", "--verify", f"{local_sha}^{{tree}}"
    )
    if rc != 0 or not tree_sha:
        return [f"cannot resolve the tree of {local_sha[:7]}"]
    short = local_sha[:7]
    if not _has_valid_review_receipt(common_dir, local_sha, tree_sha):
        return [
            f"no Stage 1 review receipt for {short}; run the independent read-only review, write "
            ".planning/<PLAN_ID>/reviews/<file>.md, then "
            "`agy-code-review-guard.py --record --review-report <file> --summary ...`"
        ]
    problems: list[str] = []
    entry = _load_receipts(common_dir).get(local_sha) or {}
    report = entry.get("review_report")
    if not isinstance(report, dict) or not report.get("path"):
        problems.append(
            f"the Stage 1 receipt for {short} has no --review-report; re-record it with the "
            "independent review report"
        )
    else:
        path = repo_root / str(report["path"])
        if not path.is_file():
            problems.append(f"review report {report['path']} is missing")
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
            if _sha256_file(path) != report.get("sha256"):
                problems.append(
                    f"review report {report['path']} changed after --record"
                )
            elif local_sha not in text:
                problems.append(
                    f"review report {report['path']} does not name {local_sha}"
                )
    ver = entry.get("verification")
    if outgoing and outgoing != local_sha:
        target = _resolve_target_commit(repo_root, outgoing)
        if not target:
            return [f"cannot resolve the outgoing tree of {outgoing[:7]}"]
        ver = _receipt_proof()["verification_for_tree"](repo_root, entry, target[1])
        short = outgoing[:7]
    commands = ver.get("commands") if isinstance(ver, dict) else None
    ran_ok = isinstance(commands, list) and any(
        isinstance(item, dict) and item.get("exit_code") == 0 for item in commands
    )
    if not _valid_verification(entry, ver) or not ran_ok:
        problems.append(
            f"no passing Stage 2 --verify receipt with a --run command for {short} "
            "(evidence alone is not enough to push; a failed --verify records nothing)"
        )
    return problems


def _stack_push_process() -> bool:
    """Identify the installed extension invoking git for push or submit.

    The push option used by gh-stack is a regular git config value, so its
    presence alone cannot distinguish a stack operation from a plain git push.
    """
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    default_data = home / ".local/share"
    data = Path(os.environ.get("XDG_DATA_HOME") or default_data)
    extension = data / "gh/extensions/gh-stack/gh-stack"
    if not data.is_absolute() or not extension.is_file():
        return False
    pid = os.getppid()
    child_is_git = False
    try:
        for _ in range(32):
            if pid <= 1:
                return False
            row = (
                subprocess.check_output(
                    ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=,comm="],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                )
                .strip()
                .split(None, 1)
            )
            if len(row) != 2:
                return False
            # Linux comm is a short name; /proc exposes the executable path.
            exe = Path(f"/proc/{pid}/exe") if sys.platform == "linux" else Path(row[1])
            if child_is_git and exe.resolve() == extension.resolve():
                # Authenticate the running executable against the account's
                # installed lock, including at the default extension path.
                # The system Python running this hook predates tomllib.
                lock = (home / ".config/mise/mise.lock").read_text(encoding="utf-8")
                hashes = re.findall(
                    r'^\[tools\."github:github/gh-stack"\."platforms\.[^"\n]+"\]\s*\n'
                    r'checksum = "sha256:([0-9a-f]{64})"$',
                    lock,
                    re.MULTILINE,
                )
                if _sha256_file(exe) not in hashes:
                    return False
                argv = subprocess.check_output(
                    ["/bin/ps", "-ww", "-p", str(pid), "-o", "args="],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                ).strip()
                for path in (extension, extension.resolve()):
                    if argv.startswith(str(path) + " "):
                        return argv[len(str(path)) :].split()[:1] in (
                            ["push"],
                            ["submit"],
                        )
                return False
            # Inspect only the parent of the nearest git process. A nested
            # git push from a hook is not the extension's direct child.
            if child_is_git:
                return False
            child_is_git = exe.resolve().name == "git"
            pid = int(row[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return False


def _layer_worktree(root: Path, ref: str) -> Path:
    """Reports live with their layer in linked worktrees, or together in a single stack checkout."""
    rc, listing = _git_output(root, "worktree", "list", "--porcelain", "-z")
    if rc == 0:
        for record in listing.split("\0\0"):
            fields = record.split("\0")
            if f"branch {ref}" in fields and fields[0].startswith("worktree "):
                return Path(fields[0][len("worktree ") :])
    return root


def _check_push(repo: Path, stdin_text: str) -> tuple[int, list[str]]:
    """hk pre-push gate: every pushed refs/heads/wt/* head needs pr:ship and its review receipts.

    Reads git's pre-push lines `<local_ref> <local_sha> <remote_ref> <remote_sha>`. Deletes and
    non-wt refs pass. A docs-only branch (every changed path a doc) passes. The owner's own push
    passes with DOTFILES_OWNER_PUSH=1 (agents are blocked from setting it by the dcg
    custom.ship_protocol pack).
    """
    resolved = _resolve_repo_dirs(repo)
    if resolved is None:
        return 1, [
            "review-receipts: cannot resolve repository. Run git rev-parse --show-toplevel --git-common-dir in the checkout."
        ]
    repo_root, common_dir = resolved
    owner = os.environ.get(OWNER_PUSH_ENV) == "1"
    via_ship = os.environ.get(SHIP_PUSH_ENV) == "1"
    via_stack = (
        not owner
        and not via_ship
        and bool(stdin_text.strip())
        and _stack_push_process()
    )
    rc = 0
    lines: list[str] = []
    # Git uses LF and SP. Unicode whitespace is part of the ref name.
    records = stdin_text.removesuffix("\n").split("\n") if stdin_text else []
    for raw in records:
        fields = raw.split(" ")
        if (
            len(fields) != 4
            or not all(fields)
            or not all(OID_RE.fullmatch(oid) for oid in fields[1::2])
        ):
            return 1, [
                "review-receipts: malformed pre-push input. Pass Git's four space-separated fields per line."
            ]
        local_ref, local_sha, remote_ref, remote_sha = fields
        if via_stack and (
            local_ref != remote_ref
            or not remote_ref.startswith("refs/heads/wt/")
            or ZERO_SHA_RE.match(local_sha)
        ):
            rc = 1
            lines.append(
                f"review-receipts: REFUSED {remote_ref}: stacks may only create or fast-forward matching wt/* refs"
            )
            continue
        if via_stack and not ZERO_SHA_RE.match(remote_sha):
            ancestry, _ = _git_output(
                repo_root, "merge-base", "--is-ancestor", remote_sha, local_sha
            )
            if ancestry:
                rc = 1
                shallow = (
                    _git_output(repo_root, "rev-parse", "--is-shallow-repository")[
                        1
                    ].strip()
                    == "true"
                )
                reason = (
                    "cannot verify ancestry; fetch the remote branch or deepen a shallow checkout and retry"
                    if ancestry != 1 or shallow
                    else "stacks may only fast-forward existing wt/* refs"
                )
                lines.append(f"review-receipts: REFUSED {remote_ref}: {reason}")
                continue
        if not remote_ref.startswith("refs/heads/wt/") or ZERO_SHA_RE.match(local_sha):
            continue
        name = remote_ref[len("refs/heads/") :]
        if owner:
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} owner push ({OWNER_PUSH_ENV}=1)"
            )
            continue
        # A stack push may contain multiple parents. A layer that undoes a
        # parent's code can look docs-only (or empty) against origin/main.
        # Require exact-head receipts when a unique main base is not known.
        upper = via_ship and os.environ.get("DOTFILES_PR_BASE", "main") != "main"
        paths = None if via_stack or upper else _pushed_paths(repo_root, local_sha)
        if paths is not None and all(_is_doc_path(p) for p in paths):
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} docs-only, no review needed"
            )
            continue
        problems = (
            []
            if via_ship or via_stack
            else [
                "wt/* branches are pushed only by `~/.local/bin/dotfiles-sanctioned pr:ship` (docs/pr-shipping-protocol.md)"
            ]
        )
        report_root = _layer_worktree(repo_root, local_ref) if via_stack else repo_root
        allow_main_merge = (
            via_ship
            and not via_stack
            and not upper
            and (
                _git_output(repo_root, "symbolic-ref", "-q", "HEAD") == (0, remote_ref)
            )
        )
        source = (
            _review_source(report_root, common_dir, local_sha)
            if allow_main_merge
            else local_sha
        )
        problems += _push_ref_problems(report_root, common_dir, source, local_sha)
        if via_ship and os.environ.get(PREPUSH_REVIEW_ENV) == "1":
            rc_t, tree = _git_output(
                repo_root, "rev-parse", "--verify", f"{local_sha}^{{tree}}"
            )
            problems += (
                _prepush_review_problems(
                    common_dir,
                    remote_ref,
                    tree,
                    root=repo_root if allow_main_merge else None,
                    head=local_sha,
                    check_dispositions=True,
                )
                if rc_t == 0 and tree
                else [f"cannot resolve the pre-push review tree of {local_sha[:7]}"]
            )
        if problems:
            rc = 1
            lines.extend(
                f"review-receipts: REFUSED {name}@{local_sha[:7]}: {p}"
                for p in problems
            )
        else:
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} reviewed and verified"
                + (
                    f" (review {source}, unchanged PR diff)"
                    if source != local_sha
                    else ""
                )
            )
    return rc, lines


def _push_source_refs(refspecs: list[str]) -> list[str]:
    if not refspecs:
        return ["HEAD"]
    refs: list[str] = []
    for spec in refspecs:
        if spec.startswith(":"):
            continue
        src = spec.lstrip("+").split(":", 1)[0]
        refs.append(src or "HEAD")
    return refs


def _parse_git_segment(
    tokens: list[str], cwd: Path
) -> tuple[str, Path, list[str], str | None, bool] | None:
    """Return (op, repo_dir, refs_to_check, base_ref_override, is_mutator) or None."""
    if not tokens or Path(tokens[0]).name != "git":
        return None
    repo_dir = cwd
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            raw_dir = Path(os.path.expanduser(tokens[i + 1]))
            repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            raw_dir = Path(os.path.expanduser(tok[2:]))
            repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
            i += 1
            continue
        if tok in {"-c", "--git-dir", "--work-tree", "--namespace"} and i + 1 < len(
            tokens
        ):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break

    if i >= len(tokens):
        return None
    sub = tokens[i]
    rest = tokens[i + 1 :]

    if sub == "push":
        positionals: list[str] = []
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok in {"--dry-run", "-n", "--delete", "-d"}:
                return None
            if tok in {
                "-o",
                "--push-option",
                "--receive-pack",
                "--exec",
                "--repo",
            } and idx + 1 < len(rest):
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            positionals.append(tok)
            idx += 1
        source_refs = _push_source_refs(positionals[1:])
        if not source_refs:
            return None
        return "git push", repo_dir, source_refs, None, False

    if sub == "merge":
        if any(tok in {"--abort", "--continue", "--quit", "--dry-run"} for tok in rest):
            return None
        has_ff_only = "--ff-only" in rest
        merge_refs: list[str] = []
        idx = 0
        while idx < len(rest):
            tok = rest[idx]
            if tok in {
                "--ff-only",
                "--no-ff",
                "--ff",
                "--squash",
                "--no-commit",
                "--commit",
                "--no-edit",
            }:
                idx += 1
                continue
            if tok in {
                "-m",
                "-F",
                "-s",
                "-X",
                "--strategy",
                "--strategy-option",
                "--into-name",
            } and idx + 1 < len(rest):
                idx += 2
                continue
            if tok.startswith("-"):
                idx += 1
                continue
            merge_refs.append(tok)
            idx += 1
        if merge_refs:
            rc_b, branch = _git_output(
                repo_dir, "symbolic-ref", "--quiet", "--short", "HEAD"
            )
            if rc_b == 0 and branch in {"main", "master"}:
                mode_tag = "--ff-only " if has_ff_only else ""
                return (
                    f"git merge {mode_tag}{merge_refs[0]}",
                    repo_dir,
                    [merge_refs[0]],
                    "HEAD",
                    False,
                )
        return "git merge", repo_dir, [], None, True

    if sub in MUTATING_GIT_SUBS:
        if any(tok in {"--dry-run", "--abort", "--quit", "-n"} for tok in rest):
            return None
        return f"git {sub}", repo_dir, [], None, True

    return None


def _shipping_base(tokens: list[str]) -> str | None:
    """Distinguish an upper layer from the normal main-targeting ship command."""
    args = iter(tokens)
    for value in args:
        if value in {
            "--title",
            "--body-file",
            "--required",
            "--author-email",
            "--wait-timeout",
            "--max-waits",
        }:
            next(args, None)
        elif value == "--base" or value.startswith("--base="):
            base = next(args, "") if value == "--base" else value.partition("=")[2]
            if base != "main":
                return "refs/remotes/origin/" + base
    return None


def _parse_mise_or_pr_segment(
    tokens: list[str], cwd: Path
) -> tuple[str, Path, list[str], str | None, bool] | None:
    if not tokens:
        return None
    exe = Path(tokens[0]).name
    if exe == "repotools" and len(tokens) >= 2 and tokens[1] == "pr-create":
        return "repotools pr-create", cwd, ["HEAD"], None, False
    if exe == "gh" and len(tokens) >= 3 and tokens[1] == "pr":
        if "--help" in tokens or "-h" in tokens:
            return None
        if tokens[2] == "create":
            return "gh pr create", cwd, ["HEAD"], None, False
        if tokens[2] == "merge":
            return "gh pr merge", cwd, ["HEAD"], None, False
    if exe == "shipkit":
        pos: list[str] = []
        j = 1
        while j < len(tokens):
            tok = tokens[j]
            if tok == "--":
                pos.extend(tokens[j + 1 :])
                break
            if tok in {
                "--title",
                "--body-file",
                "--wait-timeout",
                "--max-waits",
                "--required",
                "--author-email",
                "--base",
            } and j + 1 < len(tokens):
                j += 2
                continue
            if tok in {"-h", "--help", "-V", "--version"}:
                return None
            if tok.startswith("-"):
                j += 1
                continue
            pos.append(tok)
            j += 1
        if len(pos) >= 2 and pos[0] == "pr" and pos[1] == "ship":
            return "shipkit pr ship", cwd, ["HEAD"], _shipping_base(tokens), False
    if exe == "mise":
        repo_dir = cwd
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok in {"-C", "--cd"} and i + 1 < len(tokens):
                raw_dir = Path(os.path.expanduser(tokens[i + 1]))
                repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                i += 2
                continue
            if tok.startswith("--cd="):
                raw_dir = Path(os.path.expanduser(tok.split("=", 1)[1]))
                repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                i += 1
                continue
            if tok.startswith("-C") and len(tok) > 2:
                raw_dir = Path(os.path.expanduser(tok[2:]))
                repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                i += 1
                continue
            if tok in {"-E", "--env", "-j", "--jobs"} and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            break
        if i + 1 < len(tokens) and tokens[i] in {"run", "r"}:
            j = i + 1
            expect_task = True
            while j < len(tokens):
                tok = tokens[j]
                if tok == ":::":
                    expect_task = True
                    j += 1
                    continue
                if expect_task:
                    if tok == "--":
                        j += 1
                        expect_task = True
                        continue
                    if tok in {"-C", "--cd"} and j + 1 < len(tokens):
                        raw_dir = Path(os.path.expanduser(tokens[j + 1]))
                        repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                        j += 2
                        continue
                    if tok.startswith("--cd="):
                        raw_dir = Path(os.path.expanduser(tok.split("=", 1)[1]))
                        repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                        j += 1
                        continue
                    if tok.startswith("-C") and len(tok) > 2:
                        raw_dir = Path(os.path.expanduser(tok[2:]))
                        repo_dir = raw_dir if raw_dir.is_absolute() else (cwd / raw_dir)
                        j += 1
                        continue
                    if tok in {
                        "--affected-base",
                        "--affected-head",
                        "--at",
                        "--at-setup",
                        "-j",
                        "--jobs",
                        "-o",
                        "--output",
                        "--report-file",
                        "--secrets",
                        "-s",
                        "--shell",
                        "-t",
                        "--tool",
                        "--allow-env",
                        "--allow-net",
                        "--allow-read",
                        "--allow-write",
                        "--allow-unix",
                        "--task-cache",
                        "--tag",
                        "--timeout",
                        "--lock-timeout",
                        "-E",
                        "--env",
                    } and j + 1 < len(tokens):
                        j += 2
                        continue
                    if tok.startswith("-"):
                        j += 1
                        continue
                    if tok in {"ship", "pr:ship", "pr-create", "//repo:pr-create"}:
                        return (
                            f"mise run {tok}",
                            repo_dir,
                            ["HEAD"],
                            _shipping_base(tokens[j + 1 :]),
                            False,
                        )
                    expect_task = False
                j += 1
    return None


def _check_command(command: str, initial_cwd: Path | None = None) -> dict[str, Any]:
    cwd = (initial_cwd or Path.cwd()).resolve(strict=False)
    mutated_repos: set[Path] = set()
    for segment in _split_shell_segments(command):
        tokens = _strip_env_prefix(segment)
        if not tokens:
            continue
        if tokens[0] == "cd" and len(tokens) >= 2 and not tokens[1].startswith("-"):
            target = Path(os.path.expanduser(tokens[1]))
            cwd = (target if target.is_absolute() else (cwd / target)).resolve(
                strict=False
            )
            continue

        parsed = _parse_git_segment(tokens, cwd) or _parse_mise_or_pr_segment(
            tokens, cwd
        )
        if parsed is None:
            continue

        op_label, repo_candidate, target_refs, base_override, is_mutator = parsed
        resolved = _resolve_repo_dirs(repo_candidate)
        if resolved is None:
            continue
        repo_root, common_dir = resolved

        if not target_refs:
            if is_mutator:
                mutated_repos.add(repo_root)
            continue

        for target_ref in target_refs:
            if repo_root in mutated_repos:
                return _deny(
                    f"code-review-guard (code-review-protocol.md): '{op_label}' follows an earlier "
                    f"commit/history mutation in the same command for {repo_root}. Commit first, run "
                    "/code-review:code-review (--record), then run post-review verification (--verify) "
                    "before pushing or creating a PR."
                )
            target = _resolve_target_commit(repo_root, target_ref)
            if target is None:
                continue
            target_sha, target_tree_sha = target

            changed = _changed_files(
                repo_root,
                target_sha,
                base_ref=base_override,
                exclude_upstream=op_label
                in {
                    "gh pr create",
                    "gh pr merge",
                    "repotools pr-create",
                    "mise run pr-create",
                    "mise run //repo:pr-create",
                    "mise run ship",
                    "mise run pr:ship",
                    "shipkit pr ship",
                },
            )
            upper = bool(
                base_override
                and base_override.startswith("refs/remotes/origin/")
                and base_override != "refs/remotes/origin/main"
            )
            if changed is not None and not upper:
                if not changed:
                    continue
                if all(_is_doc_path(path) for path in changed):
                    continue

            if base_override in (
                None,
                "",
                "main",
                "origin/main",
                "refs/remotes/origin/main",
            ):
                source = _review_source(repo_root, common_dir, target_sha)
                if source != target_sha:
                    problems = _push_ref_problems(
                        repo_root, common_dir, source, target_sha
                    )
                    if problems:
                        return _deny("code-review-guard: " + "; ".join(problems))
                    continue
            if not _has_valid_review_receipt(common_dir, target_sha, target_tree_sha):
                return _deny(
                    f"code-review-guard (code-review-protocol.md): '{op_label}' requires Stage 1 "
                    f"/code-review:code-review (+ code-review-commons) receipt for {target_sha[:7]} "
                    f"in {repo_root}. Run review, fix CRITICAL/HIGH/MEDIUM findings, record with:\n"
                    f'python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --record --repo "{repo_root}" --summary "<summary>"\n'
                    "then run Stage 2 --verify before shipping."
                )

            if not _has_valid_verification_receipt(
                common_dir, target_sha, target_tree_sha
            ):
                return _deny(
                    f"code-review-guard (code-review-protocol.md): '{op_label}' has a review receipt for "
                    f"{target_sha[:7]} in {repo_root}, but lacks Stage 2 post-review verification! "
                    "Run concrete behavioral/test verification AFTER code review and record proof with:\n"
                    f'python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --verify --repo "{repo_root}" --run "<verify-cmd>" --proof "<observed result>"'
                )

        if is_mutator:
            mutated_repos.add(repo_root)
    return _allow()


def _resolve_target_path(target: str, base_cwd: Path) -> Path:
    raw = Path(os.path.expanduser(target))
    return (raw if raw.is_absolute() else (base_cwd / raw)).resolve(strict=False)


def _repo_relative(p: Path) -> Path:
    """``p`` relative to its git top level, so ancestors such as ~/.claude/ never count.

    Outside any repository only the file name is kept (an AGENTS.md or SKILL.md is still
    agent instructions; a plain notes.md is still a doc).
    """
    probe = p
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    resolved = _resolve_repo_dirs(probe)
    if resolved is not None:
        try:
            return p.resolve(strict=False).relative_to(resolved[0])
        except ValueError:
            pass
    return Path(p.name)


def _is_non_doc_repo_edit(
    target: str, artifact_dir: Path | None, base_cwd: Path
) -> bool:
    if not target:
        return False
    p = _resolve_target_path(target, base_cwd)
    if _is_doc_path(_repo_relative(p)):
        return False
    norm = str(p).replace("\\", "/")
    if "/.planning/" in norm or norm.startswith(".planning/"):
        return False
    if artifact_dir is not None:
        try:
            if p.resolve(strict=False).is_relative_to(
                artifact_dir.resolve(strict=False)
            ):
                return False
        except OSError:
            pass
    return True


def _is_verification_command(command: str) -> bool:
    segments = _split_shell_segments(command)
    for seg in segments:
        tokens = _strip_env_prefix(seg)
        if not tokens:
            continue
        exe = Path(tokens[0]).name
        if exe == "cd" or exe in NON_VERIFY_UTILS:
            continue
        if (
            exe in {"python", "python3"}
            and any(Path(tok).name == "agy-code-review-guard.py" for tok in tokens[1:])
            and "--verify" not in tokens
            and "--self-check" not in tokens
        ):
            # Recording Stage 1 review or running hooks-json lint alone is not post-edit verification.
            continue
        if exe == "git":
            idx = 1
            while idx < len(tokens):
                tok = tokens[idx]
                if tok in {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}:
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            sub = tokens[idx] if idx < len(tokens) else ""
            if sub in NON_VERIFY_GIT_SUBS:
                continue
        return True
    return False


def _has_observed_proof_cues(text: str) -> bool:
    stripped = _strip_fenced_code(text)
    if PROOF_METRIC_RE.search(stripped):
        return True
    has_tool = bool(PROOF_TOOL_RE.search(_strip_inline_code_keep_text(text)))
    has_outcome = bool(PROOF_OUTCOME_RE.search(stripped))
    return has_tool and has_outcome


def _strip_inline_code_keep_text(text: str) -> str:
    kept: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        match = FENCE_RE.match(line.rstrip("\r"))
        if match:
            marker_run, rest = match.group(1), match.group(2)
            marker = marker_run[0]
            if not fence_char:
                if not (marker == "`" and "`" in rest):
                    fence_char = marker
                    fence_len = len(marker_run)
                    continue
            elif (
                marker == fence_char
                and len(marker_run) >= fence_len
                and rest.strip(" \t") == ""
            ):
                fence_char = ""
                fence_len = 0
                continue
        if not fence_char:
            kept.append(line)
    return "\n".join(kept)


def _looks_like_completion_claim(text: str) -> bool:
    stripped = _strip_fenced_code(text).strip()
    if not stripped:
        return False
    if stripped.lower().startswith(LEARN_FAST_EXIT_PREFIX):
        return False
    if BLOCKER_OR_QUESTION_RE.search(stripped) or stripped.endswith("?"):
        return False
    return bool(COMPLETION_CLAIM_RE.search(stripped))


def _unquote_truncated(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        try:
            decoded = json.loads(val)
            if isinstance(decoded, str):
                return decoded
        except json.JSONDecodeError:
            pass
    if val.startswith('"') and not val.endswith('"'):
        return val[1:]
    return val


def _read_stop_state(path: Path) -> dict[str, int]:
    out = _make_stop_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return out
    if not isinstance(raw, dict):
        return out
    for key in ("last_user_idx", "last_blocked_step_idx", "blocks_in_turn"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            out[key] = val
    return out


def _write_stop_state(path: Path, state: dict[str, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state) + "\n")
        os.replace(tmp_name, path)
        replaced = True
    except OSError:
        return
    finally:
        if not replaced:
            Path(tmp_name).unlink(missing_ok=True)


def _load_full_records(
    transcript_path: Path, needed_indices: set[int]
) -> dict[int, dict[str, Any]]:
    if not needed_indices:
        return {}
    full_path = transcript_path.with_name("transcript_full.jsonl")
    if not full_path.is_file():
        return {}
    out: dict[int, dict[str, Any]] = {}
    max_idx = max(needed_indices)
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as handle:
            for idx, raw in enumerate(handle):
                if idx > max_idx:
                    break
                if idx not in needed_indices:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    out[idx] = obj
    except OSError:
        return {}
    return out


def _match_tool_result(
    results: list[dict[str, Any]],
    planner_obj: dict[str, Any],
    tc_idx: int,
    tc_obj: dict[str, Any],
) -> dict[str, Any] | None:
    tc_id = tc_obj.get("id") or tc_obj.get("toolCallId") or tc_obj.get("callId")
    if isinstance(tc_id, str) and tc_id:
        by_id = next(
            (
                r
                for r in results
                if (
                    r.get("tool_call_id")
                    or r.get("toolCallId")
                    or r.get("callId")
                    or r.get("id")
                )
                == tc_id
            ),
            None,
        )
        if by_id is not None:
            return by_id
    planner_step = planner_obj.get("step_index")
    if isinstance(planner_step, int) and not isinstance(planner_step, bool):
        want_step = planner_step + 1 + tc_idx
        by_step = next(
            (r for r in results if r.get("step_index") == want_step),
            None,
        )
        if by_step is not None:
            return by_step
    tool_calls = planner_obj.get("tool_calls")
    if (
        isinstance(tool_calls, list)
        and len(results) == len(tool_calls)
        and 0 <= tc_idx < len(results)
    ):
        return results[tc_idx]
    tc_name = tc_obj.get("name")
    if isinstance(tc_name, str) and tc_name:
        named = [r for r in results if (r.get("name") or r.get("toolName")) == tc_name]
        if len(named) == 1 and isinstance(tool_calls, list):
            same_named = [
                t
                for t in tool_calls
                if isinstance(t, dict) and t.get("name") == tc_name
            ]
            if len(same_named) == 1:
                return named[0]
    return None


def _tool_call_verified_exit_zero(
    entries: list[tuple[int, dict[str, Any]]],
    entry_idx: int,
    planner_obj: dict[str, Any],
    tc_idx: int,
    tc_obj: dict[str, Any],
    full_records: dict[int, dict[str, Any]],
) -> bool:
    """Ensure a `run_command` verification call did not exit non-zero or fail."""
    if tc_obj.get("status") == "ERROR" or bool(tc_obj.get("error")):
        return False

    results: list[dict[str, Any]] = []
    for k in range(entry_idx + 1, len(entries)):
        line_idx, raw_rec = entries[k]
        rec = full_records.get(line_idx, raw_rec)
        rtype = rec.get("type")
        if rtype in {"PLANNER_RESPONSE", "USER_INPUT"}:
            break
        if rtype in {"GENERIC", "ERROR_MESSAGE", "TOOL_RESULT", "FUNCTION_RESPONSE"}:
            results.append(rec)

    if not results:
        return True

    matched = _match_tool_result(results, planner_obj, tc_idx, tc_obj)
    if matched is None:
        return False

    if (
        matched.get("type") == "ERROR_MESSAGE"
        or matched.get("status") == "ERROR"
        or bool(matched.get("error"))
    ):
        return False
    content = matched.get("content")
    if isinstance(content, str):
        if "Command exited with code" in content:
            return bool(ZERO_EXIT_RE.search(content))
        if NONZERO_VERIFY_EXIT_RE.search(content):
            return False
    return True


def _run_stop_hook(payload: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("AGY_DISABLE_CODE_REVIEW_GUARD") == "1":
        return {}
    if payload.get("terminationReason") != "NO_TOOL_CALL" or not payload.get(
        "fullyIdle"
    ):
        return {}
    transcript_raw = payload.get("transcriptPath")
    if not isinstance(transcript_raw, str) or not transcript_raw.strip():
        return {}
    transcript_path = Path(os.path.expanduser(transcript_raw))
    if not transcript_path.is_file():
        return {}
    try:
        lines = transcript_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines()
    except OSError:
        return {}

    artifact_raw = payload.get("artifactDirectoryPath")
    artifact_dir = (
        Path(os.path.expanduser(artifact_raw))
        if isinstance(artifact_raw, str) and artifact_raw.strip()
        else None
    )
    payload_cwd_raw = payload.get("cwd")
    base_cwd = (
        Path(os.path.expanduser(payload_cwd_raw)).resolve(strict=False)
        if isinstance(payload_cwd_raw, str) and payload_cwd_raw.strip()
        else Path.cwd().resolve(strict=False)
    )

    last_user_idx = -1
    entries: list[tuple[int, dict[str, Any]]] = []
    for idx, raw in enumerate(lines):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "USER_INPUT":
            last_user_idx = idx
            entries = []
            continue
        entries.append((idx, obj))

    if not entries:
        return {}

    needed_full = {
        line_idx
        for line_idx, obj in entries
        if isinstance(obj.get("truncated_fields"), list)
        and (
            "tool_calls" in obj["truncated_fields"]
            or "content" in obj["truncated_fields"]
        )
    }
    full_records = _load_full_records(transcript_path, needed_full)

    final_planner: tuple[int, dict[str, Any]] | None = None
    last_edit_pos: tuple[int, int] | None = None
    last_verify_pos: tuple[int, int] | None = None
    touched_repos: set[Path] = set()
    committed_non_doc_repos: set[Path] = set()

    for entry_idx, (line_idx, raw_obj) in enumerate(entries):
        obj = full_records.get(line_idx, raw_obj)
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        final_planner = (line_idx, obj)
        tool_calls = obj.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            continue
        for tc_idx, tc in enumerate(tool_calls):
            if not isinstance(tc, dict):
                continue
            tname = tc.get("name")
            args = tc.get("args")
            if not isinstance(args, dict):
                continue
            pos = (line_idx, tc_idx)
            if tname in EDIT_TOOLS:
                target = _unquote_truncated(
                    args.get("Path") or args.get("TargetFile") or ""
                )
                if _is_non_doc_repo_edit(target, artifact_dir, base_cwd):
                    last_edit_pos = pos
                    resolved = _resolve_repo_dirs(
                        _resolve_target_path(target, base_cwd)
                    )
                    if resolved is not None:
                        touched_repos.add(resolved[0])
            elif tname == "run_command":
                cmd = _unquote_truncated(args.get("CommandLine"))
                if not cmd.strip():
                    continue
                cwd_str = _unquote_truncated(args.get("Cwd") or args.get("cwd")) or ""
                cmd_cwd = (
                    _resolve_target_path(cwd_str, base_cwd)
                    if cwd_str.strip()
                    else base_cwd
                )
                seg_cwd = cmd_cwd
                for seg in _split_shell_segments(cmd):
                    tokens = _strip_env_prefix(seg)
                    if not tokens:
                        continue
                    if (
                        tokens[0] == "cd"
                        and len(tokens) >= 2
                        and not tokens[1].startswith("-")
                    ):
                        seg_cwd = _resolve_target_path(tokens[1], seg_cwd)
                        continue
                    parsed = _parse_git_segment(tokens, seg_cwd)
                    if parsed and parsed[4]:
                        resolved = _resolve_repo_dirs(parsed[1])
                        if resolved is not None:
                            committed_non_doc_repos.add(resolved[0])
                if _is_verification_command(cmd) and _tool_call_verified_exit_zero(
                    entries, entry_idx, obj, tc_idx, tc, full_records
                ):
                    last_verify_pos = pos

    if last_edit_pos is None and not committed_non_doc_repos:
        return {}
    if final_planner is None:
        return {}
    _, final_obj = final_planner
    final_tools = final_obj.get("tool_calls") or []
    if isinstance(final_tools, list) and final_tools:
        return {}
    last_resp_text = final_obj.get("content")
    if not isinstance(last_resp_text, str) or not last_resp_text.strip():
        return {}
    step_val = final_obj.get("step_index")
    last_resp_step = (
        step_val
        if isinstance(step_val, int) and not isinstance(step_val, bool)
        else final_planner[0]
    )

    if not _looks_like_completion_claim(last_resp_text):
        return {}

    reasons: list[str] = []
    if last_edit_pos is not None and (
        last_verify_pos is None or last_verify_pos < last_edit_pos
    ):
        reasons.append(
            "Non-documentation files were edited in this turn with no verification command run after the final edit."
        )

    for repo_root in sorted(touched_repos | committed_non_doc_repos):
        resolved = _resolve_repo_dirs(repo_root)
        if resolved is None:
            continue
        r_root, common_dir = resolved
        target = _resolve_target_commit(r_root, "HEAD")
        if target is None:
            continue
        sha, tree_sha = target
        changed = _changed_files(r_root, sha)
        if not changed or all(_is_doc_path(p) for p in changed):
            continue
        try:
            source = _review_source(r_root, common_dir, sha)
            if source != sha:
                reasons.extend(_push_ref_problems(r_root, common_dir, source, sha))
                continue
            if not _has_valid_review_receipt(common_dir, sha, tree_sha):
                reasons.append(
                    f"Unpushed commit {sha[:7]} in {r_root} has non-doc changes without Stage 1 --record."
                )
            elif not _has_valid_verification_receipt(common_dir, sha, tree_sha):
                reasons.append(
                    f"Unpushed commit {sha[:7]} in {r_root} lacks Stage 2 post-review `--verify --run ... --proof ...` receipt."
                )
        except _ReceiptStoreError as exc:
            reasons.append(str(exc))

    if not _has_observed_proof_cues(last_resp_text):
        reasons.append(
            "Final response claims completion without citing concrete observed verification proof (passing test/command counts, exit 0, or runtime output)."
        )

    if not reasons:
        return {}

    state_base = artifact_dir if artifact_dir is not None else transcript_path.parent
    state_path = state_base / VERIFY_STATE_FILENAME
    state = _read_stop_state(state_path)
    if state["last_user_idx"] != last_user_idx:
        state = _make_stop_state(
            last_user_idx=last_user_idx,
            last_blocked_step_idx=-1,
            blocks_in_turn=0,
        )
    if state["last_blocked_step_idx"] == last_resp_step or state["blocks_in_turn"] >= 2:
        return {}

    _write_stop_state(
        state_path,
        _make_stop_state(
            last_user_idx=last_user_idx,
            last_blocked_step_idx=last_resp_step,
            blocks_in_turn=state["blocks_in_turn"] + 1,
        ),
    )
    return {
        "decision": "continue",
        "reason": "Verification gate (code-review-protocol.md): "
        + " ".join(reasons)
        + " Run behavioral/runtime verification, run `--verify --run ... --proof ...` for committed changes, and cite observed output before claiming completion.",
    }


def _run_hook(payload: dict[str, Any], event: str = "auto") -> dict[str, Any]:
    if event == "stop" or (
        event == "auto"
        and "toolCall" not in payload
        and "tool_input" not in payload
        and ("terminationReason" in payload or "transcriptPath" in payload)
    ):
        return _run_stop_hook(payload)

    if os.environ.get("AGY_DISABLE_CODE_REVIEW_GUARD") == "1":
        return _allow()

    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        tool_name = tool_call.get("name")
        args = tool_call.get("args")
    else:
        tool_name = payload.get("tool_name")
        args = payload.get("tool_input")

    if tool_name != "run_command" or not isinstance(args, dict):
        return _allow()

    cmd = args.get("CommandLine")
    if not isinstance(cmd, str) or not cmd.strip():
        return _allow()
    cwd_raw = args.get("Cwd") or payload.get("cwd")
    cwd = (
        Path(os.path.expanduser(cwd_raw))
        if isinstance(cwd_raw, str) and cwd_raw.strip()
        else None
    )
    return _check_command(cmd, initial_cwd=cwd)


def _process_stdin_text(raw_stdin: str, event: str = "auto") -> dict[str, Any]:
    fallback = {} if event == "stop" else _allow()
    try:
        payload = json.loads(raw_stdin)
    except (json.JSONDecodeError, ValueError):
        return fallback
    if not isinstance(payload, dict):
        return fallback
    return _run_hook(payload, event=event)


def _check_hooks_json(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "agy-code-review-guard" not in data:
        raise AssertionError(f"missing 'agy-code-review-guard' in {path}")
    block = data["agy-code-review-guard"]
    if not isinstance(block, dict):
        msg = f"invalid agy-code-review-guard block in {path}"
        raise TypeError(msg)

    pre_handlers = block.get("PreToolUse")
    if not isinstance(pre_handlers, list) or not pre_handlers:
        raise AssertionError(f"missing PreToolUse handlers in {path}")
    first = pre_handlers[0]
    matcher = first.get("matcher", "") if isinstance(first, dict) else ""
    if not isinstance(matcher, str) or "run_command" not in matcher:
        raise AssertionError(f"unexpected PreToolUse matcher: {matcher!r}")
    inner = first.get("hooks") if isinstance(first, dict) else None
    if not isinstance(inner, list) or not inner:
        raise AssertionError(f"missing PreToolUse hooks list in {path}")
    cmd = inner[0].get("command", "") if isinstance(inner[0], dict) else ""
    if not isinstance(cmd, str) or "agy-code-review-guard.py" not in cmd:
        raise AssertionError(f"unexpected PreToolUse hook command: {cmd!r}")
    if cmd.removeprefix("/usr/bin/python3 ").startswith("/") or "/Users/" in cmd:
        raise AssertionError(
            f"PreToolUse hook command must be portable relative path, got: {cmd!r}"
        )

    stop_handlers = block.get("Stop")
    if not isinstance(stop_handlers, list) or not stop_handlers:
        raise AssertionError(
            f"missing Stop handlers for agy-code-review-guard in {path}"
        )
    stop_cmd = (
        stop_handlers[0].get("command", "")
        if isinstance(stop_handlers[0], dict)
        else ""
    )
    if (
        not isinstance(stop_cmd, str)
        or "agy-code-review-guard.py" not in stop_cmd
        or "--event stop" not in stop_cmd
    ):
        raise AssertionError(f"unexpected Stop hook command: {stop_cmd!r}")
    if (
        stop_cmd.removeprefix("/usr/bin/python3 ").startswith("/")
        or "/Users/" in stop_cmd
    ):
        raise AssertionError(
            f"Stop hook command must be portable relative path, got: {stop_cmd!r}"
        )


@functools.lru_cache(maxsize=1)
def _local_git_env_vars() -> tuple[str, ...]:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return tuple(
                line.strip() for line in proc.stdout.splitlines() if line.strip()
            )
    except (OSError, subprocess.SubprocessError):
        pass
    return (
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_OBJECT_DIRECTORY",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_PREFIX",
        "GIT_COMMON_DIR",
    )


def _git_exec(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    for var_name in _local_git_env_vars():
        env.pop(var_name, None)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "HK": "0",
        }
    )
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _run_self_check(hooks_json_path: Path | None) -> list[str]:
    """Fast (<50ms) zero-git-subprocess static and parser self-check for `mise doctor project`."""
    checks: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        non_git = Path(tmp) / "non_git"
        non_git.mkdir()
        assert (
            _run_hook(
                {
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "git push origin main",
                            "Cwd": str(non_git),
                        },
                    }
                },
                event="pre-tool-use",
            )
            == _allow()
        )
        checks.append("non_git_allowed")

    assert _split_shell_segments("cd /tmp && env -u GIT_DIR git push origin HEAD") == [
        ["cd", "/tmp"],
        ["env", "-u", "GIT_DIR", "git", "push", "origin", "HEAD"],
    ]
    assert _strip_env_prefix(["FOO=1", "env", "-u", "BAR", "git", "push"]) == [
        "git",
        "push",
    ]
    assert (
        _parse_git_segment(["git", "push", "--dry-run", "origin", "main"], Path.cwd())
        is None
    )
    assert _parse_git_segment(["git", "push", "origin", ":stale"], Path.cwd()) is None
    parsed_push = _parse_git_segment(
        ["git", "-C", ".", "push", "origin", "HEAD"], Path.cwd()
    )
    assert parsed_push is not None and parsed_push[0] == "git push"
    parsed_mise = _parse_mise_or_pr_segment(["mise", "run", "ship"], Path.cwd())
    assert parsed_mise is not None and parsed_mise[0] == "mise run ship"
    parsed_pr_ship = _parse_mise_or_pr_segment(["mise", "run", "pr:ship"], Path.cwd())
    assert parsed_pr_ship is not None and parsed_pr_ship[0] == "mise run pr:ship"
    parsed_mise_jobs = _parse_mise_or_pr_segment(
        ["mise", "run", "-j", "1", "pr:ship"], Path.cwd()
    )
    assert parsed_mise_jobs is not None and parsed_mise_jobs[0] == "mise run pr:ship"
    parsed_mise_chain = _parse_mise_or_pr_segment(
        ["mise", "run", "-E", "dev", "lint", ":::", "pr:ship"], Path.cwd()
    )
    assert parsed_mise_chain is not None and parsed_mise_chain[0] == "mise run pr:ship"
    assert (
        _parse_mise_or_pr_segment(["mise", "run", "lint", "--", "pr:ship"], Path.cwd())
        is None
    )
    parsed_shipkit = _parse_mise_or_pr_segment(["shipkit", "pr", "ship"], Path.cwd())
    assert parsed_shipkit is not None and parsed_shipkit[0] == "shipkit pr ship"
    parsed_shipkit_json = _parse_mise_or_pr_segment(
        ["shipkit", "--json", "pr", "ship"], Path.cwd()
    )
    assert (
        parsed_shipkit_json is not None and parsed_shipkit_json[0] == "shipkit pr ship"
    )
    assert (
        _parse_mise_or_pr_segment(["shipkit", "pr", "ship", "--help"], Path.cwd())
        is None
    )
    assert (
        _parse_mise_or_pr_segment(["shipkit", "pr", "ship", "--version"], Path.cwd())
        is None
    )
    parsed_shipkit_title_help = _parse_mise_or_pr_segment(
        ["shipkit", "pr", "ship", "--title", "--help"], Path.cwd()
    )
    assert (
        parsed_shipkit_title_help is not None
        and parsed_shipkit_title_help[0] == "shipkit pr ship"
    )
    parsed_shipkit_body_h = _parse_mise_or_pr_segment(
        ["shipkit", "pr", "ship", "--body-file", "-h"], Path.cwd()
    )
    assert (
        parsed_shipkit_body_h is not None
        and parsed_shipkit_body_h[0] == "shipkit pr ship"
    )
    parsed_shipkit_dashdash = _parse_mise_or_pr_segment(
        ["shipkit", "--", "pr", "ship"], Path.cwd()
    )
    assert (
        parsed_shipkit_dashdash is not None
        and parsed_shipkit_dashdash[0] == "shipkit pr ship"
    )
    parsed_gh_merge = _parse_mise_or_pr_segment(["gh", "pr", "merge", "5"], Path.cwd())
    assert parsed_gh_merge is not None and parsed_gh_merge[0] == "gh pr merge"
    unwrapped_zsh = _split_shell_segments(
        "env -u __MISE_DIFF PATH=/usr/bin:/bin zsh -lic 'git push origin main'"
    )
    assert unwrapped_zsh == [["git", "push", "origin", "main"]], unwrapped_zsh
    unwrapped_bash = _split_shell_segments(
        "bash -c 'git merge --no-ff wt/foo && gh pr merge 7'"
    )
    assert unwrapped_bash == [
        ["git", "merge", "--no-ff", "wt/foo"],
        ["gh", "pr", "merge", "7"],
    ], unwrapped_bash
    checks.append("command_parsers_ok")

    assert _is_doc_path("docs/skills/a.md") and _is_doc_path("skills.md")
    assert _is_doc_path("README.md") and _is_doc_path("notes.txt")
    assert not _is_doc_path("unix/home/.agents/AGENTS.md")
    assert not _is_doc_path("unix/home/.agents/skills/x/references/y.md")
    assert not _is_doc_path("Docs/SKILL.MD") and not _is_doc_path("a/../.claude/x.md")
    assert not _is_doc_path(".github/copilot-instructions.md")
    assert not _is_doc_path("AGENTS.override.md")
    assert not _is_doc_path("REVIEW.md")
    assert not _is_doc_path("x\\.agents\\a.md")
    assert _repo_relative(Path("/nonexistent-root/.claude/w/docs/a.md")) == Path("a.md")
    # A non-repo base keeps these independent of the cwd self-check runs from.
    assert not _is_non_doc_repo_edit("README.md", None, Path("/"))
    assert not _is_non_doc_repo_edit(".planning/demo/task_plan.md", None, Path.cwd())
    assert _is_non_doc_repo_edit("tasks/py/check.py", None, Path.cwd())
    assert not _is_verification_command(
        "ls -la && python3 -I -B ~/.gemini/config/hooks/agy-code-review-guard.py --record --summary x"
    )
    assert _is_verification_command("pytest -n auto")
    assert _has_observed_proof_cues("27/27 passed with pytest exit code 0")
    assert not _has_observed_proof_cues("Done on 11/23 cleanly")
    assert _looks_like_completion_claim("Done! Fixed app.py.")
    assert _looks_like_completion_claim(
        "Done! Fixed the error in ledger.py with 0 errors."
    )
    assert not _looks_like_completion_claim("Done, but 2 errors remain in ledger.py.")
    assert not _looks_like_completion_claim(
        "I implemented the draft, but pytest failed and I am blocked."
    )
    assert _unquote_truncated('"app.py"') == "app.py"
    assert _process_stdin_text("{bad json", event="pre-tool-use") == _allow()
    assert _process_stdin_text("{bad json", event="stop") == {}
    sample_ts, sample_ns = _now_ns_pair()
    assert NANOSECOND_TIMESTAMP_RE.match(sample_ts) is not None
    assert sample_ns > 0
    assert _format_ns_timestamp(1_700_000_000_000_000_007, utc=True).endswith(
        ".000000007+0000"
    )
    checks.append("stop_classifiers_ok")

    if hooks_json_path is not None:
        _check_hooks_json(hooks_json_path)
        checks.append("hooks_json_registered")

    return checks


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Code review + post-review verification PreToolUse & Stop guard"
    )
    parser.add_argument(
        "--event",
        choices=("auto", "pre-tool-use", "stop"),
        default="auto",
        help="Hook lifecycle event mode when reading stdin",
    )
    parser.add_argument(
        "--record",
        action="store_true",
        help="Stage 1: Record /code-review receipt for target commit",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Stage 2: Run post-review verification commands/evidence and record proof receipt",
    )
    parser.add_argument(
        "--run",
        action="append",
        default=[],
        help="Shell command that --verify EXECUTES via bash -c (repeatable); never prose, put descriptions in --proof",
    )
    parser.add_argument(
        "--red-run",
        default="",
        help="Known-bad variant of a --run check that must exit NON-zero; required when a --run command is not a recognised verifier or a script with a failure channel",
    )
    parser.add_argument(
        "--evidence",
        default="",
        help="Supplemental verified live/external output evidence for --verify when no single command captures it",
    )
    parser.add_argument(
        "--proof",
        default="",
        help="Free-text description of the observed result (required for --verify); NOT executed, unlike --run",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Per-command timeout seconds for --verify (default: 300)",
    )
    parser.add_argument(
        "--repo", default=".", help="Repository path for --record/--verify (default: .)"
    )
    parser.add_argument(
        "--ref", default="HEAD", help="Git ref for --record/--verify (default: HEAD)"
    )
    parser.add_argument("--summary", default="", help="Short review summary note")
    parser.add_argument(
        "--review-report",
        default="",
        help="Stage 1: review report at .planning/<PLAN_ID>/reviews/<file> holding one ```json stage1-findings block (see --print-template)",
    )
    parser.add_argument(
        "--print-template",
        action="store_true",
        help="Print a valid empty Stage 1 report skeleton for --head (default: --ref); with --review-report, write it there instead (never overwrites)",
    )
    parser.add_argument(
        "--head",
        default="",
        help="Full 40-hex head sha for --print-template (default: resolve --ref)",
    )
    parser.add_argument(
        "--check-push",
        action="store_true",
        help="hk pre-push gate: read git pre-push lines on stdin and refuse unreviewed wt/* pushes",
    )
    parser.add_argument(
        "--self-check", action="store_true", help="Run built-in hook verification"
    )
    parser.add_argument(
        "--check-hooks-json", type=Path, help="Verify hooks.json registration"
    )
    args = parser.parse_args()

    if args.self_check:
        checks = _run_self_check(args.check_hooks_json)
        sys.stdout.write(json.dumps({"ok": True, "checks": checks}) + "\n")
        return 0

    if args.print_template:
        try:
            head = args.head
            if not head:
                resolved = _resolve_repo_dirs(Path(args.repo))
                target = (
                    _resolve_target_commit(resolved[0], args.ref) if resolved else None
                )
                if target is None:
                    msg = (
                        f"Could not resolve commit for ref '{args.ref}' in {args.repo}"
                    )
                    raise RuntimeError(msg)
                head = target[0]
            if not re.fullmatch(r"[0-9a-f]{40}", head):
                msg = f"--head must be a full 40-hex sha, got {head!r}"
                raise RuntimeError(msg)
            if args.review_report:
                written = _write_findings_template(
                    Path(args.repo), head, args.review_report
                )
                sys.stdout.write(
                    json.dumps({"ok": True, "review_report": written, "head": head})
                    + "\n"
                )
            else:
                sys.stdout.write(_findings_template(head))
        except RuntimeError as exc:
            sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        return 0

    if args.record and args.verify:
        sys.stderr.write(
            json.dumps({"ok": False, "error": "Pass --record first, then --verify."})
            + "\n"
        )
        return 1

    if args.check_push:
        stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
        try:
            rc, lines = _check_push(Path(args.repo), stdin_text)
        except RuntimeError as exc:
            rc, lines = 1, [f"review-receipts: REFUSED: {exc}"]
        for line in lines:
            sys.stderr.write(line + "\n")
        return rc

    if args.record:
        try:
            res = _record_receipt(
                Path(args.repo), args.ref, args.summary, args.review_report
            )
        except RuntimeError as exc:
            sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps({"ok": True, **res}) + "\n")
        return 0

    if args.verify:
        try:
            res = _verify_receipt(
                Path(args.repo),
                args.ref,
                runs=args.run,
                evidence=args.evidence,
                proof=args.proof,
                timeout=args.timeout,
                red_run=args.red_run,
            )
        except RuntimeError as exc:
            sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps({"ok": True, **res}) + "\n")
        return 0

    raw = sys.stdin.read()
    try:
        result = _process_stdin_text(raw, event=args.event)
    except RuntimeError as exc:
        # e.g. the bounded receipt-lock wait expired: say why, never a traceback (PreToolUse denies; Stop allows on purpose so a session cannot be trapped)
        sys.stderr.write(f"{exc}\n")
        result = {} if args.event == "stop" else _deny(str(exc))
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
