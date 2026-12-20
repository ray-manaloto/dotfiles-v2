#!/usr/bin/env python3
"""Claude PreToolUse guard for gh flags that permission globs cannot see (security review of #1059).

settings-common.json allows most gh CLI verbs, and an allow skips the auto-mode check. Text globs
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
* denies a gh command whose command name, noun or verb is computed by the shell.

gh is found anywhere in a simple command (after `env`, `nice -n 5`, `xargs -n 1`, `eval`, `{`, `!`),
and shell, `eval` and substitution bodies are checked recursively. It fails closed: a command that
mentions gh and cannot be lexed is denied. Stdlib only; Python 3.9 syntax.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile

SEPARATORS = {";", "&", "|", "&&", "||", "|&", ";;", "(", ")", "\n"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "eval"}
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GH_WORD = re.compile(r"(?:^|[^A-Za-z0-9_.-])gh(?:$|[^A-Za-z0-9_-])")
QUOTING = re.compile(r"[\"'\\]")
BRACE = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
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


class Refuse(Exception):
    pass


class Word:
    """One shell word after quote removal, with what the shell will still expand in it."""

    __slots__ = (
        "dq_expand",
        "globby",
        "quoted",
        "raw",
        "subs",
        "text",
        "tilde",
        "unquoted_expand",
    )

    def __init__(self, text: str = "", quoted: bool = False) -> None:
        self.text = text
        self.quoted = quoted  # some part was quoted or escaped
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
        if c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise Refuse("unbalanced substitution")


def lex(command: str) -> list[object]:
    """Words (Word) and operators (str). Comments are dropped; redirect operators are kept as str."""
    if "$'" in command or '$"' in command:
        raise Refuse("ANSI-C or locale quoting cannot be checked")
    s = command
    out: list[object] = []
    w: Word | None = None
    i = 0

    def start() -> Word:
        nonlocal w
        if w is None:
            w = Word()
        return w

    heredocs: list[tuple[str, bool, bool]] = []  # (delimiter, quoted, strip tabs)

    def flush() -> None:
        nonlocal w
        if w is not None:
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
                            raise Refuse("unterminated backtick in a heredoc")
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
        if c == "'":
            end = s.find("'", i + 1)
            if end < 0:
                raise Refuse("unterminated single quote")
            cur.text += s[i + 1 : end]
            cur.quoted = True
            i = end + 1
            continue
        if c == '"':
            cur.quoted = True
            i += 1
            while True:
                if i >= len(s):
                    raise Refuse("unterminated double quote")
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
                        raise Refuse("unterminated backtick")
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
                raise Refuse("unterminated backtick")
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
        if BRACE.search(cur.raw):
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
    for candidate in (cwd, os.environ.get("DOTFILES_SCRATCH_ROOT", "")):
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
    i = 0
    while i < len(args) and len(positional) < 2:
        tok = args[i]
        if tok.text in ("-R", "--repo"):
            i += 2
            continue
        if not tok.text.startswith("-") or tok.dynamic:
            positional.append(tok)
        i += 1
    if any(p.dynamic for p in positional):
        raise Refuse(
            "a gh subcommand is computed by the shell, so it cannot be checked"
        )
    if len(positional) < 2:
        return
    noun, verb = positional[0].text, positional[1].text
    close = noun == "pr" and verb == "close"
    publish = (
        noun in ("issue", "pr") and verb in PUBLISH_VERBS
    ) or noun == "discussion"
    if not (close or publish):
        return
    what = f"`gh {noun} {verb}`"
    if via_xargs:
        raise Refuse(f"{what} fed by xargs can take extra flags from standard input")
    exempt = {"-c", "--comment", "-R", "--repo"} if close else set(STRING_FLAGS)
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

    if close:
        for tok in args:
            if tok.text == "--":
                break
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
        if tok.text == "--":
            break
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


def _simple_commands(items: list[object]) -> list[tuple[list[Word], list[Word]]]:
    """Split into simple commands: (argv words, redirect targets)."""
    out: list[tuple[list[Word], list[Word]]] = []
    argv: list[Word] = []
    targets: list[Word] = []
    pending_redirect = False
    for item in items:
        if isinstance(item, str):
            if item in SEPARATORS or set(item) <= set(";&|()\n"):
                if argv or targets:
                    out.append((argv, targets))
                argv, targets = [], []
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
        out.append((argv, targets))
    return out


def check(command: str, cwd: str, depth: int = 0) -> None:
    if depth > MAX_DEPTH:
        raise Refuse("command nests too deeply to check")
    if not GH_WORD.search(_squash(command)):
        return
    items = lex(command)
    for item in items:
        if isinstance(item, Word):
            for sub in item.subs:
                check(sub, cwd, depth + 1)
    preceded = (
        False  # an earlier command on this line could replace a file before gh reads it
    )
    for argv, targets in _simple_commands(items):
        words = list(argv)
        while words and ASSIGN.match(words[0].text):
            words = words[1:]
        if not words:
            preceded = preceded or bool(argv or targets)
            continue
        if words[0].unquoted_expand or words[0].dq_expand:
            raise Refuse(
                "a command name computed by the shell appears in a gh command line"
            )
        names = [os.path.basename(w.text) for w in words]
        shell_at = next(
            (k for k, n in enumerate(names) if n in SHELLS and not words[k].dynamic),
            None,
        )
        if shell_at is not None:
            if "xargs" in names[:shell_at]:
                raise Refuse(
                    "xargs feeding a shell in a gh command line cannot be checked"
                )
            rest = words[shell_at + 1 :]
            if names[shell_at] == "eval":
                check(" ".join(w.text for w in rest), cwd, depth + 1)
            else:
                for w in rest + targets:
                    if not w.text.startswith("-"):
                        check(w.text, cwd, depth + 1)
        for idx, name in enumerate(names):
            if name == "gh" and not words[idx].dynamic:
                _check_gh(words[idx + 1 :], cwd, preceded, "xargs" in names[:idx])
                break
        preceded = True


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
    except (Refuse, RecursionError) as exc:
        return _deny(str(exc) or type(exc).__name__)
    return {}


def main() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8", "replace")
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
