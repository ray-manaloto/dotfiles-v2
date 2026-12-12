"""Cyclopts-backed CLI entrypoint for `mise run ports:check`.

"Port" here means porting a feature from a sunset repository, never a network port.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Annotated

import cyclopts
import orjson
from pydantic import ValidationError

from dotfiles_py.generated.port_ledger_schema import (
    PortLedger,
    PortLedgerEntry,
    PortsCheckCounts,
    PortsCheckErrorCode,
    PortsCheckErrorEntry,
    PortsCheckResponse,
    PortsCheckReturnCode,
    PortsCheckReturnEntry,
    PortStatus,
)
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair

DEFAULT_LEDGER = "docs/port-ledger.json"


def _err(
    code: PortsCheckErrorCode, message: str, **detail: str
) -> PortsCheckErrorEntry:
    return PortsCheckErrorEntry(code=code, message=message, detail=detail or None)


def _tracked_files(repo_root: Path) -> frozenset[str] | None:
    """Return the repository's tracked paths, or None when git cannot list them."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files", "-z"],
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return frozenset(p for p in out.decode("utf-8", "surrogateescape").split("\0") if p)


def _location_problem(
    repo_root: Path, location: str, tracked: frozenset[str]
) -> str | None:
    """Return why *location* is unusable, or None when every listed path is tracked.

    A path counts when it is a tracked file or a directory holding tracked files; a
    symlink counts only when it is tracked and its target stays inside the repository.
    """
    root = repo_root.resolve()
    for raw in (part.strip() for part in location.split(",")):
        if not raw:
            return "empty path in location"
        pure = PurePosixPath(raw)
        if pure.is_absolute() or ".." in pure.parts:
            return f"{raw!r} must be repository-relative without '..'"
        rel = pure.as_posix()
        below = [t for t in tracked if t.startswith(rel + "/")]
        if rel not in tracked and not below:
            return f"{raw!r} is not a tracked file or directory"
        target = repo_root / pure
        if not target.exists():
            return f"{raw!r} does not exist"
        if rel not in tracked and not any((repo_root / t).exists() for t in below):
            return f"{raw!r} has no tracked file left on disk"
        if not target.resolve().is_relative_to(root):
            return f"{raw!r} resolves outside the repository"
    return None


def _entry_findings(
    entry: PortLedgerEntry, repo_root: Path, tracked: frozenset[str]
) -> list[PortsCheckErrorEntry]:
    out: list[PortsCheckErrorEntry] = []
    if entry.status in {PortStatus.PORTED, PortStatus.SUPERSEDED}:
        location = (entry.location or "").strip()
        if not location:
            out.append(
                _err(
                    PortsCheckErrorCode.ERR_INCOMPLETE_ENTRY,
                    f"{entry.id}: {entry.status.value} entry needs a location",
                    id=entry.id,
                )
            )
        else:
            problem = _location_problem(repo_root, location, tracked)
            if problem:
                out.append(
                    _err(
                        PortsCheckErrorCode.ERR_MISSING_LOCATION,
                        f"{entry.id}: {entry.status.value} location {problem}",
                        id=entry.id,
                        location=location,
                    )
                )
    elif entry.status is PortStatus.PENDING and not (entry.slug or "").strip():
        out.append(
            _err(
                PortsCheckErrorCode.ERR_INCOMPLETE_ENTRY,
                f"{entry.id}: pending entry needs a slug or PR reference",
                id=entry.id,
            )
        )
    return out


def _duplicate_findings(
    entries: Sequence[PortLedgerEntry],
) -> list[PortsCheckErrorEntry]:
    out: list[PortsCheckErrorEntry] = []
    for label, keys in (
        ("id", [e.id for e in entries]),
        ("feature", [" ".join(e.feature.lower().split()) for e in entries]),
    ):
        for key, n in Counter(keys).items():
            if n > 1:
                out.append(
                    _err(
                        PortsCheckErrorCode.ERR_DUPLICATE,
                        f"duplicate {label} {key!r} appears {n} times",
                        field=label,
                        value=key,
                    )
                )
    return out


def _wire_problems(doc: object) -> list[str]:
    """Reject documents the model would accept but the wire schema forbids."""
    if not isinstance(doc, dict):
        return ["document must be a JSON object"]
    out: list[str] = []
    if "field_schema" in doc:
        out.append("field_schema: internal model name; use the '$schema' key")
    if "$schema" in doc and not isinstance(doc["$schema"], str):
        out.append("$schema: must be a string")
    version = doc.get("version")
    if isinstance(version, bool) or not isinstance(version, int):
        out.append("version: must be the integer 1")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        out.append("entries: must be an array")
        entries = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        for key in ("location", "slug", "verified"):
            if (
                key in entry
                and entry[key] is not None
                and not isinstance(entry[key], str)
            ):
                out.append(f"entries.{i}.{key}: must be a string or null")
    return out


def check_ledger(
    repo_root: Path, ledger_path: Path
) -> tuple[PortLedger | None, list[PortsCheckErrorEntry]]:
    """Validate the ledger file against the schema and the repository tree."""
    try:
        raw = ledger_path.read_bytes()
    except OSError as exc:
        return None, [_err(PortsCheckErrorCode.ERR_IO_FAILURE, f"{ledger_path}: {exc}")]
    try:
        doc = orjson.loads(raw)
    except orjson.JSONDecodeError as exc:
        return None, [
            _err(PortsCheckErrorCode.ERR_SCHEMA_INVALID, f"invalid JSON: {exc}")
        ]
    wire = _wire_problems(doc)
    if wire:
        return None, [_err(PortsCheckErrorCode.ERR_SCHEMA_INVALID, m) for m in wire]
    try:
        ledger = PortLedger.model_validate(doc, strict=False)
    except ValidationError as exc:
        return None, [
            _err(
                PortsCheckErrorCode.ERR_SCHEMA_INVALID,
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}",
            )
            for e in exc.errors()
        ]
    errors = _duplicate_findings(ledger.entries)
    tracked = _tracked_files(repo_root)
    if tracked is None:
        errors.append(
            _err(
                PortsCheckErrorCode.ERR_IO_FAILURE,
                f"{repo_root}: git ls-files failed; cannot confirm tracked locations",
            )
        )
    else:
        for entry in ledger.entries:
            errors.extend(_entry_findings(entry, repo_root, tracked))
    return ledger, errors


def build_response(
    *,
    repo_root: Path,
    ledger_path: Path,
    warn_only: bool,
    ledger: PortLedger | None,
    errors: list[PortsCheckErrorEntry],
) -> PortsCheckResponse:
    ts, ns = now_ns_pair()
    by_status = Counter(e.status for e in ledger.entries) if ledger else Counter()
    counts = PortsCheckCounts(
        ported=by_status[PortStatus.PORTED],
        superseded=by_status[PortStatus.SUPERSEDED],
        dropped=by_status[PortStatus.DROPPED],
        pending=by_status[PortStatus.PENDING],
        total=sum(by_status.values()),
    )
    rc = 1 if errors and not warn_only else 0
    code = PortsCheckReturnCode.RET_FINDINGS if errors else PortsCheckReturnCode.RET_OK
    try:
        shown = ledger_path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        shown = ledger_path.as_posix()
    return PortsCheckResponse(
        command="ports:check",
        ledger_path=shown,
        warn_only=warn_only,
        rc=rc,
        counts=counts,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=[PortsCheckReturnEntry(code=code)],
    )


def _log_findings(resp: PortsCheckResponse) -> None:
    """Send findings to the shared dual-sink logger on stderr; stdout stays pure JSON."""
    if not resp.errors:
        return
    configure_logging(level=logging.WARNING, console_stream=sys.stderr, colors=False)
    log = get_logger("ports_ledger")
    for err in resp.errors:
        log.warning("ports_check_finding", code=err.code.value, message=err.message)


def _emit_json(resp: PortsCheckResponse) -> None:
    sys.stdout.write(orjson.dumps(resp.model_dump(mode="json")).decode("utf-8") + "\n")


def _emit_human(resp: PortsCheckResponse) -> None:
    c = resp.counts
    sys.stdout.write(
        f"ports:check {resp.ledger_path} total={c.total} ported={c.ported} "
        f"superseded={c.superseded} dropped={c.dropped} pending={c.pending} "
        f"findings={len(resp.errors)}\n"
    )
    label = "WARN" if resp.warn_only else "ERROR"
    for err in resp.errors:
        sys.stdout.write(f"  [{label}:{err.code.value}] {err.message or ''}\n")
    if resp.errors:
        sys.stdout.write(
            "  Fix docs/port-ledger.json (check the port ledger before building).\n"
        )


def _build_app() -> cyclopts.App:
    app = cyclopts.App(
        name="ports-check",
        help="Validate the prior-art port ledger and flag stale locations and duplicates.",
        version_flags=(),
    )

    @app.default
    def ports_check_cmd(
        *,
        repo: Annotated[Path | None, cyclopts.Parameter(name="--repo")] = None,
        ledger: Annotated[Path | None, cyclopts.Parameter(name="--ledger")] = None,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        warn_only: Annotated[
            bool, cyclopts.Parameter(name="--warn-only", negative="")
        ] = False,
    ) -> int:
        """Validate docs/port-ledger.json against its schema and the repository tree."""
        repo_root = (repo or Path.cwd()).resolve()
        ledger_path = ledger.resolve() if ledger else repo_root / DEFAULT_LEDGER
        parsed, errors = check_ledger(repo_root, ledger_path)
        resp = build_response(
            repo_root=repo_root,
            ledger_path=ledger_path,
            warn_only=warn_only,
            ledger=parsed,
            errors=errors,
        )
        if json_out:
            _log_findings(resp)
            _emit_json(resp)
        else:
            _emit_human(resp)
        return resp.rc

    return app


def main(argv: Sequence[str] | None = None) -> int:
    app = _build_app()
    result = app(argv, result_action="return_value")
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
