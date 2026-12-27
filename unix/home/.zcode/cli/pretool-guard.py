#!/usr/bin/env python3
"""ZCode PreToolUse guard entrypoint delegating fail-closed to harness_pretool_guard.py."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any


def _deny_missing(detail: str) -> int:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                f"Blocked by zcode pretool-guard: shared guard unavailable ({detail}); run `mise dot apply`."
            ),
        }
    }
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def _locate_shared_guard() -> Path | None:
    env_override = os.environ.get("DOTFILES_PRETOOL_GUARD", "").strip()
    mise_cfg = os.environ.get("MISE_CONFIG_DIR", "").strip()
    here = Path(__file__).resolve()
    candidates: list[Path] = []
    if env_override:
        candidates.append(Path(env_override))
    if mise_cfg:
        candidates.append(Path(mise_cfg) / "lib" / "harness_pretool_guard.py")
    if len(here.parents) >= 3:
        candidates.append(
            here.parents[2] / ".config" / "mise" / "lib" / "harness_pretool_guard.py"
        )
    home = Path(os.environ.get("HOME") or Path.home())
    candidates.append(home / ".config" / "mise" / "lib" / "harness_pretool_guard.py")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _load_shared() -> Any:
    path = _locate_shared_guard()
    if path is None:
        return None
    spec = importlib.util.spec_from_file_location("harness_pretool_guard", path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SHARED = _load_shared()
if _SHARED is not None:
    _resolve_dcg_bin = _SHARED._resolve_dcg_bin
    check_dcg = _SHARED.check_dcg
    check_file_path = _SHARED.check_file_path
    check_shell_bans = _SHARED.check_shell_bans
    evaluate = _SHARED.evaluate


def main() -> int:
    if _SHARED is None:
        return _deny_missing("harness_pretool_guard.py not found")
    return int(_SHARED.main(default_harness="zcode"))


if __name__ == "__main__":
    raise SystemExit(main())
