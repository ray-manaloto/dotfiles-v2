"""Orchestrate policy-selected upgrades inside one newly created worktree."""

# ruff: noqa: T201 -- this task prints its plan, progress and artifact locations.
import argparse
import html
import json
import os
import shlex
import subprocess
import sys
import tomllib
from datetime import date
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deps_bulk_fixups as fixups
import deps_bulk_mise as mise_tools
import deps_bulk_pins as pins
import deps_bulk_policy as policy
import deps_bulk_sources as other_sources


def command(root, *args, capture=False, data=None):
    # The invoking mise task exports its project and venv. Resolve the new
    # worktree's settings afresh, including its planning-with-files PLAN_ID.
    env = {k: v for k, v in os.environ.items() if not k.startswith("usage_")}
    for key in (
        "VIRTUAL_ENV",
        "MISE_PROJECT_ROOT",
        "MISE_CONFIG_ROOT",
        "MISE_CONFIG_DIR",
        "MISE_ORIGINAL_CWD",
        "PLAN_ID",
    ):
        env.pop(key, None)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env.update(
        MISE_YES="1",
        MISE_AUTO_INSTALL="0",
        MISE_NOT_FOUND_AUTO_INSTALL="0",
        DOTFILES_DOCTOR_SCOPE="repo",
    )
    return subprocess.run(
        args,
        cwd=root,
        env=env,
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        stdout=subprocess.PIPE if capture else None,
        check=True,
    ).stdout


def git_paths(root, *args):
    return [
        os.fsdecode(p)
        for p in command(root, "git", *args, "-z", capture=True).split(b"\0")
        if p
    ]


def new_worktree(root, base):
    for _ in range(8):
        slug = f"deps-bulk-{date.today().isoformat()}-{uuid4().hex[:8]}"
        branch_ref = f"refs/heads/wt/{slug}"
        try:
            command(root, "git", "show-ref", "--verify", "--quiet", branch_ref)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
        else:
            continue
        try:
            command(root, "mise", "run", "worktree:new", "--base", base, slug)
        except subprocess.CalledProcessError:
            # Retry only if another run won this exact random branch name.
            try:
                command(root, "git", "show-ref", "--verify", "--quiet", branch_ref)
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 1:
                    raise
                raise
            continue
        listing = command(
            root, "git", "worktree", "list", "--porcelain", "-z", capture=True
        )
        for record in listing.split(b"\0\0"):
            fields = record.split(b"\0")
            if f"branch refs/heads/wt/{slug}".encode() in fields:
                target = Path(os.fsdecode(fields[0].removeprefix(b"worktree ")))
                identity = branch_identity(target)
                snapshot = snapshot_source(target)
                if (
                    target.resolve() != Path(root).resolve()
                    and identity["branch"] == f"wt/{slug}"
                    and identity["head"] == base
                    and snapshot["status"] == b""
                ):
                    return target
                raise RuntimeError(
                    "worktree:new did not produce the expected clean branch at the planned commit"
                )
    raise RuntimeError(
        "could not allocate a unique date-prefixed deps:bulk worktree branch"
    )


def branch_identity(root):
    """Return the current symbolic branch (or empty for detached HEAD) and commit."""
    head = command(root, "git", "rev-parse", "--verify", "HEAD", capture=True)
    try:
        branch = command(
            root, "git", "symbolic-ref", "--quiet", "--short", "HEAD", capture=True
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        branch = b""
    return {"branch": branch.decode().strip(), "head": head.decode().strip()}


def snapshot_source(root):
    """Fingerprint source identity, index, and visible worktree inputs for discovery."""
    identity = branch_identity(root)
    index_tree = command(root, "git", "write-tree", capture=True).decode().strip()
    status = command(
        root,
        "git",
        "status",
        "--porcelain=v2",
        "-z",
        "--untracked-files=all",
        "--ignored=no",
        capture=True,
    )
    index_entries = command(root, "git", "ls-files", "-v", "-z", capture=True)
    hidden = []
    for record in index_entries.split(b"\0"):
        if not record:
            continue
        tag, separator, path = record.partition(b" ")
        if not separator or tag != b"H":
            hidden.append(os.fsdecode(path or record))
    if hidden:
        raise RuntimeError(
            "source worktree has hidden or non-normal index entries: "
            + ", ".join(sorted(hidden)[:8])
        )
    return {**identity, "index_tree": index_tree, "status": status}


def verify_snapshot(root, snapshot):
    """Fail if any source identity or visible input changed during discovery."""
    current = snapshot_source(root)
    if current != snapshot:
        raise RuntimeError(
            "source snapshot changed during dependency discovery; refusing to apply"
        )
    return current


def gates(root):
    for args in (
        ("hk", "check", "--all"),
        ("mise", "doctor", "project"),
        ("mise", "run", "py:test"),
    ):
        command(root, "mise", "run", "gate:slot", "--", *args)


def modified(root):
    tracked = git_paths(root, "diff", "--no-renames", "--name-only")
    new = git_paths(root, "ls-files", "--others", "--exclude-standard")
    return tracked, new


def _changed_since(root, tree):
    staged = git_paths(root, "diff", "--cached", "--name-only", "--no-renames", tree)
    tracked, new = modified(root)
    return sorted(set(staged) | set(tracked) | set(new))


def _row_owned_paths(root, row):
    """Return paths a row and its registered fixup may change."""
    owned = set()
    members = row.get("members")
    for item in [row, *(members if isinstance(members, list) else [])]:
        if not isinstance(item, dict):
            continue
        location = item.get("location")
        if (
            isinstance(location, str)
            and location
            and not location.startswith("Ubuntu ")
        ):
            path = Path(location)
            if not path.is_absolute() and ".." not in path.parts:
                owned.add(path.as_posix())
    owned.update(str(path) for path in row.get("owned_paths", []))

    source = str(row.get("source") or "")
    name = str(row.get("name") or "")
    if source in {"uv-package", "uv-lock"}:
        owned.update({"pyproject.toml", "uv.lock"})
    if name == "llvm":
        owned.add("docker/ubuntu/Dockerfile")
    if source == "mise-tool":
        config_dir = Path(root) / "unix/home/.config/mise"
        environment = str(row.get("environment") or "")
        env_config = config_dir / f"config.{environment}.toml" if environment else None
        config_path = (
            env_config
            if env_config and env_config.is_file()
            else config_dir / "config.toml"
        )
        owned.add(str(config_path.relative_to(root)))
        for lock_path in config_dir.glob("mise*.lock"):
            if lock_path.is_symlink() or not lock_path.is_file():
                continue
            try:
                document = tomllib.loads(lock_path.read_text(encoding="utf-8"))
            except OSError, tomllib.TOMLDecodeError:
                continue
            if name in document.get("tools", {}):
                owned.add(str(lock_path.relative_to(root)))
        import deps_bulk_sidecars

        for ref in deps_bulk_sidecars._lock_refs(config_dir):
            if ref.get("tool") != name:
                continue
            directory = config_dir / ref["path"]
            if directory.is_dir() and not directory.is_symlink():
                owned.update(
                    str(path.relative_to(root))
                    for path in directory.rglob("*")
                    if path.is_file() and not path.is_symlink()
                )

    registry_path = Path(root) / fixups.REGISTRY_PATH
    if registry_path.exists():
        entries = fixups.load_registry(Path(root))
        fixup = entries.get(name)
        if fixup is None:
            fixup = next(
                (
                    candidate
                    for candidate in entries.values()
                    if isinstance(candidate, dict)
                    and name in candidate.get("aliases", [])
                ),
                None,
            )
        if fixup is None and name.startswith("pypi:"):
            fixup = entries.get("pypi:*")
        if isinstance(fixup, dict):
            for item in fixup.get("files", []):
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    owned.add(item["path"])
    return owned


def checkpoint(root, baseline_tree=None, owned_paths=None, expected_identity=None):
    if baseline_tree is None:
        baseline_tree = (
            command(root, "git", "write-tree", capture=True).decode().strip()
        )
    changed = _changed_since(root, baseline_tree)
    if not changed:
        raise ValueError("update produced no change to the dependency files")
    allowed = set(owned_paths or ())
    unexpected = sorted(set(changed) - allowed)
    if unexpected:
        raise RuntimeError(
            "update changed files outside selected ownership: "
            + ", ".join(unexpected[:8])
        )
    for relative in changed:
        if (Path(root) / relative).is_symlink():
            raise RuntimeError(f"update created or changed a symlink: {relative}")
    if expected_identity is not None:
        _check_branch(root, expected_identity)
    command(
        root,
        "git",
        "add",
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
        data=b"".join(os.fsencode(":(literal)" + path) + b"\0" for path in changed),
    )


def rollback(root, baseline_tree=None, owned_paths=None):
    """Restore selected trial files to their last accepted index snapshot."""
    if baseline_tree is None:
        baseline_tree = (
            command(root, "git", "write-tree", capture=True).decode().strip()
        )
    changed = _changed_since(root, baseline_tree)
    untracked = set(git_paths(root, "ls-files", "--others", "--exclude-standard"))
    tracked = [path for path in changed if path not in untracked]
    new = [path for path in changed if path in untracked]
    allowed = set(owned_paths or ())
    owned_tracked = [path for path in tracked if path in allowed]
    owned_new = [path for path in new if path in allowed]
    unexpected = sorted(set(changed) - allowed)
    if owned_tracked:
        command(
            root,
            "git",
            "restore",
            "--source",
            baseline_tree,
            "--staged",
            "--worktree",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            data=b"".join(
                os.fsencode(":(literal)" + path) + b"\0" for path in owned_tracked
            ),
        )
    for path in owned_new:
        command(root, "git", "clean", "-fd", "--", ":(literal)" + path)
    remaining = sorted(set(_changed_since(root, baseline_tree)) & allowed)
    if remaining:
        raise RuntimeError(
            "rollback could not restore the trial snapshot: " + ", ".join(remaining[:8])
        )
    if unexpected:
        raise RuntimeError(
            "rollback restored selected files but left unrelated changes for inspection: "
            + ", ".join(unexpected[:8])
        )


def pr_body(root, rows):
    entries = json.loads(
        (root / "unix/home/.config/mise/assets/release-review-tools.json").read_text()
    )
    tools = {entry["id"] for entry in entries["tools"]}
    rows = [policy.public_row(row) for row in rows]
    lines = ["## Dependency updates", ""]
    for row in rows:
        if row["status"] != "applied":
            continue
        url = policy.safe_url(row.get("url"))
        if row["name"] in tools:
            try:
                raw = command(
                    root,
                    "mise",
                    "run",
                    "deps:release-delta",
                    "--json",
                    "--tool",
                    row["name"],
                    "--from",
                    row["old"],
                    capture=True,
                )
                items = json.loads(raw)["items"]
                for item in items:
                    for release in item["releases"]:
                        if release["version"] == row["new"]:
                            url = policy.safe_url(release["url"]) or url
            except subprocess.CalledProcessError, KeyError, ValueError:
                print(
                    f"Release delta unavailable for {row['name']}; using discovery link.",
                    file=sys.stderr,
                )
        for item in row.get("members") or [row]:
            label = " ".join(
                html.escape(str(item[k])).replace("\n", " ") for k in ("name", "old")
            )
            link = url if item is row else policy.safe_url(item.get("url")) or url
            lines.append(
                f"- {label} → {html.escape(item['new'])} "
                + (f"(<{link}>)" if link else "(release link unavailable)")
            )
        if row.get("reason"):
            lines.append(f"  {html.escape(row['reason'])}")
    lines.extend(["", "## Dropped updates", ""])
    dropped = [row for row in rows if row["status"] == "dropped"]
    for row in dropped:
        for item in row.get("members") or [row]:
            lines.append(
                f"- {html.escape(item['name'])} {html.escape(item['old'])} → "
                f"{html.escape(item['new'])}: {html.escape(row['reason'])}"
            )
    if not dropped:
        lines.append("None.")
    return "\n".join(lines) + "\n"


class WorktreeIdentityChanged(RuntimeError):
    """A worktree changed identity; do not mutate its new branch contents."""


def _check_branch(root, expected):
    actual = branch_identity(root)
    if actual != expected:
        raise WorktreeIdentityChanged(
            "bulk worktree branch or HEAD changed during apply; refusing further mutations"
        )


def _infrastructure_error(exc):
    typed = tuple(
        candidate
        for candidate in (
            getattr(fixups, "PrerequisiteUnavailable", None),
            getattr(other_sources, "ResolverInfrastructureError", None),
        )
        if isinstance(candidate, type) and issubclass(candidate, BaseException)
    )
    if isinstance(exc, (OSError, subprocess.TimeoutExpired, *typed)):
        return True
    if isinstance(exc, subprocess.CalledProcessError):
        return exc.returncode in {70, 75, 126, 127} or exc.returncode < 0
    return False


def _failure_reason(target, exc):
    if isinstance(exc, subprocess.CalledProcessError):
        return f"{Path(exc.cmd[0]).name} exited {exc.returncode}"
    if isinstance(exc, OSError):
        return f"{type(exc).__name__} (errno {exc.errno})"
    return (
        str(exc).replace(str(target), "<worktree>").replace(str(Path.home()), "<home>")
    )


def _apply_unit(target, rows, adapters, baseline, identity, save):
    """Apply one row or one uv transaction; return accepted rows and fixup notes."""
    owned_before = set().union(*(_row_owned_paths(target, row) for row in rows))
    notes_by_row = {id(row): [] for row in rows}
    try:
        _check_branch(target, identity)
        before_apply = getattr(fixups, "before_apply", None)
        if before_apply is not None:
            for row in rows:
                _check_branch(target, identity)
                prerequisites = before_apply(target, row)
                notes_by_row[id(row)].extend(prerequisites or [])

        is_uv_batch = all(
            row.get("source") in {"uv-package", "uv-lock"} for row in rows
        ) and callable(getattr(other_sources, "apply_group", None))
        if is_uv_batch:
            _check_branch(target, identity)
            other_sources.apply_group(target, rows)
            _check_branch(target, identity)
            for row in rows:
                _check_branch(target, identity)
                notes_by_row[id(row)].extend(fixups.apply(target, row) or [])
                _check_branch(target, identity)
        else:
            for row in rows:
                _check_branch(target, identity)
                adapters[row["source"]].apply(target, row)
                _check_branch(target, identity)
                notes_by_row[id(row)].extend(fixups.apply(target, row) or [])
                _check_branch(target, identity)

        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        checkpoint(
            target,
            baseline_tree=baseline,
            owned_paths=owned_before | owned_after,
            expected_identity=identity,
        )
    except KeyboardInterrupt, SystemExit:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(target, baseline, owned_before | owned_after)
        raise
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(target, baseline, owned_before | owned_after)
        if _infrastructure_error(exc):
            raise
        if len(rows) > 1 and all(
            row.get("source") in {"uv-package", "uv-lock"} for row in rows
        ):
            middle = len(rows) // 2
            accepted = []
            for half in (rows[:middle], rows[middle:]):
                half_baseline = (
                    command(target, "git", "write-tree", capture=True).decode().strip()
                )
                accepted.extend(
                    _apply_unit(target, half, adapters, half_baseline, identity, save)
                )
            return accepted
        reason = _failure_reason(target, exc)
        for row in rows:
            row.update(status="dropped", reason=reason)
        save()
        return []
    except BaseException:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(target, baseline, owned_before | owned_after)
        raise
    return [(row, notes_by_row[id(row)]) for row in rows]


def apply_group(target, group, adapters, save):
    """Apply owned transactions, verify their combined tree, and bisect bad sets."""
    before = command(target, "git", "write-tree", capture=True).decode().strip()
    identity = branch_identity(target)
    owned_before = set().union(*(_row_owned_paths(target, row) for row in group))
    pending = []
    uv_rows = [row for row in group if row.get("source") in {"uv-package", "uv-lock"}]
    uv_batch = callable(getattr(other_sources, "apply_group", None))
    units = []
    seen_uv = False
    for row in group:
        if uv_batch and row.get("source") in {"uv-package", "uv-lock"}:
            if not seen_uv:
                units.append(uv_rows)
                seen_uv = True
            continue
        units.append([row])

    try:
        for unit in units:
            unit_baseline = (
                command(target, "git", "write-tree", capture=True).decode().strip()
            )
            pending.extend(
                _apply_unit(target, unit, adapters, unit_baseline, identity, save)
            )
    except BaseException:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in group))
        rollback(target, before, owned_before | owned_after)
        raise
    if not pending:
        return
    try:
        _check_branch(target, identity)
        if any(row["source"] == "mise-tool" for row, _ in pending):
            mise_tools.relock(target, [row for row, _ in pending])
            _check_branch(target, identity)
            owned_after = set().union(
                *(_row_owned_paths(target, row) for row, _ in pending)
            )
            if _changed_since(target, before):
                checkpoint(
                    target,
                    baseline_tree=before,
                    owned_paths=owned_before | owned_after,
                    expected_identity=identity,
                )
        _check_branch(target, identity)
        gates(target)
        _check_branch(target, identity)
        changed = _changed_since(target, before)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        owned = owned_before | owned_after
        if sorted(set(changed) - owned):
            raise RuntimeError(
                "verification changed files outside selected ownership: "
                + ", ".join(sorted(set(changed) - owned)[:8])
            )
        if any(modified(target)):
            raise RuntimeError(
                "verification left unstaged or untracked dependency files"
            )
    except KeyboardInterrupt, SystemExit:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(target, before, owned_before | owned_after)
        raise
    except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as exc:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(target, before, owned_before | owned_after)
        if _infrastructure_error(exc):
            raise
        if len(pending) == 1:
            gates(
                target
            )  # A broken baseline or infrastructure outage must fail the run.
            row = pending[0][0]
            row.update(
                status="dropped",
                reason=(
                    f"{shlex.join(exc.cmd[4:] or exc.cmd)} exited {exc.returncode}"
                    if isinstance(exc, subprocess.CalledProcessError)
                    else f"relock or verification failed: {_failure_reason(target, exc)}"
                ),
            )
            save()
        else:
            middle = len(pending) // 2
            for half in (pending[:middle], pending[middle:]):
                apply_group(target, [row for row, _ in half], adapters, save)
    except BaseException:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(target, before, owned_before | owned_after)
        raise
    else:
        for row, notes in pending:
            row.update(status="applied", reason=" ".join(notes))
        save()


def execute(root, args):
    started = policy.timestamp()
    base = command(root, "git", "rev-parse", "HEAD", capture=True).decode().strip()
    state = {"phase": "discovery", "base": base, "gate": "not-run", "ship": "not-run"}
    parent = root / ".planning" / "deps-bulk"
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix=started + "-", dir=parent))
    summary = output / "summary.json"
    source_snapshot = None
    if args.apply:
        try:
            source_snapshot = snapshot_source(root)
            if source_snapshot["status"] or source_snapshot["head"] != base:
                raise RuntimeError(
                    "--apply requires a clean source worktree at the planned commit"
                )
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            policy.write_summary(
                summary, [], started, run_error=str(exc), execution=state
            )
            print(
                f"Cannot establish the source snapshot. See {summary}", file=sys.stderr
            )
            return 2
    candidates = []
    adapters = {}
    for module in (mise_tools, other_sources, pins):
        try:
            discovered = module.discover(root)
        except (
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as exc:
            discovered = [
                dict(
                    name=module.__name__,
                    source="discovery",
                    status="error",
                    reason=str(exc),
                )
            ]
        for row in discovered:
            candidates.append(row)
            adapters[row["source"]] = module
    try:
        rows = policy.plan(
            root,
            candidates,
            args.only,
            args.exclude,
            args.include_majors,
            args.include_held,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        policy.write_summary(summary, [], started, run_error=str(exc), execution=state)
        print(f"Dependency policy could not be read. See {summary}", file=sys.stderr)
        return 2
    policy.print_plan(rows)
    sys.stdout.flush()
    inventory = policy.write_summary(summary, rows, started, execution=state)
    print(f"Summary {summary}", flush=True)
    selected = [row for row in rows if row["status"] == "selected"]
    if not inventory["complete"]:
        print(
            f"Incomplete discovery: {len(inventory['errors'])} errors. See {summary}",
            file=sys.stderr,
        )
        return 2
    if not args.apply or not selected:
        return 0
    try:
        verify_snapshot(root, source_snapshot)
        return apply_selected(
            root, args, base, selected, rows, adapters, output, summary, started, state
        )
    except (
        KeyboardInterrupt,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        for step in ("gate", "ship"):
            if state[step] == "running":
                state[step] = "failed"
        error = str(exc) or type(exc).__name__
        report = policy.write_summary(
            summary, rows, started, run_error=error, execution=state
        )
        print(f"deps:bulk stopped: {report['run_error']}", file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


def apply_selected(
    root, args, base, selected, rows, adapters, output, summary, started, state
):
    def record(**updates):
        state.update(updates)
        policy.write_summary(summary, rows, started, execution=state)

    selected.sort(key=lambda r: (r["source"], r["name"]) != ("renovate-regex", "mise"))
    record(phase="preflight")
    fixups.preflight(root, selected)
    target = new_worktree(root, base)
    identity = branch_identity(target)
    branch = identity["branch"]
    if identity["head"] != base or not branch.startswith("wt/deps-bulk-"):
        raise RuntimeError(
            "The newly created worktree no longer matches the planned branch"
        )
    record(phase="applying", branch=branch, head=base)
    print(f"Applying in {target}", flush=True)
    apply_group(target, selected, adapters, record)
    body = output / "pr-body.md"
    body.write_text(pr_body(target, rows))
    if not any(row["status"] == "applied" for row in rows):
        raise RuntimeError("No selected upgrades passed verification")
    if branch_identity(target) != identity or any(modified(target)):
        raise RuntimeError("The verified dependency branch changed before commit")
    verified_tree = command(target, "git", "write-tree", capture=True).decode().strip()
    command(target, "git", "commit", "-m", "chore(deps): update selected dependencies")
    committed = snapshot_source(target)
    head = committed["head"]
    lineage = (
        command(target, "git", "show", "-s", "--format=%P %T", head, capture=True)
        .decode()
        .split()
    )
    if (
        committed["branch"] != branch
        or committed["status"]
        or lineage != [base, verified_tree]
    ):
        raise RuntimeError(
            "Dependency commit does not match the verified branch, parent and tree"
        )
    record(phase="committed", head=head, gate="running")
    command(target, "mise", "run", "gate:slot", "--", "mise", "run", "pr:ship-gates")
    verify_snapshot(target, committed)
    record(phase="verified", gate="passed")
    print(f"Verified branch in {target}\nPR body {body}", flush=True)
    if args.ship:
        record(phase="shipping", ship="running")
        command(
            target,
            "mise",
            "run",
            "gate:slot",
            "--",
            "mise",
            "run",
            "pr:ship",
            "--title",
            "chore(deps): update selected dependencies",
            "--body-file",
            str(body),
        )
        record(phase="ready", ship="passed")
    return 0


def package_names(value):
    names = [name.strip() for name in value.split(",")]
    if not all(names):
        raise argparse.ArgumentTypeError(
            "expected comma-separated nonempty package names"
        )
    return names


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    for flag in ("ship", "include-majors", "include-held"):
        parser.add_argument("--" + flag, action="store_true")
    for flag in ("only", "exclude"):
        parser.add_argument("--" + flag, type=package_names, default=[])
    args = parser.parse_args(argv)
    if args.ship and not args.apply:
        parser.error("--ship requires --apply")
    return execute(Path(__file__).resolve().parents[2], args)


if __name__ == "__main__":
    raise SystemExit(main())
