#!/usr/bin/env python3
"""Antigravity PreToolUse adapter delegating run_command checks to dcg."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from typing import Any


def _allow() -> int:
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
    return 0


def _deny(reason: str) -> int:
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}) + "\n")
    return 0


def _extract_command(payload: dict[str, Any]) -> str | None:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        args = tool_call.get("args")
        if isinstance(args, dict):
            cmd = args.get("CommandLine") or args.get("command")
            if isinstance(cmd, str) and cmd:
                return cmd
        cmd = tool_call.get("CommandLine") or tool_call.get("command")
        if isinstance(cmd, str) and cmd:
            return cmd
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        cmd = tool_input.get("CommandLine") or tool_input.get("command")
        if isinstance(cmd, str) and cmd:
            return cmd
    return None


# With dcg missing or broken, only a plain `mise install` / `mise doctor ...` or `mise self-update <version> --yes` may run, so the
# guard can be restored from the session (same allowance as the Claude and Codex hooks).
_RECOVERY = re.compile(
    r"mise (install|doctor)( [A-Za-z0-9._@:=/+-]+)*|mise self-update [0-9]+(\.[0-9]+)+ --yes"
)


def _recovery_or_deny(cmd: str, reason: str) -> int:
    if _RECOVERY.fullmatch(cmd.strip()):
        return _allow()
    return _deny(reason)


# Parity rules (#1136). The managed Claude settings deny these families with inner wildcards, leading flags or
# wrappers, which agy command rules and Codex prefix rules cannot express. This hook holds them for agy and, with
# `--parity-only --harness codex`, for Codex (assets/codex/dcg-hooks.json), so all three refuse the same commands:
# - `git push` in any form (global options such as -C or -c, env prefixes, wrappers, shell -c and eval bodies,
#   command substitutions), `git send-pack`, `git http-push`, `git subtree push`, and git alias definitions;
# - a herdr-app command that runs `git push` or `--no-verify` (lead ruling of 2026-12-20 on #1136);
# - `gh secret`, `gh workflow run`, `gh pr merge --admin`, `gh pr close -d`, `gh release` writes,
#   `gh repo delete`, `gh repo edit --visibility`, `gh api` writes to refs, contents, secrets, workflows and
#   dispatches, `gh api` with a host or header override, and gh under a GH_HOST assignment;
# - `fnox env` alone or with --json or --for (secret values).
# tasks/py/harness_permissions.py loads this function to model agy and Codex, so the rule lives only here.
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# `<<` or `<<-`, then a quoted delimiter (any text) or a bare word (no blanks, quotes, operators or `\`).
_HEREDOC = re.compile(
    r"<<-?[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|([^\s;&|<>()'\"\\\\]+))"
)
_REDIRECT = re.compile(r"^\d*(?:<<<|<<-?|>>|<>|[<>])")
_KEYWORDS = frozenset(
    {"{", "}", "!", "if", "then", "else", "elif", "do", "while", "until", "coproc"}
)
_OPS = frozenset("();&|\n")
_WRAPPERS = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "--unset", "--chdir"},
    "command": set(),
    "builtin": set(),
    "exec": {"-a"},
    "nice": {"-n"},
    "nohup": set(),
    "time": set(),
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "stdbuf": set(),
    "xargs": {"-I", "-n", "-P", "-L", "-E", "-d", "-s", "-a"},
}
_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
_LOOSE = re.compile(
    r"\bgit\b.*\bpush\b|\bgh\b.*(\bsecret\b|\bworkflow\s+run\b|--admin\b)", re.DOTALL
)
_GIT_VALUE_OPTS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--exec-path",
}
_GH_API_WRITE = ("-X", "--method", "-f", "-F", "--field", "--raw-field", "--input")
_GH_API_PATHS = (
    "git/refs",
    "/contents/",
    "actions/secrets",
    "actions/workflows",
    "dispatches",
)


def _match_close(text: str, start: int) -> int:
    """Index of the `)` closing the `(` before `start`, honouring quotes, escapes and nesting; -1 if none."""
    depth, quote, i = 1, "", start
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < len(text):
            i += 1
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _substitutions(text: str) -> list[str] | None:
    """Bodies of `$(...)`, `<(...)`, `>(...)` and backticks the shell would run: none inside single quotes.
    None when they are unbalanced."""
    bodies: list[str] = []
    quote, i, n = "", 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            i += 2
            continue
        if quote == "'":
            quote = "" if ch == "'" else quote
            i += 1
            continue
        if (ch == "$" or (ch in "<>" and not quote)) and text[i + 1 : i + 2] == "(":
            end = _match_close(text, i + 2)
            if end < 0:
                return None
            if not text.startswith("((", i + 1):  # `$((1+2))` is arithmetic
                bodies.append(text[i + 2 : end])
            i = end + 1
            continue
        if ch == "`":
            end = i + 1
            while end < n and text[end] != "`":
                end += 2 if text[end] == "\\" else 1
            if end >= n:
                return None
            bodies.append(text[i + 1 : end])
            i = end + 1
            continue
        if quote and ch == quote:
            quote = ""
        elif not quote and ch in "'\"":
            quote = ch
        i += 1
    return None if quote else bodies


def _quote_at(line: str, quote: str, n: int) -> tuple[str, list[bool]]:
    """The quote open at the end of `line` (given the one open at its start), and per index whether it is quoted.

    An index counts as quoted when a quote is open before it, so the `'` that opens `<<'EOF'` leaves `<<` unquoted."""
    inside = [False] * (n + 1)
    i = 0
    while i < n:
        inside[i] = bool(quote)
        ch = line[i]
        if ch == "\\" and quote != "'" and i + 1 < n:
            inside[i + 1] = bool(quote)
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        i += 1
    return quote, inside


def _heredoc_ops(line: str, quote: str) -> tuple[str, list[re.Match]]:
    """The quote open at the end of `line`, and its real heredoc operators: outside quotes, comments and
    arithmetic, and not escaped. Anything unsure is left out, so its lines stay code (fails closed)."""
    quote, inside = _quote_at(line, quote, len(line))
    found = []
    for match in _HEREDOC.finditer(line):
        at = match.start()
        before = line[:at]
        here_string = (
            before.endswith("<") or line[at + 2 : at + 3] == "<"
        )  # `<<<` feeds one word
        if (
            inside[at]
            or here_string
            or before.endswith("\\")
            or "$((" in before
            or "((" in before
        ):
            continue
        if re.search(
            r"(?:^|\s)#",
            "".join(c if not inside[i] else "x" for i, c in enumerate(before)),
        ):
            continue  # inside a comment
        found.append(match)
    return quote, found


def _split_heredocs(cmd: str) -> tuple[str, list[str], list[str]]:
    """The command without heredoc bodies, the bodies whose substitutions still run, and the bodies to read as code.

    A terminated body with a quoted delimiter is data, so commit and PR text that mentions a command is not code; an
    unquoted one keeps only its substitutions. An unterminated body is code. The caller treats every body as code
    when the command also runs a shell, eval, source, ssh or xargs, which could read the text."""
    kept: list[str] = []
    live: list[str] = []
    data: list[str] = []
    code: list[str] = []
    pending: list[tuple[str, bool, bool]] = []  # (delimiter, quoted, strip tabs)
    body: list[str] = []
    quote = ""  # an open quote carries across command lines
    for line in cmd.split("\n"):
        if pending:
            delim, quoted, strip = pending[0]
            if (line.lstrip("\t") if strip else line) == delim:
                (data if quoted else live).append("\n".join(body))
                body = []
                pending.pop(0)
            else:
                body.append(line)
            continue
        kept.append(line)
        quote, ops = _heredoc_ops(line, quote)
        for match in ops:
            quoted_delim = match.group(1) or match.group(2)
            pending.append(
                (
                    quoted_delim or match.group(3),
                    bool(quoted_delim),
                    match.group(0).startswith("<<-"),
                )
            )
    if pending:
        code.append(
            "\n".join(body)
        )  # unterminated: the shell would read it, so check it
    return "\n".join(kept), live, code + [_DATA_MARK + d for d in data]


_DATA_MARK = "\x00data\x00"
_HEREDOC_HINT = (
    " (in heredoc text, which this hook checks as code: write commit or PR text to a file with the editor tool and "
    "pass `git commit -F <file>` or `--body-file <file>`)"
)


def _segments(cmd: str) -> list[list[str]] | None:
    """Simple commands of `cmd` as argv lists, quotes removed as the shell would; None when quoting is unbalanced."""
    cmd = re.sub(
        r"\d*[<>]&(?:\d+|-)|&(?=>)", " ", cmd
    )  # `2>&1`, `>&2`, `&>`: redirections, not `&`
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars="();&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token and set(token) <= _OPS:
            segments.append([])
        else:
            segments[-1].append(token)
    return [seg for seg in segments if seg]


def _unwrap(argv: list[str]) -> tuple[list[str], bool, list[str], bool]:
    """argv without env assignments and wrapper commands; whether GH_HOST was assigned; strings run as code."""
    gh_host, bodies, fed = False, [], False  # fed: xargs appends words read from stdin
    while argv:
        word = argv[0]
        if word in _KEYWORDS:
            argv = argv[1:]
            continue
        redirect = _REDIRECT.match(word)
        if (
            redirect
        ):  # `>/dev/null git push`: the redirection and its target are not the command
            argv = argv[1:] if redirect.end() < len(word) else argv[2:]
            continue
        if word == "function":
            argv = argv[2:]
            continue
        if _ASSIGN.match(word):
            gh_host = gh_host or word.startswith("GH_HOST=")
            argv = argv[1:]
            continue
        base = os.path.basename(word)
        if base in _WRAPPERS:
            fed = fed or base == "xargs"
            takes_value = _WRAPPERS[base]
            argv = argv[1:]
            while argv and (argv[0].startswith("-") or _ASSIGN.match(argv[0])):
                head = argv[0]
                gh_host = gh_host or head.startswith("GH_HOST=")
                if base == "env" and head.startswith("-S"):
                    bodies.append(head[2:] or (argv[1] if len(argv) > 1 else ""))
                argv = argv[2:] if head in takes_value else argv[1:]
            if base == "timeout" and argv and re.fullmatch(r"[0-9.]+[smhd]?", argv[0]):
                argv = argv[1:]
            continue
        if base == "mise" and len(argv) > 1 and argv[1] in ("exec", "x", "run"):
            argv = argv[argv.index("--") + 1 :] if "--" in argv else []
            continue
        break
    return argv, gh_host, bodies, fed


def _git_violation(argv: list[str]) -> str | None:
    base = os.path.basename(argv[0])
    if base in ("git-send-pack", "git-http-push"):
        return f"`{base}` pushes refs"
    if base != "git":
        return None
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        value = (
            argv[i + 1] if argv[i] in _GIT_VALUE_OPTS and i + 1 < len(argv) else argv[i]
        )
        if "alias." in value:
            return "a git alias definition can hide a push"
        i += 2 if argv[i] in _GIT_VALUE_OPTS else 1
    rest = argv[i:]
    if not rest:
        return None
    sub = rest[0]
    if sub in ("push", "send-pack", "http-push") or (
        sub == "subtree" and "push" in rest[1:]
    ):
        return "a direct git push (ship through pr:ship)"
    if (
        i > 1 and "push" in rest
    ):  # Claude's `git -* push*`: a push word after a global option
        return "a direct git push (ship through pr:ship)"
    if sub == "config" and any("alias." in word for word in rest[1:]):
        return "a git alias definition can hide a push"
    return None


def _gh_violation(argv: list[str], gh_host: bool) -> str | None:
    if os.path.basename(argv[0]) != "gh":
        return None
    if gh_host:
        return "gh under a GH_HOST assignment can reach another host"
    words, i = [], 1
    while i < len(argv):
        if argv[i] in ("-R", "--repo"):
            i += 2
            continue
        words.append(argv[i])
        i += 1
    positional = [w for w in words if not w.startswith("-")]
    noun = positional[0] if positional else ""
    verb = positional[1] if len(positional) > 1 else ""
    flags = [w for w in words if w.startswith("-")]
    if noun == "secret":
        return "`gh secret` writes repository secrets"
    if noun == "workflow" and verb == "run":
        return "`gh workflow run` dispatches a workflow"
    if noun == "pr" and verb == "merge" and any(f.startswith("--admin") for f in flags):
        return "`gh pr merge --admin` bypasses branch protection"
    if (
        noun == "pr"
        and verb == "close"
        and any(
            (f.startswith("-d") and not f.startswith("--"))
            or f.startswith("--delete-branch")
            for f in flags
        )
    ):
        return "`gh pr close -d` deletes a branch"
    if noun == "release" and verb in ("create", "upload", "edit", "delete"):
        return "`gh release` writes a release"
    if noun == "repo" and verb == "delete":
        return "`gh repo delete` deletes a repository"
    if (
        noun == "repo"
        and verb == "edit"
        and any(f.startswith("--visibility") for f in flags)
    ):
        return "`gh repo edit --visibility` changes repository visibility"
    if noun == "api":
        if any(
            f in ("-H", "--header") or f.startswith(("--hostname", "--header", "-H"))
            for f in flags
        ):
            return "`gh api` with a host or header override"
        write = any(f.startswith(_GH_API_WRITE) for f in flags)
        if write and any(p in w for w in words for p in _GH_API_PATHS):
            return "`gh api` write to refs, contents, secrets, workflows or dispatches"
    return None


def _argv_violation(argv: list[str], depth: int) -> str | None:
    argv, gh_host, bodies, fed = _unwrap(argv)
    if fed and argv and os.path.basename(argv[0]) in ("git", "gh"):
        # xargs completes the command from stdin, so the subcommand or flags are unknown: only a fully named
        # read is checked as written; anything shorter could become a push or a gh write.
        named = [
            w for w in argv[1:] if not w.startswith("-") and not _REDIRECT.match(w)
        ]
        if len(named) < (1 if os.path.basename(argv[0]) == "git" else 2) or named[
            :1
        ] == ["api"]:
            return "xargs could complete this git or gh command into a push or write"
    for body in bodies:
        found = parity_violation(body, depth + 1)
        if found:
            return found
    if not argv:
        return None
    base = os.path.basename(argv[0])
    if base == "herdr-app":
        text = " ".join(argv[1:]).replace('"', "").replace("'", "").replace("\\", "")
        if re.search(r"git.*push|--no-verify", text, re.DOTALL):
            return "a herdr-app command that runs `git push` or `--no-verify`"
        return None
    if base in _SHELLS:
        for k, word in enumerate(argv[1:-1], start=1):
            if word.startswith("-") and not word.startswith("--") and "c" in word:
                return parity_violation(argv[k + 1], depth + 1)
        return None
    if base == "eval":
        return parity_violation(" ".join(argv[1:]), depth + 1)
    if base == "find":
        for k, word in enumerate(argv):
            if word in ("-exec", "-execdir", "-ok", "-okdir"):
                inner = []
                for w in argv[k + 1 :]:
                    if w in (";", "+", "\\;"):
                        break
                    inner.append(w)
                found = _argv_violation(inner, depth + 1) if inner else None
                if found:
                    return found
        return None
    if base == "export" and any(word.startswith("GH_HOST=") for word in argv[1:]):
        return "an exported GH_HOST sends later gh calls to another host"
    if base == "fnox" and argv[1:2] == ["env"]:
        tail = argv[2:]
        if not tail or tail[0].startswith(("--json", "--for")):
            return "`fnox env` prints secret values"
        return None
    return _git_violation(argv) or _gh_violation(argv, gh_host)


def parity_violation(cmd: str, depth: int = 0) -> str | None:
    """Why `cmd` breaks a parity rule above, or None."""
    if depth > 4:
        return "nested shell code too deep to check"
    cmd = cmd.replace("\\\n", "")  # a backslash-newline joins lines
    cmd, live_bodies, other_bodies = _split_heredocs(cmd)
    segments = _segments(cmd)
    # Every heredoc body is checked as code (lead ruling of 2026-12-20 on #1136): which text a shell reads cannot be
    # told apart reliably, so this fails closed. Commit and PR text goes in a file written with the editor tool.
    for body in (*live_bodies, *other_bodies):
        found = parity_violation(body.replace(_DATA_MARK, "", 1), depth + 1)
        if found:
            return found + _HEREDOC_HINT
    bodies = []
    for text in (cmd, *live_bodies):
        found_bodies = _substitutions(text)
        if found_bodies is None:
            if text is cmd:
                break
            found_bodies = []
        bodies += found_bodies
    for body in bodies:
        found = parity_violation(body, depth + 1)
        if found:
            return found
    if segments is None:
        loose = cmd.replace('"', "").replace("'", "").replace("\\", "")
        return (
            "unbalanced quoting around a git push or gh write"
            if _LOOSE.search(loose)
            else None
        )
    for argv in segments:
        found = _argv_violation(argv, depth)
        if found:
            return found
    return None


def _parity_reason(cmd: str) -> str | None:
    found = parity_violation(cmd)
    return (
        f"Blocked by agy-dcg-guard: {found}; the same rule denies it in Claude (#1136)"
        if found
        else None
    )


def _resolve_dcg_bin() -> str | None:
    mise_data = os.environ.get("MISE_DATA_DIR") or os.path.expanduser(
        "~/.local/share/mise"
    )
    candidates = [
        os.environ.get("DCG_BIN", ""),
        shutil.which("dcg") or "",
        os.path.join(mise_data, "shims", "dcg"),
        "/opt/mise/shims/dcg",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _codex_main() -> int:
    """`--parity-only --harness codex`: the parity rules alone, answered in the Codex PreToolUse format."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    cmd = _extract_command(payload) if isinstance(payload, dict) else None
    reason = _parity_reason(cmd) if cmd else None
    out: dict[str, Any] = {}
    if reason:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def main() -> int:
    if sys.argv[1:] == ["--parity-only", "--harness", "codex"]:
        return _codex_main()
    raw = sys.stdin.read()
    if not raw.strip():
        return _allow()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _deny(f"Blocked by agy-dcg-guard: invalid hook JSON payload ({exc})")
    if not isinstance(payload, dict):
        return _deny("Blocked by agy-dcg-guard: hook payload must be a JSON object")

    cmd = _extract_command(payload)
    if not cmd:
        return _allow()

    parity = _parity_reason(cmd)
    if parity:
        return _deny(parity)

    dcg = _resolve_dcg_bin()
    if dcg is None:
        # Fail closed: a missing guard binary must not silently disable every check.
        return _recovery_or_deny(
            cmd,
            "Blocked by agy-dcg-guard: dcg not found; run `mise install` to restore the guard",
        )

    sub_env = dict(os.environ)
    sub_env.setdefault("DCG_NO_SELF_HEAL", "1")
    sub_env.setdefault("DCG_NO_UPDATE_CHECK", "1")
    sub_env.setdefault("DCG_ROBOT", "1")

    req = json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}})
    try:
        proc = subprocess.run(
            [dcg, "--agent", "antigravity"],
            input=req,
            text=True,
            capture_output=True,
            env=sub_env,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _deny(f"Blocked by agy-dcg-guard: dcg invocation failed ({exc})")

    parsed: dict[str, Any] = {}
    out_text = proc.stdout.strip()
    if out_text:
        try:
            loaded = json.loads(out_text.splitlines()[-1])
            if isinstance(loaded, dict):
                parsed = loaded
        except json.JSONDecodeError as exc:
            if proc.returncode != 0:
                return _deny(f"Blocked by dcg (malformed guard output: {exc})")
            return _allow()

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
        return _deny(str(reason))
    if proc.returncode != 0:
        # A broken guard (for example a mise shim for an uninstalled dcg) must not allow everything.
        detail = proc.stderr.strip()[:200] or f"exit {proc.returncode}"
        return _recovery_or_deny(
            cmd,
            f"Blocked by agy-dcg-guard: dcg failed ({detail}); run `mise install` to restore the guard",
        )
    return _allow()


if __name__ == "__main__":
    raise SystemExit(main())
