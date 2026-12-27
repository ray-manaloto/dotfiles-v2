#!/usr/bin/env python3
"""Antigravity PreToolUse guard that replaces the approval prompts of an unattended session (#1113, #1154).

Auto mode is agy's counterpart to Claude's auto-mode check. It can ask a person for approval, so unattended
sessions use Default (agentMode "") with toolPermission "always-proceed". The deny rules still apply alongside
this hook, which refuses what Claude denies, asks about or leaves to its check. It decides on parsed shell words
(the lexer of gh-flag-guard.py, loaded from the same directory), never on text patterns over the raw line:

* git: push, send-pack, http-push, subtree/lfs push and aliases, behind global options, wrappers and
  substitutions, and in code or scripts that are written out in the command;
* gh: only the commands on Claude's allow list (GH_ALLOWED), `gh api` reads and literal GraphQL queries,
  never GH_HOST, no computed program name that could be gh, and no command output in published text. The file
  flags of the publishing verbs belong to gh-flag-guard.py --harness agy;
* fnox: only the subcommands that print no secret (FNOX_ALLOWED); doppler run and secrets; the commands that
  Claude asks about;
* the paths that Claude's Read and Edit rules deny, in the path-like arguments of every tool and as words of a shell
  command, plus searches and copies of the folders that hold them.

It is a guard against an agent's ordinary mistakes, not a sandbox. It does not see: a script file, a decoder
piped into a shell, input for a running program (manage_task), text that code assembles at run time, a push
configured through GIT_EDITOR, core.editor or another git setting, a recursive search without a path, and
file names that a pipe supplies.
agy runs the tool when a hook crashes or times out, so every internal error is answered with a deny and the
time budget is far below the hook timeout. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import glob
import importlib.util
import json
import os
import re
import shlex
import signal
import sys
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote

TIME_BUDGET = 4  # seconds; the hook timeout in hooks.json is 10
MAX_DEPTH = 6
# File tools (current and retired names) and whether they write. They must name a path that can be checked.
FILE_TOOLS = {
    "read_file": False,
    "view_file": False,
    "write_file": True,
    "edit_file": True,
    "write_to_file": True,
    "replace_file_content": True,
    "multi_replace_file_content": True,
}
# Tools that print matches from every file below a folder.
SEARCH_TOOLS = {"grep_search", "code_search"}
WRITING_TOOL = re.compile(r"write|edit|replace|delete|move|create", re.I)
# Path, AbsolutePath, TargetFile, SearchPath, SearchDirectory, file_path, ... of any tool.
PATH_KEY = re.compile(
    r"(?:path|file|file_?name|dir|directory|folder|uri|url|source|src|destination|dest)s?$",
    re.I,
)

ANY = frozenset({"*"})
# Claude's gh allow list (settings-common.json), plus the reads `run watch` and `repo read-file`.
GH_ALLOWED: dict[str, frozenset[str]] = {
    "pr": frozenset(
        [
            "checkout",
            "checks",
            "close",
            "comment",
            "create",
            "diff",
            "edit",
            "list",
            "lock",
            "ready",
            "reopen",
            "review",
            "status",
            "unlock",
            "view",
        ]
    ),
    "repo": frozenset(
        ["gitignore", "license", "list", "read-dir", "read-file", "set-default", "view"]
    ),
    "issue": frozenset(
        [
            "close",
            "comment",
            "create",
            "edit",
            "list",
            "lock",
            "pin",
            "reopen",
            "status",
            "transfer",
            "unlock",
            "unpin",
            "view",
        ]
    ),
    "run": frozenset(["cancel", "delete", "list", "rerun", "view", "watch"]),
    "release": frozenset(["list", "verify", "verify-asset", "view"]),
    "workflow": frozenset(["list", "view"]),
    "auth": frozenset({"status"}),
    "config": frozenset({"list"}),
    "alias": frozenset({"list"}),
    "extension": frozenset({"list"}),
    "variable": frozenset({"get", "list"}),
    "gpg-key": frozenset({"list"}),
    "ssh-key": frozenset({"list"}),
    "gist": frozenset({"list", "view"}),
    "attestation": ANY,
    "browse": ANY,
    "cache": ANY,
    "co": ANY,
    "discussion": ANY,
    "label": ANY,
    "org": ANY,
    "project": ANY,
    "ruleset": ANY,
    "search": ANY,
    "status": ANY,
    "help": ANY,
    "version": ANY,
}
# Every gh command: after an unknown program, `gh` counts as a command only when one of these follows.
GH_COMMANDS = set(GH_ALLOWED) | set(
    [
        "accessibility",
        "actions-lock",
        "agent-task",
        "api",
        "codespace",
        "completion",
        "copilot",
        "event",
        "licenses",
        "preview",
        "secret",
        "skill",
        "stack",
    ]
)
# After a computed program name these words mean gh, even when the line does not mention it.
GH_NOUNS = set(
    [
        "api",
        "auth",
        "discussion",
        "gist",
        "issue",
        "pr",
        "release",
        "repo",
        "secret",
        "variable",
        "workflow",
    ]
)
# gh commands that publish no text of their own.
GH_SILENT_NOUNS = set(
    [
        "attestation",
        "browse",
        "cache",
        "co",
        "help",
        "ruleset",
        "run",
        "search",
        "status",
        "version",
        "workflow",
    ]
)
API_VALUE_SHORT = {
    "X": "--method",
    "H": "--header",
    "f": "--raw-field",
    "F": "--field",
    "p": "--preview",
    "q": "--jq",
    "t": "--template",
}
API_VALUE_LONG = set(API_VALUE_SHORT.values()) | {"--input", "--hostname", "--cache"}
API_BOOL_LONG = {
    "--include",
    "--paginate",
    "--slurp",
    "--silent",
    "--verbose",
    "--help",
}
GIT_VALUE_OPTS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
    "--attr-source",
}
GIT_PUSHES = {"push", "send-pack", "http-push"}
# git subcommands that run a command given to them: their later words are checked too.
GIT_RUNNERS = {"submodule", "bisect", "rebase", "filter-branch", "for-each-repo"}
KEYWORDS = {"{", "!", "if", "then", "do", "else", "elif", "while", "until", "time"}
# Commands whose words are data: a `git` or `gh` among them is not run.
DATA_COMMANDS = set(
    [
        "echo",
        "printf",
        "rg",
        "grep",
        "egrep",
        "fgrep",
        "ls",
        "cat",
        "which",
        "type",
        "whereis",
        "hash",
        "head",
        "tail",
        "wc",
        "jq",
        "test",
        "[",
        "[[",
        "for",
        "case",
        "select",
        "mkdir",
        "rm",
        "cp",
        "mv",
        "touch",
        "cd",
        "pushd",
        "stat",
        "file",
        "tree",
        "du",
        "apt",
        "apt-get",
        "brew",
        "pacman",
        "dnf",
    ]
)
MISE_DATA = set(
    [
        "use",
        "install",
        "i",
        "ls",
        "list",
        "which",
        "where",
        "latest",
        "registry",
        "upgrade",
        "up",
        "ls-remote",
        "search",
        "tool",
        "uninstall",
    ]
)
RUNNER_FLAGS = {"--cmd", "--command", "--exec", "--run", "-x", "-c"}
# Programs that run the command in their arguments, and the flags of theirs that take a value.
WRAPPERS = set(
    [
        "builtin",
        "caffeinate",
        "chronic",
        "command",
        "doas",
        "env",
        "exec",
        "ionice",
        "nice",
        "noglob",
        "nohup",
        "parallel",
        "setsid",
        "stdbuf",
        "strace",
        "sudo",
        "time",
        "timeout",
        "unbuffer",
        "xargs",
    ]
)
WRAPPER_VALUE_FLAGS = set(
    [
        "-C",
        "-I",
        "-L",
        "-P",
        "-S",
        "-a",
        "-c",
        "-d",
        "-e",
        "-g",
        "-k",
        "-n",
        "-o",
        "-s",
        "-u",
    ]
) | {
    "--chdir",
    "--group",
    "--signal",
    "--unset",
    "--user",
}
DECLARERS = {"export", "declare", "typeset", "readonly", "local", "env"}
WRITERS = set(
    [
        "cp",
        "mv",
        "rm",
        "tee",
        "ln",
        "install",
        "chmod",
        "chown",
        "truncate",
        "dd",
        "touch",
        "rsync",
        "unlink",
        "shred",
    ]
)
IN_PLACE = re.compile(r"-[a-zA-Z]*i|--in-place")
# Of these only the last path is written.
COPIERS = {"cp", "install", "rsync", "scp"}
# What may name a folder with secret files: it shows names, not contents.
FOLDER_READS = set(
    ["[", "[[", "cd", "du", "file", "ls", "mkdir", "pushd", "stat", "test", "tree"]
)
# These read everything below a folder: always, or with a recursive flag.
RECURSIVE = {"7z", "ag", "rg", "rsync", "scp", "tar", "zip"}
RECURSIVE_WITH_FLAG = {"cp", "egrep", "fgrep", "grep"}
RECURSIVE_FLAG = re.compile(
    r"-[a-zA-Z]*[rRa]|--(?:recursive|archive|dereference-recursive)$"
)
SEARCHERS = {"ag", "egrep", "fgrep", "grep", "rg"}
CHDIR_FLAGS = {"-C", "--chdir", "--directory"}
# fnox subcommands that print no secret value; None: any arguments, else the allowed next words.
FNOX_ALLOWED: dict[str, frozenset[str] | None] = {
    "audit": None,
    "c": None,
    "check": None,
    "completion": None,
    "config-files": None,
    "daemon": None,
    "doctor": None,
    "dr": None,
    "help": None,
    "lease": frozenset(["help", "list"]),
    "list": None,
    "ls": None,
    "profiles": None,
    "provider": frozenset(["", "help", "list", "ls", "t", "test"]),
    "proxy": frozenset(["help", "rules", "run"]),
    "scan": None,
    "secrets": None,
    "v": None,
    "version": None,
}
FNOX_REFUSED = set(
    [
        "activate",
        "deactivate",
        "delete",
        "edit",
        "env",
        "ex",
        "exec",
        "export",
        "files",
        "forward",
        "get",
        "git-credential",
        "hook-env",
        "im",
        "import",
        "init",
        "mcp",
        "plugin",
        "push",
        "reencrypt",
        "remove",
        "rename",
        "set",
        "sync",
        "tui",
        "x",
    ]
)
FNOX_VALUE_FLAGS = set(
    ["-c", "--config", "-P", "--profile", "--if-missing", "--write-profile"]
)
# Programs that a computed word may not turn out to be: their commands, and those that no other program has
# (empty: a computed word counts only when the line also names the program).
TOOLS: dict[str, tuple[set[str], set[str]]] = {
    "gh": (GH_COMMANDS, GH_NOUNS),
    "git": (GIT_PUSHES, set()),
    "fnox": (FNOX_REFUSED, set()),
    "doppler": ({"run", "secrets"}, set()),
}
CLAUDE_PLUGIN_CHANGES = set(
    [
        "install",
        "i",
        "uninstall",
        "remove",
        "update",
        "enable",
        "disable",
        "marketplace",
    ]
)
INTERPRETER = re.compile(
    r"^(?:python[\d.]*|pypy[\d.]*|perl|ruby|node|bun|deno|osascript|php|lua|[gmn]?awk)$"
)
RUNS_CODE = re.compile(
    r"subprocess|system|popen|exec|spawn|check_call|`|\|\s*\"|\"\s*\|", re.I
)
SECRET_PATH_TEXT = re.compile(
    r"\.config/(?:fnox/[^'\"\s]*age\b|agentsview/server-token)", re.I
)
SECRET_STORE_TEXT = re.compile(
    r"\bfnox\b.*\b(?:get|exec|export|ex|x|env|edit|tui|mcp|push|activate)\b"
    r"|\bdoppler\b.*\b(?:run|secrets)\b",
    re.S,
)
GIT_PUSH_TEXT = re.compile(r"\bgit\b.*\b(?:push|send-pack|http-push|alias)\b", re.S)
SEPARATOR_PREFIX = re.compile(r"(?:[;|()\n]|&&|&(?!>))+")
NAME_VALUE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$", re.S)
# Flags of the publishing gh commands whose value is public text, and variables that must never be in it.
TEXT_FLAG = re.compile(
    r"--(?:body|title|notes|description|comment|subject|readme)(?:=|$)|-[bcdnt]"
)
SECRET_NAME = re.compile(r"token|secret|passw|credential|api_?key|private_?key", re.I)
VARIABLE = re.compile(r"\$\{?[!#]?(\w+)")
BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
NO_PUSH = "agents ship with `dotfiles-sanctioned pr:ship`, never git push"


def _load_lexer() -> Any:
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "gh-flag-guard.py")
    spec = importlib.util.spec_from_file_location("gh_flag_guard", path)
    if spec is None or spec.loader is None:
        raise ImportError(path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Refuse(Exception):
    pass


class OutOfTime(BaseException):
    pass


# --- protected paths -------------------------------------------------------------------------------------


def _forms(path: str) -> set[str]:
    """The path as written and with links resolved, case-folded (macOS file systems ignore case)."""
    return {
        os.path.normpath(path).casefold(),
        os.path.realpath(path).casefold(),
    }


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _protected(path: str, writes: bool) -> str | None:
    """Why this path is off limits, or None. Mirrors Claude's Read(...) and Edit(...) rules."""
    home = os.path.expanduser("~")
    forms = _forms(path)
    for form in forms:
        for base in _forms(os.path.join(home, ".config/fnox")):
            if _under(form, base) and (
                form.endswith(".age") or form == base + "/age.txt"
            ):
                return "holds fnox secrets"
    if forms & _forms(os.path.join(home, ".config/fnox/age.txt")):
        return "holds fnox secrets"
    if forms & _forms(os.path.join(home, ".config/agentsview/server-token")):
        return "is the AgentsView token"
    if not writes:
        return None
    for rel in (
        ".local/share/dotfiles-v2/trusted",
        ".local/bin/dotfiles-sanctioned",
        ".claude/plugins",
    ):
        for base in _forms(os.path.join(home, rel)):
            if any(_under(form, base) for form in forms):
                return f"belongs to ~/{rel}, which agents never edit"
    return None


def _exposes(path: str, below: bool) -> str | None:
    """Why reading this folder shows a secret file, or None. below: the reader descends into subfolders."""
    home = os.path.expanduser("~")
    forms = _forms(path)
    for rel in (".config/fnox", ".config/agentsview"):
        for base in _forms(os.path.join(home, rel)):
            if any(
                f == base or (_under(f, base) and os.path.isdir(path)) for f in forms
            ):
                return "is a folder with secret files"
            if below and any(_under(base, f) for f in forms):
                return "contains folders with secret files; name a narrower folder"
    return None


def _resolve(raw: str, bases: list[str]) -> list[str]:
    """The absolute paths that the text can mean; empty when it is relative and no base folder is known."""
    texts = [raw]
    if raw.startswith("file://"):
        texts = [raw[len("file://") :], unquote(raw[len("file://") :])]
    out = []
    for text in map(os.path.expanduser, texts):
        out += [text] if os.path.isabs(text) else [os.path.join(b, text) for b in bases]
    return out


def _check_path(raw: str, bases: list[str], writes: bool) -> None:
    paths = _resolve(raw, bases)
    if not paths:  # still recognise the name of a protected file
        name = os.path.basename(raw).casefold()
        if name.endswith(".age") or name in ("age.txt", "server-token"):
            raise Refuse(f"{raw!r} is relative and the working directory is unknown")
    for path in paths:
        why = _protected(path, writes)
        if why:
            raise Refuse(f"{raw!r} {why}")


def _paths_in(args: Any, named: bool = False) -> Iterable[str]:
    """The strings under path-like keys, at any depth."""
    if isinstance(args, str):
        if named and args and ("://" not in args or args.startswith("file://")):
            yield args
    elif isinstance(args, dict):
        for key, value in args.items():
            yield from _paths_in(value, bool(PATH_KEY.search(str(key))))
    elif isinstance(args, list):
        for value in args:
            yield from _paths_in(value, named)


def _braces(text: str) -> list[str]:
    """The words that a brace expansion makes of the text, at most a few hundred."""
    out, todo = [], [text]
    while todo:
        if len(out) + len(todo) > 256:
            raise Refuse("a brace expansion is too large to check")
        item = todo.pop()
        m = BRACES.search(item)
        if m:
            todo += [
                item[: m.start()] + part + item[m.end() :]
                for part in m.group(1).split(",")
            ]
        else:
            out.append(item)
    return out


# --- shell commands --------------------------------------------------------------------------------------


class CommandCheck:
    def __init__(self, lexer: Any, cwd: str) -> None:
        self.lx = lexer
        # Every folder the command may be in: the working directory and the target of each `cd`.
        self.dirs = [cwd] if cwd else []
        # The folder it is in at this point, as far as known, and the one before (`cd -`).
        self.here = self.before = cwd
        # dirs and here to restore after a command with its own folder (`git -C x`).
        self.lent: tuple[list[str], str] | None = None
        home = os.path.expanduser("~")
        self.vars = {
            "HOME": home,
            "PWD": ".",
            "XDG_CONFIG_HOME": os.path.join(home, ".config"),
        }
        self.past: dict[str, list[str]] = {}  # every value that a variable had
        self.computed: set[str] = set()  # variables that hold command output
        self.whole = ""  # the complete command without quotes
        # Words read by `<`, `<<` and `<<<`; every other redirect writes. Nested commands add to it.
        self.reads: list[Any] = []

    def risky(self, text: str) -> bool:
        plain = self.lx._squash(text)
        return bool(
            GIT_PUSH_TEXT.search(plain)
            or SECRET_STORE_TEXT.search(plain)
            or self.lx._mentions_gh(text)
        )

    def check(self, command: str, depth: int = 0) -> None:
        if depth == 0:
            self.whole = self.lx._squash(command)
        if depth > MAX_DEPTH:
            raise Refuse("the command nests too deeply to check")
        folder = self.here, self.before
        self._check_lines(command, depth)
        if depth:  # a `cd` in a nested command does not move the outer one
            self.here, self.before = folder

    def _check_lines(self, command: str, depth: int) -> None:
        try:
            self._line(command, depth)
        except self.lx.LexError:
            if self.risky(command):
                raise Refuse("a git or gh command line cannot be parsed") from None
            for line in command.split("\n"):
                try:
                    self._line(line, depth)
                except self.lx.LexError:
                    continue

    def _items(self, command: str) -> list[Any]:
        """The lexer's items, with an operator such as `&&<` split into its separator and its redirect."""
        out: list[Any] = []
        for item in self.lx.lex(command):
            m = SEPARATOR_PREFIX.match(item) if isinstance(item, str) else None
            if m and m.end() < len(item):
                out.extend((m.group(0), item[m.end() :]))
            else:
                out.append(item)
        return out

    def _line(self, command: str, depth: int) -> None:
        items = self._items(command)
        self.reads += [
            item
            for op, item in zip(items, items[1:])
            if isinstance(op, str) and op in ("<", "<<", "<<<")
        ]
        gaps: dict[int, str] = {}  # the separators in front of a word, for `( ... )`
        gap = ""
        for item in items:
            if not isinstance(item, str):
                gaps[id(item)], gap = gap, ""
            elif set(item) <= set(";&|()\n"):
                gap += item
        shells: list[tuple[str, str]] = []
        checked: list[Any] = []
        for argv, targets, sep in self.lx._simple_commands(items):
            # In order: a substitution runs after the `cd` and the assignments in front of it.
            for w in [*argv, *targets]:
                for c in gaps[id(w)]:
                    if c == "(":
                        shells.append((self.here, self.before))
                    elif c == ")" and shells:  # a `cd` in a subshell ends with it
                        self.here, self.before = shells.pop()
                checked.append(w)
                for sub in w.subs:
                    self.check(sub, depth + 1)
            outer, self.lent = self.lent, None
            self._simple(argv, targets, sep in ("|", "|&"), command, depth)
            if self.lent is not None:
                self.dirs, self.here = self.lent
            self.lent = outer
        for item in items:
            if not isinstance(item, str) and not any(item is w for w in checked):
                for sub in item.subs:
                    self.check(sub, depth + 1)

    def _simple(
        self, argv: list[Any], targets: list[Any], piped: bool, line: str, depth: int
    ) -> None:
        words = list(argv)
        for t in targets:
            self._word_path(t, not any(t is r for r in self.reads))
        while words:
            assign = NAME_VALUE.match(words[0].text)
            if assign:
                self._assignment(assign.group(1), assign.group(2), words[0])
            elif words[0].text not in KEYWORDS:
                break
            words = words[1:]
        if not words:
            return
        names = [os.path.basename(w.text.lstrip("=")) for w in words]
        first = names[0]
        at = self._positions(names, words)
        for k in sorted(at):
            if words[k].dynamic and self._resolved(
                k, words, targets, piped, line, depth, True
            ):
                return
        self._word_paths(names, words, at)
        if first == "find":
            for k, n in enumerate(names):
                if n in ("-exec", "-execdir", "-ok", "-okdir"):
                    self._simple(words[k + 1 :], [], False, line, depth)
            return
        if first == "alias":
            for w in words[1:]:
                if self.risky(w.text):
                    raise Refuse("a shell alias for git or gh hides the command")
            return
        if first == "trap":
            for w in words[1:]:
                self.check(w.text, depth + 1)
            return
        self._declared(first, words)
        if first in DATA_COMMANDS or (
            len(names) > 1
            and (
                (first == "command" and names[1] in ("-v", "-V"))
                or (first == "mise" and names[1] in MISE_DATA)
            )
        ):
            return
        for k, w in enumerate(words):  # behind a runner that WRAPPERS does not list
            if (
                w.dynamic
                and k not in at
                and self._resolved(k, words, targets, piped, line, depth, False)
            ):
                return
        self._asked(names, words)
        self._runners(names, words, targets, piped, line, depth, at)
        for idx, name in enumerate(names):
            if words[idx].dynamic:
                continue
            via_xargs = "xargs" in names[:idx]
            rest = words[idx + 1 :]
            if name in ("git-push", "git-send-pack", "git-http-push"):
                raise Refuse(NO_PUSH)
            if name == "git":
                if self._git(rest, via_xargs, depth):
                    continue
            elif name == "gh":
                if idx not in at and not self._names_command(rest, GH_COMMANDS):
                    continue  # an argument that happens to be called gh
                if any(w.text.startswith("GH_HOST=") for w in words[:idx]):
                    raise Refuse("GH_HOST sends gh to another host")
                self._gh(rest, via_xargs)
            elif name == "fnox":
                if idx in at or self._names_command(rest, FNOX_REFUSED | {"list"}):
                    self._fnox(rest)
            elif name == "doppler":
                if any(w.text in ("run", "secrets") for w in rest):
                    raise Refuse("agents never read Doppler values")
            else:
                continue
            if idx == 0 and name != "fnox":
                break  # the later words are its arguments

    # -- pieces --

    @staticmethod
    def _positions(names: list[str], words: list[Any]) -> set[int]:
        """Where the command word is: the first word, or the word that a known wrapper runs."""
        at: set[int] = set()
        k = 0
        while k < len(names):
            if names[k] == "mise" and names[k + 1 : k + 2] in (["exec"], ["x"]):
                if "--" not in names[k:]:
                    return at
                k = names.index("--", k) + 1
                continue
            at.add(k)
            if names[k] not in WRAPPERS or words[k].dynamic:
                return at
            k += 1
            while k < len(names):
                text = words[k].text
                if text in WRAPPER_VALUE_FLAGS:
                    at.add(k + 1)  # the value, or the command when the flag has none
                    k += 2
                elif (
                    text.startswith("-")
                    or NAME_VALUE.match(text)
                    or re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", text)
                ):
                    k += 1
                else:
                    break
        return {i for i in at if i < len(names)}

    @staticmethod
    def _names_command(rest: list[Any], commands: set[str]) -> bool:
        """Does the first word after the options name one of these commands?"""
        texts = [w.text for w in rest]
        while texts and texts[0].startswith("-"):
            takes_value = texts[0] in ("-R", "--repo") or texts[0] in FNOX_VALUE_FLAGS
            texts = texts[2:] if takes_value else texts[1:]
        return bool(texts) and texts[0] in commands

    def _values(self, word: Any) -> list[str]:
        """What the word can stand for with the values that this command line gave its variables."""
        out = [self._expand(word.text)]
        for name in dict.fromkeys(VARIABLE.findall(word.text)):
            now = self.vars.get(name)
            for value in self.past.get(name, []):
                self.vars[name] = value
                out.append(self._expand(word.text))
            if now is not None:
                self.vars[name] = now
        return list(dict.fromkeys(out))

    def _resolved(
        self,
        k: int,
        words: list[Any],
        targets: list[Any],
        piped: bool,
        line: str,
        depth: int,
        runs: bool,
    ) -> bool:
        """Check a word that the shell computes. True when its values are known and were checked instead."""
        known = 0
        values = self._values(words[k])
        for value in values:
            if words[k].globby or re.search(r"[$`]", value):
                self._computed(k, value, words, line, runs)
                continue
            parts = value.split()
            if runs or (parts and os.path.basename(parts[0]) in TOOLS):
                new = [self.lx.Word(p) for p in parts]
                self._simple(
                    [*words[:k], *new, *words[k + 1 :]], targets, piped, line, depth
                )
                known += 1
        return known == len(values)

    def _computed(
        self, k: int, value: str, words: list[Any], line: str, runs: bool
    ) -> None:
        """A word such as `$GH` or `$(which gh)` whose value is unknown. runs: it stands where a command does."""
        rest = words[k + 1 :]
        if runs and (
            any(os.path.basename(w.text) in GIT_PUSHES for w in rest)
            or GIT_PUSH_TEXT.search(line)
        ):
            raise Refuse("a computed command could run git push")
        text = value
        for body in words[k].subs:
            text = text.replace(f"$({body})", "").replace(f"`{body}`", "")
        while re.search(r"\$\([^()]*\)|`[^`]*`", text):
            text = re.sub(r"\$\([^()]*\)|`[^`]*`", "", text)
        text = re.sub(r"\$\{[^}]*\}|\$[A-Za-z_0-9@*#?$!-]*|[{}\[\],*?]", "", text)
        letters = set(os.path.basename(text.lstrip("=")))
        for tool, (commands, distinct) in TOOLS.items():
            if not letters <= set(tool):
                continue
            mention = re.compile(rf"(?:(?<![\w.-])|(?<=:-)){tool}(?![\w./-])")
            named = mention.search(self.lx._squash(value))
            if named:
                could = runs or self._names_command(rest, commands)
            else:
                could = (
                    runs
                    and self._names_command(rest, distinct or commands)
                    and bool(distinct or mention.search(self.whole))
                )
            if could:
                raise Refuse(
                    f"the computed command {words[k].text!r} could be {tool}; write the program name literally"
                )

    @staticmethod
    def _outside(word: Any) -> str:
        """The word's text without its command substitutions."""
        text = word.text
        for body in word.subs:
            text = text.replace(f"$({body})", "").replace(f"`{body}`", "")
        return text

    def _expand(self, text: str) -> str:
        """The text with HOME and the variables that this command line assigned."""
        return re.sub(
            r"\$(?:\{(\w+)\}|(\w+))",
            lambda m: self.vars.get(m.group(1) or m.group(2), m.group(0)),
            text,
        )

    def _secret_variable(self, text: str) -> bool:
        """Does the text use a variable that holds command output or, by its name, a secret?"""
        return any(
            name in self.computed or SECRET_NAME.search(name)
            for name in VARIABLE.findall(text)
        )

    def _enter(self, text: str) -> None:
        text = self._expand(text)
        new = map(os.path.normpath, _resolve(text, self.dirs))
        self.dirs = list(dict.fromkeys([*self.dirs, *new]))
        self.before = self.here
        now = _resolve(text, [self.here] if self.here else [])
        known = now and not re.search(r"[$`]", text)
        self.here = os.path.normpath(now[0]) if known else ""
        if len(self.dirs) > 512:
            raise Refuse("the command changes the folder too often to check")

    def _word_paths(self, names: list[str], words: list[Any], at: set[int]) -> None:
        """Check every word as a path that the command reads or writes."""
        acts = {names[k] for k in at}
        plain = [
            k
            for k, w in enumerate(words)
            if k > max(at, default=0) and not w.text.startswith("-")
        ]
        flags = [w.text for w in words if w.text.startswith("-")]
        in_place = any(IN_PLACE.match(f) for f in flags)
        writes = bool(acts & WRITERS) or (bool(acts & {"sed", "perl"}) and in_place)
        below = bool(acts & RECURSIVE) or (
            bool(acts & RECURSIVE_WITH_FLAG)
            and any(RECURSIVE_FLAG.match(f) for f in flags)
        )
        target = -1
        if acts & COPIERS and plain:
            target = plain[-1]
        if acts & {"cp", "install"}:
            for k, w in enumerate(words):
                m = re.match(r"(?:--t[a-z-]*|-[a-zA-Z]*t)(=?.*)", w.text, re.S)
                if m:  # the folder in the flag itself or in the next word
                    target = k if m.group(1) else k + 1
        pattern = -1
        if acts & SEARCHERS and plain and not any(f[:2] == "-e" for f in flags):
            pattern = plain[0]
        if names[0] == "find" and any(n.startswith(("-exec", "-ok")) for n in names):
            below = True  # it hands every file below the folder to a command
        if "popd" in acts or (acts & {"cd", "pushd"} and "-" in flags):
            self.here, self.before = self.before, self.here
        elif acts & {"cd", "pushd"}:
            self._enter(words[plain[0]].text if plain else "~")
        chdirs = {k + 1 for k, w in enumerate(words) if w.text in CHDIR_FLAGS}
        if chdirs and self.lent is None:
            self.lent = self.dirs, self.here
        for k in sorted(chdirs):
            if k < len(words):
                self._enter(words[k].text)
        for k, w in enumerate(words):
            if k in at and k != 0 and names[k] in WRAPPERS:
                continue
            if k == 0:
                continue
            word_writes = writes and target in (-1, k)
            for text in self._word_path(w, word_writes):
                if k in chdirs or k in (target, pattern) or acts & FOLDER_READS:
                    continue
                for path in _resolve(text, [self.here] if self.here else []):
                    why = _exposes(path, below)
                    if why:
                        raise Refuse(f"{text!r} {why}")

    def _word_path(self, word: Any, writes: bool) -> list[str]:
        """Refuse a protected path; return the texts of the word that can be paths."""
        text = self._expand(word.text)
        if not text or len(text) > 4096 or "\n" in text or "\0" in text:
            return []
        candidates = [] if text.startswith("-") else [text.lstrip("@")]
        name, eq, value = text.partition("=")
        if eq:  # --file=x, if=x, form=@x
            candidates.append(value.lstrip("@<"))
        attached = re.match(r"-[a-zA-Z]+([/~].*)", text)
        if attached:
            candidates.append(attached.group(1))
        if word.globby:
            candidates = [b for c in candidates for b in _braces(c)]
            home = os.path.expanduser("~")
            roots = tuple(home + d for d in ("/.config/", "/.local/"))
            for c in list(candidates):
                for full in map(os.path.normpath, _resolve(c, self.dirs or ["/"])):
                    if full.startswith(roots):
                        candidates.extend(glob.glob(full))
        for c in candidates:
            # dd names its output `of=`; the other words of a writer count as written.
            _check_path(c, self.dirs, writes and not (eq and name == "if"))
        return [c for c in candidates if c]

    def _assignment(self, name: str, value: str, word: Any) -> None:
        if word.subs or (word.dynamic and self._secret_variable(value)):
            self.computed.add(name)
        text = os.path.expanduser(self._expand(value[:4097]))
        if len(text) <= 4096:
            self.vars[name] = text
            self.past.setdefault(name, []).append(text)
        else:
            self.vars.pop(name, None)
        if name == "GH_HOST":
            raise Refuse("GH_HOST sends gh to another host")
        if name.startswith("GIT_CONFIG_") and (
            name == "GIT_CONFIG_PARAMETERS" or "alias." in value.lower()
        ):
            raise Refuse("git configuration from the environment can define an alias")

    def _declared(self, first: str, words: list[Any]) -> None:
        if first not in DECLARERS:
            return
        for w in words[1:]:
            m = NAME_VALUE.match(w.text)
            if m:
                self._assignment(m.group(1), m.group(2), w)

    def _asked(self, names: list[str], words: list[Any]) -> None:
        """Commands that Claude asks about. Nobody answers here, so they are refused."""
        texts = [w.text for w in words]
        if "mise" in names or "dotfiles-sanctioned" in names:
            if ":::" in texts:
                raise Refuse("`:::` starts a second mise task that no rule has checked")
            if "container:sync" in texts:
                rest = texts[texts.index("container:sync") + 1 :]
                for k, t in enumerate(rest):
                    flag, eq, _ = t.partition("=")
                    if flag in ("--host", "--project", "--ref") or (
                        flag == "--target" and (eq or rest[k + 1 : k + 2] != ["pc"])
                    ):
                        raise Refuse(
                            "agents sync containers only with `--target pc --sha <sha>`"
                        )
        if "claude" in names:
            rest = [t for t in texts[names.index("claude") + 1 :] if t[:1] != "-"]
            if (
                rest[:1] in (["plugin"], ["plugins"])
                and CLAUDE_PLUGIN_CHANGES & set(rest[1:2])
            ) or rest[:2] == ["mcp", "add"]:
                raise Refuse("the owner decides on Claude plugins and MCP servers")

    def _runners(
        self,
        names: list[str],
        words: list[Any],
        targets: list[Any],
        piped: bool,
        line: str,
        depth: int,
        at: set[int],
    ) -> None:
        """Command strings handed to a shell, an interpreter or another program."""
        if names[0] in ("git", "gh"):
            return
        shells = self.lx.SHELLS | {"mksh"}
        for k, name in enumerate(names):
            rest = words[k + 1 :]
            if words[k].dynamic:
                continue
            if name == "env":
                self._env(rest)
            elif name == "eval":
                if any(w.dynamic for w in rest) and self.risky(line):
                    raise Refuse("eval of a computed word could run git or gh")
                self.check(" ".join(w.text for w in rest), depth + 1)
            elif name in shells:
                self._shell(rest, targets, piped or "xargs" in names[:k], line, depth)
            elif name in (".", "source") and k in at:
                self._script_input(rest, targets, piped, line, depth)
            elif name in self.lx.STRING_RUNNERS or name == "parallel":
                for w in rest:
                    if re.search(r"\s", w.text):
                        self.check(w.text, depth + 1)
            elif name in ("herdr-app", "hc"):
                self._herdr(name, rest, depth)
            elif INTERPRETER.match(name):
                code = [w.text for w in [*targets, *rest]]
                if piped and all(w.text.startswith("-") for w in rest):
                    code.append(line)  # the program comes from the pipe
                if any(RUNS_CODE.search(c) and self.risky(c) for c in code):
                    raise Refuse(
                        f"`{name}` code that runs git, gh or fnox cannot be checked"
                    )
                if any(
                    re.search(r"[\s(]", c) and SECRET_PATH_TEXT.search(c) for c in code
                ):
                    raise Refuse(f"`{name}` code names a secret file")
        if any(n in shells or n in ("claude", "codex", "agy") for n in names):
            return
        for i, w in enumerate(words[1:], 1):
            flag, eq, value = w.text.partition("=")
            if words[i - 1].text in RUNNER_FLAGS and re.search(r"\s", w.text):
                self.check(w.text, depth + 1)
            elif eq and flag in RUNNER_FLAGS:
                self.check(value, depth + 1)

    def _env(self, rest: list[Any]) -> None:
        takes_value = False
        for w in rest:
            if takes_value:
                takes_value = False
            elif w.text.startswith("--split-string") or re.match(
                r"-[a-zA-Z]*S", w.text
            ):
                raise Refuse("`env -S` hides the command it runs")
            elif w.text.startswith("-"):
                takes_value = w.text in ("-u", "--unset", "-C", "--chdir", "-P")
            elif not NAME_VALUE.match(w.text):
                return

    def _shell(
        self, rest: list[Any], targets: list[Any], fed: bool, line: str, depth: int
    ) -> None:
        for k, w in enumerate(rest):
            if re.match(r"-[a-zA-Z]*c", w.text):
                for script in [x for x in rest[k + 1 :] if x.text != "--"][:1]:
                    if (script.dynamic or fed) and self.risky(line):
                        raise Refuse(
                            "a shell script built from other input could run git or gh"
                        )
                    self.check(script.text, depth + 1)
                return
        self._script_input(rest, targets, fed, line, depth)

    def _script_input(
        self, rest: list[Any], targets: list[Any], fed: bool, line: str, depth: int
    ) -> None:
        """A script from a here-document, a here-string, a pipe or `<(...)`."""
        for t in targets:
            self.check(t.text, depth + 1)
        fed = fed or any(w.subs and "/dev/fd/X" in w.text for w in [*rest, *targets])
        if fed and self.risky(line):
            raise Refuse(
                "a shell reading its script from a pipe or `<(...)` could run git, gh or fnox"
            )

    def _herdr(self, name: str, rest: list[Any], depth: int) -> None:
        for w in rest:
            if name == "herdr-app" and "--no-verify" in w.text:
                raise Refuse("--no-verify skips the checks")
            if name == "herdr-app" and GIT_PUSH_TEXT.search(w.text):
                raise Refuse("a tab must not run git push")
            if w.text.lstrip().startswith("["):
                try:
                    argv = json.loads(w.text)
                except ValueError:
                    raise Refuse("the tab's command list cannot be parsed") from None
                self.check(" ".join(shlex.quote(str(a)) for a in argv), depth + 1)

    def _fnox(self, rest: list[Any]) -> None:
        i = 0
        while i < len(rest) and rest[i].text.startswith("-"):
            if rest[i].text == "--":
                return  # `mise exec fnox -- ...`: this word named a tool
            i += 2 if rest[i].text in FNOX_VALUE_FLAGS else 1
        if i >= len(rest):
            return  # --help, --version
        name, texts = rest[i].text, [w.text for w in rest[i + 1 :]]
        if "--" in texts:
            texts = texts[: texts.index("--")]
        if rest[i].dynamic or name not in FNOX_ALLOWED:
            raise Refuse(
                f"`fnox {name}` can print or change secrets; use `fnox proxy run -- <command>`"
            )
        allowed = FNOX_ALLOWED[name]
        action = next((t for t in texts if not t.startswith("-")), "")
        if allowed is not None and action not in allowed:
            raise Refuse(f"`fnox {name} {action}` can create or change credentials")
        if name in ("list", "ls", "secrets") and any(
            t.startswith("--v") or re.match(r"-[a-zA-Z]*V", t) for t in texts
        ):
            raise Refuse("agents never print fnox secrets")

    def _git(self, rest: list[Any], via_xargs: bool, depth: int) -> bool:
        """Refuse a push. True when later words of the command are commands themselves."""
        if rest and rest[0].text == "--":
            return True  # `mise exec git -- ...`: this word named a tool
        i = 0
        while i < len(rest) and rest[i].text.startswith("-"):
            opt, eq, value = rest[i].text.partition("=")
            if opt in GIT_VALUE_OPTS and not eq:
                i += 1
                value = rest[i].text if i < len(rest) else ""
            if opt == "--config-env" or opt.startswith("-c"):
                key = (value if opt in ("-c", "--config-env") else opt[2:]).lower()
                if key.startswith(("alias.", "include", "$", "`")):
                    raise Refuse("a git option that defines an alias could run a push")
            i += 1
        if i >= len(rest):
            if via_xargs:
                raise Refuse(
                    "xargs supplies the git subcommand, so it cannot be checked"
                )
            return False
        sub, args = rest[i], rest[i + 1 :]
        if sub.dynamic or (via_xargs and not re.match(r"^[a-z][a-z-]*$", sub.text)):
            raise Refuse("the git subcommand is computed, so it cannot be checked")
        texts = [a.text for a in args]
        if sub.text in GIT_PUSHES or (
            sub.text in ("subtree", "lfs")
            and ("push" in texts or any(a.dynamic for a in args[:1]))
        ):
            raise Refuse(NO_PUSH)
        if sub.text == "config" and any("alias." in t.lower() for t in texts):
            raise Refuse("a git alias could hide git push")
        if sub.text in GIT_RUNNERS:
            for t in texts:
                self.check(
                    t.partition("=")[2] if t.startswith("--exec=") else t, depth + 1
                )
            if sub.text == "for-each-repo" and GIT_PUSHES & set(texts):
                raise Refuse(NO_PUSH)
            return True
        return False

    def _gh(self, rest: list[Any], via_xargs: bool) -> None:
        if rest and rest[0].text in ("--", "git", "gh"):
            return  # a tool name in front of the real command, which is checked on its own
        self._gh_published(rest, via_xargs)
        found: list[Any] = []
        i = 0
        while i < len(rest) and len(found) < 2:
            w = rest[i]
            i += 1
            if w.dynamic:
                raise Refuse("the gh subcommand is computed, so it cannot be checked")
            if w.text in ("-R", "--repo"):
                i += 1
                continue
            if w.text.startswith(("--repo=", "-R")):
                continue
            if w.text in ("--help", "-h", "--version"):
                return
            if w.text.startswith("-"):
                raise Refuse(
                    "put gh flags after the subcommand, so that it can be checked"
                )
            found.append(w)
            if len(found) == 1 and w.text == "api":
                self._gh_api(rest[i:], via_xargs)
                return
            if len(found) == 1 and GH_ALLOWED.get(w.text) == ANY:
                return
        if found and found[0].text not in GH_ALLOWED:
            raise Refuse(
                f"`gh {found[0].text}` is not a gh command that agents may run"
            )
        if len(found) < 2:
            if via_xargs:
                raise Refuse(
                    "xargs supplies the gh subcommand, so it cannot be checked"
                )
            return
        noun, verb = found[0].text, found[1].text
        if verb not in GH_ALLOWED[noun]:
            raise Refuse(f"`gh {noun} {verb}` is not a gh command that agents may run")
        if (noun, verb) == ("pr", "close"):
            for w in rest[i:]:
                if (
                    w.unquoted_expand
                    or w.text.startswith("--delete-branch")
                    or re.match(r"-[^-c]*d", w.text)
                ):
                    raise Refuse("`gh pr close` must not delete the remote branch")
        if noun == "auth":
            for w in rest[i:]:
                if (
                    w.dynamic
                    or w.text.startswith("--show-token")
                    or re.match(r"-[^-h]*t", w.text)
                ):
                    raise Refuse("`gh auth status` must not print the token")

    def _gh_published(self, rest: list[Any], via_xargs: bool) -> None:
        """Command output in a title, body or comment would publish any file or the environment."""
        plain: list[str] = []
        i = 0
        while i < len(rest) and len(plain) < 2:
            if rest[i].text in ("-R", "--repo"):
                i += 1
            elif not rest[i].text.startswith("-"):
                plain.append(rest[i].text)
            i += 1
        noun, verb = [*plain, "", ""][:2]
        if (
            noun not in GH_COMMANDS - GH_SILENT_NOUNS - {"api"}
            or verb in self.lx.READ_ONLY_VERBS
        ):
            return
        if via_xargs:
            raise Refuse(f"xargs supplies text for `gh {noun} {verb}`")
        for before, w in zip([None, *rest], rest):
            in_text = TEXT_FLAG.match(w.text) or (
                before is not None and TEXT_FLAG.fullmatch(before.text)
            )
            if in_text and w.dynamic and self._secret_variable(self._outside(w)):
                raise Refuse(
                    f"`gh {noun} {verb}` would publish a variable with command output or a secret; write the text to "
                    "a file, read it, and use --body-file"
                )
            if not all(self._literal_heredoc(body) for body in w.subs):
                raise Refuse(
                    f"`gh {noun} {verb}` would publish the output of a command; write the text to a file, read it, "
                    "and use --body-file"
                )

    def _literal_heredoc(self, body: str) -> bool:
        """Is the substitution only `cat <<'EOF' ... EOF`, whose text stands in the command itself?"""
        items = self._items(body)
        while items and items[-1] == "\n":
            items.pop()
        # The lexer reports the operator and the delimiter, then the body as a second `<<`.
        if len(items) != 5 or [items[1], items[3]] != ["<<", "<<"]:
            return False
        program, delimiter, text = items[0], items[2], items[4]
        if any(isinstance(x, str) for x in (program, delimiter, text)):
            return False
        return program.text == "cat" and (
            delimiter.quoted or not re.search(r"[$`]", text.text)
        )

    def _gh_api(self, args: list[Any], via_xargs: bool) -> None:
        if via_xargs:
            raise Refuse("xargs can add flags to `gh api`, so it cannot be checked")
        # (name, value, the shell expands something in the value)
        flags: list[tuple[str, str, bool]] = []
        endpoints: list[Any] = []
        i = 0
        while i < len(args):
            w = args[i]
            i += 1
            self._one_word(w)
            if w.dynamic and w.text[:1] in "$`*?[{~":
                raise Refuse(
                    f"`gh api` with {w.text!r}, which could become a flag; start the argument with literal text"
                )
            if w.text == "--":
                endpoints.extend(args[i:])
                break
            if not w.text.startswith("-") or w.text == "-":
                endpoints.append(w)
                continue
            name, eq, value = w.text.partition("=")
            dynamic = w.dynamic
            if not w.text.startswith("--"):
                name = ""
                for k, c in enumerate(w.text[1:], 2):
                    if c in API_VALUE_SHORT:
                        name = API_VALUE_SHORT[c]
                        eq = w.text[k:]
                        value = eq[1:] if eq.startswith("=") else eq
                        break
                    if c not in "ih":
                        raise Refuse(f"`gh api` has the unknown flag {w.text!r}")
                if not name:
                    continue
            elif name in API_BOOL_LONG:
                continue
            elif name not in API_VALUE_LONG:
                raise Refuse(f"`gh api` has the unknown flag {name!r}")
            if not eq:
                if i >= len(args):
                    raise Refuse(f"`gh api` flag {name} has no value")
                self._one_word(args[i])
                value, dynamic = args[i].text, args[i].dynamic
                i += 1
            flags.append((name, value, dynamic))
        self._gh_api_verdict(flags, endpoints)

    @staticmethod
    def _one_word(word: Any) -> None:
        if word.unquoted_expand:
            raise Refuse(
                f"`gh api` with the unquoted expansion {word.text!r}, which can add flags; put it in double quotes"
            )

    @staticmethod
    def _gh_api_verdict(
        flags: list[tuple[str, str, bool]], endpoints: list[Any]
    ) -> None:
        reads_only = False
        fields: list[tuple[str, str, bool]] = []
        for name, value, dynamic in flags:
            if name in ("--hostname", "--header"):
                raise Refuse(f"`gh api {name}` can change the host or the request")
            if name == "--input":
                raise Refuse("`gh api --input` sends a file")
            if name == "--method":
                if dynamic or value.upper() not in ("GET", "HEAD"):
                    raise Refuse("`gh api` may only read")
                reads_only = True
            if name in ("--field", "--raw-field"):
                key, _, content = value.partition("=")
                if name == "--field" and (
                    content.startswith("@") or (dynamic and content[:1] in "$`")
                ):
                    raise Refuse("a `gh api --field` value that can send a file")
                if "$" in key or "`" in key:
                    raise Refuse("a `gh api` field with a computed name")
                fields.append((key, content, dynamic))
        for e in endpoints:
            if "://" in e.text and not e.text.startswith("https://api.github.com/"):
                raise Refuse("`gh api` with another host")
        if not fields or reads_only:
            return
        if [e.text for e in endpoints] != ["graphql"]:
            raise Refuse(
                "`gh api` with a field sends a POST; add `--method GET` to read, "
                "or use `dotfiles-sanctioned gh:reply` for a comment"
            )
        queries = [f for f in fields if f[0] == "query"]
        if len(queries) != 1 or queries[0][2]:
            raise Refuse("`gh api graphql` needs exactly one literal query")
        if _graphql_writes(queries[0][1]):
            raise Refuse("`gh api graphql` may only run a query, not a mutation")


def _graphql_writes(query: str) -> bool:
    """Does the document define anything but queries and fragments, or not parse?"""
    text = re.sub(
        r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n])*"|#[^\n\r]*',
        lambda m: " " if m.group(0).startswith("#") else '""',
        query,
    )
    depth = 0
    outside = []
    for c in text:
        if c in "{(":
            depth += 1
        elif c in "})":
            depth -= 1
            if depth < 0:
                return True
            outside.append(" ")
        elif depth == 0:
            outside.append(c)
    words = re.findall(r"\w+", "".join(outside))
    return depth != 0 or "mutation" in words or "subscription" in words


# --- hook entry ------------------------------------------------------------------------------------------


def decide(payload: Any) -> None:
    """Return to allow the tool call, raise Refuse to deny it."""
    if not isinstance(payload, dict):
        raise Refuse("the hook payload is not a JSON object")
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        raise Refuse("the hook payload has no tool call")
    args = call.get("args")
    tool = call.get("name")
    raw_cwd = payload.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) else ""
    if not isinstance(tool, str):
        raise Refuse("the hook payload names no tool")
    if tool != "run_command":
        roots = payload.get("workspacePaths")
        bases = [cwd] if cwd else []
        if isinstance(roots, list):
            bases += [r for r in roots if isinstance(r, str) and r]
        paths = list(_paths_in(args))
        if not paths and (tool in FILE_TOOLS or tool in SEARCH_TOOLS):
            raise Refuse(f"{tool} names no path that can be checked")
        for p in paths:
            resolved = _resolve(p, bases)
            if (tool in FILE_TOOLS or tool in SEARCH_TOOLS) and not resolved:
                raise Refuse(f"{p!r} is relative and the working directory is unknown")
            _check_path(p, bases, FILE_TOOLS.get(tool, bool(WRITING_TOOL.search(tool))))
            if tool in SEARCH_TOOLS:
                for path in resolved:
                    why = _exposes(path, True)
                    if why:
                        raise Refuse(f"{p!r} {why}")
        return
    command = args.get("CommandLine") if isinstance(args, dict) else None
    if not isinstance(command, str):
        raise Refuse("run_command has no command line")
    # These repair a broken installation (a missing lexer), so they need no lexer.
    if re.fullmatch(r"mise (?:install|doctor|dot apply)", command.strip()):
        return
    lexer = _load_lexer()
    CommandCheck(lexer, lexer.agy_cwd(payload)).check(command)


def _out_of_time(signum: int, frame: object) -> None:
    raise OutOfTime


def main() -> int:
    reason = ""
    try:
        signal.signal(signal.SIGALRM, _out_of_time)
        signal.alarm(TIME_BUDGET)
        decide(json.loads(sys.stdin.buffer.read().decode("utf-8", "replace")))
        signal.alarm(0)
    except Refuse as exc:
        reason = str(exc)
    except OutOfTime:
        reason = "the check ran out of time"
    except BaseException as exc:  # agy runs the tool when a hook crashes
        reason = f"internal error ({type(exc).__name__})"
    signal.alarm(0)
    out = (
        {"decision": "deny", "reason": f"agy-autonomy-guard: {reason}."}
        if reason
        else {"decision": "allow"}
    )
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
