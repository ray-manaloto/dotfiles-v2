"""Doctor check: the project-guest harness tasks stay wired as documented.

`container:guest-smoke`, `container:auth`, and `env:zcode-login --project` are the
sanctioned bring-up surface for project guests (docs/project-containers.md, "Harness
acceptance"). Their behaviour (flag validation, forwarding) is unit-tested; this check
pins the standing wiring facts in the real tree: the tasks exist and are executable,
declare their flags, delegate where the docs say they delegate, and the docs and the
mise-bootstrap-ops runbook still name them. A rename or a dropped delegation fails here
instead of surfacing as a guest that silently stopped being smoke-tested.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# (path, executable?, required substrings)
EXPECTATIONS: tuple[tuple[str, bool, tuple[str, ...]], ...] = (
    (
        "tasks/container/guest-smoke",
        True,
        (
            '"--project <ray-manaloto/repo>" required=#true',
            '"--host <ssh_host>"',
            '"--harness <names>"',
            '"--dry-run"',
            '"--skill-check"',
            '"--timeout <seconds>"',
            "ray-manaloto/dotfiles-v2",
            "container:shell --target pc",
            "mise -C /workspace run env:smoke",
        ),
    ),
    (
        "tasks/container/auth",
        True,
        (
            '"--project <ray-manaloto/repo>" required=#true',
            '"--host <ssh_host>"',
            '"--flow <name>" required=#true',
            '"--server <name>"',
            '"--status"',
            '"--force"',
            '"--no-open"',
            "codex | zcode | claude-mcp | opencode-graphify",
            "codex login --device-auth",
            "run env:zcode-login",
            "claude mcp login",
            "opencode mcp auth graphify",
            "trap 'cleanup; exit 130' INT",
            "codex) codex_flow ;;",
            "zcode) zcode_flow ;;",
            "claude-mcp) claude_mcp_flow ;;",
            "opencode-graphify) graphify_flow ;;",
        ),
    ),
    (
        "tasks/env/zcode-login",
        True,
        (
            '"--project <ray-manaloto/repo>"',
            'name="proj-${project#*/}"',
            'target="pc" ;;',
        ),
    ),
    (
        "tasks/pr/ship-gates",
        True,
        (
            '-C "${root}" which python)" -I -B "${root}/tasks/py/local_gate_receipt.py"',
            "[[ -z ${mise_bin} ]]",
        ),
    ),
    (
        "hk.pkl",
        False,
        (
            'which python)\\" -I -B tasks/py/local_gate_receipt.py suite',
            'which python)\\" -I -B tasks/py/local_gate_receipt.py push',
            'which python)\\" -I -B tasks/py/local_gate_receipt.py slot',
        ),
    ),
    (
        "docs/project-containers.md",
        False,
        (
            "Harness acceptance for every project guest",
            "container:guest-smoke",
            "container:auth",
            "hermes is explicitly guest-excluded",
        ),
    ),
    (
        "unix/home/.agents/skills/mise-bootstrap-ops/SKILL.md",
        False,
        ("## 9. Project-Guest Bring-Up", "container:guest-smoke", "container:auth"),
    ),
)


DECLARATION = re.compile(r"^#(USAGE|MISE)([ \t]|$)")
OUTPUT = re.compile(r"^\s*(?:echo|printf)\b")
# A separator outside a quoted string is code, not output text.
SEPARATOR = re.compile(r"[;|&]")


def output_only(line: str) -> bool:
    """True when a line only prints: starts with echo/printf and runs nothing after it."""
    match = OUTPUT.match(line)
    if match is None:
        return False
    rest = line[match.end() :]
    in_quote = ""
    i = 0
    while i < len(rest):
        ch = rest[i]
        if in_quote:
            if ch == "\\":
                i += 1
            elif ch == in_quote:
                in_quote = ""
        elif ch in "'\"":
            in_quote = ch
        elif SEPARATOR.match(ch):
            return False
        i += 1
    return True


def strip_trailing_comment(line: str, *, slash: bool = False) -> str:
    """Cut a trailing comment outside quotes (needles must be code, not comments).

    Shell: `#` starts a comment at word start (line start or after whitespace or a separator
    `;|&()<>`), and backslash escapes the next character outside single quotes. hk.pkl mode
    (`slash=True`): `//` starts a comment anywhere outside quotes.
    """
    if DECLARATION.match(line):
        return line
    in_single = in_double = in_ansi = False
    i = 0
    while i < len(line):
        ch = line[i]
        if in_ansi:
            if ch == "\\":
                i += 1
            else:
                in_ansi = ch != "'"
        elif in_single:
            in_single = ch != "'"
        elif in_double:
            if ch == "\\":
                i += 1
            else:
                in_double = ch != '"'
        elif ch == "\\":
            i += 1
        elif ch == "'" and i > 0 and line[i - 1] == "$":
            in_ansi = True
        elif ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif (slash and ch == "/" and line[i + 1 : i + 2] == "/") or (
            ch == "#" and (i == 0 or line[i - 1] in " \t;|&()<>")
        ):
            return line[:i].rstrip()
        i += 1
    return line


def strip_block_comments(lines: list[str]) -> list[str]:
    """Remove /* ... */ spans (multi-line ok) outside double-quoted strings, line-wise.

    Quote state resets per line (hk receipt strings are single-line) while block-comment
    state carries across lines; glob strings like ".mise/locks/**" stay intact because the
    scanner is in-string there.
    """
    out: list[str] = []
    in_block = False
    in_raw = False
    for line in lines:
        buf: list[str] = []
        in_double = False
        i = 0
        while i < len(line):
            if in_raw:
                end = line.find('"""#', i)
                if end == -1:
                    buf.append(line[i:])
                    i = len(line)
                else:
                    buf.append(line[i : end + 4])
                    i = end + 4
                    in_raw = False
                continue
            if in_block:
                if line[i : i + 2] == "*/":
                    in_block = False
                    i += 1
                    buf.append(" ")
                i += 1
                continue
            ch = line[i]
            if in_double:
                buf.append(ch)
                if ch == "\\" and i + 1 < len(line):
                    i += 1
                    buf.append(line[i])
                else:
                    in_double = ch != '"'
            elif ch == "#" and line[i : i + 4] == '#"""':
                in_raw = True
                buf.append('#"""')
                i += 3
            elif ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == "/" and line[i + 1 : i + 2] == "*":
                in_block = True
                buf.append(" ")
                i += 1
            elif ch == "/" and line[i + 1 : i + 2] == "/":
                buf.append(line[i:])
                break
            else:
                buf.append(ch)
            i += 1
        out.append("".join(buf))
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path.cwd()
    errors: list[str] = []
    for rel, executable, needles in EXPECTATIONS:
        path = root / rel
        if not path.is_file():
            errors.append(f"guest-harness-tasks: {rel}: missing")
            continue
        if executable and not os.access(path, os.X_OK):
            errors.append(f"guest-harness-tasks: {rel}: not executable")
        # Strip plain comments before asserting: needles must be satisfied by code (or by
        # #USAGE/#MISE declarations), never by prose mentioning the thing. Docs keep their
        # markdown headings intact.
        raw = path.read_text(encoding="utf-8", errors="replace")
        if rel.startswith("tasks/"):
            raw = "\n".join(
                strip_trailing_comment(line)
                for line in raw.splitlines()
                if not line.lstrip().startswith("#") or DECLARATION.match(line)
            )
            # Echoed/inert text is not wiring: a quoted `echo "run env:zcode-login"` must not
            # satisfy a delegation needle. Only OUTPUT-ONLY lines are dropped: a line that
            # prints and then runs a command (echo ...; mise ...) keeps its code.
            raw = "\n".join(line for line in raw.splitlines() if not output_only(line))
        elif rel == "hk.pkl":
            raw = "\n".join(
                strip_trailing_comment(line, slash=True)
                for line in strip_block_comments(raw.splitlines())
                if not line.lstrip().startswith("//")
            )
        text = raw
        # Flag declarations are pinned against #USAGE/#MISE lines only: a flag removed
        # from #USAGE must fail even when its spelling survives in an error/help string.
        usage_text = "\n".join(
            line for line in raw.splitlines() if line.startswith(("#USAGE", "#MISE"))
        )
        for needle in needles:
            haystack = usage_text if needle.startswith('"--') else text
            if needle not in haystack:
                errors.append(f"guest-harness-tasks: {rel}: missing {needle!r}")
    for error in errors:
        sys.stderr.write(error + "\n")
    if errors:
        sys.stderr.write(
            "guest-harness-tasks: restore the wired task, flag, delegation, or doc section\n"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
