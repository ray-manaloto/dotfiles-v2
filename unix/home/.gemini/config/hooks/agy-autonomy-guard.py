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
* fnox and doppler: only the subcommands that print no secret; no `git credential`; the commands that Claude
  asks about or leaves to its check, such as `container:up` and a launcher task from the caller's worktree;
* the paths that Claude's Read and Edit rules deny, and the hooks and settings of agy itself, in the path-like
  arguments of every tool and in every word of a shell command. A program may touch a protected path, or a folder
  above one, only when a list below says that it merely shows names or reads. Every program that is on no list
  counts as a writer. A word that the shell computes is compared as a pattern.

It is a guard against an agent's ordinary mistakes, not a sandbox. It does not see: what a script file, a mise task
or a running program (manage_task) does, a decoder piped into a shell, text that code assembles at run time, a push
configured through GIT_EDITOR, core.editor or another git setting, a bare `"$F"` whose value is unknown, and file
names that a pipe supplies, except those of find, fd and the search programs. In interpreter code it follows only
paths that are written out, also through a variable that one line stores.
agy runs the tool when a hook crashes or times out, so every internal error is answered with a deny and the
time budget is far below the hook timeout. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import copy
import fnmatch
import functools
import glob
import importlib.util
import itertools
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

ANY_VERB = frozenset({"*"})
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
    # Claude's list opens these nouns completely. Here each verb is named, because nothing asks before a delete.
    "attestation": frozenset({"download", "trusted-root", "verify"}),
    "browse": ANY_VERB,
    "cache": frozenset({"list"}),
    "co": ANY_VERB,
    "discussion": frozenset({"comment", "create", "edit", "list", "view"}),
    "label": frozenset({"clone", "create", "edit", "list"}),
    "org": frozenset({"list"}),
    "project": frozenset(
        [
            "create",
            "edit",
            "field-create",
            "field-list",
            "item-add",
            "item-archive",
            "item-create",
            "item-edit",
            "item-list",
            "link",
            "list",
            "view",
        ]
    ),
    "ruleset": frozenset({"check", "list", "view"}),
    "search": ANY_VERB,
    "status": ANY_VERB,
    "help": ANY_VERB,
    "version": ANY_VERB,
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
# The flags above that take no value in one of the wrappers.
WRAPPER_SWITCHES = {
    "caffeinate": {"-d", "-s", "-u"},
    "chronic": {"-e"},
    "doas": {"-L", "-n", "-s"},
    "exec": {"-c"},
    "parallel": {"-k", "-u"},
    "setsid": {"-c"},
    "strace": {"-C", "-c", "-d", "-k", "-n"},
    "sudo": {"-P", "-S", "-e", "-k", "-n", "-s"},
    "time": {"-a"},
    "xargs": {"-e", "-o"},
}
DECLARERS = {"export", "declare", "typeset", "readonly", "local", "env"}
# What a command may do with a path in its arguments. A program that no list below names is UNKNOWN, and UNKNOWN is
# refused everywhere near a protected path; so a new program can only be refused too often, never too rarely.
NAMES: frozenset[str] = frozenset()  # shows or uses the name only
READS = frozenset({"read"})  # reads the file itself
BELOW = frozenset({"read", "sweep"})  # reads everything below a folder
SEARCHES = BELOW | {"search"}  # the same, and the current folder when no path is given
STORES = frozenset({"write"})  # writes this one file
UNKNOWN = BELOW | {"write", "parents"}  # may do anything to a file or a folder
WRITES = UNKNOWN | {"linked"}  # changes or moves it for certain

NAME_PROGRAMS = set(
    [
        "findmnt",
        "ncdu",
        ":",
        "[",
        "[[",
        "alias",
        "basename",
        "case",
        "cd",
        "command",
        "date",
        "declare",
        "df",
        "dirname",
        "du",
        "echo",
        "exit",
        "export",
        "expr",
        "eza",
        "fd",
        "fdfind",
        "file",
        "find",
        "for",
        "hash",
        "kill",
        "local",
        "ls",
        "mkdir",
        "popd",
        "printf",
        "pushd",
        "pwd",
        "read",
        "readlink",
        "readonly",
        "realpath",
        "return",
        "select",
        "seq",
        "sleep",
        "stat",
        "test",
        "tr",
        "trap",
        "tree",
        "true",
        "type",
        "typeset",
        "unset",
        "whereis",
        "which",
    ]
)
READ_PROGRAMS = set(
    [
        ".",
        "awk",
        "base64",
        "bat",
        "cat",
        "cksum",
        "cmp",
        "column",
        "comm",
        "cut",
        "diff",
        "egrep",
        "expand",
        "fgrep",
        "fnox",
        "fold",
        "gawk",
        "gh",
        "grep",
        "hd",
        "head",
        "hexdump",
        "join",
        "jq",
        "less",
        "mawk",
        "md5sum",
        "more",
        "nawk",
        "nl",
        "od",
        "paste",
        "perl",
        "pytest",
        "ruff",
        "sed",
        "sha1sum",
        "sha256sum",
        "sha512sum",
        "shasum",
        "shellcheck",
        "sort",
        "source",
        "strings",
        "tac",
        "tail",
        "ty",
        "uniq",
        "wc",
        "xxd",
        "yq",
        "zcat",
    ]
)
# git subcommands that change no file of the working tree which a path in their arguments names.
GIT_READS = set(
    [
        "add",
        "blame",
        "branch",
        "cat-file",
        "check-ignore",
        "commit",
        "config",
        "describe",
        "diff",
        "fetch",
        "for-each-ref",
        "grep",
        "hash-object",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "merge-base",
        "remote",
        "rev-list",
        "rev-parse",
        "show",
        "status",
        "tag",
    ]
)
GIT_SWEEPS = {"add", "diff", "grep", "hash-object"}
WRITERS = set(
    [
        "chmod",
        "chown",
        "cp",
        "dd",
        "install",
        "ln",
        "mv",
        "rm",
        "rsync",
        "scp",
        "shred",
        "tee",
        "touch",
        "truncate",
        "unlink",
    ]
)
IN_PLACE = re.compile(r"-[a-zA-Z]*i|--in-?place")
EDITORS_IN_PLACE = {"awk", "gawk", "perl", "sed", "yq"}
# These put their other paths into the last one (or into the folder of -t).
COPIERS = {"cp", "install", "ln", "mv", "rsync", "scp"}
SWEEPERS = {"7z", "ag", "rg", "tar", "zip"}
SWEEPERS_WITH_FLAG = {"cp", "diff", "egrep", "fgrep", "grep"}
RECURSIVE_FLAG = re.compile(
    r"-[a-zA-Z]*[rRa]|--(?:recursive|archive|dereference-recursive)$"
)
SEARCHERS = {"ag", "egrep", "fd", "fdfind", "fgrep", "grep", "rg"}
# Options whose next word is no path. A value that is one (`-f`, `fd -C`) stays in the list of paths.
GREP_VALUE_FLAGS = set(
    [
        "-A",
        "-B",
        "-C",
        "-D",
        "-d",
        "-e",
        "-m",
        "--after-context",
        "--before-context",
        "--context",
        "--exclude",
        "--exclude-dir",
        "--include",
        "--max-count",
        "--regexp",
    ]
)
RG_VALUE_FLAGS = GREP_VALUE_FLAGS | set(
    [
        "--color",
        "--colors",
        "--glob",
        "--iglob",
        "--max-depth",
        "--replace",
        "--sort",
        "--type",
        "--type-not",
    ]
)
FD_VALUE_FLAGS = set(
    [
        "--color",
        "--exclude",
        "--extension",
        "--max-depth",
        "--min-depth",
        "--threads",
        "--type",
    ]
)
AG_VALUE_FLAGS = {"--depth", "--ignore", "--ignore-dir", "--max-count"}
LINE_COUNTS = {"-A", "-B", "-C", "--after-context", "--before-context", "--context"}
SEARCH_VALUE_FLAGS = {
    "ag": AG_VALUE_FLAGS | {"-A", "-B", "-C", "-G", "-W", "-g", "-m"},
    "fd": FD_VALUE_FLAGS | {"-E", "-S", "-c", "-d", "-e", "-j", "-t"},
    "rg": RG_VALUE_FLAGS | {"-E", "-M", "-T", "-g", "-j", "-r", "-t"},
}
SEARCH_VALUE_FLAGS["fdfind"] = SEARCH_VALUE_FLAGS["fd"]
FD_FOLDER_FLAGS = {"-C", "--base-directory", "--search-path"}
LISTS_FILES = re.compile(r"-[a-zA-Z]*[lL]|--files")  # a search that prints file names
# What may stand between a program that lists files and the one that takes the names.
TAKES_NAMES = {"mapfile", "parallel", "read", "readarray", "xargs"}
LISTERS = re.compile(r"\b(?:find|fd|fdfind|rg|ag|[ef]?grep)\b")
NAME_TESTS = {"-name", "-iname"}
# With only these on the command line, file names are shown and nothing can read the files.
SHOWS_NAMES = set(
    [
        ":",
        "cd",
        "echo",
        "false",
        "fd",
        "fdfind",
        "find",
        "grep",
        "head",
        "ls",
        "printf",
        "pwd",
        "sort",
        "tail",
        "test",
        "true",
        "uniq",
        "wc",
        "[",
    ]
)
# These print the paths that they are given, or leave them in `$_`; `ls` does with `-d` or a wildcard.
PRINTERS = set(
    [
        ":",
        "basename",
        "dirname",
        "du",
        "echo",
        "file",
        "ls",
        "printf",
        "readlink",
        "realpath",
        "stat",
        "true",
    ]
)
KEEPS_LAST = PRINTERS | {"[", "export", "test", "type"}  # for `$_`
HANDS_ON = re.compile(r"\b(?:echo|ls|printf|readlink|realpath)\b")
LS_NAMES = re.compile(r"-[a-zA-Z0-9]*d|--directory$")
USES_LAST = re.compile(r"\$_\b|\$\{_\W")
# What can read a list of paths that was saved to a file, or printed by a function.
READS_LIST = re.compile(
    r"\b(?:xargs|cpio|parallel)\b|(?<!\S)-\w*T|(?<!\S)-@|--files|(?<!<)<(?![<(])"
    r"|(?:^|[;|&({'\"\n]|\b(?:do|else|env|if|sudo|then|until|while)\b|!) *(?:\w+=\S* +)*(?:eval|mapfile|read|readarray)\b"
    r"|(?:\$\(|`|<\()[^)`$]*(?:<|\b(?:cat|grep|head|sed|sort|tail)\b)"
)
RUNS_FILE = re.compile(
    r"(?:(?<![\w.-])(?:awk|bash|dash|ksh|node|perl|python3?|ruby|sh|source|zsh)|(?:^|[;|&({\n]) *\.)(?![\w./-])([^;|&\n]*)"
)
# Filters whose output is text on the terminal. `sed` and `awk` only in forms that run and write nothing.
FILTERS = set(
    [
        "cat",
        "column",
        "cut",
        "egrep",
        "fgrep",
        "fold",
        "grep",
        "head",
        "less",
        "more",
        "nl",
        "rev",
        "sort",
        "tail",
        "tee",
        "tr",
        "uniq",
        "wc",
    ]
)
PLAIN_SCRIPT = re.compile(
    r"s([/|,#])(?:(?!\1).)*\1(?:(?!\1).)*\1g?|\d+(?:,\d+)?[pdq]|\{ ?print(?: ?\$\w+,?)* ?\}"
)
# `echo $X`, `[ -n "$X" ]`: shows or tests the value, and nothing takes it from there.
SHOWN = re.compile(
    r"(?:(?<=[;|&({\n])|^|\b(?:do|elif|else|if|then|while)(?= ))\s*(?:echo|printf|test|\[\[?)\s[^;|&\n<>()`]*(?=[;&\n}]|$)"
)
CHANGES_FILES = re.compile(
    r"\b(?:chmod|chown|cp|dd|install|ln|mv|rm|rsync|shred|tee|truncate|unlink)\b|\bsed\s+(?:-\S+\s+)*-i"
)
CHANGES_TEXT = re.compile(r"\b(?:awk|cut|gawk|perl|python3?|sed|tr)\b")
CLOSERS = {"}", "done", "esac", "fi"}
GROUPS = {"{": "}", "if": "fi", "case": "esac"}
GROUPS.update(dict.fromkeys(["for", "select", "until", "while"], "done"))
LINKS = {"&&", "||", "|", "|&"}
OPENERS = {"{", "!", "do", "elif", "else", "if", "then", "until", "while"}
MOVES = {"cd", "pushd", "popd", "eval", ".", "source"}
CONTROL = {"case", "for", "function", "if", "select", "until", "while"}
# The options with which a reading program names a file that it writes.
OUTPUT_FLAGS = {
    "base64": re.compile(r"-o|--output"),
    "git": re.compile(r"--output"),
    "tar": re.compile(r"-[a-zA-Z]*f|--file"),
    "tree": re.compile(r"-[a-zA-Z]*o"),
}
# Reading programs whose second file is written, and their options with a value.
FILE_PAIRS = {
    "uniq": re.compile(r"-[a-zA-Z]*[fsw]|--(?:skip|check)-\w+"),
    "xxd": re.compile(r"-(?:c|cols|g|groupsize|l|len|n|name|o|s|seek|R)"),
}
GIT_CONFIG_READS = re.compile(r"--get.*|--list|-l|get|list")
FIND_LOGIC = {"-o", "-or", "-not", "!", "(", ","}
# These print no file names, or only a part of them; every other program in a pipe may hand them on.
NO_NAMES = {"basename", "mapfile", "parallel", "read", "readarray", "wc"}
FD_RUNS = re.compile(r"-[a-zA-Z]*[xX]|--exec")
# Words of the shell and wrappers that change no file by themselves.
SHELL_WORDS = set(
    [
        "alias",
        "bun",
        "deno",
        "eval",
        "exec",
        "exit",
        "export",
        "git",
        "local",
        "return",
        "set",
        "shift",
        "source",
        ".",
        ":",
        "break",
        "case",
        "continue",
        "declare",
        "esac",
        "for",
        "function",
        "read",
        "readonly",
        "select",
        "shopt",
        "trap",
        "typeset",
        "ulimit",
        "umask",
        "unalias",
        "unset",
        "uv",
        "wait",
        "done",
        "fi",
        "}",
        "in",
    ]
)
CONTAINER_PROGRAMS = {"docker", "nerdctl", "podman"}
# Options of `docker run` and `docker exec` without a value.
CONTAINER_SWITCH = re.compile(
    r"-[ditPqT]+|--(?:detach|init|interactive|no-deps|no-healthcheck|privileged|publish-all|quiet|read-only|rm|tty)"
)
# Options with a value in front of `run` and `exec`.
CONTAINER_VALUE_FLAGS = set(
    [
        "-H",
        "-c",
        "-f",
        "-l",
        "-p",
        "--config",
        "--context",
        "--env-file",
        "--file",
        "--host",
        "--log-level",
        "--profile",
        "--project-directory",
        "--project-name",
    ]
)
# The folder below which an installation creates bin, lib and share.
PREFIX_FLAGS = {"--prefix", "--root"}
PREFIX_VALUE = re.compile(r"(?:--(?:prefix|root)|(?:-D)?\w*PREFIX(?:_PATH)?(?::\w+)?)=")
CHDIR_PROGRAMS = set(
    ["cargo", "env", "git", "gmake", "hk", "just", "make", "mise", "ninja", "tar", "uv"]
)
CHDIR_FLAGS = {"-C", "--chdir", "--directory"}
CHDIR_GLUED = re.compile(r"(?:--chdir=|--directory=|-C)(.+)", re.S)
FETCHERS = {"aria2c", "curl", "wget"}  # they can name a file after the URL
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
DOPPLER_VALUE_FLAGS = {"-c", "--config", "-p", "--project"}
DOPPLER_ALLOWED = {"changelog", "completion", "help"}
DOPPLER_COMMANDS = DOPPLER_ALLOWED | set(
    [
        "activity",
        "configs",
        "configure",
        "enclave",
        "environments",
        "import",
        "login",
        "logout",
        "me",
        "oidc",
        "open",
        "projects",
        "run",
        "secrets",
        "service-tokens",
        "setup",
        "tui",
    ]
)
# Programs that a computed word may not turn out to be: their commands, and those that no other program has
# (empty: a computed word counts only when the line also names the program).
TOOLS: dict[str, tuple[set[str], set[str]]] = {
    "gh": (GH_COMMANDS, GH_NOUNS),
    "git": (GIT_PUSHES, set()),
    "fnox": (FNOX_REFUSED, set()),
    "doppler": (DOPPLER_COMMANDS - DOPPLER_ALLOWED, set()),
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
ALIASED = re.compile(r"(?<![\w.-])(?:git|gh|fnox|doppler)(?![\w.-])")
GIT_PUSH_TEXT = re.compile(r"\bgit\b.*\b(?:push|send-pack|http-push|alias)\b", re.S)
SEPARATOR_PREFIX = re.compile(r"(?:[;|()\n]|&&|&(?!>))+")
NAME_VALUE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$", re.S)
# Flags of the publishing gh commands whose value is public text, and variables that must never be in it.
TEXT_FLAG = re.compile(
    r"--(?:body|title|notes|description|comment|subject|readme)(?:=|$)|-[bcdnt]"
)
SECRET_NAME = re.compile(r"token|secret|passw|credential|api_?key|private_?key", re.I)
VARIABLE = re.compile(r"\$\{?[!#]?(\w+)")
# String literals of interpreter code, what joins them to one path, and what the code does with files.
CODE_STRING = re.compile(r"""(\'\'\'|\"\"\"|'|"|`)((?:\\.|(?!\1).)*?)\1""", re.S)
CODE_JOIN = re.compile(r"\s*(?:/|,|\+|\)\s*/|\)?\s*\.joinpath\()\s*[frbu]{0,2}")
CODE_RUNS_STRING = re.compile(
    r"(?:system|popen|run|call|check_\w+|getoutput|exec\w*|spawn\w*)\(\s*[frb]?$", re.I
)
WRITE_CODE = re.compile(
    r"""["'][rbt]*[wax+][rwbt+]*["']\s*[,)]|["']>|>\s*["']|O_WRONLY|O_RDWR|O_CREAT"""
    r"|(?<!stdout)(?<!stderr)\.write\(|\b(?:write_\w+|writeFile\w*|appendFile\w*|dump|unlink\w*|remove|rename\w*"
    r"|rmtree|rmdir|rm|rmSync|chmod|chown|copy\w*|cp|cpSync|move|symlink\w*|link|truncate|touch|extractall|urlretrieve)\("
    r"|\bos\.replace\(|\.replace\([^,()]*\)|subprocess|\b(?:system|popen|exec[lv]\w*|exec|execSync|execFile\w*|spawn\w*)\(",
    re.I,
)
MOVE_CODE = re.compile(
    r"\b(?:rename\w*|rmtree|rm|rmSync|copy\w*|cp|cpSync|move|symlink\w*|link|extractall)\(|\breplace\(|subprocess"
    r"|\b(?:system|popen|exec\w*|spawn\w*)\(",
    re.I,
)
SWEEP_CODE = re.compile(
    r"walk|glob|copytree|make_archive|iterdir|scandir|listdir|readdir|tarfile|zipfile",
    re.I,
)
CODE_ASSIGN = re.compile(r"\s*(?:const |let |var |my )?\$?(\w+)\s*=(?!=)")
# What the code does with a variable NAME further on.
MOVED = (
    r"\b(?:rmtree|rename\w*|move|rm|rmSync|rmdir)\([^\n]*\bNAME\b"
    r"|\bNAME\.(?:rename|replace|rmdir)\("
)
TREE_READ = r"\b(?:copytree|make_archive|walk)\([^\n]*\bNAME\b|\bNAME\.(?:rglob|walk)\("
COPIES_TREE = re.compile(r"\b(?:copytree|make_archive|rglob|walk)\(")
# A line that only reads the file it names, and a script that the code starts.
READ_CODE = re.compile(
    r"read_text|read_bytes|\bopen\(|\bload\(|run_path|spec_from_file|exists\(|is_file\(|sys\.path|readFile",
)
RUNS_SCRIPT = re.compile(r"python[\d.]*[\"']|sys\.executable|\bpy\b")
# A folder counts as read only when the literal stands directly in one of these calls.
FOLDER_CALL = re.compile(
    r"(?:walk|glob|copytree|make_archive|scandir|listdir|readdir\w*|add|path|expanduser)\(\s*[frb]{0,2}$",
    re.I,
)
# Tasks that only the pinned launcher may run: `mise run` takes their code from the caller's own worktree.
LAUNCHER_TASKS = set(
    [
        "agents:launch",
        "container:project-lead-tab",
        "container:project-up",
        "gh:dispatch",
        "gh:reply",
        "pr:finish",
        "pr:reship",
        "pr:ship",
        "proof:publish",
        "release:tag",
    ]
)
# The options of `mise` and `mise run` that take a value.
MISE_VALUE_FLAGS = set(
    [
        "-C",
        "--cd",
        "-E",
        "--env",
        "-j",
        "--jobs",
        "-o",
        "--output",
        "-s",
        "--shell",
        "-t",
        "--tool",
        "--affected-base",
        "--affected-head",
        "--allow-env",
        "--allow-net",
        "--allow-read",
        "--allow-unix",
        "--allow-write",
        "--at",
        "--at-setup",
        "--lock-timeout",
        "--log-level",
        "--matrix",
        "--on",
        "--report-file",
        "--retry",
        "--secrets",
        "--shard",
        "--tag",
        "--task-cache",
        "--timeout",
    ]
)
READING_TOOL = re.compile(
    r"(?:^|_)(?:read|view|get|list|search|find|query|fetch|show|describe|stat|info|tree|status)(?:_|$)",
    re.I,
)
NAMING_TOOL = re.compile(r"(?:^|_)(?:list|stat|info|get_file_info)(?:_|$)", re.I)
BRACES = re.compile(r"(?<!\$)\{([^{}]*,[^{}]*)\}")
NO_CREDENTIAL = "`git credential` prints a token"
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

SECRET_FOLDERS = (".config/fnox", ".config/agentsview")
SECRET_FOLDER_NAMES = {"fnox", "agentsview"}
EDIT_PROTECTED = (
    ".local/share/dotfiles-v2/trusted",
    ".local/bin/dotfiles-sanctioned",
    ".claude/plugins",
    # The hooks themselves and the settings with agy's own deny rules: an edit would switch the guards off.
    ".gemini/config/hooks.json",
    ".gemini/config/hooks",
    ".gemini/antigravity-cli/settings.json",
)
# Stand-ins for the parts of a word that only the shell can compute.
ANY = "\ue000"  # an unknown variable or command output: any text
SEGMENT = "\ue001"  # `*`: any text without `/`, and no leading dot
ONE = "\ue002"  # `?` or `[...]`: one character, as above
UNKNOWNS = re.compile(f"[{ANY}{SEGMENT}{ONE}]")


@functools.cache
def _found(pattern: str | re.Pattern[str], text: str) -> bool:
    """re.search, once per text: every string literal of a long line asks about the whole line."""
    return bool(re.search(pattern, text))


@functools.cache
def _forms(path: str) -> frozenset[str]:
    """The path as written and with links resolved, case-folded (macOS file systems ignore case)."""
    return frozenset(
        (os.path.normpath(path).casefold(), os.path.realpath(path).casefold())
    )


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


@functools.lru_cache(maxsize=4)
def _edit_roots(home: str) -> tuple[tuple[str, str, bool], ...]:
    """(path, reason, linked) of everything that agents never edit. linked: only a link in the home folder leads
    there, for example from a hook to the main checkout."""
    out = []
    for rel in EDIT_PROTECTED:
        full = os.path.join(home, rel)
        plain = os.path.normpath(full).casefold()
        for form in sorted(_forms(full)):
            linked = form != plain and os.path.islink(full)
            out.append((form, f"belongs to ~/{rel}, which agents never edit", linked))
    folder = os.path.join(home, ".gemini/config/hooks")
    try:
        names = os.listdir(folder)
    except OSError:
        names = []
    for name in names:
        full = os.path.join(folder, name)
        if os.path.islink(full):
            real = os.path.realpath(full).casefold()
            out.append((real, "is a hook that agy runs, which agents never edit", True))
    return tuple(out)


@functools.lru_cache(maxsize=4)
def _secret_files(home: str) -> tuple[str, ...]:
    """The secret files that exist, and the names they usually have."""
    fnox = os.path.join(home, ".config/fnox")
    found = [
        os.path.join(fnox, "age.txt"),
        os.path.join(fnox, "x.age"),
        os.path.join(home, ".config/agentsview/server-token"),
    ]
    for folder, _, names in os.walk(fnox):
        found += [os.path.join(folder, n) for n in names if n.endswith(".age")]
        if len(found) > 200:
            break
    return tuple(sorted({f for path in found for f in _forms(path)}))


def _protected(path: str, writes: bool) -> str | None:
    """Why this path is off limits, or None. Mirrors Claude's Read(...) and Edit(...) rules."""
    return _protected_in(os.path.expanduser("~"), path, writes)


@functools.cache
def _protected_in(home: str, path: str, writes: bool) -> str | None:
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
    if writes:
        for root, why, _ in _edit_roots(home):
            if any(_under(form, root) for form in forms):
                return why
    return None


def _exposes(path: str, below: bool) -> str | None:
    """Why reading this folder shows a secret file, or None. below: the reader descends into subfolders."""
    return _exposes_in(os.path.expanduser("~"), path, below)


@functools.cache
def _exposes_in(home: str, path: str, below: bool) -> str | None:
    forms = _forms(path)
    for rel in SECRET_FOLDERS:
        for base in _forms(os.path.join(home, rel)):
            if any(
                f == base or (_under(f, base) and os.path.isdir(path)) for f in forms
            ):
                return "is a folder with secret files"
            if below and any(_under(base, f) for f in forms):
                return "contains folders with secret files; name a narrower folder"
    return None


def _contains_edit_root(path: str, linked: bool) -> str | None:
    """Why this folder may not be changed or replaced as a whole, or None."""
    return _contains_edit_root_in(os.path.expanduser("~"), path, linked)


@functools.cache
def _contains_edit_root_in(home: str, path: str, linked: bool) -> str | None:
    forms = _forms(path)
    for root, _, by_link in _edit_roots(home):
        if (linked or not by_link) and any(_under(root, f) for f in forms):
            return "contains files that agents never edit; name a narrower path"
    return None


def _refusal(path: str, act: frozenset[str]) -> str | None:
    """Why a command that does this may not get this absolute path, or None."""
    why = _protected(path, "write" in act)
    if not why and "read" in act:
        why = _exposes(path, "sweep" in act)
    if not why and "parents" in act:
        why = _contains_edit_root(path, "linked" in act)
    return why


@functools.lru_cache(maxsize=4)
def _protected_names(home: str) -> frozenset[str]:
    """Every folder and file name on the way to a protected path."""
    paths = [*_secret_files(home), *(root for root, _, _ in _edit_roots(home))]
    for rel in SECRET_FOLDERS:
        paths += _forms(os.path.join(home, rel))
    return frozenset(name for path in paths for name in path.split("/") if name)


def _names_secret_folder(home: str, pattern: str) -> bool:
    """Can the shell expand this wildcard to a folder with secret files?"""
    return any(
        base.count("/") == pattern.count("/")
        and fnmatch.fnmatchcase(base.casefold(), pattern.casefold())
        for rel in SECRET_FOLDERS
        for base in _forms(os.path.join(home, rel))
    )


def _matches(pattern: str, path: str) -> tuple[bool, bool, bool]:
    """Can the pattern be this path, something below it, a folder above it?"""
    at, end = {0}, len(path)
    below = False
    start = len(pattern) - len(
        pattern.lstrip(ANY + "/")
    )  # an unknown start alone proves nothing
    start = start if pattern[:1] == ANY else 0
    for i, token in enumerate(pattern):
        if token == ANY:
            at = set(range(min(at), end + 1))
        elif token in (SEGMENT, ONE):
            new = set() if token == ONE else set(at)
            for p in at:
                q = p
                while q < end and path[q] != "/":
                    if path[q] == "." and path[q - 1 : q] == "/":
                        break
                    q += 1
                    new.add(q)
                    if token == ONE:
                        break
            at = new
        else:
            at = {p + 1 for p in at if path[p : p + 1] == token}
        if not at:
            return False, below, False
        if i >= start and end in at and (token == ANY or pattern[i + 1 : i + 2] == "/"):
            below = True
    return end in at, below, any(path[p : p + 1] == "/" for p in at)


def _pattern_refusal(pattern: str, act: frozenset[str]) -> str | None:
    """The same for a path with unknown parts. A pattern that starts unknown needs a telling literal part, or
    every `"$DIR/name"` would be refused."""
    if not act:
        return None
    home = os.path.expanduser("~")
    parts = pattern.split("/")
    literal = [p for p in parts if p and not UNKNOWNS.search(p)]
    last = parts[-1] if literal and parts[-1] == literal[-1] else ""
    floating = pattern.startswith(ANY)
    if (
        floating
        and not UNKNOWNS.search(pattern[1:])
        and not _protected_names(home) & set(parts)
    ):
        return None  # nothing in common, and most words of a long command end here
    hidden = [p for p in literal if p.startswith(".") and p.strip(".")]
    why = "could be a secret file or its folder; write the path without unknown parts"
    if (
        not floating
        or last
        or pattern.endswith(".age")
        or SECRET_FOLDER_NAMES & set(literal[:-1] if last else literal)
    ) and any(_matches(pattern, f)[0] for f in _secret_files(home)):
        return why
    if "sweep" in act and (
        not floating or last in SECRET_FOLDER_NAMES or last == ".config"
    ):
        for rel in SECRET_FOLDERS:
            for base in _forms(os.path.join(home, rel)):
                same, below, above = _matches(pattern, base)
                if same or above or (below and UNKNOWNS.match(pattern[-1])):
                    return why
    if "write" in act:
        telling = bool(hidden) or "dotfiles-sanctioned" in literal
        for root, _, linked in _edit_roots(home):
            if floating and (linked or not telling):
                continue
            same, below, above = _matches(pattern, root)
            if (
                same
                or below
                or (
                    above
                    and "parents" in act
                    and (not linked or "linked" in act)
                    and (not floating or bool(last))
                )
            ):
                return "could be a file that agents never edit; write the path without unknown parts"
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


def _spread(text: str, here: str) -> list[str]:
    """The absolute patterns that a text with unknown parts can mean; they start with ANY when its folder is
    unknown."""
    if text.startswith("file://"):
        text = text[len("file://") :]
    text = re.sub(
        ANY + r"\.\.(?=/|$)", ANY + "/..", text
    )  # `**/..`: ANY holds the slash
    first = UNKNOWNS.search(text)
    cut = first.start() if first else len(text)
    up = text.rfind("/..")
    if up >= cut:  # the unknown part and `..` can lead anywhere
        # Also without each `<folder>/..`: `~/.config/*/../fno*` is `~/.config/fno*`.
        plain = os.path.normpath(text)
        more = _spread(plain, here) if plain != text else []
        return [ANY + text[up + 3 :].casefold(), *more]
    slash = text.rfind("/", 0, cut) + 1
    folder, rest = os.path.expanduser(text[:slash]), text[slash:]
    if rest.startswith((ANY, "~")) and not folder:
        return [ANY + rest[1:].casefold()]
    if not os.path.isabs(folder):
        if not here:
            return [f"{ANY}/{os.path.normpath(folder + 'x')[:-1]}{rest}".casefold()]
        folder = os.path.join(here, folder)
    rest = re.sub(r"/(?:\.?/)+", "/", rest).rstrip("/")
    return sorted({f.rstrip("/") + "/" + rest.casefold() for f in _forms(folder)})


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


@functools.cache
def _found_below(
    home: str, folder: str, wanted: str, depth: int, only_files: bool
) -> str:
    """The pattern of the protected files, and of the folders above them, that a search below the folder can list,
    or an empty string."""
    top = {f.rstrip("/") for f in _forms(folder)}

    def reached(path: str) -> bool:
        return any(
            path == f
            or (path.startswith(f + "/") and path[len(f) + 1 :].count("/") < depth)
            for f in top
        )

    def listed(path: str) -> bool:
        name = os.path.basename(path)
        return fnmatch.fnmatchcase(name, wanted.casefold()) and reached(path)

    end = wanted.replace("*", ANY).replace("?", ONE)  # `-name '*x'` also finds `.x`
    pattern = f"{folder.rstrip('/')}/{ANY}" + ("" if wanted == "*" else f"/{end}")
    if wanted in _protected_names(home) or any(map(listed, _secret_files(home))):
        return pattern
    if not only_files:
        for path in [*_secret_files(home), *(r for r, _, _ in _edit_roots(home))]:
            above = os.path.dirname(path)
            while len(above) > 1:
                if above not in top and listed(above):
                    return pattern
                above = os.path.dirname(above)
    seen = 0
    for root, _, _ in _edit_roots(home):
        if not reached(root) and not any(_under(f, root) for f in top):
            continue
        if listed(root):
            return pattern
        for base, folders, names in os.walk(root):
            seen += len(names) + len(folders)
            # The plugin folder has thousands of files: do not look for the name, expect it.
            if seen > 500 or any(
                listed(os.path.join(base, n).casefold()) for n in [*names, *folders]
            ):
                return pattern
    return ""


def _judge(text: str, act: frozenset[str], here: str, folders: list[str]) -> None:
    """Refuse the text as a path. here: the current folder, if known; folders: every folder it may have been."""
    if not UNKNOWNS.search(text):
        _check_path(text, folders, False)
        paths = _resolve(text, [here] if here else [])
        for path in paths:
            why = _refusal(path, act)
            if why:
                raise Refuse(f"{text!r} {why}")
        if paths:
            return
        if "search" in act and re.fullmatch(r"(?:\.{1,2}/?)+", text):
            raise Refuse(f"{text!r} is searched, but the current folder is unknown")
    elif not text.strip(ANY):  # a bare `$F`: only the current folder can tell
        if act and here and _exposes(here, False):
            raise Refuse("an unknown file name in a folder with secret files")
        return
    for pattern in _spread(text, here):
        why = _pattern_refusal(pattern, act)
        if why:
            shown = UNKNOWNS.sub("*", text)
            raise Refuse(f"{shown!r} {why}")


def _paths_in(args: Any, named: bool = False, every: bool = False) -> Iterable[str]:
    """The strings under path-like keys, at any depth. every: also what looks like a path under another key."""
    if isinstance(args, str):
        looks = every and re.match(r"(?:~?/|\.\.?/|file://)[^\n]*$", args)
        if (named or looks) and args and ("://" not in args or args[:7] == "file://"):
            yield args
    elif isinstance(args, dict):
        for key, value in args.items():
            yield from _paths_in(value, bool(PATH_KEY.search(str(key))), every)
    elif isinstance(args, list):
        for value in args:
            yield from _paths_in(value, named, every)


def _braces(text: str) -> list[str]:
    """The words that a brace expansion makes of the text, at most a few hundred."""
    out, todo = [], [text]
    while todo:
        if len(out) + len(todo) > 256:
            raise Refuse("a brace expansion is too large to check")
        item = todo.pop(0)
        m = BRACES.search(item)
        if m:
            todo[:0] = [
                item[: m.start()] + part + item[m.end() :]
                for part in m.group(1).split(",")
            ]
        else:
            out.append(item)
    return out


def _pieces(text: str) -> list[str]:
    """The parts of a word that a program may take as a path: `--file=x`, `form=@x`, `a:b`, `-ox`."""
    out = [] if text.startswith("-") else [text.lstrip("@")]
    _, eq, value = text.partition("=")
    if eq:
        out.append(value.lstrip("@<"))
    glued = re.match(rf"-[a-zA-Z]+?([/~.@{ANY}].*)", text, re.S)
    if glued:
        out.append(glued.group(1).lstrip("@"))
    if not re.search(r"\s", text):
        for part in re.split(r"[=@<,]|:(?!//)", glued.group(1) if glued else text):
            # `a:/` names no folder worth a refusal, `/:/x` does.
            if part and part[0] != "-" and (part != "/" or text[:2] == "/:"):
                out.append(part)
    return list(dict.fromkeys(p for p in out if p))


def _lands(source: str, target: str, depth: int = 0) -> str | None:
    """Why copying the source to this exact path changes a protected file, or None."""
    why = _protected(target, True)
    if why or not _contains_edit_root(target, True):
        return why
    if os.path.isfile(source):
        return None
    try:
        names = os.listdir(source)
    except OSError:
        names = []
    if not names or len(names) > 2000 or depth > 6:
        return "would be replaced or filled by a source that cannot be checked"
    for name in names:
        why = _lands(os.path.join(source, name), os.path.join(target, name), depth + 1)
        if why:
            return why
    return None


# --- shell commands --------------------------------------------------------------------------------------


def _script_words(script: str) -> set[str]:
    """The words of the script of a `trap` or an alias; a `.` only where it is a command."""
    return {
        w
        for part in re.split(r"[;&|\n(){}<>]+", re.sub(r"[\"'\\]", "", script))
        for k, w in enumerate(part.split())
        if w != "." or not k
    }


class CommandCheck:
    def __init__(self, lexer: Any, cwd: str) -> None:
        self.lx = lexer
        # Every folder the command may be in: the working directory and the target of each `cd`.
        self.dirs = [cwd] if cwd else []
        # The folder it is in at this point, as far as known, and the one before (`cd -`).
        self.here = self.before = cwd
        # Where it may be instead, because a `cd` may have failed or not have run. pending: the same for a `cd` in
        # an `&&` chain, whose later commands run only when it worked.
        self.others: list[tuple[str, str]] = []  # (here, before)
        self.pending: list[tuple[str, str]] = []
        self.stack: tuple[str, ...] = ()  # what `pushd` surely kept
        self.visited: dict[str, None] = {}
        # Of each function: its words, and those in the place of a command that a variable gives.
        self.functions: dict[str, tuple[set[str], dict[str, Any]]] = {}
        self.sizes = 0
        self.command = ""  # the complete command
        self.kept: Any = lambda: (
            True
        )  # does the output of the command stay on the terminal?
        self.exact = (
            False  # in `X=$(one command)`: X gets the value that is checked later
        )
        self.looks_back = True
        # dirs and here to restore after a command with its own folder (`git -C x`).
        self.lent: tuple[list[str], str] | None = None
        home = os.path.expanduser("~")
        self.piped = False  # the command reads a pipe
        self.listed = ""  # the pattern of the file names in that pipe, if known
        self.passed: set[Any] = set()  # paths that were already judged
        self.vars = {
            "HOME": home,
            "XDG_CONFIG_HOME": os.path.join(home, ".config"),
            "XDG_DATA_HOME": os.path.join(home, ".local/share"),
        }
        self.past: dict[str, list[str]] = {}  # every value that a variable had
        self.computed: set[str] = set()  # variables that hold command output
        self.whole = ""  # the complete command without quotes
        # Words read by `<`, `<<` and `<<<`; every other redirect writes. Nested commands add to it.
        self.reads: list[Any] = []
        self.numbers: list[Any] = []

    def risky(self, text: str) -> bool:
        plain = self.lx._squash(text)
        return bool(
            GIT_PUSH_TEXT.search(plain)
            or SECRET_STORE_TEXT.search(plain)
            or self.lx._mentions_gh(text)
        )

    def check(self, command: str, depth: int = 0, moves: bool = False) -> None:
        if depth == 0:
            command = re.sub(
                r"(?:(?<=[\s=:<>(;|&{,])|^)~-(?![\w-])", "$OLDPWD", command
            )
            command = re.sub(r"(?:(?<=[\s=:<>(;|&])|^)~\+(?![\w+])", "$PWD", command)
            self.command = command
            # Without one of these the folder before does not matter: `$OLDPWD`, `cd -`, `popd`.
            self.looks_back = bool(
                re.search(r"OLDPWD|popd|pushd|(?<![\w/.-])-(?![\w-])", command)
            )
            self.whole = self.lx._squash(command)
            self.reads_list = bool(READS_LIST.search(command))
            self.uses_last = bool(USES_LAST.search(command))
        if depth > MAX_DEPTH:
            raise Refuse("the command nests too deeply to check")
        place, kept = self._place(), self.kept
        self.stack = ()  # a new shell has an empty one
        self._check_lines(command, depth)
        self.kept = kept
        if moves:  # `eval` runs in the same shell
            self._may_be([*self.pending, place[:2]])
            self.stack = ()
        elif depth:  # a `cd` in a nested command does not move the outer one
            self._return_to(place)

    def _place(self) -> tuple[Any, ...]:
        return self.here, self.before, self.others, self.pending, self.stack

    def _return_to(self, place: tuple[Any, ...]) -> None:
        self.here, self.before, self.others, self.pending, self.stack = place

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
        self.numbers += [  # `2>&1`, `>&2`, `2>&-` name no file
            item
            for op, item in zip(items, items[1:])
            if isinstance(op, str)
            and op[-1:] == "&"
            and not isinstance(item, str)
            and re.fullmatch(r"\d+|-", item.text)
        ]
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
        shells: list[tuple[Any, ...]] = []  # an empty one stands for an open `case`
        checked: set[int] = set()
        listed = printed = ""
        control = anywhere = False
        commands = list(self.lx._simple_commands(items))
        fed: list[Any] = []  # what `done < <(find x)` gives to the `read` of the loop
        for argv, targets, _ in commands:
            if argv and argv[0].text in CLOSERS:
                fed += targets
        # The whole separator: `sep` is only the bracket of `| (`.
        between = [gaps[id([*a, *t][0])] for a, t, _ in commands]
        fronts = [gap.strip("()\n") for gap in between]
        apart = self._apart(commands, between, fronts)
        defined, bodies = self._functions(commands, between)
        outer = self.kept
        for n, (argv, targets, sep) in enumerate(commands):
            self.kept = functools.partial(
                self._stays, n, commands, between, fronts, n in bodies, outer
            )
            # In order: a substitution runs after the `cd` and the assignments in front of it.
            for w in [*argv, *targets]:
                for c in gaps[id(w)]:
                    if c == "(":
                        shells.append(self._place())
                    elif c == ")" and shells and shells[-1]:  # ends a `cd` in it
                        self._return_to(shells.pop())
                        if anywhere:  # this bracket may have closed the wrong one
                            self._may_be([(folder, "") for folder in self.visited])
                checked.add(id(w))
                for sub in w.subs:
                    kept, exact = self.kept, self.exact
                    self.kept = functools.partial(self._captured, argv, w, kept)
                    self.exact = bool(NAME_VALUE.match(w.text)) and not re.search(
                        r"[;|&\n(`]", sub
                    )
                    self.check(sub, depth + 1)
                    self.kept, self.exact = kept, exact
            self.listed = listed if sep in ("|", "|&") else ""
            if not self.listed and any(w.text in TAKES_NAMES for w in argv):
                for t in [*targets, *fed]:
                    if any(t is r for r in self.reads):
                        for body in t.subs:
                            self.listed = self.listed or self._names_from(body)
            listed = self._handed_on(argv, self.listed)
            if argv and argv[0].text in CLOSERS:
                listed = listed or printed  # a group hands on what its commands print
            printed = listed or printed
            control = control or bool(CONTROL & {*self._leading(argv)})
            if "case" in self._leading(argv):
                shells.append(())
            elif argv and argv[0].text == "esac":
                if shells and not shells[-1]:
                    shells.pop()
                else:
                    # The parser ends `$(case x in a) ...` at the `)` of the pattern. What follows is read as part of
                    # this shell, so from here on every folder of the command counts.
                    anywhere = True
            if self._names_trap(argv):  # it can run after each command
                anywhere = anywhere or self._moves(
                    [v for w in argv for v in _script_words(w.text)]
                )
                for w in argv:
                    if re.search(r"\s", w.text):
                        self.check(w.text, depth + 1)
            if fronts[n] not in ("&&", "|", "|&"):
                self._may_be(self.pending)
                self.pending = []
            sure = not (control or n in apart or fronts[n] == "&&")
            self._everywhere(argv, targets, sep in ("|", "|&"), command, depth, sure)
            if n in apart:
                self._may_be(self.pending)
            called = [v for w in self._command_word(argv) for v in self._values(w)]
            if anywhere or (n not in defined and self._moves(called, False)):
                self._may_be([(folder, "") for folder in self.visited])
        for item in items:
            if not isinstance(item, str) and id(item) not in checked:
                for sub in item.subs:
                    self.kept = lambda: False
                    self.check(sub, depth + 1)

    def _functions(
        self, commands: list[Any], between: list[str]
    ) -> tuple[set[int], set[int]]:
        """Remember the words of each function. Returns where functions are defined, and which commands are in one."""
        defined: set[int] = set()
        bodies: set[int] = set()
        for n, (argv, _, _) in enumerate(commands):
            words = [w.text for w in argv]
            if words[:1] == ["alias"]:
                bodies.add(n)
                for name, _, value in (w.partition("=") for w in words[1:]):
                    self.functions.setdefault(name, (set(), {}))[0].update(
                        _script_words(value)
                    )
                continue
            brackets = "".join(between[n + 1 : n + 2]).startswith("()")
            if not words or not (brackets or words[0] == "function"):
                continue
            defined.add(n)
            bodies.add(n)
            if re.match(r"\(\)\s*\(", "".join(between[n + 1 : n + 2])):
                bodies.update(range(n + 1, len(commands)))  # `f() ( ... )`
            inline = "{" in words and not brackets
            texts, given = self.functions.setdefault(
                words[-1] if brackets else "".join(words[1:2]), (set(), {})
            )
            cases = 0
            depth = 0
            for at, (part, _, _) in enumerate(
                [([*argv[2:]], 0, 0)] * inline + commands[n + 1 :], n + 1 - inline
            ):
                bodies.add(at)
                self.sizes += 1
                if self.sizes > 20000:
                    raise Refuse("the functions of the command are too long to check")
                texts.update(w.text for w in part if w.text != ".")
                for w in self._command_word(part):
                    texts.add(w.text)
                    if w.text == "trap":
                        texts.update(v for w in part for v in _script_words(w.text))
                    elif VARIABLE.search(w.text):
                        given[w.text] = w
                leading = self._leading(part)
                cases += "case" in leading
                depth += sum(w in GROUPS for w in leading)
                first = part[0].text if part else ""
                if first in CLOSERS and (first != "esac" or cases):
                    cases -= first == "esac"
                    depth -= 1
                if depth < 1:
                    break
        return defined, bodies

    def _moves(self, names: list[str], itself: bool = True) -> bool:
        """Can one of these commands change the folder? Not itself: only the functions among them."""
        seen: set[str] = set()
        todo = list(names)
        if itself and MOVES & {*names}:
            return True
        while todo:
            name = todo.pop()
            if name in seen or name not in self.functions:
                continue
            seen.add(name)
            texts, given = self.functions[name]
            words = {*texts, *(v for w in given.values() for v in self._values(w))}
            if MOVES & words:
                return True
            todo += words
        return False

    def _names_trap(self, argv: list[Any]) -> bool:
        return [w.text for w in self._command_word(argv)] == ["trap"]

    def _command_word(self, argv: list[Any]) -> list[Any]:
        """The word that names the command, behind keywords, assignments, `builtin` and `command`."""
        skip = OPENERS | {"time", "coproc", "-p", "--", "builtin", "command"}
        for w in argv:
            if w.text not in skip and not re.match(r"\w+(\[[^]]*\])?\+?=", w.text):
                return [w]
        return []

    @staticmethod
    def _leading(argv: list[Any]) -> list[str]:
        """The keywords in front of the command, and its first word."""
        texts = [w.text for w in argv]
        count = 0
        while count < len(texts) and (
            texts[count] in OPENERS
            or texts[count] in ("time", "coproc")
            or (texts[count] in ("-p", "--") and "time" in texts[:count])
            or (
                texts[count - 1 : count] == ["coproc"]
                and {*texts[count + 1 : count + 2]} & {*GROUPS}
            )
        ):
            count += 1
        return texts[: count + 1]

    @staticmethod
    def _apart(commands: list[Any], gaps: list[str], fronts: list[str]) -> set[int]:
        """The commands whose `cd` may leave the shell where it was, although what follows them runs."""
        out: set[int] = set()
        braces = 0
        # The end word of each open group, and where the current list of commands in it began.
        lists: list[tuple[str, int]] = [("", 0)]
        for n, (argv, _, _) in enumerate(commands):
            front, words = fronts[n], [w.text for w in argv]
            for op in re.findall(r"[()\n]|&&|\|[|&]?|;+|&", gaps[n]):
                end, start = lists[-1]
                if op == "(":
                    lists.append((")", n))
                elif op == ")" and end == ")":
                    lists.pop()
                elif op == "&":  # the whole list in front of it ran in the background
                    out.update(range(start, n))
                    lists[-1] = end, n
                elif op[0] == ";" or (op == "\n" and front not in LINKS):
                    lists[-1] = end, n
            for word in CommandCheck._leading(argv):
                if word in GROUPS:
                    lists.append((GROUPS[word], n))
            if words[:1] == ["function"] and "{" in words:
                lists.append(("}", n))
            braces += words.count("{")
            if braces or words[:1] == ["!"] or front in ("|", "|&", "||"):
                out.add(n)
            if front in ("|", "|&"):
                out.add(n - 1)
            if words and words[0] in CLOSERS and words[0] == lists[-1][0]:
                lists.pop()
            if words[:1] == ["}"]:
                braces = max(braces - 1, 0)
        return out

    def _at(self) -> tuple[str, str]:
        return self.here, self.before if self.looks_back else ""

    def _may_be(self, folders: list[tuple[str, str]]) -> None:
        # New lists: a nested command must not change those that _place() keeps.
        places = dict.fromkeys([*self.others, *folders])
        self.others = [f for f in places if f != self._at()]
        if len(self.others) > 64:
            raise Refuse("the command changes the folder too often to check")

    def _everywhere(
        self,
        argv: list[Any],
        targets: list[Any],
        piped: bool,
        line: str,
        depth: int,
        sure: bool,
    ) -> None:
        """Check the command for every folder it may run in. sure: a `cd` here runs, and works if the folder exists."""
        places, pending = [*self.others, self._at()], self.pending
        dirs, seen = self.dirs, []
        ends: list[tuple[str, str]] = []
        also: list[tuple[str, str]] = []  # an `eval` can end in several folders
        for n, place in enumerate(places, 1):
            self.here, self.before = place
            self.dirs = dirs
            # This loop covers the other folders, also for nested commands.
            self.others, self.pending = [], []
            outer, self.lent = self.lent, None
            try:
                self._simple(argv, targets, piped, line, depth)
            except Refuse as why:
                if n == len(places):
                    raise
                raise Refuse(
                    f"{why} (if a `cd` in front of it fails; join them with `&&`)"
                ) from None
            if self.lent is not None:
                self.dirs, self.here = self.lent
            self.lent = outer
            ends.append(self._at())
            also += self.others
            seen += self.dirs
        self.dirs = list(dict.fromkeys(seen))
        self.others, self.pending = places[:-1], pending
        self.visited.update(dict.fromkeys(here for here, _ in [*places, *ends]))
        texts = [w.text for w in argv]
        prefixes = OPENERS | {"time", "-p", "--", "builtin", "command"}
        name = next((t for t in texts if t not in prefixes), "")
        redirected = any(t.text != "/dev/null" for t in targets)  # it can fail
        if name == "dirs":  # `dirs -c` empties it
            self.stack = ()
        if name in ("popd", "pushd"):
            alone = sure and len(places) == 1 and texts[0] == name and not redirected
            enters = alone and len(texts) == 2 and texts[1][:1] not in ("+", "-")
            if name == "popd" and alone and len(texts) == 1 and self.stack:
                self.here, self.before = self.stack[-1], places[0][0]
                self.stack = self.stack[:-1]
                return
            if (
                name == "pushd"
                and enters
                and os.path.isdir(self.here or "/nonexistent")
            ):
                self.stack = (*self.stack, places[0][0])
                return
            self.stack = ()
            if name == "popd" or len(texts) == 1 or texts[-1][:1] in ("+", "-"):
                # Back to any folder of the command, or nowhere when the stack is empty.
                self.others = ends[:-1]
                self._may_be([*places, *[(folder, "") for folder in self.visited]])
                return
        if ends == places and not also:
            return
        self.others = []
        self._may_be([*also, *ends[:-1]])
        exist = all(os.path.isdir(here or "/nonexistent") for here, _ in ends)
        if not (sure and exist and len(argv) < 3 and not redirected):
            self.pending = [*self.pending, *places]

    def _simple(
        self, argv: list[Any], targets: list[Any], piped: bool, line: str, depth: int
    ) -> None:
        words = list(argv)
        self.piped = piped
        for t in targets:
            self._word_path(t, READS if any(t is r for r in self.reads) else STORES)
        while words:
            assign = NAME_VALUE.match(words[0].text)
            if assign:
                self._assignment(assign.group(1), assign.group(2), words[0])
            elif words[0].text not in KEYWORDS:
                break
            words = words[1:]
        if not words:
            return
        for w in argv[
            : len(argv) - len(words)
        ]:  # `KEY_FILE=x program`: the program reads it
            assign = NAME_VALUE.match(w.text)
            if assign:
                value = self._expand(assign.group(2)[:4097])
                if len(value) <= 4096 and not re.search(r"[\n\0]", value):
                    _check_path(value, self.dirs, False)
        names = [os.path.basename(w.text.lstrip("=")) for w in words]
        first = names[0]
        at = self._positions(names, words)
        for k in sorted(at):
            if words[k].dynamic and self._resolved(
                k, words, targets, piped, line, depth, True
            ):
                return
        self._word_paths(names, words, at)
        self._names_stay(names, words)
        self._prints(names, words, max(at, default=0))
        if self.listed and {"xargs", "parallel"} & set(names):
            holder = self._holder(names, [w.text for w in words], max(at, default=0))
            for w in words[1:]:
                if re.search(r"\s", w.text):
                    script = re.sub(
                        rf"{re.escape(holder or '{}')}|\$(?:[@*0-9]|\{{[@*0-9]\}})",
                        self.listed,
                        w.text,
                    )
                    if script != w.text:
                        self.check(script, depth + 1)
        if first == "find":
            for k, n in enumerate(names):
                if n in ("-exec", "-execdir", "-ok", "-okdir"):
                    self._simple(words[k + 1 :], [], False, line, depth)
            return
        if first == "alias":
            for w in words[1:]:
                if ALIASED.search(self.lx._squash(w.text)) or self.risky(w.text):
                    raise Refuse(
                        "a shell alias for git, gh, fnox or doppler hides the command"
                    )
            return
        if first == "trap":
            for w in words[1:]:
                self.check(w.text, depth + 1)
            return
        if first in ("for", "select"):
            self._loop(words)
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
            if name.startswith("git-credential"):
                raise Refuse(NO_CREDENTIAL)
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
                if idx in at or self._names_command(rest, DOPPLER_COMMANDS):
                    self._doppler(rest)
                elif {"run", "secrets"} & {w.text for w in rest}:
                    raise Refuse("agents never read Doppler values")
            else:
                continue
            if idx == 0 and name != "fnox":
                break  # the later words are its arguments

    # -- pieces --

    def _names_stay(self, names: list[str], words: list[Any]) -> None:
        """`find` in a folder with secret files, or `ls *.age`: only when nothing on the command line could use the names."""
        finds = bool({"find", "fd", "fdfind"} & set(names))
        secrets = _secret_files(os.path.expanduser("~"))
        folders = [
            v
            for w in words[1:]
            if finds or w.globby
            for text in self._values(w)
            for v in (_braces(text) if w.globby else [text])
            if v[:1] != "-"
        ]
        for folder in folders:
            paths = _resolve(folder, [self.here] if self.here else [])
            if not finds:  # a link can lead to the secret folder
                paths += [
                    os.path.join(f, os.path.basename(p))
                    for p in paths
                    if not re.search(r"[*?\[]", os.path.dirname(p))
                    for f in sorted(_forms(os.path.dirname(p)))
                ]
            for path in paths:
                why = _exposes(path, False) if finds else None
                if not why and re.search(r"[*?\[]", path):
                    # `fnox/./*.age`, `x/../*.age`, `//`; POSIX keeps two leading slashes.
                    path = "/" + os.path.normpath(path).lstrip("/")
                    level = path.count("/")
                    deep = "**" in path
                    path = path.casefold()
                    if re.search(r"\[[:=.]", path) and "]" in path:  # `[[:alpha:]]`
                        path = (
                            path[: path.index("[")] + "*" + path[path.rindex("]") + 1 :]
                        )
                    shown = any(
                        fnmatch.fnmatchcase(f.casefold(), path)
                        for f in secrets
                        if deep or f.count("/") == level
                    )
                    why = "matches a secret file" if shown else None
                if why and not self._only_shows(self.command):
                    raise Refuse(f"{folder!r} {why}, and the command can use the names")

    def _captured(self, argv: list[Any], word: Any, kept: Any) -> bool:
        """Is what `$(...)` prints in this word only shown or tested?"""
        words = [w for w in argv if w.text not in KEYWORDS]
        names = [m.group(1) for w in words for m in [NAME_VALUE.match(w.text)] if m]
        if len(names) == len(words) and any(w is word for w in words):
            text = re.sub(r"\d?>\s*/dev/null|\d?>&\d", "", self.command)
            text = SHOWN.sub("", text)
            return not any(re.search(rf"\$\{{?[!#]?{n}\b", text) for n in names)
        shows = bool(words) and words[0].text in ("echo", "printf", "[", "[[", "test")
        return shows and any(w is word for w in words) and kept()

    def _written(self, targets: list[Any]) -> list[str]:
        """The files that these redirects write."""
        inputs = [*self.reads, *self.numbers]
        return [
            w.text
            for w in targets
            if not any(w is x for x in inputs) and not w.text.startswith("/dev/")
        ]

    def _piped(
        self, n: int, commands: list[Any], fronts: list[str]
    ) -> tuple[bool, bool, list[str], int]:
        """Follow the pipe behind command n: only text filters? Only a number at the end? Files written, last command."""
        saved: list[str] = []
        short = False
        first = os.path.basename(commands[n][0][0].text) if commands[n][0] else ""
        k = n
        while True:
            argv, targets, _ = commands[k]
            if any(w.subs for w in targets):  # `> >(xargs cat)`
                return False, False, saved, k
            words = [w for w in argv if not NAME_VALUE.match(w.text)]
            texts = [w.text for w in words if w.text not in KEYWORDS]
            name = os.path.basename(texts[0]) if texts else ""
            plain = [x for x in texts[1:] if x[:1] != "-"]
            if k > n:
                scripted = name in ("sed", "awk") and (
                    len(plain) == 1
                    and PLAIN_SCRIPT.fullmatch(plain[0])
                    and all(x in ("-n", "-E", "-r") for x in texts[1:] if x[:1] == "-")
                )
                if any(w.dynamic or w.subs for w in words) or (
                    name not in FILTERS and not scripted
                ):
                    return False, False, saved, k
                output = any(re.match(r"-[a-zA-Z]*o|--o", x) for x in texts[1:])
                if "--files0-from" in " ".join(texts):  # reads the files themselves
                    return False, False, saved, k
                if not short and (
                    name in ("tee", "uniq") or (name == "sort" and output)
                ):
                    saved += [
                        re.sub(r"^(?:-[a-zA-Z]*o|--output=)", "", x) for x in texts[1:]
                    ]
                short = short or name == "wc"
                short = short or (
                    first == "du" and texts in (["cut", "-f1"], ["awk", "{print $1}"])
                )
            elif name == "stat":
                form = re.search(
                    r"(?:^| )(?:-c|--format|--printf)[ =]?(.*)", " ".join(texts)
                )
                short = bool(form) and not re.search(r"%[-\d.]*[nN]", form.group(1))
            if not short:  # `wc -l > n` saves a number, `tee l | wc -l` the path
                saved += self._written(targets)
            if k + 1 == len(commands) or fronts[k + 1] not in ("|", "|&"):
                return True, short, [x for x in saved if x and x[:1] != "-"], k
            k += 1

    def _group_end(
        self, k: int, commands: list[Any], between: list[str], fronts: list[str]
    ) -> int:
        """Where the output of the group around command k goes on: at its `}`, or at what follows its `)`. 0: nowhere."""
        words = brackets = 0
        for j in range(k + 1, len(commands)):
            argv, targets, _ = commands[j]
            closed = False
            for c in between[j]:
                brackets += (c == "(") - (c == ")")
                if brackets < 0:
                    brackets, closed = 0, True
            if closed and not argv and targets:  # `( ... ) > file`
                return j
            if closed and fronts[j] in ("|", "|&"):
                return j - 1
            first = argv[0].text if argv else ""
            if first in CLOSERS:
                words -= 1
                if words < 0:
                    return j
            words += sum(w in GROUPS for w in self._leading(argv))
        return 0

    def _read_again(self, saved: list[str]) -> bool:
        """Can something on the command line read the paths from one of these files?"""
        if self.reads_list:
            return True
        names = {os.path.basename(x) for x in saved}
        for m in RUNS_FILE.finditer(self.command):
            words = set(re.split(r"[\s/'\"=]+", m.group(1)))
            if (
                not m.group(1).strip()
                or re.search(r"[$*?`]", m.group(1))
                or words & {*names, "-c", "-e"}
            ):
                return True
        return False

    def _stays(
        self,
        n: int,
        commands: list[Any],
        between: list[str],
        fronts: list[str],
        in_function: bool,
        outer: Any,
    ) -> bool:
        """Does what this command prints only reach the terminal?"""
        at = n
        while True:
            filters, short, saved, k = self._piped(at, commands, fronts)
            if not filters or (saved and self._read_again(saved)):
                return False
            if short and not saved:  # a number or a size, no path
                return True
            at = self._group_end(k, commands, between, fronts)
            if not at:
                break
        if in_function:  # `$(f)`, `f | ...`, `f > ...` hand on what `f` prints
            called = "|".join(map(re.escape, self.functions))
            if self.reads_list or re.search(
                rf"(?:\$\(|`|<\()[^)`$]*(?<![\w-])(?:{called})(?![\w-])"
                rf"|(?<![\w-])(?:{called})(?![\w-])[^;&|\n]*(?:\|(?!\|)|>)",
                self.command,
            ):
                return False
        return bool(outer())

    def _prints(self, names: list[str], words: list[Any], last: int) -> None:
        """`echo ~/.config/fnox`: only when the printed path stays on the terminal."""
        name = names[last]
        if name not in (KEEPS_LAST if self.uses_last else PRINTERS):
            return
        ls = name == "ls"
        whole = ls and any(LS_NAMES.match(w.text) for w in words[last + 1 :])
        # One path in `X=$(realpath path)`: X is known, and its use is checked.
        known = (
            self.exact
            and len(words)
            == last + 1 + sum(w.text[:1] == "-" for w in words[last + 1 :]) + 1
        )
        # `basename` and `dirname` print only a part of the path.
        writes = (
            name not in ("basename", "dirname")
            and not (known and HANDS_ON.fullmatch(name))
            and bool(CHANGES_FILES.search(self.command))
        )
        home = os.path.expanduser("~")
        for w in words[last + 1 :]:
            if ls and not (whole or w.globby or self.uses_last):
                continue
            for text in self._values(w):
                texts = _braces(text) if w.globby else [text]
                for one in [*texts, *(x.partition("=")[2] for x in texts)]:
                    if one[:1] in ("", "-") or re.search(r"\s", one):
                        continue
                    for path in _resolve(one, [self.here] if self.here else []):
                        path = "/" + os.path.normpath(path).lstrip("/")
                        why = _exposes(path, False) or (
                            _protected(path, True) if writes else None
                        )
                        if not why and w.globby and _names_secret_folder(home, path):
                            why = "matches a folder with secret files"
                        if not why:
                            continue
                        stays = not (
                            self.uses_last
                            or (name == "printf" and "-v" in names[last:])
                        )
                        if not (stays and self.kept()) and not self._only_shows(
                            self.command
                        ):
                            raise Refuse(
                                f"{one!r} {why}, and the command can use the printed path"
                            )

    def _only_shows(self, command: str) -> bool:
        """Does the command only show names, on the terminal?"""
        try:
            items = self._items(command)
        except self.lx.LexError:
            return False
        for op, item in zip(items, items[1:]):
            if (
                isinstance(op, str)
                and ">" in op
                and not isinstance(item, str)
                and not re.fullmatch(r"/dev/null|\d|-", item.text)
            ):
                return False
        for argv, targets, _ in self.lx._simple_commands(items):
            words = [w for w in argv if not NAME_VALUE.match(w.text)]
            texts = [w.text for w in words]
            if texts[:1] == ["xargs"]:
                texts = texts[1:]
                if texts[:1] not in (["echo"], ["ls"]):
                    return False
            if texts and texts[0] not in SHOWS_NAMES:
                return False
            if texts[:1] == ["grep"] and any(w.dynamic or w.subs for w in words[1:]):
                return False  # `grep x $D` reads the file that $D names
            if texts[:1] in (["sort"], ["uniq"]) and any(
                t[:1] != "-" or re.match(r"-[a-zA-Z]*o|--[of]", t) for t in texts[1:]
            ):
                return False  # they can write the names to a file, or read the files
            subs = [s for w in [*argv, *targets] for s in w.subs]
            if not all(map(self._only_shows, subs)):
                return False
        return True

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
            inner = names[k + 1 :]
            if "--" in inner and (
                (names[k] == "fnox" and "proxy" in inner)
                or (names[k] == "mise" and {"gate:slot", "probe:hermetic"} & set(inner))
            ):
                k = names.index("--", k) + 1  # all three run the command behind it
                continue
            if names[k] not in WRAPPERS or words[k].dynamic:
                return at
            switches = WRAPPER_SWITCHES.get(names[k], set())
            k += 1
            while k < len(names):
                text = words[k].text
                if text in WRAPPER_VALUE_FLAGS - switches:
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
            flags = {"-R", "--repo"} | FNOX_VALUE_FLAGS | DOPPLER_VALUE_FLAGS
            takes_value = texts[0] in flags
            texts = texts[2:] if takes_value else texts[1:]
        return bool(texts) and texts[0] in commands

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
            if words[k].globby or re.search(rf"[$`{ANY}]", value):
                self._computed(
                    k, words[k].text if ANY in value else value, words, line, runs
                )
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

    # -- what a word stands for --

    def _expand(self, text: str) -> str:
        """The text with the values that are known: HOME, variables of this command line, `${X:-default}` and the
        few substitutions that name a folder. Unknown parts stay as they are."""
        if "$" not in text and "`" not in text:
            return text
        out, i = [], 0
        try:
            while i < len(text):
                if text[i] == "`" and "`" in text[i + 1 :]:
                    end = text.index("`", i + 1) + 1
                    known = self._output(text[i + 1 : end - 1])
                elif text.startswith("$(", i):
                    end = self.lx._balanced(text, i + 2, "(", ")")
                    known = self._output(text[i + 2 : end - 1])
                elif text.startswith("${", i):
                    end = self.lx._balanced(text, i + 2, "{", "}")
                    known = self._parameter(text[i + 2 : end - 1])
                elif m := re.compile(r"\$(\w+)").match(text, i):
                    end = m.end()
                    known = self._variable(m.group(1))
                else:
                    end, known = i + 1, text[i]
                out.append(text[i:end] if known is None else known)
                i = end
        except self.lx.LexError:
            out.append(text[i:])
        return "".join(out)

    def _variable(self, name: str) -> str | None:
        if name in ("PWD", "OLDPWD") and name not in self.vars:
            return (self.here if name == "PWD" else self.before) or None
        return self.vars.get(name)

    def _parameter(self, body: str) -> str | None:
        """The value of `${body}`, or None."""
        m = re.fullmatch(r"(\w+)\[[^\]]*\]", body)
        if m:  # only what `mapfile` read; the other arrays are not followed
            listed = self.vars.get(m.group(1)) or ""
            return listed if ANY in listed else None
        m = re.fullmatch(r"(\w+)(?:(:?[-=?+])(.*))?", body, re.S)
        if not m:
            return None
        name, op, other = m.groups()
        value = self._variable(name)
        if op and (op[-1] == "+" or (op[-1] in "-=" and not value)):
            value = os.path.expanduser(self._expand(self.lx._squash(other)))
            if op[-1] == "=":
                self.vars[name] = value
        return value

    def _output(self, body: str) -> str | None:
        """What a substitution prints, for the few that name a folder."""
        text = re.sub(r"\s*2>\s*/dev/null|\s*\|\|\s*pwd\s*$", "", body).strip()
        if re.fullmatch(r"pwd(?: -[LP])?", text):
            return self.here or None
        if re.fullmatch(r"mktemp(?:\s+-[a-z]+|\s+/tmp/[\w./-]+)*", text):
            return "/tmp/mktemp.d"
        m = re.fullmatch(
            r"git(?:\s+-C\s+([^\s$`]+))?\s+rev-parse\s+--show-toplevel", text
        )
        if not m:
            return self._names_from(text) or None
        start = _resolve(
            self.lx._squash(m.group(1) or "."), [self.here] if self.here else []
        )
        if not start:
            return None
        folder = top = os.path.normpath(start[0])
        while not os.path.exists(os.path.join(folder, ".git")):
            if folder == os.path.dirname(folder):
                return top
            folder = os.path.dirname(folder)
        return folder

    def _names_from(self, body: str) -> str:
        """The pattern of the file names that a substitution such as `$(find x | head -1)` prints, or ``."""
        if not LISTERS.search(body) and (
            not HANDS_ON.search(body)
            or CHANGES_TEXT.search(body)  # `echo x | sed ...` prints another path
        ):
            return ""
        listed = ""
        try:
            for argv, _, sep in self.lx._simple_commands(self._items(body)):
                listed = self._handed_on(argv, listed if sep in ("|", "|&") else "")
        except self.lx.LexError:
            return ""
        return listed

    def _handed_on(self, argv: list[Any], listed: str) -> str:
        """The pattern of the file names that this command prints: its own, or those of the pipe it filters."""
        words = list(argv)
        while words and (words[0].text in KEYWORDS or NAME_VALUE.match(words[0].text)):
            words = words[1:]
        names = [os.path.basename(w.text) for w in words]
        if not names:
            return ""
        last = max(self._positions(names, words), default=0)
        name, texts = names[last], [w.text for w in words]
        plain = [k for k in range(last + 1, len(words)) if not texts[k].startswith("-")]
        wanted, depth = "*", 99
        if name == "find":
            end = next(
                (k for k in range(last + 1, len(words)) if texts[k][:1] in "-(!"),
                len(words),
            )
            plain = list(range(last + 1, end))
            tests = [k for k in range(end, len(words)) if texts[k - 1] in NAME_TESTS]
            if len(tests) == 1 and not FIND_LOGIC & set(texts):
                wanted = "*" if words[tests[0]].dynamic else texts[tests[0]]
            for flag, value in zip(texts, texts[1:]):
                if flag == "-maxdepth" and value.isdigit():
                    depth = int(value)
        elif name in SEARCHERS and (
            name in ("fd", "fdfind") or any(map(LISTS_FILES.match, texts[last + 1 :]))
        ):
            acts: dict[int, frozenset[str]] = {}
            rest = self._searched(name, texts, plain, acts)
            folders = [k for k, act in acts.items() if act == SEARCHES]
            if name in ("fd", "fdfind"):
                patterns = [k for k in plain if acts.get(k) == NAMES]
                pattern = next(
                    (
                        k
                        for k in patterns
                        if texts[k - 1] not in SEARCH_VALUE_FLAGS["fd"]
                    ),
                    0,
                )
                if re.fullmatch(r"[\w-]+(?:\.[\w-]+)*", texts[pattern]) and pattern:
                    wanted = f"*{texts[pattern].replace('.', '?')}*"
            plain = rest + folders
        elif name in NO_NAMES or "xargs" in names[: last + 1]:
            return listed if name == "ls" else ""
        elif name in ("echo", "printf", "readlink", "realpath") or (
            name == "ls" and any(map(LS_NAMES.match, texts[last:]))
        ):
            for k in plain:
                for text in self._marked(words[k]):
                    if re.search(r"\s", text):
                        continue
                    for path in _resolve(text, [self.here or "."]):
                        try:
                            _judge(path, BELOW | STORES, self.here, [])
                        except Refuse:  # the receiver decides whether that matters
                            return path
            return listed
        else:
            return listed
        only_files = name not in ("fd", "fdfind", "find") or any(
            flag in ("-type", "-t", "--type") and value == "f"
            for flag, value in zip(texts, texts[1:])
        )
        roots = [r for k in plain for r in self._marked(words[k])] or ["."]
        full = [r for root in roots for r in _resolve(root, [self.here or "."])]
        for (
            folder
        ) in full:  # with several folders the one that leads to a protected file counts
            if UNKNOWNS.search(folder):
                return f"{folder.rstrip('/')}/{ANY}"
            found = _found_below(
                os.path.expanduser("~"), folder, wanted, depth, only_files
            )
            if found:
                return found
        return ""

    def _values(self, word: Any) -> list[str]:
        """What the word can stand for with the values that this command line gave its variables."""
        text = word.text
        names = [n for n in dict.fromkeys(VARIABLE.findall(text)) if self.past.get(n)]
        out = [self._expand(text)]
        if not names:
            return out
        kept = dict(self.vars)
        choices = [
            list(dict.fromkeys([*self.past[n], *filter(None, [kept.get(n)])]))
            for n in names
        ]
        size = 1
        for c in choices:
            size *= len(c)
        if size <= 256:
            combinations = itertools.product(
                *[[*zip([n] * len(c), c)] for n, c in zip(names, choices)]
            )
        else:  # each variable on its own
            combinations = iter([((n, v),) for n, c in zip(names, choices) for v in c])
        for values in combinations:
            self.vars.update(values)
            out.append(self._expand(text))
            self.vars = dict(kept)
        return list(dict.fromkeys(out))

    def _mark(self, text: str, word: Any) -> str:
        """The expanded text with ANY, SEGMENT and ONE for what is still unknown."""
        expands = word.dq_expand or word.unquoted_expand
        globs = word.globby or word.unquoted_expand
        if not expands and not globs:
            return text
        out, i = [], 0
        while i < len(text):
            end = i + 1
            token = text[i]
            if expands and token in "$`":
                try:
                    if text.startswith(("$(", "${"), i):
                        close = ")" if text[i + 1] == "(" else "}"
                        end = self.lx._balanced(text, i + 2, text[i + 1], close)
                        token = ANY
                    elif token == "`" and "`" in text[end:]:
                        end = text.index("`", end) + 1
                        token = ANY
                    elif m := re.compile(r"\$(?:\w+|[@*#?$!-])").match(text, i):
                        end, token = m.end(), ANY
                except self.lx.LexError:
                    end, token = len(text), ANY
            elif globs and text.startswith("**", i):  # any number of folders, also none
                end = i + 3 if text.startswith("**/", i) else i + 2
                token = ANY if i else "./" + ANY
            elif globs and token == "*":
                token = SEGMENT
            elif globs and token == "?":
                token = ONE
            elif globs and token == "[" and "]" in text[i + 2 :]:
                end, token = text.index("]", i + 2) + 1, ONE
            out.append(token)
            i = end
        return "".join(out)

    def _secret_variable(self, text: str) -> bool:
        """Does the text use a variable that holds command output or, by its name, a secret?"""
        return any(
            name in self.computed or SECRET_NAME.search(name)
            for name in VARIABLE.findall(text)
        )

    def _enter(self, word: Any) -> None:
        """Follow a `cd`. With several possible folders the one that shows secret files counts."""
        found = []
        for value in self._values(word) if word is not None else ["~"]:
            marked = self._mark(value, word) if word is not None else value
            new = map(os.path.normpath, _resolve(value, self.dirs))
            self.dirs = list(dict.fromkeys([*self.dirs, *new]))
            if len(self.dirs) > 512:
                raise Refuse("the command changes the folder too often to check")
            now = _resolve(value, [self.here] if self.here else [])
            known = bool(now) and not UNKNOWNS.search(marked)
            found.append(os.path.normpath(now[0]) if known else "")
        self.before = self.here
        self.here = next((f for f in found if f and _exposes(f, True)), found[0])
        if "" in found:
            self.here = ""

    # -- paths --

    def _act(self, name: str, names: list[str], flags: list[str]) -> frozenset[str]:
        """What this program does with the paths in its arguments."""
        in_place = name in EDITORS_IN_PLACE and any(IN_PLACE.match(f) for f in flags)
        deep = any(RECURSIVE_FLAG.match(f) for f in flags)
        if name in ("find", "fd", "fdfind"):
            if name == "find":
                runs = [
                    n for n in names if re.match(r"-(?:exec|ok|delete|fprint|fls)", n)
                ]
                return UNKNOWN if runs else NAMES
            return SEARCHES if any(FD_RUNS.match(f) for f in flags) else NAMES
        if name == "git":
            sub = self._git_command(names)
            if sub not in GIT_READS:
                return UNKNOWN
            if sub == "grep" and "--no-index" in flags:
                return SEARCHES
            return BELOW if sub in GIT_SWEEPS else READS
        if name == "tar":
            packed = [n for n in names[names.index("tar") + 1 :][:1] if n[:2] != "--"]
            extracts = any("x" in n for n in packed) or any(
                re.match(r"-[a-zA-Z]*x|--(?:extract|get)", f) for f in flags
            )
            return UNKNOWN if extracts else SEARCHES
        if name == "install" and "-d" in flags:
            return NAMES  # it creates folders, like mkdir
        if name in WRITERS:
            return WRITES
        if name in SWEEPERS or (name in SWEEPERS_WITH_FLAG and deep):
            return UNKNOWN if name in ("7z", "zip") else SEARCHES
        if name in NAME_PROGRAMS:
            return NAMES
        writes = (
            in_place
            or (name == "sort" and any(re.match(r"-[a-zA-Z]*o|--o", f) for f in flags))
            or (name == "ruff" and ("format" in names or "--fix" in flags))
        )
        return READS if name in READ_PROGRAMS and not writes else UNKNOWN

    @staticmethod
    def _git_command(names: list[str]) -> str:
        rest = iter(names[names.index("git") + 1 :])
        for n in rest:
            if n in GIT_VALUE_OPTS:
                next(rest, "")
            elif not n.startswith("-"):
                return n
        return "status"  # `git --version`

    def _word_paths(self, names: list[str], words: list[Any], at: set[int]) -> None:
        """Check every word as a path, by what the program does with it."""
        last = max(at, default=0)
        if names[last] in COPIERS:  # `cp x{.bak,}` has a source and a target
            words = [
                part
                for k, w in enumerate(words)
                for part in (self._split(w) if k > last else [w])
            ]
        if names[last] in CONTAINER_PROGRAMS:
            inner = self._inner_command([w.text for w in words], last)
            if inner:
                self._contained(names[inner:], words[inner:])
                names, words = names[:inner], words[:inner]
        if "xargs" in names[:last] or "parallel" in names[: last + 1]:
            words = self._supplied(names, words, last)
        names = names[: last + 1] + [
            os.path.basename(w.text) for w in words[last + 1 :]
        ]
        texts = [w.text for w in words]
        flags = [t for t in texts[last + 1 :] if t.startswith("-")]
        programs = {
            names[k]
            for k in at
            if names[k] not in WRAPPERS
            and not re.fullmatch(r"[\d.]+[smhd]?|", names[k])
        } or {names[last]}
        act: frozenset[str] = frozenset().union(
            *(
                self._act(n, names[last:] if n == names[last] else [n], flags)
                for n in programs
            )
        )
        if "ssh" in programs and self._remote_command(names, words, last):
            return
        plain = [
            k
            for k in range(last + 1, len(words))
            if not texts[k].startswith("-") or texts[k] == "-"
        ]
        acts: dict[int, frozenset[str]] = {k: READS for k in at}
        for k in range(1, last):  # `env PATH=...`, the options of the wrappers
            acts.setdefault(k, NAMES if NAME_VALUE.match(texts[k]) else READS)
        chdirs = self._chdirs(names, words, at)
        swaps = "pushd" in programs and not plain
        if (
            swaps
            or "popd" in programs
            or (programs & {"cd", "pushd"} and "-" in texts[1:])
        ):
            self.here, self.before = self.before, self.here
        elif programs & {"cd", "pushd"}:
            self._enter(words[plain[0]] if plain else None)
        if chdirs and self.lent is None:
            self.lent = self.dirs, self.here
        for k, folder in chdirs:
            self._enter(folder)
            acts[k] = NAMES
        plain = [k for k in plain if k not in dict(chdirs)]
        if programs & SEARCHERS and act != NAMES:
            plain = self._searched(names[last], texts, plain, acts)
            if "search" in act:
                self._current_folder(names[last], [words[k] for k in plain])
        elif "search" in act and "git" in programs:
            self._current_folder("git", [words[k] for k in plain[2:]])
        if names[last] == "find" and act:
            first = next(
                (k for k in range(last + 1, len(words)) if texts[k][:1] in "-(!"),
                len(words),
            )
            acts.update(dict.fromkeys(range(first, len(words)), NAMES))
            if first == last + 1 and self.here:
                _judge(".", act, self.here, self.dirs)
        if INTERPRETER.match(names[last]) or names[last] in self.lx.SHELLS:
            script = self._script_position(texts, last)
            if script:
                acts[script] = READS
        if names[last] in ("bun", "deno", "uv") and "run" in names[last:]:
            k = names.index("run", last) + 1
            while k < len(texts) and texts[k].startswith("-"):
                k += 1
            if k < len(texts) and INTERPRETER.match(names[k]):
                k = self._script_position(texts, k)
            acts[k] = READS
        if names[last] in CONTAINER_PROGRAMS:
            for k in range(last + 1, len(texts)):
                if texts[k - 1] in ("-w", "--workdir") or texts[k][:10] == "--workdir=":
                    acts[k] = NAMES  # a folder in the container
        if act == UNKNOWN:
            for k in range(last + 1, len(texts)):
                if texts[k - 1] in PREFIX_FLAGS or PREFIX_VALUE.match(texts[k]):
                    acts[k] = BELOW | STORES
            self._unnamed_target(names[last], texts[last + 1 :], "/" in texts[last])
        if names[last] == "dd":
            acts.update({k: READS for k in plain if not texts[k].startswith("of=")})
        if programs & FETCHERS:
            for k in plain:
                if "://" in texts[k]:
                    name = os.path.basename(texts[k].split("?")[0])
                    if name and self.here:
                        _judge(name, STORES, self.here, [])
        if programs & COPIERS and not ("install" in programs and "-d" in flags):
            self._copied(names[last], words, texts, flags, plain, acts)
        self._outputs(names, texts, last, plain, acts)
        for k in range(1, len(words)):
            self._word_path(words[k], acts.get(k, act))

    def _outputs(
        self,
        names: list[str],
        texts: list[str],
        last: int,
        plain: list[int],
        acts: dict[int, frozenset[str]],
    ) -> None:
        """The file that a program from the reading lists writes: `uniq IN OUT`, `tree -o OUT`, `tar -cf OUT`."""
        name, rest = names[last], range(last + 1, len(texts))
        if name in FILE_PAIRS:
            files = [k for k in plain if not FILE_PAIRS[name].fullmatch(texts[k - 1])]
            if len(files) > 1:
                acts[files[-1]] = STORES
        flag = OUTPUT_FLAGS.get(name)
        if name == "tar":
            old = texts[last + 1] if rest else ""
            old = old if re.fullmatch(r"[a-zA-Z]+", old) else ""  # `tar cfz OUT`
            if not any(
                re.match(r"-[a-zA-Z]*[cruA]|--(?:create|append|update|conc|cat)", t)
                for t in [*texts[last + 1 :], "-" + old]
            ):
                return
            if "f" in old:
                k = last + 2 + len(re.findall("[bCgHKLNTVX]", old.split("f")[0]))
                if k < len(texts):
                    acts[k] = STORES
        if name == "git" and self._git_command(names) == "config":
            flag = re.compile(r"-f|--file")
            verb = [
                texts[k]
                for k in plain
                if k > names.index("config") and not flag.fullmatch(texts[k - 1])
            ][:1]
            options = [t for t in texts if t[:1] == "-"]
            if any(GIT_CONFIG_READS.fullmatch(t) for t in [*options, *verb]):
                return
        if flag is None:
            return
        for k in rest:
            if flag.fullmatch(texts[k - 1]) or re.match(
                rf"(?:{flag.pattern})(?:=|[/~$.])", texts[k]
            ):
                acts[k] = STORES

    def _unnamed_target(self, name: str, texts: list[str], script: bool) -> None:
        """A program that writes into the current folder without naming it. script: `./x.sh`, named by its path."""
        if not self.here or INTERPRETER.match(name) or name in self.lx.SHELLS:
            return
        flags = [t for t in texts if t.startswith("-")]
        why = None
        if name == "patch":
            named = [
                t
                for before, t in zip(["", *texts], texts)
                if t[:1] != "-"
                and before not in ("-B", "-D", "-F", "-d", "-i", "-p", "-r")
            ]
            if named or any(re.match(r"-d|--directory|--dry-run", f) for f in flags):
                return
            why = _contains_edit_root(self.here, True)
        elif name in ("bsdtar", "tar") or (
            name == "unzip"
            and not any(re.match(r"-[a-zA-Z]*[dlptvZ]", f) for f in flags)
        ):
            why = _contains_edit_root(self.here, True)
        if name not in SHELL_WORDS and not script:
            why = why or _protected(self.here, True)
        if why:
            raise Refuse(f"`{name}` in the current folder is refused: it {why}")

    @staticmethod
    def _split(word: Any) -> list[Any]:
        """The words that a brace expansion makes of this one."""
        if not word.globby or not BRACES.search(word.text):
            return [word]
        out = []
        for text in _braces(word.text):
            out.append(copy.copy(word))
            out[-1].text = text
        return out

    @staticmethod
    def _holder(names: list[str], texts: list[str], last: int) -> str:
        """What stands for a file name in the command of xargs or parallel; empty: the names come last."""
        holder = ""
        runner = next(k for k, n in enumerate(names) if n in ("xargs", "parallel"))
        if names[runner] == "parallel" and any("{}" in t for t in texts):
            holder = "{}"
        for k in range(runner + 1, last + 1):
            m = re.match(r"(?:-I|-i|-J|--replace=?)(.*)", texts[k], re.S)
            if m:
                holder = m.group(1) or (
                    texts[k + 1] if texts[k] in ("-I", "-J") else "{}"
                )
        return holder

    def _supplied(self, names: list[str], words: list[Any], last: int) -> list[Any]:
        """The words of an xargs command with the file names that the pipe supplies."""
        texts = [w.text for w in words]
        listed = self.listed or ANY
        holder = self._holder(names, texts, last)
        if not holder:
            return [*words, self.lx.Word(listed)]
        out = list(words)
        for k in range(last + 1, len(words)):
            if holder in texts[k]:
                out[k] = copy.copy(words[k])
                out[k].text = (
                    listed if texts[k] == holder else texts[k].replace(holder, ANY)
                )
        return out

    def _contained(self, names: list[str], words: list[Any]) -> None:
        """The command that runs in a container. Its `/` is not ours, so only paths below the home folder count
        in full."""
        k = max(self._positions(names, words), default=0)
        act = self._act(names[k], names[k:], [n for n in names if n[:1] == "-"])
        home = os.path.expanduser("~")
        for before, w in zip([None, *words[k:]], words[k:]):
            if (before and before.text in PREFIX_FLAGS) or PREFIX_VALUE.match(w.text):
                self._word_path(w, BELOW | STORES)
                continue
            inside = os.path.expanduser(self._expand(w.text)).startswith(home + "/.")
            self._word_path(w, act if inside else act & {"read", "write"})

    @staticmethod
    def _inner_command(texts: list[str], last: int) -> int:
        """Where the command stands that `docker exec` or `docker run` starts in the container; 0: nowhere."""
        k = last + 1
        while k < len(texts) and texts[k] not in ("exec", "run"):
            if texts[k] in CONTAINER_VALUE_FLAGS:
                k += 1
            elif texts[k][:1] != "-" and texts[k] not in ("container", "compose"):
                return 0
            k += 1
        k += 1
        while k < len(texts) and texts[k].startswith("-"):
            alone = "=" in texts[k] or CONTAINER_SWITCH.fullmatch(texts[k])
            k += 1 if alone else 2
        return k + 1 if k + 1 < len(texts) else 0

    def _remote_command(self, names: list[str], words: list[Any], last: int) -> bool:
        """`ssh host cmd args`: check the words by the program that runs there. False when there is none."""
        start = self._after_host(words[last + 1 :]) + last + 1
        if start >= len(words):
            return False
        for w in words[1:start]:
            self._word_path(w, READS)
        rest = words[start:]
        if not re.search(r"\s", rest[0].text):  # else _runners checks the string
            self._word_paths(names[start:], rest, self._positions(names[start:], rest))
        return True

    @staticmethod
    def _after_host(rest: list[Any]) -> int:
        """The index of the first word after the options and the host of `ssh`."""
        k = 0
        while k < len(rest) and rest[k].text.startswith("-"):
            k += (
                2
                if re.fullmatch(r"-[a-zA-Z]*[BbcDEeFIiJLlmOopQRSWw]", rest[k].text)
                else 1
            )
        return k + 1

    def _chdirs(
        self, names: list[str], words: list[Any], at: set[int]
    ) -> list[tuple[int, Any]]:
        """The folders that `-C` and its long forms name, for the programs that have such an option."""
        found: list[tuple[int, Any]] = []
        k = 1
        while k < len(words):
            owner = names[max((a for a in at if a < k), default=0)]
            text = words[k].text
            glued = CHDIR_GLUED.fullmatch(text)
            if owner == "git" and not text.startswith("-"):
                break  # `git grep -C 3` and `git commit -C HEAD` are something else
            if owner == "git" and text in GIT_VALUE_OPTS - {"-C"}:
                k += 1
            elif owner in CHDIR_PROGRAMS and text in CHDIR_FLAGS:
                k += 1
                if k < len(words):
                    found.append((k, words[k]))
            elif owner in CHDIR_PROGRAMS - {"git"} and glued:
                folder = self.lx.Word(glued.group(1))
                folder.unquoted_expand = words[k].dynamic
                found.append((k, folder))
            k += 1
        return found

    @staticmethod
    def _searched(
        name: str, texts: list[str], plain: list[int], acts: dict[int, frozenset[str]]
    ) -> list[int]:
        """The words of a search that are paths. The pattern and the values of options are not."""
        plain = [k for k in plain if k > 0]
        takes = SEARCH_VALUE_FLAGS.get(name, GREP_VALUE_FLAGS)
        given = False
        for k in range(1, len(texts)):
            flag = texts[k]
            if name in ("fd", "fdfind"):
                if texts[k - 1] in FD_FOLDER_FLAGS and k in plain:
                    plain.remove(k)  # it is searched, but is not the pattern
                    acts[k] = SEARCHES
            elif (
                flag[:2] == "-e"
                or flag.startswith(("--regexp", "--file", "-f"))
                or (name == "ag" and flag == "-g")
            ):
                given = True
            if texts[k - 1] in LINE_COUNTS and not flag.isdigit():
                continue  # the number is optional in ag
            if texts[k - 1] in takes and k in plain:
                plain.remove(k)
                acts[k] = NAMES
        if plain and not given:
            acts[plain[0]] = NAMES
            plain = plain[1:]
        return plain

    def _current_folder(self, name: str, paths: list[Any]) -> None:
        """A search that names no existing path reads the current folder, unless it reads a pipe."""
        if self.piped and name in ("rg", "ag"):
            return
        for w in paths:
            for value in self._values(w):
                if UNKNOWNS.search(self._mark(value, w)) or any(
                    os.path.exists(p) for p in _resolve(value, [self.here or "/"])
                ):
                    return
        _judge(".", SEARCHES, self.here, self.dirs)

    @staticmethod
    def _script_position(texts: list[str], last: int) -> int:
        """Where the script file of an interpreter or shell stands; 0 when it gets code or a module."""
        k = last + 1
        while k < len(texts):
            if re.match(r"-[a-zA-Z]*[cem]$", texts[k]):
                return 0
            if texts[k] in ("-X", "-W", "-o", "-O"):
                k += 1
            elif not texts[k].startswith("-"):
                return k
            k += 1
        return 0

    def _copied(
        self,
        name: str,
        words: list[Any],
        texts: list[str],
        flags: list[str],
        plain: list[int],
        acts: dict[int, frozenset[str]],
    ) -> None:
        """Set what a copy or move does with each path, and check the names that it creates in the target."""
        target, value = -1, None
        if name not in ("rsync", "scp"):
            for k, t in enumerate(texts):
                m = re.match(r"(?:--t[a-z-]*|-[a-zA-Z]*t)(?:=?(.*))", t, re.S)
                if m and k > 0:  # the folder in the flag itself or in the next word
                    target = k if m.group(1) else k + 1
                    if m.group(1):
                        value = self.lx.Word(m.group(1))
                        value.unquoted_expand = words[k].dynamic
        if target < 0 and len(plain) > 1:
            target = plain[-1]
        sources = [k for k in plain if k != target]
        if name in ("cp", "install", "rsync", "scp"):
            deep = name in ("rsync", "scp") or any(
                RECURSIVE_FLAG.match(f) for f in flags
            )
            acts.update(dict.fromkeys(sources, SEARCHES if deep else READS))
        elif name == "ln":
            acts.update(dict.fromkeys(sources, UNKNOWN))
        deletes = any(f.startswith("--del") for f in flags)
        if 0 <= target < len(words):
            acts[target] = WRITES if deletes else STORES
            value = value or words[target]
        whole = any(re.match(r"-[a-zA-Z]*T|--no-target", f) for f in flags)
        folders = self._marked(value) if value is not None else ["."]
        if name in ("rsync", "scp"):
            folders = [f.rpartition(":")[2] for f in folders]
        here = [self.here] if self.here else []
        # Most folders have nothing to do with a protected path; a loop pairs every source with every folder.
        near = {
            f: bool(UNKNOWNS.search(f))
            or not _resolve(f, here)
            or any(
                _protected(p, True) or _contains_edit_root(p, True) or _exposes(p, True)
                for p in _resolve(f, here)
            )
            for f in folders
        }
        seen: set[tuple[str, str]] = set()
        for k in sources:
            for source in self._sources(words[k], name in ("rsync", "scp")):
                inside = whole or (
                    source.endswith("/")
                    if name == "rsync"
                    else re.search(r"(?:^|/)\.{1,2}/?$", source)
                )
                base = "" if inside else os.path.basename(source.rstrip("/"))
                if base and not base.strip(ANY):
                    continue  # `cp "$F" ~/`: nothing is known about the name
                for folder in folders:
                    if not near[folder] and not (
                        base and os.path.islink(_resolve(folder, here)[0] + "/" + base)
                    ):
                        continue
                    if base and (folder, base) in seen and os.path.isfile(source):
                        continue
                    seen.add((folder, base))
                    self._landing(source, folder, base)

    def _sources(self, word: Any, remote: bool) -> list[str]:
        """The texts of a source, with a glob replaced by the files that it matches now. remote: `host:file` is a
        file whose folder is unknown, and the other host expands its globs."""
        out: list[str] = []
        for text in self._marked(word):
            if remote and re.match(r"[^/:]+:", text):
                there = re.sub(r"^[^/:]+:+", "", text)
                for one in _braces(there):
                    one = one.replace("*", SEGMENT).replace("?", ONE)
                    out.append(f"{ANY}/{one}")
                continue
            found: list[str] = []
            if UNKNOWNS.search(text) and ANY not in text:
                plain = text.replace(SEGMENT, "*").replace(ONE, "?")
                for full in _resolve(plain, [self.here] if self.here else []):
                    found += glob.glob(full)
            out += found[:2000] or [text]
        return out

    def _landing(self, source: str, folder: str, base: str) -> None:
        goal = f"{folder}/{base}" if base else folder
        if UNKNOWNS.search(goal) or not (
            os.path.isabs(os.path.expanduser(goal)) or self.here
        ):
            if goal.strip(ANY + "/"):
                _judge(goal, frozenset({"write", "parents", "linked"}), self.here, [])
            return
        here = [self.here] if self.here else []
        origin = "" if UNKNOWNS.search(source) else (_resolve(source, here) or [""])[0]
        for path in _resolve(goal, here):
            why = _lands(origin, path)
            if why:
                raise Refuse(f"{goal!r} {why}")

    def _marked(self, word: Any) -> list[str]:
        """Every text of the word, with its unknown parts marked and its braces expanded."""
        out = []
        for value in self._values(word):
            if not value or len(value) > 4096 or "\n" in value or "\0" in value:
                continue
            marked = self._mark(value, word)
            out += _braces(marked) if word.globby else [marked]
            if f"/{ANY}/" in marked:  # a listed file may stand in the folder itself
                out.append(marked.replace(f"/{ANY}/", "/"))
        return list(dict.fromkeys(out))

    def _word_path(self, word: Any, act: frozenset[str]) -> None:
        """Refuse a word that names a protected path."""
        for text in self._marked(word):
            for piece in _pieces(text):
                key = (piece, act, self.here, len(self.dirs))
                if key in self.passed:
                    continue
                _judge(piece, act, self.here, self.dirs)
                self.passed.add(key)
                if UNKNOWNS.search(piece) and ANY not in piece:
                    self._globbed(piece)

    def _globbed(self, piece: str) -> None:
        """Even a program that only shows names must not hand on the existing secret files behind a glob."""
        plain = piece.replace(SEGMENT, "*").replace(ONE, "?")
        home = os.path.expanduser("~")
        roots = tuple(home + d for d in ("/.config/", "/.local/"))
        for full in map(os.path.normpath, _resolve(plain, self.dirs or ["/"])):
            if full.startswith(roots):
                for path in glob.glob(full):
                    _check_path(path, [], False)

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

    def _loop(self, words: list[Any]) -> None:
        """`for x in a b`, `select x in a b`: the variable has each of the values."""
        if len(words) < 3 or words[2].text != "in":
            return
        name = words[1].text
        for w in words[3:]:
            for value in self._values(w):
                for text in _braces(value) if w.globby else [value]:
                    self._assignment(name, text, w)

    def _declared(self, first: str, words: list[Any]) -> None:
        if first in ("mapfile", "read", "readarray"):  # the value comes from the input
            for w in words[1:]:
                self.vars.pop(w.text, None)
                if self.listed and re.fullmatch(r"\w+", w.text):
                    self.vars[w.text] = self.listed
                    self.past.setdefault(w.text, []).append(self.listed)
        if first not in DECLARERS:
            return
        for w in words[1:]:
            m = NAME_VALUE.match(w.text)
            if m:
                self._assignment(m.group(1), m.group(2), w)

    @staticmethod
    def _runs(code: str, at: int, writes: bool) -> bool:
        """Is the script named at this place run or imported by the code, not written?"""
        return bool(
            RUNS_SCRIPT.search(code[max(0, at - 90) : at])
            or (not writes and _found(r"run_path|spec_from_file", code))
        )

    @staticmethod
    def _used(what: str, code: str, name: str) -> bool:
        """Does the code do this with the variable?"""
        return _found(what.replace("NAME", re.escape(name)), code)

    def _code_paths(self, code: str, depth: int) -> None:
        """The paths in the string literals of interpreter code, also when `/`, `,` or `+` joins them."""
        writes = bool(WRITE_CODE.search(code))
        sweeps = bool(SWEEP_CODE.search(code))
        run: list[str] = []
        end = 0
        judged: set[Any] = set()
        replaced = glued = False
        folders: dict[str, str] = {}  # the paths that the code stored in variables
        for m in CODE_STRING.finditer(code):
            between, end = code[end : m.start()], m.end()
            text = m.group(2)
            if CODE_RUNS_STRING.search(between) and re.search(r"\s", text):
                self.check(text, depth + 1)
            joined = CODE_JOIN.fullmatch(between)
            # The folder that an earlier line stored in the variable in front of this literal.
            before = re.search(
                r"\b(\w+)\s*(?:/|\+|,|\.joinpath\()\s*[frbu]{0,2}$", between
            )
            stored = folders.get(before.group(1), "") if before and not joined else ""
            # `text.replace("a", "b")` names no file; `path.replace("a")` with one argument moves one.
            replaced = (
                bool(re.match(r"\s*,", code[end : end + 9]))
                if between.endswith(".replace(") and not between.endswith("os.replace(")
                else replaced and between.strip() == ","
            )
            if replaced:
                run = []
                continue
            if not joined or len(run) > 8:
                run = [stored] if stored else []
                # `home + "/.x"` is no absolute path.
                glued = between.rstrip().endswith(("+", "."))
            text = re.sub(
                r"\$?\{(\w+)\}|\$(\w+)",
                lambda v: folders.get(v.group(1) or v.group(2), v.group(0)),
                text,
            )
            text = re.sub(r"\$?\{[^{}]*\}|\$\w+(?:\{\w*\})?|%s", ANY, text)
            text = text.replace("**/", ANY).replace("*", SEGMENT).lstrip("<>+| ")
            if re.search(r"home\(\)\s*\.rglob\(\s*$", between):
                text = f"~/{ANY}{text}"
            if not text or len(text) > 512 or re.search(r"\s|^-", text):
                run = []
                continue
            glue = "" if "+" in between[-6:] and text[:1] != "/" and not stored else "/"
            run = [r.rstrip("/") + glue + text.lstrip("/") for r in run] + [text]
            line = code[code.rfind("\n", 0, m.start()) + 1 :].partition("\n")[0]
            here_writes = _found(WRITE_CODE, line)
            # The statement in front of the literal: `p = join(home, "x"); other("y")` stores only "x".
            statement = re.split(r"[;\n]", code[max(0, m.start() - 400) : m.start()])[
                -1
            ]
            named = CODE_ASSIGN.match(statement)
            name = named.group(1) if named else ""
            if name and text == "HOME":
                folders[name] = "~"
            elif name and re.search(r"[/~]|^\.", run[0]):
                folders[name] = run[0]
            act = READS
            if writes and not (
                (_found(READ_CODE, line) and not here_writes)
                or (text.endswith(".py") and self._runs(code, m.start(), here_writes))
            ):
                act |= STORES
                if _found(MOVE_CODE, line) or (name and self._used(MOVED, code, name)):
                    act |= {"parents"}
            if sweeps and (
                FOLDER_CALL.search(between)
                or any(r.rstrip("/").endswith(SECRET_FOLDERS) for r in run)
                or _found(COPIES_TREE, line)
                or (name and self._used(TREE_READ, code, name))
            ):
                act |= {"sweep"}
            exact = (
                not glued
                and not UNKNOWNS.search(run[0])
                and os.path.isabs(run[0])
                and os.path.exists("/" + run[0].split("/")[1])
            )
            anchored = {"parents", "sweep"} & act and re.search(r"home|~", line, re.I)
            for path in run:
                if (path, act) in judged:
                    continue
                judged.add((path, act))
                if path.strip(ANY + "/."):
                    _judge(path, act, self.here, self.dirs)
                if not exact and ("/" in path or (anchored and path[0] == ".")):
                    why = _pattern_refusal(
                        _spread(ANY + "/" + path.lstrip("/~"), "")[0], act
                    )
                    if why:
                        raise Refuse(
                            f"the code names {UNKNOWNS.sub('*', path)!r}, which {why}"
                        )

    @staticmethod
    def _mise_tasks(rest: list[str]) -> list[str]:
        """The task of `mise run x`, `mise r x` or `mise x`, or the words after `mise watch`."""
        k, info = 0, False
        while k < len(rest) and rest[k] != "--":
            text = rest[k]
            if text in MISE_VALUE_FLAGS:
                k += 1
            elif text in ("watch", "w"):  # without values such as `-w '**'`
                before = zip(rest[k:], rest[k + 1 :])
                return [t for flag, t in before if flag[:1] != "-" or ":" in t]
            elif text in ("t", "task", "tasks"):
                info = True  # without `run` it only describes the task
            elif text in ("run", "r"):
                info = False
            elif text[:1] != "-":
                return [] if info else [text]
            k += 1
        return []

    def _asked(self, names: list[str], words: list[Any]) -> None:
        """Commands that Claude asks about. Nobody answers here, so they are refused."""
        texts = [w.text for w in words]
        if "mise" in names or "dotfiles-sanctioned" in names:
            if ":::" in texts:
                raise Refuse("`:::` starts a second mise task that no rule has checked")
            if {"container:up", "container:down"} & set(texts):
                raise Refuse(
                    "agents rebuild a project guest only with "
                    "`~/.local/bin/dotfiles-sanctioned container:project-up <repo>`"
                )
            launcher = os.path.join(
                os.path.expanduser("~"), ".local/bin/dotfiles-sanctioned"
            )
            for k, name in enumerate(names):
                if name == "dotfiles-sanctioned":
                    path = os.path.expanduser(self._expand(texts[k]))
                    if "/" in path and os.path.normpath(path) != launcher:
                        raise Refuse(f"use the managed launcher, not {texts[k]!r}")
                elif name == "mise":
                    tasks = self._mise_tasks(texts[k + 1 :])
                    for w in words[k + 1 :]:  # `mise run $T` with a known value
                        if w.text in tasks and w.dynamic:
                            tasks += self._values(w)
                    tasks = [part for t in tasks for part in _braces(t)]
                    managed = [
                        name
                        for name in sorted(LAUNCHER_TASKS)
                        if any(fnmatch.fnmatchcase(name, t) for t in tasks)
                    ]
                    if managed and "--help" not in texts:
                        raise Refuse(
                            f"run `~/.local/bin/dotfiles-sanctioned {managed[0]}`, never `mise run {managed[0]}`"
                        )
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
                self.check(" ".join(w.text for w in rest), depth + 1, moves=True)
            elif name in shells:
                self._shell(rest, targets, piped or "xargs" in names[:k], line, depth)
            elif name in (".", "source") and k in at:
                self._script_input(rest, targets, piped, line, depth, moves=True)
            elif name in self.lx.STRING_RUNNERS or name in ("parallel", "at", "batch"):
                for w in rest:
                    if re.search(r"\s", w.text):
                        self.check(w.text, depth + 1)
                if k in at and self._takes_script(name, rest):
                    fed = [t for t in targets if any(t is r for r in self.reads)]
                    self._script_input([], fed, piped, line, depth)
            elif name in ("herdr-app", "hc"):
                self._herdr(name, rest, depth)
            elif INTERPRETER.match(name):
                code = [w.text for w in [*targets, *rest]]
                if piped and all(w.text.startswith("-") for w in rest):
                    code.append(line)  # the program comes from the pipe
                for c in code:
                    if re.search(r"[\s(]", c):
                        self._code_paths(c, depth)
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
            if words[i - 1].text == "-c" and any(map(INTERPRETER.match, names[:i])):
                continue  # code, checked above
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
        found, script = self.lx.shell_script(rest)
        if found:
            if script is not None:
                if (script.dynamic or fed) and self.risky(line):
                    raise Refuse(
                        "a shell script built from other input could run git or gh"
                    )
                self.check(script.text, depth + 1)
            return
        self._script_input(rest, targets, fed, line, depth)

    def _shell_reads(self, command: str) -> bool:
        """Does a shell in this remote command read its script from the standard input?"""
        try:
            commands = self.lx._simple_commands(self._items(command))
        except self.lx.LexError:
            return True
        for (
            argv,
            _,
            _,
        ) in commands:  # `cd x && bash -s`, `sudo bash -s`, `{ A=1 bash; }`
            words = argv
            while words and (
                words[0].text in OPENERS or NAME_VALUE.match(words[0].text)
            ):
                words = words[1:]
            names = [os.path.basename(w.text) for w in words]
            for k in self._positions(names, words):
                if k < len(names) and names[k] in self.lx.SHELLS:
                    given, script = self.lx.shell_script(words[k + 1 :])
                    if not given or (script and self._shell_reads(script.text)):
                        return True
        return False

    def _takes_script(self, name: str, rest: list[Any]) -> bool:
        """Does this program, started without a command, run its standard input as a shell script?"""
        texts = [w.text for w in rest]
        if name == "ssh":
            remote = " ".join(texts[self._after_host(rest) :])
            return not remote.strip() or self._shell_reads(remote)
        if name in ("su", "runuser", "script"):
            return not any(re.match(r"-[a-zA-Z]*c|--command", t) for t in texts)
        return name in ("at", "batch")

    def _script_input(
        self,
        rest: list[Any],
        targets: list[Any],
        fed: bool,
        line: str,
        depth: int,
        moves: bool = False,
    ) -> None:
        """A script from a here-document, a here-string, a pipe or `<(...)`."""
        for t in targets:
            self.check(t.text, depth + 1, moves=moves)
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

    @staticmethod
    def _doppler(rest: list[Any]) -> None:
        texts = [w.text for w in rest]
        while texts and texts[0].startswith("-"):
            takes_value = texts[0] in DOPPLER_VALUE_FLAGS
            texts = texts[2:] if takes_value else texts[1:]
        if texts and texts[0] not in DOPPLER_ALLOWED:
            raise Refuse("agents never read Doppler values")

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
        if sub.text == "credential" or sub.text.startswith("credential-"):
            raise Refuse(NO_CREDENTIAL)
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
            if len(found) == 1 and GH_ALLOWED.get(w.text) == ANY_VERB:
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
        if noun == "discussion" and any("--delete" in w.text for w in rest[i:]):
            raise Refuse("`gh discussion comment` must not delete a comment")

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


def _parsed(value: Any) -> Any:
    """The arguments of an MCP call, which can be JSON text."""
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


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
        mcp = tool == "call_mcp_tool"
        if mcp and isinstance(args, dict):
            tool = str(args.get("ToolName") or args.get("tool_name") or "")
            args = {k: _parsed(v) for k, v in args.items()}
        paths = list(_paths_in(args, every=mcp))
        listed = tool in FILE_TOOLS or tool in SEARCH_TOOLS
        if not paths and listed and not mcp:
            raise Refuse(f"{tool} names no path that can be checked")
        reads = READING_TOOL.search(tool) and not WRITING_TOOL.search(tool)
        writes = FILE_TOOLS.get(tool, not reads)
        act = STORES if writes else NAMES
        if (tool not in FILE_TOOLS and WRITING_TOOL.search(tool)) or (mcp and writes):
            act = act | {"parents"}
        if tool in SEARCH_TOOLS or (mcp and not NAMING_TOOL.search(tool)):
            act = act | BELOW
        for p in paths:
            resolved = _resolve(p, bases)
            if listed and not resolved:
                raise Refuse(f"{p!r} is relative and the working directory is unknown")
            _check_path(p, bases, writes)
            for path in resolved:
                why = _refusal(path, act)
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
    folders = {lexer.agy_cwd(payload)}
    if not cwd:  # agy names the folder only in workspacePaths
        roots = payload.get("workspacePaths")
        for root in roots if isinstance(roots, list) else []:
            if isinstance(root, str) and root:
                folders.add(lexer.agy_cwd({**payload, "cwd": root}))
        folders = {f for f in folders if f} or {""}
    for folder in sorted(folders):
        CommandCheck(lexer, folder).check(command)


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
