"""merge-form-docs: the documented merge form matches the live `main` ruleset (issue #812).

`docs/shipping/pr-finish.md` carries one marker, `<!-- merge-form: queue -->` or `<!-- merge-form: direct -->`.
`queue` documents `gh pr merge N --merge --match-head-commit <sha>` without `--author-email`; `direct` documents the
form with it. The live rules for `main` (`gh api repos/<repo>/rules/branches/main`) decide which is true: a
`merge_queue` rule means `queue`. A disagreement fails with `merge-form-docs: ...`.

Live read, so CI runners and the pre-push repo scope skip it; an unreadable ruleset (no gh auth, offline) skips too.
`DOTFILES_DOCTOR_CANARY=1` reads `.merge-form/rules.json` from the working directory instead of GitHub.

Runs under the mise-managed python3: stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = "ray-manaloto/dotfiles-v2"  # the canonical repository the docs describe, not a fork's `gh repo view`
UNREADABLE: list[str] = []  # why the live read failed (for the SKIP line)
DOC = Path("docs/shipping/pr-finish.md")
MARKER = re.compile(r"<!--\s*merge-form:\s*(queue|direct)\s*-->")


def live_has_queue() -> bool | None:
    """True/False from the live rules for `main`, None when they cannot be read."""
    if os.environ.get("DOTFILES_DOCTOR_CANARY") == "1":
        rules = _read_rules()  # a broken fixture must fail, not skip
    else:
        try:
            rules = _read_rules()
        except (
            OSError,
            ValueError,
            subprocess.TimeoutExpired,
        ) as exc:  # no gh, a hang, an API error or a non-JSON reply
            UNREADABLE.append(str(exc)[:200])
            return None
    if not isinstance(rules, list):
        return None
    return any(isinstance(r, dict) and r.get("type") == "merge_queue" for r in rules)


def _read_rules():
    if os.environ.get("DOTFILES_DOCTOR_CANARY") == "1":
        return json.loads(Path(".merge-form/rules.json").read_text(encoding="utf-8"))
    out = subprocess.run(
        ["gh", "api", f"repos/{REPO}/rules/branches/main"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    if out.returncode != 0:
        raise ValueError(f"gh api rules failed: {(out.stderr or out.stdout).strip()}")
    return json.loads(out.stdout)


def main() -> int:
    canary = os.environ.get("DOTFILES_DOCTOR_CANARY") == "1"
    if not canary and (
        os.environ.get("CI") or os.environ.get("DOTFILES_DOCTOR_SCOPE") == "repo"
    ):
        sys.stdout.write(
            "merge-form-docs: SKIP (live ruleset not read in CI or repo scope)\n"
        )
        return 0
    queue = live_has_queue()
    if queue is None:
        reason = UNREADABLE[0] if UNREADABLE else "unexpected rules payload"
        if (
            "404" in reason
        ):  # the canonical repository constant is stale (rename) or the repo is gone
            sys.stdout.write(
                f"merge-form-docs: {REPO} rules endpoint returned 404; update REPO in this check ({reason})\n"
            )
            return 1
        sys.stdout.write(f"merge-form-docs: SKIP (live ruleset unreadable: {reason})\n")
        return 0
    match = MARKER.search(DOC.read_text(encoding="utf-8")) if DOC.is_file() else None
    if not match:
        sys.stdout.write(
            f"merge-form-docs: {DOC} has no `<!-- merge-form: queue|direct -->` marker\n"
        )
        return 1
    documented = match.group(1)
    live = "queue" if queue else "direct"
    if documented != live:
        sys.stdout.write(
            f"merge-form-docs: {DOC} documents the {documented} merge form but the live main ruleset is {live} "
            "(queue: no --author-email; direct: --author-email <owner noreply>)\n"
        )
        return 1
    sys.stdout.write(f"merge-form-docs: OK ({live} form documented and live)\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
