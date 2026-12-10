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
import sys
from pathlib import Path

# (path, executable?, required substrings)
EXPECTATIONS: tuple[tuple[str, bool, tuple[str, ...]], ...] = (
    (
        "tasks/container/guest-smoke",
        True,
        (
            '"--project <ray-manaloto/repo>" required=#true',
            '"--harness <names>"',
            '"--dry-run"',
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
            '"--flow <name>" required=#true',
            "codex | zcode | claude-mcp | opencode-graphify",
            "codex login --device-auth",
            "env:zcode-login",
            "claude mcp login",
            "opencode mcp auth graphify",
        ),
    ),
    (
        "tasks/env/zcode-login",
        True,
        (
            '"--project <ray-manaloto/repo>"',
            'name="proj-${project#*/}"',
            "guests run on pc only",
        ),
    ),
    (
        "docs/project-containers.md",
        False,
        (
            "Harness acceptance for every project guest",
            "container:guest-smoke",
            "container:auth",
        ),
    ),
    (
        "unix/home/.agents/skills/mise-bootstrap-ops/SKILL.md",
        False,
        ("## 9. Project-Guest Bring-Up", "container:guest-smoke", "container:auth"),
    ),
)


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
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in needles:
            if needle not in text:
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
