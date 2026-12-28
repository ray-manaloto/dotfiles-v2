"""Doctor check: long-lived background processes are owned by a lease.

The lease wrapper (`tasks/lease`, `tasks/py/lease.py`) records a background
process's pid, process group, start time and deadline, enforces the deadline
with a bounded watchdog, and kills the group only after re-checking identity.
This check proves the tooling and the documented rule exist, and fails when a
live lease is past its deadline (run `mise run lease -- sweep` to clear it).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path.cwd()
    if not (root / "tasks/lease").is_file():
        sys.stderr.write("missing tasks/lease (the lease wrapper)\n")
        return 1
    rules_path = root / "unix/home/.agents/AGENTS.md"
    if not rules_path.is_file():
        sys.stderr.write("missing unix/home/.agents/AGENTS.md\n")
        return 1
    if "mise run lease" not in rules_path.read_text(encoding="utf-8"):
        sys.stderr.write(
            "unix/home/.agents/AGENTS.md does not document the background lease rule\n"
        )
        return 1
    sweep = subprocess.run(
        [sys.executable, "-I", "-B", "tasks/py/lease.py", "sweep", "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    if sweep.returncode != 0:
        sys.stderr.write(
            sweep.stderr.strip() or sweep.stdout.strip() or "lease sweep failed"
        )
        sys.stderr.write("\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
