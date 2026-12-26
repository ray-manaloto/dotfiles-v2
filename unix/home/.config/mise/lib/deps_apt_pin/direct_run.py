"""Plan and apply a `deps:apt-pin` run from the direct-index resolver.

Pins and the `APT::Snapshot` ID come from the same verified indexes. The snapshot file
(`assets/container/apt-snapshot.conf`) is the single source of truth for the ID; only a full,
unfiltered Ubuntu bump moves it, forward only, to the newest Date of the Ubuntu release files the
new pins were read from, and only when a Ubuntu pin changes or it is older than `max_snapshot_age`.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from deps_apt_pin.direct import (
    GROUPS,
    SNAPSHOT_RE,
    DirectResult,
    fetch,
    llvm_source,
    read_snapshot_id,
    resolve_direct,
    snapshot_id_from_date,
)
from deps_apt_pin.rewriter import (
    AptPinConfigError,
    AptPinDowngradeError,
    AptPinSpan,
    _atomic_write,
    dpkg_compare,
    is_exact_deb_version,
    plan_and_rewrite_file,
    read_text_preserve_newlines,
)
from dotfiles_py.generated.deps_apt_pin_schema import (
    AptPinAction,
    AptPinErrorCode,
    AptPinErrorEntry,
    AptPinGroup,
    AptPinGroupSelector,
    AptPinItem,
    AptPinSnapshot,
    AptPinStatus,
)

SNAPSHOT_REL = "unix/home/.config/mise/assets/container/apt-snapshot.conf"

ParsedTarget = tuple[Path, str, str, list[AptPinSpan]]


@dataclass  # schema-first-ignore: in-memory working state holding datetimes and sets, never serialized; the wire models are generated
class DirectOutcome:
    items: list[AptPinItem] = field(default_factory=list)
    errors: list[AptPinErrorEntry] = field(default_factory=list)
    files_modified: int = 0
    snapshot: AptPinSnapshot | None = None
    written: dict[Path, str] = field(
        default_factory=dict
    )  # file -> text this run wrote


def _err(code: AptPinErrorCode, message: str) -> AptPinErrorEntry:
    return AptPinErrorEntry(code=code, message=message)


def _find_llvm_source(root: Path):
    for cfg in sorted(
        (root / "unix" / "home" / ".config" / "mise").glob("config.container*.toml")
    ):
        try:
            src = llvm_source(read_text_preserve_newlines(cfg))
        except (tomllib.TOMLDecodeError, KeyError, TypeError, ValueError, OSError):
            continue  # an unselected config that cannot give a source is skipped; selected ones report their own errors
        if src is not None:
            return src
    return None


def run_direct(
    root: Path,
    parsed_targets: list[ParsedTarget],
    *,
    check_only: bool,
    group: AptPinGroupSelector,
    pkg_filter: set[str] | None,
    file_filters: list[str],
    allow_downgrade: bool,
    indexes_dir: Path | None,
    max_snapshot_age: int | None = None,
    get: Callable[[str], bytes] = fetch,
) -> DirectOutcome:
    out = DirectOutcome()
    asked = GROUPS if group == AptPinGroupSelector.ALL else (group.value,)
    all_pkgs = {s.package for _, _, _, spans in parsed_targets for s in spans}

    snap_path = root / SNAPSHOT_REL
    snap_text: str | None
    try:
        snap_text = read_text_preserve_newlines(snap_path)
    except FileNotFoundError:
        snap_text = None
    except (OSError, UnicodeDecodeError) as exc:
        out.errors.append(
            _err(AptPinErrorCode.ERR_IO_FAILURE, f"{SNAPSHOT_REL}: {exc}")
        )
        return out
    current_id = read_snapshot_id(snap_text) if snap_text is not None else None
    if snap_text is not None and current_id is None:
        out.errors.append(
            _err(
                AptPinErrorCode.ERR_CONFIG_PARSE,
                f'{SNAPSHOT_REL}: no APT::Snapshot "<id>"; line',
            )
        )
        return out

    live = resolve_direct(
        all_pkgs,
        llvm=_find_llvm_source(root),
        indexes_dir=indexes_dir,
        groups=asked,
        compare=dpkg_compare,
        get=get,
    )
    refused = set(live.refused_groups)
    for g, msg in live.problems:
        if g is None or g in asked:
            out.errors.append(_err(AptPinErrorCode.ERR_INDEX_FAILED, msg))
    for g, msg in live.availability_problems:
        if g is None or g in asked:
            out.errors.append(_err(AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE, msg))

    # A pin never moves backwards (unless --allow-downgrade); a group with any refusal changes nothing.
    if not allow_downgrade:
        for _, rel, _, spans in parsed_targets:
            for span in spans:
                g = live.groups.get(span.package)
                if g is None or g in refused or not is_exact_deb_version(span.version):
                    continue
                if check_only and g == "ubuntu" and (current_id or indexes_dir):
                    continue  # a check judges Ubuntu pins against the snapshot that serves them, not the live index
                for arch in ("amd64", "arm64"):
                    if span.arch is not None and span.arch.value != arch:
                        continue
                    cand = live.candidates[arch].get(span.package)
                    if cand is not None and dpkg_compare(cand, span.version) < 0:
                        refused.add(g)
                        if g in asked:
                            out.errors.append(
                                _err(
                                    AptPinErrorCode.ERR_DOWNGRADE_REFUSED,
                                    f"{rel}: {span.package} {span.version} is newer than the "
                                    f"index's newest {cand} on {arch}; refused",
                                )
                            )

    if (
        check_only
        and current_id is None
        and indexes_dir is None
        and "ubuntu" in asked
        and "ubuntu" not in refused
        and any(g == "ubuntu" for g in live.groups.values())
    ):
        out.errors.append(
            _err(
                AptPinErrorCode.ERR_CONFIG_PARSE,
                f"{SNAPSHOT_REL}: missing, so Ubuntu pins cannot be checked against the snapshot the image installs from",
            )
        )
        refused.add("ubuntu")

    allowed_groups = {g for g in asked if g not in refused}
    allowed = {
        p
        for p, g in live.groups.items()
        if g in allowed_groups and (pkg_filter is None or p in pkg_filter)
    }
    # Ubuntu pins only move together with APT::Snapshot, which only a full unfiltered bump moves.
    if not check_only and (pkg_filter is not None or file_filters):
        held = {p for p in allowed if live.groups[p] == "ubuntu"}
        if held and pkg_filter is not None and held & pkg_filter:
            out.errors.append(
                _err(
                    AptPinErrorCode.ERR_INVALID_INPUT,
                    "Ubuntu pins move only with APT::Snapshot; run an unfiltered "
                    "`deps:apt-pin` (or --group ubuntu) instead of --package/--file: "
                    + ", ".join(sorted(held & pkg_filter)),
                )
            )
            allowed = set()  # a refused request changes nothing
        elif held and pkg_filter is None:
            stale = sorted(
                {
                    f"{rel}: {span.package}"
                    for _, rel, _, spans in parsed_targets
                    for span in spans
                    if span.package in held
                    and is_exact_deb_version(span.version)
                    and any(
                        live.candidates[a].get(span.package) not in (None, span.version)
                        for a in ("amd64", "arm64")
                        if span.arch is None or span.arch.value == a
                    )
                }
            )
            if stale:
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_INVALID_INPUT,
                        "Ubuntu pins move only with APT::Snapshot; run an unfiltered "
                        "`deps:apt-pin` instead of --file for: " + ", ".join(stale),
                    )
                )
                allowed = set()
        allowed -= held

    # Ubuntu pins are judged against the snapshot that serves them (what the image installs from).
    snap_present: dict[str, dict[str, list[str]]] | None = None
    if check_only and "ubuntu" in allowed_groups and (current_id or indexes_dir):
        ubuntu_pkgs = {p for p, g in live.groups.items() if g == "ubuntu"}
        snap = resolve_direct(
            ubuntu_pkgs,
            llvm=None,
            indexes_dir=indexes_dir,
            groups=("ubuntu",),
            compare=dpkg_compare,
            get=get,
            ubuntu_snapshot_id=current_id,
            snapshot_view=True,
        )
        if snap.problems or snap.availability_problems:
            for _, msg in snap.problems:
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_INDEX_FAILED,
                        f"snapshot {current_id}: {msg}",
                    )
                )
            for _, msg in snap.availability_problems:
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_PACKAGE_UNAVAILABLE,
                        f"snapshot {current_id}: {msg}",
                    )
                )
            allowed -= ubuntu_pkgs
        else:
            snap_present = snap.present

    target_id = snapshot_id_from_date(live.ubuntu_date) if live.ubuntu_date else None
    move = False
    note: str | None = None
    full_run = (
        not check_only
        and pkg_filter is None
        and not file_filters
        and "ubuntu" in allowed_groups
    )
    if full_run:
        ubuntu_changes = any(
            it.action != AptPinAction.UNCHANGED
            for it in _plan_all(
                parsed_targets, live, allowed, True, allow_downgrade, DirectOutcome()
            )
            if live.groups.get(it.package) == "ubuntu"
        )
        # Nothing changed, but the date is too old: move it alone, when the archive has a newer one.
        overdue = (
            max_snapshot_age is not None
            and current_id is not None
            and target_id is not None
            and current_id
            < snapshot_id_from_date(
                datetime.now(UTC) - timedelta(days=max_snapshot_age)
            )
            and target_id > current_id
        )
        if ubuntu_changes or overdue:
            if snap_text is None:
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_IO_FAILURE,
                        f"{SNAPSHOT_REL}: missing; refused",
                    )
                )
                allowed = {p for p in allowed if live.groups[p] != "ubuntu"}
            elif target_id is None or (
                current_id is not None and target_id <= current_id
            ):
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_SNAPSHOT_STALE,
                        f"ubuntu pins would change but the archive Date ({target_id}) is not "
                        f"newer than APT::Snapshot {current_id}; refused",
                    )
                )
                allowed = {p for p in allowed if live.groups[p] != "ubuntu"}
            else:
                move = True

    if not check_only:
        dry = DirectOutcome()
        _plan_all(parsed_targets, live, allowed, True, allow_downgrade, dry)
        if dry.errors:
            out.errors.extend(dry.errors)
            move = False
            allowed = set()

    snap_written = False
    if move and snap_text is not None and target_id is not None:
        new_snap = SNAPSHOT_RE.sub(f'APT::Snapshot "{target_id}";', snap_text, count=1)
        try:
            _atomic_write(snap_path, new_snap, expected_raw_text=snap_text)
        except (AptPinConfigError, OSError) as exc:
            out.errors.append(
                _err(AptPinErrorCode.ERR_IO_FAILURE, f"{SNAPSHOT_REL}: {exc}")
            )
            return out
        snap_written = True
        note = f"moved {current_id} -> {target_id}" + (
            " with the Ubuntu pins"
            if ubuntu_changes
            else f": older than {max_snapshot_age} days"
        )
    elif check_only and target_id and current_id and target_id > current_id:
        note = f"archive Date {target_id} is newer than the snapshot (run without --check to move both)"

    errors_before_apply = len(out.errors)
    # A check never writes; its Ubuntu verdict comes from the snapshot, so a pin newer than the live index is not a downgrade.
    plan_downgrade = allow_downgrade or (check_only and snap_present is not None)
    for item in _plan_all(
        parsed_targets, live, allowed, check_only, plan_downgrade, out, apply=True
    ):
        grp = live.groups.get(item.package)
        update: dict[str, object] = {"group": AptPinGroup(grp) if grp else None}
        present = (
            snap_present
            if (grp == "ubuntu" and snap_present is not None)
            else live.present
        )
        gone = [
            arch
            for arch, cur in (
                ("amd64", item.current_amd64),
                ("arm64", item.current_arm64),
            )
            if cur is not None and cur not in present[arch].get(item.package, [])
        ]
        if gone:
            where = (
                "the snapshot"
                if grp == "ubuntu" and snap_present is not None
                else "its index"
            )
            msg = f"pinned version is gone from {where} on {', '.join(gone)}"
            update["note"] = f"{item.note}; {msg}" if item.note else msg
            if check_only:
                update["status"] = AptPinStatus.UNAVAILABLE
        out.items.append(item.model_copy(update=update))

    if snap_written and snap_text is not None and len(out.errors) > errors_before_apply:
        # The snapshot must stay paired with the pins it serves: undo every write of this run.
        snap_written = False
        out.files_modified = 0
        note = None
        out.items = [
            i.model_copy(
                update={
                    "status": AptPinStatus.ERROR,
                    "note": "rolled back; nothing was written",
                }
            )
            if i.status == AptPinStatus.UPDATED
            else i
            for i in out.items
        ]
        stuck: list[str] = []
        for cfg_path, rel, raw_text, _spans in parsed_targets:
            wrote = out.written.get(cfg_path)
            if wrote is None:
                continue  # this run never wrote it, so a later edit of it is not ours to undo
            try:
                _atomic_write(cfg_path, raw_text, expected_raw_text=wrote)
            except (AptPinConfigError, OSError) as exc:
                stuck.append(rel)
                out.errors.append(
                    _err(
                        AptPinErrorCode.ERR_IO_FAILURE, f"{rel}: rollback failed: {exc}"
                    )
                )
        try:
            _atomic_write(snap_path, snap_text, expected_raw_text=new_snap)
        except (AptPinConfigError, OSError) as exc:
            stuck.append(SNAPSHOT_REL)
            snap_written = True
            out.errors.append(
                _err(
                    AptPinErrorCode.ERR_IO_FAILURE,
                    f"{SNAPSHOT_REL}: rollback failed: {exc}",
                )
            )
        out.errors.append(
            _err(
                AptPinErrorCode.ERR_IO_FAILURE,
                "a pin file could not be rewritten; "
                + (
                    "these files may still hold this run's changes: " + ", ".join(stuck)
                    if stuck
                    else "every write of this run was rolled back"
                ),
            )
        )

    out.snapshot = AptPinSnapshot(
        path=SNAPSHOT_REL,
        current=current_id,
        target=target_id,
        moved=snap_written,
        note=note,
    )
    return out


def _plan_all(
    parsed_targets: list[ParsedTarget],
    live: DirectResult,
    allowed: set[str],
    check_only: bool,
    allow_downgrade: bool,
    out: DirectOutcome,
    *,
    apply: bool = False,
) -> list[AptPinItem]:
    """Run `plan_and_rewrite_file` on every file for the *allowed* packages."""
    items: list[AptPinItem] = []
    for cfg_path, rel, raw_text, _spans in parsed_targets:
        try:
            file_items, modified = plan_and_rewrite_file(
                cfg_path,
                rel,
                live.candidates,
                package_filter=allowed,
                check_only=check_only,
                allow_downgrade=allow_downgrade,
                expected_raw_text=raw_text,
            )
        except AptPinConfigError as exc:
            out.errors.append(_err(AptPinErrorCode.ERR_CONFIG_PARSE, str(exc)))
            continue
        except AptPinDowngradeError as exc:
            out.errors.append(_err(AptPinErrorCode.ERR_DOWNGRADE_REFUSED, str(exc)))
            continue
        except (OSError, UnicodeDecodeError) as exc:
            out.errors.append(_err(AptPinErrorCode.ERR_IO_FAILURE, str(exc)))
            continue
        items.extend(file_items)
        if apply and modified:
            out.files_modified += 1
            out.written[cfg_path] = read_text_preserve_newlines(cfg_path)
    return items
