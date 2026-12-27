#!/usr/bin/env python3
"""Shared fail-closed PreToolUse guard for ZCode and OpenCode (stdlib-only, Python 3.9+).

Enforces fixed repository bans (direct git push, destructive/admin gh operations,
fnox/doppler secret reads and mutations, secret-file and live-guard access) and
delegates shell commands fail-closed to `dcg`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

# Narrow single-line recovery allowlist when dcg is missing or broken (matches Claude/Codex/AGY).
# Horizontal whitespace only ([ \t]) and \Z so multiline commands can never match.
_RECOVERY_RE = re.compile(
    r"^[ \t]*(?:mise[ \t]+(?:install|doctor)(?:[ \t]+[A-Za-z0-9._@:=/+-]+)*"
    r"|mise[ \t]+self-update[ \t]+[0-9]+(?:\.[0-9]+)+[ \t]+--yes)[ \t]*\Z"
)

_SEPARATORS = frozenset({";", "&", "|", "&&", "||", "|&", ";;", "(", ")", "\n"})
_SHELL_KEYWORDS = frozenset(
    {"{", "}", "!", "if", "then", "elif", "else", "fi", "do", "done", "time", "coproc"}
)
_SHELL_RUNNERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_SSH_PRIV_RE = re.compile(
    r"^(?:id_(?:rsa|dsa|ecdsa|ed25519).*|.+_key|.+\.(?:pem|key))$",
    re.IGNORECASE,
)
_MAX_DEPTH = 6
_MAX_COMMAND_LEN = 65536

_SHELL_TOOLS = frozenset({"Bash", "bash", "shell"})
_FILE_READ_TOOLS = frozenset({"Read", "read", "file-diff", "file_diff"})
_SEARCH_TOOLS = frozenset({"Grep", "grep", "Glob", "glob", "list", "ls"})
_FILE_WRITE_TOOLS = frozenset(
    {
        "Edit",
        "Write",
        "MultiEdit",
        "ApplyPatch",
        "NotebookEdit",
        "edit",
        "write",
        "multiedit",
        "patch",
        "apply_patch",
        "notebook_edit",
        "notebookedit",
    }
)

_GIT_OPTS_WITH_ARG = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
        "--exec-path",
    }
)
_FNOX_OPTS_WITH_ARG = frozenset(
    {
        "-c",
        "--config",
        "-P",
        "--profile",
        "-a",
        "--age-key-file",
        "--if-missing",
        "--write-profile",
    }
)
_DOPPLER_OPTS_WITH_ARG = frozenset(
    {
        "-p",
        "--project",
        "-c",
        "--config",
        "--token",
        "--api-host",
        "--dashboard-host",
        "--configuration",
    }
)
_GH_MUTATING_ENDPOINTS = (
    "git/refs",
    "/contents/",
    "actions/secrets",
    "actions/workflows",
    "dispatches",
    "rulesets",
)
_GH_PULL_MERGE_RE = re.compile(r"(?:^|/)pulls/[^/]+/merge(?:/|$|\?)", re.IGNORECASE)
_GH_BRANCH_PROT_RE = re.compile(
    r"(?:^|/)branches/[^/]+/protection(?:/|$|\?)", re.IGNORECASE
)
_GH_REPO_ROOT_RE = re.compile(r"^/?repos/[^/\s]+/[^/\s]+/?(?:\?.*)?$", re.IGNORECASE)

_PATCH_HEADER_RE = re.compile(
    r"^(?:\*\*\*\s+(?:Add File|Update File|Delete File|Move to):\s*(.+?)"
    r"|(?:\+\+\+|---)\s+(.+?))\s*$"
)
_SECRET_GLOB_RE = re.compile(
    r"(?:^|[/\\*{}(),])(?:\.env(?:\.[^/\\*{}(),\s]+|\*)?|age\.txt|age-key[^/\\]*|[^/\\]*\.age"
    r"|server-token|id_(?:rsa|dsa|ecdsa|ed25519)[^/\\]*)(?:$|[/\\*{}(),])"
    r"|(?:^|[/\\])(?:\.config[/\\](?:fnox|agentsview)|\.ssh)(?:$|[/\\*])",
    re.IGNORECASE,
)
_GLOB_META_RE = re.compile(r"[*?\[\]{}]")
_OPERATORS = (
    "<<<",
    "<<-",
    "&>>",
    ";;&",
    "<<",
    "<&",
    ">&",
    "<>",
    ">>",
    ">|",
    "&>",
    "&&",
    "||",
    "|&",
    ";;",
    ";&",
    ";",
    "&",
    "|",
    "(",
    ")",
    "<",
    ">",
)
_MISE_OPTS_WITH_ARG = frozenset(
    {"-C", "--cd", "-E", "--env", "-P", "--profile", "-j", "--jobs"}
)


class _LexError(Exception):
    pass


class _Word:
    __slots__ = ("assign_name_quoted", "dynamic", "quoted", "subs", "text")

    def __init__(self, text: str = "", quoted: bool = False) -> None:
        self.text = text
        self.quoted = quoted
        self.assign_name_quoted = False
        self.dynamic = False
        self.subs: list[str] = []


_ANSI_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


def _balanced(s: str, i: int, open_ch: str, close_ch: str) -> int:
    depth = 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise _LexError("unterminated single quote in substitution")
            i = end + 1
            continue
        if c == '"':
            j = i + 1
            while j < len(s) and s[j] != '"':
                if s[j] == "\\":
                    j += 2
                    continue
                if s[j : j + 2] == "$(":
                    j = _balanced(s, j + 2, "(", ")")
                    continue
                j += 1
            if j >= len(s):
                raise _LexError("unterminated double quote in substitution")
            i = j + 1
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise _LexError("unbalanced substitution")


def _ansi_c(s: str, i: int) -> tuple[str, int]:
    out: list[str] = []
    while i < len(s):
        c = s[i]
        if c == "'":
            return "".join(out), i + 1
        if c != "\\" or i + 1 >= len(s):
            out.append(c)
            i += 1
            continue
        n = s[i + 1]
        if n in _ANSI_ESCAPES:
            out.append(_ANSI_ESCAPES[n])
            i += 2
        elif n in "01234567":
            m = re.match(r"[0-7]{1,3}", s[i + 1 :])
            digits = m.group(0) if m else "0"
            out.append(chr(int(digits, 8) & 0xFF))
            i += 1 + len(digits)
        elif n in "xuU":
            width = {"x": 2, "u": 4, "U": 8}[n]
            m = re.match(r"[0-9A-Fa-f]{1," + str(width) + "}", s[i + 2 :])
            if m:
                out.append(chr(int(m.group(0), 16)))
                i += 2 + len(m.group(0))
            else:
                out.append("\\" + n)
                i += 2
        elif n == "c" and i + 2 < len(s):
            out.append(chr(ord(s[i + 2]) & 0x1F))
            i += 3
        else:
            out.append("\\" + n)
            i += 2
    raise _LexError("unterminated ANSI-C quote")


def _lex(command: str) -> list[object]:
    """Tokenize a POSIX/bash command into `_Word` and operator `str` items."""
    s = command
    out: list[object] = []
    w: _Word | None = None
    i = 0
    heredocs: list[tuple[str, bool, bool, _Word]] = []

    def start() -> _Word:
        nonlocal w
        if w is None:
            w = _Word()
        return w

    def mark_quoted(cur: _Word) -> None:
        cur.quoted = True
        if "=" not in cur.text:
            cur.assign_name_quoted = True

    def flush() -> None:
        nonlocal w
        if w is not None:
            if out and out[-1] in ("<<", "<<-"):
                op = out[-1]
                text = w.text
                strip = op == "<<-"
                delim = text
                placeholder = _Word(text="", quoted=True)
                heredocs.append((delim, w.quoted, strip, placeholder))
                out.append(w)
                out.append("<<")
                out.append(placeholder)
                w = None
                return
            out.append(w)
            w = None

    def read_heredocs(pos: int) -> int:
        for delim, quoted, strip, placeholder in heredocs:
            body_lines: list[str] = []
            while pos < len(s):
                end = s.find("\n", pos)
                line = s[pos:] if end < 0 else s[pos:end]
                pos = len(s) if end < 0 else end + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                body_lines.append(line)
            body_text = "\n".join(body_lines)
            placeholder.text = body_text
            if not quoted:
                k = 0
                while k < len(body_text):
                    if body_text[k : k + 2] == "$(":
                        e = _balanced(body_text, k + 2, "(", ")")
                        placeholder.subs.append(body_text[k + 2 : e - 1])
                        k = e
                        continue
                    if body_text[k] == "`":
                        e = body_text.find("`", k + 1)
                        if e < 0:
                            raise _LexError("unterminated backtick in heredoc")
                        placeholder.subs.append(body_text[k + 1 : e])
                        k = e + 1
                        continue
                    k += 1
        heredocs.clear()
        return pos

    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s) and s[i + 1] == "\n":
            i += 2
            continue
        if c in " \t\r":
            flush()
            i += 1
            continue
        if c == "\n":
            flush()
            i = read_heredocs(i + 1) if heredocs else i + 1
            out.append("\n")
            continue
        if c == "#" and w is None:
            end = s.find("\n", i)
            i = len(s) if end < 0 else end
            continue
        if c in ";&|()<>":
            if c in "<>" and w is not None and w.text.isdigit() and not w.quoted:
                w = None
            if c in "<>" and i + 1 < len(s) and s[i + 1] == "(":
                end = _balanced(s, i + 2, "(", ")")
                cur = start()
                cur.subs.append(s[i + 2 : end - 1])
                cur.dynamic = True
                cur.text += "/dev/fd/X"
                i = end
                continue
            flush()
            matched_op = c
            for op in _OPERATORS:
                if s.startswith(op, i):
                    matched_op = op
                    break
            out.append(matched_op)
            i += len(matched_op)
            continue
        cur = start()
        if c == "\\":
            if i + 1 < len(s):
                mark_quoted(cur)
                cur.text += s[i + 1]
            i += 2
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == "'":
            text, i = _ansi_c(s, i + 2)
            mark_quoted(cur)
            cur.text += text
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == '"':
            i += 1
            continue
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise _LexError("unterminated single quote")
            mark_quoted(cur)
            cur.text += s[i + 1 : end]
            i = end + 1
            continue
        if c == '"':
            mark_quoted(cur)
            i += 1
            while True:
                if i >= len(s):
                    raise _LexError("unterminated double quote")
                d = s[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < len(s):
                    nxt = s[i + 1]
                    if nxt == "\n":
                        i += 2
                        continue
                    cur.text += nxt if nxt in '$`"\\' else "\\" + nxt
                    i += 2
                    continue
                if d == "$" and i + 1 < len(s) and s[i + 1] == "(":
                    end = _balanced(s, i + 2, "(", ")")
                    cur.subs.append(s[i + 2 : end - 1])
                    cur.dynamic = True
                    cur.text += s[i:end]
                    i = end
                    continue
                if d == "`":
                    end = s.find("`", i + 1)
                    if end < 0:
                        raise _LexError("unterminated backtick")
                    cur.subs.append(s[i + 1 : end])
                    cur.dynamic = True
                    cur.text += s[i : end + 1]
                    i = end + 1
                    continue
                if d == "$":
                    cur.dynamic = True
                cur.text += d
                i += 1
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == "(":
            end = _balanced(s, i + 2, "(", ")")
            cur.subs.append(s[i + 2 : end - 1])
            cur.dynamic = True
            cur.text += s[i:end]
            i = end
            continue
        if c == "`":
            end = s.find("`", i + 1)
            if end < 0:
                raise _LexError("unterminated backtick")
            cur.subs.append(s[i + 1 : end])
            cur.dynamic = True
            cur.text += s[i : end + 1]
            i = end + 1
            continue
        if c in "$*?[":
            cur.dynamic = True
        cur.text += c
        i += 1
    flush()
    return out


def _simple_commands(
    items: list[object],
) -> list[tuple[list[_Word], list[_Word], str]]:
    out: list[tuple[list[_Word], list[_Word], str]] = []
    argv: list[_Word] = []
    targets: list[_Word] = []
    sep = ""
    pending_redirect = False
    for item in items:
        if isinstance(item, str):
            if item in _SEPARATORS or set(item) <= set(";&|()\n"):
                if argv or targets:
                    out.append((argv, targets, sep))
                argv, targets = [], []
                sep = item
                pending_redirect = False
            else:
                pending_redirect = True
            continue
        assert isinstance(item, _Word)
        if pending_redirect:
            targets.append(item)
            pending_redirect = False
        else:
            argv.append(item)
    if argv or targets:
        out.append((argv, targets, sep))
    return out


def _ban(rule_id: str, reason: str, harness: str) -> str:
    return f"Blocked by {harness} pretool-guard ({rule_id}): {reason}"


def _cmd_name(word: _Word) -> str:
    txt = word.text.lstrip("=") if word.text.startswith("=") else word.text
    return os.path.basename(txt).lower()


def _check_git(args: list[_Word], harness: str) -> str | None:
    i = 0
    while i < len(args):
        w = args[i]
        t = w.text
        if t == "--":
            i += 1
            break
        if t in _GIT_OPTS_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return None
    sub = args[i].text.lower()
    if sub in ("push", "send-pack", "http-push"):
        return _ban(
            "git-push",
            "Direct git push is forbidden; ship branches only through `~/.local/bin/dotfiles-sanctioned pr:ship`.",
            harness,
        )
    if sub == "subtree":
        for nxt in args[i + 1 :]:
            if nxt.text.startswith("-"):
                continue
            if nxt.text.lower() == "push":
                return _ban(
                    "git-push",
                    "Direct git push is forbidden; ship branches only through `~/.local/bin/dotfiles-sanctioned pr:ship`.",
                    harness,
                )
            break
    return None


def _check_gh_api(rest: list[_Word], harness: str) -> str | None:
    method: str | None = None
    has_write_payload = False
    endpoint = ""
    i = 0
    while i < len(rest):
        t = rest[i].text
        if t == "--":
            if i + 1 < len(rest) and not endpoint:
                endpoint = rest[i + 1].text
            break
        if t in ("--hostname", "-H", "--header") or t.startswith(
            ("--hostname=", "--header=")
        ):
            return _ban(
                "gh-host-override",
                "Overriding `GH_HOST`, `gh api --hostname`, or custom `gh api` headers is forbidden.",
                harness,
            )
        if t.startswith("-") and not t.startswith("--") and "H" in t[1:]:
            return _ban(
                "gh-host-override",
                "Custom `gh api -H` headers are forbidden.",
                harness,
            )
        if t in ("-X", "--method"):
            if i + 1 < len(rest):
                method = rest[i + 1].text.upper()
                i += 2
                continue
        elif t.startswith("--method="):
            method = t.split("=", 1)[1].upper()
        elif t.startswith("-") and not t.startswith("--") and "X" in t[1:]:
            after = t[1:].split("X", 1)[1]
            if after:
                method = after.upper()
            elif i + 1 < len(rest):
                method = rest[i + 1].text.upper()
                i += 2
                continue
        elif t in ("-f", "-F", "--field", "--raw-field", "--input") or t.startswith(
            ("--field=", "--raw-field=", "--input=")
        ):
            has_write_payload = True
            if t in ("-f", "-F", "--field", "--raw-field", "--input"):
                i += 2
                continue
        elif (
            t.startswith("-")
            and not t.startswith("--")
            and any(ch in t[1:] for ch in ("f", "F"))
        ):
            has_write_payload = True
        elif t in ("-q", "--jq", "-t", "--template", "--cache", "--preview"):
            i += 2
            continue
        elif not t.startswith("-") and not endpoint:
            endpoint = t
        i += 1

    is_mutating = (method is not None and method not in ("GET", "HEAD")) or (
        method is None and has_write_payload
    )
    if not is_mutating:
        return None
    ep_low = endpoint.lower()
    if (
        any(tok in ep_low for tok in _GH_MUTATING_ENDPOINTS)
        or _GH_PULL_MERGE_RE.search(ep_low)
        or _GH_BRANCH_PROT_RE.search(ep_low)
        or (method == "DELETE" and _GH_REPO_ROOT_RE.match(ep_low))
    ):
        return _ban(
            "gh-api-write",
            f"Mutating `gh api` against sensitive endpoint `{endpoint or '<unknown>'}` is forbidden.",
            harness,
        )
    return None


def _check_gh(args: list[_Word], harness: str) -> str | None:
    positional: list[tuple[int, _Word]] = []
    i = 0
    while i < len(args):
        t = args[i].text
        if t in ("--hostname",) or t.startswith("--hostname="):
            return _ban(
                "gh-host-override",
                "Overriding `GH_HOST` or `gh --hostname` is forbidden.",
                harness,
            )
        if t in ("-R", "--repo"):
            i += 2
            continue
        if t == "--":
            break
        if not t.startswith("-"):
            positional.append((i, args[i]))
            if len(positional) >= 2:
                break
        i += 1
    if not positional:
        return None
    noun = positional[0][1].text.lower()
    verb = positional[1][1].text.lower() if len(positional) >= 2 else ""

    if noun == "secret":
        return _ban(
            "gh-secret",
            "GitHub secret operations (`gh secret`) are forbidden for agents.",
            harness,
        )
    if noun == "api":
        return _check_gh_api(args[positional[0][0] + 1 :], harness)
    if noun == "repo" and verb in ("delete", "edit"):
        return _ban(
            "gh-repo-delete-or-edit",
            "Repository deletion and repo settings edits (`gh repo delete`/`edit`) are forbidden.",
            harness,
        )
    if noun == "release" and verb in ("create", "upload", "edit", "delete"):
        return _ban(
            "gh-release-write",
            "Mutating GitHub releases (`gh release create/upload/edit/delete`) is forbidden for agents.",
            harness,
        )
    if noun == "workflow" and verb == "run":
        return _ban(
            "gh-workflow-run",
            "Dispatching GitHub Actions workflows (`gh workflow run`) is forbidden for agents.",
            harness,
        )
    if noun == "pr" and verb == "merge":
        val_flags = {
            "-R",
            "--repo",
            "-b",
            "--body",
            "-t",
            "--subject",
            "-F",
            "--body-file",
            "--author-email",
            "--match-head-commit",
        }
        j = 0
        while j < len(args):
            t = args[j].text
            if t == "--":
                break
            if t in val_flags:
                j += 2
                continue
            if t == "--admin" or t.startswith("--admin="):
                return _ban(
                    "gh-pr-admin-merge",
                    "Admin PR merges (`gh pr merge --admin`) are forbidden.",
                    harness,
                )
            j += 1
    if noun == "pr" and verb == "close":
        val_flags = {"-R", "--repo", "-c", "--comment", "-r", "--reason"}
        j = 0
        while j < len(args):
            t = args[j].text
            if t == "--":
                break
            if t in val_flags:
                j += 2
                continue
            if t == "--delete-branch" or t.startswith("--delete-branch="):
                return _ban(
                    "gh-pr-close-delete-branch",
                    "Deleting remote branches via `gh pr close -d/--delete-branch` is forbidden.",
                    harness,
                )
            if t.startswith("-") and not t.startswith("--") and "d" in t[1:]:
                return _ban(
                    "gh-pr-close-delete-branch",
                    "Deleting remote branches via `gh pr close -d/--delete-branch` is forbidden.",
                    harness,
                )
            j += 1
    return None


def _check_fnox(args: list[_Word], harness: str) -> str | None:
    i = 0
    while i < len(args):
        t = args[i].text
        if t == "--":
            i += 1
            break
        if t in _FNOX_OPTS_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return None
    sub = args[i].text.lower()
    if sub in ("get", "export", "exec", "edit", "tui", "mcp", "push", "env"):
        return _ban(
            "fnox-secret-dump",
            "Printing or exporting secret values via `fnox` is forbidden; use `fnox proxy run` or `fnox check`.",
            harness,
        )
    if sub == "list":
        for tok in args[i + 1 :]:
            t = tok.text
            if t == "--":
                break
            if (
                t == "--values"
                or t.startswith("--values=")
                or (t.startswith("-") and not t.startswith("--") and "V" in t[1:])
            ):
                return _ban(
                    "fnox-secret-dump",
                    "Printing secret values via `fnox list --values` is forbidden.",
                    harness,
                )
    return None


def _check_doppler(args: list[_Word], harness: str) -> str | None:
    i = 0
    while i < len(args):
        t = args[i].text
        if t == "--":
            i += 1
            break
        if t in _DOPPLER_OPTS_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        break
    if i >= len(args):
        return None
    sub = args[i].text.lower()
    if sub == "run":
        return _ban(
            "doppler-secret-dump",
            "Reading or injecting secrets via `doppler run` is forbidden; manage Doppler through `secret:*` tasks.",
            harness,
        )
    if sub == "secrets":
        rest = args[i + 1 :]
        # Allow only read-only name listing (`doppler secrets --only-names ...`) with no subcommand.
        only_names = False
        j = 0
        while j < len(rest):
            t = rest[j].text
            if t in _DOPPLER_OPTS_WITH_ARG or t in (
                "-f",
                "--format",
                "--name-transformer",
            ):
                j += 2
                continue
            if t == "--only-names":
                only_names = True
                j += 1
                continue
            if t.startswith("-"):
                j += 1
                continue
            # Any positional subcommand (`get`, `set`, `delete`, `download`, `substitute`, `upload`, ...)
            return _ban(
                "doppler-secret-dump",
                "Reading or mutating secrets via `doppler secrets` is forbidden; manage Doppler through `secret:*` tasks.",
                harness,
            )
        if not only_names:
            return _ban(
                "doppler-secret-dump",
                "Reading secrets via `doppler secrets` without `--only-names` is forbidden; manage Doppler through `secret:*` tasks.",
                harness,
            )
    return None


def _unwrap_and_check_argv(
    argv: list[_Word],
    targets: list[_Word],
    harness: str,
    depth: int,
    *,
    piped: bool = False,
    full_command: str = "",
) -> str | None:
    words = list(argv)
    # Inspect leading assignments and shell keywords.
    while words:
        m = _ASSIGN_RE.match(words[0].text)
        if m and not words[0].assign_name_quoted:
            if m.group(1) == "GH_HOST":
                return _ban(
                    "gh-host-override",
                    "Overriding `GH_HOST` is forbidden.",
                    harness,
                )
            words = words[1:]
            continue
        if words[0].text in _SHELL_KEYWORDS and not words[0].quoted:
            words = words[1:]
            continue
        break
    if not words:
        return None

    # Unwrap transparent wrappers (`env`, `sudo`, `command`, `exec`, `nohup`, `nice`, `timeout`, `xargs`, `fnox proxy run`, `mise x/exec`).
    guard_iters = 0
    while words and guard_iters < 10:
        guard_iters += 1
        cmd = _cmd_name(words[0])
        rest = words[1:]
        if cmd in ("export", "declare", "typeset"):
            for tok in rest:
                m = _ASSIGN_RE.match(tok.text)
                if m and m.group(1) == "GH_HOST":
                    return _ban(
                        "gh-host-override",
                        "Overriding `GH_HOST` is forbidden.",
                        harness,
                    )
            return None
        if cmd == "env":
            k = 0
            spliced = False
            while k < len(rest):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in ("-u", "--unset", "-C", "--chdir"):
                    k += 2
                    continue
                if t.startswith(("--unset=", "--chdir=")):
                    k += 1
                    continue
                split_arg: str | None = None
                next_k = k + 1
                if t in ("-S", "--split-string") and k + 1 < len(rest):
                    split_arg = rest[k + 1].text
                    next_k = k + 2
                elif t.startswith("--split-string="):
                    split_arg = t.split("=", 1)[1]
                    next_k = k + 1
                elif t.startswith("-") and not t.startswith("--"):
                    # Parse short flags char-by-char so -uS / -C/tmp/S consume their option arg
                    # instead of misreading 'S' as -S.
                    short = t[1:]
                    j_ch = 0
                    consumed_next = False
                    while j_ch < len(short):
                        ch = short[j_ch]
                        if ch in ("u", "C"):
                            if j_ch + 1 == len(short):
                                consumed_next = True
                            break
                        if ch == "S":
                            after = short[j_ch + 1 :]
                            if after:
                                split_arg = after
                                next_k = k + 1
                            elif k + 1 < len(rest):
                                split_arg = rest[k + 1].text
                                next_k = k + 2
                            break
                        j_ch += 1
                    if split_arg is None:
                        k += 2 if consumed_next else 1
                        continue
                if split_arg is not None:
                    try:
                        split_items = _lex(split_arg)
                    except _LexError as exc:
                        if _mentions_guarded_cmd(split_arg) or _mentions_guarded_cmd(
                            full_command
                        ):
                            return _ban(
                                "shell-unparsable",
                                f"Cannot parse `env -S` string mentioning guarded tools ({exc}).",
                                harness,
                            )
                        split_items = []
                    split_words = [it for it in split_items if isinstance(it, _Word)]
                    words = [words[0], *split_words, *rest[next_k:]]
                    spliced = True
                    break
                if t.startswith("-"):
                    k += 1
                    continue
                m = _ASSIGN_RE.match(t)
                if m:
                    if m.group(1) == "GH_HOST":
                        return _ban(
                            "gh-host-override",
                            "Overriding `GH_HOST` is forbidden.",
                            harness,
                        )
                    k += 1
                    continue
                break
            if not spliced:
                words = rest[k:]
            continue
        if cmd == "command":
            k = 0
            while k < len(rest) and rest[k].text.startswith("-"):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if any(ch in t[1:] for ch in ("v", "V")):
                    return None
                k += 1
            words = rest[k:]
            continue
        if cmd in ("exec", "builtin", "nohup"):
            k = 0
            while k < len(rest) and rest[k].text.startswith("-"):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if cmd == "exec" and t == "-a":
                    k += 2
                    continue
                k += 1
            words = rest[k:]
            continue
        if cmd == "nice":
            k = 0
            while k < len(rest) and rest[k].text.startswith("-"):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in ("-n", "--adjustment"):
                    k += 2
                    continue
                k += 1
            words = rest[k:]
            continue
        if cmd == "timeout":
            k = 0
            while k < len(rest) and rest[k].text.startswith("-"):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in ("-k", "-s", "--kill-after", "--signal"):
                    k += 2
                    continue
                k += 1
            # Skip duration argument
            if k < len(rest):
                k += 1
            words = rest[k:]
            continue
        if cmd == "sudo":
            k = 0
            while k < len(rest):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U"):
                    k += 2
                    continue
                if t.startswith("-"):
                    k += 1
                    continue
                m = _ASSIGN_RE.match(t)
                if m:
                    if m.group(1) == "GH_HOST":
                        return _ban(
                            "gh-host-override",
                            "Overriding `GH_HOST` is forbidden.",
                            harness,
                        )
                    k += 1
                    continue
                break
            words = rest[k:]
            continue
        if cmd == "xargs":
            k = 0
            while k < len(rest) and rest[k].text.startswith("-"):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in ("-n", "-I", "-L", "-P", "-s", "-d", "-E", "-a", "-R"):
                    k += 2
                    continue
                k += 1
            words = rest[k:]
            continue
        if cmd == "fnox":
            fnox_err = _check_fnox(rest, harness)
            if fnox_err:
                return fnox_err
            k = 0
            while k < len(rest):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in _FNOX_OPTS_WITH_ARG:
                    k += 2
                    continue
                if t.startswith("-"):
                    k += 1
                    continue
                break
            if k < len(rest) and rest[k].text.lower() == "proxy":
                k += 1
                while k < len(rest):
                    t = rest[k].text
                    if t == "--":
                        k += 1
                        break
                    if t in _FNOX_OPTS_WITH_ARG:
                        k += 2
                        continue
                    if t.startswith("-"):
                        k += 1
                        continue
                    break
                if k < len(rest) and rest[k].text.lower() == "run":
                    k += 1
                    while k < len(rest):
                        t = rest[k].text
                        if t == "--":
                            k += 1
                            break
                        if t in _FNOX_OPTS_WITH_ARG:
                            k += 2
                            continue
                        if t.startswith("-"):
                            k += 1
                            continue
                        break
                    words = rest[k:]
                    continue
            return None
        if cmd == "mise":
            k = 0
            while k < len(rest):
                t = rest[k].text
                if t == "--":
                    k += 1
                    break
                if t in _MISE_OPTS_WITH_ARG:
                    k += 2
                    continue
                if t.startswith("-"):
                    k += 1
                    continue
                break
            if k < len(rest) and rest[k].text.lower() in ("x", "exec"):
                k += 1
                while k < len(rest) and rest[k].text != "--":
                    t = rest[k].text
                    if t in ("-c", "--command") and k + 1 < len(rest):
                        sub_err = _check_shell_recursive(
                            rest[k + 1].text, harness, depth + 1
                        )
                        if sub_err:
                            return sub_err
                        k += 2
                        continue
                    if t.startswith("--command="):
                        sub_err = _check_shell_recursive(
                            t.split("=", 1)[1], harness, depth + 1
                        )
                        if sub_err:
                            return sub_err
                        k += 1
                        continue
                    k += 1
                if k < len(rest) and rest[k].text == "--":
                    words = rest[k + 1 :]
                    continue
            return None
        break

    if not words:
        return None
    cmd = _cmd_name(words[0])
    rest = words[1:]

    if cmd == "find":
        k = 0
        while k < len(rest):
            if rest[k].text in ("-exec", "-execdir", "-ok", "-okdir"):
                end = k + 1
                while end < len(rest) and rest[end].text not in (";", "+"):
                    end += 1
                sub_err = _unwrap_and_check_argv(
                    rest[k + 1 : end], [], harness, depth + 1
                )
                if sub_err:
                    return sub_err
                k = end + 1
                continue
            k += 1
        return None

    if cmd == "eval":
        if any(w.dynamic for w in rest) and _mentions_guarded_cmd(full_command):
            return _ban(
                "shell-dynamic",
                "Dynamic `eval` command mentioning guarded tools cannot be verified.",
                harness,
            )
        joined = " ".join(w.text for w in rest)
        return _check_shell_recursive(joined, harness, depth + 1)

    if cmd == "trap" and rest:
        k = 0
        while k < len(rest):
            t = rest[k].text
            if t == "--":
                k += 1
                break
            if t in ("-p", "-l"):
                return None
            if t.startswith("-"):
                k += 1
                continue
            break
        if k < len(rest):
            return _check_shell_recursive(rest[k].text, harness, depth + 1)
        return None

    if cmd in _SHELL_RUNNERS:
        script: _Word | None = None
        for k, w in enumerate(rest):
            if w.text == "--":
                break
            if (
                w.text.startswith("-")
                and not w.text.startswith("--")
                and "c" in w.text[1:]
            ):
                nxt = k + 1
                if nxt < len(rest) and rest[nxt].text == "--":
                    nxt += 1
                if nxt < len(rest):
                    script = rest[nxt]
                break
        if script is not None:
            if script.dynamic and _mentions_guarded_cmd(full_command):
                return _ban(
                    "shell-dynamic",
                    f"Dynamic `{cmd} -c` command mentioning guarded tools cannot be verified.",
                    harness,
                )
            return _check_shell_recursive(script.text, harness, depth + 1)
        if piped and _mentions_guarded_cmd(full_command):
            return _ban(
                "shell-piped",
                f"Piping commands mentioning guarded tools into `{cmd}` cannot be verified.",
                harness,
            )
        for tgt in targets:
            sub_err = _check_shell_recursive(tgt.text, harness, depth + 1)
            if sub_err:
                return sub_err
        return None

    if cmd in ("git-send-pack", "git-http-push"):
        return _ban(
            "git-push",
            "Direct git push is forbidden; ship branches only through `~/.local/bin/dotfiles-sanctioned pr:ship`.",
            harness,
        )
    if cmd == "git":
        return _check_git(rest, harness)
    if cmd == "gh":
        return _check_gh(rest, harness)
    if cmd == "fnox":
        return _check_fnox(rest, harness)
    if cmd == "doppler":
        return _check_doppler(rest, harness)
    return None


def _mentions_guarded_cmd(command: str) -> bool:
    return bool(
        re.search(
            r"\b(?:git|gh|fnox|doppler|GH_HOST|send-pack|http-push)\b",
            command,
            re.IGNORECASE,
        )
    )


def _check_shell_recursive(command: str, harness: str, depth: int) -> str | None:
    if depth > _MAX_DEPTH:
        return _ban(
            "shell-depth",
            "Shell command nests too deeply to verify safely.",
            harness,
        )
    if len(command) > _MAX_COMMAND_LEN and _mentions_guarded_cmd(command):
        return _ban(
            "shell-length",
            "Shell command mentioning guarded tools exceeds maximum verifiable length.",
            harness,
        )
    try:
        items = _lex(command)
    except _LexError as exc:
        if _mentions_guarded_cmd(command):
            return _ban(
                "shell-unparsable",
                f"Cannot parse shell command mentioning guarded tools ({exc}).",
                harness,
            )
        return None

    for item in items:
        if isinstance(item, _Word):
            for sub in item.subs:
                err = _check_shell_recursive(sub, harness, depth + 1)
                if err:
                    return err

    for argv, targets, sep in _simple_commands(items):
        err = _unwrap_and_check_argv(
            argv,
            targets,
            harness,
            depth,
            piped=sep in ("|", "|&"),
            full_command=command,
        )
        if err:
            return err
    return None


def check_shell_bans(command: str, *, harness: str = "zcode") -> str | None:
    """Return a deny reason if `command` violates any fixed repo ban, else None."""
    if not isinstance(command, str) or not command.strip():
        return f"Blocked by {harness} pretool-guard: Bash call missing non-empty command string."
    return _check_shell_recursive(command, harness, 0)


def _expand_home(raw_path: str, home_dir: Path) -> Path:
    if raw_path == "~":
        return home_dir
    if raw_path.startswith("~/"):
        return home_dir / raw_path[2:]
    return Path(os.path.expanduser(raw_path))


def _candidate_paths(raw_path: str, cwd: str, home_dir: Path) -> list[Path]:
    p = _expand_home(raw_path, home_dir)
    if not p.is_absolute() and cwd:
        p = Path(cwd) / p
    paths: list[Path] = []
    # Resolve symlinks BEFORE lexical '..' normalization (matches OS kernel resolution).
    try:
        resolved = p.resolve()
        paths.append(resolved)
    except OSError:
        # Also resolve the longest existing prefix so dangling targets after symlinks still resolve.
        with contextlib.suppress(OSError):
            paths.append(Path(os.path.realpath(str(p))))
    lexical = Path(os.path.normpath(str(p)))
    if lexical not in paths:
        paths.append(lexical)
    return paths


def _norm_str(path: Path, case_insensitive: bool) -> str:
    s = os.path.normpath(str(path))
    return s.casefold() if case_insensitive else s


def _path_eq(a: Path, b: Path, case_insensitive: bool) -> bool:
    return _norm_str(a, case_insensitive) == _norm_str(b, case_insensitive)


def _is_under(path: Path, parent: Path, case_insensitive: bool) -> bool:
    ps = _norm_str(path, case_insensitive)
    ds = _norm_str(parent, case_insensitive)
    if ps == ds:
        return True
    sep = os.sep
    if not ds.endswith(sep):
        ds += sep
    return ps.startswith(ds)


def _live_targets(path: Path) -> list[Path]:
    out = [Path(os.path.normpath(str(path)))]
    if os.path.lexists(str(path)):
        with contextlib.suppress(OSError):
            r = path.resolve()
            if r not in out:
                out.append(r)
    return out


def _is_secret_glob(pattern: str) -> bool:
    if not pattern:
        return False
    low = pattern.lower()
    if low in (".env.example", "**/.env.example", "*.env.example"):
        return False
    return bool(_SECRET_GLOB_RE.search(pattern))


def check_file_path(
    tool_name: str,
    raw_path: str,
    cwd: str,
    home: Path | None = None,
    *,
    harness: str = "zcode",
    case_insensitive: bool | None = None,
) -> str | None:
    """Return a deny reason if `raw_path` targets a secret or protected repo file, else None."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    ci = (sys.platform == "darwin") if case_insensitive is None else case_insensitive
    home_dir = home or Path(os.environ.get("HOME") or Path.home())
    home_variants = {Path(os.path.normpath(str(home_dir)))}
    with contextlib.suppress(OSError):
        home_variants.add(home_dir.resolve())

    is_write = tool_name in _FILE_WRITE_TOOLS
    is_search = tool_name in _SEARCH_TOOLS
    candidates = _candidate_paths(raw_path, cwd, home_dir)

    for cand in candidates:
        name = cand.name
        name_cf = name.casefold()
        # Block .env and .env.* (allow .env.example), case-insensitively on all OSes.
        if (
            name_cf == ".env" or name_cf.startswith(".env.")
        ) and name_cf != ".env.example":
            return (
                f"Blocked by {harness} pretool-guard: reading or modifying `{name}` is forbidden "
                "(secrets stay in fnox; inspect `.env.example` instead)."
            )
        for h in home_variants:
            fnox_dir = h / ".config" / "fnox"
            agentsview_dir = h / ".config" / "agentsview"
            ssh_dir = h / ".ssh"

            if _path_eq(cand, fnox_dir / "age.txt", ci) or (
                _is_under(cand, fnox_dir, ci)
                and (name_cf.endswith(".age") or name_cf.startswith("age-key"))
            ):
                return f"Blocked by {harness} pretool-guard: direct access to fnox age keys is forbidden."
            if _path_eq(cand, agentsview_dir / "server-token", ci):
                return f"Blocked by {harness} pretool-guard: direct access to `~/.config/agentsview/server-token` is forbidden."
            if (
                _is_under(cand, ssh_dir, ci)
                and not _path_eq(cand, ssh_dir, ci)
                and not name_cf.endswith(".pub")
                and _SSH_PRIV_RE.match(name)
            ):
                return f"Blocked by {harness} pretool-guard: direct access to private SSH keys is forbidden."

            if is_search:
                # Searching a secret directory or any ancestor (e.g., ~, ~/.config, ~/.config/fnox, ~/.ssh)
                # would expose private keys/tokens; allow only targeting an existing regular non-secret file.
                is_existing_regular_file = False
                with contextlib.suppress(OSError):
                    is_existing_regular_file = cand.is_file()
                if not is_existing_regular_file:
                    for secret_dir, label in (
                        (fnox_dir, "~/.config/fnox"),
                        (agentsview_dir, "~/.config/agentsview"),
                        (ssh_dir, "~/.ssh"),
                    ):
                        if _is_under(secret_dir, cand, ci) or _is_under(
                            cand, secret_dir, ci
                        ):
                            return (
                                f"Blocked by {harness} pretool-guard: searching `{label}` or an ancestor "
                                "containing secret files is forbidden."
                            )

            if is_write:
                protected_files = (
                    (
                        h / ".local" / "bin" / "dotfiles-sanctioned",
                        "~/.local/bin/dotfiles-sanctioned",
                    ),
                    (
                        h / ".zcode" / "cli" / "setting.json",
                        "~/.zcode/cli/setting.json",
                    ),
                    (
                        h / ".zcode" / "cli" / "pretool-guard.py",
                        "~/.zcode/cli/pretool-guard.py",
                    ),
                    (
                        h / ".config" / "opencode" / "opencode.json",
                        "~/.config/opencode/opencode.json",
                    ),
                    (
                        h / ".config" / "opencode" / "plugins" / "dcg-guard.js",
                        "~/.config/opencode/plugins/dcg-guard.js",
                    ),
                    (
                        h / ".config" / "opencode" / "plugins" / "dotfiles-guard.js",
                        "~/.config/opencode/plugins/dotfiles-guard.js",
                    ),
                    (
                        h / ".config" / "dcg" / "config.toml",
                        "~/.config/dcg/config.toml",
                    ),
                    (
                        h / ".config" / "mise" / "lib" / "harness_pretool_guard.py",
                        "~/.config/mise/lib/harness_pretool_guard.py",
                    ),
                )
                for pf, label in protected_files:
                    for tgt in _live_targets(pf):
                        if _path_eq(cand, tgt, ci):
                            return f"Blocked by {harness} pretool-guard: modifying `{label}` is forbidden."

                protected_dirs = (
                    (
                        h / ".local" / "share" / "dotfiles-v2" / "trusted",
                        "~/.local/share/dotfiles-v2/trusted/",
                    ),
                    (
                        h / ".config" / "opencode" / "plugins",
                        "~/.config/opencode/plugins/",
                    ),
                    (h / ".config" / "dcg", "~/.config/dcg/"),
                )
                for pd, label in protected_dirs:
                    for tgt in _live_targets(pd):
                        if _is_under(cand, tgt, ci):
                            return f"Blocked by {harness} pretool-guard: modifying `{label}` is forbidden."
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
    if "\n" in command or "\r" in command:
        return reason
    if _RECOVERY_RE.fullmatch(command):
        return None
    return reason


def check_dcg(command: str, *, harness: str = "zcode") -> str | None:
    """Run dcg fail-closed on `command`; return a deny reason or None to allow."""
    dcg = _resolve_dcg_bin()
    if dcg is None:
        return _recovery_or_deny(
            command,
            f"Blocked by {harness} pretool-guard: dcg not found; run `mise install` to restore the guard.",
        )

    sub_env = dict(os.environ)
    sub_env.pop("DCG_BYPASS", None)
    sub_env.pop("DCG_BRIDGE_CRASH_DECISION", None)
    sub_env.setdefault("DCG_NO_SELF_HEAL", "1")
    sub_env.setdefault("DCG_NO_UPDATE_CHECK", "1")
    sub_env["DCG_ROBOT"] = "1"
    sub_env["DCG_FAIL_CLOSED"] = "1"
    if harness == "opencode":
        sub_env["OPENCODE"] = "1"

    req = json.dumps(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "dcg_explicit_verdict": True,
        }
    )
    try:
        proc = subprocess.run(
            [dcg, "--agent", harness],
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
            f"Blocked by {harness} pretool-guard: dcg invocation failed ({exc}).",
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
            f"Blocked by {harness} pretool-guard: dcg failed ({detail}); run `mise install` to restore the guard.",
        )

    if parsed.get("dcg_verdict") == "allow":
        return None

    return _recovery_or_deny(
        command,
        f"Blocked by {harness} pretool-guard: dcg returned no explicit allow verdict.",
    )


def _extract_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for line in patch_text.splitlines():
        m = _PATCH_HEADER_RE.match(line)
        if not m:
            continue
        if m.group(1):
            raw = m.group(1).strip()
        else:
            raw = (m.group(2) or "").split("\t", 1)[0].strip()
            if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
                raw = raw[1:-1]
            if raw.startswith(("a/", "b/")):
                raw = raw[2:]
        if raw and raw != "/dev/null":
            paths.append(raw)
    return paths


def _extract_file_paths(tool_input: dict[str, Any]) -> list[str]:
    found: list[str] = []
    for key in ("file_path", "filePath", "path", "notebook_path", "notebookPath"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                for key in ("file_path", "filePath", "path"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip())
    for key in ("patchText", "patch", "diff", "input"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            found.extend(_extract_patch_paths(val))
    return found


def evaluate(
    payload: dict[str, Any],
    *,
    harness: str = "zcode",
    home: Path | None = None,
    case_insensitive: bool | None = None,
) -> str | None:
    """Evaluate one PreToolUse hook payload; return deny reason or None."""
    raw_name = payload.get("tool_name")
    if raw_name is None:
        raw_name = payload.get("toolName")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return f"Blocked by {harness} pretool-guard: hook payload missing non-empty tool_name."
    tool_name = raw_name.strip()

    raw_input = payload.get("tool_input")
    if raw_input is None and "toolInput" in payload:
        raw_input = payload.get("toolInput")
    if not isinstance(raw_input, dict):
        return f"Blocked by {harness} pretool-guard: tool_input for `{tool_name}` must be a JSON object."
    tool_input = raw_input
    cwd = str(payload.get("cwd") or "")

    if tool_name in _SHELL_TOOLS:
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return f"Blocked by {harness} pretool-guard: `{tool_name}` call missing non-empty command string."
        ban = check_shell_bans(command, harness=harness)
        if ban:
            return ban
        return check_dcg(command, harness=harness)

    if tool_name in _FILE_READ_TOOLS:
        paths = _extract_file_paths(tool_input)
        if not paths:
            return f"Blocked by {harness} pretool-guard: `{tool_name}` call missing inspectable file path."
        for p in paths:
            reason = check_file_path(
                tool_name,
                p,
                cwd,
                home=home,
                harness=harness,
                case_insensitive=case_insensitive,
            )
            if reason:
                return reason
        return None

    if tool_name in _SEARCH_TOOLS:
        paths = _extract_file_paths(tool_input)
        if not paths:
            fallback = cwd or os.getcwd()
            if not fallback:
                return f"Blocked by {harness} pretool-guard: `{tool_name}` call has no path or cwd to verify."
            paths = [fallback]
        filter_vals: list[tuple[str, str]] = []
        for filter_key in ("glob", "include"):
            fval = tool_input.get(filter_key)
            if isinstance(fval, str) and fval.strip():
                filter_vals.append((filter_key, fval.strip()))
        if tool_name in ("Glob", "glob"):
            pval = tool_input.get("pattern")
            if isinstance(pval, str) and pval.strip():
                filter_vals.append(("pattern", pval.strip()))
        home_dir = home or Path(os.environ.get("HOME") or Path.home())
        resolved_bases: list[str] = []
        for base in paths:
            for cand_base in _candidate_paths(base, cwd, home_dir):
                s_base = str(cand_base)
                if s_base not in resolved_bases:
                    resolved_bases.append(s_base)
        for filter_key, fval in filter_vals:
            if _is_secret_glob(fval):
                return f"Blocked by {harness} pretool-guard: `{tool_name}` {filter_key} `{fval}` targets secret files."
            raw_prefix = _GLOB_META_RE.split(fval, maxsplit=1)[0]
            if len(raw_prefix) < len(fval) and not raw_prefix.endswith(("/", "\\")):
                prefix = os.path.dirname(raw_prefix)
            else:
                prefix = raw_prefix.rstrip("/\\")
            if prefix and (
                "/" in fval or "\\" in fval or prefix.startswith(("~", ".."))
            ):
                for base_dir in resolved_bases:
                    reason = check_file_path(
                        tool_name,
                        prefix,
                        base_dir,
                        home=home,
                        harness=harness,
                        case_insensitive=case_insensitive,
                    )
                    if reason:
                        return reason
        for p in paths:
            reason = check_file_path(
                tool_name,
                p,
                cwd,
                home=home,
                harness=harness,
                case_insensitive=case_insensitive,
            )
            if reason:
                return reason
        return None

    if tool_name in _FILE_WRITE_TOOLS:
        paths = _extract_file_paths(tool_input)
        if not paths:
            return f"Blocked by {harness} pretool-guard: `{tool_name}` call missing inspectable target path(s)."
        for p in paths:
            reason = check_file_path(
                tool_name,
                p,
                cwd,
                home=home,
                harness=harness,
                case_insensitive=case_insensitive,
            )
            if reason:
                return reason
        return None

    # Any unrecognized tool carrying a shell `command` field is checked as a shell tool.
    if "command" in tool_input:
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return f"Blocked by {harness} pretool-guard: command-bearing tool `{tool_name}` missing non-empty command string."
        ban = check_shell_bans(command, harness=harness)
        if ban:
            return ban
        return check_dcg(command, harness=harness)

    if "patchText" in tool_input or "patch" in tool_input or "edits" in tool_input:
        paths = _extract_file_paths(tool_input)
        if not paths:
            return f"Blocked by {harness} pretool-guard: patch-bearing tool `{tool_name}` missing inspectable target path(s)."
        for p in paths:
            reason = check_file_path(
                "ApplyPatch",
                p,
                cwd,
                home=home,
                harness=harness,
                case_insensitive=case_insensitive,
            )
            if reason:
                return reason
        return None

    # In ZCode, PreToolUse matcher only routes file/shell tools here, so an unexpected tool name fails closed.
    # In OpenCode, execute.before fires for every tool (MCP, todo, skill, question, websearch, subagent).
    if harness == "zcode":
        return f"Blocked by zcode pretool-guard: unexpected tool `{tool_name}` routed to guard."
    return None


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


def main(argv: list[str] | None = None, *, default_harness: str = "zcode") -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--harness", default=default_harness)
    args, _unknown = parser.parse_known_args(argv)
    harness = str(args.harness or default_harness)

    raw = sys.stdin.read()
    if not raw.strip():
        return _deny(f"Blocked by {harness} pretool-guard: empty hook payload.")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _deny(f"Blocked by {harness} pretool-guard: invalid hook JSON ({exc}).")
    if not isinstance(payload, dict):
        return _deny(
            f"Blocked by {harness} pretool-guard: hook payload must be a JSON object."
        )

    reason = evaluate(payload, harness=harness)
    if reason:
        return _deny(reason)
    return _allow()


if __name__ == "__main__":
    raise SystemExit(main())
