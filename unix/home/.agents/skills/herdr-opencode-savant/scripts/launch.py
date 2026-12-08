#!/usr/bin/env python3
"""Probe SubQ Savant 1.4 Free availability and ensure a standing read-only Herdr tab."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Generator, Mapping, Sequence
from pathlib import Path
from typing import Any, Callable

MODEL_ID = "opencode/subq-savant-1.4-free"
MODEL_VARIANT = "opencode/subq-savant-1.4-free#max"
AGENT = "plan"
DEFAULT_TAB_NAME = "review-savant"
PROBE_TIMEOUT_SECONDS = 10.0
ENSURE_LOCK_TIMEOUT_SECONDS = 30.0
EGM_SKILL_REL = Path(".agents/skills/egm-adversarial-review/SKILL.md")


class _EnsureLockTimeout(Exception):
    """Raised when the per-folder ensure lock cannot be acquired within the deadline."""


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
    *, runner: Runner | None = None, home: Path | None = None
) -> tuple[int, dict[str, Any]]:
    """Probe `opencode models` for MODEL_ID; exit 0 if listed, 2 for fail-open skip."""
    run = runner if runner is not None else _default_runner
    egm_present = has_egm_skill(home)
    rc, stdout, stderr = run(["opencode", "models"], timeout=PROBE_TIMEOUT_SECONDS)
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
    """Return the last flag value matching any name in `names` (CLI last-wins semantics)."""
    found: str | None = None
    idx = 0
    while idx < len(items):
        item = items[idx]
        matched = False
        for name in names:
            if item == name and idx + 1 < len(items):
                found = items[idx + 1]
                idx += 2
                matched = True
                break
            if name.startswith("--") and item.startswith(name + "="):
                found = item.split("=", 1)[1]
                idx += 1
                matched = True
                break
        if not matched:
            idx += 1
    return found


def is_matching_savant_argv(argv: Sequence[object]) -> bool:
    """Return True iff argv launches read-only `opencode mini` on SubQ Savant 1.4 Free [max]."""
    items = [str(a) for a in argv]
    if len(items) < 2 or Path(items[0]).name != "opencode" or items[1] != "mini":
        return False
    model = _flag_value(items, "--model", "-m")
    agent = _flag_value(items, "--agent")
    return model == MODEL_VARIANT and agent == AGENT


def _norm_path(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return str(Path(raw).expanduser())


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
    detail_fn: Callable[[str], tuple[dict[str, Any] | None, str | None]],
    folder: str | None = None,
    space_id: str | None = None,
    headless_only: bool = False,
    known_terminal_spaces: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Find an existing live local tab named `name`, failing closed on unreadable metadata or wrong mode/cwd."""
    want_cwd = _norm_path(folder)
    for term in terminals:
        addr = str(term.get("address") or "")
        if not addr:
            continue
        tname = tab_name_from_where(term.get("where"))
        if tname != name and term.get("name") != name:
            continue
        if headless_only and " / " in str(term.get("where") or ""):
            continue
        if space_id and known_terminal_spaces:
            known_space = known_terminal_spaces.get(addr)
            if known_space is not None and known_space != space_id:
                # Snapshot-known out-of-space terminal: exclude before hc get so
                # a tab that closes meanwhile cannot abort the whole lookup.
                continue
        info, detail_err = detail_fn(addr)
        if detail_err or info is None:
            return None, detail_err or f"hc get {addr} --json failed"
        raw_labels = info.get("labels")
        if not isinstance(raw_labels, dict):
            raw_labels = term.get("labels")
        labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
        if headless_only and ("herdr.space" in labels or "herdr.tab" in labels):
            continue
        tab_space = labels.get("herdr.space")
        if space_id and tab_space != space_id:
            # A resolved GUI space requires positive evidence: a missing,
            # empty, or non-string herdr.space label never matches.
            continue
        raw_fg = info.get("foreground")
        fg: dict[str, Any] = raw_fg if isinstance(raw_fg, dict) else {}
        argv = fg.get("argv")
        if not isinstance(argv, list) or not argv:
            return None, (
                f"existing live tab {name!r} ({addr}) has no verifiable foreground argv; "
                "close it first"
            )
        if not is_matching_savant_argv(argv):
            return None, (
                f"existing live tab {name!r} ({addr}) is not running read-only "
                f"`opencode mini --model {MODEL_VARIANT} --agent {AGENT}`; close it first"
            )
        tab_cwd_raw = fg.get("cwd")
        tab_cwd = _norm_path(tab_cwd_raw)
        if want_cwd and tab_cwd != want_cwd:
            return None, (
                f"existing live tab {name!r} ({addr}) cwd is {tab_cwd or 'unknown'}, "
                f"expected {want_cwd}; close it first"
            )
        return {
            "status": "existing",
            "terminal": addr,
            "tab": labels.get("herdr.tab"),
            "name": name,
            "cwd": tab_cwd_raw,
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


def resolve_space_for_folder(
    resolved_folder: str, spaces_payload: object
) -> str | None:
    """Find a local Herdr GUI space ID whose folder matches `resolved_folder`."""
    want_folder = _norm_path(resolved_folder)
    if not want_folder or not isinstance(spaces_payload, dict):
        return None
    spaces = spaces_payload.get("spaces")
    if not isinstance(spaces, list):
        return None
    for space in spaces:
        if not isinstance(space, dict) or space.get("machine"):
            continue
        if _norm_path(space.get("folder")) == want_folder:
            sid = space.get("id")
            return str(sid) if sid else None
    return None


def _state_dir(home: Path | None, env_map: Mapping[str, str]) -> Path:
    if home is not None:
        return home / ".local/state"
    xdg = env_map.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / ".local/state"


@contextlib.contextmanager
def _ensure_lock(
    *,
    name: str,
    resolved_folder: str,
    home: Path | None,
    env_map: Mapping[str, str],
) -> Generator[None, None, None]:
    """Serialize discovery and creation per `(resolved_folder, name)` across callers.

    Acquisition is bounded by ENSURE_LOCK_TIMEOUT_SECONDS (nonblocking retries):
    a suspended holder must not hang later callers indefinitely.
    """
    lock_dir = _state_dir(home, env_map) / "herdr-opencode-savant"
    lock_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{resolved_folder}\0{name}".encode()).hexdigest()[:16]
    lock_path = lock_dir / f"ensure-{digest}.lock"
    with lock_path.open("a+", encoding="utf-8") as fh:
        deadline = time.monotonic() + ENSURE_LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _EnsureLockTimeout(
                        f"ensure lock contention: timed out after "
                        f"{ENSURE_LOCK_TIMEOUT_SECONDS:g}s waiting for {lock_path}"
                    ) from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def ensure_tab(
    *,
    folder: Path,
    name: str = DEFAULT_TAB_NAME,
    hc_bg: bool = False,
    allow_missing_egm: bool = False,
    runner: Runner | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Ensure a standing read-only `review-savant` tab is available; exit 2 if retired/429."""
    run = runner if runner is not None else _default_runner
    probe_rc, probe_info = probe_model(runner=run, home=home)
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

    resolved_folder = str(folder.expanduser().resolve())
    env_map = env if env is not None else dict(os.environ)
    hc_tid = env_map.get("HC_TERMINAL_ID", "")

    lock_stack = contextlib.ExitStack()
    try:
        lock_stack.enter_context(
            _ensure_lock(
                name=name, resolved_folder=resolved_folder, home=home, env_map=env_map
            )
        )
    except _EnsureLockTimeout as exc:
        return 2, {**probe_info, "status": "skipped", "reason": str(exc)}
    except OSError as exc:
        return 1, {
            **probe_info,
            "status": "error",
            "error": f"ensure lock setup failed: {exc}",
        }
    with lock_stack:
        ls_rc, ls_out, ls_err = run(["hc", "ls", "--json"], timeout=15.0)
        ls_data = _json_loads(ls_out) if ls_rc == 0 else None
        if not isinstance(ls_data, dict) or not isinstance(
            ls_data.get("terminals"), list
        ):
            return 1, {
                **probe_info,
                "status": "error",
                "error": ls_err.strip() or "hc ls --json missing terminals list",
            }

        local_terms = _local_live_terminals(ls_data)

        terminal_spaces: dict[str, str] = {}

        def _lookup_space_id() -> str | None:
            if hc_bg:
                return None
            sp_rc, sp_out, _ = run(["herdr-app", "ls"], timeout=15.0)
            if sp_rc != 0:
                return None
            sp_data = _json_loads(sp_out)
            spaces_list = sp_data.get("spaces") if isinstance(sp_data, dict) else None
            if isinstance(spaces_list, list):
                terminal_spaces.clear()
                for space in spaces_list:
                    if not isinstance(space, dict) or space.get("machine"):
                        continue
                    space_val = space.get("id")
                    if not isinstance(space_val, str) or not space_val:
                        continue
                    for tab in space.get("tabs") or []:
                        if not isinstance(tab, dict):
                            continue
                        for pane in tab.get("terminals") or []:
                            if isinstance(pane, dict) and isinstance(
                                pane.get("terminal"), str
                            ):
                                terminal_spaces[pane["terminal"]] = space_val
            sid = resolve_space_for_folder(resolved_folder, sp_data)
            if sid:
                return sid
            return resolve_current_space(hc_tid, sp_data) if hc_tid else None

        space_id: str | None = None
        space_checked = False
        has_named: list[dict[str, Any]] = []
        if not hc_bg:
            has_named = [
                t
                for t in local_terms
                if tab_name_from_where(t.get("where")) == name or t.get("name") == name
            ]
            if has_named:
                # Resolve the requested space before reuse checks so a same-named
                # tab in another space (even with a matching cwd) is never reused.
                space_id = _lookup_space_id()
                space_checked = True

        seen_spaces: list[str] = []

        def detail(addr: str) -> tuple[dict[str, Any] | None, str | None]:
            c, o, err_text = run(["hc", "get", addr, "--json"], timeout=15.0)
            if c != 0:
                msg = err_text.strip() or o.strip() or f"exit {c}"
                return None, f"hc get {addr} --json failed ({msg})"
            parsed = _json_loads(o)
            if not isinstance(parsed, dict):
                return None, f"hc get {addr} --json returned invalid JSON"
            raw_labels = parsed.get("labels")
            if isinstance(raw_labels, dict):
                tab_space = raw_labels.get("herdr.space")
                if isinstance(tab_space, str) and tab_space:
                    seen_spaces.append(tab_space)
            return parsed, None

        existing: dict[str, Any] | None = None
        err: str | None = None
        if hc_bg or space_id is not None or not has_named:
            # GUI reuse requires a resolved space ID: an unresolved lookup must
            # never fall through to an unverified same-named tab. Headless
            # (hc_bg) reuse is unaffected.
            existing, err = find_existing_savant(
                local_terms,
                name=name,
                detail_fn=detail,
                folder=resolved_folder,
                space_id=space_id,
                headless_only=hc_bg,
                known_terminal_spaces=terminal_spaces,
            )
        if (
            err
            and not hc_bg
            and not space_checked
            and not err.startswith("hc get ")
            and seen_spaces
        ):
            space_id = _lookup_space_id()
            space_checked = True
            if space_id:
                existing, err = find_existing_savant(
                    local_terms,
                    name=name,
                    detail_fn=detail,
                    folder=resolved_folder,
                    space_id=space_id,
                    headless_only=hc_bg,
                    known_terminal_spaces=terminal_spaces,
                )
        if err:
            return 1, {**probe_info, "status": "error", "error": err}
        if existing is not None:
            return 0, {**probe_info, **existing}

        argv = build_launch_argv()
        if not hc_bg and not space_checked:
            space_id = _lookup_space_id()

        if space_id:
            tab_rc, tab_out, tab_err = run(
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
            tab_term = tab_data.get("terminal") if isinstance(tab_data, dict) else None
            tab_err_msg = tab_data.get("error") if isinstance(tab_data, dict) else None
            if (
                tab_rc != 0
                or not isinstance(tab_data, dict)
                or bool(tab_err_msg)
                or not isinstance(tab_term, str)
                or not tab_term
            ):
                return 1, {
                    **probe_info,
                    "status": "error",
                    "error": str(tab_err_msg or "")
                    or tab_err.strip()
                    or tab_out.strip()
                    or f"herdr-app tab.new exited {tab_rc}",
                }
            return 0, {
                **probe_info,
                "status": "launched",
                "transport": "herdr-app",
                "space": space_id,
                "tab": tab_data.get("tab"),
                "terminal": tab_term,
                "name": name,
                "cwd": resolved_folder,
            }

        bg_rc, bg_out, bg_err = run(
            [
                "hc",
                "run",
                "--bg",
                "--no-parent",
                "--outlive-parent",
                "--json",
                "--name",
                name,
                "--cwd",
                resolved_folder,
                "--",
                *argv,
            ],
            timeout=30.0,
        )
        bg_data = _json_loads(bg_out) if bg_rc == 0 else None
        bg_addr = bg_data.get("address") if isinstance(bg_data, dict) else None
        if bg_rc != 0 or not isinstance(bg_addr, str) or not bg_addr:
            return 1, {
                **probe_info,
                "status": "error",
                "error": bg_err.strip()
                or bg_out.strip()
                or f"hc run --bg exited {bg_rc}",
            }
        return 0, {
            **probe_info,
            "status": "launched",
            "transport": "hc",
            "space": None,
            "tab": None,
            "terminal": bg_addr,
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
