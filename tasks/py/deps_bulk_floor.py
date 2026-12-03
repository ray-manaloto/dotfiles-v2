"""Stdlib-only mise floor check usable before the project Python environment."""

# ruff: noqa: T201 -- this bootstrap helper writes its safe floor diagnostic and path.

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_FLOOR = re.compile(r'^\s*min_version\s*=\s*"(\d+(?:\.\d+){1,3})"\s*(?:#.*)?$', re.M)


def _version(value):
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (4 - len(parts))


def standalone_mise_path():
    """Return the supported standalone path whose file is selected by PATH."""
    selected = shutil.which("mise")
    if selected is None:
        raise RuntimeError("mise is required on PATH for dependency bulk updates")
    selected_path = Path(selected).resolve(strict=True)
    supported = (Path.home() / ".local/bin/mise", Path("/usr/local/bin/mise"))
    for candidate in supported:
        try:
            if candidate.is_file() and selected_path.samefile(candidate):
                return candidate.absolute()
        except OSError:
            continue
    raise RuntimeError(
        "PATH mise must resolve to the standalone install at ~/.local/bin/mise "
        "or /usr/local/bin/mise"
    )


def check(repo_root):
    root = Path(repo_root)
    try:
        source = (root / "mise.toml").read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            "The proposed checkout has no readable root mise.toml"
        ) from exc
    match = _FLOOR.search(source)
    if match is None:
        raise RuntimeError("The proposed checkout's mise.toml has no valid min_version")
    required = match.group(1)
    executable = standalone_mise_path()
    try:
        result = subprocess.run(
            [str(executable), "--version"],
            cwd=Path("/"),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env={
                key: value
                for key, value in os.environ.items()
                if key != "MISE_CONFIG_FILE"
            },
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not read the standalone host mise version") from exc
    version_match = re.search(r"\b(\d+(?:\.\d+){1,3})\b", result.stdout)
    if version_match is None:
        raise RuntimeError("Could not parse the standalone host mise version")
    running = version_match.group(1)
    if _version(running) < _version(required):
        raise RuntimeError(
            f"Running mise {running} is below required {required}. "
            f"Run `mise self-update {required}` before deps:bulk."
        )
    return str(executable)


def main(argv):
    if len(argv) != 1:
        print("usage: deps_bulk_floor.py REPOSITORY", file=sys.stderr)
        return 2
    try:
        print(check(argv[0]))
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"deps:bulk stopped: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
