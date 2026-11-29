"""Flag shell guards that swallow a failed secret or auth lookup (#219).

Before #227, `secret:set` read a value with
`raw="$(<lookup> ... 2>/dev/null || true)"`: any failure became an empty value and
the guard that follows let a write through. shellcheck has no check for this
(`--list-optional` only covers masked returns, SC2312), so this is a small lint.

Scope (deliberately narrow, to stay precise): a `$( ... )` command substitution that
runs a lookup (doppler, fnox, op, `gh auth|api`, `security find-*-password`,
`jq -e`) AND swallows its failure inside the substitution (`|| true`, `|| :`,
`|| echo ...`, `|| printf ...`) or right after it (`$(...) || true`), when the
result is captured (any use except as the argument of `echo`/`printf`). The lookup
must be in command position, so `command -v fnox || true` is not a lookup. A fallback
that goes on to `exit`/`return` fails closed and passes. Backtick substitutions,
status-masking pipelines (`| head`), and `lookup || true` that capture nothing are not
covered, nor is shell inlined in TOML/Pkl strings or behind `command`. Comments (`# ...`) are ignored.

Allow a reviewed line with `lookup-ok: <reason>` on one of the statement's lines or on a
comment-only line directly above it. The reason is required.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ALLOW = re.compile(r"lookup-ok:\s*\w")
COMMENT = re.compile(r"(?:^|(?<=\s))#")
SWALLOW = re.compile(
    r"""\|\|\s*(?:\{\s*)?(?:true|:|echo|printf|(?:/usr)?/bin/true|exit\s+0|return\s+0"""
    r"""|[A-Za-z_]\w*=(?:""|''|(?=[\s;)}]|$)))(?![\w-])"""
    r"|;\s*(?:true|:)\s*(?:$|[;)}])"
)
TAIL_SWALLOW = re.compile(
    r"""(?:\s|\\\n)*"?(?:\s|\\\n)*\|\|(?:\s|\\\n)*(?:true|:|echo|printf|[A-Za-z_]\w*=(?:""|\'\'|(?=[\s;)}]|$)))(?![\w-])"""
)
LOOKUP = re.compile(
    r"(?:^|[;&|(`{!])\s*(?:\w+=\S*\s+)*(?:(?:sudo|env|nice|exec|time|nohup|timeout|mise\s+exec\s+--)(?:\s+-\S+(?:\s+[a-z]\w*)?|\s+\d\S*|\s+\w+=\S*)*\s+)*(?:\S*/)?"
    r"(?:doppler|fnox|op|gh\s+(?:auth|api)|security\s+find-(?:generic|internet)-password"
    r"|jq\s+(?:[^\s|;&]+\s+)*?(?:-\w*e\w*|--exit-status))(?=[\s;&|)]|$)"
)
# Output-only contexts (`echo "$(...)"`) never feed a guard; any other use of the value can.
OUTPUT_ONLY = re.compile(r"^\s*(?:echo|printf(?!\s+-v))\b[^=;&|]*$")
# A fallback that goes on to exit or return fails closed (a bare `>&2` message does not).
FAIL_CLOSED = re.compile(r"(?:^|[;{&|]\s*)(?:exit|return)\b(?!\s+0\b)|;\s*false\b")


def code_part(line: str) -> str:
    """The line up to its first `#` comment that is not inside a quoted string."""
    quote = ""
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and COMMENT.match(line, i):
            return line[:i]
    return line


def in_single_quotes(prefix: str) -> bool:
    """True if `prefix` ends inside a '...' string (a literal, so `$(` there never runs)."""
    quote = ""
    escaped = False
    for ch in prefix:
        if escaped:
            escaped = False
        elif ch == "\\" and quote != "'":
            escaped = True
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
    return quote == "'"


def matching_paren(text: str, start: int) -> int | None:
    """Index of the `)` closing the `$(` whose body starts at `start`."""
    depth = 1
    quote = ""
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\\" and quote != "'":
            i += 2
            continue
        if quote:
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
    return None


def swallows(body: str, tail: bool) -> bool:
    """A lookup whose failure is swallowed, judged per statement line (`\\` joins lines)."""
    joined = re.sub(r"(\|\||&&|\|)[ \t]*\n\s*", r"\1 ", body.replace("\\\n", " "))
    for stmt in joined.splitlines():
        if not LOOKUP.search(stmt):
            continue
        m = SWALLOW.search(stmt)
        if tail or (m and not FAIL_CLOSED.search(stmt[m.start() :])):
            return True
    return False


def scan_text(text: str) -> list[int]:
    """Return the line number of each unallowed hit (location only, never the value)."""
    raw_lines = text.splitlines()
    code = "\n".join(code_part(line) for line in raw_lines)
    hits: list[int] = []
    for m in re.finditer(r"\$\(", code):
        if code.startswith("$((", m.start()):
            continue  # arithmetic
        if in_single_quotes(code[code.rfind("\n", 0, m.start()) + 1 : m.start()]):
            continue
        end = matching_paren(code, m.end())
        if end is None:
            continue
        body = code[m.end() : end]
        line_start = code.rfind("\n", 0, m.start()) + 1
        prefix = code[line_start : m.start()]
        eol = code.find("\n", end)
        after = code[end : eol if eol >= 0 else len(code)]
        if OUTPUT_ONLY.match(prefix) and not re.search(r"[|>]", after):
            continue
        if re.search(r"(?<!<)<<(?!<)", body):
            continue  # heredoc payloads are other scripts, not this shell's statements
        tail = TAIL_SWALLOW.match(code, end + 1)
        if tail and FAIL_CLOSED.search(after):
            tail = None
        if not swallows(body, tail is not None):
            continue
        first = code.count("\n", 0, m.start())
        last = code.count("\n", 0, end)
        if any(ALLOW.search(line) for line in raw_lines[first : last + 1]):
            continue
        above = raw_lines[first - 1] if first else ""
        if ALLOW.search(above) and not code_part(above).strip():
            continue
        if first + 1 not in hits:
            hits.append(first + 1)
    return hits


def read_text(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None  # binary
    return data.decode("utf-8", errors="replace")


def main(argv: list[str]) -> int:
    bad = 0
    for arg in argv:
        path = Path(arg)
        text = read_text(path)
        if text is None:
            continue
        for line_no in scan_text(text):
            bad += 1
            sys.stderr.write(
                f"{path}:{line_no}: swallowed-lookup: a failed secret/auth lookup is swallowed "
                "before it feeds a guard\n"
                "  check the lookup's status explicitly and fail closed (see #219), or add "
                "`lookup-ok: <reason>`\n"
            )
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
