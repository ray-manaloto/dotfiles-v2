#!/usr/bin/env python3
"""PreToolUse guard requiring an unambiguous active PWF plan in PWF-adopted repos.

Native Antigravity (agy) payloads by default; `--harness claude|codex` accepts
those harnesses' PreToolUse payloads and emits hookSpecificOutput deny JSON,
reusing the same enforcement logic (#710).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EDIT_TOOLS = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
    }
)
SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PLAN_ID_LINE_RE = re.compile(r'^\s*PLAN_ID\s*=\s*"([^"\r\n]+)"')
GITHUB_ISSUE_LINE_RE = re.compile(
    r'^\s*GITHUB_ISSUE\s*=\s*"?([^"#\r\n]*#?[0-9]+|[^"\r\n]*)"?'
)
GITHUB_ISSUE_URL_LINE_RE = re.compile(r'^\s*GITHUB_ISSUE_URL\s*=\s*"([^"\r\n]+)"')
ISSUE_NUM_RE = re.compile(r"^#?([1-9][0-9]*)$")
TASK_PLAN_ISSUE_RE = re.compile(r"^#\s*Task Plan:\s*(?:.*?\s)?#([1-9][0-9]*)(?:\b|$)")
ISSUE_URL_RE = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s]+/issues/([1-9][0-9]*)\b"
)
NS_TIMESTAMP_RE = re.compile(r"^\d{8}T\d{6}\.\d{9}[+-]\d{4}$")
CLAUDE_EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
CODEX_EDIT_TOOL = "apply_patch"
# Capture the path verbatim: only a CR line terminator may follow it, never
# stripped trailing whitespace (a filename may legitimately end in a space).
# Optional leading whitespace on the header line is matched as a superset:
# extract-a-superset can only add targets the policy then evaluates (F7).
PATCH_FILE_RE = re.compile(
    r"^[^\S\n]*\*\*\* (?:(?:Add|Update|Delete) File:|Move to:) (.+?)\r?$",
    re.MULTILINE,
)
DOCS_BYPASS_FILES = frozenset({"ROADMAP.md", "README.md", "CHANGELOG.md"})
DOCS_BYPASS_SUFFIXES = frozenset({".md", ".mdx", ".markdown", ".rst", ".adoc", ".txt"})
SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh"})
MAX_SHELL_UNWRAP_DEPTH = 4
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
PUNCT_SEP_CHARS = frozenset(";|&()\n")
SEPARATORS = frozenset(
    {";", "&&", "||", "|", "&", "\n", "then", "do", "else", "elif", "{", "}", "(", ")"}
)
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
BLOCKQUOTE_RE = re.compile(r"^ ? ? ?>")
MALFORMED_PHASE_RE = re.compile(r"^ ? ? ?### Phase([0-9:]|-[0-9])")
PHASE_HEADING_RE = re.compile(r"^ ? ? ?### Phase([ \t]|$)")
ANY_HEADING_RE = re.compile(r"^ ? ? ?(###|##|#)([ \t]|$)")
ERROR_HEADING_RE = re.compile(r"^(#{1,3})\s+Errors\s+Encountered\b", re.IGNORECASE)
ANY_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+")
ERROR_PLACEHOLDER_CELLS = frozenset(
    {"", "-", "—", "none", "(none)", "none yet", "no errors", "n/a", "na", "nil"}
)
STATUS_TOKEN_RE = re.compile(
    r"\*\*Status:\*\*[ \t]+(pending|in_progress|complete)(?![A-Za-z0-9_])"
    r"|\[(pending|in_progress|complete)\]"
)
DENY_REASON = (
    "PWF guard: this repository enforces planning-with-files (.mode present), "
    "but no unambiguous active PWF plan was resolved. Initialize and attest "
    ".planning/<PLAN_ID>/task_plan.md (and pin PLAN_ID in mise.local.toml or use "
    "'mise run worktree:new <slug> --issue <N>') before editing repository files."
)
COMPLETE_DENY_REASON = (
    "PWF guard: the active planning-with-files plan has all phases marked "
    "complete. Start a new PLAN_ID (e.g. 'mise run worktree:new <slug> --issue <N>' or a "
    "new plan in mise.local.toml) or mark the next phase 'in_progress' before "
    "editing tracked repository files."
)
ISSUE_DENY_REASON = (
    "PWF guard: active repo edits require GitHub issue-linked metadata "
    "(GITHUB_ISSUE in mise.local.toml, or '# Task Plan: #<N>' / "
    "'## Goal: Implement https://github.com/.../issues/<N>' in task_plan.md). "
    "Use 'mise run worktree:new <slug> --issue <N>' (only ROADMAP.md / docs/** "
    "with an active plan are exempt)."
)


# #1292: the check that a plan compares existing solutions. It is a program of its own, so a refusal (valid JSON)
# and a broken check (anything else) can't be confused, and a project can bring its own.
EXISTING_SOLUTIONS = (
    Path(__file__).resolve().parents[3] / ".config/mise/lib/existing_solutions.py"
)


def _allow() -> dict[str, Any]:
    return {"decision": "allow"}


def _deny(reason: str = DENY_REASON) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _resolve_target_path(args: Any, base_dir: Path | None) -> Path | None:
    if not isinstance(args, dict):
        return None
    for key in ("Path", "TargetFile", "path", "target_file"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            # Verbatim path: stripping is only the blank check above (F4).
            candidate = Path(os.path.expanduser(val))
            if not candidate.is_absolute() and base_dir is not None:
                candidate = base_dir / candidate
            try:
                return candidate.resolve(strict=False)
            except OSError:
                return candidate
    return None


def _is_within_dir(candidate: Path, parent: Path) -> bool:
    try:
        return candidate.resolve(strict=False).is_relative_to(
            parent.resolve(strict=False)
        )
    except OSError:
        return False


def _find_git_repo_root(target: Path) -> Path | None:
    start = target if target.is_dir() else target.parent
    for directory in (start, *start.parents):
        if (directory / ".git").exists():
            return directory
    return None


def _read_plan_id_from_mise_local(repo_root: Path) -> tuple[bool, str]:
    local_cfg = repo_root / "mise.local.toml"
    if not local_cfg.is_file():
        return False, ""
    try:
        text = local_cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, ""

    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None

    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return True, ""
        if isinstance(parsed, dict):
            env_tbl = parsed.get("env")
            if isinstance(env_tbl, dict):
                val = env_tbl.get("PLAN_ID")
                if isinstance(val, str):
                    return True, val.strip()
        return False, ""

    for line in text.splitlines():
        stripped = line.split("#", 1)[0]
        match = PLAN_ID_LINE_RE.match(stripped)
        if match:
            return True, match.group(1).strip()
    return False, ""


def _format_ns_timestamp(ns: int | None = None) -> str:
    raw_ns = time.time_ns() if ns is None else ns
    sec, rem = divmod(raw_ns, 1_000_000_000)
    dt = datetime.fromtimestamp(sec, timezone.utc).astimezone()
    return f"{dt:%Y%m%dT%H%M%S}.{rem:09d}{dt:%z}"


def _valid_slug(slug: str) -> bool:
    return bool(slug and SAFE_SLUG_RE.match(slug) and slug not in (".", ".."))


def _read_issue_from_mise_local(repo_root: Path) -> tuple[bool, str]:
    local_cfg = repo_root / "mise.local.toml"
    if not local_cfg.is_file():
        return False, ""
    try:
        text = local_cfg.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, ""

    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None

    raw_issue: Any = None
    raw_url: Any = None
    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return True, ""
        if isinstance(parsed, dict):
            env_tbl = parsed.get("env")
            if isinstance(env_tbl, dict):
                if "GITHUB_ISSUE" in env_tbl:
                    raw_issue = env_tbl.get("GITHUB_ISSUE")
                if "GITHUB_ISSUE_URL" in env_tbl:
                    raw_url = env_tbl.get("GITHUB_ISSUE_URL")
    else:
        for line in text.splitlines():
            in_quotes = False
            escaped = False
            cut = len(line)
            for idx, ch in enumerate(line):
                if escaped:
                    escaped = False
                    continue
                if ch == "\\" and in_quotes:
                    escaped = True
                    continue
                if ch == '"':
                    in_quotes = not in_quotes
                elif ch == "#" and not in_quotes:
                    cut = idx
                    break
            stripped = line[:cut]
            m_issue = GITHUB_ISSUE_LINE_RE.match(stripped)
            if m_issue:
                raw_issue = m_issue.group(1)
            m_url = GITHUB_ISSUE_URL_LINE_RE.match(stripped)
            if m_url:
                raw_url = m_url.group(1)

    has_any = raw_issue is not None or raw_url is not None
    if not has_any:
        return False, ""

    issue_num = ""
    if raw_issue is not None:
        if isinstance(raw_issue, bool):
            return True, ""
        if isinstance(raw_issue, int):
            if raw_issue <= 0:
                return True, ""
            issue_num = str(raw_issue)
        elif isinstance(raw_issue, str):
            m = ISSUE_NUM_RE.match(raw_issue.strip())
            if not m:
                return True, ""
            issue_num = m.group(1)
        else:
            return True, ""

    url_num = ""
    if raw_url is not None:
        if not isinstance(raw_url, str):
            return True, ""
        m_url = ISSUE_URL_RE.search(raw_url.strip())
        if not m_url:
            return True, ""
        url_num = m_url.group(1)

    if issue_num and url_num and issue_num != url_num:
        return True, ""
    return True, issue_num or url_num


def _extract_task_plan_issue(plan_path: Path) -> tuple[bool, str]:
    try:
        lines = plan_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False, ""
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]

    heading_num = ""
    goal_num = ""
    in_goal = False
    for raw in lines:
        line = raw.rstrip("\r")
        if line.startswith("# "):
            in_goal = False
            if not heading_num:
                m_head = TASK_PLAN_ISSUE_RE.match(line)
                if m_head:
                    heading_num = m_head.group(1)
            continue
        if re.match(r"^##\s+Goal\s*$", line):
            in_goal = True
            continue
        if in_goal and re.match(r"^##?\s+", line):
            in_goal = False
        if in_goal and not goal_num:
            m_goal = ISSUE_URL_RE.search(line)
            if m_goal:
                goal_num = m_goal.group(1)

    if heading_num and goal_num and heading_num != goal_num:
        return True, ""
    if heading_num:
        return True, heading_num
    if goal_num:
        return True, goal_num
    return False, ""


def _parse_head_branch(head_path: Path) -> str:
    try:
        raw = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "unknown"
    if raw.startswith("ref:"):
        ref = raw[4:].strip()
        if ref.startswith("refs/heads/"):
            return ref[len("refs/heads/") :]
        return ref or "unknown"
    return "detached" if raw else "unknown"


def _check_linked_worktree(repo_root: Path) -> tuple[bool, str]:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        head_file = dot_git / "HEAD"
        branch = _parse_head_branch(head_file) if head_file.is_file() else "main"
        return False, branch
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return False, "unknown"
        if not raw.lower().startswith("gitdir:"):
            return False, "unknown"
        gitdir = Path(raw.split(":", 1)[1].strip())
        if not gitdir.is_absolute():
            gitdir = (repo_root / gitdir).resolve(strict=False)
        if not gitdir.is_dir():
            return False, "unknown"
        is_wt_dir = (
            gitdir / "commondir"
        ).is_file() or gitdir.parent.name == "worktrees"
        if not is_wt_dir:
            return False, "unknown"
        head_file = gitdir / "HEAD"
        if not head_file.is_file():
            return False, "unknown"
        branch = _parse_head_branch(head_file)
        if branch in ("main", "master", "", "unknown"):
            return False, branch or "unknown"
        return True, branch
    return False, "unknown"


def _is_docs_or_roadmap_bypass(target_path: Path, repo_root: Path) -> bool:
    try:
        rel = target_path.resolve(strict=False).relative_to(
            repo_root.resolve(strict=False)
        )
    except (ValueError, OSError):
        return False
    if rel.as_posix() in DOCS_BYPASS_FILES:
        return True
    return bool(
        len(rel.parts) >= 2
        and rel.parts[0] == "docs"
        and rel.suffix.lower() in DOCS_BYPASS_SUFFIXES
    )


def _is_plan_all_complete(plan_path: Path) -> bool:
    try:
        lines = plan_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]

    total = 0
    counts = {"complete": 0, "in_progress": 0, "pending": 0}
    in_phase = False
    status_count = 0
    phase_status = ""
    has_active_status = False
    invalid = False
    malformed_heading = False
    fence_char = ""
    fence_len = 0

    def finish_phase() -> None:
        nonlocal in_phase, status_count, phase_status, has_active_status, invalid
        if in_phase:
            if status_count != 1:
                invalid = True
            elif phase_status != "in_progress":
                counts[phase_status] += 1
            if has_active_status:
                counts["in_progress"] += 1
        in_phase = False
        status_count = 0
        phase_status = ""
        has_active_status = False

    for raw in lines:
        line = raw.rstrip("\r")
        fence_match = FENCE_RE.match(line)
        if fence_match:
            marker_run, rest = fence_match.group(1), fence_match.group(2)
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
        if fence_char or BLOCKQUOTE_RE.match(line):
            continue
        if MALFORMED_PHASE_RE.match(line):
            finish_phase()
            malformed_heading = True
            continue
        if PHASE_HEADING_RE.match(line):
            finish_phase()
            total += 1
            in_phase = True
            continue
        if ANY_HEADING_RE.match(line):
            finish_phase()
            continue
        if in_phase:
            for match in STATUS_TOKEN_RE.finditer(line):
                token = match.group(1) or match.group(2)
                if token:
                    status_count += 1
                    phase_status = token
                    if token == "in_progress":
                        has_active_status = True

    finish_phase()
    valid = not invalid and not malformed_heading and fence_char == "" and total > 0
    return (
        valid
        and counts["complete"] == total
        and counts["in_progress"] == 0
        and counts["pending"] == 0
    )


def _resolve_active_plan(repo_root: Path) -> Path | None:
    pwf_root_raw = os.environ.get("PWF_PLAN_ROOT", "").strip()
    env_plan_id = os.environ.get("PLAN_ID", "").strip()
    if pwf_root_raw:
        base = Path(os.path.expanduser(pwf_root_raw)).resolve(strict=False)
        if not base.is_dir():
            return None
        if env_plan_id:
            if not _valid_slug(env_plan_id):
                return None
            candidate = base / ".planning" / env_plan_id / "task_plan.md"
            return candidate if candidate.is_file() else None
        has_local_pin, local_plan_id = _read_plan_id_from_mise_local(repo_root)
        if has_local_pin:
            if not _valid_slug(local_plan_id):
                return None
            candidate = base / ".planning" / local_plan_id / "task_plan.md"
            return candidate if candidate.is_file() else None
    else:
        base = repo_root
        has_local_pin, local_plan_id = _read_plan_id_from_mise_local(repo_root)
        if has_local_pin:
            if not _valid_slug(local_plan_id):
                return None
            candidate = base / ".planning" / local_plan_id / "task_plan.md"
            return candidate if candidate.is_file() else None
        if env_plan_id:
            if not _valid_slug(env_plan_id):
                return None
            candidate = base / ".planning" / env_plan_id / "task_plan.md"
            return candidate if candidate.is_file() else None

    active_file = base / ".planning" / ".active_plan"
    if active_file.is_file():
        try:
            active_id = active_file.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError:
            return None
        if active_id:
            if not _valid_slug(active_id):
                return None
            candidate = base / ".planning" / active_id / "task_plan.md"
            return candidate if candidate.is_file() else None

    planning_dir = base / ".planning"
    if not planning_dir.is_dir():
        return None
    candidates = [
        p
        for p in sorted(planning_dir.glob("*/task_plan.md"))
        if p.parent.name != ".archive" and p.is_file()
    ]
    return candidates[0] if len(candidates) == 1 else None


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
                if flag in {"-u", "--unset", "-C", "--chdir"} and idx + 1 < len(
                    segment
                ):
                    idx += 2
                    continue
                idx += 1
            continue
        if Path(tok).name in {"exec", "command"}:
            idx += 1
            continue
        break
    return segment[idx:]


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
        if tok in SEPARATORS or (tok and all(ch in PUNCT_SEP_CHARS for ch in tok)):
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


def _extract_worktree_targets(
    command: str, base_dir: Path | None
) -> list[tuple[str, list[Path], tuple[list[Path], list[Path], tuple[str, ...]]]]:
    """Extract all `(label_slug, extra_wt_dirs, (git_starts, exact_paths, suffix))` from `worktree:rm` and `git worktree remove` calls."""
    targets: list[
        tuple[str, list[Path], tuple[list[Path], list[Path], tuple[str, ...]]]
    ] = []
    seen: set[tuple[str, str]] = set()
    mise_val_flags = {"-C", "--cd", "-E", "--env", "-j", "--jobs", "--profiles"}
    git_val_flags = {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--exec-path",
        "--config-env",
    }

    for seg in _split_shell_segments(command):
        stripped = _strip_env_prefix(seg)
        if not stripped:
            continue
        prog = Path(stripped[0]).name
        if prog == "mise":
            mise_dir: Path | None = None
            i = 1
            while i < len(stripped):
                tok = stripped[i]
                if tok in {"-C", "--cd"} and i + 1 < len(stripped):
                    p = Path(os.path.expanduser(stripped[i + 1]))
                    mise_dir = (
                        p.resolve(strict=False)
                        if p.is_absolute()
                        else (base_dir / p).resolve(strict=False)
                        if base_dir is not None
                        else None
                    )
                    i += 2
                    continue
                if tok.startswith("--cd="):
                    p = Path(os.path.expanduser(tok.split("=", 1)[1]))
                    mise_dir = (
                        p.resolve(strict=False)
                        if p.is_absolute()
                        else (base_dir / p).resolve(strict=False)
                        if base_dir is not None
                        else None
                    )
                    i += 1
                    continue
                if tok in mise_val_flags and i + 1 < len(stripped):
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                break
            if i >= len(stripped) or stripped[i] != "run":
                continue
            i += 1
            while i < len(stripped):
                tok = stripped[i]
                if tok in mise_val_flags and i + 1 < len(stripped):
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                break
            if i >= len(stripped) or not (
                stripped[i] == "worktree:rm" or stripped[i].endswith(":worktree:rm")
            ):
                continue
            end_opts = False
            for token in stripped[i + 1 :]:
                if not end_opts and token == "--":
                    end_opts = True
                    continue
                if not end_opts and token.startswith("-"):
                    continue
                if _valid_slug(token):
                    key = (token, str(mise_dir) if mise_dir else "")
                    if key not in seen:
                        seen.add(key)
                        mise_dirs = [mise_dir] if mise_dir else []
                        targets.append((token, mise_dirs, (mise_dirs, [], ())))
                break
        elif prog == "git":
            git_base = base_dir
            i = 1
            while i < len(stripped):
                tok = stripped[i]
                if tok == "-C" and i + 1 < len(stripped):
                    p = Path(os.path.expanduser(stripped[i + 1]))
                    git_base = (
                        p.resolve(strict=False)
                        if p.is_absolute()
                        else (git_base / p).resolve(strict=False)
                        if git_base is not None
                        else None
                    )
                    i += 2
                    continue
                if tok.startswith("-C") and len(tok) > 2:
                    p = Path(os.path.expanduser(tok[2:]))
                    git_base = (
                        p.resolve(strict=False)
                        if p.is_absolute()
                        else (git_base / p).resolve(strict=False)
                        if git_base is not None
                        else None
                    )
                    i += 1
                    continue
                if tok in git_val_flags and i + 1 < len(stripped):
                    i += 2
                    continue
                if tok.startswith("-"):
                    i += 1
                    continue
                break
            if (
                i + 1 >= len(stripped)
                or stripped[i] != "worktree"
                or stripped[i + 1] != "remove"
            ):
                continue
            end_opts = False
            for token in stripped[i + 2 :]:
                if not end_opts and token == "--":
                    end_opts = True
                    continue
                if not end_opts and token.startswith("-"):
                    continue
                cand_path = Path(os.path.expanduser(token))
                resolved_dirs: list[Path] = []
                if cand_path.is_absolute():
                    resolved_dirs.append(cand_path.resolve(strict=False))
                elif git_base is not None:
                    resolved_dirs.append((git_base / cand_path).resolve(strict=False))
                slug = (
                    (resolved_dirs[0].name if resolved_dirs else "")
                    or cand_path.name
                    or token
                )
                if slug:
                    key = (slug, str(resolved_dirs[0]) if resolved_dirs else "")
                    if key not in seen:
                        seen.add(key)
                        git_starts = [git_base] if git_base is not None else []
                        # A relative argument (`foo`, `ext/foo`) also names a registered worktree by its trailing path.
                        suffix = () if cand_path.is_absolute() else cand_path.parts
                        targets.append(
                            (slug, resolved_dirs, (git_starts, resolved_dirs, suffix))
                        )
                break
    return targets


def _extract_worktree_rm_slug(command: str) -> str | None:
    targets = _extract_worktree_targets(command, None)
    return targets[0][0] if targets else None


def _git_common_parent(repo_root: Path) -> Path | None:
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return repo_root
    if dot_git.is_file():
        try:
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if raw.lower().startswith("gitdir:"):
            gitdir = Path(raw.split(":", 1)[1].strip())
            if not gitdir.is_absolute():
                gitdir = (repo_root / gitdir).resolve(strict=False)
            for parent in (gitdir, *gitdir.parents):
                if parent.name == ".git":
                    return parent.parent
    return None


def _plans_for_worktree_dir(wt_dir: Path, slug: str) -> list[Path]:
    if not wt_dir.is_dir():
        return []
    found: list[Path] = []
    has_local_pin, local_plan_id = _read_plan_id_from_mise_local(wt_dir)
    if has_local_pin and _valid_slug(local_plan_id):
        found.append(wt_dir / ".planning" / local_plan_id / "task_plan.md")
    planning_dir = wt_dir / ".planning"
    active_file = planning_dir / ".active_plan"
    if active_file.is_file():
        try:
            active_id = active_file.read_text(
                encoding="utf-8", errors="replace"
            ).strip()
        except OSError:
            active_id = ""
        if _valid_slug(active_id):
            found.append(planning_dir / active_id / "task_plan.md")
    found.append(planning_dir / slug / "task_plan.md")
    if planning_dir.is_dir():
        for candidate in sorted(planning_dir.glob(f"*-{slug}/task_plan.md")):
            if candidate.parent.name != ".archive":
                found.append(candidate)
        if (wt_dir / ".git").is_file():
            for candidate in sorted(planning_dir.glob("*/task_plan.md")):
                if candidate.parent.name != ".archive":
                    found.append(candidate)
    return [p for p in found if p.is_file()]


def _git_worktree_entries(start: Path) -> list[tuple[Path, str]]:
    """`(path, branch ref)` for every worktree git knows from `start`, main checkout first."""
    if not start.is_dir():
        return []
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_DIR")}
    for key in ("GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
        env.pop(key, None)
    try:
        proc = subprocess.run(
            ["git", "-C", str(start), "worktree", "list", "--porcelain", "-z"],
            capture_output=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    entries: list[tuple[Path, str]] = []
    path: Path | None = None
    branch = ""
    for field in [os.fsdecode(f) for f in [*proc.stdout.split(b"\0"), b""]]:
        if field.startswith("worktree "):
            path, branch = Path(field[len("worktree ") :]), ""
        elif field.startswith("branch "):
            branch = field[len("branch ") :]
        elif not field and path is not None:
            entries.append((path, branch))
            path = None
    return entries


def _git_worktree_dirs(
    base_dir: Path | None,
    slug: str,
    starts: list[Path],
    exact: list[Path],
    suffix: tuple[str, ...] = (),
) -> list[Path]:
    """Linked worktrees for `slug` as git reports them, wherever they live.

    Asks git from the cwd and every `-C` directory (so the answer is the same from the
    main checkout or from inside any worktree). When the command names a registered
    worktree by path (`exact`), that worktree alone is the target; otherwise a worktree
    matches by its `wt/<slug>` branch or by directory name `<slug>` / `<repo>-<slug>`.
    """
    # The command's effective directory (`-C`) replaces the hook cwd; the cwd is used only when
    # the command does not override it. Each start is listed once.
    starts = [d for d in (*(starts or [base_dir]),) if d is not None]
    listings: dict[str, list[tuple[Path, str]]] = {}
    for start in starts:
        key = str(start.resolve(strict=False))
        if key not in listings:
            listings[key] = _git_worktree_entries(start)
    found: list[Path] = []
    named = {str(d.resolve(strict=False)) for d in exact}
    for entries in listings.values():
        for wt_path, _ in entries[1:]:
            resolved = wt_path.resolve(strict=False)
            if str(resolved) in named and resolved not in found:
                found.append(resolved)
    if found or (exact and not suffix):
        # A path the command names is the only target; an unregistered one stays unresolved.
        # A bare name (`git worktree remove foo`) may still match a registered worktree by its trailing name.
        return found
    for entries in listings.values():
        for wt_path, branch in entries[1:]:
            resolved = wt_path.resolve(strict=False)
            if suffix:
                # git matches a relative argument against the registered paths' trailing components.
                if wt_path.parts[-len(suffix) :] == suffix and resolved not in found:
                    found.append(resolved)
            elif (
                branch == f"refs/heads/wt/{slug}"
                or wt_path.name in (slug, f"{entries[0][0].name}-{slug}")
            ) and resolved not in found:
                found.append(resolved)
    return found


def _candidate_worktree_plans(base_dir: Path | None, slug: str) -> list[Path]:
    roots: list[Path] = []
    pwf_root_raw = os.environ.get("PWF_PLAN_ROOT", "").strip()
    if pwf_root_raw:
        roots.append(Path(os.path.expanduser(pwf_root_raw)))
    if base_dir is not None:
        roots.append(base_dir)
        repo_root = _find_git_repo_root(base_dir)
        if repo_root is not None:
            roots.append(repo_root)
            common_parent = _git_common_parent(repo_root)
            if common_parent is not None:
                roots.append(common_parent)

    plans: list[Path] = []
    seen: set[str] = set()
    for r in roots:
        candidates: list[Path] = [r / ".planning" / slug / "task_plan.md"]
        if (r / ".planning").is_dir():
            candidates.extend(sorted((r / ".planning").glob(f"*-{slug}/task_plan.md")))
        for wt_dir in (
            r.parent / f"{r.name}-{slug}",
            r.parent / f"{r.name}-worktrees" / slug,
            r.parent / f"{r.name}-wt" / slug,
        ):
            candidates.extend(_plans_for_worktree_dir(wt_dir, slug))
        for candidate in candidates:
            if candidate.parent.name != ".archive" and candidate.is_file():
                try:
                    key = str(candidate.resolve())
                except OSError:
                    key = str(candidate)
                if key not in seen:
                    seen.add(key)
                    plans.append(candidate)
    return plans


def _shared_reviews_path() -> Path:
    override = os.environ.get("AGY_LEARN_STATE_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(override)) / "reviews.jsonl"
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = (
        Path(os.path.expanduser(xdg_state))
        if xdg_state
        else Path.home() / ".local" / "state"
    )
    return base / "agy-learn" / "reviews.jsonl"


def _count_plan_errors(text: str) -> int:
    in_section = False
    err_heading_level = 0
    fence_char = ""
    fence_len = 0
    count = 0
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        fence_match = FENCE_RE.match(line)
        if fence_match:
            marker_run, rest = fence_match.group(1), fence_match.group(2)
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
        if fence_char:
            continue
        stripped = line.strip()
        err_match = ERROR_HEADING_RE.match(stripped)
        if err_match:
            in_section = True
            err_heading_level = len(err_match.group(1))
            continue
        if in_section:
            heading_match = ANY_MD_HEADING_RE.match(stripped)
            if heading_match and len(heading_match.group(1)) <= err_heading_level:
                break
        if not in_section or not stripped.startswith("|"):
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if not cells:
            continue
        if all(re.fullmatch(r":?-{1,}:?", c or "-") for c in cells):
            continue
        first_norm = cells[0].lower().rstrip(".")
        if first_norm in {"error", "issue", "errors"}:
            continue
        if first_norm in ERROR_PLACEHOLDER_CELLS or all(
            c.lower().rstrip(".") in ERROR_PLACEHOLDER_CELLS for c in cells
        ):
            continue
        count += 1
    return count


def _is_bare_plan_key(raw_key: str) -> bool:
    stripped = raw_key.strip()
    if not stripped:
        return False
    return (
        "/" not in stripped
        and "\\" not in stripped
        and not stripped.endswith("task_plan.md")
    )


def _normalize_review_plan_key(raw_key: str, repo_root_raw: Any = None) -> str:
    stripped = raw_key.strip()
    if _is_bare_plan_key(stripped):
        return stripped
    expanded = Path(os.path.expanduser(stripped))
    if expanded.is_absolute():
        try:
            return str(expanded.resolve(strict=False))
        except OSError:
            return stripped
    if isinstance(repo_root_raw, str) and repo_root_raw.strip():
        try:
            base = Path(os.path.expanduser(repo_root_raw.strip()))
            return str((base / expanded).resolve(strict=False))
        except OSError:
            return stripped
    return expanded.as_posix()


def _read_shared_review_details(
    reviews_path: Path | None = None,
) -> dict[str, dict[str, Any]]:
    path = reviews_path or _shared_reviews_path()
    if not path.is_file():
        return {}
    latest: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    for raw in lines:
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        raw_key = rec.get("plan_key")
        sha = rec.get("plan_sha256")
        outcome = rec.get("outcome")
        ts_ns = rec.get("timestamp_unix_ns", 0)
        if not (
            isinstance(raw_key, str)
            and raw_key.strip()
            and isinstance(sha, str)
            and sha
            and isinstance(outcome, str)
            and outcome
        ):
            continue
        key = _normalize_review_plan_key(raw_key, rec.get("repo_root"))
        ns_val = ts_ns if isinstance(ts_ns, int) and not isinstance(ts_ns, bool) else 0
        raw_err = rec.get("error_count", 0)
        err_count = (
            raw_err if isinstance(raw_err, int) and not isinstance(raw_err, bool) else 0
        )
        prev = latest.get(key)
        prev_ns = prev.get("_ns", -1) if prev is not None else -1
        if prev is None or ns_val >= prev_ns:
            entry = dict(rec)
            entry["_key"] = key
            entry["_ns"] = ns_val
            entry["_error_count"] = err_count
            latest[key] = entry
    return latest


def _read_shared_reviews(
    reviews_path: Path | None = None,
) -> dict[str, tuple[str, str, int]]:
    details = _read_shared_review_details(reviews_path)
    return {
        key: (str(rec["plan_sha256"]), str(rec["outcome"]), int(rec["_ns"]))
        for key, rec in details.items()
    }


def _lookup_shared_review_for_plan(
    shared_details: dict[str, dict[str, Any]],
    plan_path: Path,
    plan_key: str,
    digest: str,
) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    direct = shared_details.get(plan_key)
    if direct is not None:
        candidates.append(direct)
    if plan_path.parent.parent.name == ".planning":
        rel_key = f".planning/{plan_path.parent.name}/{plan_path.name}"
        rel_rec = shared_details.get(rel_key)
        if rel_rec is not None and rel_rec.get("plan_sha256") == digest:
            candidates.append(rel_rec)
    if not candidates:
        return None
    return max(candidates, key=lambda rec: int(rec.get("_ns", 0)))


def _check_worktree_rm(
    payload: dict[str, Any], base_dir: Path | None, command: str
) -> dict[str, Any]:
    targets = _extract_worktree_targets(command, base_dir)
    if not targets:
        return _allow()

    pending_keys: set[str] = set()
    owing_plans: dict[str, Any] = {}
    artifact_raw = payload.get("artifactDirectoryPath")
    if isinstance(artifact_raw, str) and artifact_raw.strip():
        artifact_dir = Path(os.path.expanduser(artifact_raw.strip()))
        state_path = artifact_dir / ".post-task-learn-state.json"
        if state_path.is_file():
            try:
                raw_state = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, json.JSONDecodeError):
                raw_state = {}
            if isinstance(raw_state, dict):
                op = raw_state.get("owing_learn")
                if isinstance(op, dict):
                    owing_plans = op
                pend = raw_state.get("pending_proposal")
                if isinstance(pend, dict):
                    if isinstance(pend.get("plan_key"), str):
                        pending_keys.add(pend["plan_key"])
                    pend_list = pend.get("pending_plans")
                    if isinstance(pend_list, list):
                        for item in pend_list:
                            if isinstance(item, dict) and isinstance(
                                item.get("plan_key"), str
                            ):
                                pending_keys.add(item["plan_key"])

    shared_details = _read_shared_review_details()
    valid_outcomes = ("proposed", "no_new_proposals", "applied")

    for slug, extra_wt_dirs, (git_starts, exact_dirs, suffix) in targets:
        resolved_by_git = False
        plans = _candidate_worktree_plans(base_dir, slug)
        seen_keys = {str(p.resolve(strict=False)) for p in plans}
        for wt_dir in extra_wt_dirs:
            for extra_plan in _plans_for_worktree_dir(wt_dir, slug):
                ekey = str(extra_plan.resolve(strict=False))
                if ekey not in seen_keys:
                    seen_keys.add(ekey)
                    plans.append(extra_plan)
        for git_wt in _git_worktree_dirs(
            base_dir, slug, git_starts, exact_dirs, suffix
        ):
            resolved_by_git = True
            for extra_plan in _plans_for_worktree_dir(git_wt, slug):
                ekey = str(extra_plan.resolve(strict=False))
                if ekey not in seen_keys:
                    seen_keys.add(ekey)
                    plans.append(extra_plan)
        if not plans:
            if resolved_by_git:
                continue
            return _deny(
                f"PWF/learn guard: cannot resolve a worktree for '{slug}' "
                "(`git worktree list` has no matching entry). Refusing the removal "
                "because its plan's `/learn` review cannot be checked; verify the "
                "slug with `git worktree list` (an already-removed worktree needs no "
                "`worktree:rm`) and retry from the main checkout."
            )

        for plan_path in plans:
            try:
                plan_key = str(plan_path.resolve())
                plan_bytes = plan_path.read_bytes()
                digest = hashlib.sha256(plan_bytes).hexdigest()
            except OSError:
                continue
            logged_error_rows = _count_plan_errors(
                plan_bytes.decode("utf-8", errors="replace")
            )
            shared_rec = _lookup_shared_review_for_plan(
                shared_details, plan_path, plan_key, digest
            )
            if (
                shared_rec is not None
                and shared_rec.get("plan_sha256") == digest
                and shared_rec.get("outcome") == "owing_learn"
            ):
                return _deny(
                    f"PWF/learn guard: completed plan '{slug}' is marked `owing_learn` "
                    "(retry-exhausted `/learn` review). Run `/learn` and record a review "
                    "before removing its worktree."
                )
            shared_outcome_ok = (
                shared_rec is not None
                and shared_rec.get("plan_sha256") == digest
                and shared_rec.get("outcome") in valid_outcomes
            )
            if shared_outcome_ok and shared_rec is not None:
                recorded_error_count = int(shared_rec.get("_error_count", 0))
                if logged_error_rows > recorded_error_count:
                    return _deny(
                        f"PWF/learn guard: completed plan '{slug}' logged {logged_error_rows} error row(s) "
                        f"under `## Errors Encountered`, exceeding recorded review error_count={recorded_error_count}. "
                        "Re-run `/learn` and record a matching review (`--error-count`, substantive `--notes`, "
                        "and `--plan-error-ref` or proposals) before removing its worktree."
                    )
            if not shared_outcome_ok and (
                owing_plans.get(plan_key) == digest or plan_key in pending_keys
            ):
                return _deny(
                    f"PWF/learn guard: run `/learn` on completed plan '{slug}' "
                    "(and record a review in reviews.jsonl) before removing its worktree."
                )
            # Validate strictly against shared reviews.jsonl; local learned_plans cache alone never bypasses.
            if not shared_outcome_ok:
                return _deny(
                    f"PWF/learn guard: run `/learn` on completed plan '{slug}' "
                    "and record a validated review in reviews.jsonl before removing its worktree."
                )
    return _allow()


# The hook itself is stopped after 10 seconds in Claude. A commit can wait.
EDIT_SECONDS = 6
COMMIT_SECONDS = 60
CHECK_BROKEN = "the check for existing solutions is broken"
CHECK_SLOW = "the check for existing solutions took too long"


def _existing_solutions(
    repo_root: Path, plan: Path | None, *args: str, env: dict[str, str], seconds: int
) -> dict[str, Any] | str:
    """The check's verdict with `ok` added, or what is wrong with the check itself."""
    command = ["/usr/bin/python3", "-I", "-B", str(EXISTING_SOLUTIONS)]
    command += ["--repo", str(repo_root), *(["--plan", str(plan)] if plan else [])]
    try:
        done = subprocess.run(
            [*command, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=seconds,
            env=env,
            check=False,
        )
        verdict = json.loads(done.stdout)
        if not isinstance(verdict["version"], int):
            return CHECK_BROKEN
        return {**verdict, "ok": done.returncode == 0}
    except subprocess.TimeoutExpired:
        return CHECK_SLOW
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return CHECK_BROKEN


def _check_edit(
    repo_root: Path,
    plan: Path,
    targets: list[Path],
    moves: dict[Path, Path] | None = None,
) -> dict[str, Any]:
    """Refuse a first edit of code before the plan compares existing solutions."""
    root = repo_root.resolve()
    args = [f"--target={target.relative_to(root).as_posix()}" for target in targets]
    names = {
        new.relative_to(root).as_posix(): old.relative_to(root).as_posix()
        for new, old in (moves or {}).items()
        if new in targets and old in targets
    }
    args.append(f"--moves={json.dumps(names)}")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    verdict = _existing_solutions(repo_root, plan, *args, env=env, seconds=EDIT_SECONDS)
    if isinstance(verdict, str):
        # One bug here would otherwise stop every edit on every machine, its own repair included.
        return {
            "decision": "allow",
            "reason": f"PWF guard: {verdict}, so this edit was NOT checked. "
            "The commit will be refused until it works. Tell your lead.",
        }
    if verdict["ok"]:
        return _allow()
    message = f"PWF guard: {verdict.get('message') or verdict.get('why')}"
    if verdict.get("configured"):
        return _deny(message)
    # The project has not switched this on (no existing-solutions.json on its main branch): say it once, at the start.
    # Nor is a hint any use where git finds no main branch at all; the commit step refuses that case.
    if verdict.get("started") or verdict.get("needed") == "none":
        return _allow()
    return {"decision": "allow", "reason": f"Only a hint here. {message}"}


def _check_commit(repo_root: Path) -> int:
    """hk pre-commit step: the same question about what is staged, however it was written."""
    if not _check_linked_worktree(repo_root)[0]:
        return 0
    plan = _resolve_active_plan(repo_root)
    # Git's own variables stay: a partial commit names its index in them.
    env = dict(os.environ)
    verdict = _existing_solutions(
        repo_root, plan, "--staged", env=env, seconds=COMMIT_SECONDS
    )
    if isinstance(verdict, str):
        sys.stderr.write(
            f"{verdict[0].upper()}{verdict[1:]}: run python3 -I -B {EXISTING_SOLUTIONS} --plan {plan} --staged by hand. "
            "This step runs the copy in your worktree, so repairing it there lets the commit through.\n"
        )
        return 1
    if verdict["ok"]:
        return 0
    sys.stderr.write(f"{verdict.get('message') or verdict.get('why')}\n")
    return 1


def _run_hook(
    payload: dict[str, Any], collect: list[tuple[Path, Path, Path]] | None = None
) -> dict[str, Any]:
    """`collect` takes the checked (repo, plan, target) of a patch with many files, for one check of them all."""
    if os.environ.get("AGY_DISABLE_PWF_GUARD") == "1":
        return _allow()

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return _allow()
    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str):
        return _allow()

    cwd_raw = payload.get("cwd")
    base_dir: Path | None = (
        Path(os.path.expanduser(cwd_raw))
        if isinstance(cwd_raw, str) and cwd_raw.strip()
        else None
    )
    if base_dir is None:
        wp = payload.get("workspacePaths")
        if isinstance(wp, list) and wp and isinstance(wp[0], str) and wp[0].strip():
            base_dir = Path(os.path.expanduser(wp[0]))

    if tool_name == "run_command":
        args = tool_call.get("args")
        if isinstance(args, dict) and isinstance(args.get("CommandLine"), str):
            return _check_worktree_rm(payload, base_dir, args["CommandLine"])
        return _allow()

    if tool_name not in EDIT_TOOLS:
        return _allow()

    target_path = _resolve_target_path(tool_call.get("args"), base_dir)
    if target_path is None:
        return _allow()

    artifact_raw = payload.get("artifactDirectoryPath")
    if isinstance(artifact_raw, str) and artifact_raw.strip():
        artifact_dir = Path(os.path.expanduser(artifact_raw.strip()))
        if _is_within_dir(target_path, artifact_dir):
            return _allow()

    repo_root = _find_git_repo_root(target_path)
    if repo_root is None or not (repo_root / ".mode").is_file():
        return _allow()

    if _is_within_dir(target_path, repo_root / ".planning"):
        return _allow()
    if target_path == (repo_root / "mise.local.toml").resolve(strict=False):
        return _allow()

    is_linked, branch = _check_linked_worktree(repo_root)
    if not is_linked and _is_docs_or_roadmap_bypass(target_path, repo_root):
        return _allow()

    plan_path = _resolve_active_plan(repo_root)
    if plan_path is None:
        return _deny()
    if _is_plan_all_complete(plan_path):
        return _deny(COMPLETE_DENY_REASON)
    if _is_docs_or_roadmap_bypass(target_path, repo_root):
        return _allow()

    if not is_linked:
        return _deny(
            f"PWF guard: active repo edits in PWF-adopted repos must run in a "
            f"non-main linked worktree (current branch={branch}). Create one with "
            "'mise run worktree:new <slug> --issue <N>' (only ROADMAP.md / docs/** "
            "with an active plan are exempt)."
        )

    has_local_issue, local_issue = _read_issue_from_mise_local(repo_root)
    if has_local_issue and not local_issue:
        return _deny(ISSUE_DENY_REASON)
    has_plan_issue, plan_issue = _extract_task_plan_issue(plan_path)
    if has_plan_issue and not plan_issue:
        return _deny(ISSUE_DENY_REASON)
    if has_local_issue and has_plan_issue and local_issue != plan_issue:
        return _deny(
            f"PWF guard: GITHUB_ISSUE (#{local_issue}) in mise.local.toml "
            f"disagrees with task_plan.md (#{plan_issue}). Reconcile the link."
        )
    if not local_issue and not plan_issue:
        return _deny(ISSUE_DENY_REASON)
    if collect is not None:
        collect.append((repo_root, plan_path, target_path))
        return _allow()
    return _check_edit(repo_root, plan_path, [target_path])


def _harness_deny_output(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _run_hook_other_harness(payload: dict[str, Any], harness: str) -> dict[str, Any]:
    """Claude/Codex PreToolUse modes: translate to synthetic agy payloads, reuse _run_hook.

    Claude edit tools carry tool_input.file_path; Codex apply_patch carries a
    unified patch in tool_input.command. Allow is `{}`; deny is the shared
    hookSpecificOutput.permissionDecision form both harnesses accept.
    """
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str):
        return {}
    recognized_edit = (harness == "claude" and tool_name in CLAUDE_EDIT_TOOLS) or (
        harness == "codex" and tool_name == CODEX_EDIT_TOOL
    )
    if not recognized_edit:
        return {}
    tool_input = payload.get("tool_input")
    cwd_raw = payload.get("cwd")
    cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw.strip() else None
    targets: list[str] = []
    moved: set[int] = set()  # targets that are the new place of the one before
    if isinstance(tool_input, dict):
        if harness == "claude":
            for key in ("file_path", "notebook_path"):
                val = tool_input.get(key)
                if isinstance(val, str) and val.strip():
                    # Verbatim (F4): strip only proves non-blank.
                    targets.append(val)
                    break
        else:
            for key in ("command", "patch"):
                val = tool_input.get(key)
                if isinstance(val, str) and val:
                    found = list(PATCH_FILE_RE.finditer(val))
                    targets.extend(m.group(1) for m in found)
                    heads = [m.group().lstrip() for m in found]
                    moved = {
                        i for i, h in enumerate(heads) if h.startswith("*** Move to:")
                    }
                    break
            if cwd:
                # Codex treats a leading ~/ literally (cwd/~/...), never
                # home-expanded; qualify against cwd so the shared resolver
                # cannot expanduser the target outside the adopted repo.
                base = Path(cwd)
                targets = [str(base / t) if t.startswith("~") else t for t in targets]
    if not targets:
        # A recognized edit whose payload carries no target path must not slip
        # through as an allow: the harness schema may have changed, or the
        # patch parser failed. Fail closed with a diagnostic (#727 F2).
        return _harness_deny_output(
            "PWF guard: recognized edit call carries no target path "
            f"(tool={tool_name}, harness={harness}); the harness payload schema "
            "may have changed or the patch could not be parsed. Refusing the "
            "edit instead of skipping plan enforcement."
        )
    collected: list[tuple[Path, Path, Path]] = []
    moves: dict[Path, Path] = {}
    before: Path | None = None
    for i, target in enumerate(targets):
        count = len(collected)
        res = _run_hook(
            {
                **({"cwd": cwd} if cwd else {}),
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": target},
                },
            },
            collected,
        )
        if res.get("decision") == "deny":
            return _harness_deny_output(str(res.get("reason", DENY_REASON)))
        here = collected[-1][2] if len(collected) > count else None
        if i in moved and here and before:
            moves[here] = before
        before = here
    hints: list[str] = []
    for repo_root, plan in dict.fromkeys(entry[:2] for entry in collected):
        paths = [entry[2] for entry in collected if entry[:2] == (repo_root, plan)]
        res = _check_edit(repo_root, plan, paths, moves)
        if res.get("decision") == "deny":
            return _harness_deny_output(str(res.get("reason", DENY_REASON)))
        hints += [str(res["reason"])] if res.get("reason") else []
    # A launcher turns every answer it doesn't know into a deny. Claude's asks for hints. Codex's does not: Codex would
    # have to trust the changed hook again, and that restarts each idle Codex tab on the Mac.
    if hints and os.environ.get("PWF_GUARD_HINTS") == "1":
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": "\n".join(hints),
            }
        }
    return {}


def _process_stdin_text(raw_stdin: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw_stdin)
    except (json.JSONDecodeError, ValueError):
        return _allow()
    if not isinstance(payload, dict):
        return _allow()
    return _run_hook(payload)


def _check_hooks_json(path: Path) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "agy-pwf-guard" not in data:
        raise AssertionError(f"missing 'agy-pwf-guard' in {path}")
    block = data["agy-pwf-guard"]
    pre_handlers = block.get("PreToolUse") if isinstance(block, dict) else None
    if not isinstance(pre_handlers, list) or not pre_handlers:
        raise AssertionError(f"missing PreToolUse handlers for agy-pwf-guard in {path}")
    first = pre_handlers[0]
    matcher = first.get("matcher", "") if isinstance(first, dict) else ""
    if (
        not isinstance(matcher, str)
        or "edit_file" not in matcher
        or "run_command" not in matcher
    ):
        raise AssertionError(f"unexpected PreToolUse matcher: {matcher!r}")
    inner = first.get("hooks") if isinstance(first, dict) else None
    if not isinstance(inner, list) or not inner:
        raise AssertionError(f"missing PreToolUse hooks list in {path}")
    cmd = inner[0].get("command", "") if isinstance(inner[0], dict) else ""
    if not isinstance(cmd, str) or "agy-pwf-guard.py" not in cmd:
        raise AssertionError(f"unexpected hook command: {cmd!r}")
    if cmd.removeprefix("/usr/bin/python3 ").startswith("/") or "/Users/" in cmd:
        raise AssertionError(
            f"hook command must be portable relative path, got: {cmd!r}"
        )


def _run_self_check(hooks_json_path: Path | None) -> list[str]:
    import tempfile

    checks: list[str] = []
    saved_env = {
        k: os.environ.pop(k, None)
        for k in (
            "PLAN_ID",
            "PWF_PLAN_ROOT",
            "AGY_DISABLE_PWF_GUARD",
            "XDG_STATE_HOME",
            "AGY_LEARN_STATE_DIR",
        )
    }
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.environ["XDG_STATE_HOME"] = str(root / "xdg-state")

            # 1. Non-PWF repo allowed
            non_pwf = root / "plain-repo"
            (non_pwf / ".git").mkdir(parents=True)
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(non_pwf / "README.md")},
                    }
                }
            )
            assert res == _allow(), f"non-pwf should allow: {res}"
            checks.append("non_pwf_repo_allowed")

            # 2. Artifact dir allowed even when inside PWF repo
            pwf_repo = root / "pwf-repo"
            (pwf_repo / ".git").mkdir(parents=True)
            (pwf_repo / ".mode").write_text("autonomous\n", encoding="utf-8")
            art_dir = pwf_repo / "artifacts"
            art_dir.mkdir()
            res = _run_hook(
                {
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(art_dir / "notes.md")},
                    },
                }
            )
            assert res == _allow(), f"artifact dir should allow: {res}"
            checks.append("artifact_dir_allowed")

            # 3. .planning/** and mise.local.toml allowed without an active plan
            for bootstrap_target in (
                pwf_repo / ".planning" / "demo" / "task_plan.md",
                pwf_repo / "mise.local.toml",
            ):
                res = _run_hook(
                    {
                        "toolCall": {
                            "name": "write_file",
                            "args": {"Path": str(bootstrap_target)},
                        }
                    }
                )
                assert res == _allow(), f"bootstrap path should allow: {res}"
            checks.append("planning_and_mise_local_allowed")

            # 4. PWF repo without plan denies edits to tracked files
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(pwf_repo / "AGENTS.md")},
                    }
                }
            )
            assert res.get("decision") == "deny", f"missing plan should deny: {res}"
            checks.append("pwf_missing_plan_denied")

            # 5. Ambiguous multiple plans without active pin denies
            for slug in ("plan-a", "plan-b"):
                pdir = pwf_repo / ".planning" / slug
                pdir.mkdir(parents=True)
                (pdir / "task_plan.md").write_text(
                    "# Plan\n\n### Phase 1: Work\n**Status:** in_progress\n",
                    encoding="utf-8",
                )
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(pwf_repo / "AGENTS.md")},
                    }
                }
            )
            assert res.get("decision") == "deny", f"ambiguous plans should deny: {res}"
            checks.append("ambiguous_plans_denied")

            # 6. Pinning PLAN_ID in mise.local.toml allows edits in an issue-linked worktree
            wt_active = root / "pwf-repo-active"
            wt_active.mkdir()
            (wt_active / ".mode").write_text("autonomous\n", encoding="utf-8")
            wt_active_gitdir = pwf_repo / ".git" / "worktrees" / "active"
            wt_active_gitdir.mkdir(parents=True)
            (wt_active_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
            (wt_active_gitdir / "HEAD").write_text(
                "ref: refs/heads/wt/active\n", encoding="utf-8"
            )
            (wt_active / ".git").write_text(
                f"gitdir: {wt_active_gitdir}\n", encoding="utf-8"
            )
            for slug, issue_num in (("plan-a", "6"), ("plan-b", "7")):
                pdir = wt_active / ".planning" / slug
                pdir.mkdir(parents=True)
                (pdir / "task_plan.md").write_text(
                    f"# Task Plan: #{issue_num} Work\n\n### Phase 1: Work\n**Status:** in_progress\n",
                    encoding="utf-8",
                )
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-a"\n', encoding="utf-8"
            )
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "AGENTS.md")},
                    }
                }
            )
            assert res == _allow(), f"mise.local.toml pin should allow: {res}"
            checks.append("mise_local_pin_allowed")

            # 7. Env PLAN_ID overrides and validates exact slug
            (wt_active / "mise.local.toml").unlink()
            os.environ["PLAN_ID"] = "plan-b"
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "AGENTS.md")},
                    }
                }
            )
            assert res == _allow(), f"env PLAN_ID should allow: {res}"
            os.environ["PLAN_ID"] = "missing-plan"
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "AGENTS.md")},
                    }
                }
            )
            assert res.get("decision") == "deny", f"bad env PLAN_ID should deny: {res}"
            checks.append("env_plan_id_enforced")

            # 8. All-complete plan denies tracked edits while still allowing .planning/** and mise.local.toml
            done_dir = pwf_repo / ".planning" / "plan-done"
            done_dir.mkdir(parents=True)
            (done_dir / "task_plan.md").write_text(
                "# Done\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            os.environ["PLAN_ID"] = "plan-done"
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(pwf_repo / "AGENTS.md")},
                    }
                }
            )
            assert res.get("decision") == "deny", f"complete plan should deny: {res}"
            assert (
                _run_hook(
                    {
                        "toolCall": {
                            "name": "write_file",
                            "args": {"Path": str(pwf_repo / "mise.local.toml")},
                        }
                    }
                )
                == _allow()
            )
            checks.append("complete_plan_denied")

            # 9. worktree:rm requires matching learned_plans digest in .post-task-learn-state.json
            wt_demo = root / "pwf-repo-demo"
            wt_plan_dir = wt_demo / ".planning" / "demo"
            wt_plan_dir.mkdir(parents=True)
            wt_plan = wt_plan_dir / "task_plan.md"
            wt_plan.write_text(
                "# Demo\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            (pwf_repo / ".git" / "worktrees" / "demo").mkdir(parents=True)
            (wt_demo / ".git").write_text(
                f"gitdir: {pwf_repo / '.git' / 'worktrees' / 'demo'}\n",
                encoding="utf-8",
            )
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {"CommandLine": "git status"},
                        },
                    }
                )
                == _allow()
            )
            res = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm demo"},
                    },
                }
            )
            assert res.get("decision") == "deny", (
                f"unlearned worktree:rm should deny: {res}"
            )
            demo_digest = hashlib.sha256(wt_plan.read_bytes()).hexdigest()
            (art_dir / ".post-task-learn-state.json").write_text(
                json.dumps(
                    {
                        "last_line": 1,
                        "learned_plans": {str(wt_plan.resolve()): demo_digest},
                    }
                ),
                encoding="utf-8",
            )
            # Local .post-task-learn-state.json alone without shared reviews.jsonl must still deny.
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {
                                "CommandLine": "mise run worktree:rm demo --force"
                            },
                        },
                    }
                ).get("decision")
                == "deny"
            )
            # Multi-target chained command or shell wrapper with an unreviewed worktree also denies.
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {
                                "CommandLine": "zsh -lc 'git worktree remove ../pwf-repo-demo'"
                            },
                        },
                    }
                ).get("decision")
                == "deny"
            )
            reviews_path = _shared_reviews_path()
            reviews_path.parent.mkdir(parents=True, exist_ok=True)
            reviews_path.write_text(
                json.dumps(
                    {
                        "review_id": "rev-selfcheck-demo",
                        "plan_key": str(wt_plan.resolve()),
                        "plan_sha256": demo_digest,
                        "outcome": "no_new_proposals",
                        "error_count": 0,
                        "timestamp_unix_ns": 1000,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {
                                "CommandLine": "mise run worktree:rm demo --force"
                            },
                        },
                    }
                )
                == _allow()
            )
            checks.append("worktree_rm_learn_gate")

            # 10. mise.local.toml pin overrides stale completed os.environ["PLAN_ID"]
            os.environ["PLAN_ID"] = "plan-done"
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-a"\n', encoding="utf-8"
            )
            res = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "AGENTS.md")},
                    }
                }
            )
            assert res == _allow(), (
                f"mise.local.toml should override stale env PLAN_ID: {res}"
            )
            checks.append("mise_local_overrides_stale_env_plan_id")

            # 11. Invalid or missing mise.local.toml pin fails closed despite valid env PLAN_ID
            os.environ["PLAN_ID"] = "plan-b"
            for bad_slug in ("missing-local", "../bad"):
                (pwf_repo / "mise.local.toml").write_text(
                    f'[env]\nPLAN_ID = "{bad_slug}"\n', encoding="utf-8"
                )
                res = _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(pwf_repo / "AGENTS.md")},
                        }
                    }
                )
                assert res.get("decision") == "deny", (
                    f"invalid mise.local.toml ({bad_slug}) must deny despite env PLAN_ID: {res}"
                )
            (pwf_repo / "mise.local.toml").unlink()
            os.environ.pop("PLAN_ID", None)
            checks.append("invalid_mise_local_fails_closed_despite_env")

            # 12. worktree:rm resolves date-prefixed .planning/YYYY-MM-DD-<slug> and -wt/ layouts
            wt_dated = root / "pwf-repo-dated"
            wt_dated_plan_dir = wt_dated / ".planning" / "2026-11-23-dated"
            wt_dated_plan_dir.mkdir(parents=True)
            wt_dated_plan = wt_dated_plan_dir / "task_plan.md"
            wt_dated_plan.write_text(
                "# Dated\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            (wt_dated / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "2026-11-23-dated"\n', encoding="utf-8"
            )
            res12a = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm dated"},
                    },
                }
            )
            assert res12a.get("decision") == "deny", (
                f"unlearned dated worktree:rm should deny: {res12a}"
            )
            dated_digest = hashlib.sha256(wt_dated_plan.read_bytes()).hexdigest()
            (art_dir / ".post-task-learn-state.json").write_text(
                json.dumps(
                    {
                        "last_line": 1,
                        "learned_plans": {str(wt_dated_plan.resolve()): dated_digest},
                    }
                ),
                encoding="utf-8",
            )
            dated_rev = _shared_reviews_path()
            dated_rev.parent.mkdir(parents=True, exist_ok=True)
            with dated_rev.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "review_id": "rev-selfcheck-dated",
                            "plan_key": str(wt_dated_plan.resolve()),
                            "plan_sha256": dated_digest,
                            "outcome": "no_new_proposals",
                            "error_count": 0,
                            "timestamp_unix_ns": 1000,
                        }
                    )
                    + "\n"
                )
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {"CommandLine": "mise run worktree:rm dated"},
                        },
                    }
                )
                == _allow()
            )

            wt_kb = root / "pwf-repo-wt" / "kb-dated"
            wt_kb_plan_dir = wt_kb / ".planning" / "2026-11-23-kb-dated"
            wt_kb_plan_dir.mkdir(parents=True)
            wt_kb_plan = wt_kb_plan_dir / "task_plan.md"
            wt_kb_plan.write_text(
                "# KB\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            res12b = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm kb-dated"},
                    },
                }
            )
            assert res12b.get("decision") == "deny", (
                f"unlearned -wt worktree:rm should deny: {res12b}"
            )
            kb_sha = hashlib.sha256(wt_kb_plan.read_bytes()).hexdigest()
            (art_dir / ".post-task-learn-state.json").write_text(
                json.dumps(
                    {
                        "last_line": 1,
                        "learned_plans": {str(wt_kb_plan.resolve()): kb_sha},
                    }
                ),
                encoding="utf-8",
            )
            # Local state alone must NOT bypass reviews.jsonl!
            res12_local_only = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "artifactDirectoryPath": str(art_dir),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm kb-dated"},
                    },
                }
            )
            assert res12_local_only.get("decision") == "deny", (
                f"local learned_plans without reviews.jsonl must deny: {res12_local_only}"
            )
            xdg_state12 = root / "xdg-state-12"
            os.environ["XDG_STATE_HOME"] = str(xdg_state12)
            rev12 = xdg_state12 / "agy-learn" / "reviews.jsonl"
            rev12.parent.mkdir(parents=True, exist_ok=True)
            rev12.write_text(
                json.dumps(
                    {
                        "plan_key": str(wt_kb_plan.resolve()),
                        "plan_sha256": kb_sha,
                        "outcome": "no_new_proposals",
                        "timestamp_unix_ns": 100,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            assert (
                _run_hook(
                    {
                        "cwd": str(pwf_repo),
                        "artifactDirectoryPath": str(art_dir),
                        "toolCall": {
                            "name": "run_command",
                            "args": {"CommandLine": "mise run worktree:rm kb-dated"},
                        },
                    }
                )
                == _allow()
            )
            wt_unrev = root / "pwf-repo-wt-unrev"
            wt_unrev_plan_dir = wt_unrev / ".planning" / "unrev"
            wt_unrev_plan_dir.mkdir(parents=True)
            (wt_unrev / ".git").write_text(
                f"gitdir: {pwf_repo / '.git' / 'worktrees' / 'unrev'}\n",
                encoding="utf-8",
            )
            (wt_unrev_plan_dir / "task_plan.md").write_text(
                "# Unrev\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            # Multi-worktree:rm & git worktree remove & shell-wrapped check must evaluate EVERY target
            res_multi = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {
                            "CommandLine": "zsh -lic 'mise run worktree:rm kb-dated && git worktree remove ../pwf-repo-wt-unrev'"
                        },
                    },
                }
            )
            assert res_multi.get("decision") == "deny", (
                f"chained shell-wrapped git worktree remove must deny: {res_multi}"
            )
            checks.append("worktree_rm_date_prefixed_and_wt_layout_gate")

            # 13. Primary main checkout denies code/AGENTS edits even with issue-linked plan,
            # while allowing narrow ROADMAP.md and docs/** bypass when active plan exists.
            (pwf_repo / ".git" / "HEAD").write_text(
                "ref: refs/heads/main\n", encoding="utf-8"
            )
            main_plan_dir = pwf_repo / ".planning" / "main-issue-6"
            main_plan_dir.mkdir(parents=True)
            (main_plan_dir / "task_plan.md").write_text(
                "# Task Plan: #6 Main\n\n### Phase 1: Do\n**Status:** in_progress\n",
                encoding="utf-8",
            )
            (pwf_repo / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "main-issue-6"\nGITHUB_ISSUE = "6"\n',
                encoding="utf-8",
            )
            res_main_code = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(pwf_repo / "tasks" / "worktree" / "new")},
                    }
                }
            )
            assert res_main_code.get("decision") == "deny", (
                f"main checkout must deny code edits: {res_main_code}"
            )
            for bypass_rel in ("ROADMAP.md", "docs/guide.md"):
                res_bypass = _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(pwf_repo / bypass_rel)},
                        }
                    }
                )
                assert res_bypass == _allow(), (
                    f"{bypass_rel} with active plan should allow: {res_bypass}"
                )
            checks.append("main_checkout_denied_docs_roadmap_bypass_allowed")

            # 14. Linked worktree enforces issue-linked metadata (mise.local.toml or task_plan.md)
            unlinked_dir = wt_active / ".planning" / "plan-unlinked"
            unlinked_dir.mkdir(parents=True)
            (unlinked_dir / "task_plan.md").write_text(
                "# Task Plan: Unlinked\n\n## Goal\nDo work\n\n### Phase 1: Do\n**Status:** in_progress\n",
                encoding="utf-8",
            )
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-unlinked"\n', encoding="utf-8"
            )
            res_unlinked = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "src.py")},
                    }
                }
            )
            assert res_unlinked.get("decision") == "deny", (
                f"unlinked worktree plan must deny code edit: {res_unlinked}"
            )
            assert (
                _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(wt_active / "ROADMAP.md")},
                        }
                    }
                )
                == _allow()
            )

            # GITHUB_ISSUE in mise.local.toml satisfies issue link
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-unlinked"\nGITHUB_ISSUE = "42"\n',
                encoding="utf-8",
            )
            assert (
                _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(wt_active / "src.py")},
                        }
                    }
                )
                == _allow()
            )

            # ## Goal URL in task_plan.md satisfies issue link
            goal_url_dir = wt_active / ".planning" / "plan-goal-url"
            goal_url_dir.mkdir(parents=True)
            (goal_url_dir / "task_plan.md").write_text(
                "# Task Plan: Via URL\n\n## Goal\nImplement https://github.com/org/repo/issues/19\n\n### Phase 1: Do\n**Status:** in_progress\n",
                encoding="utf-8",
            )
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-goal-url"\n', encoding="utf-8"
            )
            assert (
                _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(wt_active / "src.py")},
                        }
                    }
                )
                == _allow()
            )

            # Mismatched GITHUB_ISSUE vs task_plan.md fails closed
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-goal-url"\nGITHUB_ISSUE = "99"\n',
                encoding="utf-8",
            )
            res_mismatch = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(wt_active / "src.py")},
                    }
                }
            )
            assert res_mismatch.get("decision") == "deny", (
                f"mismatched issue must deny: {res_mismatch}"
            )
            checks.append("linked_worktree_issue_mapping_enforced")

            # 15. Nanosecond timestamp formatting (zero-padded 9 decimals)
            sample_ts = _format_ns_timestamp(1_700_000_000_000_000_007)
            assert ".000000007" in sample_ts, f"expected 9-digit zero pad: {sample_ts}"
            assert NS_TIMESTAMP_RE.match(sample_ts), (
                f"timestamp format mismatch: {sample_ts}"
            )
            checks.append("nanosecond_timestamp_format")

            # 16. Cross-session worktree:rm lookup checks $XDG_STATE_HOME/agy-learn/reviews.jsonl
            xdg_state16 = root / "xdg-state-16"
            os.environ["XDG_STATE_HOME"] = str(xdg_state16)
            wt_cross = root / "pwf-repo-cross16"
            wt_cross_plan_dir = wt_cross / ".planning" / "2026-11-23-cross16"
            wt_cross_plan_dir.mkdir(parents=True)
            wt_cross_plan = wt_cross_plan_dir / "task_plan.md"
            wt_cross_plan.write_text(
                "# Cross16\n\n### Phase 1: Do\n**Status:** complete\n",
                encoding="utf-8",
            )
            cross_sha = hashlib.sha256(wt_cross_plan.read_bytes()).hexdigest()
            reviews_path16 = xdg_state16 / "agy-learn" / "reviews.jsonl"
            reviews_path16.parent.mkdir(parents=True)
            # Without review and without artifactDirectoryPath -> still denies!
            res16a = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm cross16"},
                    },
                }
            )
            assert res16a.get("decision") == "deny", f"case 16a should deny: {res16a}"
            # Owing review denies even across sessions
            reviews_path16.write_text(
                json.dumps(
                    {
                        "plan_key": str(wt_cross_plan.resolve()),
                        "plan_sha256": cross_sha,
                        "outcome": "owing_learn",
                        "timestamp_unix_ns": 100,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res16b = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm cross16"},
                    },
                }
            )
            assert res16b.get("decision") == "deny", (
                f"case 16b owing_learn should deny: {res16b}"
            )
            # Valid no_new_proposals review later clears cross-session worktree:rm
            with reviews_path16.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "plan_key": str(wt_cross_plan.resolve()),
                            "plan_sha256": cross_sha,
                            "outcome": "no_new_proposals",
                            "timestamp_unix_ns": 200,
                        }
                    )
                    + "\n"
                )
            res16c = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm cross16"},
                    },
                }
            )
            assert res16c == _allow(), f"case 16c shared review should allow: {res16c}"
            # Stale local pending_proposal / owing_learn must NOT override shared_ok; multi-plan pending_plans denied when unreviewed
            art16 = root / "art16"
            art16.mkdir()
            (art16 / ".post-task-learn-state.json").write_text(
                json.dumps(
                    {
                        "learned_plans": {},
                        "owing_learn": {str(wt_cross_plan.resolve()): cross_sha},
                        "pending_proposal": {
                            "plan_key": "/nonexistent/other.md",
                            "pending_plans": [
                                {"plan_key": str(wt_cross_plan.resolve())}
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            res16d = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "artifactDirectoryPath": str(art16),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm cross16"},
                    },
                }
            )
            assert res16d == _allow(), (
                f"case 16d shared_ok should override stale local state: {res16d}"
            )
            checks.append("worktree_rm_cross_session_shared_reviews")

            # 17. ROADMAP.md and docs/** on main are not blocked by stale all-complete ENV PLAN_ID
            (pwf_repo / "mise.local.toml").unlink(missing_ok=True)
            os.environ["PLAN_ID"] = "plan-done"
            for bypass_rel in ("ROADMAP.md", "docs/guide.md"):
                res17 = _run_hook(
                    {
                        "toolCall": {
                            "name": "edit_file",
                            "args": {"Path": str(pwf_repo / bypass_rel)},
                        }
                    }
                )
                assert res17 == _allow(), (
                    f"case 17 {bypass_rel} on main should allow despite stale complete PLAN_ID: {res17}"
                )
            res17_code = _run_hook(
                {
                    "toolCall": {
                        "name": "edit_file",
                        "args": {"Path": str(pwf_repo / "AGENTS.md")},
                    }
                }
            )
            assert res17_code.get("decision") == "deny", (
                f"case 17 non-doc on main must still deny: {res17_code}"
            )
            os.environ.pop("PLAN_ID", None)
            checks.append("main_docs_roadmap_bypass_with_stale_complete_env_plan_id")

            # 18. Errors Encountered row-count cross-check blocks undercounted reviews
            wt_err18 = root / "pwf-repo-err18"
            wt_err18_dir = wt_err18 / ".planning" / "2026-11-23-err18"
            wt_err18_dir.mkdir(parents=True)
            wt_err18_plan = wt_err18_dir / "task_plan.md"
            wt_err18_plan.write_text(
                "# Err18\n\n### Phase 1: Do\n**Status:** complete\n\n"
                "## Errors Encountered\n| Error | Resolution |\n|---|---|\n"
                "| None yet | - |\n| Bug 1 | Fixed 1 |\n| Bug 2 | Fixed 2 |\n\n"
                "```markdown\n| Fake error in fence | Ignored |\n```\n",
                encoding="utf-8",
            )
            assert _count_plan_errors(wt_err18_plan.read_text(encoding="utf-8")) == 2
            err18_sha = hashlib.sha256(wt_err18_plan.read_bytes()).hexdigest()
            reviews_path16.write_text(
                json.dumps(
                    {
                        "plan_key": str(wt_err18_plan.resolve()),
                        "plan_sha256": err18_sha,
                        "error_count": 1,
                        "outcome": "no_new_proposals",
                        "timestamp_unix_ns": 300,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res18a = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm err18"},
                    },
                }
            )
            assert res18a.get("decision") == "deny", (
                f"case 18a undercounted error_count must deny: {res18a}"
            )
            with reviews_path16.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "plan_key": str(wt_err18_plan.resolve()),
                            "plan_sha256": err18_sha,
                            "error_count": 2,
                            "outcome": "no_new_proposals",
                            "timestamp_unix_ns": 400,
                        }
                    )
                    + "\n"
                )
            res18b = _run_hook(
                {
                    "cwd": str(pwf_repo),
                    "toolCall": {
                        "name": "run_command",
                        "args": {"CommandLine": "mise run worktree:rm err18"},
                    },
                }
            )
            assert res18b == _allow(), (
                f"case 18b matching error_count should allow: {res18b}"
            )
            checks.append("worktree_rm_errors_encountered_cross_check")

            # 18b. Worktrees resolve through git, wherever they live (arbitrary root,
            # `.worktrees` dir), from the main checkout or another worktree; an unknown
            # slug fails closed.
            real = root / "real-repo"
            real.mkdir()
            git_env = {
                **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                "GIT_CONFIG_GLOBAL": os.devnull,
            }

            def _git(*argv: str) -> None:
                subprocess.run(
                    ["git", "-C", str(real), *argv],
                    check=True,
                    capture_output=True,
                    env=git_env,
                )

            _git("init", "-q", "-b", "main")
            _git(
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "i",
            )
            real_plans: dict[str, Path] = {}
            for slug, wt_dir in (
                ("rootwt", root / "wt-root" / "real-repo" / "rootwt"),
                ("dotwt", root / "real-repo.worktrees" / "dotwt"),
            ):
                wt_dir.parent.mkdir(parents=True, exist_ok=True)
                _git("worktree", "add", "-q", "-b", f"wt/{slug}", str(wt_dir))
                real_plans[slug] = wt_dir / ".planning" / slug / "task_plan.md"
                real_plans[slug].parent.mkdir(parents=True)
                real_plans[slug].write_text(
                    "# W\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
                )

            def _rm_decision(cwd: Path, command: str) -> dict[str, Any]:
                return _run_hook(
                    {
                        "cwd": str(cwd),
                        "toolCall": {
                            "name": "run_command",
                            "args": {"CommandLine": command},
                        },
                    }
                )

            os.environ["XDG_STATE_HOME"] = str(root / "xdg-state-18b")
            for slug, plan in real_plans.items():
                for cwd in (real, plan.parents[2]):
                    res = _rm_decision(cwd, f"mise run worktree:rm {slug}")
                    assert res.get("decision") == "deny", (
                        f"git-resolved {slug} (cwd={cwd}) must deny unreviewed: {res}"
                    )
            # A `mise -C <worktree>` directory is not the target; `.` and `..` resolve to a path.
            noplan_dir = root / "wt-root" / "real-repo" / "noplan"
            _git("worktree", "add", "-q", "-b", "wt/noplan", str(noplan_dir))
            dot_cwd = real_plans["dotwt"].parents[2]
            for cwd, cmd in (
                (real, f"mise -C {noplan_dir} run worktree:rm bogus"),
                (dot_cwd, "git worktree remove ."),
                (dot_cwd, "git worktree remove --force .."),
            ):
                res = _rm_decision(cwd, cmd)
                assert res.get("decision") == "deny", f"{cmd!r} must deny: {res}"
            # `git -C <repo>` from a cwd outside any repo still resolves the worktree by path.
            outside = _rm_decision(root, f"git -C {real} worktree remove {noplan_dir}")
            assert outside == _allow(), (
                f"-C start must resolve a plan-less worktree: {outside}"
            )
            # A worktree whose directory name differs from its branch slug, with a dated plan dir.
            custom = root / "wt-root" / "real-repo" / "custom"
            _git("worktree", "add", "-q", "-b", "wt/feature", str(custom))
            dated = custom / ".planning" / "2026-12-12-feature"
            dated.mkdir(parents=True)
            (dated / "task_plan.md").write_text(
                "# F\n\n### Phase 1: Do\n**Status:** complete\n", encoding="utf-8"
            )
            for cmd in (
                f"git worktree remove {custom}",
                "mise run worktree:rm feature",
            ):
                res = _rm_decision(real, cmd)
                assert res.get("decision") == "deny", f"{cmd!r} must deny: {res}"
            # `-C` selects the repository: an unreviewed same-slug worktree in the cwd repo is not its target.
            other = root / "real-other"
            other.mkdir()
            subprocess.run(
                ["git", "-C", str(other), "init", "-q", "-b", "main"],
                check=True,
                capture_output=True,
                env=git_env,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(other),
                    "-c",
                    "user.name=t",
                    "-c",
                    "user.email=t@t",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "i",
                ],
                check=True,
                capture_output=True,
                env=git_env,
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(other),
                    "worktree",
                    "add",
                    "-q",
                    "-b",
                    "wt/rootwt",
                    str(root / "wt-other" / "rootwt"),
                ],
                check=True,
                capture_output=True,
                env=git_env,
            )
            res = _rm_decision(real, f"mise -C {other} run worktree:rm rootwt")
            assert res == _allow(), f"-C repo decides, not the cwd repo: {res}"
            # A path registered only in another repository is not resolved from this one.
            res = _rm_decision(
                real, f"git worktree remove {root / 'wt-other' / 'rootwt'}"
            )
            assert res.get("decision") == "deny", (
                f"foreign repo path must not resolve: {res}"
            )
            res = _rm_decision(real, "mise run worktree:rm no-such-slug")
            assert res.get("decision") == "deny", (
                f"unknown slug must fail closed: {res}"
            )
            reviewed = real_plans["rootwt"]
            reviews_18b = _shared_reviews_path()
            reviews_18b.parent.mkdir(parents=True, exist_ok=True)
            reviews_18b.write_text(
                json.dumps(
                    {
                        "plan_key": str(reviewed.resolve()),
                        "plan_sha256": hashlib.sha256(
                            reviewed.read_bytes()
                        ).hexdigest(),
                        "outcome": "no_new_proposals",
                        "timestamp_unix_ns": 500,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            assert _rm_decision(real, "mise run worktree:rm rootwt") == _allow(), (
                "reviewed git-resolved worktree must allow"
            )
            # A bare name git resolves by trailing name is checked against that worktree (reviewed: allow).
            assert _rm_decision(real, "git worktree remove rootwt") == _allow(), (
                "bare registered name must resolve through git"
            )
            # An unregistered path never falls back to a same-named registered worktree.
            res = _rm_decision(real, f"git worktree remove {root / 'gone' / 'rootwt'}")
            assert res.get("decision") == "deny", f"unregistered path must deny: {res}"
            checks.append("worktree_rm_resolved_through_git_fail_closed")

            # 19. Claude/Codex harness modes reuse the same PLAN_ID enforcement:
            # no pin (ambiguous plans) denies, mise.local.toml pin allows.
            os.environ.pop("PLAN_ID", None)
            (wt_active / "mise.local.toml").unlink(missing_ok=True)
            res_claude_deny = _run_hook_other_harness(
                {
                    "cwd": str(wt_active),
                    "tool_name": "Edit",
                    "tool_input": {"file_path": str(wt_active / "src.py")},
                },
                "claude",
            )
            assert (
                res_claude_deny.get("hookSpecificOutput", {}).get("permissionDecision")
                == "deny"
            ), f"claude edit without PLAN_ID pin should deny: {res_claude_deny}"
            res_codex_deny = _run_hook_other_harness(
                {
                    "cwd": str(wt_active),
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "command": "*** Begin Patch\n*** Update File: src.py\n@@\n-x\n+y\n*** End Patch\n"
                    },
                },
                "codex",
            )
            assert (
                res_codex_deny.get("hookSpecificOutput", {}).get("permissionDecision")
                == "deny"
            ), f"codex apply_patch without PLAN_ID pin should deny: {res_codex_deny}"
            (wt_active / "mise.local.toml").write_text(
                '[env]\nPLAN_ID = "plan-a"\n', encoding="utf-8"
            )
            assert (
                _run_hook_other_harness(
                    {
                        "cwd": str(wt_active),
                        "tool_name": "Edit",
                        "tool_input": {"file_path": str(wt_active / "src.py")},
                    },
                    "claude",
                )
                == {}
            ), "claude edit with PLAN_ID pin should allow"
            assert (
                _run_hook_other_harness(
                    {
                        "cwd": str(wt_active),
                        "tool_name": "apply_patch",
                        "tool_input": {
                            "command": "*** Begin Patch\n*** Update File: src.py\n@@\n-x\n+y\n*** End Patch\n"
                        },
                    },
                    "codex",
                )
                == {}
            ), "codex apply_patch with PLAN_ID pin should allow"
            assert (
                _run_hook_other_harness(
                    {
                        "cwd": str(wt_active),
                        "tool_name": "Read",
                        "tool_input": {"file_path": str(wt_active / "src.py")},
                    },
                    "claude",
                )
                == {}
            ), "non-edit claude tools should allow"
            # Recognized edits with no extractable target fail closed (#727 F2).
            for harness_name, payload in (
                (
                    "claude",
                    {
                        "cwd": str(wt_active),
                        "tool_name": "Edit",
                        "tool_input": {},
                    },
                ),
                (
                    "codex",
                    {
                        "cwd": str(wt_active),
                        "tool_name": "apply_patch",
                        "tool_input": {"command": "*** Begin Patch\n*** End Patch\n"},
                    },
                ),
            ):
                res_notarget = _run_hook_other_harness(payload, harness_name)
                assert (
                    res_notarget.get("hookSpecificOutput", {}).get("permissionDecision")
                    == "deny"
                ), (
                    f"{harness_name} recognized edit without target should deny: {res_notarget}"
                )
            # Verbatim paths (#727 final F3/F4): a trailing-space docs path is a
            # different file and must not inherit the main-checkout docs bypass.
            res_space = _run_hook_other_harness(
                {
                    "cwd": str(pwf_repo),
                    "tool_name": "Edit",
                    "tool_input": {"file_path": str(pwf_repo / "docs" / "guide.md ")},
                },
                "claude",
            )
            assert (
                res_space.get("hookSpecificOutput", {}).get("permissionDecision")
                == "deny"
            ), f"trailing-space docs path must not inherit bypass: {res_space}"
            res_space_patch = _run_hook_other_harness(
                {
                    "cwd": str(pwf_repo),
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "command": "*** Begin Patch\n*** Update File: docs/guide.md \n@@\n-x\n+y\n*** End Patch\n"
                    },
                },
                "codex",
            )
            assert (
                res_space_patch.get("hookSpecificOutput", {}).get("permissionDecision")
                == "deny"
            ), f"patch trailing-space path must not inherit bypass: {res_space_patch}"
            # Leading-whitespace headers are extracted as a superset (F7).
            res_indented = _run_hook_other_harness(
                {
                    "cwd": str(pwf_repo),
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "command": "*** Begin Patch\n  *** Update File: src.py\n@@\n-x\n+y\n*** Add File: docs/guide.md\n+hi\n*** End Patch\n"
                    },
                },
                "codex",
            )
            assert (
                res_indented.get("hookSpecificOutput", {}).get("permissionDecision")
                == "deny"
            ), f"indented patch header must be extracted: {res_indented}"
            # Codex ~/ patch paths are literal cwd-relative (never expanded):
            # qualified against wt_active they hit the same plan checks.
            tilde_payload = {
                "cwd": str(wt_active),
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": "*** Begin Patch\n*** Add File: ~/new.py\n+hi\n*** End Patch\n"
                },
            }
            assert _run_hook_other_harness(tilde_payload, "codex") == {}, (
                "codex ~/ patch with PLAN_ID pin should allow"
            )
            checks.append("claude_codex_harness_modes_enforced")

        if hooks_json_path is not None:
            _check_hooks_json(hooks_json_path)
            checks.append("hooks_json_portable")
    finally:
        for k, v in saved_env.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)

    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Run built-in regression checks in a temporary directory.",
    )
    parser.add_argument(
        "--check-hooks-json",
        type=Path,
        default=None,
        help="Verify hooks.json registers agy-pwf-guard cleanly.",
    )
    parser.add_argument(
        "--harness",
        choices=("agy", "claude", "codex"),
        default="agy",
        help="Payload/output dialect; agy is the native hooks.json format.",
    )
    parser.add_argument(
        "--check-commit",
        action="store_true",
        help="hk pre-commit: refuse a commit whose plan compares no existing solutions.",
    )
    args = parser.parse_args()

    if args.check_commit:
        return _check_commit(Path.cwd())

    if args.harness != "agy" and not args.self_check:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            result = (
                _run_hook_other_harness(payload, args.harness)
                if isinstance(payload, dict)
                else {}
            )
        except (
            Exception
        ) as exc:  # fail closed: a broken guard must not wave edits through
            result = _harness_deny_output(
                f"PWF guard error ({type(exc).__name__}): {exc}. "
                "Fix agy-pwf-guard.py before editing repository files."
            )
        sys.stdout.write(json.dumps(result) + "\n")
        return 0

    if args.self_check:
        checks = _run_self_check(args.check_hooks_json)
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "verified_at": _format_ns_timestamp(),
                    "checks": checks,
                }
            )
            + "\n"
        )
        return 0

    if args.check_hooks_json is not None:
        _check_hooks_json(args.check_hooks_json)
        sys.stdout.write(
            json.dumps(
                {
                    "status": "ok",
                    "verified_at": _format_ns_timestamp(),
                    "checks": ["hooks_json_portable"],
                }
            )
            + "\n"
        )
        return 0

    result = _process_stdin_text(sys.stdin.read())
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
