"""Cyclopts-backed CLI entrypoint for `mise run deps:apt-pin`."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import cyclopts
import orjson

from deps_apt_pin.direct_run import run_direct
from deps_apt_pin.resolver import (
    AptPinDockerError,
    AptPinKeyError,
    AptPinResolveError,
    find_ca_bundle,
    parse_dockerfile_ubuntu_image,
    prepare_extra_sources,
    probe_apt_cache_url,
    resolve_for_spans,
)
from deps_apt_pin.rewriter import (
    AptPinConfigError,
    AptPinDowngradeError,
    AptPinSpan,
    parse_config_apt_pins,
    plan_and_rewrite_file,
    read_text_preserve_newlines,
    resolve_container_config_files,
)
from dotfiles_py.generated.deps_apt_pin_schema import (
    AptPinAction,
    AptPinErrorCode,
    AptPinErrorEntry,
    AptPinGroupSelector,
    AptPinItem,
    AptPinResolver,
    AptPinResponse,
    AptPinReturnCode,
    AptPinReturnEntry,
    AptPinSnapshot,
    AptPinStatus,
    AptPinSummary,
)
from dotfiles_py.logging import configure_logging, get_logger
from dotfiles_py.time_ns import now_ns_pair

logger = get_logger("deps_apt_pin")


def resolve_apt_pin_state_dir(override: Path | None = None) -> Path:
    """Resolve `$XDG_STATE_HOME/dotfiles-v2` cleanly."""
    if override is not None:
        return override
    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = (
        Path(os.path.expanduser(xdg_state))
        if xdg_state
        else Path.home() / ".local" / "state"
    )
    return base / "dotfiles-v2"


def _configure_logging(
    state_dir: Path | None,
    *,
    json_mode: bool,
    write_log: bool,
) -> None:
    resolved = resolve_apt_pin_state_dir(state_dir)
    jsonl_path = (resolved / "deps-apt-pin.log.jsonl") if write_log else None
    configured = configure_logging(
        jsonl_path=jsonl_path,
        level=logging.WARNING if json_mode else logging.INFO,
        file_level=logging.INFO,
        logger_name="deps_apt_pin",
    )
    if json_mode:
        for handler in configured.handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(
                handler, logging.FileHandler
            ):
                handler.setLevel(logging.WARNING)


def _normalize_multi_filters(values: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    if not values:
        return out
    for raw in values:
        for part in str(raw).split(","):
            tok = part.strip()
            if tok:
                out.append(tok)
    return out


def _build_response(
    *,
    repo_root: Path,
    base_image: str | None,
    check_only: bool,
    apt_cache_used: bool,
    files_checked: int,
    files_modified: int,
    items: list[AptPinItem],
    errors: list[AptPinErrorEntry],
    resolver: AptPinResolver = AptPinResolver.DIRECT,
    group: AptPinGroupSelector = AptPinGroupSelector.ALL,
    installable_only: bool = False,
    snapshot: AptPinSnapshot | None = None,
) -> AptPinResponse:
    ts, ns = now_ns_pair()
    current_cnt = sum(1 for i in items if i.status == AptPinStatus.CURRENT)
    updated_cnt = sum(1 for i in items if i.status == AptPinStatus.UPDATED)
    drifted_cnt = sum(
        1
        for i in items
        if i.status
        in {AptPinStatus.DRIFTED, AptPinStatus.SKEWED, AptPinStatus.UNAVAILABLE}
    )
    skewed_cnt = sum(
        1
        for i in items
        if i.candidate_amd64 is not None
        and i.candidate_arm64 is not None
        and i.candidate_amd64 != i.candidate_arm64
    )
    errors_cnt = len(errors) + sum(1 for i in items if i.status == AptPinStatus.ERROR)

    if errors:
        rc = 2
        ret_code = AptPinReturnCode.RET_ERROR
    elif check_only and (
        any(i.status == AptPinStatus.UNAVAILABLE for i in items)
        if installable_only
        else any(
            i.action != AptPinAction.UNCHANGED or i.status == AptPinStatus.UNAVAILABLE
            for i in items
        )
    ):
        rc = 1
        ret_code = AptPinReturnCode.RET_DRIFT
    elif updated_cnt > 0:
        rc = 0
        ret_code = AptPinReturnCode.RET_UPDATED
    else:
        rc = 0
        ret_code = AptPinReturnCode.RET_OK

    returns = [AptPinReturnEntry(code=ret_code)]
    summary = AptPinSummary(
        files_checked=files_checked,
        files_modified=files_modified,
        total=len(items),
        current=current_cnt,
        updated=updated_cnt,
        drifted=drifted_cnt,
        skewed=skewed_cnt,
        errors_count=errors_cnt,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=returns,
    )
    return AptPinResponse(
        command="deps:apt-pin",
        repo_root=str(repo_root),
        base_image=base_image,
        check_only=check_only,
        apt_cache_used=apt_cache_used,
        rc=rc,
        summary=summary,
        items=items,
        timestamp=ts,
        timestamp_unix_ns=ns,
        errors=errors,
        returns=returns,
        resolver=resolver,
        group=group,
        installable_only=installable_only,
        snapshot=snapshot,
    )


def run_apt_pin(
    repo_root: Path,
    *,
    check_only: bool = False,
    files: Sequence[str] | None = None,
    packages: Sequence[str] | None = None,
    docker_context: str | None = None,
    no_cache: bool = False,
    allow_downgrade: bool = False,
    resolver: AptPinResolver = AptPinResolver.DIRECT,
    group: AptPinGroupSelector = AptPinGroupSelector.ALL,
    indexes_dir: Path | None = None,
    installable_only: bool = False,
    max_snapshot_age: int | None = None,
) -> AptPinResponse:
    """Resolve and check or rewrite `apt:*` pins across container mise configs."""
    resolved_root = repo_root.resolve()
    file_filters = _normalize_multi_filters(files)
    pkg_filters_list = _normalize_multi_filters(packages)
    pkg_filter = set(pkg_filters_list) if pkg_filters_list else None

    errors: list[AptPinErrorEntry] = []
    items: list[AptPinItem] = []
    base_image: str | None = None
    apt_cache_used = False
    files_checked = 0
    files_modified = 0

    # Only the container resolver needs the image; the apt upgrade group runs on a copy without the Dockerfile.
    dockerfile = resolved_root / "docker" / "ubuntu" / "Dockerfile"
    try:
        if resolver == AptPinResolver.CONTAINER or dockerfile.is_file():
            base_image = parse_dockerfile_ubuntu_image(dockerfile)
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(
            AptPinErrorEntry(code=AptPinErrorCode.ERR_IO_FAILURE, message=str(exc))
        )
        return _build_response(
            repo_root=resolved_root,
            base_image=None,
            check_only=check_only,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
            apt_cache_used=False,
            files_checked=0,
            files_modified=0,
            items=items,
            errors=errors,
        )
    except AptPinResolveError as exc:
        errors.append(
            AptPinErrorEntry(code=AptPinErrorCode.ERR_RESOLVE_FAILED, message=str(exc))
        )
        return _build_response(
            repo_root=resolved_root,
            base_image=None,
            check_only=check_only,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
            apt_cache_used=False,
            files_checked=0,
            files_modified=0,
            items=items,
            errors=errors,
        )

    target_files, unmatched_files = resolve_container_config_files(
        resolved_root, file_filters
    )
    if unmatched_files or not target_files:
        detail_msg = (
            f"unmatched --file selector(s) for config.container*.toml: {unmatched_files}"
            if unmatched_files
            else "no unix/home/.config/mise/config.container*.toml files found"
        )
        errors.append(
            AptPinErrorEntry(
                code=AptPinErrorCode.ERR_INVALID_INPUT,
                message=detail_msg,
            )
        )
        return _build_response(
            repo_root=resolved_root,
            base_image=base_image,
            check_only=check_only,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
            apt_cache_used=False,
            files_checked=0,
            files_modified=0,
            items=items,
            errors=errors,
        )

    key_cache: dict[tuple[str, tuple[str, ...]], str] = {}
    matched_packages: set[str] = set()
    parsed_targets: list[tuple[Path, str, str, list[AptPinSpan]]] = []

    for cfg_path in target_files:
        rel = cfg_path.relative_to(resolved_root).as_posix()
        files_checked += 1
        try:
            raw_text = read_text_preserve_newlines(cfg_path)
            spans = parse_config_apt_pins(raw_text, rel)
        except AptPinConfigError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_CONFIG_PARSE, message=str(exc)
                )
            )
            continue
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(
                AptPinErrorEntry(code=AptPinErrorCode.ERR_IO_FAILURE, message=str(exc))
            )
            continue
        filtered_spans = (
            [s for s in spans if s.package in pkg_filter]
            if pkg_filter is not None
            else spans
        )
        matched_packages.update(s.package for s in filtered_spans)
        if filtered_spans:
            parsed_targets.append((cfg_path, rel, raw_text, filtered_spans))

    if pkg_filter is not None and not errors:
        unmatched = sorted(pkg_filter - matched_packages)
        if unmatched:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_INVALID_INPUT,
                    message=f"package(s) not declared in selected files: {unmatched}",
                )
            )

    if errors or not parsed_targets:
        return _build_response(
            repo_root=resolved_root,
            base_image=base_image,
            check_only=check_only,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
            apt_cache_used=False,
            files_checked=files_checked,
            files_modified=0,
            items=items,
            errors=errors,
        )

    if resolver == AptPinResolver.DIRECT:
        outcome = run_direct(
            resolved_root,
            parsed_targets,
            check_only=check_only,
            group=group,
            pkg_filter=pkg_filter,
            file_filters=file_filters,
            allow_downgrade=allow_downgrade,
            indexes_dir=indexes_dir,
            max_snapshot_age=max_snapshot_age,
        )
        if check_only and max_snapshot_age is not None:
            stale = _stale_snapshot(outcome.snapshot, max_snapshot_age)
            if stale is not None:
                message, exemptable = stale
                canary = snapshot_canary_failure() if exemptable else None
                if canary is None:
                    outcome.errors.append(
                        AptPinErrorEntry(
                            code=AptPinErrorCode.ERR_SNAPSHOT_STALE, message=message
                        )
                    )
                else:
                    # The snapshot does not expire and the apt group cannot move it while the
                    # service is down, so the deadline is our own check: warn, do not fail.
                    note = (
                        f"{message}; exempt while the snapshot canary ({canary}) is "
                        "failing: the snapshot does not expire"
                    )
                    logger.warning(
                        "apt_snapshot_age_exempt", canary=canary, detail=message
                    )
                    if outcome.snapshot is not None:
                        outcome.snapshot = outcome.snapshot.model_copy(
                            update={
                                "note": (
                                    f"{outcome.snapshot.note}; {note}"
                                    if outcome.snapshot.note
                                    else note
                                )
                            }
                        )
        return _build_response(
            repo_root=resolved_root,
            base_image=base_image,
            check_only=check_only,
            apt_cache_used=False,
            files_checked=files_checked,
            files_modified=outcome.files_modified,
            items=outcome.items,
            errors=outcome.errors,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
            snapshot=outcome.snapshot,
        )
    if (
        group != AptPinGroupSelector.ALL
        or indexes_dir is not None
        or installable_only
        or max_snapshot_age is not None
    ):
        errors.append(
            AptPinErrorEntry(
                code=AptPinErrorCode.ERR_INVALID_INPUT,
                message="--group, --indexes, --fail-on gone and --max-snapshot-age need --resolver direct",
            )
        )
        return _build_response(
            repo_root=resolved_root,
            base_image=base_image,
            check_only=check_only,
            apt_cache_used=False,
            files_checked=files_checked,
            files_modified=0,
            items=items,
            errors=errors,
            resolver=resolver,
            group=group,
            installable_only=installable_only,
        )

    apt_cache_url = None if no_cache else probe_apt_cache_url()
    ca_bundle = find_ca_bundle()

    for cfg_path, rel, raw_text, filtered_spans in parsed_targets:
        try:
            extra_sources = prepare_extra_sources(raw_text, rel, key_cache=key_cache)
            candidates, used_cache = resolve_for_spans(
                image=base_image or "",  # always read above for this resolver
                spans=filtered_spans,
                extra_sources=extra_sources,
                apt_cache_url=apt_cache_url,
                docker_context=docker_context,
                ca_bundle=ca_bundle,
            )
            apt_cache_used = apt_cache_used or used_cache
            file_items, modified = plan_and_rewrite_file(
                cfg_path,
                rel,
                candidates,
                package_filter=pkg_filter,
                check_only=check_only,
                allow_downgrade=allow_downgrade,
                expected_raw_text=raw_text,
            )
            items.extend(file_items)
            if modified:
                files_modified += 1
        except AptPinConfigError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_CONFIG_PARSE, message=str(exc)
                )
            )
        except AptPinKeyError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_KEY_FINGERPRINT, message=str(exc)
                )
            )
        except AptPinDockerError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_DOCKER_FAILED, message=str(exc)
                )
            )
        except AptPinDowngradeError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_DOWNGRADE_REFUSED, message=str(exc)
                )
            )
        except AptPinResolveError as exc:
            errors.append(
                AptPinErrorEntry(
                    code=AptPinErrorCode.ERR_RESOLVE_FAILED, message=str(exc)
                )
            )
        except (OSError, UnicodeDecodeError) as exc:
            errors.append(
                AptPinErrorEntry(code=AptPinErrorCode.ERR_IO_FAILURE, message=str(exc))
            )

    return _build_response(
        repo_root=resolved_root,
        base_image=base_image,
        check_only=check_only,
        apt_cache_used=apt_cache_used,
        files_checked=files_checked,
        files_modified=files_modified,
        items=items,
        errors=errors,
        resolver=resolver,
        group=group,
        installable_only=installable_only,
    )


CANARY_LABEL = "ci-health-canary"
CANARY_TITLE = "CI health: snapshot.ubuntu.com canary failing"
CANARY_REPO = "ray-manaloto/dotfiles-v2"
CANARY_WORKFLOW = "snapshot-canary.yml"
CANARY_BRANCH = "main"
# The canary runs every 15 minutes; 2 hours (8 missed rounds) means it stopped, so an old
# verdict proves nothing about the service now.
CANARY_MAX_AGE = timedelta(hours=2)


def _recent(value: object, *, now: datetime | None = None) -> bool:
    """True when an ISO-8601 timestamp is set, parseable, and at most CANARY_MAX_AGE old."""
    if not isinstance(value, str) or not value:
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        return False
    delta = (now or datetime.now(UTC)) - stamp
    return timedelta(0) <= delta <= CANARY_MAX_AGE


def _gh_json(gh: str, args: list[str], timeout_s: float) -> object | None:
    """Parsed JSON of one `gh` call, or None when it cannot be read."""
    try:
        done = subprocess.run(
            [gh, *args],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    try:
        return orjson.loads(done.stdout or "null")
    except orjson.JSONDecodeError:
        return None


def snapshot_canary_failure(
    *, repo: str | None = None, timeout_s: float = 15.0
) -> str | None:
    """The snapshot-canary tracking issue (`#N`) only while the canary is failing, else None.

    The snapshot-canary workflow keeps one rolling issue open (label and title as in
    tasks/py/ci_snapshot_canary.py) while snapshot.ubuntu.com fails its probes, but it
    stays open through the first healthy rounds, so an open issue alone is not proof:
    the newest completed scheduled snapshot-canary run on the default branch is the
    canary's live verdict, it must be at most CANARY_MAX_AGE old (the workflow runs every
    15 minutes), and its probe jobs (not the alert job, which can fail on an issue update)
    decide. Manual red-case dispatches are excluded by `--event schedule`. Exempt only on
    a recent failed probe; a recovered canary, a stopped one, any other conclusion, or an
    unreadable state (no gh, no auth, no network) is None, so the age guard stays strict.
    """
    gh = shutil.which("gh")
    if gh is None:
        return None
    target = repo or os.environ.get("GITHUB_REPOSITORY") or CANARY_REPO
    issues = _gh_json(
        gh,
        [
            "issue",
            "list",
            "--repo",
            target,
            "--label",
            CANARY_LABEL,
            "--state",
            "open",
            "--json",
            "number,title",
            "--limit",
            "10",
        ],
        timeout_s,
    )
    ref = None
    for issue in issues if isinstance(issues, list) else []:
        if not isinstance(issue, dict):
            continue
        number = issue.get("number")
        if str(issue.get("title", "")).startswith(CANARY_TITLE) and isinstance(
            number, int
        ):
            ref = f"#{number}"
            break
    if ref is None:
        return None
    runs = _gh_json(
        gh,
        [
            "run",
            "list",
            "--repo",
            target,
            "--workflow",
            CANARY_WORKFLOW,
            "--event",
            "schedule",
            "--branch",
            CANARY_BRANCH,
            "--limit",
            "5",
            "--json",
            "databaseId,status,conclusion,updatedAt",
        ],
        timeout_s,
    )
    newest = None
    for run in runs if isinstance(runs, list) else []:
        if (
            isinstance(run, dict)
            and run.get("status") == "completed"
            and run.get("conclusion")
        ):
            newest = run
            break
    if newest is None or newest["conclusion"] != "failure":
        return None  # no verdict yet, recovered, or another conclusion: no exemption
    if not _recent(newest.get("updatedAt")):
        return None  # the canary stopped running: its old failure proves nothing now
    view = _gh_json(
        gh,
        [
            "run",
            "view",
            str(newest.get("databaseId")),
            "--repo",
            target,
            "--json",
            "jobs",
        ],
        timeout_s,
    )
    jobs = view.get("jobs") if isinstance(view, dict) else None
    probes = {
        str(job.get("conclusion"))
        for job in (jobs if isinstance(jobs, list) else [])
        if isinstance(job, dict) and str(job.get("name", "")).startswith("probe ")
    }
    if probes == {"success"}:
        return None  # only the alert job failed: the service was reachable
    return ref if "failure" in probes else None


def _stale_snapshot(
    snapshot: AptPinSnapshot | None, max_days: int
) -> tuple[str, bool] | None:
    """A snapshot pin problem, and whether a failing snapshot canary can exempt it.

    A snapshot pin freezes Ubuntu security fixes, so an old one is an error; but while
    snapshot.ubuntu.com itself is failing, the pin cannot move and the snapshot does not
    expire, so only the age message is exemptable (a missing or malformed pin never is).
    """
    if snapshot is None or snapshot.current is None:
        return (
            "APT::Snapshot is missing or unreadable, so its age cannot be judged",
            False,
        )
    try:
        stamp = datetime.strptime(snapshot.current, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=UTC
        )
    except ValueError:
        return f"APT::Snapshot {snapshot.current} is not a valid UTC stamp", False
    elapsed = datetime.now(UTC) - stamp
    age = f"{elapsed.days} days {elapsed.seconds // 3600} hours"
    if elapsed <= timedelta(days=max_days):
        return None
    return (
        f"APT::Snapshot {snapshot.current} is {age} old (> {max_days}); "
        "Ubuntu security fixes are frozen until `mise run deps:apt-pin` moves it",
        True,
    )


def _emit_json(resp: AptPinResponse) -> None:
    sys.stdout.write(orjson.dumps(resp.model_dump(mode="json")).decode("utf-8") + "\n")


def _emit_human(resp: AptPinResponse) -> None:
    s = resp.summary
    sys.stdout.write(
        f"deps:apt-pin image={resp.base_image or '-'} files={s.files_checked} "
        f"modified={s.files_modified} total={s.total} current={s.current} "
        f"updated={s.updated} drifted={s.drifted} skewed={s.skewed} "
        f"errors={s.errors_count} cache={resp.apt_cache_used} check={resp.check_only}\n"
    )
    for item in resp.items:
        cur = (
            item.current_amd64
            if item.current_amd64 == item.current_arm64
            else f"amd64={item.current_amd64 or '-'},arm64={item.current_arm64 or '-'}"
        )
        cand = (
            item.candidate_amd64
            if item.candidate_amd64 == item.candidate_arm64
            else f"amd64={item.candidate_amd64 or '-'},arm64={item.candidate_arm64 or '-'}"
        )
        note_part = f" ({item.note})" if item.note else ""
        if item.action != AptPinAction.UNCHANGED or item.status != AptPinStatus.CURRENT:
            sys.stdout.write(
                f"  [{item.status.value}/{item.action.value}] {item.file_path} "
                f"{item.package}: {cur} -> {cand}{note_part}\n"
            )
    if resp.snapshot is not None:
        snap = resp.snapshot
        sys.stdout.write(
            f"  snapshot {snap.current or '-'} -> {snap.target or '-'} "
            f"moved={snap.moved}{f' ({snap.note})' if snap.note else ''}\n"
        )
    for err in resp.errors:
        sys.stderr.write(f"  [error:{err.code.value}] {err.message or ''}\n")


def _build_app() -> cyclopts.App:
    app = cyclopts.App(
        name="deps-apt-pin",
        help="Resolve exact amd64/arm64 apt package pins from verified archive indexes (or throwaway ubuntu containers).",
        version_flags=(),
    )

    @app.default
    def apt_pin_cmd(
        *,
        repo: Annotated[Path | None, cyclopts.Parameter(name="--repo")] = None,
        check: Annotated[bool, cyclopts.Parameter(name="--check", negative="")] = False,
        file: Annotated[
            list[str] | None, cyclopts.Parameter(name="--file", negative="")
        ] = None,
        package: Annotated[
            list[str] | None, cyclopts.Parameter(name="--package", negative="")
        ] = None,
        json_out: Annotated[
            bool, cyclopts.Parameter(name="--json", negative="")
        ] = False,
        docker_context: Annotated[
            str | None, cyclopts.Parameter(name="--docker-context")
        ] = None,
        no_cache: Annotated[
            bool, cyclopts.Parameter(name="--no-cache", negative="")
        ] = False,
        allow_downgrade: Annotated[
            bool, cyclopts.Parameter(name="--allow-downgrade", negative="")
        ] = False,
        state_dir: Annotated[
            Path | None, cyclopts.Parameter(name="--state-dir")
        ] = None,
        write_log: Annotated[
            bool, cyclopts.Parameter(name="--write-log", negative="")
        ] = False,
        resolver: Annotated[
            AptPinResolver | None, cyclopts.Parameter(name="--resolver")
        ] = None,
        group: Annotated[
            AptPinGroupSelector, cyclopts.Parameter(name="--group")
        ] = AptPinGroupSelector.ALL,
        indexes: Annotated[Path | None, cyclopts.Parameter(name="--indexes")] = None,
        fail_on: Annotated[str, cyclopts.Parameter(name="--fail-on")] = "drift",
        max_snapshot_age: Annotated[
            int | None, cyclopts.Parameter(name="--max-snapshot-age")
        ] = None,
    ) -> int:
        """Resolve and check or update apt:* pins across config.container*.toml."""
        resolved_repo = (repo or Path.cwd()).resolve()
        if resolver is None:
            resolver = (
                AptPinResolver.CONTAINER
                if (docker_context or no_cache)
                else AptPinResolver.DIRECT
            )
        try:
            _configure_logging(state_dir, json_mode=json_out, write_log=write_log)
        except OSError as exc:
            err_resp = _build_response(
                repo_root=resolved_repo,
                base_image=None,
                check_only=check,
                resolver=resolver,
                group=group,
                installable_only=fail_on == "gone",
                apt_cache_used=False,
                files_checked=0,
                files_modified=0,
                items=[],
                errors=[
                    AptPinErrorEntry(
                        code=AptPinErrorCode.ERR_IO_FAILURE,
                        message=f"failed to initialize log output: {exc}",
                    )
                ],
            )
            if json_out:
                _emit_json(err_resp)
            else:
                _emit_human(err_resp)
            return err_resp.rc

        input_error: str | None = None
        if fail_on not in {"drift", "gone"}:
            input_error = "--fail-on must be 'drift' or 'gone'"
        elif not check and fail_on != "drift":
            input_error = "--fail-on needs --check"
        elif max_snapshot_age is not None and max_snapshot_age < 0:
            input_error = "--max-snapshot-age must be >= 0"
        elif resolver == AptPinResolver.DIRECT and (docker_context or no_cache):
            input_error = (
                "--docker-context and --no-cache apply only to --resolver container"
            )
        if input_error is not None:
            err_resp = _build_response(
                repo_root=resolved_repo,
                base_image=None,
                check_only=check,
                resolver=resolver,
                group=group,
                installable_only=fail_on == "gone",
                apt_cache_used=False,
                files_checked=0,
                files_modified=0,
                items=[],
                errors=[
                    AptPinErrorEntry(
                        code=AptPinErrorCode.ERR_INVALID_INPUT, message=input_error
                    )
                ],
            )
            if json_out:
                _emit_json(err_resp)
            else:
                _emit_human(err_resp)
            return err_resp.rc
        resp = run_apt_pin(
            resolved_repo,
            check_only=check,
            files=file,
            packages=package,
            docker_context=docker_context,
            no_cache=no_cache,
            allow_downgrade=allow_downgrade,
            resolver=resolver,
            group=group,
            indexes_dir=indexes.resolve() if indexes is not None else None,
            installable_only=fail_on == "gone",
            max_snapshot_age=max_snapshot_age,
        )
        logger.info(
            "deps_apt_pin_complete",
            rc=resp.rc,
            files_checked=resp.summary.files_checked,
            files_modified=resp.summary.files_modified,
            total=resp.summary.total,
            drifted=resp.summary.drifted,
            updated=resp.summary.updated,
            skewed=resp.summary.skewed,
            apt_cache_used=resp.apt_cache_used,
        )
        if json_out:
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
