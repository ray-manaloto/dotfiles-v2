"""Orchestrate policy-selected upgrades inside one newly created worktree."""

# ruff: noqa: T201 -- this task prints its plan, progress and artifact locations.
import argparse
import html
import json
import os
import shlex
import subprocess
import sys
from datetime import date
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urlsplit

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
    slug = f"deps-bulk-{date.today().isoformat()}"
    command(root, "mise", "run", "worktree:new", "--base", base, slug)
    listing = command(
        root, "git", "worktree", "list", "--porcelain", "-z", capture=True
    )
    for record in listing.split(b"\0\0"):
        fields = record.split(b"\0")
        if f"branch refs/heads/wt/{slug}".encode() in fields:
            target = Path(os.fsdecode(fields[0].removeprefix(b"worktree ")))
            if (
                target.resolve() != root.resolve()
                and command(target, "git", "rev-parse", "HEAD", capture=True)
                .decode()
                .strip()
                == base
                and not command(target, "git", "status", "--porcelain", capture=True)
            ):
                return target
    raise RuntimeError(
        "worktree:new did not produce the expected clean branch at the planned commit"
    )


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
    # Only the native per-tool resolver creates new files. Leave unexpected
    # files for inspection and stop before staging or removing them.
    locks = Path("unix/home/.config/mise/locks")
    if any(not Path(p).is_relative_to(locks) or (root / p).is_symlink() for p in new):
        raise RuntimeError(
            "unexpected untracked files in the bulk worktree; inspect before continuing"
        )
    return tracked, new


def checkpoint(root):
    tracked, new = modified(root)
    if not (tracked or new):
        raise ValueError("update produced no change to the dependency files")
    command(
        root,
        "git",
        "add",
        "--pathspec-from-file=-",
        "--pathspec-file-nul",
        data=b"".join(os.fsencode(":(literal)" + p) + b"\0" for p in tracked + new),
    )


def rollback(root):
    # The index holds the gate-passing changes from preceding rows. Restore
    # only the current attempt, including native lock sidecars it introduced.
    tracked, new = modified(root)
    if tracked:
        command(
            root,
            "git",
            "restore",
            "--worktree",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            data=b"".join(os.fsencode(":(literal)" + p) + b"\0" for p in tracked),
        )
    for path in new:
        (root / path).unlink()


def safe_link(url):
    if not isinstance(url, str):
        return ""
    parsed = urlsplit(url)
    return (
        url
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not any(c in url for c in "<>\r\n ")
        )
        else ""
    )


def pr_body(root, rows):
    entries = json.loads(
        (root / "unix/home/.config/mise/assets/release-review-tools.json").read_text()
    )
    tools = {entry["id"] for entry in entries["tools"]}
    lines = ["## Dependency updates", ""]
    for row in rows:
        if row["status"] != "applied":
            continue
        url = safe_link(row.get("url", ""))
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
                            url = safe_link(release["url"]) or url
            except subprocess.CalledProcessError, KeyError, ValueError:
                print(
                    f"Release delta unavailable for {row['name']}; using discovery link.",
                    file=sys.stderr,
                )
        for item in row.get("members") or [row]:
            label = " ".join(
                html.escape(str(item[k])).replace("\n", " ") for k in ("name", "old")
            )
            link = safe_link(item.get("url")) or url
            lines.append(
                f"- {label} → {html.escape(item['new'])} "
                + (f"(<{link}>)" if link else "(release link unavailable)")
            )
        if row.get("reason"):
            lines.append(f"  {html.escape(row['reason'])}")
    lines.extend(["", "## Dropped updates", ""])
    dropped = [row for row in rows if row["status"] == "dropped"]
    lines.extend(
        f"- {html.escape(r['name'])} {html.escape(r['old'])} → {html.escape(r['new'])}: {html.escape(r['reason'])}"
        for r in dropped
    )
    if not dropped:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def apply_group(target, group, adapters, save):
    """Verify a batch together. Bisect a failed batch against its last good index."""
    before = command(target, "git", "write-tree", capture=True).decode().strip()
    pending = []
    for row in group:
        try:
            adapters[row["source"]].apply(target, row)
            notes = fixups.apply(target, row)
            checkpoint(target)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            rollback(target)
            if isinstance(exc, subprocess.CalledProcessError):
                reason = f"{Path(exc.cmd[0]).name} exited {exc.returncode}"
            elif isinstance(exc, OSError):
                reason = f"{type(exc).__name__} (errno {exc.errno})"
            else:
                reason = (
                    str(exc)
                    .replace(str(target), "<worktree>")
                    .replace(str(Path.home()), "<home>")
                )
            row.update(status="dropped", reason=reason)
            save()
        else:
            pending.append((row, notes or []))
    if not pending:
        return
    try:
        if any(row["source"] == "mise-tool" for row, _ in pending):
            mise_tools.relock(target, [row for row, _ in pending])
            if any(modified(target)):
                checkpoint(target)
        gates(target)
    except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as exc:
        gate_error = isinstance(exc, subprocess.CalledProcessError)
        if gate_error and (exc.returncode in (70, 75) or exc.returncode < 0):
            raise
        rollback(target)
        changed = git_paths(
            target, "diff", "--cached", "--name-only", "--no-renames", before
        )
        if changed:
            command(
                target,
                "git",
                "restore",
                "--source",
                before,
                "--staged",
                "--worktree",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
                data=b"".join(os.fsencode(":(literal)" + p) + b"\0" for p in changed),
            )
        if len(pending) == 1:
            gates(
                target
            )  # A broken baseline or infrastructure outage must fail the run.
            row = pending[0][0]
            row.update(
                status="dropped",
                reason=(
                    f"{shlex.join(exc.cmd[4:] or exc.cmd)} exited {exc.returncode}"
                    if gate_error
                    else f"relock failed: {str(exc).replace(str(target), '<worktree>').replace(str(Path.home()), '<home>')}"
                ),
            )
            save()
        else:
            middle = len(pending) // 2
            for half in (pending[:middle], pending[middle:]):
                apply_group(target, [row for row, _ in half], adapters, save)
    else:
        if any(modified(target)):
            raise RuntimeError(
                "verification changed dependency files; inspect the worktree"
            )
        for row, notes in pending:
            row.update(status="applied", reason=" ".join(notes))
        save()


def execute(root, args):
    started = policy.timestamp()
    base = command(root, "git", "rev-parse", "HEAD", capture=True).decode().strip()
    if args.apply and command(root, "git", "status", "--porcelain", capture=True):
        raise RuntimeError(
            "--apply needs a clean source worktree so its plan matches the new branch"
        )
    parent = root / ".planning" / "deps-bulk"
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(mkdtemp(prefix=started + "-", dir=parent))
    summary = output / "summary.json"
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
        policy.write_summary(summary, [], started, run_error=str(exc))
        print(f"Dependency policy could not be read. See {summary}", file=sys.stderr)
        return 2
    policy.print_plan(rows)
    sys.stdout.flush()
    inventory = policy.write_summary(summary, rows, started)
    print(f"Summary {summary}", flush=True)
    selected = [row for row in rows if row["status"] == "selected"]
    if not inventory["complete"]:
        print(
            f"Incomplete discovery: {len(inventory['errors'])} errors. See {summary}",
            file=sys.stderr,
        )
    if not args.apply or not selected:
        return 0 if inventory["complete"] else 2
    try:
        return apply_selected(
            root, args, base, selected, rows, adapters, output, summary, started
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        policy.write_summary(summary, rows, started, run_error=str(exc))
        print(f"deps:bulk stopped: {exc}", file=sys.stderr)
        return 1


def apply_selected(
    root, args, base, selected, rows, adapters, output, summary, started
):
    selected.sort(key=lambda r: (r["source"], r["name"]) != ("renovate-regex", "mise"))
    fixups.preflight(root, selected)
    target = new_worktree(root, base)
    print(f"Applying in {target}", flush=True)
    apply_group(
        target, selected, adapters, lambda: policy.write_summary(summary, rows, started)
    )
    body = output / "pr-body.md"
    body.write_text(pr_body(target, rows))
    if not any(row["status"] == "applied" for row in rows):
        raise RuntimeError("No selected upgrades passed verification")
    command(target, "git", "commit", "-m", "chore(deps): update selected dependencies")
    command(target, "mise", "run", "gate:slot", "--", "mise", "run", "pr:ship-gates")
    print(f"Verified branch in {target}\nPR body {body}", flush=True)
    if args.ship:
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
