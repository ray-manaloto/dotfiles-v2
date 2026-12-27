"""Snapshot of one live Herdr terminal, used by fleet watch."""

from __future__ import annotations

from herdr_roll.adapters import ADAPTERS, detect_kind
from herdr_roll.herdr import LiveClient, hc_read
from herdr_roll.models import HarnessKind, TerminalSnapshot


def build_terminal(
    live: LiveClient, address: str, coordinator_addr: str | None
) -> TerminalSnapshot:
    """Inspect a single live terminal and resolve its harness kind and session ID."""
    info = live.info.get(address) or {}
    ls_row = live.terminals.get(address) or {}
    fg_pid, fg_argv = live.foreground(address)
    raw_term_argv = info.get("argv")
    term_argv = (
        [str(x) for x in raw_term_argv] if isinstance(raw_term_argv, list) else []
    )
    status_obj = info.get("status")
    status_state = (
        status_obj.get("state")
        if isinstance(status_obj, dict)
        else ls_row.get("status")
    )
    status_app = (
        status_obj.get("app") if isinstance(status_obj, dict) else ls_row.get("agent")
    )
    status_state_str = str(status_state) if isinstance(status_state, str) else None
    status_app_str = str(status_app) if isinstance(status_app, str) else None

    fg_obj = info.get("foreground")
    cwd = (
        (fg_obj.get("cwd") if isinstance(fg_obj, dict) else None)
        or info.get("cwd")
        or ls_row.get("cwd")
    )
    cwd_str = str(cwd) if isinstance(cwd, str) and cwd else None
    title = str(info.get("title") or "")
    raw_turn = info.get("turn")
    turn = (
        raw_turn
        if isinstance(raw_turn, int) and not isinstance(raw_turn, bool)
        else None
    )
    raw_root_pid = info.get("pid")
    root_pid = (
        raw_root_pid
        if isinstance(raw_root_pid, int) and not isinstance(raw_root_pid, bool)
        else None
    )

    kind = detect_kind(status_app_str, fg_argv, term_argv)
    session_id: str | None = None
    if kind is not HarnessKind.SHELL:
        adapter = ADAPTERS[kind]
        screen_text = hc_read(address, lines=120) if kind is HarnessKind.HERMES else ""
        session_id = adapter.session_id(
            address=address,
            tree_pids=live.tree(address),
            fg_argv=fg_argv,
            term_argv=term_argv,
            cwd=cwd_str,
            title=title,
            screen_text=screen_text,
        )

    return TerminalSnapshot(
        address=address,
        kind=kind,
        session_id=session_id,
        cwd=cwd_str,
        fg_argv=list(fg_argv),
        term_argv=list(term_argv),
        pid=root_pid,
        fg_pid=fg_pid,
        status_state=status_state_str,
        status_app=status_app_str,
        title=title,
        turn=turn,
        is_coordinator=(address == coordinator_addr),
    )
