#!/usr/bin/env python3
"""Claude PreToolUse guard for gh flags that permission globs cannot see (security review of #1059).

settings-common.json allows most gh CLI verbs, and an allow skips the auto-mode check. Text globs
cannot hold a flag rule, because shell quoting splits it (`--body-""file`, `'-d'`, `-\\d`). This hook
parses the Bash command with shlex, which undoes that quoting, and:

* denies `gh pr close` with `-d`/`--delete-branch` (a remote ref deletion);
* denies the file-reading flags of the publishing verbs (`-F`/`--body-file`, `--recover`, `--attach`
  on `gh issue|pr create|comment|edit|review` and on every `gh discussion` verb) unless the file
  resolves inside the session's working directory, a temp directory, or the dotfiles scratch root
  (DOTFILES_SCRATCH_ROOT). Standard input (`-F -`) is refused, since a redirect can feed it any file.

It looks inside $(...), backticks, process substitutions and `sh -c` strings, and fails closed: a
command that mentions gh and cannot be parsed is denied. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tempfile

PUNCT = set(";&|()")
WRAPPERS = {"command", "nohup", "time", "nice", "sudo", "builtin", "exec"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GH_WORD = re.compile(r"(?:^|[^A-Za-z0-9_.-])gh(?:$|[^A-Za-z0-9_-])")
QUOTING = re.compile(r"[\"'\\]")
PUBLISH_VERBS = {"create", "comment", "edit", "review"}
FILE_LONG = {"--body-file", "--recover", "--attach"}
MAX_DEPTH = 6


class Refuse(Exception):
    pass


def _squash(text: str) -> str:
    """Drop quotes and backslashes so `g""h` and `g\\h` still read as gh for the prefilter."""
    return QUOTING.sub("", text)


def _substitutions(command: str) -> list[str]:
    """Bodies of $(...), <(...), >(...) and backtick substitutions, wherever they sit (quotes included)."""
    found: list[str] = []
    i = 0
    while i < len(command):
        if command[i : i + 2] in ("$(", "<(", ">("):
            depth, j = 1, i + 2
            while j < len(command) and depth:
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                j += 1
            found.append(command[i + 2 : j - 1] if depth == 0 else command[i + 2 :])
            i = j
            continue
        if command[i] == "`":
            end = command.find("`", i + 1)
            found.append(command[i + 1 :] if end < 0 else command[i + 1 : end])
            i = len(command) if end < 0 else end + 1
            continue
        i += 1
    return found


def _tokens(command: str) -> list[str]:
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _simple_commands(tokens: list[str]) -> list[list[str]]:
    out: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok and set(tok) <= PUNCT:
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def _strip(argv: list[str]) -> tuple[list[str], bool]:
    """Drop assignments and wrappers; report whether xargs feeds extra arguments."""
    via_xargs = False
    i = 0
    while i < len(argv):
        word = argv[i]
        base = os.path.basename(word)
        if ASSIGN.match(word):
            i += 1
        elif base == "env":
            i += 1
            while i < len(argv) and (argv[i].startswith("-") or ASSIGN.match(argv[i])):
                i += 1
        elif base in WRAPPERS:
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 1
        elif base == "timeout":
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 1
            i += 1  # the duration
        elif base == "xargs":
            via_xargs = True
            i += 1
            while i < len(argv) and argv[i].startswith("-"):
                i += 1
        else:
            break
    return argv[i:], via_xargs


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _allowed_roots(cwd: str) -> list[str]:
    roots = {
        os.path.realpath(p)
        for p in (tempfile.gettempdir(), "/tmp", "/private/tmp", "/var/tmp")
    }
    if os.environ.get("TMPDIR"):
        roots.add(os.path.realpath(os.environ["TMPDIR"]))
    home = os.path.realpath(os.path.expanduser("~"))
    for candidate in (cwd, os.environ.get("DOTFILES_SCRATCH_ROOT", "")):
        if candidate and os.path.isabs(candidate):
            real = os.path.realpath(candidate)
            # Never /, home, or an ancestor of home.
            if real != "/" and not _inside(home, real):
                roots.add(real)
    return sorted(roots)


def _check_file(flag: str, value: str | None, cwd: str, moved: bool) -> None:
    if not value:
        raise Refuse(f"`{flag}` has no file argument")
    if flag == "--attach":
        value = value.split("#", 1)[0]
    if value == "-":
        raise Refuse(
            f"`{flag} -` reads standard input, which a redirect can fill with any file"
        )
    if any(ch in value for ch in "$`*?[{"):
        raise Refuse(
            f"`{flag}` path {value!r} is expanded by the shell, so it cannot be checked"
        )
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        if moved or not cwd:
            raise Refuse(
                f"`{flag}` path {value!r} is relative after a directory change; use an absolute path"
            )
        path = os.path.join(cwd, path)
    real = os.path.realpath(path)
    if not any(_inside(real, root) for root in _allowed_roots(cwd)):
        raise Refuse(
            f"`{flag}` would publish {value!r}, which is outside the working directory, the temp directory "
            "and the scratch root; copy the text into a file there first"
        )


def _check_gh(args: list[str], cwd: str, moved: bool, via_xargs: bool) -> None:
    # Noun and verb: before the verb, only the group's persistent -R/--repo takes a value. After that,
    # every token is inspected and no value is skipped, because whether a flag takes a value differs
    # per verb (`-c` is a string on `pr close` but a boolean on `pr review`). The cost is a rare
    # false refusal, such as a title value that looks like a flag.
    positional: list[str] = []
    i = 0
    while i < len(args) and len(positional) < 2:
        tok = args[i]
        if tok in ("-R", "--repo"):
            i += 2
            continue
        if not tok.startswith("-"):
            positional.append(tok)
        i += 1
    if len(positional) < 2:
        return
    noun, verb = positional
    close = noun == "pr" and verb == "close"
    publish = (
        noun in ("issue", "pr") and verb in PUBLISH_VERBS
    ) or noun == "discussion"
    if not (close or publish):
        return
    what = f"`gh {noun} {verb}`"
    if via_xargs:
        raise Refuse(f"{what} fed by xargs can take extra flags from standard input")
    # A shell-expanded word could become any flag; only values of always-string flags are exempt.
    exempt = {"-R", "--repo", "-b", "--body", "-t", "--title"} | (
        {"-c", "--comment"} if close else set()
    )
    for k, tok in enumerate(args):
        if (
            ("$" in tok or "`" in tok)
            and not (k and args[k - 1] in exempt)
            and tok.partition("=")[0] not in exempt
        ):
            raise Refuse(f"{what} has a shell-expanded argument that could be a flag")

    if close:
        for tok in args:
            if tok == "--":
                break
            if tok.partition("=")[0] == "--delete-branch" or (
                tok.startswith("-") and not tok.startswith("--") and "d" in tok[1:]
            ):
                raise Refuse(
                    "`gh pr close` with `-d`/`--delete-branch` deletes a remote branch"
                )
        return

    for k, tok in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else None
        if tok == "--":
            break
        name, eq, val = tok.partition("=")
        if name in FILE_LONG:
            _check_file(name, val if eq else nxt, cwd, moved)
        elif tok.startswith("-") and not tok.startswith("--") and "F" in tok[1:]:
            rest = tok[1:].split("F", 1)[1]
            _check_file("-F", rest or nxt, cwd, moved)


def check(command: str, cwd: str, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise Refuse("command nests too deeply to check")
    if not GH_WORD.search(_squash(command)):
        return
    for inner in _substitutions(command):
        check(inner, cwd, depth + 1)
    if "$'" in command or '$"' in command:
        raise Refuse("ANSI-C or locale quoting in a gh command cannot be checked")
    try:
        tokens = _tokens(command)
    except ValueError as exc:
        raise Refuse(f"cannot parse the command ({exc})") from exc
    moved = False
    for argv in _simple_commands(tokens):
        argv, via_xargs = _strip(argv)
        if not argv:
            continue
        base = os.path.basename(argv[0].lstrip("`"))
        if base in ("cd", "pushd", "popd"):
            moved = True
        elif base in SHELLS:
            for k in range(1, len(argv) - 1):
                arg = argv[k]
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg:
                    check(argv[k + 1], cwd, depth + 1)
                    break
        elif base == "gh":
            _check_gh(argv[1:], cwd, moved, via_xargs)


def _deny(reason: str) -> dict:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"gh-flag-guard: {reason}.",
        }
    }


def decide(payload: dict) -> dict:
    tool_input = payload.get("tool_input") or {}
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return {}
    raw_cwd = payload.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) else os.getcwd()
    try:
        check(command, cwd)
    except Refuse as exc:
        return _deny(str(exc))
    return {}


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
        out = decide(payload if isinstance(payload, dict) else {})
    except Exception as exc:  # fail closed only for commands that mention gh
        out = (
            _deny(f"internal error ({type(exc).__name__}); refusing a gh command")
            if GH_WORD.search(_squash(raw))
            else {}
        )
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
