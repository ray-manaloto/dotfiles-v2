#!/usr/bin/env python3
"""Antigravity PreToolUse guard that replaces the approval prompts of an unattended session (#1113, #1154).

Under toolPermission "always-proceed" nothing asks, and agy has no counterpart of Claude's auto-mode check.
This hook refuses what Claude denies, asks about or leaves to that check. It decides on parsed shell words
(the lexer of gh-flag-guard.py, loaded from the same directory), never on text patterns over the raw line:

* git: push, send-pack, http-push, subtree/lfs push and aliases, behind any global option or wrapper;
* gh: only the commands on Claude's allow list (GH_ALLOWED), `gh api` reads and literal GraphQL queries,
  never GH_HOST. The file flags of the publishing verbs belong to gh-flag-guard.py --harness agy;
* fnox and doppler commands that print secrets, and the commands that Claude asks about;
* read_file, write_file and edit_file on the paths that Claude's Read and Edit rules deny, and the same
  paths as words of a shell command.

It cannot see inside a script file or a decoder piped into a shell. agy runs the tool when a hook crashes or
times out, so every internal error is answered with a deny and the time budget is far below the hook timeout.
Stdlib only; Python 3.9 syntax.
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

TIME_BUDGET = 4  # seconds; the hook timeout in hooks.json is 10
MAX_DEPTH = 6
# File tools (current and retired names) and whether they write.
FILE_TOOLS = {
    "read_file": False,
    "view_file": False,
    "write_file": True,
    "edit_file": True,
    "write_to_file": True,
    "replace_file_content": True,
    "multi_replace_file_content": True,
}
PATH_KEYS = {"Path", "AbsolutePath", "TargetFile", "path", "file_path"}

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
        "sed",
        "perl",
        "unlink",
        "shred",
    ]
)
FNOX_SECRET = set(["get", "exec", "export", "edit", "tui", "mcp", "push", "env"])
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
INTERPRETER = re.compile(r"^(?:python[\d.]*|perl|ruby|node|osascript|php|lua)$")
CODE_FLAGS = {"-c", "-e", "-E", "--eval", "-r", "-p", "--print"}
RUNS_CODE = re.compile(r"subprocess|system|popen|exec|spawn|check_call|`", re.I)
GIT_PUSH_TEXT = re.compile(r"\bgit\b.*\b(?:push|send-pack|http-push|alias)\b", re.S)
SEPARATOR_PREFIX = re.compile(r"(?:[;|()\n]|&&|&(?!>))+")
NAME_VALUE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$", re.S)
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


def _check_path(raw: str, bases: list[str], writes: bool) -> None:
    text = raw[len("file://") :] if raw.startswith("file://") else raw
    text = os.path.expanduser(text)
    paths = [text] if os.path.isabs(text) else [os.path.join(b, text) for b in bases]
    for path in paths:
        why = _protected(path, writes)
        if why:
            raise Refuse(f"{raw!r} {why}")


def _paths_in(args: Any) -> Iterable[str]:
    if isinstance(args, dict):
        for key, value in args.items():
            if key in PATH_KEYS and isinstance(value, str) and value:
                yield value
            elif isinstance(value, (dict, list)):
                yield from _paths_in(value)
    elif isinstance(args, list):
        for value in args:
            yield from _paths_in(value)


# --- shell commands --------------------------------------------------------------------------------------


class CommandCheck:
    def __init__(self, lexer: Any, cwd: str) -> None:
        self.lx = lexer
        self.cwd = cwd

    def risky(self, text: str) -> bool:
        return bool(
            GIT_PUSH_TEXT.search(self.lx._squash(text)) or self.lx._mentions_gh(text)
        )

    def check(self, command: str, depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            raise Refuse("the command nests too deeply to check")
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
        for item in items:
            if not isinstance(item, str):
                for sub in item.subs:
                    self.check(sub, depth + 1)
        for argv, targets, sep in self.lx._simple_commands(items):
            self._simple(argv, targets, sep in ("|", "|&"), command, depth)

    def _simple(
        self, argv: list[Any], targets: list[Any], piped: bool, line: str, depth: int
    ) -> None:
        words = list(argv)
        for t in targets:
            self._word_path(t, True)
        while words:
            assign = NAME_VALUE.match(words[0].text)
            if assign:
                self._assignment(assign.group(1), assign.group(2))
            elif words[0].text not in KEYWORDS:
                break
            words = words[1:]
        if not words:
            return
        names = [os.path.basename(w.text.lstrip("=")) for w in words]
        first = names[0]
        for w in words[1:]:
            self._word_path(w, first in WRITERS)
        if first == "find":
            for k, n in enumerate(names):
                if n in ("-exec", "-execdir", "-ok", "-okdir"):
                    self._simple(words[k + 1 :], [], False, line, depth)
            return
        if words[0].dynamic and (
            any(n in GIT_PUSHES for n in names[1:]) or GIT_PUSH_TEXT.search(line)
        ):
            raise Refuse("a computed command could run git push")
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
        self._asked(names, words)
        self._runners(names, words, targets, piped, line, depth)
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
                if any(w.text.startswith("GH_HOST=") for w in words[:idx]):
                    raise Refuse("GH_HOST sends gh to another host")
                self._gh(rest, via_xargs)
            elif name == "fnox":
                self._fnox(rest)
            elif name == "doppler":
                if any(w.text in ("run", "secrets") for w in rest):
                    raise Refuse("agents never read Doppler values")
            else:
                continue
            if idx == 0 and name != "fnox":
                break  # the later words are its arguments

    # -- pieces --

    def _word_path(self, word: Any, writes: bool) -> None:
        text = word.text
        if text.startswith("-") and "=" in text:
            text = text.partition("=")[2]
        text = re.sub(r"^\$(?:HOME\b|\{HOME\})", "~", text.lstrip("@"))
        if not text or len(text) > 4096 or "\n" in text or "\0" in text:
            return
        candidates = [text]
        if word.globby:
            home = os.path.expanduser("~")
            full = os.path.normpath(
                os.path.join(self.cwd or "/", os.path.expanduser(text))
            )
            if full.startswith(tuple(home + d for d in ("/.config/", "/.local/"))):
                candidates.extend(glob.glob(full))
        for c in candidates:
            _check_path(c, [self.cwd] if self.cwd else [], writes)

    def _assignment(self, name: str, value: str) -> None:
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
                self._assignment(m.group(1), m.group(2))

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
            elif name in self.lx.STRING_RUNNERS or name == "parallel":
                for w in rest:
                    if re.search(r"\s", w.text):
                        self.check(w.text, depth + 1)
            elif name in ("herdr-app", "hc"):
                self._herdr(name, rest, depth)
            elif INTERPRETER.match(name):
                code = [t.text for t in targets]
                code += [
                    w.text
                    for i, w in enumerate(rest)
                    if i and rest[i - 1].text in CODE_FLAGS
                ]
                if any(RUNS_CODE.search(c) and self.risky(c) for c in code):
                    raise Refuse(f"`{name}` code that runs git or gh cannot be checked")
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
        for t in targets:
            self.check(t.text, depth + 1)
        if fed and self.risky(line):
            raise Refuse("a shell reading its script from a pipe could run git or gh")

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
        texts = [w.text for w in rest]
        if "--" in texts:
            texts = texts[: texts.index("--")]
        if "proxy" in texts:
            return
        if FNOX_SECRET & set(texts) or any(t.startswith("--values") for t in texts):
            raise Refuse("agents never print or export fnox secrets")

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
    if tool in FILE_TOOLS:
        roots = payload.get("workspacePaths")
        bases = [cwd] if cwd else []
        if isinstance(roots, list):
            bases += [r for r in roots if isinstance(r, str)]
        paths = list(_paths_in(args))
        if not paths:
            raise Refuse(f"{tool} names no path that can be checked")
        for p in paths:
            _check_path(p, bases, FILE_TOOLS[tool])
        return
    if tool != "run_command":
        return
    command = args.get("CommandLine") if isinstance(args, dict) else None
    if not isinstance(command, str):
        raise Refuse("run_command has no command line")
    # These repair a broken installation (a missing lexer), so they need no lexer.
    if re.fullmatch(r"mise (?:install|doctor|dot apply)", command.strip()):
        return
    CommandCheck(_load_lexer(), cwd).check(command)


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
