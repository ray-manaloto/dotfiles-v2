"""Cyclopts-backed CLI entrypoint for `mise run ports:check`.

"Port" here means porting a feature from a sunset repository, never a network port.
"""

from __future__ import annotations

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
from dotfiles_py.time_ns import now_ns_pair

DEFAULT_LEDGER = "docs/port-ledger.json"


def _err(
    code: PortsCheckErrorCode, message: str, **detail: str
) -> PortsCheckErrorEntry:
    return PortsCheckErrorEntry(code=code, message=message, detail=detail or None)


def _location_problem(repo_root: Path, location: str) -> str | None:
    """Return why *location* is unusable, or None when every listed path exists."""
    for raw in (part.strip() for part in location.split(",")):
        if not raw:
            return "empty path in location"
        pure = PurePosixPath(raw)
        if pure.is_absolute() or ".." in pure.parts:
            return f"{raw!r} must be repository-relative without '..'"
        if not (repo_root / pure).exists():
            return f"{raw!r} does not exist"
    return None


def _entry_findings(
    entry: PortLedgerEntry, repo_root: Path
) -> list[PortsCheckErrorEntry]:
    out: list[PortsCheckErrorEntry] = []
    if entry.status in {PortStatus.PORTED, PortStatus.SUPERSEDED}:
        if not entry.location:
            out.append(
                _err(
                    PortsCheckErrorCode.ERR_INCOMPLETE_ENTRY,
                    f"{entry.id}: {entry.status.value} entry needs a location",
                    id=entry.id,
                )
            )
        else:
            problem = _location_problem(repo_root, entry.location)
            if problem:
                out.append(
                    _err(
                        PortsCheckErrorCode.ERR_MISSING_LOCATION,
                        f"{entry.id}: {entry.status.value} location {problem}",
                        id=entry.id,
                        location=entry.location,
                    )
                )
    elif entry.status is PortStatus.PENDING and not entry.slug:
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


def check_ledger(
    repo_root: Path, ledger_path: Path
) -> tuple[PortLedger | None, list[PortsCheckErrorEntry]]:
    """Validate the ledger file against the schema and the repository tree."""
    try:
        raw = ledger_path.read_bytes()
    except OSError as exc:
        return None, [_err(PortsCheckErrorCode.ERR_IO_FAILURE, f"{ledger_path}: {exc}")]
    try:
        ledger = PortLedger.model_validate_json(raw)
    except ValidationError as exc:
        return None, [
            _err(
                PortsCheckErrorCode.ERR_SCHEMA_INVALID,
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}",
            )
            for e in exc.errors()
        ]
    errors = _duplicate_findings(ledger.entries)
    for entry in ledger.entries:
        errors.extend(_entry_findings(entry, repo_root))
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
        (_emit_json if json_out else _emit_human)(resp)
        return resp.rc

    return app


def main(argv: Sequence[str] | None = None) -> int:
    app = _build_app()
    result = app(argv, result_action="return_value")
    return result if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())
