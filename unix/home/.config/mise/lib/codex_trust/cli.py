"""Cyclopts-backed CLI entrypoint for `codex_trust` (`codex:hook-trust`, `codex:plugin-update`)."""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Annotated

import cyclopts
import orjson
from cyclopts.exceptions import CycloptsError
from pydantic import BaseModel, TypeAdapter

from codex_trust.probe import probe_hooks
from codex_trust.trust import (
    inspect_hook_trust,
    list_stale_sessions,
    repair_hook_trust,
    update_plugin,
)
from dotfiles_py.generated.codex_trust_schema import (
    CodexTrustErrorCode,
    CodexTrustErrorEntry,
    CodexTrustResponse,
    CodexTrustReturnCode,
    RestartTab,
)
from dotfiles_py.logging import configure_logging


def _emit_json(model_obj: BaseModel) -> None:
    sys.stdout.write(
        orjson.dumps(model_obj.model_dump(mode="json")).decode("utf-8") + "\n"
    )


@contextlib.contextmanager
def _stop_through_python() -> Generator[None]:
    """SIGTERM (a sync at its time limit) ends the repair through its cleanup; a second one can't cut that short."""

    def stop(*_: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sys.exit(128 + signal.SIGTERM)

    before = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def _restart_stale(resp: CodexTrustResponse) -> CodexTrustResponse:
    rc = 1
    tabs = None
    try:
        proc = subprocess.run(
            ["mise", "run", "-q", "codex:restart-stale", "--json"],
            env={**os.environ, "CODEX_HOME": resp.codex_home},
            stdout=subprocess.PIPE,
            check=False,
        )
        rc = proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
        tabs = TypeAdapter(list[RestartTab]).validate_json(proc.stdout)
        if rc == 0:
            return resp.model_copy(update={"restart_tabs": tabs})
        detail = f"restart exited {rc}"
    except OSError as exc:
        detail = f"restart could not start: {exc}"
    except ValueError:
        detail = "restart did not return a valid list of tab outcomes"
    error = CodexTrustErrorEntry(
        code=CodexTrustErrorCode.ERR_RESTART_FAILED,
        message=f"Codex changes were applied, but {detail}. Retry with CODEX_HOME={shlex.quote(resp.codex_home)} mise run codex:restart-stale",
    )
    return resp.model_copy(
        update={"rc": rc or 1, "restart_tabs": tabs, "errors": [*resp.errors, error]}
    )


def _default_log_path() -> Path:
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = (
        Path(os.path.expanduser(xdg_state))
        if xdg_state
        else Path.home() / ".local" / "state"
    )
    return base / "codex-trust" / "codex-trust.log.jsonl"


def _configure_logging(*, json_mode: bool, mutating: bool = False) -> None:
    level = logging.WARNING if json_mode else logging.INFO
    jsonl_path = _default_log_path() if mutating else None
    configure_logging(
        jsonl_path=jsonl_path,
        level=level,
        file_level=logging.INFO,
        logger_name="codex_trust",
    )


def _write_restart_list(resp: CodexTrustResponse) -> None:
    """Print restart outcomes, or the detected stale sessions before a restart."""
    if resp.restart_tabs is not None:
        for tab in resp.restart_tabs:
            sys.stdout.write(
                f"  - {tab.name} ({tab.address}): {tab.status.value}, {tab.reason}\n"
            )
        return
    stale = resp.stale_sessions
    if not stale:
        return
    sys.stdout.write(
        f"restart these Codex sessions: {' '.join(str(s.pid) for s in stale)}\n"
    )
    for sess in stale:
        sys.stdout.write(
            f"  - pid {sess.pid} ({sess.kind.value}, started {sess.started_at}): {sess.command}\n"
        )


def _build_app() -> cyclopts.App:
    app = cyclopts.App(
        name="codex-trust",
        help="Schema-first Codex plugin hook-trust inspection, repair, and pinned updates.",
        version_flags=(),
    )

    @app.command(name="hook-trust")
    def hook_trust_cmd(
        *,
        check: Annotated[bool, cyclopts.Parameter(name="--check", negative="")] = True,
        repair: Annotated[
            bool, cyclopts.Parameter(name="--repair", negative="")
        ] = False,
        stale_sessions: Annotated[
            bool, cyclopts.Parameter(name="--stale-sessions", negative="")
        ] = False,
        managed_plugins_only: Annotated[
            bool, cyclopts.Parameter(name="--managed-plugins-only", negative="")
        ] = False,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        cwd: Annotated[Path | None, cyclopts.Parameter(name="--cwd")] = None,
        codex_home: Annotated[
            Path | None, cyclopts.Parameter(name="--codex-home")
        ] = None,
        declared_dir: Annotated[
            Path | None, cyclopts.Parameter(name="--declared-dir")
        ] = None,
    ) -> int:
        """Inspect Codex hooks visible from one cwd, repair plugin hook trust, or list stale sessions."""
        _ = check
        if declared_dir is not None and (repair or stale_sessions):
            # A caller-chosen declaration must never decide which user hooks --repair trusts.
            sys.stderr.write(
                "codex-trust: --declared-dir is check-only; --repair trusts the bundled declaration\n"
            )
            return 2
        if managed_plugins_only and not repair:
            sys.stderr.write("codex-trust: --managed-plugins-only needs --repair\n")
            return 2
        if repair and stale_sessions:
            sys.stderr.write(
                "codex-trust: --repair and --stale-sessions are mutually exclusive; "
                "--repair already prints the restart list\n"
            )
            return 2
        _configure_logging(json_mode=json_out, mutating=repair)
        if stale_sessions:
            resp = list_stale_sessions(cwd=cwd, codex_home=codex_home)
        elif repair:
            with _stop_through_python():
                resp = repair_hook_trust(
                    cwd=cwd,
                    codex_home=codex_home,
                    managed_plugins_only=managed_plugins_only,
                )
        else:
            resp = inspect_hook_trust(
                cwd=cwd, codex_home=codex_home, declared_dir=declared_dir
            )
        if (
            repair
            and resp.rc == 0
            and (
                resp.repaired_keys
                or resp.pruned_orphans
                or resp.legacy_baselines_pruned
            )
        ):
            resp = _restart_stale(resp)
        if json_out:
            _emit_json(resp)
        else:
            status_lbl = "OK" if resp.rc == 0 else "FAIL"
            sys.stdout.write(
                f"{status_lbl}  codex:hook-trust: codex={resp.codex_version or '?'} "
                f"findings={len(resp.findings)} unmigrated={len(resp.unmigrated_keys)} "
                f"orphans={len(resp.orphaned_keys)} repaired={len(resp.repaired_keys)}\n"
            )
            for finding in resp.findings:
                prefix = "WARNING " if finding.advisory else ""
                sys.stdout.write(
                    f"  - {prefix}[{finding.status.value}] {finding.key}: {finding.issue}\n"
                )
            for key in resp.repaired_keys:
                sys.stdout.write(f"  - [repaired] {key}\n")
            for ret in resp.returns:
                if ret.code in {
                    CodexTrustReturnCode.RET_GIT_DATA_REMOVED,
                    CodexTrustReturnCode.RET_GIT_DATA_KEPT,
                }:
                    sys.stdout.write(f"  - {ret.message}\n")
            for err in resp.errors:
                sys.stderr.write(f"ERROR {err.code.value}: {err.message or ''}\n")
            _write_restart_list(resp)
        return resp.rc

    @app.command(name="hook-probe")
    def hook_probe_cmd(
        *,
        live: Annotated[bool, cyclopts.Parameter(name="--live", negative="")] = False,
        harness: Annotated[
            list[str] | None, cyclopts.Parameter(name="--harness")
        ] = None,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        codex_home: Annotated[
            Path | None, cyclopts.Parameter(name="--codex-home")
        ] = None,
        claude_home: Annotated[
            Path | None, cyclopts.Parameter(name="--claude-home")
        ] = None,
    ) -> int:
        """Run every configured Codex and Claude hook with sample payloads and check its contract."""
        _configure_logging(json_mode=json_out)
        bad = sorted({h for h in harness or [] if h not in ("codex", "claude")})
        if bad:
            sys.stderr.write(
                f"codex-trust: unknown harness {bad}; use codex or claude\n"
            )
            return 2
        if not live:
            sys.stderr.write("Hook replay requires explicit opt-in with --live.\n")
            return 2
        resp = probe_hooks(
            harnesses=tuple(harness) if harness else ("codex", "claude"),
            codex_home=codex_home,
            claude_home=claude_home,
            require_harnesses=bool(harness),
        )
        if json_out:
            _emit_json(resp)
        else:
            status_lbl = "OK" if resp.rc == 0 else "FAIL"
            sys.stdout.write(
                f"{status_lbl}  codex:hook-probe: harnesses={','.join(h.value for h in resp.harnesses) or '-'} "
                f"probed={resp.hooks_probed} errors={len(resp.errors)}\n"
            )
            for err in resp.errors:
                sys.stderr.write(f"ERROR {err.code.value}: {err.message}\n")
        return resp.rc

    @app.command(name="plugin-update")
    def plugin_update_cmd(
        plugin: Annotated[str, cyclopts.Parameter()],
        *,
        ref: Annotated[str | None, cyclopts.Parameter(name="--ref")] = None,
        apply: Annotated[bool, cyclopts.Parameter(name="--apply", negative="")] = False,
        trust_hook_diff: Annotated[
            bool, cyclopts.Parameter(name="--trust-hook-diff", negative="")
        ] = False,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        cwd: Annotated[Path | None, cyclopts.Parameter(name="--cwd")] = None,
        codex_home: Annotated[
            Path | None, cyclopts.Parameter(name="--codex-home")
        ] = None,
    ) -> int:
        """Stage a pinned Codex plugin ref, gate hook-surface diffs, and additively install/trust."""
        _configure_logging(json_mode=json_out, mutating=apply)
        resp = update_plugin(
            plugin,
            ref=ref,
            apply=apply,
            trust_hook_diff=trust_hook_diff,
            cwd=cwd,
            codex_home=codex_home,
        )
        if apply and resp.rc == 0 and resp.applied:
            resp = _restart_stale(resp)
        if json_out:
            _emit_json(resp)
        else:
            status_lbl = "OK" if resp.rc == 0 else "FAIL"
            sys.stdout.write(
                f"{status_lbl}  codex:plugin-update {resp.plugin_id}: "
                f"ref={resp.new_ref or '-'} ver={resp.new_version or '-'} "
                f"hook_surface_unchanged={resp.hook_surface_unchanged} applied={resp.applied}\n"
            )
            if resp.hook_surface_diff and not resp.hook_surface_unchanged:
                sys.stdout.write(resp.hook_surface_diff + "\n")
            for err in resp.errors:
                sys.stderr.write(f"ERROR {err.code.value}: {err.message or ''}\n")
            _write_restart_list(resp)
        return resp.rc

    return app


def main(argv: Sequence[str] | None = None) -> int:
    app = _build_app()
    try:
        result = app(
            list(argv) if argv is not None else sys.argv[1:], exit_on_error=False
        )
    except CycloptsError as exc:
        sys.stderr.write(f"codex-trust: {exc}\n")
        return 2
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
