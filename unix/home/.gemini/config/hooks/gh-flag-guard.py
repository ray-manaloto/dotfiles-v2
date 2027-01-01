#!/usr/bin/env python3
"""PreToolUse guard for gh flags that permission globs cannot see (Claude + Antigravity; #1059, #1113).

With classifyAllShell enabled, auto mode checks even explicitly allowed gh commands. Text globs
cannot hold a flag rule, because shell quoting splits it (`--body-""file`, `'-d'`, `-\\d`, `{-d,}`).
This hook lexes the Bash command the way the shell will (quotes, escapes, line continuations,
substitutions, redirects) and records, per word, whether any part of it is expanded by the shell.
It then:

* denies `gh pr close` with `-d`/`--delete-branch` (a remote ref deletion);
* denies the file-reading flags of the publishing verbs (`-F`/`--body-file`, `--recover`, `--attach`
  on `gh issue|pr create|comment|edit|review` and on every `gh discussion` verb) unless the file
  already exists and resolves inside the session's working directory, a temp directory, or the
  dotfiles scratch root (DOTFILES_SCRATCH_ROOT), and gh is the first command on the line;
* denies, on those verbs, any word the shell could turn into a flag (unquoted `$`, globs, brace
  expansion, `~` forms), except a double-quoted expansion that is the value of a string flag;
* denies a gh command whose command name, noun or verb is computed by the shell;
* denies a merge (`gh pr merge`, `pr:finish`) whose exit code a later part of the line hides (#1847).

gh is found anywhere in a simple command (after `env`, `nice -n 5`, `xargs -n 1`, `eval`, `{`, `!`),
and shell, `eval` and substitution bodies are checked recursively. It fails closed: a command that
mentions gh and cannot be lexed is denied. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import tempfile

SEPARATORS = {";", "&", "|", "&&", "||", "|&", ";;", "(", ")", "\n"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval"}
# Programs that run a command string they are given (not an argv): a gh inside must be checked.
STRING_RUNNERS = {"ssh", "watch", "script", "tmux", "screen", "su", "runuser"}
# Interpreters whose code could run gh: a gh mention in their arguments is refused.
INTERPRETERS = {"python", "python3", "perl", "ruby", "node", "osascript", "php", "lua"}
# A word that is exactly a guarded noun (after a computed command word, it could be gh's).
# Scripts hidden from this guard entirely (no gh text: a decoder piped into a shell, a script
# file, interpreter code) match no allow rule, so the auto-mode classifier still decides them.
NOUN_WORD = re.compile(r"^(?:pr|issue|discussion)$")
NOUN_IN_TEXT = re.compile(r"\b(?:pr|issue|discussion)\b")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GH_LOOSE = re.compile(r"(?:^|[^A-Za-z0-9_.-])g+h+(?:$|[^A-Za-z0-9_-])")
GH_WORD = re.compile(r"(?:^|[^A-Za-z0-9_.-])gh(?:$|[^A-Za-z0-9_-])")
QUOTING = re.compile(r"[\"'\\]")
ZSH_CODE = re.compile(r"\([^()\s]*e[:'\"]|\(\+\w|\$\{\([^)]*\)")
GUARDED_NOUNS = {"pr", "issue", "discussion", "repo"}
GH_VERBS = {"close", "comment", "create", "edit", "review"}
# Verbs whose arguments only shape an API query or a local action (never published text).
READ_ONLY_VERBS = {
    "list",
    "view",
    "status",
    "diff",
    "checks",
    "watch",
    "verify",
    "verify-asset",
    "field-list",
    "item-list",
    "get",
    "checkout",
}
# These nouns skip the parameter-expansion check below. `gh api` can write to GitHub.
# Its managed denies and the auto-mode check still apply (D185).
READ_ONLY_NOUNS = {"search", "browse", "api", "status", "co"}
PUBLISH_VERBS = {"create", "comment", "edit", "review"}
FILE_LONG = {"--body-file", "--recover", "--attach"}
STRING_FLAGS = {
    "-b",
    "--body",
    "-t",
    "--title",
    "-R",
    "--repo",
    "-l",
    "--label",
    "-B",
    "--base",
    "-H",
    "--head",
    "-m",
    "--milestone",
    "-p",
    "--project",
    "-T",
    "--template",
    "--type",
    "--parent",
    "--category",
    "--assignee",
    "--reviewer",
    "--add-label",
    "--remove-label",
    "--add-assignee",
    "--remove-assignee",
    "--add-reviewer",
    "--remove-reviewer",
    "--add-project",
    "--remove-project",
}
MAX_DEPTH = 6
# A gh command longer than this is refused rather than lexed (no Bash call needs it).
MAX_GH_COMMAND = 16384
# Seconds the guard may spend before it refuses a gh command (the hook timeout is 10 s, and a
# timed-out hook is a non-blocking error, so the guard must answer first).
TIME_BUDGET = 4


# Folders besides the working directory whose files may be published (agy: the workspace when a call names a Cwd).
EXTRA_ROOTS: list[str] = []
# Set for --harness agy.
AGY = False


class OutOfTime(BaseException):
    """The time budget ran out (a BaseException so no handler for ordinary errors swallows it)."""


class Refuse(Exception):
    pass


class LexError(Refuse):
    """The command does not lex; bash would not run that line either."""


class Word:
    """One shell word after quote removal, with what the shell will still expand in it."""

    __slots__ = (
        "dq_expand",
        "globby",
        "pos",
        "quoted",
        "raw",
        "src",
        "subs",
        "text",
        "tilde",
        "unquoted_expand",
    )

    def __init__(self, text: str = "", quoted: bool = False) -> None:
        self.text = text
        self.quoted = quoted  # some part was quoted or escaped
        self.pos = -1  # where the word starts in the command
        self.src = ""  # the word as written, quotes included
        self.dq_expand = (
            False  # `$`/substitution inside double quotes: expanded, but one word
        )
        self.unquoted_expand = (
            False  # unquoted `$`/substitution: expanded, split and globbed
        )
        self.globby = False  # unquoted glob character or brace expansion
        self.tilde = False  # unquoted leading `~`
        self.raw = ""  # the unquoted brace-related characters, to test brace expansion
        self.subs: list[str] = []  # bodies of command substitutions in this word

    @property
    def home_path(self) -> bool:
        """`~` or `~/...`: expands to a path under HOME, never to a flag."""
        return self.tilde and (self.text == "~" or self.text.startswith("~/"))

    @property
    def dynamic(self) -> bool:
        expands = self.dq_expand or self.unquoted_expand or self.globby
        return expands or (self.tilde and not self.home_path)


def _squash(text: str) -> str:
    """Drop quotes and backslashes so `g""h` and `g\\h` still read as gh for the prefilter."""
    return QUOTING.sub("", text)


def _balanced(s: str, i: int, open_ch: str, close_ch: str) -> int:
    """Index just past the matching close_ch for the opener just before i (quotes are honoured)."""
    depth = 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            end = s.find("'", i + 1)
            i = len(s) if end < 0 else end + 1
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
            i = j + 1
            continue
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise LexError("unbalanced substitution")


_ANSI = {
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


def _ansi_c(s: str, i: int) -> tuple[str, int]:
    """Decode a $'...' body starting at i; return (text, index after the closing quote)."""
    out = []
    while i < len(s):
        c = s[i]
        if c == "'":
            return "".join(out), i + 1
        if c != "\\" or i + 1 >= len(s):
            out.append(c)
            i += 1
            continue
        n = s[i + 1]
        if n in _ANSI:
            out.append(_ANSI[n])
            i += 2
        elif n in "01234567":
            m = re.match(r"[0-7]{1,3}", s[i + 1 :])
            digits = m.group(0) if m else "0"
            out.append(chr(int(digits, 8) & 0xFF))  # bash keeps one byte: \455 is -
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
    raise LexError("unterminated ANSI-C quote")


def _closes_brace_expansion(raw: str) -> bool:
    """Does the `}` that ends raw close a `{a,b}` or `{1..3}` expansion? Linear: no regex backtracking."""
    k = raw.rfind("{", 0, len(raw) - 1)
    if k < 0:
        return False
    inner = raw[k + 1 : -1]
    return "}" not in inner and ("," in inner or ".." in inner)


def lex(command: str) -> list[object]:
    """Words (Word) and operators (str). Comments are dropped; redirect operators are kept as str."""
    s = command
    out: list[object] = []
    w: Word | None = None
    i = 0

    def start() -> Word:
        nonlocal w
        if w is None:
            w = Word()
            w.pos = i
        return w

    heredocs: list[tuple[str, bool, bool]] = []  # (delimiter, quoted, strip tabs)

    def flush() -> None:
        nonlocal w
        if w is not None:
            if w.pos >= 0:
                w.src = s[w.pos : i]
            if "\x00" in w.text:
                # bash ends only the $'..' string at NUL; zsh ends the whole argv string.
                # Keep bash's reading for flag matching and treat the word as computed.
                w.text = w.text.replace("\x00", "")
                w.unquoted_expand = True
            if out and out[-1] == "<<":
                text = w.text
                strip = text.startswith("-") and not w.quoted
                heredocs.append((text[1:] if strip else text, w.quoted, strip))
            out.append(w)
            w = None

    def read_heredocs(pos: int) -> int:
        """Consume pending heredoc bodies starting at pos; emit each as a redirect target word."""
        for delim, quoted, strip in heredocs:
            body_lines: list[str] = []
            while True:
                if pos >= len(s):
                    break
                end = s.find("\n", pos)
                line = s[pos:] if end < 0 else s[pos:end]
                pos = len(s) if end < 0 else end + 1
                if (line.lstrip("\t") if strip else line) == delim:
                    break
                body_lines.append(line)
            body = Word(text="\n".join(body_lines), quoted=True)
            if not quoted:
                k = 0
                while k < len(body.text):
                    if body.text[k : k + 2] == "$(":
                        e = _balanced(body.text, k + 2, "(", ")")
                        body.subs.append(body.text[k + 2 : e - 1])
                        k = e
                        continue
                    if body.text[k] == "`":
                        e = body.text.find("`", k + 1)
                        if e < 0:
                            raise LexError("unterminated backtick in a heredoc")
                        body.subs.append(body.text[k + 1 : e])
                        k = e + 1
                        continue
                    k += 1
            out.append("<<")
            out.append(body)
        heredocs.clear()
        return pos

    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s) and s[i + 1] == "\n":
            i += 2  # line continuation
            continue
        if c in " \t":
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
                w = None  # an fd number belongs to the redirect (2>, 0<)
            if c in "<>" and i + 1 < len(s) and s[i + 1] == "(":
                end = _balanced(s, i + 2, "(", ")")
                cur = start()
                cur.subs.append(s[i + 2 : end - 1])
                cur.unquoted_expand = True
                cur.text += "/dev/fd/X"
                i = end
                continue
            flush()
            j = i
            while j < len(s) and s[j] in ";&|()<>":
                j += 1
                if s[i] in "()" or (j - i) >= 3:
                    break
            op = s[i:j]
            out.append(op)
            i = j
            continue
        cur = start()
        if c == "\\":
            if i + 1 < len(s):
                cur.text += s[i + 1]
                cur.quoted = True
            i += 2
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == "'":
            text, i = _ansi_c(s, i + 2)
            cur.text += text
            cur.quoted = True
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == '"':
            i += 1  # $"..." is a double-quoted string (translated by locale)
            continue
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise LexError("unterminated single quote")
            cur.text += s[i + 1 : end]
            cur.quoted = True
            i = end + 1
            continue
        if c == '"':
            cur.quoted = True
            i += 1
            while True:
                if i >= len(s):
                    raise LexError("unterminated double quote")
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
                    cur.dq_expand = True
                    cur.text += s[i:end]
                    i = end
                    continue
                if d == "`":
                    end = s.find("`", i + 1)
                    if end < 0:
                        raise LexError("unterminated backtick")
                    cur.subs.append(s[i + 1 : end])
                    cur.dq_expand = True
                    cur.text += s[i : end + 1]
                    i = end + 1
                    continue
                if d == "$":
                    cur.dq_expand = True
                cur.text += d
                i += 1
            continue
        if c == "$" and i + 1 < len(s) and s[i + 1] == "(":
            end = _balanced(s, i + 2, "(", ")")
            cur.subs.append(s[i + 2 : end - 1])
            cur.unquoted_expand = True
            cur.text += s[i:end]
            i = end
            continue
        if c == "`":
            end = s.find("`", i + 1)
            if end < 0:
                raise LexError("unterminated backtick")
            cur.subs.append(s[i + 1 : end])
            cur.unquoted_expand = True
            cur.text += s[i : end + 1]
            i = end + 1
            continue
        if c == "$":
            cur.unquoted_expand = True
        elif c in "*?[":
            cur.globby = True
        elif c == "~" and cur.text == "" and not cur.quoted:
            cur.tilde = True
        if c in "{},.":
            cur.raw += c
        cur.text += c
        if c == "}" and not cur.globby and _closes_brace_expansion(cur.raw):
            cur.globby = True
        i += 1
    flush()
    return out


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
    for candidate in (cwd, os.environ.get("DOTFILES_SCRATCH_ROOT", ""), *EXTRA_ROOTS):
        if candidate and os.path.isabs(candidate):
            real = os.path.realpath(candidate)
            if real != "/" and not _inside(
                home, real
            ):  # never /, home, or an ancestor of home
                roots.add(real)
    return sorted(roots)


def _check_file(
    flag: str, word: Word | None, value: str | None, cwd: str, preceded: bool
) -> None:
    if word is not None and word.dynamic:
        raise Refuse(
            f"`{flag}` takes a path the shell expands, so it cannot be checked"
        )
    if not value:
        raise Refuse(f"`{flag}` has no file argument")
    if preceded:
        raise Refuse(
            f"`{flag}` is only allowed when gh is the first command on the line"
        )
    if flag == "--attach":
        value = value.split("#", 1)[0]
    if value == "-":
        raise Refuse(
            f"`{flag} -` reads standard input, which a redirect can fill with any file"
        )
    if value.startswith("="):
        raise Refuse(f"`{flag}` path {value!r} starts with `=`")
    if word is not None and word.home_path:
        value = os.path.expanduser(value)
    path = os.path.join(cwd, value) if cwd and not os.path.isabs(value) else value
    if not os.path.isabs(path):
        raise Refuse(
            f"`{flag}` path {value!r} is relative and the working directory is unknown"
        )
    if not os.path.lexists(path):
        raise Refuse(
            f"`{flag}` file {value!r} does not exist yet; write it first, then run gh"
        )
    real = os.path.realpath(path)
    if not any(_inside(real, root) for root in _allowed_roots(cwd)):
        raise Refuse(
            f"`{flag}` would publish {value!r}, which is outside the working directory, the temp directory "
            "and the scratch root; copy the text into a file there first"
        )


def _check_gh(args: list[Word], cwd: str, preceded: bool, via_xargs: bool) -> None:
    positional: list[Word] = []
    leading_flag = (
        False  # a flag before the noun may take a value and shift the noun and verb
    )
    i = 0
    while i < len(args) and len(positional) < 2:
        tok = args[i]
        if tok.text in ("-R", "--repo"):
            i += 2
            continue
        if not tok.text.startswith("-") or tok.dynamic:
            positional.append(tok)
        elif not positional:
            leading_flag = True
        i += 1
    if leading_flag and any(
        not w.dynamic and (w.text in GH_VERBS or w.text == "read-file") for w in args
    ):
        raise Refuse(
            "a flag before the gh subcommand can shift its noun and verb; put flags after the verb"
        )
    if any(p.dynamic for p in positional):
        raise Refuse(
            "a gh subcommand is computed by the shell, so it cannot be checked"
        )
    if len(positional) < 2:
        return
    noun, verb = positional[0].text, positional[1].text
    close = noun == "pr" and verb == "close"
    read_file = noun == "repo" and verb == "read-file"
    publish = (
        noun in ("issue", "pr") and verb in PUBLISH_VERBS
    ) or noun == "discussion"
    # Outside the exceptions above, a parameter expansion in published text
    # (a comment, title, reason or description) could disclose a secret.
    if noun not in READ_ONLY_NOUNS and verb not in READ_ONLY_VERBS:
        for tok in args:
            if (tok.dq_expand or tok.unquoted_expand) and _param_expansion(tok.src):
                raise Refuse(
                    f"`gh {noun} {verb}` with a `$` parameter expansion ({tok.src!r}) could publish "
                    "a secret from the environment; write the literal text instead"
                )
    if not (close or publish or read_file):
        return
    what = f"`gh {noun} {verb}`"
    if via_xargs:
        raise Refuse(f"{what} fed by xargs can take extra flags from standard input")
    exempt = {"-R", "--repo"} if read_file or close else set(STRING_FLAGS)
    if publish and verb != "review":
        exempt |= {"-a", "-r"}  # assignee/reviewer; on `pr review` they are booleans
    for k, tok in enumerate(args):
        if not tok.dynamic:  # `~/x` is not dynamic: it expands to a path, never a flag
            continue
        prev = args[k - 1] if k else None
        value_of_string_flag = (
            prev is not None and not prev.dynamic and prev.text in exempt
        )
        attached = tok.text.partition("=")[0] in exempt and tok.text.startswith("--")
        safe = tok.dq_expand and not (tok.unquoted_expand or tok.globby or tok.tilde)
        if not (safe and (value_of_string_flag or attached)):
            raise Refuse(
                f"{what} has a word the shell expands ({tok.text!r}), which could become a flag"
            )

    if read_file:
        for tok in args:
            if tok.text.partition("=")[0] in ("--output", "--clobber") or (
                tok.text.startswith("-")
                and not tok.text.startswith("--")
                and "o" in tok.text[1:]
            ):
                raise Refuse(
                    "`gh repo read-file` with `-o`/`--output`/`--clobber` writes remote bytes to a local "
                    "file; read it to standard output instead"
                )
        return

    if close:
        for tok in args:
            if tok.text.partition("=")[0] == "--delete-branch" or (
                tok.text.startswith("-")
                and not tok.text.startswith("--")
                and "d" in tok.text[1:]
            ):
                raise Refuse(
                    "`gh pr close` with `-d`/`--delete-branch` deletes a remote branch"
                )
        return

    for k, tok in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else None
        name, eq, val = tok.text.partition("=")
        if name in FILE_LONG:
            if eq:
                _check_file(name, tok, val, cwd, preceded)
            else:
                _check_file(name, nxt, nxt.text if nxt else None, cwd, preceded)
        elif (
            tok.text.startswith("-")
            and not tok.text.startswith("--")
            and "F" in tok.text[1:]
        ):
            rest = tok.text[1:].split("F", 1)[1]
            if rest:
                _check_file("-F", tok, rest, cwd, preceded)
            else:
                _check_file("-F", nxt, nxt.text if nxt else None, cwd, preceded)


def _simple_commands(items: list[object]) -> list[tuple[list[Word], list[Word], str]]:
    """Split into simple commands: (argv words, redirect targets, separator before it)."""
    out: list[tuple[list[Word], list[Word], str]] = []
    argv: list[Word] = []
    targets: list[Word] = []
    sep = ""
    pending_redirect = False
    for item in items:
        if isinstance(item, str):
            if item in SEPARATORS or set(item) <= set(";&|()\n"):
                if argv or targets:
                    out.append((argv, targets, sep))
                argv, targets = [], []
                sep = item
                pending_redirect = False
            else:
                pending_redirect = True  # <, >, >>, <<, <<<, >&, ...
            continue
        assert isinstance(item, Word)
        if pending_redirect:
            targets.append(item)
            pending_redirect = False
        else:
            argv.append(item)
    if argv or targets:
        out.append((argv, targets, sep))
    return out


def _next_noun(words: list[Word], idx: int) -> str:
    """The first literal positional word after words[idx], skipping -R/--repo and its value."""
    k = idx + 1
    while k < len(words):
        w = words[k]
        if w.text in ("-R", "--repo"):
            k += 2
            continue
        if w.text.startswith("-") and not w.dynamic:
            k += 1
            continue
        return "" if w.dynamic else w.text
    return ""


def _param_expansion(src: str) -> bool:
    """Does the source of a word expand a `$` parameter outside `$(..)`/backticks (which reach the classifier)?"""
    i = 0
    in_dq = False
    while i < len(src):
        c = src[i]
        if c == "\\":
            i += 2
            continue
        if c == '"':
            in_dq = not in_dq
            i += 1
            continue
        if c == "'" and not in_dq:
            end = src.find("'", i + 1)
            i = len(src) if end < 0 else end + 1
            continue
        if c == "`":
            end = src.find("`", i + 1)
            i = len(src) if end < 0 else end + 1
            continue
        if src.startswith("$(", i):
            try:
                i = _balanced(src, i + 2, "(", ")")
            except LexError:
                return True
            continue
        if src.startswith("$'", i) and not in_dq:
            end = i + 2
            while end < len(src) and src[end] != "'":
                end += 2 if src[end] == "\\" else 1
            i = end + 1
            continue
        if (
            c == "$"
            and i + 1 < len(src)
            and (src[i + 1] in "{@*#?$!-_" or src[i + 1].isalnum())
        ):
            return True
        i += 1
    return False


def shell_script(rest: list[Word]) -> tuple[bool, Word | None]:
    """(is there a `-c`, the script word): the first word after all options, as in `bash -c -l 'script'`."""
    found = False
    k = 0
    while k < len(rest):
        text = rest[k].text
        if text in ("--", "-"):  # both end the options
            k += 1
            break
        if text.startswith("--command"):  # fish
            _, eq, value = text.partition("=")
            return True, Word(value) if eq else (rest[k + 1] if rest[k + 1 :] else None)
        if text.startswith("--"):
            k += 2 if text in ("--rcfile", "--init-file") else 1
            continue
        if text[:1] in ("-", "+") and len(text) > 1:
            named = text in ("-norc", "-rcfile", "-restricted")
            found = found or (text[0] == "-" and "c" in text and not named)
            k += 2 if text in ("-rcfile", "-init-file") else 1
            # `-oc pipefail`: each `o` takes the name of an option, but not in `-login` or in zsh's `-oerrexit`.
            for n in range(len(re.findall("[oO]", text))):
                value = rest[k].text if k < len(rest) else "-"
                last = n == 0 and text[-1] in "oO" and value[:1] != "-"
                if last or re.fullmatch(r"\w+", value):
                    k += 1
            continue
        if rest[k].dynamic and not found:  # `$FLAGS` can hold options
            k += 1
            continue
        break
    return found, rest[k] if found and k < len(rest) else None


def _could_be_gh(word: Word) -> bool:
    """A command word the shell computes, whose literal letters could still spell gh."""
    if not (word.dynamic or word.text.startswith("=")):
        return False
    base = os.path.basename(word.text.lstrip("="))
    literal = re.sub(
        r"\$\{[^}]*\}|\$\([^)]*\)|`[^`]*`|\$[A-Za-z_0-9@*#?$!-]*|[{}\[\],*?\"'\\]",
        "",
        base,
    )
    return set(literal) <= {"g", "h"}


def _check_line(command: str, cwd: str, depth: int, mentions_gh: bool) -> None:
    items = lex(command)
    for item in items:
        if isinstance(item, Word):
            for sub in item.subs:
                check(sub, cwd, depth + 1)
    # zsh runs code from glob qualifiers `*(e:...:)` / `*(+func)` and the `${(e)var}` flag.
    if mentions_gh and ZSH_CODE.search(command):
        raise Refuse(
            "zsh glob qualifiers or (e) expansion flags in a gh command line can run code"
        )
    preceded = (
        False  # an earlier command on this line could replace a file before gh reads it
    )
    piped = False
    for argv, targets, sep_before in _simple_commands(items):
        piped = sep_before in ("|", "|&")
        words = list(argv)
        while words and ASSIGN.match(words[0].text):
            words = words[1:]
        if not words:
            preceded = preceded or bool(argv or targets)
            continue
        names = [
            os.path.basename(w.text.lstrip("=") if w.text.startswith("=") else w.text)
            for w in words
        ]
        if names[0] == "trap" and len(words) > 1:
            check(words[1].text, cwd, depth + 1)
        if mentions_gh and names[0] in (".", "source"):
            raise Refuse("sourcing a file in a gh command line cannot be checked")
        gh_at = next((k for k, n in enumerate(names) if n == "gh"), len(names))
        shell_at = next(
            (
                k
                for k, n in enumerate(names[:gh_at])
                if n in SHELLS and not words[k].dynamic
            ),
            None,
        )
        if shell_at is not None:
            if "xargs" in names[:shell_at]:
                raise Refuse(
                    "xargs feeding a shell in a gh command line cannot be checked"
                )
            rest = words[shell_at + 1 :]
            if names[shell_at] == "eval":
                if any(w.dynamic for w in rest) and mentions_gh:
                    raise Refuse(
                        "eval of a shell-expanded word that could build a gh command cannot be checked"
                    )
                check(" ".join(w.text for w in rest), cwd, depth + 1)
            else:
                script = None
                for k, w in enumerate(rest):
                    if (
                        w.text.startswith("-")
                        and not w.text.startswith("--")
                        and "c" in w.text
                    ):
                        script = (
                            rest[k + 1]
                            if k + 1 < len(rest) and rest[k + 1].text != "--"
                            else (rest[k + 2] if k + 2 < len(rest) else None)
                        )
                        break
                if AGY:  # Claude's verdicts stay as they are
                    found, word = shell_script(rest)
                    script = word if found else script
                bodies = [t for t in targets if not t.dynamic or t.quoted]
                if script is not None and not script.dynamic:
                    check(script.text, cwd, depth + 1)
                elif script is None and bodies and not piped:
                    for t in bodies:
                        check(t.text, cwd, depth + 1)
                elif mentions_gh:
                    raise Refuse(
                        "a shell reading a script from a file, a pipe or a variable that could hold a gh "
                        "command cannot be checked"
                    )
        for k, n in enumerate(names[:gh_at]):
            if n in STRING_RUNNERS and not words[k].dynamic:
                for w in words[k + 1 :]:
                    if _mentions_gh(w.text):
                        if w.dynamic:
                            raise Refuse(
                                f"`{n}` running a shell-expanded gh command cannot be checked"
                            )
                        check(w.text, cwd, depth + 1)
            elif n in INTERPRETERS and any(
                _mentions_gh(w.text) and NOUN_IN_TEXT.search(w.text)
                for w in words[k + 1 :]
            ):
                raise Refuse(f"`{n}` code that mentions gh cannot be checked")
        chdir = any(
            w.text in ("-C", "-D") or w.text.startswith(("--chdir", "-C"))
            for w in words[
                : next((k for k, n in enumerate(names) if n == "gh"), len(words))
            ]
        )
        for idx, name in enumerate(names):
            word = words[idx]
            noun = _next_noun(words, idx) if _could_be_gh(word) else None
            if noun == "" and (
                (mentions_gh and all(w.dynamic for w in words[idx + 1 :]))
                or any(
                    NOUN_WORD.match(w.text) or w.text in GH_VERBS
                    for w in words[idx + 1 :]
                )
            ):
                raise Refuse(
                    "a computed command with a computed or missing subcommand could run gh with any flags"
                )
            if (name == "gh" and not word.dynamic) or noun in GUARDED_NOUNS:
                subst = any(w.subs for w in list(argv) + list(targets))
                _check_gh(
                    words[idx + 1 :],
                    cwd,
                    preceded or chdir or subst,
                    "xargs" in names[:idx],
                )
                break
        preceded = True


def _decode_ansi(command: str) -> str:
    """The text with every $'..' string decoded."""
    return re.sub(
        r"\$'((?:[^'\\]|\\.)*)'",
        lambda m: _ansi_c(m.group(0), 2)[0],
        command,
    )


def _mentions_gh(command: str) -> bool:
    """Could this text name gh once the shell expands it? Loose on purpose: a hit only makes checks stricter."""
    text = _decode_ansi(command)
    strip = r"[\"'\\$\[\]{}?*,]"
    # Once with expansions dropped (g${E}h, g$(true)h -> gh), once with them kept ($(gh ...)).
    joined = re.sub(strip, "", re.sub(r"\$\{[^}]*\}|\$\([^)]*\)|`[^`]*`", "", text))
    kept = re.sub(strip, " ", text)
    return bool(GH_LOOSE.search(joined) or GH_LOOSE.search(kept))


def check(command: str, cwd: str, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise Refuse("command nests too deeply to check")
    mentions_gh = _mentions_gh(command)
    try:
        _check_line(command, cwd, depth, mentions_gh)
    except LexError:
        if mentions_gh:
            raise Refuse("cannot lex a gh command line") from None
        # bash runs complete lines before a later syntax error: check each line that lexes on its own
        for line in command.split("\n"):
            try:
                _check_line(line, cwd, depth, False)
            except LexError:
                continue


# Commands that only name another command in their arguments.
MENTIONS = {"echo", "printf", "grep", "rg", "git", "man", "which"}
HIDDEN_MERGE = (
    "this line hides whether the merge worked: its exit code must be the exit code of the line. Run the merge as the last "
    "command, or join single commands with `&&` only (no group, no `else`). For a log use `> file 2>&1`, for a long wait the tool's own background "
    "option, never `;`, a new line, `|`, `||`, `&`, `!` or `$(...)` around it"
)


def _is_merge(words: list[Word]) -> bool:
    """`gh pr merge` or `pr:finish`, after any wrapper. Not a dry run, a help call or a dequeue."""
    texts = [w.text for w in words]
    names = [os.path.basename(t) for t in texts]
    if {"--dry-run", "--help", "-h", "--disable-auto"} & set(texts):
        return False
    if "gh" in names:
        k = names.index("gh")
        if _next_noun(words, k) == "pr":
            return _next_noun(words, texts.index("pr", k)) == "merge"
    if "pr:finish" in texts:
        before = names[: texts.index("pr:finish")]
        if "dotfiles-sanctioned" in before:
            return True
        if "mise" not in before:
            return False
        # `mise run pr:finish` or `mise pr:finish`, with only flags in between; `run other-task pr:finish` names a word
        between = before[len(before) - before[::-1].index("mise") :]
        return before[-1] == ":::" or all(
            w.startswith("-")
            or w in ("run", "r")
            or (k and between[k - 1] in ("-C", "--cd", "-E", "--env"))
            for k, w in enumerate(between)
        )
    script = "pr_finish.py" in names[1:] or any(
        t.endswith("tasks/pr/finish") for t in texts
    )
    return script and "--pr" in texts


def _inner_scripts(words: list[Word], targets: list[Word]) -> list[str]:
    """The command strings that a shell, `eval` or a string runner in this command runs."""
    for k, word in enumerate(words):
        name = os.path.basename(word.text)
        rest = words[k + 1 :]
        if name == "eval":
            return [" ".join(w.text for w in rest)]
        if name in SHELLS:
            found, script = shell_script(rest)
            if found:
                return [script.text] if script is not None else []
            return [t.text for t in targets if t.quoted]
        if name in STRING_RUNNERS:
            # `ssh host 'one string'` is that string; joined with the host it would read as another command
            joined = [" ".join(w.text for w in rest)] if len(rest) > 2 else []
            stdin = [t.text for t in targets if t.quoted]  # a heredoc body
            return [*joined, *(w.text for w in rest), *stdin]
    return []


def check_merge_result(command: str, depth: int = 0) -> bool:
    """Whether `command` merges. Refuses when something on the line can hide the exit code of the merge. This guards
    against a mistake, not against a disguise, and it cannot see into a script file."""
    if depth > MAX_DEPTH or not re.search(
        r"merge|pr:finish|pr_finish|pr/finish", command
    ):
        return False
    try:
        items = lex(command)
    except LexError:  # check() has already judged a line that names gh
        # only a line that starts with the merge: a commit message or a document may quote one
        if re.search(
            r"(?m)^\s*(?:env\s|timeout\s|nohup\s|cd\s[^\n]*&&|\w+=\S*\s)?[^\n`'\"]*\b(?:dotfiles-sanctioned|mise)\s"
            r"[^\n`]*\bpr:finish\b[^\n]*\s--pr\b",
            command,
        ) and not re.match(r"\s*(?:git|cat)\s", command):
            raise Refuse(
                "this merge command could not be read; write it as one plain line"
            ) from None
        return False
    merged = False
    argv: list[Word] = []
    targets: list[Word] = []
    gap: list[str] = []  # the operators since the last command
    redirect = False

    def nothing_hides_it() -> None:
        if merged and gap and (gap[0] != "&&" or set(gap) - {"&&", "\n"}):
            raise Refuse(HIDDEN_MERGE)

    for item in [*items, ""]:
        if isinstance(item, Word):
            if any(check_merge_result(sub, depth + 1) for sub in item.subs):
                raise Refuse(HIDDEN_MERGE)
            if redirect:
                nothing_hides_it()  # `merge; > file` ends with the exit code of the redirect
                targets.append(item)
                redirect = False
                continue
            if (
                merged
                and gap
                and not argv
                and item.text in ("}", "fi")
                and set(gap) <= {";", "\n"}
            ):  # closes the group around the merge and keeps its exit code
                gap = []
                continue
            nothing_hides_it()
            gap = []
            argv.append(item)
            continue
        op = str(item)
        if not set(op) <= set(";&|()\n"):
            redirect = True
            continue
        words = list(argv)
        while words and (
            ASSIGN.match(words[0].text)
            or words[0].text in ("{", "then", "do", "else", "time")
        ):
            words = words[1:]
        if words and os.path.basename(words[0].text) not in MENTIONS:
            inner = [
                check_merge_result(s, depth + 1) for s in _inner_scripts(words, targets)
            ]
            if any(inner) or _is_merge(words):
                if words[0].text in ("!", "if", "elif", "while", "until") or any(
                    os.path.basename(w.text) in ("tmux", "screen") for w in words
                ):  # inverted, a condition, or detached
                    raise Refuse(HIDDEN_MERGE)
                merged = True
        argv, targets = [], []
        op = op.replace("(", "").replace(")", "")
        if op:
            gap.append(op)
    if merged and "&" in gap:
        raise Refuse(HIDDEN_MERGE)
    return merged


def _extract_command(payload: dict) -> str | None:
    """Extract the shell command from either a Claude (`tool_input.command`) or agy (`toolCall.args.CommandLine`) payload."""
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


def agy_cwd(payload: dict) -> str:
    """The folder an agy command runs in: the call's own `Cwd`, else the workspace (empty when none)."""
    raw = payload.get("cwd")
    base = raw if isinstance(raw, str) else ""
    call = payload.get("toolCall")
    args = call.get("args") if isinstance(call, dict) else None
    own = args.get("Cwd") if isinstance(args, dict) else None
    if own is None or own == "":
        return base
    if not isinstance(own, str):
        raise Refuse("the command's working directory is not text")
    own = os.path.expanduser(
        own[len("file://") :] if own.startswith("file://") else own
    )
    if os.path.isabs(own):
        return os.path.normpath(own)
    return os.path.normpath(os.path.join(base, own)) if base else ""


def _agy_publish_cwd(payload: dict) -> str:
    """agy_cwd when it lies in the workspace or a scratch folder, else unknown, so that the agent cannot make
    any folder publishable by running the command there."""
    raw = payload.get("cwd")
    workspace = raw if isinstance(raw, str) else ""
    cwd = agy_cwd(payload)
    EXTRA_ROOTS[:] = [workspace] if workspace and cwd != workspace else []
    if cwd == workspace:
        return cwd
    real = os.path.realpath(cwd) if cwd else ""
    return cwd if any(_inside(real, r) for r in _allowed_roots("")) else ""


def _allow(harness: str = "claude") -> dict:
    if harness == "agy":
        return {"decision": "allow"}
    return {}


def _deny(reason: str, harness: str = "claude") -> dict:
    msg = f"gh-flag-guard: {reason}."
    if harness == "agy":
        return {"decision": "deny", "reason": msg}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": msg,
        }
    }


def decide(payload: dict, harness: str = "claude") -> dict:
    global AGY
    AGY = harness == "agy"
    command = _extract_command(payload)
    if not isinstance(command, str):
        return _allow(harness)
    raw_cwd = payload.get("cwd")
    # For agy, `cwd` is the agent workspace (empty when none); never fall back to the hook process's
    # cwd (~/.gemini/config), which would wrongly allow publishing files from the config directory.
    if harness == "agy":
        try:
            cwd = _agy_publish_cwd(payload)
        except Refuse as exc:
            return _deny(str(exc), harness)
    else:
        cwd = raw_cwd if isinstance(raw_cwd, str) else os.getcwd()
    if len(command) > MAX_GH_COMMAND and _mentions_gh(command):
        return _deny(
            f"a gh command longer than {MAX_GH_COMMAND} characters is not checked",
            harness,
        )
    try:
        check(command, cwd)
        check_merge_result(command)
    except (Refuse, RecursionError) as exc:
        return _deny(str(exc) or type(exc).__name__, harness)
    return _allow(harness)


def _out_of_time(signum: int, frame: object) -> None:
    raise OutOfTime("guard time budget spent")


def _raw_mentions_gh(raw: str) -> bool:
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return True
        command = _extract_command(payload)
        return _mentions_gh(command) if isinstance(command, str) else False
    except Exception:
        return (
            True  # cannot tell: the wrapper only calls us for gh-looking input anyway
        )


def _parse_harness(argv: list[str]) -> str:
    harness = "claude"
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--harness" and i + 1 < len(argv):
            harness = argv[i + 1]
            i += 2
            continue
        if arg.startswith("--harness="):
            harness = arg.split("=", 1)[1]
            i += 1
            continue
        raise ValueError(f"unsupported argument: {arg}")
    if harness not in ("claude", "agy"):
        raise ValueError(f"unsupported harness: {harness}")
    return harness


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        harness = _parse_harness(args)
    except ValueError as exc:
        # Fail closed in agy format if --harness agy / --harness=agy was requested, else Claude format.
        want_agy = any(a == "--harness=agy" for a in args) or any(
            args[idx] == "--harness" and idx + 1 < len(args) and args[idx + 1] == "agy"
            for idx in range(len(args))
        )
        h = "agy" if want_agy else "claude"
        sys.stdout.write(json.dumps(_deny(str(exc), h)) + "\n")
        return 0
    limited = hasattr(signal, "SIGALRM")
    if limited:
        signal.signal(signal.SIGALRM, _out_of_time)
    raw = ""
    try:
        if (
            limited and harness == "agy"
        ):  # agy runs the command when a hook times out, so the read counts too
            signal.alarm(TIME_BUDGET)
        raw = sys.stdin.buffer.read().decode("utf-8", "replace")
        if limited and harness != "agy":
            signal.alarm(TIME_BUDGET)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            if harness == "agy":
                out = _deny("hook payload must be a JSON object", harness)
            else:
                out = _allow(harness)
        else:
            out = decide(payload, harness)
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
    except (
        Exception,
        OutOfTime,
    ) as exc:  # fail closed on malformed agy payloads or any gh command
        if hasattr(signal, "SIGALRM"):
            signal.alarm(0)
        out = (
            _deny(
                f"internal error ({type(exc).__name__}); refusing a gh command",
                harness,
            )
            if (
                (
                    harness == "agy"
                    and isinstance(exc, (json.JSONDecodeError, OutOfTime))
                )
                or GH_WORD.search(_squash(raw))
                or re.search(r"pr[:_/]finish", _squash(raw))
                or _raw_mentions_gh(raw)
            )
            else _allow(harness)
        )
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
