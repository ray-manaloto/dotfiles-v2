"""Render captured terminal lines as plain text without buffering the transcript."""

import re
from collections.abc import Iterable, Iterator

# OSC, DCS, SOS, PM and APC introduce control strings; the payload may span lines.
STRING_START = re.compile(r"\x1b[]PX^_]|[\x90\x98\x9d-\x9f]")
STRING_END = re.compile(r"\x1b\\|\x9c")
OSC_END = re.compile(r"\x07|\x1b\\|\x9c")
ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)


def plain_lines(lines: Iterable[str]) -> Iterator[str]:
    terminator = None
    for line in lines:
        parts = []
        pos = 0
        while True:
            if terminator is not None:
                end = terminator.search(line, pos)
                if end is None:
                    break
                pos = end.end()
                terminator = None
            start = STRING_START.search(line, pos)
            if start is None:
                parts.append(line[pos:])
                break
            parts.append(line[pos : start.start()])
            pos = start.end()
            terminator = OSC_END if start.group() in {"\x1b]", "\x9d"} else STRING_END
        yield ESCAPE.sub("", "".join(parts)).rstrip()


def shorten_line(line: str, max_chars: int) -> str:
    if max_chars == 0 or len(line) <= max_chars:
        return line
    return f"{line[: max_chars - 1]}…"
