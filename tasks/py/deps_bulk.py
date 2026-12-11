"""Orchestrate policy-selected upgrades inside one newly created worktree."""

# ruff: noqa: T201 -- this task prints its plan, progress and artifact locations.
import argparse
import hashlib
import html
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tomllib
from contextlib import ExitStack, contextmanager
from datetime import date
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile, mkdtemp
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deps_bulk_cancel as cancellation
import deps_bulk_fixups as fixups
import deps_bulk_mise as mise_tools
import deps_bulk_pins as pins
import deps_bulk_policy as policy
import deps_bulk_sources as other_sources
import local_gate_receipt

_GATE_DIAGNOSTIC_LIMIT = 64 * 1024


class FilesystemProcessError(subprocess.CalledProcessError):
    """A child process reported a filesystem failure in its diagnostic output."""


def _diagnostic_tail(stream, limit=_GATE_DIAGNOSTIC_LIMIT):
    stream.flush()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(max(0, size - limit))
    return stream.read(limit)


def _has_filesystem_diagnostic(stream):
    """Scan a spilled diagnostic stream without retaining its full contents."""
    stream.flush()
    stream.seek(0)
    overlap = b""
    while chunk := stream.read(_GATE_DIAGNOSTIC_LIMIT):
        sample = overlap + chunk
        if other_sources._resolver_filesystem_failure(os.fsdecode(sample)):
            return True
        overlap = sample[-1024:]
    return False


def command(
    root,
    *args,
    capture=False,
    data=None,
    environment=None,
    classify_stderr=False,
    classify_stdout=False,
):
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
    if environment:
        for key, value in environment.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    # Keep requested machine output private. Gate diagnostics spill to temporary
    # files so large pytest output does not accumulate in memory.
    with ExitStack() as stack:
        stdout_file = stack.enter_context(TemporaryFile()) if classify_stdout else None
        stderr_file = stack.enter_context(TemporaryFile()) if classify_stderr else None
        try:
            result = cancellation.run(
                args,
                cwd=root,
                env=env,
                input=data,
                stdin=subprocess.DEVNULL if data is None else None,
                stdout=(
                    stdout_file
                    if stdout_file is not None
                    else subprocess.PIPE
                    if capture or data is not None
                    else subprocess.DEVNULL
                ),
                stderr=(stderr_file if stderr_file is not None else subprocess.DEVNULL),
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            filesystem_failure = any(
                stream is not None and _has_filesystem_diagnostic(stream)
                for stream in (stdout_file, stderr_file)
            )
            if stdout_file is not None:
                exc.stdout = _diagnostic_tail(stdout_file)
            if stderr_file is not None:
                exc.stderr = _diagnostic_tail(stderr_file)
            if filesystem_failure:
                raise FilesystemProcessError(
                    exc.returncode, exc.cmd, exc.stdout, exc.stderr
                ) from exc
            raise
    return result.stdout


def git_paths(root, *args):
    return [
        os.fsdecode(p)
        for p in command(root, "git", *args, "-z", capture=True).split(b"\0")
        if p
    ]


def _registered_worktree(root, branch_ref):
    listing = command(
        root, "git", "worktree", "list", "--porcelain", "-z", capture=True
    )
    for entry in listing.split(b"\0\0"):
        fields = entry.split(b"\0")
        if f"branch {branch_ref}".encode() in fields:
            return Path(os.fsdecode(fields[0].removeprefix(b"worktree ")))
    return None


def new_worktree(root, base, record=None):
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
        if record is not None:
            record(branch=f"wt/{slug}")
        try:
            command(
                root,
                "mise",
                "run",
                "worktree:new",
                "--base",
                base,
                slug,
                environment={
                    "DOTFILES_BULK_UV_SCOPE": "1",
                    "DOTFILES_SKIP_HOST_TRUST": "1",
                    "UV_EXCLUDE_NEWER": _uv_scoped_environment(root)[
                        "UV_EXCLUDE_NEWER"
                    ],
                },
            )
        except (OSError, KeyboardInterrupt, subprocess.CalledProcessError) as exc:
            # A ref appearing after our preflight check does not prove that
            # this was a collision: worktree:new may have created it and then
            # failed while setting up the checkout. Preserve that failure and
            # its partial state for inspection instead of trying another name.
            if record is not None:
                try:
                    target = _registered_worktree(root, branch_ref)
                    if target is not None:
                        identity = branch_identity(target)
                        if identity["branch"] == f"wt/{slug}":
                            record(phase="created", head=identity["head"])
                except (OSError, subprocess.SubprocessError) as inspection_error:
                    exc.add_note(
                        f"Could not inspect partial worktree: {inspection_error}"
                    )
            raise
        target = _registered_worktree(root, branch_ref)
        if target is not None:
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
            f"worktree:new did not register wt/{slug} in this repository"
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


@contextmanager
def _normalized_discovery_environment(root):
    """Prevent ambient Git index overrides and trust this private checkout."""
    keys = (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OPTIONAL_LOCKS",
        "MISE_TRUSTED_CONFIG_PATHS",
    )
    previous = {key: os.environ.get(key) for key in keys}
    for key in keys[:4]:
        os.environ.pop(key, None)
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    trusted = [str(Path(root).resolve())]
    trusted.extend(
        path
        for path in (previous["MISE_TRUSTED_CONFIG_PATHS"] or "").split(os.pathsep)
        if path and path not in trusted
    )
    os.environ["MISE_TRUSTED_CONFIG_PATHS"] = os.pathsep.join(trusted)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _prepare_discovery_python(checkout, scratch):
    """Install this commit's locked Python environment in its private clone."""
    if not (Path(checkout) / "pyproject.toml").is_file():
        return
    scratch = Path(scratch)
    home = scratch / "runtime-home"
    environment = _uv_scoped_environment(checkout)
    environment.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "UV_CACHE_DIR": str(scratch / "uv-cache"),
            "UV_CONFIG_FILE": "/dev/null",
            "UV_NO_CONFIG": "1",
            "UV_NO_PROGRESS": "1",
            "UV_NO_MANAGED_PYTHON": "1",
            "UV_PYTHON": str(Path(sys.executable).resolve()),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_PROJECT": str(Path(checkout).resolve()),
            "UV_PROJECT_ENVIRONMENT": str(Path(checkout) / ".venv"),
            "MISE_DATA_DIR": str(scratch / "mise-data"),
            "MISE_CACHE_DIR": str(scratch / "mise-cache"),
            "MISE_AUTO_INSTALL": "0",
            "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        }
    )
    command(checkout, "uv", "sync", "--locked", environment=environment)
    python = Path(checkout) / ".venv" / "bin" / "python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise RuntimeError("locked private discovery Python environment is unavailable")


def _uv_scoped_environment(root):
    """Clear uv's project and interpreter redirects, then pin this worktree."""
    root = Path(root).resolve()
    exclude_newer = None
    project_file = root / "pyproject.toml"
    try:
        project = tomllib.loads(project_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        project = {}
    tool_config = project.get("tool", {})
    uv_config = tool_config.get("uv", {}) if isinstance(tool_config, dict) else {}
    if isinstance(uv_config, dict) and "exclude-newer" in uv_config:
        value = uv_config["exclude-newer"]
        if isinstance(value, str):
            exclude_newer = value
        elif value is False:
            exclude_newer = "false"
        else:
            raise ValueError("project tool.uv.exclude-newer must be a string or false")
    return {
        "UV_WORKING_DIR": None,
        "UV_ENV_FILE": None,
        "UV_PYTHON": None,
        "UV_PROJECT_ENVIRONMENT": str(root / ".venv"),
        "UV_PROJECT": str(root),
        "UV_CONFIG_FILE": "/dev/null",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_EXCLUDE_NEWER": exclude_newer,
    }


def _gate_environment(root):
    """Validate exact-head gate inputs and pin uv to this worktree's environment."""
    root = Path(root).resolve()
    try:
        local_gate_receipt.gate_input_environment(root)
    except (
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
        SystemExit,
    ) as exc:
        raise other_sources.ResolverInfrastructureError(str(exc)) from exc
    environment = _uv_scoped_environment(root)
    for key in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    ):
        environment[key] = None
    for key in os.environ:
        if (
            key == "CI"
            or "_CI_" in key
            or key.endswith("_CI")
            or key
            in {
                "APPVEYOR",
                "BUILD_ID",
                "BUILD_NUMBER",
                "BUILDKITE",
                "CIRCLECI",
                "DRONE",
                "GITLAB_CI",
                "JENKINS_URL",
                "TEAMCITY_VERSION",
                "TF_BUILD",
                "TRAVIS",
            }
            or key.startswith(("CI_", "GITHUB_", "HK_"))
        ):
            environment[key] = None
    return environment


def _artifact_parent(root):
    """Create an artifact directory only through ordinary in-repository parents."""
    root = Path(root).resolve(strict=True)
    current = root
    for name in (".planning", "deps-bulk"):
        current = current / name
        current.mkdir(exist_ok=True)
        if current.is_symlink() or not current.is_dir():
            raise RuntimeError(
                f"refusing linked or non-directory artifact path: {current.name}"
            )
        resolved = current.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise RuntimeError(f"artifact path escapes worktree: {current.name}")
    return current


def _run_shipping_gate(root, *task_args):
    """Run a final shipping task with the same isolated uv environment as trial gates."""
    fixups.host_mise_floor_preflight(Path(root).resolve())
    command(
        root,
        "mise",
        "run",
        "gate:slot",
        "--",
        "mise",
        "run",
        *task_args,
        environment=_gate_environment(root),
    )


LIVE_GUESTS = "ctr-pc,ctr-mac,vm"


def _live_check(root, target, branch, head, record):
    """Check the batch on the live guests before it can ship (`--live`, run from the Mac).

    Pushes the batch branch, syncs it to the pc and mac containers and the VM with the lockstep runner
    (each leaf ends with its own `env:doctor`, which compares the guest against origin/<branch>), then
    always puts those guests back on main. Hosts are not touched: they deploy from main, and the
    lockstep run after the merge still checks them. Project guests are left alone too, since they can
    carry live agents. Any failing guest, or a guest that cannot go back to main, stops the batch
    before `pr:ship` opens or promotes its PR.
    """
    lockstep = [
        sys.executable,
        "-I",
        "-B",
        str(Path(root) / "tasks/py/lockstep_sync.py"),
        "run",
        "--targets",
        LIVE_GUESTS,
        "--trigger",
        "deps-bulk-live",
    ]
    full_doctor = {"DOTFILES_DOCTOR_SCOPE": None}
    record(phase="live", live="running", live_targets=LIVE_GUESTS)
    command(target, "git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}")
    command(
        target,
        "git",
        "fetch",
        "origin",
        f"refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    failure = None
    try:
        # From the worktree, whose HEAD is the batch: a guest that has to be rebuilt builds this tree.
        command(
            target,
            *lockstep,
            "--root",
            str(target),
            "--ref",
            branch,
            "--sha",
            head,
            environment=full_doctor,
        )
    except Exception as exc:  # the guests still go back to main below
        failure = exc
    try:
        # From the main checkout; main does not contain the batch tip, so the VM may move back once.
        command(
            root,
            *lockstep,
            "--root",
            str(root),
            "--ref",
            "main",
            environment={**full_doctor, "DOTFILES_LOCKSTEP_REWIND": "1"},
        )
    except Exception as exc:
        record(live="failed" if failure else "passed", live_restore="failed")
        raise RuntimeError(
            "Live check could not put the guests back on main; run `mise run sync:all --status`"
        ) from exc
    if failure is not None:
        record(live="failed", live_restore="passed")
        raise RuntimeError(
            "Live check failed on a guest; see `mise run sync:all --status` for the receipt"
        ) from failure
    record(live="passed", live_restore="passed")


def _discovery_remote(remote):
    """Share only the GitHub repository identity with the private checkout."""
    if remote.startswith("git@github.com:"):
        path = remote.removeprefix("git@github.com:")
    else:
        url = urlsplit(remote)
        if url.scheme not in {"https", "ssh", "git"} or url.hostname != "github.com":
            raise ValueError("Discovery requires a GitHub origin")
        path = url.path.removeprefix("/")
    slug = path.removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", slug) or slug.split("/")[
        -1
    ] in {".", ".."}:
        raise ValueError("Invalid GitHub repository identity for discovery")
    return f"https://github.com/{slug}.git"


@contextmanager
def _immutable_source_checkout(root, base, output):
    """Expose a clean private clone of base for apply-time discovery."""
    with TemporaryDirectory(prefix="source-", dir=output) as directory:
        checkout = Path(directory) / "checkout"
        try:
            remote = (
                command(
                    root, "git", "config", "--get", "remote.origin.url", capture=True
                )
                .decode()
                .strip()
            )
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            remote = ""
        command(
            root,
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "clone",
            "--quiet",
            "--shared",
            "--no-checkout",
            str(root),
            str(checkout),
            capture=True,
        )
        if remote:
            command(
                checkout,
                "git",
                "remote",
                "set-url",
                "origin",
                _discovery_remote(remote),
                capture=True,
            )
        command(
            checkout,
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "checkout",
            "--detach",
            base,
            capture=True,
        )
        if (
            command(
                checkout,
                "git",
                "rev-parse",
                "--verify",
                "HEAD",
                capture=True,
            )
            .decode()
            .strip()
            != base
        ):
            raise RuntimeError(
                "private discovery checkout does not match source commit"
            )
        if command(checkout, "git", "status", "--porcelain", capture=True):
            raise RuntimeError("private discovery checkout is not clean")
        fixups.host_mise_floor_preflight(checkout)
        _prepare_discovery_python(checkout, directory)
        with _normalized_discovery_environment(checkout):
            source_snapshot = snapshot_source(checkout)
            yield checkout
            verify_snapshot(checkout, source_snapshot)


def gates(root):
    root = Path(root).resolve()
    fixups.host_mise_floor_preflight(root)
    gate_environment = _gate_environment(root)
    if (root / "uv.lock").is_file():
        # The earlier hk and doctor gates inspect the venv. Sync the current
        # trial (or the restored baseline) before asking either gate to run.
        fixups.host_mise_floor_preflight(root)
        venv = root / ".venv"
        if venv.is_symlink():
            raise other_sources.ResolverInfrastructureError(
                "Refusing to sync a worktree with a symlinked Python environment"
            )
        try:
            command(
                root,
                "mise",
                "run",
                "gate:slot",
                "--",
                "mise",
                "deps",
                "uv",
                classify_stderr=True,
                classify_stdout=True,
                environment=gate_environment,
            )
        except subprocess.CalledProcessError as exc:
            diagnostics = _process_diagnostics(exc)
            if _process_filesystem_failure(exc):
                raise other_sources.ResolverFilesystemError(
                    "Cannot synchronize the verification environment because of a local filesystem failure"
                ) from exc
            if _infrastructure_error(
                exc
            ) or other_sources._resolver_infrastructure_failure(
                exc.returncode, diagnostics
            ):
                raise other_sources.ResolverInfrastructureError(
                    f"Cannot synchronize the verification environment (exit {exc.returncode})"
                ) from exc
            raise
    for args in (
        ("hk", "check", "--all"),
        ("mise", "doctor", "project"),
    ):
        fixups.host_mise_floor_preflight(Path(root).resolve())
        command(
            root,
            "mise",
            "run",
            "gate:slot",
            "--",
            *args,
            classify_stderr=True,
            classify_stdout=True,
            environment=gate_environment,
        )


def modified(root):
    tracked = git_paths(root, "diff", "--no-renames", "--name-only")
    new = git_paths(root, "ls-files", "--others", "--exclude-standard")
    return tracked, new


def _changed_since(root, tree):
    staged = git_paths(root, "diff", "--cached", "--name-only", "--no-renames", tree)
    tracked, new = modified(root)
    return sorted(set(staged) | set(tracked) | set(new))


def _path_state(path):
    """Describe one worktree entry closely enough for compare-before-restore."""
    try:
        entry = path.lstat()
    except FileNotFoundError:
        return None
    identity = (entry.st_mode, entry.st_dev, entry.st_ino)
    if stat.S_ISREG(entry.st_mode):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return ("file", *identity, digest)
    if stat.S_ISLNK(entry.st_mode):
        return ("symlink", *identity, os.readlink(path))
    if stat.S_ISDIR(entry.st_mode):
        return ("directory", *identity)
    return ("other", *identity)


def _index_path_state(root, relative):
    return command(
        root,
        "git",
        "ls-files",
        "--stage",
        "-z",
        "--",
        ":(literal)" + relative,
        capture=True,
    )


def _tree_has_path(root, tree, relative):
    return bool(
        command(
            root,
            "git",
            "ls-tree",
            "-z",
            tree,
            "--",
            ":(literal)" + relative,
            capture=True,
        )
    )


def _tree_paths_under(root, tree, relative):
    raw = command(
        root,
        "git",
        "ls-tree",
        "-r",
        "--name-only",
        "-z",
        tree,
        "--",
        ":(literal)" + relative,
        capture=True,
    )
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def _remove_empty_parents(path, root):
    parent = path.parent
    root = Path(root)
    while parent != root:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def _sidecar_paths_named_by_kept_locks(root, changed, restored, candidates):
    """Return trial sidecar files that a lock rollback leaves in place still names.

    A lock that rollback cannot restore (it changed since its receipt) is kept
    for inspection, so the graphs it names must stay with it.
    """
    config_relative = mise_tools.CONFIG_RELATIVE
    kept_locks = {
        Path(path).name
        for path in changed
        if path not in restored
        and Path(path).parent == config_relative
        and mise_tools._LOCK_FILE.fullmatch(Path(path).name)
    }
    sidecar_paths = {
        path
        for path in candidates
        if Path(path).is_relative_to(config_relative / "locks")
    }
    if not kept_locks or not sidecar_paths:
        return set()
    import deps_bulk_sidecars

    try:
        refs = deps_bulk_sidecars._lock_refs(Path(root) / config_relative)
    except (OSError, ValueError):
        # An unreadable kept lock may name any trial graph, so keep them all.
        return sidecar_paths
    directories = [
        config_relative / ref["path"] for ref in refs if ref.get("lock") in kept_locks
    ]
    return {
        path
        for path in sidecar_paths
        if any(Path(path).is_relative_to(directory) for directory in directories)
    }


class TrialMutationLedger:
    """Record only worktree and sidecar states reached by successful trial writes."""

    def __init__(self):
        self.files = {}
        self.index = {}
        self.sidecars = []
        self.retired_sidecars = []

    def record(self, root, paths):
        paths = set(paths)
        if not paths:
            return
        for relative in paths:
            self.files[relative] = _path_state(Path(root) / relative)
            self.index[relative] = _index_path_state(root, relative)

    def record_rows(self, root, rows):
        paths = set().union(*(_row_owned_paths(root, row) for row in rows))
        self.record(root, paths)

    def record_sidecars(self, directories):
        known = {tuple(item[:3]) for item in self.sidecars}
        for directory in directories:
            item = tuple(directory)
            if item[:3] not in known:
                self.sidecars.append(item)
                known.add(item[:3])

    def record_retired_paths(self, root, tree):
        for item in self.retired_sidecars:
            directory = item[0]
            repository_path = (mise_tools.CONFIG_RELATIVE / directory).as_posix()
            self.record(root, _tree_paths_under(root, tree, repository_path))


def _run_trial_writer(root, rows, writer):
    # Mise owns isolated scratch execution and registers only bytes it
    # successfully publishes. A failed resolver/fixup must never turn a live
    # concurrent edit into a trial receipt.
    ledger = (
        None
        if any(row.get("source") == "mise-tool" for row in rows)
        else _mutation_ledger(rows)
    )
    try:
        result = writer()
    except (
        cancellation.CancellationRequested,
        KeyboardInterrupt,
        InterruptedError,
    ):
        raise
    except BaseException:
        if ledger is not None:
            ledger.record_rows(root, rows)
        raise
    if ledger is not None:
        ledger.record_rows(root, rows)
    return result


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
    explicit_paths = row.get("owned_paths", [])
    if isinstance(explicit_paths, list):
        owned.update(path for path in explicit_paths if isinstance(path, str))

    source = str(row.get("source") or "")
    name = str(row.get("name") or "")
    if source in {"uv-package", "uv-lock"}:
        owned.update({"pyproject.toml", "uv.lock"})
    if name == "llvm":
        owned.add("docker/ubuntu/Dockerfile")
    if source == "mise-tool":
        config_dir = Path(root) / "unix/home/.config/mise"
        location = Path(str(row.get("location") or ""))
        if not location.is_relative_to(mise_tools.CONFIG_RELATIVE / "conf.d"):
            environment = str(row.get("environment") or "")
            env_config = (
                config_dir / f"config.{environment}.toml" if environment else None
            )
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
            except (OSError, tomllib.TOMLDecodeError, ValueError, TypeError):
                continue
            tools = document.get("tools", {})
            if isinstance(tools, dict) and name in tools:
                owned.add(str(lock_path.relative_to(root)))
        import deps_bulk_sidecars

        try:
            refs = deps_bulk_sidecars._lock_refs(config_dir)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            tomllib.TOMLDecodeError,
        ):
            refs = []
        for ref in refs:
            if ref.get("tool") == name and isinstance(ref.get("path"), str):
                directory = config_dir / ref["path"]
                if directory.is_dir() and not directory.is_symlink():
                    owned.update(
                        str(path.relative_to(root))
                        for path in directory.rglob("*")
                        if path.is_file() and not path.is_symlink()
                    )

    registry_path = Path(root) / fixups.REGISTRY_PATH
    if registry_path.exists():
        try:
            entries = fixups.load_registry(Path(root))
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            tomllib.TOMLDecodeError,
        ):
            entries = {}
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


def _mutation_ledger(rows):
    return next(
        (
            row.get("_bulk_mutation_ledger")
            for row in rows
            if isinstance(row.get("_bulk_mutation_ledger"), TrialMutationLedger)
        ),
        None,
    )


def _record_fixup_write(root, rows, relative_path):
    ledger = _mutation_ledger(rows)
    if ledger is not None:
        ledger.record(root, [relative_path])


def _fixup_writer(root, row):
    if row.get("source") != "mise-tool":
        return partial(fixups.apply, root, row)
    return partial(
        fixups.apply,
        root,
        row,
        on_write=partial(_record_fixup_write, root, [row]),
    )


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


def _rollback_inner(
    root,
    baseline_tree=None,
    owned_paths=None,
    preserve_paths=None,
    mutation_ledger=None,
):
    """Restore selected trial files to their last accepted index snapshot."""
    if baseline_tree is None:
        baseline_tree = (
            command(root, "git", "write-tree", capture=True).decode().strip()
        )
    retired_restore_paths = set()
    retired_conflicts = []
    if mutation_ledger is not None:
        config_dir = Path(root) / mise_tools.CONFIG_RELATIVE
        for item in mutation_ledger.retired_sidecars:
            directory, device, inode = item[:3]
            directory_path = config_dir / directory
            repository_path = (mise_tools.CONFIG_RELATIVE / directory).as_posix()
            baseline_paths = _tree_paths_under(root, baseline_tree, repository_path)
            try:
                current = directory_path.lstat()
            except FileNotFoundError:
                retired_restore_paths.update(baseline_paths)
                for path in baseline_paths:
                    mutation_ledger.files.setdefault(path, None)
            else:
                if (current.st_dev, current.st_ino) != (device, inode):
                    retired_conflicts.extend(baseline_paths or [directory])
    changed = _changed_since(root, baseline_tree)
    untracked = set(git_paths(root, "ls-files", "--others", "--exclude-standard"))
    tracked = [path for path in changed if path not in untracked]
    new = [path for path in changed if path in untracked]
    preserved = set(preserve_paths or ())
    allowed = set(owned_paths or ()) - preserved
    candidates = set(changed) & allowed
    eligible = set(candidates)
    conflicts = list(retired_conflicts)
    if mutation_ledger is not None:
        eligible &= set(mutation_ledger.files)
        for path in sorted(eligible):
            if _path_state(Path(root) / path) != mutation_ledger.files[path]:
                eligible.remove(path)
                conflicts.append(path)
    missing_receipts = sorted(candidates - eligible - set(conflicts))
    conflicts.extend(missing_receipts)
    unexpected = sorted(set(changed) - allowed - preserved)
    staged_paths = [path for path in tracked if path in candidates]
    worktree_paths = [path for path in eligible if path in changed]
    held_sidecar_paths = set()
    if mutation_ledger is not None:
        held_sidecar_paths = _sidecar_paths_named_by_kept_locks(
            root, changed, set(worktree_paths), candidates
        )
        eligible -= held_sidecar_paths
        staged_paths = [path for path in staged_paths if path not in held_sidecar_paths]
        worktree_paths = [
            path for path in worktree_paths if path not in held_sidecar_paths
        ]
    if mutation_ledger is not None:
        index_matches = []
        for path in staged_paths:
            if (
                path in mutation_ledger.index
                and _index_path_state(root, path) == mutation_ledger.index[path]
            ):
                index_matches.append(path)
            elif path in retired_restore_paths and path not in mutation_ledger.index:
                # Cancellation before checkpoint leaves these index entries at
                # the baseline tree already; only the worktree graph needs
                # restoring.
                continue
            else:
                conflicts.append(path)
        staged_paths = index_matches
    if staged_paths:
        command(
            root,
            "git",
            "restore",
            "--source",
            baseline_tree,
            "--staged",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            data=b"".join(
                os.fsencode(":(literal)" + path) + b"\0" for path in staged_paths
            ),
        )
    absent_from_baseline = [
        path for path in worktree_paths if not _tree_has_path(root, baseline_tree, path)
    ]
    for path in absent_from_baseline:
        candidate = Path(root) / path
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink()
            _remove_empty_parents(candidate, root)
        else:
            conflicts.append(path)
    tracked_paths = [
        path
        for path in worktree_paths
        if path not in absent_from_baseline
        and (mutation_ledger is None or path not in new)
    ]
    if tracked_paths:
        command(
            root,
            "git",
            "restore",
            "--source",
            baseline_tree,
            "--worktree",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            data=b"".join(
                os.fsencode(":(literal)" + path) + b"\0" for path in tracked_paths
            ),
        )
    for path in (
        path
        for path in worktree_paths
        if path in new and path not in absent_from_baseline
    ):
        candidate = Path(root) / path
        if candidate.is_file() or candidate.is_symlink():
            candidate.unlink()
            _remove_empty_parents(candidate, root)
        else:
            conflicts.append(path)
    sidecar_error = None
    if mutation_ledger is not None and mutation_ledger.sidecars:
        import deps_bulk_sidecars

        # A graph that a restored lock still names belongs to the snapshot being
        # restored (an earlier unit of this group published it), or to a lock
        # that rollback had to preserve. Keep it on the ledger so a wider
        # rollback can still discard it.
        try:
            mutation_ledger.sidecars = deps_bulk_sidecars.discard_staged_sidecars(
                Path(root) / mise_tools.CONFIG_RELATIVE,
                mutation_ledger.sidecars,
                keep_referenced=True,
            )
        except ValueError as exc:
            sidecar_error = exc
    remaining = sorted(
        (set(_changed_since(root, baseline_tree)) & eligible) - set(conflicts)
    )
    failure = None
    if remaining:
        failure = RuntimeError(
            "rollback could not restore the trial snapshot: " + ", ".join(remaining[:8])
        )
    elif unexpected:
        failure = RuntimeError(
            "rollback restored selected files but left unrelated changes for inspection: "
            + ", ".join(unexpected[:8])
        )
    elif conflicts:
        failure = RuntimeError(
            "rollback preserved paths that no longer match the trial state: "
            + ", ".join(sorted(set(conflicts))[:8])
        )
    if failure is None:
        if sidecar_error is not None:
            raise sidecar_error
        return
    if held_sidecar_paths:
        failure.add_note(
            "kept sidecar files that a preserved lock still names: "
            + ", ".join(sorted(held_sidecar_paths)[:8])
        )
    if sidecar_error is not None:
        failure.add_note(f"sidecar cleanup also failed: {sidecar_error}")
    raise failure


def rollback(
    root,
    baseline_tree=None,
    owned_paths=None,
    preserve_paths=None,
    mutation_ledger=None,
):
    """Restore owned trial paths while deferring repeated termination signals."""
    trigger = sys.exception()
    try:
        with cancellation.rollback_boundary():
            return _rollback_inner(
                root, baseline_tree, owned_paths, preserve_paths, mutation_ledger
            )
    except BaseException as rollback_error:
        # A failed rollback replaces the error that started it; keep that
        # error's text so the report says what the trial hit first.
        if trigger is not None and trigger is not rollback_error:
            rollback_error.add_note(
                f"rollback followed {type(trigger).__name__}: "
                + (str(trigger) or "(no message)")
            )
        raise


def release_reference(item, delta_url=None):
    url = policy.safe_url(delta_url) or policy.safe_url(item.get("url"))
    if not url:
        return "(release link unavailable)"
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    version = str(item.get("new") or "")
    github_index = re.fullmatch(r"/([\w.-]+/[\w.-]+)/releases", path)
    if (
        parsed.hostname == "github.com"
        and github_index
        and re.fullmatch(r"[\w.+-]+", version)
    ):
        repo = github_index[1]
        for tag in dict.fromkeys([version, "v" + version.removeprefix("v")]):
            try:
                release = pins.gh(f"repos/{repo}/releases/tags/{quote(tag, safe='')}")
            except (KeyboardInterrupt, InterruptedError):
                raise
            except (OSError, subprocess.SubprocessError, ValueError):
                continue
            if isinstance(release, dict) and release.get("tag_name") == tag:
                exact = f"https://github.com/{repo}/releases/tag/{quote(tag, safe='')}"
                if policy.safe_url(release.get("html_url")) == exact:
                    return f"(<{exact}>)"
    if parsed.hostname == "github.com":
        direct = re.fullmatch(
            r"/[\w.-]+/[\w.-]+/(releases/tag|compare|commit)/([^/]+)", path
        )
        if direct:
            kind, target = direct.groups()
            target = unquote(target)
            if kind == "compare":
                target = target.rpartition("...")[2] if "..." in target else ""
            if kind == "commit":
                matches = bool(
                    re.fullmatch(r"[0-9a-fA-F]{7,64}", version)
                    and target.lower() == version.lower()
                )
            else:
                matches = bool(
                    version and target in {version, "v" + version.removeprefix("v")}
                )
            if matches:
                return f"(<{url}>)"
            return "(version-specific notes unavailable)"
    if (
        parsed.hostname == "pypi.org"
        and re.fullmatch(r"/project/[\w.-]+", path)
        and re.fullmatch(r"\d[\w.+!-]*", version)
    ):
        return f"(<https://pypi.org{path}/{quote(version, safe='')}/>)"
    if (
        parsed.hostname in {"npmjs.com", "www.npmjs.com"}
        and re.fullmatch(r"/package/(?:@[\w.-]+/)?[\w.-]+", path)
        and re.fullmatch(r"\d[\w.+-]*", version)
    ):
        return f"(<https://www.npmjs.com{path}/v/{quote(version, safe='')}>)"
    if version and path.endswith("/" + quote(version, safe="")):
        return f"(<{url}>)"
    return f"(version-specific notes unavailable, package reference <{url}>)"


def _release_items(row):
    if row.get("members"):
        return row["members"]
    if not row.get("version_records_new"):
        return [row]

    def key(record):
        return tuple(record.get(k) for k in ("marker", "source_id", "requires_python"))

    prior = {key(r): r["version"] for r in row.get("version_records_old", [])}
    items = []
    for record in row["version_records_new"]:
        old = prior.get(key(record))
        if old != record["version"]:
            items.append(dict(row, old=old or "(new record)", new=record["version"]))
    return items or [row]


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
        delta_url = None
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
                payload = json.loads(raw)
                items = payload.get("items") if isinstance(payload, dict) else None
                for item in items if isinstance(items, list) else []:
                    releases = item.get("releases") if isinstance(item, dict) else None
                    for release in releases if isinstance(releases, list) else []:
                        if (
                            isinstance(release, dict)
                            and release.get("version") == row["new"]
                        ):
                            delta_url = policy.safe_url(release.get("url"))
            except (subprocess.CalledProcessError, KeyError, ValueError):
                print(
                    f"Release delta unavailable for {row['name']}; using discovery link.",
                    file=sys.stderr,
                )
        for item in _release_items(row):
            label = " ".join(
                html.escape(str(item.get(k) or "(not reported)")).replace("\n", " ")
                for k in ("name", "old")
            )
            lines.append(
                f"- {label} → {html.escape(str(item.get('new') or '(not reported)'))} "
                + release_reference(item, delta_url if item is row else None)
            )
        if row.get("reason"):
            lines.append(f"  {html.escape(row['reason'])}")
    lines.extend(["", "## Dropped updates", ""])
    dropped = [row for row in rows if row["status"] == "dropped"]
    for row in dropped:
        for item in _release_items(row):
            lines.append(
                f"- {html.escape(str(item.get('name') or '(unnamed)'))} "
                f"{html.escape(str(item.get('old') or '(not reported)'))} → "
                f"{html.escape(str(item.get('new') or '(not reported)'))}: "
                f"{html.escape(str(row.get('reason') or 'No reason provided'))}"
            )
    if not dropped:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def _discover_candidates(root, *, only=None, exclude=None):
    """Discover all adapters against one caller-selected source checkout."""
    candidates = []
    adapters = {}
    for module in (mise_tools, other_sources, pins):
        try:
            if module is other_sources and (only or exclude):
                discovered = module.discover(root, only=only, exclude=exclude)
            else:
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
                    error_code=_error_code(exc),
                )
            ]
        for row in discovered:
            candidates.append(row)
            adapters[row["source"]] = module
    return candidates, adapters


class WorktreeIdentityChanged(RuntimeError):
    """A worktree changed identity; do not mutate its new branch contents."""


class _UvSplitRequired(RuntimeError):
    """A multi-closure uv apply needs verified coordinator bisection."""


def _check_branch(root, expected):
    actual = branch_identity(root)
    if actual != expected:
        raise WorktreeIdentityChanged(
            "bulk worktree branch or HEAD changed during apply; refusing further mutations"
        )


def _process_diagnostics(exc):
    return "\n".join(os.fsdecode(value) for value in (exc.stdout, exc.stderr) if value)


def _process_filesystem_failure(exc):
    return bool(
        isinstance(exc, FilesystemProcessError)
        or other_sources._resolver_filesystem_failure(_process_diagnostics(exc))
    )


def _infrastructure_error(exc):
    typed = tuple(
        candidate
        for candidate in (
            getattr(mise_tools, "MiseInfrastructureError", None),
            getattr(fixups, "PrerequisiteUnavailable", None),
            getattr(other_sources, "ResolverInfrastructureError", None),
        )
        if isinstance(candidate, type) and issubclass(candidate, BaseException)
    )
    if isinstance(exc, (OSError, subprocess.TimeoutExpired, *typed)):
        return True
    if isinstance(exc, subprocess.CalledProcessError):
        if _process_filesystem_failure(exc):
            return True
        if (
            exc.returncode == 73
            and isinstance(exc.cmd, (list, tuple))
            and list(exc.cmd[1:3]) == ["run", "gate:slot"]
        ):
            return True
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


def _rollback_cancelled_trial(target, identity, baseline, rows, owned_before, exc):
    """Keep cancellation primary when restoring a cancelled candidate fails."""
    try:
        _check_branch(target, identity)
        preserve_paths = set(getattr(exc, "preserve_paths", ()))
        if preserve_paths:
            exc.add_note(
                "preserved concurrent edits for inspection: "
                + ", ".join(sorted(preserve_paths))
            )
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(
            target,
            baseline,
            owned_before | owned_after,
            preserve_paths=preserve_paths,
            mutation_ledger=_mutation_ledger(rows),
        )
    except BaseException as rollback_error:
        detail = (
            policy.safe_reason(str(rollback_error)) or type(rollback_error).__name__
        )
        exc.add_note("coordinator rollback failed: " + detail)


def _bisect_units(rows):
    """Split rows without separating uv candidates from one resolver closure."""
    units = []
    by_key = {}
    for row in rows:
        if row.get("source") in {"uv-package", "uv-lock"}:
            group = row.get("required_group")
            key = (
                ("uv-group", group)
                if isinstance(group, str) and group
                else (
                    "uv-row",
                    id(row),
                )
            )
        else:
            key = ("row", id(row))
        if key not in by_key:
            by_key[key] = []
            units.append(by_key[key])
        by_key[key].append(row)
    if len(units) < 2:
        return None
    middle = len(units) // 2
    return (
        [row for unit in units[:middle] for row in unit],
        [row for unit in units[middle:] for row in unit],
    )


def _bisect_pending(pending):
    split = _bisect_units([row for row, _ in pending])
    if split is None:
        return None
    halves = []
    for selected_rows in split:
        selected_ids = {id(row) for row in selected_rows}
        halves.append([item for item in pending if id(item[0]) in selected_ids])
    return halves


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
            other_sources.apply_group(
                target, rows, mutation_ledger=_mutation_ledger(rows)
            )
            _check_branch(target, identity)
            for row in rows:
                _check_branch(target, identity)
                notes_by_row[id(row)].extend(
                    _run_trial_writer(target, [row], _fixup_writer(target, row)) or []
                )
                _check_branch(target, identity)
        else:
            for row in rows:
                _check_branch(target, identity)
                _run_trial_writer(
                    target,
                    [row],
                    partial(adapters[row["source"]].apply, target, row),
                )
                _check_branch(target, identity)
                notes_by_row[id(row)].extend(
                    _run_trial_writer(target, [row], _fixup_writer(target, row)) or []
                )
                _check_branch(target, identity)

        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        ledger = _mutation_ledger(rows)
        checkpoint(
            target,
            baseline_tree=baseline,
            owned_paths=owned_before | owned_after,
            expected_identity=identity,
        )
        if ledger is not None:
            ledger.record_rows(target, rows)
            ledger.record_retired_paths(target, baseline)
    except mise_tools.MiseManagedFilesDrift:
        raise
    except (
        cancellation.CancellationRequested,
        KeyboardInterrupt,
        InterruptedError,
    ) as exc:
        _rollback_cancelled_trial(target, identity, baseline, rows, owned_before, exc)
        raise
    except SystemExit:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(
            target,
            baseline,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger(rows),
        )
        raise
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(
            target,
            baseline,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger(rows),
        )
        if _infrastructure_error(exc):
            raise
        if len(rows) > 1 and all(
            row.get("source") in {"uv-package", "uv-lock"} for row in rows
        ):
            split = _bisect_units(rows)
            if split is None:
                reason = _failure_reason(target, exc)
                for row in rows:
                    row.update(status="dropped", reason=reason)
                save()
                return []
            raise _UvSplitRequired(_failure_reason(target, exc)) from exc
        reason = _failure_reason(target, exc)
        for row in rows:
            row.update(status="dropped", reason=reason)
        save()
        return []
    except BaseException:
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in rows))
        rollback(
            target,
            baseline,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger(rows),
        )
        raise
    return [(row, notes_by_row[id(row)]) for row in rows]


def _check_gate_tree(target, identity, expected):
    _check_branch(target, identity)
    tree = command(target, "git", "write-tree", capture=True).decode().strip()
    if tree != expected:
        raise RuntimeError("verification changed the staged dependency tree")
    if any(modified(target)):
        raise RuntimeError("verification left unstaged or untracked dependency files")


def _verify_gates(target, identity, expected):
    _check_gate_tree(target, identity, expected)
    gates(target)
    _check_gate_tree(target, identity, expected)


def _apply_group_inner(target, group, adapters, save, progress=None):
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
    except mise_tools.MiseManagedFilesDrift:
        raise
    except BaseException as exc:
        if isinstance(
            exc,
            (cancellation.CancellationRequested, KeyboardInterrupt, InterruptedError),
        ):
            _rollback_cancelled_trial(
                target, identity, before, group, owned_before, exc
            )
            raise
        _check_branch(target, identity)
        owned_after = set().union(*(_row_owned_paths(target, row) for row in group))
        rollback(
            target,
            before,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger(group),
        )
        raise
    if not pending:
        return
    try:
        _check_branch(target, identity)
        if any(row["source"] == "mise-tool" for row, _ in pending):
            mise_tools.relock(target, [row for row, _ in pending])
            _check_branch(target, identity)
            ledger = _mutation_ledger([row for row, _ in pending])
            if ledger is not None:
                ledger.record_retired_paths(target, before)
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
                if ledger is not None:
                    # Staging changed the index entries that relock recorded,
                    # so take receipts for the checkpointed state, as units do.
                    ledger.record_rows(target, [row for row, _ in pending])
                    ledger.record_retired_paths(target, before)
        _check_branch(target, identity)
        tested_tree = (
            command(target, "git", "write-tree", capture=True).decode().strip()
        )
        if progress is not None:
            progress(phase="verifying", index_tree=tested_tree)
        _verify_gates(target, identity, tested_tree)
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
    except mise_tools.MiseManagedFilesDrift:
        raise
    except (
        cancellation.CancellationRequested,
        KeyboardInterrupt,
        InterruptedError,
    ) as exc:
        _rollback_cancelled_trial(
            target,
            identity,
            before,
            [row for row, _ in pending],
            owned_before,
            exc,
        )
        raise
    except SystemExit:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(
            target,
            before,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger([row for row, _ in pending]),
        )
        raise
    except (subprocess.SubprocessError, RuntimeError, ValueError, OSError) as exc:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(
            target,
            before,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger([row for row, _ in pending]),
        )
        if progress is not None:
            progress(
                phase="applying",
                index_tree=command(target, "git", "write-tree", capture=True)
                .decode()
                .strip(),
            )
        if _infrastructure_error(exc):
            raise
        if len(pending) == 1:
            _verify_gates(target, identity, before)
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
            halves = _bisect_pending(pending)
            if halves is None:
                _verify_gates(target, identity, before)
                reason = _failure_reason(target, exc)
                for row, _ in pending:
                    row.update(status="dropped", reason=reason)
                save()
            else:
                for half in halves:
                    apply_group(
                        target,
                        [row for row, _ in half],
                        adapters,
                        save,
                        progress=progress,
                    )
    except BaseException:
        _check_branch(target, identity)
        owned_after = set().union(
            *(_row_owned_paths(target, row) for row, _ in pending)
        )
        rollback(
            target,
            before,
            owned_before | owned_after,
            mutation_ledger=_mutation_ledger([row for row, _ in pending]),
        )
        raise
    else:
        _check_gate_tree(target, identity, tested_tree)
        if progress is not None:
            progress(phase="applying", index_tree=tested_tree)
        for row, notes in pending:
            row.update(status="applied", reason=" ".join(notes))
        save()


def _restore_cancelled_trial(
    target, identity, baseline, group, owned_before, row_snapshots, save, progress, exc
):
    try:
        _check_branch(target, identity)
        preserve_paths = set(getattr(exc, "preserve_paths", ()))
        if preserve_paths:
            exc.add_note(
                "preserved concurrent edits for inspection: "
                + ", ".join(sorted(preserve_paths))
            )
        owned_after = set().union(*(_row_owned_paths(target, row) for row in group))
        with cancellation.rollback_boundary():
            rollback(
                target,
                baseline,
                owned_before | owned_after,
                preserve_paths=preserve_paths,
                mutation_ledger=_mutation_ledger(group),
            )
            for row, snapshot in zip(group, row_snapshots, strict=True):
                row.clear()
                row.update(snapshot)
            restored_tree = (
                command(target, "git", "write-tree", capture=True).decode().strip()
            )
            if progress is not None:
                progress(phase="applying", index_tree=restored_tree)
            else:
                save()
    except BaseException as rollback_error:
        detail = (
            policy.safe_reason(str(rollback_error)) or type(rollback_error).__name__
        )
        exc.add_note(
            "coordinator rollback or restored-tree recording failed: " + detail
        )


def apply_group(target, group, adapters, save, progress=None):
    """Run a row group with private, per-trial mutation receipts."""
    ledger = TrialMutationLedger()
    previous = [
        (row, "_bulk_mutation_ledger" in row, row.get("_bulk_mutation_ledger"))
        for row in group
    ]
    for row in group:
        row["_bulk_mutation_ledger"] = ledger
    try:
        return _apply_group_transaction(target, group, adapters, save, progress)
    finally:
        for row, existed, value in previous:
            if existed:
                row["_bulk_mutation_ledger"] = value
            else:
                row.pop("_bulk_mutation_ledger", None)


def _apply_group_transaction(target, group, adapters, save, progress=None):
    """Run a complete row trial behind the coordinator cancellation boundary."""
    with cancellation.cancellation_boundary():
        baseline = command(target, "git", "write-tree", capture=True).decode().strip()
        identity = branch_identity(target)
        owned_before = set().union(*(_row_owned_paths(target, row) for row in group))
        row_snapshots = [row.copy() for row in group]
        try:
            try:
                return _apply_group_inner(
                    target, group, adapters, save, progress=progress
                )
            except _UvSplitRequired as split_required:
                _check_branch(target, identity)
                owned_after = set().union(
                    *(_row_owned_paths(target, row) for row in group)
                )
                rollback(
                    target,
                    baseline,
                    owned_before | owned_after,
                    mutation_ledger=_mutation_ledger(group),
                )
                for row, snapshot in zip(group, row_snapshots, strict=True):
                    row.clear()
                    row.update(snapshot)
                save()
                _verify_gates(target, identity, baseline)
                halves = _bisect_units(group)
                if halves is None:
                    raise RuntimeError(
                        "uv resolver requested an unavailable split"
                    ) from split_required
                for half in halves:
                    apply_group(target, half, adapters, save, progress=progress)
                return None
        except (
            cancellation.CancellationRequested,
            KeyboardInterrupt,
            InterruptedError,
        ) as exc:
            _restore_cancelled_trial(
                target,
                identity,
                baseline,
                group,
                owned_before,
                row_snapshots,
                save,
                progress,
                exc,
            )
            raise


def _error_code(exc):
    if isinstance(exc, subprocess.CalledProcessError) and _process_filesystem_failure(
        exc
    ):
        return "ERR_IO_FAILURE"
    if isinstance(exc, subprocess.SubprocessError):
        return "ERR_SUBPROCESS_FAILED"
    if isinstance(exc, OSError):
        return "ERR_IO_FAILURE"
    if isinstance(exc, ValueError):
        return "ERR_INVALID_INPUT"
    if _infrastructure_error(exc):
        return "ERR_SUBPROCESS_FAILED"
    return "ERR_PRECONDITION_FAILED"


def _exception_detail(exc):
    """Keep rollback diagnostics alongside the triggering exception."""
    details = [str(exc) or type(exc).__name__]
    details.extend(str(note) for note in getattr(exc, "__notes__", ()))
    return "; ".join(details)


def execute(root, args):
    started = policy.timestamp()
    root = Path(root).resolve(strict=True)
    try:
        parent = _artifact_parent(root)
    except (OSError, RuntimeError, ValueError) as exc:
        reason = policy.safe_reason(str(exc)) or type(exc).__name__
        print(f"deps:bulk stopped: {reason}", file=sys.stderr)
        return 2
    output = Path(mkdtemp(prefix=started + "-", dir=parent))
    summary = output / "summary.json"
    state = {"phase": "discovery", "base": "", "gate": "not-run", "ship": "not-run"}
    try:
        with cancellation.cancellation_boundary():
            fixups.host_mise_floor_preflight(Path(root))
    except (
        cancellation.CancellationRequested,
        KeyboardInterrupt,
        InterruptedError,
    ) as exc:
        policy.write_summary(
            summary,
            [],
            started,
            run_error=_exception_detail(exc),
            run_error_code=_error_code(exc),
            execution=state,
        )
        print(f"deps:bulk stopped: See {summary}", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        reason = policy.safe_reason(str(exc)) or type(exc).__name__
        policy.write_summary(
            summary,
            [],
            started,
            run_error=reason,
            run_error_code=_error_code(exc),
            execution=state,
        )
        print(f"deps:bulk stopped: {reason}. See {summary}", file=sys.stderr)
        return 2
    base = command(root, "git", "rev-parse", "HEAD", capture=True).decode().strip()
    state["base"] = base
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
                summary,
                [],
                started,
                run_error=str(exc),
                run_error_code=_error_code(exc),
                execution=state,
            )
            print(
                f"Cannot establish the source snapshot. See {summary}", file=sys.stderr
            )
            return 2
    try:
        with cancellation.cancellation_boundary():
            if args.apply:
                with _immutable_source_checkout(root, base, output) as discovery_root:
                    candidates, adapters = _discover_candidates(
                        discovery_root, only=args.only, exclude=args.exclude
                    )
                    rows = policy.plan(
                        discovery_root,
                        candidates,
                        args.only,
                        args.exclude,
                        args.include_majors,
                        args.include_held,
                    )
                    other_sources.resolve_uv_closures(
                        discovery_root,
                        rows,
                        only=args.only,
                        exclude=args.exclude,
                        include_majors=args.include_majors,
                        include_held=args.include_held,
                    )
            else:
                with _normalized_discovery_environment(root):
                    candidates, adapters = _discover_candidates(
                        root, only=args.only, exclude=args.exclude
                    )
                    rows = policy.plan(
                        root,
                        candidates,
                        args.only,
                        args.exclude,
                        args.include_majors,
                        args.include_held,
                    )
                    other_sources.resolve_uv_closures(
                        root,
                        rows,
                        only=args.only,
                        exclude=args.exclude,
                        include_majors=args.include_majors,
                        include_held=args.include_held,
                    )
    except (
        cancellation.CancellationRequested,
        KeyboardInterrupt,
        InterruptedError,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        policy.write_summary(
            summary,
            [],
            started,
            run_error=_exception_detail(exc),
            run_error_code=_error_code(exc),
            execution=state,
        )
        print(f"Dependency discovery stopped. See {summary}", file=sys.stderr)
        return 130 if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else 2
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
        with cancellation.cancellation_boundary():
            return apply_selected(
                root,
                args,
                base,
                selected,
                rows,
                adapters,
                output,
                summary,
                started,
                state,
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
        error = _exception_detail(exc)
        report = policy.write_summary(
            summary,
            rows,
            started,
            run_error=error,
            run_error_code=_error_code(exc),
            execution=state,
        )
        print(f"deps:bulk stopped: {report['run_error']}", file=sys.stderr)
        return 130 if isinstance(exc, (KeyboardInterrupt, InterruptedError)) else 1


def apply_selected(
    root, args, base, selected, rows, adapters, output, summary, started, state
):
    def record(**updates):
        state.update(updates)
        policy.write_summary(summary, rows, started, execution=state)

    selected.sort(key=lambda r: (r["source"], r["name"]) != ("renovate-regex", "mise"))
    record(phase="preflight")
    fixups.preflight(root, selected)
    target = new_worktree(root, base, record)
    identity = branch_identity(target)
    branch = identity["branch"]
    if identity["head"] != base or not branch.startswith("wt/deps-bulk-"):
        raise RuntimeError(
            "The newly created worktree no longer matches the planned branch"
        )
    initial_tree = command(target, "git", "write-tree", capture=True).decode().strip()
    record(phase="applying", branch=branch, head=base, index_tree=initial_tree)
    print(f"Applying in {target}", flush=True)
    apply_group(target, selected, adapters, record, progress=record)
    if not any(row["status"] == "applied" for row in rows):
        raise RuntimeError("No selected upgrades passed verification")
    approved_tree = state["index_tree"]
    _check_gate_tree(target, identity, approved_tree)
    body = output / "pr-body.md"
    temporary_body = output / "pr-body.md.tmp"
    temporary_body.write_text(pr_body(target, rows))
    temporary_body.replace(body)
    _check_gate_tree(target, identity, approved_tree)
    record(phase="pending-commit", index_tree=approved_tree)
    _check_gate_tree(target, identity, approved_tree)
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
        or lineage != [base, approved_tree]
    ):
        raise RuntimeError(
            "Dependency commit does not match the verified branch, parent and tree"
        )
    record(phase="committed", head=head, gate="running")
    _run_shipping_gate(target, "pr:ship-gates")
    verify_snapshot(target, committed)
    record(phase="verified", gate="passed")
    print(f"Verified branch in {target}\nPR body {body}", flush=True)
    if args.live:
        _live_check(root, target, branch, head, record)
        print(f"Live check passed on {LIVE_GUESTS}", flush=True)
    if args.ship:
        record(phase="shipping", ship="running")
        _run_shipping_gate(
            target,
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
    for flag in ("ship", "live", "include-majors", "include-held"):
        parser.add_argument("--" + flag, action="store_true")
    for flag in ("only", "exclude"):
        parser.add_argument("--" + flag, type=package_names, default=[])
    args = parser.parse_args(argv)
    if args.ship and not args.apply:
        parser.error("--ship requires --apply")
    if args.live and not args.apply:
        parser.error("--live requires --apply")
    return execute(Path(__file__).resolve().parents[2], args)


if __name__ == "__main__":
    raise SystemExit(main())
