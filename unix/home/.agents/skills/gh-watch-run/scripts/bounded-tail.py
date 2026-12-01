#!/usr/bin/env python3
"""Print a bounded, ANSI-free tail from a captured command transcript."""

from __future__ import annotations

import argparse
import re
from collections import deque
from pathlib import Path

ANSI_ESCAPE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def shorten_line(line: str, max_chars: int) -> str:
    if max_chars == 0 or len(line) <= max_chars:
        return line
    if max_chars == 1:
        return "…"
    return f"{line[: max_chars - 1]}…"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", required=True, type=Path)
    parser.add_argument("--lines", required=True, type=int)
    parser.add_argument("--max-line-chars", type=int, default=300)
    parser.add_argument("--label", required=True)
    args = parser.parse_args()
    if args.lines < 0:
        parser.error("--lines must be non-negative")
    if args.max_line_chars < 0:
        parser.error("--max-line-chars must be non-negative")

    latest: deque[str] = deque(maxlen=args.lines)
    if args.lines and args.file.is_file():
        with args.file.open(errors="replace") as transcript:
            for raw_line in transcript:
                line = ANSI_ESCAPE.sub("", raw_line).rstrip()
                if line:
                    latest.append(shorten_line(line, args.max_line_chars))

    print(f"\n{args.label}:")
    if not latest:
        print("  unavailable: watcher produced no output")
    else:
        for line in latest:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
