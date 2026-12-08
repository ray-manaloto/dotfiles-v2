#!/usr/bin/env python3
"""Probe SubQ Savant 1.4 Free availability and ensure a standing read-only Herdr tab."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable

MODEL_ID = "opencode/subq-savant-1.4-free"
MODEL_VARIANT = "opencode/subq-savant-1.4-free#max"
AGENT = "plan"
DEFAULT_TAB_NAME = "review-savant"
PROBE_TIMEOUT_SECONDS = 10.0
EGM_SKILL_REL = Path(".agents/skills/egm-adversarial-review/SKILL.md")

# (argv, timeout) -> (returncode, stdout, stderr)
Runner = Callable[..., tuple[int, str, str]]


def _default_runner(
    argv: Sequence[str], *, timeout: float = 30.0
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        return 124, "", str(exc)
    except OSError as exc:
        return 127, "", str(exc)


def _json_loads(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def egm_skill_path(home: Path | None = None) -> Path:
    """Return expected path to the managed egm-adversarial-review SKILL.md."""
    base = home if home is not None else Path.home()
    return base / EGM_SKILL_REL


def has_egm_skill(home: Path | None = None) -> bool:
    """Return True when egm-adversarial-review is installed for native OpenCode discovery."""
    return egm_skill_path(home).is_file()


def parse_models_output(stdout: str) -> list[str]:
    """Return non-empty trimmed model IDs printed by `opencode models`."""
    return [line.strip() for line in stdout.splitlines() if line.strip()]


def probe_model(
    *, runner: Runner = _default_runner, home: Path | None = None
) -> tuple[int, dict[str, Any]]:
    """Probe `opencode models` for MODEL_ID; exit 0 if listed, 2 for fail-open skip."""
    egm_present = has_egm_skill(home)
    rc, stdout, stderr = runner(["opencode", "models"], timeout=PROBE_TIMEOUT_SECONDS)
    base: dict[str, Any] = {
        "model_id": MODEL_ID,
        "model": MODEL_VARIANT,
        "agent": AGENT,
        "egm_skill_present": egm_present,
    }
    if rc != 0:
        detail = stderr.strip() or f"opencode models exited {rc}"
        return 2, {
            **base,
            "available": False,
            "reason": f"probe failed ({detail})",
        }
    if MODEL_ID not in parse_models_output(stdout):
        return 2, {
            **base,
            "available": False,
            "reason": f"{MODEL_ID} not listed in opencode models (retired or unavailable)",
        }
    return 0, {
        **base,
        "available": True,
        "reason": "listed in opencode models",
    }


def tab_name_from_where(where: object) -> str:
    """Extract `<tab>` from `hc ls --json`'s `"<space> / <tab>"` `where` label."""
    text = where if isinstance(where, str) else ""
    return text.split(" / ", 1)[1] if " / " in text else text


def _flag_value(items: Sequence[str], *names: str) -> str | None:
    for idx, item in enumerate(items):
        for name in names:
            if item == name and idx + 1 < len(items):
                return items[idx + 1]
            if name.startswith("--") and item.startswith(name + "="):
                return item.split("=", 1)[1]
    return None


def is_matching_savant_argv(argv: Sequence[object]) -> bool:
    """Return True iff argv launches read-only `opencode mini` on SubQ Savant 1.4 Free [max]."""
    items = [str(a) for a in argv]
    if not items or Path(items[0]).name != "opencode":
        return False
    if "mini" not in items[1:]:
        return False
    model = _flag_value(items, "--model", "-m")
    agent = _flag_value(items, "--agent")
    return model == MODEL_VARIANT and agent == AGENT


def _local_live_terminals(hc_ls: object) -> list[dict[str, Any]]:
    rows = hc_ls.get("terminals") if isinstance(hc_ls, dict) else None
    if not isinstance(rows, list):
        return []
    return [
        t
        for t in rows
        if isinstance(t, dict)
        and t.get("state") == "live"
        and "/" not in str(t.get("address") or "")
    ]


def find_existing_savant(
    terminals: Sequence[dict[str, Any]],
    *,
    name: str,
    detail_fn: Callable[[str], dict[str, Any]],
) -> tuple[dict[str, Any] | None, str | None]:
    """Find an existing live local tab named `name` and verify read-only plan argv."""
    for term in terminals:
        addr = str(term.get("address") or "")
        if not addr:
            continue
        raw_labels = term.get("labels")
        labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
        tname = tab_name_from_where(term.get("where"))
        if tname != name and term.get("name") != name:
            continue
        info = detail_fn(addr)
        raw_fg = info.get("foreground")
        fg: dict[str, Any] = raw_fg if isinstance(raw_fg, dict) else {}
        argv = fg.get("argv") or info.get("argv") or []
        if not isinstance(argv, list) or not is_matching_savant_argv(argv):
            return None, (
                f"existing live tab {name!r} ({addr}) is not running read-only "
                f"`opencode mini --model {MODEL_VARIANT} --agent {AGENT}`; close it first"
            )
        return {
            "status": "existing",
            "terminal": addr,
            "tab": labels.get("herdr.tab"),
            "name": name,
            "cwd": fg.get("cwd") or info.get("cwd"),
        }, None
    return None, None


def build_launch_argv() -> list[str]:
    """Return exact read-only opencode mini argv for review-savant."""
    return ["opencode", "mini", "--model", MODEL_VARIANT, "--agent", AGENT]


def resolve_current_space(hc_terminal_id: str, spaces_payload: object) -> str | None:
    """Find the local Herdr GUI space ID owning `hc_terminal_id`."""
    if not hc_terminal_id or not isinstance(spaces_payload, dict):
        return None
    spaces = spaces_payload.get("spaces")
    if not isinstance(spaces, list):
        return None
    for space in spaces:
        if not isinstance(space, dict) or space.get("machine"):
            continue
        for tab in space.get("tabs") or []:
            if not isinstance(tab, dict):
                continue
            for pane in tab.get("terminals") or []:
                if isinstance(pane, dict) and pane.get("terminal") == hc_terminal_id:
                    sid = space.get("id")
                    return str(sid) if sid else None
    return None


def _parse_hc_started_addr(stdout: str) -> str | None:
    for token in stdout.strip().split():
        if token.startswith("t") and len(token) >= 2:
            cleaned = token.rstrip(".,:")
            if cleaned[1:].isalnum():
                return cleaned
    return None


def ensure_tab(
    *,
    folder: Path,
    name: str = DEFAULT_TAB_NAME,
    hc_bg: bool = False,
    allow_missing_egm: bool = False,
    runner: Runner = _default_runner,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Ensure a standing read-only `review-savant` tab is available; exit 2 if retired/429."""
    probe_rc, probe_info = probe_model(runner=runner, home=home)
    if probe_rc != 0:
        return probe_rc, {**probe_info, "status": "skipped"}

    if not probe_info["egm_skill_present"] and not allow_missing_egm:
        return 1, {
            **probe_info,
            "status": "error",
            "error": (
                f"missing {egm_skill_path(home)}; sync dotfiles or pass --allow-missing-egm"
            ),
        }

    ls_rc, ls_out, ls_err = runner(["hc", "ls", "--json"], timeout=15.0)
    ls_data = _json_loads(ls_out) if ls_rc == 0 else None
    if not isinstance(ls_data, dict):
        return 1, {
            **probe_info,
            "status": "error",
            "error": ls_err.strip() or "hc ls --json failed",
        }

    def detail(addr: str) -> dict[str, Any]:
        c, o, _ = runner(["hc", "get", addr, "--json"], timeout=15.0)
        parsed = _json_loads(o) if c == 0 else None
        return parsed if isinstance(parsed, dict) else {}

    existing, err = find_existing_savant(
        _local_live_terminals(ls_data), name=name, detail_fn=detail
    )
    if err:
        return 1, {**probe_info, "status": "error", "error": err}
    if existing is not None:
        return 0, {**probe_info, **existing}

    resolved_folder = str(folder.expanduser().resolve())
    argv = build_launch_argv()
    env_map = env if env is not None else dict(os.environ)
    hc_tid = env_map.get("HC_TERMINAL_ID", "")

    space_id: str | None = None
    if not hc_bg and hc_tid:
        sp_rc, sp_out, _ = runner(["herdr-app", "ls"], timeout=15.0)
        if sp_rc == 0:
            space_id = resolve_current_space(hc_tid, _json_loads(sp_out))

    if space_id:
        tab_rc, tab_out, tab_err = runner(
            [
                "herdr-app",
                "do",
                "tab.new",
                "--space",
                space_id,
                "--name",
                name,
                "--folder",
                resolved_folder,
                "--focus",
                "false",
                "--argv",
                json.dumps(argv),
            ],
            timeout=30.0,
        )
        tab_data = _json_loads(tab_out) if tab_rc == 0 else None
        if tab_rc != 0 or not isinstance(tab_data, dict) or "terminal" not in tab_data:
            return 1, {
                **probe_info,
                "status": "error",
                "error": tab_err.strip()
                or tab_out.strip()
                or f"herdr-app tab.new exited {tab_rc}",
            }
        return 0, {
            **probe_info,
            "status": "launched",
            "transport": "herdr-app",
            "space": space_id,
            "tab": tab_data.get("tab"),
            "terminal": tab_data.get("terminal"),
            "name": name,
            "cwd": resolved_folder,
        }

    bg_rc, bg_out, bg_err = runner(
        ["hc", "run", "--bg", "--name", name, "--cwd", resolved_folder, "--", *argv],
        timeout=30.0,
    )
    if bg_rc != 0:
        return 1, {
            **probe_info,
            "status": "error",
            "error": bg_err.strip() or bg_out.strip() or f"hc run --bg exited {bg_rc}",
        }
    return 0, {
        **probe_info,
        "status": "launched",
        "transport": "hc",
        "space": None,
        "tab": None,
        "terminal": _parse_hc_started_addr(bg_out),
        "name": name,
        "cwd": resolved_folder,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="Check whether SubQ Savant 1.4 Free is listed")
    ens = sub.add_parser("ensure", help="Ensure a standing read-only review-savant tab")
    ens.add_argument(
        "--folder", default=".", help="Working folder for the launched tab"
    )
    ens.add_argument("--name", default=DEFAULT_TAB_NAME, help="Herdr tab/terminal name")
    ens.add_argument(
        "--hc-bg",
        action="store_true",
        help="Force headless `hc run --bg` instead of `herdr-app do tab.new`",
    )
    ens.add_argument(
        "--allow-missing-egm",
        action="store_true",
        help="Allow launch even if ~/.agents/skills/egm-adversarial-review/SKILL.md is absent",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "probe":
        code, payload = probe_model()
    else:
        code, payload = ensure_tab(
            folder=Path(args.folder),
            name=args.name,
            hc_bg=args.hc_bg,
            allow_missing_egm=args.allow_missing_egm,
        )
    sys.stdout.write(json.dumps(payload) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
