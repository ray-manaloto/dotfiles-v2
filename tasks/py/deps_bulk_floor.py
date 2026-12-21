"""Stdlib-only mise floor helpers usable before the project Python environment.

mise_host_floor (pr:land and the shipping gates) reads the `min_version` floor with `_FLOOR`, compares
versions with `_version` and finds the standalone mise with `standalone_mise_path`.
"""

import re
import shutil
from pathlib import Path

_FLOOR = re.compile(r'^\s*min_version\s*=\s*"(\d+(?:\.\d+){1,3})"\s*(?:#.*)?$', re.M)


def _version(value):
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (4 - len(parts))


def standalone_mise_path():
    """Return the supported standalone path whose file is selected by PATH."""
    selected = shutil.which("mise")
    if selected is None:
        raise RuntimeError("mise is required on PATH for the host mise floor check")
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
