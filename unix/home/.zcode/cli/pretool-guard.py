#!/usr/bin/env python3
"""ZCode PreToolUse guard enforcing fixed repo bans and dcg (fail-closed, stdlib-only)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

# Narrow recovery allowlist when dcg is missing or broken (matches Claude/Codex/AGY).
_RECOVERY_RE = re.compile(
    r"^\s*(?:mise\s+(?:install|doctor)(?:\s+[A-Za-z0-9._@:=/+-]+)*"
    r"|mise\s+self-update\s+[0-9]+(?:\.[0-9]+)+\s+--yes)\s*$"
)

# Command-boundary prefix: start of string, shell separator, or wrapper/subshell invocation.
_CMD_PREFIX = (
    r"(?:^|[;&|(\n`]"
    r"|\b(?:env|sudo|command|exec|xargs|nice|timeout|time|nohup)\b[^;&|\n]*"
    r"|\b(?:sh|bash|zsh|dash|ksh|eval)\b[^;&|\n]*)"
)

# Fixed repo bans enforced in addition to dcg:
# 1. Push only through pr:ship (never raw git push / send-pack / http-push).
# 2. No repository deletion, visibility/settings edits, secrets, admin merges, branch-deleting closes, or workflow dispatches.
# 3. No secret dumps via fnox/doppler (belt-and-suspenders alongside dcg).
_SHELL_BAN_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "git-push",
        re.compile(
            _CMD_PREFIX
            + r"\s*(?:\\?git|['\"]?git['\"]?)\b(?:[^|;&\n]*?\s)?"
            + r"(?:\\?push|['\"]push['\"]|p['\"]{2}ush|pu['\"]{2}sh|pus['\"]{2}h"
            + r"|send-pack|http-push|subtree\s+push)(?=$|[\s;&|)])"
            + r"|(?:^|[;&|(\s])git-(?:send-pack|http-push)(?=$|[\s;&|)])",
            re.IGNORECASE,
        ),
        "Direct git push is forbidden; ship branches only through `~/.local/bin/dotfiles-sanctioned pr:ship`.",
    ),
    (
        "gh-repo-delete-or-edit",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?gh\b(?:\s+-[^\s;&|]+(?:\s+[^\s;&|-][^\s;&|]*)?)*\s+repo\s+(?:delete|edit)\b",
            re.IGNORECASE,
        ),
        "Repository deletion and repo settings edits (`gh repo delete`/`edit`) are forbidden.",
    ),
    (
        "gh-secret",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?gh\b(?:\s+-[^\s;&|]+(?:\s+[^\s;&|-][^\s;&|]*)?)*\s+secret\b",
            re.IGNORECASE,
        ),
        "GitHub secret operations (`gh secret`) are forbidden for agents.",
    ),
    (
        "gh-release-write",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?gh\b(?:\s+-[^\s;&|]+(?:\s+[^\s;&|-][^\s;&|]*)?)*\s+release\s+(?:create|upload|edit|delete)\b",
            re.IGNORECASE,
        ),
        "Mutating GitHub releases (`gh release create/upload/edit/delete`) is forbidden for agents.",
    ),
    (
        "gh-pr-admin-merge",
        re.compile(
            _CMD_PREFIX + r"\s*\\?gh\b[^|;&\n]*\bpr\s+merge\b[^|;&\n]*--admin\b",
            re.IGNORECASE,
        ),
        "Admin PR merges (`gh pr merge --admin`) are forbidden.",
    ),
    (
        "gh-pr-close-delete-branch",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?gh\b[^|;&\n]*\bpr\s+close\b[^|;&\n]*(?:--delete-branch\b|\s-[A-Za-z]*d\b)",
            re.IGNORECASE,
        ),
        "Deleting remote branches via `gh pr close -d/--delete-branch` is forbidden.",
    ),
    (
        "gh-workflow-run",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?gh\b(?:\s+-[^\s;&|]+(?:\s+[^\s;&|-][^\s;&|]*)?)*\s+workflow\s+run\b",
            re.IGNORECASE,
        ),
        "Dispatching GitHub Actions workflows (`gh workflow run`) is forbidden for agents.",
    ),
    (
        "gh-host-override",
        re.compile(
            r"(?:^|[;&|(\s])(?:export\s+|env\s+(?:[^\s;&|]+\s+)*)?GH_HOST="
            r"|" + _CMD_PREFIX + r"\s*\\?gh\b[^|;&\n]*\bapi\b[^|;&\n]*--hostname\b",
            re.IGNORECASE,
        ),
        "Overriding `GH_HOST` or `gh api --hostname` is forbidden.",
    ),
    (
        "fnox-secret-dump",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?fnox\b(?:\s+-{1,2}[A-Za-z][\w-]*(?:[= ][^\s;&|-][^\s;&|]*)?)*"
            + r"\s+(?:get|export|exec|edit|tui|mcp|push)\b"
            + r"|"
            + _CMD_PREFIX
            + r"\s*\\?fnox\b(?:\s+-{1,2}[A-Za-z][\w-]*(?:[= ][^\s;&|-][^\s;&|]*)?)*"
            + r"\s+list\b[^|;&\n]*\s(?:--values|-[A-Za-z]*v)\b",
            re.IGNORECASE,
        ),
        "Printing or exporting secret values via `fnox` is forbidden; use `fnox proxy run` or `fnox check`.",
    ),
    (
        "doppler-secret-dump",
        re.compile(
            _CMD_PREFIX
            + r"\s*\\?doppler\b(?:\s+-{1,2}[A-Za-z][\w-]*(?:[= ][^\s;&|-][^\s;&|]*)?)*"
            + r"\s+(?:run\b|secrets(?:\s*$|\s*[;&|)]|\s+(?:get|download|substitute)\b|\s+-(?!-only-names\b)))",
            re.IGNORECASE,
        ),
        "Reading or injecting secrets via `doppler` is forbidden; manage Doppler through `secret:*` tasks.",
    ),
)

_SSH_PRIV_RE = re.compile(r"^id_(?:rsa|dsa|ecdsa|ed25519)(?:$|[^.])|^.+_key$")
_FILE_READ_TOOLS = frozenset({"Read", "Grep"})
_FILE_WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "ApplyPatch"})


def _allow() -> int:
    sys.stdout.write("{}\n")
    return 0


def _deny(reason: str) -> int:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def _candidate_paths(raw_path: str, cwd: str, home: Path) -> list[Path]:
    expanded = os.path.expanduser(raw_path)
    p = Path(expanded)
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    lexical = Path(os.path.normpath(str(p)))
    paths = [lexical]
    with contextlib.suppress(OSError):
        resolved = lexical.resolve()
        if resolved != lexical:
            paths.append(resolved)
    # Also normalize home itself in case HOME contains a symlink.
    _ = home
    return paths


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def check_file_path(
    tool_name: str, raw_path: str, cwd: str, home: Path | None = None
) -> str | None:
    """Return a deny reason if `raw_path` targets a secret or protected repo file, else None."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    home_dir = home or Path(os.environ.get("HOME") or Path.home())
    home_variants = {Path(os.path.normpath(str(home_dir)))}
    with contextlib.suppress(OSError):
        home_variants.add(home_dir.resolve())

    is_write = tool_name in _FILE_WRITE_TOOLS
    for cand in _candidate_paths(raw_path, cwd, home_dir):
        name = cand.name
        # Block .env and .env.* (allow .env.example).
        if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
            return (
                f"Blocked by zcode pretool-guard: reading or modifying `{name}` is forbidden "
                "(secrets stay in fnox; inspect `.env.example` instead)."
            )
        for h in home_variants:
            fnox_dir = h / ".config" / "fnox"
            if cand == fnox_dir / "age.txt" or (
                _is_under(cand, fnox_dir)
                and (name.endswith(".age") or name.startswith("age-key"))
            ):
                return "Blocked by zcode pretool-guard: direct access to fnox age keys is forbidden."
            if cand == h / ".config" / "agentsview" / "server-token":
                return "Blocked by zcode pretool-guard: direct access to `~/.config/agentsview/server-token` is forbidden."
            ssh_dir = h / ".ssh"
            if (
                _is_under(cand, ssh_dir)
                and not name.endswith(".pub")
                and _SSH_PRIV_RE.match(name)
            ):
                return "Blocked by zcode pretool-guard: direct access to private SSH keys is forbidden."
            if is_write:
                if cand == h / ".local" / "bin" / "dotfiles-sanctioned":
                    return "Blocked by zcode pretool-guard: modifying `~/.local/bin/dotfiles-sanctioned` is forbidden."
                if _is_under(cand, h / ".local" / "share" / "dotfiles-v2" / "trusted"):
                    return "Blocked by zcode pretool-guard: modifying `~/.local/share/dotfiles-v2/trusted/` is forbidden."
    return None


def check_shell_bans(command: str) -> str | None:
    """Return a deny reason if `command` violates any fixed repo ban, else None."""
    for rule_id, pattern, reason in _SHELL_BAN_RULES:
        if pattern.search(command):
            return f"Blocked by zcode pretool-guard ({rule_id}): {reason}"
    return None


def _resolve_dcg_bin() -> str | None:
    mise_data = os.environ.get("MISE_DATA_DIR") or os.path.expanduser(
        "~/.local/share/mise"
    )
    candidates = [
        os.environ.get("DCG_BIN", ""),
        os.path.join(mise_data, "shims", "dcg"),
        "/opt/mise/shims/dcg",
        shutil.which("dcg") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _recovery_or_deny(command: str, reason: str) -> str | None:
    if _RECOVERY_RE.fullmatch(command):
        return None
    return reason


def check_dcg(command: str) -> str | None:
    """Run dcg fail-closed on `command`; return a deny reason or None to allow."""
    dcg = _resolve_dcg_bin()
    if dcg is None:
        return _recovery_or_deny(
            command,
            "Blocked by zcode pretool-guard: dcg not found; run `mise install` to restore the guard.",
        )

    sub_env = dict(os.environ)
    sub_env.setdefault("DCG_NO_SELF_HEAL", "1")
    sub_env.setdefault("DCG_NO_UPDATE_CHECK", "1")
    sub_env["DCG_ROBOT"] = "1"
    sub_env["DCG_FAIL_CLOSED"] = "1"

    req = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "dcg_explicit_verdict": True,
        }
    )
    try:
        proc = subprocess.run(
            [dcg, "--agent", "zcode"],
            input=req,
            text=True,
            capture_output=True,
            env=sub_env,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _recovery_or_deny(
            command,
            f"Blocked by zcode pretool-guard: dcg invocation failed ({exc}).",
        )

    parsed: dict[str, Any] = {}
    out_text = proc.stdout.strip()
    if out_text:
        for line in reversed(out_text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                loaded = json.loads(line)
                if isinstance(loaded, dict):
                    parsed = loaded
                    break
            except json.JSONDecodeError:
                continue

    hook = parsed.get("hookSpecificOutput")
    hook_dict = hook if isinstance(hook, dict) else {}
    perm = hook_dict.get("permissionDecision")
    if (
        perm in ("deny", "ask")
        or parsed.get("decision") == "deny"
        or proc.returncode == 2
    ):
        reason = (
            hook_dict.get("permissionDecisionReason")
            or parsed.get("reason")
            or proc.stderr.strip()
            or "Blocked by dcg"
        )
        return str(reason)

    if proc.returncode != 0:
        detail = proc.stderr.strip()[:200] or f"exit {proc.returncode}"
        return _recovery_or_deny(
            command,
            f"Blocked by zcode pretool-guard: dcg failed ({detail}); run `mise install` to restore the guard.",
        )

    if parsed.get("dcg_verdict") == "allow":
        return None

    return _recovery_or_deny(
        command,
        "Blocked by zcode pretool-guard: dcg returned no explicit allow verdict.",
    )


def evaluate(payload: dict[str, Any]) -> str | None:
    """Evaluate one ZCode PreToolUse hook payload; return deny reason or None."""
    tool_name = str(payload.get("tool_name") or payload.get("toolName") or "")
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = payload.get("toolInput")
    if not isinstance(tool_input, dict):
        tool_input = {}
    cwd = str(payload.get("cwd") or "")

    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return "Blocked by zcode pretool-guard: Bash call missing non-empty command string."
        ban = check_shell_bans(command)
        if ban:
            return ban
        return check_dcg(command)

    if tool_name in _FILE_READ_TOOLS or tool_name in _FILE_WRITE_TOOLS:
        for key in ("file_path", "filePath", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                reason = check_file_path(tool_name, val, cwd)
                if reason:
                    return reason
    return None


def main() -> int:
    raw = sys.stdin.read()
    if not raw.strip():
        return _deny("Blocked by zcode pretool-guard: empty hook payload.")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _deny(f"Blocked by zcode pretool-guard: invalid hook JSON ({exc}).")
    if not isinstance(payload, dict):
        return _deny(
            "Blocked by zcode pretool-guard: hook payload must be a JSON object."
        )

    reason = evaluate(payload)
    if reason:
        return _deny(reason)
    return _allow()


if __name__ == "__main__":
    raise SystemExit(main())
