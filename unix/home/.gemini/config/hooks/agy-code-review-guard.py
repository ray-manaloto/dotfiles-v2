#!/usr/bin/env python3
"""Antigravity PreToolUse & Stop guard enforcing /code-review (--record) -> post-review verification (--verify) -> observed-proof completion."""

from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import json
import os
import re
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
MAX_OUTPUT_TAIL = 800
MIN_PROOF_LEN = 15
MIN_EVIDENCE_LEN = 20
REVIEW_REPORT_REQUIRED_LINES = ("Reviewer:", "Open CRITICAL/HIGH/MEDIUM: 0")
REVIEW_ROUND_RE = re.compile(
    r"^#{1,6}\s+(?:Review\s+)?Round\s+(\d{1,6})\b", re.IGNORECASE
)
_REVIEW_SEV = r"(critical|high|medium|important|major|blocker|low|nit)"
_REVIEW_SEV_WORD = r"(?:critical|high|medium|important|major|blocker|low|nit)"
_REVIEW_SEV_MORE = r"(?:(?:\s*[/,&]\s*|\s+and\s+)" + _REVIEW_SEV_WORD + r")*"
_REVIEW_ID = r"\(?[A-Za-z]{0,2}\d+[.:)]?\s+"  # a reviewer's finding id such as `F3 `, `M2 `, `N1 `
# A finding is a line with a severity as `[sev]` or `(sev)` anywhere, or as a leading label: after an optional
# list marker, heading hashes, id and emphasis, `HIGH:`, `HIGH -`, `**High:**`, `**High** -`, `| high |`.
# The bare form `- High cli.py:3` / `F3 HIGH cli.py:3` (only whitespace after the word) needs a list marker or id.
REVIEW_BRACKET_RE = re.compile(
    r"[\[({<]\s*(?:\w{1,20}\s*[:,/=]\s*|(?:bug|sec|security|severity|sev)\s+)?"
    + _REVIEW_SEV
    + r"\b(?:[\s:,/=-]+\w{1,20})?\s*[\])}>]",
    re.IGNORECASE,
)
REVIEW_LABELED_BRACKET_RE = re.compile(
    r"[\[({<]\s*(?:\w{1,20}\s*[:,/=]\s*|(?:bug|sec|security|severity|sev)\s+)"
    + _REVIEW_SEV
    + r"\b(?:[\s:,/=-]+\w{1,20})?\s*[\])}>]",
    re.IGNORECASE,
)
REVIEW_STRICT_BRACKET_RE = re.compile(
    r"[\[({<]\s*" + _REVIEW_SEV + r"\s*[\])}>]", re.IGNORECASE
)
# A line that leads with a low/nit label (`- [low] ...`): loose bracket/label prose later on it is not a finding.
REVIEW_LOW_LEAD_RE = re.compile(
    r"^[\s>*_`#|\-+\d.)]*[\[(]?\s*(?:low|nit)\b(?![-\w]|\s+(?:level|risk|priority|severity|confidence|impact))",
    re.IGNORECASE,
)
# `Severity: High` / `priority=high` / `impact: high` anywhere on a line.
REVIEW_TRAIL_LABEL_RE = re.compile(
    r"\b(?:severity|sev|priority|impact|risk)\s*[:=]\s*[*_]*"
    + _REVIEW_SEV
    + r"\b(?![-\w])",
    re.IGNORECASE,
)
REVIEW_LABEL_RES = (
    re.compile(
        r"^\s*(?:>\s*)?(?:#{1,6}\s+|[-*+|]\s*|\d+[.)]\s*)?(?:"
        + _REVIEW_ID
        + r")?[*_]*"
        + _REVIEW_SEV
        + _REVIEW_SEV_MORE
        + r"(?:-(?:severity|risk|priority))?[*_]*(?:\s*[:|\uff1a]|\s+[-–—]+\s|\s*[–—])",
        re.IGNORECASE,
    ),
    re.compile(
        r"^\s*(?:>\s*)?(?:(?:[-*+]|\d+[.)])\s*(?:"
        + _REVIEW_ID
        + r")?|"
        + _REVIEW_ID
        + r")[*_]*"
        + _REVIEW_SEV
        + r"(?:-(?:severity|risk|priority))?[*_]*(?=[\s.,(:;]|$)",
        re.IGNORECASE,
    ),
)
REVIEW_FINDING_RES = (REVIEW_BRACKET_RE, *REVIEW_LABEL_RES)
# `### HIGH` (a heading that is only a severity) makes each list item under it a finding of that severity.
REVIEW_HEADING_SEV_RE = re.compile(
    r"^\s{0,3}#{1,6}\s+[^\w\s]*\s*[*_]*(?:severity\s*[:=-]?\s*)?"
    + _REVIEW_SEV
    + _REVIEW_SEV_MORE
    + r"[*_]*(?:\s*[:(\[]|[-\s]+(?:severity|priority|risk|findings?|issues?)\b|[*_\s]*$)",
    re.IGNORECASE,
)
# `- **F3** HIGH x`, `- F3 - HIGH - x`, `- (F3, high) x`, `- id=3 sev=HIGH x`: up to two short tokens (one with a
# digit, or `severity`/`id`) before the severity word, after emphasis and a list marker or heading are stripped.
REVIEW_LOOSE_LABEL_RE = re.compile(
    r"^(?:[^\s/,:=\-\u2013\u2014]{1,12}[\s/,:=\-\u2013\u2014]+){1,2}\(?(?:sev(?:erity)?\s*[:=]?\s*)?"
    + _REVIEW_SEV
    + r"\b(?!-)",
    re.IGNORECASE,
)
REVIEW_ANY_IMPORTANT_RE = re.compile(
    r"\b(critical|high|medium|important|major|blocker)\b", re.IGNORECASE
)
REVIEW_ANY_SEV_RE = re.compile(r"\b" + _REVIEW_SEV + r"\b", re.IGNORECASE)
REVIEW_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
REVIEW_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
# A heading that only names a severity (`### High`, `### High findings: 0`, `### Severity: High`) sets scope.
REVIEW_SCOPE_HEADING_RE = re.compile(
    r"#{1,6}\s+(?:severity\s*[:=-]?\s*)?"
    + _REVIEW_SEV_WORD
    + _REVIEW_SEV_MORE
    + r"(?:[-\s]+(?:severity|priority|risk))?(?:\s+(?:findings?|issues?))?"
    + r"\s*[:(-]*\s*(?:\(?(?P<n>\d{1,6}|none|nil|n/?a)\)?)?\s*:?",
    re.IGNORECASE,
)
REVIEW_NO_FINDING_RE = re.compile(
    r"^[*_\s(>]*(?:none|n/?a|nil|nothing|zero|0|clean|resolved|all\s+resolved|not\s+applicable"
    r"|there\s+(?:are|were)\s+no|no\s+(?:[\w-]+\s+){0,3}(?:findings?|issues?))\b[^\n]*$"
    r"|^[\s>*_\-\u2013\u2014\u2705\u2714\ufe0f]*$",
    re.IGNORECASE,
)
# A tally line is only `<sev>: <n>` pairs (or `<n> <sev>`), e.g. `- High: 0` or `High: 0, Medium: 1`.
REVIEW_TALLY_ITEM_RE = re.compile(
    r"\s*(?:(?:,|;|/|\||and)\s*)?(?:("
    + _REVIEW_SEV_WORD
    + r")\s*[:=]?\s*\(?(\d{1,6}|none)\)?"
    r"|(\d{1,6})\s+(" + _REVIEW_SEV_WORD + r"))",
    re.IGNORECASE,
)
REVIEW_TALLY_REST_RE = re.compile(
    r"^(?:(?:findings?|issues?|items?|open|remaining)\b.*|(?:--|[–—(]).*)?$",
    re.IGNORECASE,
)
REVIEW_DISPOSITION_RE = re.compile(
    r"(?:--|—)\s*(?:fixed\s+(?:in\s+)?`?(?P<sha>[0-9a-f]{7,40})|rejected:\s*.*[A-Za-z].*?)[\s`*_.)\]|]*$",
    re.IGNORECASE,
)
REVIEW_DEFERRED_RE = re.compile(
    r"\b(?:defer(?:s|red|ring)?|follow[- ]?ups?|won['\u2019]?t[- ]?fix|will not (?:be )?fix(?:ed)?)\b",
    re.IGNORECASE,
)
# `none deferred`, `Deferred: 0`, `Follow-up: none`, `no follow-up`: a deferral word that negates itself.
REVIEW_DEFER_NEGATED_RE = re.compile(r"\b(?:none|nothing|zero|0|no)\s*$", re.IGNORECASE)
# The text after the marker is a bare zero (`Deferred: 0`, `Follow-up: none (high risk avoided)`), not a reason.
REVIEW_DEFER_NEGATED_AFTER_RE = re.compile(
    r"^[\s:=\-]*(?:0|none|nothing|n/?a|nil|no)\b\s*(?:[.;(]|$|(?:\w+\s+)?(?:findings?|issues?|items?)\b)",
    re.IGNORECASE,
)


def _finding_key(line: str, cut: int | None = None, end: int | None = None) -> str:
    """Match key for a finding across rounds: its text before the disposition, minus severity and punctuation.

    With `end` (the end of a leading deferral marker such as `Deferred:`), the text after it is the key when
    nothing but severity words precedes the marker.
    """
    text = re.sub(r"[*_`]", "", line)
    if cut is None:
        disposition = REVIEW_DISPOSITION_RE.search(text)
        cut = disposition.start() if disposition else len(text)

    def norm(chunk: str) -> str:
        chunk = re.sub(_REVIEW_SEV_WORD + r"|[^a-z0-9]+", " ", chunk.lower())
        return " ".join(chunk.split())

    key = norm(text[:cut])
    if not key and end is not None:
        disposition = REVIEW_DISPOSITION_RE.search(text)
        key = norm(text[end : disposition.start() if disposition else len(text)])
    return key


REVIEW_THEMATIC_BREAK_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
REVIEW_LABEL_LINE_RE = re.compile(
    r"^\s*(?:>\s*)?(?:(?:[-*+]|\d+[.)])\s+)?(?:[*_`]*[A-Za-z][^\n]*:[*_`\s]*|\*\*[^*\n]+\*\*\s*)$"
)
REVIEW_CLOSED_ANYWHERE_RE = re.compile(
    r"\b(?:fixed|addressed|resolved)\b[^\n]{0,30}?\b[0-9a-f]{7,40}\b|\brejected:|\bcommit\s+`?(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)
REVIEW_OPEN_RE = re.compile(
    r"^\s*(?:>\s*)?(?:[-*+]\s+)?[*_]*Open CRITICAL/HIGH/MEDIUM[*_\s]*:[*_\s]*(\d{1,6})\b",
    re.MULTILINE,
)
REVIEW_IMPORTANT = frozenset(
    {"critical", "high", "medium", "important", "major", "blocker"}
)
ZERO_SHA_RE = re.compile(r"^0+$")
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
        fcntl.flock(fh.fileno(), mode)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_receipts(
    common_dir: Path, *, locked: bool = True
) -> dict[str, dict[str, Any]]:
    path = _receipt_path(common_dir)
    if not path.is_file():
        return {}
    try:
        if locked:
            with _receipt_lock(common_dir, shared=True):
                raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    receipts = raw.get("receipts")
    if not isinstance(receipts, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in receipts.items():
        if isinstance(k, str) and isinstance(v, dict):
            commit_sha = v.get("commit_sha")
            tree_sha = v.get("tree_sha")
            if isinstance(commit_sha, str) and isinstance(tree_sha, str):
                entry: dict[str, Any] = {
                    "commit_sha": commit_sha,
                    "tree_sha": tree_sha,
                    "recorded_at": str(v.get("recorded_at", "")),
                    "summary": str(v.get("summary", "")),
                }
                rec_ns = v.get("recorded_at_unix_ns")
                if isinstance(rec_ns, int) and not isinstance(rec_ns, bool):
                    entry["recorded_at_unix_ns"] = rec_ns
                verification = v.get("verification")
                if isinstance(verification, dict):
                    entry["verification"] = verification
                review_report = v.get("review_report")
                if isinstance(review_report, dict):
                    entry["review_report"] = review_report
                out[k] = entry
    return out


def _write_receipts(
    common_dir: Path, latest_sha: str, receipts: dict[str, dict[str, Any]]
) -> Path:
    keys = list(receipts.keys())
    if len(keys) > MAX_STORED_RECEIPTS:
        for old_key in keys[:-MAX_STORED_RECEIPTS]:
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
    ver = entry.get("verification")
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
    local = root / "mise.local.toml"
    if local.is_file():
        match = PLAN_ID_LINE_RE.search(
            local.read_text(encoding="utf-8", errors="replace")
        )
        if match:
            return match.group(1)
    return os.environ.get("PLAN_ID", "")


def _mask_fenced_lines(rel: str, lines: list[str]) -> list[str]:
    """Blank every line inside a fenced code block (``` or ~~~) and the fence lines, keeping line numbers.

    Headings, findings and Open lines in a fence are quoted examples, never part of the report, so a
    `## Round N` in a fence cannot hide findings. An unterminated fence is refused (it would hide the rest).
    """
    masked: list[str] = []
    fence_char = ""
    fence_len = 0
    fence_line = 0
    for idx, line in enumerate(lines):
        match = FENCE_RE.match(line.rstrip("\r"))
        if match:
            marker_run, rest = match.group(1), match.group(2)
            marker = marker_run[0]
            if not fence_char:
                if not (marker == "`" and "`" in rest):
                    fence_char, fence_len, fence_line = marker, len(marker_run), idx + 1
                    masked.append("")
                    continue
            elif (
                marker == fence_char
                and len(marker_run) >= fence_len
                and rest.strip(" \t") == ""
            ):
                fence_char = ""
                masked.append("")
                continue
        masked.append("" if fence_char else line)
    if fence_char:
        msg = (
            f"--review-report {rel} has an unterminated code fence opened at line {fence_line}; "
            "close it, because everything after it would be ignored"
        )
        raise RuntimeError(msg)
    return masked


_ZERO_SEV = r"(?:critical|high|medium|important|blocker|low|nit)"
REVIEW_ZERO_SUMMARY_RE = re.compile(
    r"(?:found\s+)?(?:0|none|no)\s+"
    + _ZERO_SEV
    + r"(?:\s*[/,&]\s*"
    + _ZERO_SEV
    + r")*(?:\s+(?:findings?|issues?|items?|bugs?|blockers?))?\b(?P<tail>.*)",
    re.IGNORECASE,
)
# A finding that leads with a file path: `src/a.py:42 -- HIGH: race`.
REVIEW_PATH_FIRST_RE = re.compile(
    r"^(?=[\w./~@+-]*[./])[\w./~@+-]+(?::\d+(?::\d+)?)?:?\s*[:\-\u2013\u2014|]*\s*("
    + _REVIEW_SEV
    + r")(?![-\w])",
    re.IGNORECASE,
)


def _is_zero_summary(text: str) -> bool:
    """`0 critical/high/medium findings; 2 low`: a zero summary whose tail names no nonzero important count."""
    found = REVIEW_ZERO_SUMMARY_RE.fullmatch(text.strip())
    if not found:
        return False
    tail = re.sub(
        r"\b0\s+" + _ZERO_SEV + r"(?:\s*[/,&]\s*" + _ZERO_SEV + r")*",
        "",
        found.group("tail"),
        flags=re.IGNORECASE,
    )
    return not REVIEW_ANY_IMPORTANT_RE.search(tail)


def _tally_counts(line: str) -> dict[str, int] | None:
    """Return {severity: count} when the line is only a tally (`- High: 0`, `High: 0, Medium: 1`), else None."""
    body = re.sub(r"[*_`]", "", line).strip()
    body = re.sub(r"^(?:>\s*)?(?:[-*+|]\s*|\d+[.)]\s+)", "", body)
    counts: dict[str, int] = {}
    pos = 0
    while True:
        item = REVIEW_TALLY_ITEM_RE.match(body, pos)
        if not item:
            break
        sev = (item.group(1) or item.group(4)).lower()
        num = item.group(2) or item.group(3)
        counts[sev] = counts.get(sev, 0) + (0 if num.lower() == "none" else int(num))
        pos = item.end()
    rest = body[pos:].strip(" .|")
    if (
        not counts
        or not REVIEW_TALLY_REST_RE.match(rest)
        or REVIEW_ANY_IMPORTANT_RE.search(rest)
        or REVIEW_TALLY_ITEM_RE.search(rest)
    ):
        return None
    return counts


def _line_severities(
    line: str, heading_sev: str | None, *, any_word: bool = False
) -> set[str]:
    """The severities a report line carries; a nonzero tally count carries its severity, a zero one nothing.

    `any_word` (text trailing an Open line) counts any critical/high/medium word as a finding.
    """
    line = re.sub(r"\s+", " ", line.strip())
    line = re.sub(
        r"^((?:>\s*)*(?:(?:[-*+]|\d+[.)]|#{1,6})\s+)?(?:\[[ xX]\]\s*)?)[^\w\s*_\[({<|>`#-]+\s*",
        r"\1",
        line,
    )
    scope = REVIEW_SCOPE_HEADING_RE.fullmatch(re.sub(r"[*_`]", "", line))
    if scope:
        count = scope.group("n")
        word = REVIEW_ANY_SEV_RE.search(line)
        if count and count.isdigit() and int(count) > 0 and word:
            return {word.group(1).lower()}
        return set()
    if not any_word and _is_zero_summary(
        re.sub(
            r"^(?:>\s*)?(?:#{1,6}\s+|[-*+|]\s*|\d+[.)]\s*)(?:\[[ xX]\]\s*)?",
            "",
            re.sub(r"[*_`]", "", line),
        )
    ):
        return set()  # `0 high findings, 0 medium findings`: a clean-bill tally
    low_lead = bool(REVIEW_LOW_LEAD_RE.match(line))
    bare = re.sub(r"[*_`]", "", line)
    sevs = {found.group(1).lower() for found in REVIEW_STRICT_BRACKET_RE.finditer(bare)}
    for found in (
        REVIEW_LABELED_BRACKET_RE if low_lead else REVIEW_BRACKET_RE
    ).finditer(bare):
        sevs.add(found.group(1).lower())
    if line.startswith("|"):
        for cell in line.strip("|").split("|"):
            word = re.sub(r"[*_`\s]", "", cell).lower()
            if re.fullmatch(_REVIEW_SEV_WORD, word):
                sevs.add(word)
    sevs |= {m.group(1).lower() for m in REVIEW_TRAIL_LABEL_RE.finditer(line)}
    if any_word:
        sevs |= {m.group(1).lower() for m in REVIEW_ANY_IMPORTANT_RE.finditer(line)}
    line = line[
        :500
    ]  # the label regexes are quadratic on huge whitespace runs; real findings are short
    tally = _tally_counts(line)
    if tally is not None:
        sevs |= {sev for sev, count in tally.items() if count > 0}
        return sevs
    norm = re.sub(
        r"^(\s*(?:[-*+]|\d+[.)])\s+)\[[ xX]\]\s*", r"\1", line.replace("`", "")
    )
    for pattern in REVIEW_LABEL_RES:
        found = pattern.match(norm)
        if found:
            sevs |= {
                m.group(0).lower()
                for m in re.finditer(_REVIEW_SEV_WORD, found.group(0), re.IGNORECASE)
            }
    if not sevs:
        plain = re.sub(r"[*_`]", "", line).strip()
        plain = re.sub(
            r"^(?:>\s*)?(?:#{1,6}\s+|[-*+|]\s*|\d+[.)]\s*)(?:\[[ xX]\]\s*)?", "", plain
        )
        loose = REVIEW_LOOSE_LABEL_RE.match(plain)
        labeled_tally = re.match(r"^[^:\n]{1,30}:\s*(.*)$", plain)
        tally = _tally_counts(labeled_tally.group(1)) if labeled_tally else None
        if tally is None and labeled_tally and _is_zero_summary(labeled_tally.group(1)):
            tally = {}  # `Result: 0 critical/high/medium`
        if tally is None and _is_zero_summary(plain):
            tally = {}
        if (
            tally is not None
        ):  # `Summary: 0 high, 1 medium`: only nonzero counts are findings
            sevs |= {sev for sev, count in tally.items() if count}
        elif loose and re.search(
            r"\d|\b(?:severity|sev|id)\b", plain[: loose.start(1)], re.IGNORECASE
        ):
            sevs.add(loose.group(1).lower())
        elif not sevs:
            path_first = REVIEW_PATH_FIRST_RE.match(plain)
            if path_first:
                sevs.add(path_first.group(1).lower())
    if not sevs and heading_sev:
        item = REVIEW_LIST_ITEM_RE.match(line)
        content = item.group(1) if item else line
        header_row = line.startswith("|") and any(
            re.fullmatch(
                r"(?:#|id|item|file|issue|severity|finding|finding id|description|location|line|status|disposition|fix|detail|details|resolution|notes?|[-: ]*)",
                re.sub(r"[*_`]", "", cell).strip(),
                re.IGNORECASE,
            )
            for cell in line.strip("|").split("|")
        )
        if (
            not REVIEW_HEADING_RE.match(line)
            and not header_row
            and not REVIEW_NO_FINDING_RE.match(re.sub(r"[*_`]", "", content))
        ):
            sevs.add(heading_sev)
    return sevs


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


def _check_review_findings(
    rel: str, text: str, repo_root: Path | None = None, head: str = ""
) -> None:
    """Mechanically check the structured findings of the last `Round N` section.

    Fenced code blocks are ignored. The last round is the last `## Round N` heading by position and
    runs to the end of the file. A line is a finding when it carries a severity as `[high]`, `(high)`,
    a leading label (`- HIGH:`, `- HIGH - x`, `**High:**`, `F3 HIGH x`, `### HIGH: x`), or sits as a list
    item under a heading that is only a severity (`### HIGH`). A tally line (`- High: 0`) is not a finding,
    but a nonzero critical/high/medium count in one is. A critical/high/medium/important finding is closed
    only by a trailing `-- fixed <sha>` (the sha must be a commit in `repo_root`, reachable from `head`, when given) or
    `-- rejected: <reason>`; `deferred:` does not close it. There must be exactly one
    `Open CRITICAL/HIGH/MEDIUM: <n>` line (emphasis allowed), after the last round heading, and n must
    equal the count of unclosed findings (so a receipt always needs 0). A critical/high/medium/important
    finding marked `-- deferred:` in an EARLIER round stays open until the last round repeats the same finding
    text with a `-- fixed <sha>` or `-- rejected: <reason>` disposition (matched on its text, severity ignored). Text after the count on the Open
    line is checked as a finding too.
    """
    lines = _mask_fenced_lines(rel, text.splitlines())
    last_start = -1
    last_round = ""
    for idx, line in enumerate(lines):
        round_match = REVIEW_ROUND_RE.match(line)
        if round_match:
            if last_round and int(round_match.group(1)) <= int(last_round):
                msg = (
                    f"--review-report {rel} line {idx + 1}: Round {round_match.group(1)} follows Round "
                    f"{last_round}; round numbers must strictly increase"
                )
                raise RuntimeError(msg)
            last_start = idx
            last_round = round_match.group(1)
    if last_start < 0:
        msg = (
            f"--review-report {rel} has no `## Round N` section; structure the report as one `## Round N` "
            "section per review round, each finding a line `- [critical|high|medium|important|low|nit] "
            "<text> -- fixed <sha> | rejected: <reason> | deferred: <reason>` (see docs/pr-shipping-protocol.md)"
        )
        raise RuntimeError(msg)
    body = [
        x for x in lines[last_start + 1 :] if x.strip() and not REVIEW_OPEN_RE.match(x)
    ]
    if not body:
        msg = (
            f"--review-report {rel} Round {last_round} (line {last_start + 1}) is empty; list its findings, "
            "or write `No findings.` under it"
        )
        raise RuntimeError(msg)
    undisposed: list[tuple[int, str, str]] = []
    unknown_shas: list[tuple[int, str]] = []
    opens: list[tuple[int, int]] = []
    heading_sev: str | None = None
    heading_level = 0
    closed_keys: set[str] = set()
    for idx, line in enumerate(lines):
        open_match = REVIEW_OPEN_RE.match(line)
        if open_match:
            opens.append((idx + 1, int(open_match.group(1))))
            if idx <= last_start:
                continue
            line = line[open_match.end() :]
            heading_sev = None
            trailing = True
        else:
            trailing = False
        if idx <= last_start:
            continue
        if REVIEW_HEADING_RE.match(line):
            sev_head = REVIEW_HEADING_SEV_RE.match(line)
            level = len(line.lstrip().split(" ", 1)[0])
            if sev_head:
                heading_sev, heading_level = sev_head.group(1).lower(), level
            elif heading_sev and level <= heading_level:
                heading_sev = None
        sevs = _line_severities(line, heading_sev, any_word=trailing)
        important = sorted(sevs & REVIEW_IMPORTANT)
        if not important:
            continue
        sev = important[0]
        disposition = REVIEW_DISPOSITION_RE.search(line)
        if disposition:
            closed_keys.add(_finding_key(line))
        if not disposition:
            undisposed.append((idx + 1, sev, line.strip()))
        elif (
            repo_root is not None
            and disposition.group("sha")
            and not _commit_exists(repo_root, disposition.group("sha"), head)
        ):
            unknown_shas.append((idx + 1, disposition.group("sha")))
    early_heading: str | None = None
    early_level = 0
    deferred_scope_level = 0
    fixed_earlier_keys: list[str] = []
    for idx in range(last_start):
        earlier = lines[idx]
        if REVIEW_OPEN_RE.match(earlier):
            early_heading = None
            deferred_scope_level = 0
            continue
        in_deferred_scope = False
        if REVIEW_HEADING_RE.match(earlier):
            sev_head = REVIEW_HEADING_SEV_RE.match(earlier)
            level = len(earlier.lstrip().split(" ", 1)[0])
            if sev_head:
                early_heading, early_level = sev_head.group(1).lower(), level
            elif early_heading and level <= early_level:
                early_heading = None
            if deferred_scope_level and level <= deferred_scope_level:
                deferred_scope_level = 0
            if REVIEW_DEFERRED_RE.search(earlier):
                deferred_scope_level = level
        elif REVIEW_THEMATIC_BREAK_RE.match(earlier):
            deferred_scope_level = 0
        elif REVIEW_LABEL_LINE_RE.match(earlier):
            # A plain, bullet or bold label line (`**Deferred:**`, `- Deferred:`, `Fixed:`) scopes the items under it.
            label = re.sub(r"[*_`]", "", earlier)
            marker = REVIEW_DEFERRED_RE.search(label)
            deferred_scope_level = (
                7
                if marker
                and not REVIEW_DEFER_NEGATED_RE.search(label[: marker.start()])
                and not REVIEW_DEFER_NEGATED_AFTER_RE.search(label[marker.end() :])
                else 0
            )
        elif deferred_scope_level:
            in_deferred_scope = True
        plain = re.sub(r"[*_`]", "", earlier)
        if REVIEW_DISPOSITION_RE.search(plain) or REVIEW_CLOSED_ANYWHERE_RE.search(
            plain
        ):
            fixed_earlier_keys.append(_finding_key(earlier))
        deferral = None
        marker_end = None
        for found in REVIEW_DEFERRED_RE.finditer(plain):
            if not (
                REVIEW_DEFER_NEGATED_RE.search(plain[: found.start()])
                or REVIEW_DEFER_NEGATED_AFTER_RE.search(plain[found.end() :])
            ):
                deferral, marker_end = found, found.end()
                break
        closed_here = REVIEW_CLOSED_ANYWHERE_RE.search(plain)
        if closed_here and deferral:
            # A deferral line is closed only by a fix verb plus a sha/`rejected:`, never by a bare
            # `commit <sha>` attribution, a fix cited after the deferral word, or a regression note.
            closed_here = bool(
                re.search(
                    r"\b(?:fix(?:es|ed)?|addressed|resolved)\b", plain, re.IGNORECASE
                )
                and not re.search(
                    r"\b(?:regress\w*|revert\w*|reopen\w*|still|remaining)\b",
                    plain,
                    re.IGNORECASE,
                )
                and (
                    closed_here.start() < deferral.start()
                    or re.search(r"\bfix(?:es|ed)\b", plain, re.IGNORECASE)
                )
            )
        if not (deferral or in_deferred_scope) or (
            REVIEW_DISPOSITION_RE.search(plain) or closed_here
        ):
            continue
        sevs = _line_severities(earlier, early_heading)
        if deferral and not sevs:
            # `Deferred: HIGH race in cache`: the severity word follows the marker.
            lead = re.match(
                r"(?:[^:\n]{0,30}:)?[\s:=\-\u2013\u2014(\[*_`]*(?:F?\d+[.:)]?\s+)?("
                + _REVIEW_SEV
                + r")\b(?![-\w])(?!\W*0\b)",
                plain[marker_end:],
                re.IGNORECASE,
            )
            if lead:
                sevs = {lead.group(1).lower()}
        sevs &= REVIEW_IMPORTANT
        key = _finding_key(earlier, deferral.start() if deferral else None, marker_end)
        marker_led = deferral is not None and not _finding_key(
            earlier, deferral.start()
        )
        if marker_led and any(
            f and (key == f or key.endswith(" " + f)) for f in fixed_earlier_keys
        ):
            continue  # a `Follow-up:` note about a finding already fixed/rejected above
        if sevs and (not key or key not in closed_keys):
            undisposed.append((idx + 1, sorted(sevs)[0], earlier.strip()))
    if unknown_shas:
        detail = "; ".join(f"line {n}: {sha}" for n, sha in unknown_shas)
        msg = (
            f"--review-report {rel} Round {last_round} cites `fixed <sha>` for commit(s) that do not exist "
            f"in this repository ({detail}); cite the real fixing commit"
        )
        raise RuntimeError(msg)
    if undisposed:
        detail = "; ".join(
            f"line {n} [{sev}]: {txt[:80]}" for n, sev, txt in undisposed
        )
        declared = ", ".join(str(n) for _, n in opens) or "none"
        msg = (
            f"--review-report {rel} Round {last_round} has {len(undisposed)} critical/high/medium/important "
            f"finding(s) without a trailing `-- fixed <sha>` or `-- rejected: <reason>` disposition ({detail}); "
            f"the report declares `Open CRITICAL/HIGH/MEDIUM: {declared}`. Fix each finding and re-review, or "
            "mark it `-- rejected: <reason>`; `deferred:` does not close an important finding, and the "
            "disposition must be on the same line as the finding"
        )
        raise RuntimeError(msg)
    if len(opens) != 1 or opens[0][0] <= last_start + 1 or opens[0][1] != 0:
        where = ", ".join(f"line {n} = {v}" for n, v in opens) or "none found"
        msg = (
            f"--review-report {rel} needs exactly one `Open CRITICAL/HIGH/MEDIUM: 0` line after the "
            f"`Round {last_round}` heading (line {last_start + 1}) and Round {last_round} lists 0 undisposed "
            f"findings; found: {where}. Make the line match the findings"
        )
        raise RuntimeError(msg)


def _validate_review_report(
    repo_root: Path, report: str, commit_sha: str
) -> dict[str, str]:
    """Return {path, sha256, plan_id} for a valid independent-review report, else raise.

    The report lives at .planning/<PLAN_ID>/reviews/<name>.md in the worktree (git-ignored, so
    writing it never moves the head), names the full reviewed head sha, the reviewer, and states
    that no CRITICAL/HIGH/MEDIUM findings remain open.
    """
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
    if not path.is_file():
        msg = f"--review-report {rel} does not exist"
        raise RuntimeError(msg)
    text = path.read_text(encoding="utf-8", errors="replace")
    missing = [need for need in (commit_sha, "Reviewer:") if need not in text]
    if not any(int(found.group(1)) == 0 for found in REVIEW_OPEN_RE.finditer(text)):
        missing.append(REVIEW_REPORT_REQUIRED_LINES[1])
    if missing:
        msg = (
            f"--review-report {rel} lacks {', '.join(missing)}; it must name the full reviewed head "
            f"sha and contain the lines {' / '.join(REVIEW_REPORT_REQUIRED_LINES)}"
        )
        raise RuntimeError(msg)
    _check_review_findings(str(rel), text, root, commit_sha)
    return {"path": str(rel), "sha256": _sha256_file(path), "plan_id": parts[1]}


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
        # Stage 1 always clears any stale Stage 2 verification so verification must run AFTER review.
        receipts[commit_sha] = {
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
            "recorded_at": rec_ts,
            "recorded_at_unix_ns": rec_ns,
            "summary": summary.strip(),
        }
        if report_info is not None:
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

    if not _has_valid_review_receipt(common_dir, commit_sha, tree_sha):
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

    initial_receipts = _load_receipts(common_dir)
    initial_recorded_at = str(
        (initial_receipts.get(commit_sha) or {}).get("recorded_at", "")
    )

    cmd_results: list[dict[str, Any]] = []
    for cmd in clean_runs:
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
        receipts = _load_receipts(common_dir, locked=False)
        cur_entry = receipts.get(commit_sha)
        if (
            not cur_entry
            or cur_entry.get("tree_sha") != tree_sha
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
        entry["verification"] = {
            "verified_at": ver_ts,
            "verified_at_unix_ns": ver_ns,
            "proof": clean_proof,
            "commands": cmd_results,
            "evidence": clean_evidence,
        }
        receipts[commit_sha] = entry
        path = _write_receipts(common_dir, commit_sha, receipts)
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


def _push_ref_problems(repo_root: Path, common_dir: Path, local_sha: str) -> list[str]:
    """Why a wt/* head may not be pushed: receipts, review report and Stage 2 for that sha."""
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
    ran_ok = isinstance(ver, dict) and any(
        isinstance(item, dict) and item.get("exit_code") == 0
        for item in (ver.get("commands") or [])
    )
    if (
        not _has_valid_verification_receipt(common_dir, local_sha, tree_sha)
        or not ran_ok
    ):
        problems.append(
            f"no passing Stage 2 --verify receipt with a --run command for {short} "
            "(evidence alone is not enough to push; a failed --verify records nothing)"
        )
    return problems


def _check_push(repo: Path, stdin_text: str) -> tuple[int, list[str]]:
    """hk pre-push gate: every pushed refs/heads/wt/* head needs pr:ship and its review receipts.

    Reads git's pre-push lines `<local_ref> <local_sha> <remote_ref> <remote_sha>`. Deletes and
    non-wt refs pass. A docs-only branch (every changed path a doc) passes. The owner's own push
    passes with DOTFILES_OWNER_PUSH=1 (agents are blocked from setting it by the dcg
    custom.ship_protocol pack).
    """
    resolved = _resolve_repo_dirs(repo)
    if resolved is None:
        return 0, []
    repo_root, common_dir = resolved
    owner = os.environ.get(OWNER_PUSH_ENV) == "1"
    via_ship = os.environ.get(SHIP_PUSH_ENV) == "1"
    rc = 0
    lines: list[str] = []
    for raw in stdin_text.splitlines():
        fields = raw.split()
        if len(fields) != 4:
            continue
        _local_ref, local_sha, remote_ref, _remote_sha = fields
        if not remote_ref.startswith("refs/heads/wt/") or ZERO_SHA_RE.match(local_sha):
            continue
        name = remote_ref[len("refs/heads/") :]
        if owner:
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} owner push ({OWNER_PUSH_ENV}=1)"
            )
            continue
        paths = _pushed_paths(repo_root, local_sha)
        if paths is not None and all(_is_doc_path(p) for p in paths):
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} docs-only, no review needed"
            )
            continue
        problems = (
            []
            if via_ship
            else [
                "wt/* branches are pushed only by `mise run pr:ship` (docs/pr-shipping-protocol.md)"
            ]
        )
        problems += _push_ref_problems(repo_root, common_dir, local_sha)
        if problems:
            rc = 1
            lines.extend(
                f"review-receipts: REFUSED {name}@{local_sha[:7]}: {p}"
                for p in problems
            )
        else:
            lines.append(
                f"review-receipts: {name}@{local_sha[:7]} reviewed and verified"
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
            return "shipkit pr ship", cwd, ["HEAD"], None, False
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
                        return f"mise run {tok}", repo_dir, ["HEAD"], None, False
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
            if changed is not None:
                if not changed:
                    continue
                if all(_is_doc_path(path) for path in changed):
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
        if changed and not all(_is_doc_path(p) for p in changed):
            if not _has_valid_review_receipt(common_dir, sha, tree_sha):
                reasons.append(
                    f"Unpushed commit {sha[:7]} in {r_root} has non-doc changes without Stage 1 --record."
                )
            elif not _has_valid_verification_receipt(common_dir, sha, tree_sha):
                reasons.append(
                    f"Unpushed commit {sha[:7]} in {r_root} lacks Stage 2 post-review `--verify --run ... --proof ...` receipt."
                )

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
    if cmd.startswith("/") or "/Users/" in cmd:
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
    if stop_cmd.startswith("/") or "/Users/" in stop_cmd:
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
        help="Stage 1: independent review report at .planning/<PLAN_ID>/reviews/<file> naming the head sha",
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

    if args.record and args.verify:
        sys.stderr.write(
            json.dumps({"ok": False, "error": "Pass --record first, then --verify."})
            + "\n"
        )
        return 1

    if args.check_push:
        stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
        rc, lines = _check_push(Path(args.repo), stdin_text)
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
            )
        except RuntimeError as exc:
            sys.stderr.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            return 1
        sys.stdout.write(json.dumps({"ok": True, **res}) + "\n")
        return 0

    raw = sys.stdin.read()
    sys.stdout.write(json.dumps(_process_stdin_text(raw, event=args.event)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
