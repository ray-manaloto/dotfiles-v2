"""Bulk gate isolation and command-line safety through the orchestration entry point."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

bulk = load_module("deps_bulk")
REAL_GATE_INPUT_ENVIRONMENT = bulk.local_gate_receipt.gate_input_environment


@pytest.fixture(autouse=True)
def _skip_host_mise_probe_for_temporary_repositories(monkeypatch):
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", lambda _root: None)
    monkeypatch.setattr(
        bulk.local_gate_receipt, "gate_input_environment", lambda _root: {}
    )


def _git_repo(root, files):
    subprocess.run(["git", "init", "-q", root], check=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "--", *files], cwd=root, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        cwd=root,
        check=True,
    )


@pytest.mark.parametrize(
    ("lock_outcome", "concurrent_edit"),
    [("error", True), ("cancel", True), ("cancel", False), ("success", True)],
)
def test_uv_partial_transaction_failure_preserves_concurrent_project_edit(
    tmp_path, monkeypatch, lock_outcome, concurrent_edit
):
    files = {
        ".gitignore": ".planning/\n",
        "pyproject.toml": (
            '[project]\nname = "fixture"\nversion = "0.1.0"\n'
            'dependencies = ["demo==1.0"]\n'
        ),
        "uv.lock": (
            'version = 1\nrevision = 1\n[[package]]\nname = "demo"\nversion = "1.0"\n'
        ),
    }
    _git_repo(tmp_path, files)
    baseline_lock = files["uv.lock"]
    row = {
        "source": "uv-package",
        "name": "demo",
        "old": "1.0",
        "new": "1.1",
        "status": "selected",
        "source_status": "outdated",
        "location": "pyproject.toml",
    }
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    calls = []

    def run_update(root, command):
        calls.append(command[1])
        if command[1] == "add":
            (root / "pyproject.toml").write_text(
                '[project]\nname = "fixture"\nversion = "0.1.0"\n'
                'dependencies = ["demo==1.1"]\n',
                encoding="utf-8",
            )
            (root / "uv.lock").write_text(
                "version = 1\nrevision = 2\n"
                '[[package]]\nname = "demo"\nversion = "1.1"\n',
                encoding="utf-8",
            )
            return
        if concurrent_edit:
            (root / "pyproject.toml").write_text(
                '[project]\nname = "fixture"\nversion = "0.1.0"\n'
                'dependencies = ["operator-edit==8.0"]\n',
                encoding="utf-8",
            )
        if lock_outcome == "cancel":
            raise bulk.cancellation.CancellationRequested("fixture SIGTERM")
        if lock_outcome == "error":
            raise RuntimeError("transitive resolver failed")

    monkeypatch.setattr(bulk.other_sources, "_run_update", run_update)

    if lock_outcome == "cancel":
        with pytest.raises(bulk.cancellation.CancellationRequested):
            bulk.apply_group(tmp_path, [row], {}, lambda: None)
    else:
        with pytest.raises(RuntimeError, match=r"pyproject\.toml"):
            bulk.apply_group(tmp_path, [row], {}, lambda: None)

    assert calls == ["add", "lock"]
    if concurrent_edit:
        assert "operator-edit==8.0" in (tmp_path / "pyproject.toml").read_text()
    else:
        assert (tmp_path / "pyproject.toml").read_text() == files["pyproject.toml"]
    assert (tmp_path / "uv.lock").read_text() == baseline_lock
    assert row["status"] == "selected"


@pytest.mark.parametrize(
    ("argv", "task_env", "expected"),
    [
        (
            ["--apply", "--only", "alpha,beta"],
            {},
            ["--apply", "--only", "alpha,beta"],
        ),
        (
            [],
            {
                "usage_apply": "true",
                "usage_dry_run": "false",
                "usage_ship": "false",
                "usage_include_majors": "false",
                "usage_include_held": "false",
                "usage_only": "alpha,beta",
            },
            ["--apply", "--only", "alpha,beta"],
        ),
        (
            ["--dry-run", "--only", "gamma"],
            {"usage_dry_run": "true", "usage_only": "gamma"},
            ["--dry-run", "--only", "gamma"],
        ),
    ],
)
def test_deps_bulk_shell_entry_accepts_direct_and_mise_arguments(
    tmp_path, argv, task_env, expected
):
    root = tmp_path / "repo"
    task = root / "tasks/deps/bulk"
    task.parent.mkdir(parents=True)
    task.write_text(
        (Path(__file__).resolve().parents[1] / "tasks/deps/bulk").read_text(),
        encoding="utf-8",
    )
    floor = root / "tasks/py/deps_bulk_floor.py"
    floor.parent.mkdir(parents=True)
    floor.write_text(
        (
            Path(__file__).resolve().parents[1] / "tasks/py/deps_bulk_floor.py"
        ).read_text(),
        encoding="utf-8",
    )
    (root / "mise.toml").write_text('min_version = "2026.12.1"\n')
    host_mise = tmp_path / "home/.local/bin/mise"
    host_mise.parent.mkdir(parents=True)
    host_mise_target = host_mise.parent / "mise-standalone-binary"
    host_mise_target.write_text(
        "#!/bin/sh\nprintf 'mise 2026.12.1\\n'\n", encoding="utf-8"
    )
    host_mise_target.chmod(0o755)
    host_mise.symlink_to(host_mise_target)
    python = root / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$CAPTURE_ARGS"\nprintf \'%s\' "$PATH" > "$CAPTURE_PATH"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    capture = tmp_path / "args.txt"
    capture_path = tmp_path / "path.txt"
    result = subprocess.run(
        ["bash", str(task), *argv],
        env={
            "CAPTURE_ARGS": str(capture),
            "CAPTURE_PATH": str(capture_path),
            "HOME": str(tmp_path / "home"),
            "PATH": f"{host_mise.parent}:/usr/bin:/bin",
            **task_env,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    forwarded = capture.read_text(encoding="utf-8").splitlines()
    assert forwarded[:3] == ["-I", "-B", str(root / "tasks/py/deps_bulk.py")]
    assert forwarded[3:] == expected
    assert capture_path.read_text(encoding="utf-8").split(":", 1)[0] == str(
        host_mise.parent.resolve()
    )


def test_deps_bulk_floor_refusal_precedes_venv_requirement(tmp_path):
    root = tmp_path / "repo"
    task = root / "tasks/deps/bulk"
    floor = root / "tasks/py/deps_bulk_floor.py"
    task.parent.mkdir(parents=True)
    floor.parent.mkdir(parents=True)
    task.write_text(
        (Path(__file__).resolve().parents[1] / "tasks/deps/bulk").read_text(),
        encoding="utf-8",
    )
    floor.write_text(
        (
            Path(__file__).resolve().parents[1] / "tasks/py/deps_bulk_floor.py"
        ).read_text(),
        encoding="utf-8",
    )
    (root / "mise.toml").write_text('min_version = "2026.12.1"\n')
    host_mise = tmp_path / "home/.local/bin/mise"
    host_mise.parent.mkdir(parents=True)
    host_mise.write_text("#!/bin/sh\nprintf 'mise 2026.12.0\\n'\n", encoding="utf-8")
    host_mise.chmod(0o755)

    result = subprocess.run(
        ["bash", str(task), "--dry-run"],
        env={
            "HOME": str(tmp_path / "home"),
            "PATH": f"{host_mise.parent}:/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "mise self-update 2026.12.1" in result.stderr
    assert "missing .venv/bin/python" not in result.stderr


def test_private_discovery_clone_runs_apt_pin_entrypoint_with_locked_venv(
    tmp_path, monkeypatch
):
    root = tmp_path / "source"
    output = tmp_path / "output"
    output.mkdir()
    _git_repo(
        root,
        {
            ".gitignore": ".venv/\n",
            "pyproject.toml": "[project]\nname = 'fixture'\nversion = '0.1.0'\n",
            "uv.lock": "version = 1\n",
            "tasks/deps/apt-pin": (
                Path(__file__).resolve().parents[1] / "tasks" / "deps" / "apt-pin"
            ).read_text(),
            "unix/home/.config/mise/lib/deps_apt_pin/cli.py": (
                "def main(args):\n"
                "    print('private apt-pin entrypoint reached')\n"
                "    return 0\n"
            ),
        },
    )
    fixture_credential = "fixture" + "-only"
    with (root / ".git/config").open("a") as config:
        config.write(
            f'\n[remote "origin"]\n\turl = https://actor:{fixture_credential}@github.com/example/project.git\n'
        )
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    real_command = bulk.command
    sync_calls = []
    preflight_order = []
    real_prepare = bulk._prepare_discovery_python

    def floor_preflight(checkout):
        preflight_order.append(("floor", Path(checkout)))

    def prepare(checkout, scratch):
        preflight_order.append(("prepare", Path(checkout)))
        return real_prepare(checkout, scratch)

    def command(cwd, *args, environment=None, **kwargs):
        assert all(fixture_credential not in str(arg) for arg in args)
        if args[:2] == ("uv", "sync"):
            sync_calls.append((Path(cwd), args, environment))
            python = Path(cwd) / ".venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.symlink_to(Path(sys.executable).resolve())
            return None
        return real_command(cwd, *args, environment=environment, **kwargs)

    monkeypatch.setattr(bulk, "command", command)
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", floor_preflight)
    monkeypatch.setattr(bulk, "_prepare_discovery_python", prepare)
    with bulk._immutable_source_checkout(root, base, output) as checkout:
        assert (
            real_command(
                checkout, "git", "config", "--get", "remote.origin.url", capture=True
            ).strip()
            == b"https://github.com/example/project.git"
        )
        proc = subprocess.run(
            ["bash", "tasks/deps/apt-pin", "--help"],
            cwd=checkout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "private apt-pin entrypoint reached" in proc.stdout
        assert Path(checkout) != root
    assert len(sync_calls) == 1
    sync_root, args, environment = sync_calls[0]
    assert sync_root == checkout
    assert args == ("uv", "sync", "--locked")
    assert environment["UV_PROJECT"] == str(checkout)
    assert environment["UV_PROJECT_ENVIRONMENT"] == str(checkout / ".venv")
    assert environment["UV_PYTHON_DOWNLOADS"] == "never"
    assert environment["UV_PYTHON"] == str(Path(sys.executable).resolve())
    assert environment["UV_CACHE_DIR"].startswith(str(output))
    assert environment["HOME"].startswith(str(output))
    assert preflight_order == [("floor", checkout), ("prepare", checkout)]


def test_private_discovery_sync_preserves_relative_exclude_newer_policy(
    tmp_path, monkeypatch
):
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for the offline project-policy regression")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "policy-fixture"\nversion = "0.1.0"\n'
        'requires-python = ">=3.15"\n\n'
        '[tool.uv]\nexclude-newer = "1 hour"\n',
        encoding="utf-8",
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    environment = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "home"),
        "UV_PROJECT": str(checkout),
        "UV_PYTHON": str(Path(sys.executable).resolve()),
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": str(scratch / "lock-cache"),
    }
    subprocess.run(
        [uv, "lock", "--offline"],
        cwd=checkout,
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    lock = (checkout / "uv.lock").read_text(encoding="utf-8")
    assert 'exclude-newer-span = "PT1H"' in lock

    monkeypatch.setenv("UV_EXCLUDE_NEWER", "false")
    bulk._prepare_discovery_python(checkout, scratch)

    python = checkout / ".venv" / "bin" / "python"
    assert python.is_file() and os.access(python, os.X_OK)


def test_failed_bump_restores_only_its_files(tmp_path, monkeypatch):
    pin = tmp_path / "shared pin"
    _git_repo(tmp_path, {pin.name: "base\n"})
    sidecar = tmp_path / "unix/home/.config/mise/locks/example/new.lock"

    def apply(root, row):
        with pin.open("a") as f:
            f.write(row["name"] + "\n")
        if row["name"] in ("broken", "partial"):
            sidecar.parent.mkdir(parents=True, exist_ok=True)
            sidecar.write_text("invalid")
        if row["name"] == "partial":
            raise ValueError("asset unavailable")

    def gate(root):
        if sidecar.exists():
            raise subprocess.CalledProcessError(
                1, ["mise", "run", "gate:slot", "--", "hk", "check", "--all"]
            )

    monkeypatch.setattr(bulk, "gates", gate)
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    rows = [
        dict(
            name=n,
            source="test",
            location=pin.name,
            owned_paths=(
                [str(sidecar.relative_to(tmp_path))]
                if n in {"broken", "partial"}
                else []
            ),
        )
        for n in ("good", "broken", "partial", "later")
    ]
    bulk.apply_group(
        tmp_path, rows, {"test": SimpleNamespace(apply=apply)}, lambda: None
    )
    assert [r["status"] for r in rows] == ["applied", "dropped", "dropped", "applied"]
    assert rows[1]["reason"] == "hk check --all exited 1"
    assert rows[2]["reason"] == "asset unavailable"
    assert pin.read_text() == "base\ngood\nlater\n"
    assert not sidecar.exists()
    assert (
        bulk.command(tmp_path, "git", "show", ":shared pin", capture=True)
        == pin.read_bytes()
    )


def test_controlled_abort_restores_current_staged_trial(tmp_path, monkeypatch):
    pin = tmp_path / "pin.txt"
    _git_repo(tmp_path, {pin.name: "base\n"})
    baseline = (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
    )
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])

    def abort(root, row):
        pin.write_text("candidate\n")
        raise subprocess.CalledProcessError(75, ["resolver"])

    row = dict(name="demo", source="test", location=pin.name, status="selected")
    with pytest.raises(subprocess.CalledProcessError) as error:
        bulk.apply_group(
            tmp_path,
            [row],
            {"test": SimpleNamespace(apply=abort)},
            lambda: None,
        )
    assert error.value.returncode == 75
    assert pin.read_text() == "base\n"
    assert (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
        == baseline
    )
    assert row["status"] == "selected"


def test_branch_switch_aborts_without_rolling_back_new_branch(tmp_path, monkeypatch):
    pin = tmp_path / "pin.txt"
    _git_repo(tmp_path, {pin.name: "base\n"})
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(
        bulk.fixups,
        "apply",
        lambda *args: pytest.fail("ran fixup on a switched branch"),
    )

    def switch_branch(root, row):
        pin.write_text("candidate\n")
        subprocess.run(["git", "switch", "-c", "unexpected"], cwd=root, check=True)

    row = dict(name="demo", source="test", location=pin.name)
    with pytest.raises(bulk.WorktreeIdentityChanged, match="branch or HEAD changed"):
        bulk.apply_group(
            tmp_path,
            [row],
            {"test": SimpleNamespace(apply=switch_branch)},
            lambda: None,
        )
    assert bulk.branch_identity(tmp_path)["branch"] == "unexpected"
    assert pin.read_text() == "candidate\n"


def test_controlled_abort_restores_earlier_units_but_keeps_prior_accepted_index(
    tmp_path, monkeypatch
):
    _git_repo(
        tmp_path,
        {
            "prior.txt": "base\n",
            "first.txt": "base\n",
            "second.txt": "base\n",
        },
    )
    prior = tmp_path / "prior.txt"
    prior.write_text("accepted earlier\n")
    subprocess.run(["git", "add", "--", "prior.txt"], cwd=tmp_path, check=True)
    baseline = (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
    )
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])

    def apply(root, row):
        path = root / row["location"]
        path.write_text("candidate\n")
        if row["name"] == "second":
            raise subprocess.CalledProcessError(75, ["resolver"])

    rows = [
        dict(name="first", source="test", location="first.txt", status="selected"),
        dict(name="second", source="test", location="second.txt", status="selected"),
    ]
    with pytest.raises(subprocess.CalledProcessError) as error:
        bulk.apply_group(
            tmp_path,
            rows,
            {"test": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    assert error.value.returncode == 75
    assert (tmp_path / "first.txt").read_text() == "base\n"
    assert (tmp_path / "second.txt").read_text() == "base\n"
    assert prior.read_text() == "accepted earlier\n"
    assert (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
        == baseline
    )
    assert [row["status"] for row in rows] == ["selected", "selected"]


@pytest.mark.parametrize("drift_phase", ["apply", "relock"])
def test_mise_lock_drift_escapes_coordinator_rollback(
    tmp_path, monkeypatch, drift_phase
):
    config_relative = "unix/home/.config/mise/config.toml"
    lock_relative = "unix/home/.config/mise/mise.lock"
    _git_repo(
        tmp_path,
        {
            config_relative: '[tools]\npython = "3.14.0"\n',
            lock_relative: 'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
        },
    )
    config = tmp_path / config_relative
    selected = b'[tools]\npython = "3.14.2"\n'
    concurrent_edit = b'[tools]\npython = "3.14.2"\nruff = "0.15.0"\n'
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])

    if drift_phase == "apply":

        def apply_with_drift(root, row):
            config.write_bytes(concurrent_edit)
            raise bulk.mise_tools.MiseManagedFilesDrift("managed config drift")

        monkeypatch.setattr(
            bulk.mise_tools,
            "relock",
            lambda *args: pytest.fail("relock ran after apply drift"),
        )
    else:

        def apply_candidate(root, row):
            config.write_bytes(selected)

        def relock_with_drift(root, rows):
            config.write_bytes(concurrent_edit)
            raise bulk.mise_tools.MiseManagedFilesDrift("managed config drift")

        monkeypatch.setattr(bulk.mise_tools, "relock", relock_with_drift)
        apply_with_drift = apply_candidate

    row = {
        "name": "python",
        "source": "mise-tool",
        "location": config_relative,
        "environment": "",
        "status": "selected",
    }
    with pytest.raises(bulk.mise_tools.MiseManagedFilesDrift):
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=apply_with_drift)},
            lambda: None,
        )

    assert config.read_bytes() == concurrent_edit
    assert row["status"] == "selected"
    assert config_relative in bulk.git_paths(
        tmp_path, "diff", "--name-only", "--no-renames"
    )
    if drift_phase == "relock":
        assert config_relative in bulk.git_paths(
            tmp_path, "diff", "--cached", "--name-only", "--no-renames"
        )


@pytest.mark.parametrize(
    "ordering",
    [
        "drift-before-sigterm",
        "sigterm-before-drift",
        "publish-error-before-sigterm",
        "publish-error-no-signal",
    ],
)
def test_cancelled_mise_publication_preserves_concurrent_lock_edit(
    tmp_path, monkeypatch, ordering
):
    config_relative = "unix/home/.config/mise/config.toml"
    lock_relative = "unix/home/.config/mise/mise.lock"
    _git_repo(
        tmp_path,
        {
            config_relative: '[tools]\npython = "3.14.0"\n',
            lock_relative: 'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
        },
    )
    config_dir = tmp_path / "unix/home/.config/mise"
    scratch = tmp_path.with_name(tmp_path.name + "-scratch")
    scratch.mkdir(exist_ok=True)
    before = bulk.mise_tools._managed_config_files(config_dir)
    after = {
        Path(config_relative).relative_to("unix/home/.config/mise"): (
            b'[tools]\npython = "3.14.2"\n'
        ),
        Path(lock_relative).relative_to("unix/home/.config/mise"): (
            b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n'
        ),
    }
    for relative, content in after.items():
        (scratch / relative).write_bytes(content)
    concurrent_edit = b'lockfile_version = 5\n[tools.python]\nversion = "3.14.9"\n'
    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])
    if ordering == "drift-before-sigterm":

        def publish_with_drift(*_args, **_kwargs):
            (config_dir / "mise.lock").write_bytes(concurrent_edit)
            return [], []

        def discard_then_sigterm(*_args, **_kwargs):
            signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr(sidecars, "publish_sidecars", publish_with_drift)
        monkeypatch.setattr(sidecars, "discard_staged_sidecars", discard_then_sigterm)
    elif ordering.startswith("publish-error"):

        def publish_error_after_drift(*_args, **_kwargs):
            (config_dir / "mise.lock").write_bytes(concurrent_edit)
            raise ValueError("injected sidecar publication failure")

        def discard_staged(*_args, **_kwargs):
            if ordering == "publish-error-before-sigterm":
                signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr(sidecars, "publish_sidecars", publish_error_after_drift)
        monkeypatch.setattr(sidecars, "discard_staged_sidecars", discard_staged)
    else:
        original_write = bulk.mise_tools._atomic_write
        interrupted = False

        def write_edit_and_sigterm(path, content):
            nonlocal interrupted
            original_write(path, content)
            if not interrupted:
                interrupted = True
                (config_dir / "mise.lock").write_bytes(concurrent_edit)
                signal.raise_signal(signal.SIGTERM)

        monkeypatch.setattr(bulk.mise_tools, "_atomic_write", write_edit_and_sigterm)

    row = {
        "name": "python",
        "source": "mise-tool",
        "location": config_relative,
        "owned_paths": [config_relative, lock_relative],
        "environment": "",
        "status": "selected",
    }

    def apply(root, _row):
        bulk.mise_tools._publish_lock_changes(
            config_dir,
            scratch,
            before,
            after,
            {"python": "3.14.2"},
            planned_scopes={""},
            repo_root=root,
            owned_paths=row["owned_paths"],
        )

    error_type = (
        bulk.mise_tools.MiseManagedFilesDrift
        if ordering == "publish-error-no-signal"
        else bulk.cancellation.CancellationRequested
    )
    with pytest.raises(error_type) as captured:
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    assert (config_dir / "mise.lock").read_bytes() == concurrent_edit
    assert (config_dir / "config.toml").read_bytes() == before[Path("config.toml")]
    if ordering == "publish-error-no-signal":
        assert lock_relative in captured.value.paths
    else:
        assert lock_relative in captured.value.preserve_paths
        assert any(
            lock_relative in note for note in getattr(captured.value, "__notes__", ())
        )
    assert row["status"] == "selected"


def test_checkpoint_rejects_staged_out_of_scope_change_and_preserves_it_on_rollback(
    tmp_path,
):
    _git_repo(tmp_path, {"pin.txt": "base\n", "unrelated.txt": "base\n"})
    baseline = (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
    )
    (tmp_path / "pin.txt").write_text("selected\n")
    (tmp_path / "unrelated.txt").write_text("concurrent\n")
    subprocess.run(["git", "add", "--", "unrelated.txt"], cwd=tmp_path, check=True)

    with pytest.raises(RuntimeError, match="outside selected ownership"):
        bulk.checkpoint(tmp_path, baseline, {"pin.txt"})
    with pytest.raises(RuntimeError, match="left unrelated changes for inspection"):
        bulk.rollback(tmp_path, baseline, {"pin.txt"})

    assert (tmp_path / "pin.txt").read_text() == "base\n"
    assert (tmp_path / "unrelated.txt").read_text() == "concurrent\n"


def test_sidecar_install_race_keeps_concurrent_owner_through_coordinator_rollback(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    config_relative = "unix/home/.config/mise"
    config_dir = repo / config_relative
    scratch = tmp_path / "scratch"
    old_path = "locks/npm-tool/1.0.0"
    new_path = "locks/npm-tool/1.1.0"

    def write_graph(root, relative, version, graph_name):
        directory = root / relative
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(
            json.dumps(
                {
                    "name": "mise-npm-install",
                    "dependencies": {"tool": version},
                }
            )
            + "\n"
        )
        lock = (
            "importers:\n"
            "  .:\n"
            "    dependencies:\n"
            "      tool:\n"
            f"        specifier: {version}\n"
            f"        version: {version}\n\n"
            "packages:\n"
            f"  tool@{version}: {{resolution: {{integrity: sha512-{graph_name}}}}}\n\n"
            "snapshots:\n"
            f"  tool@{version}: {{}}\n"
        )
        (directory / "aube-lock.yaml").write_text(lock)
        return "sha256:" + hashlib.sha256(lock.encode()).hexdigest()

    old_digest = write_graph(config_dir, old_path, "1.0.0", "old")
    new_digest = write_graph(scratch, new_path, "1.1.0", "new")
    (config_dir / "mise.lock").write_text(
        '[[tools."npm:tool"]]\n'
        'version = "1.0.0"\n'
        f'aube = {{ path = "{old_path}", digest = "{old_digest}" }}\n'
    )
    (scratch / "mise.lock").write_text(
        '[[tools."npm:tool"]]\n'
        'version = "1.1.0"\n'
        f'aube = {{ path = "{new_path}", digest = "{new_digest}" }}\n'
    )
    _git_repo(
        repo,
        {
            f"{config_relative}/mise.lock": (config_dir / "mise.lock").read_text(),
            f"{config_relative}/{old_path}/package.json": (
                config_dir / old_path / "package.json"
            ).read_text(),
            f"{config_relative}/{old_path}/aube-lock.yaml": (
                config_dir / old_path / "aube-lock.yaml"
            ).read_text(),
        },
    )

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    original_rename = sidecars._rename_noreplace
    owner_marker = "created by concurrent writer\n"
    raced = False

    def create_racing_destination(source_fd, source, destination_fd, destination):
        nonlocal raced
        if destination == "1.1.0" and not raced:
            competing = config_dir / new_path
            competing.mkdir()
            (competing / "owner.txt").write_text(owner_marker)
            raced = True
        return original_rename(source_fd, source, destination_fd, destination)

    monkeypatch.setattr(sidecars, "_rename_noreplace", create_racing_destination)
    row = {
        "name": "tool",
        "source": "fixture",
        "location": f"{config_relative}/mise.lock",
        "status": "selected",
    }

    def apply(_root, _row):
        sidecars.publish_sidecars(config_dir, scratch, {"npm:tool"})

    with pytest.raises((FileExistsError, RuntimeError)):
        bulk.apply_group(
            repo,
            [row],
            {"fixture": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    assert raced
    assert (config_dir / new_path / "owner.txt").read_text() == owner_marker
    assert (config_dir / old_path / "aube-lock.yaml").exists()


def test_coordinator_rollback_preserves_edit_inside_published_sidecar(
    tmp_path, monkeypatch
):
    repo = tmp_path / "repo"
    config_relative = "unix/home/.config/mise"
    config_dir = repo / config_relative
    scratch = tmp_path / "scratch"
    old_path = "locks/npm-tool/1.0.0"
    new_path = "locks/npm-tool/1.1.0"

    def write_graph(root, relative, version, graph_name):
        directory = root / relative
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(
            json.dumps({"name": "mise-npm-install", "dependencies": {"tool": version}})
            + "\n"
        )
        lock = (
            "importers:\n"
            "  .:\n"
            "    dependencies:\n"
            "      tool:\n"
            f"        specifier: {version}\n"
            f"        version: {version}\n\n"
            "packages:\n"
            f"  tool@{version}: {{resolution: {{integrity: sha512-{graph_name}}}}}\n\n"
            "snapshots:\n"
            f"  tool@{version}: {{}}\n"
        )
        (directory / "aube-lock.yaml").write_text(lock)
        return "sha256:" + hashlib.sha256(lock.encode()).hexdigest()

    old_digest = write_graph(config_dir, old_path, "1.0.0", "old")
    new_digest = write_graph(scratch, new_path, "1.1.0", "new")
    old_lock = (
        '[[tools."npm:tool"]]\n'
        'version = "1.0.0"\n'
        f'aube = {{ path = "{old_path}", digest = "{old_digest}" }}\n'
    )
    new_lock = (
        '[[tools."npm:tool"]]\n'
        'version = "1.1.0"\n'
        f'aube = {{ path = "{new_path}", digest = "{new_digest}" }}\n'
    )
    (config_dir / "mise.lock").write_text(old_lock)
    (scratch / "mise.lock").write_text(new_lock)
    _git_repo(
        repo,
        {
            f"{config_relative}/mise.lock": old_lock,
            f"{config_relative}/{old_path}/package.json": (
                config_dir / old_path / "package.json"
            ).read_text(),
            f"{config_relative}/{old_path}/aube-lock.yaml": (
                config_dir / old_path / "aube-lock.yaml"
            ).read_text(),
        },
    )
    (repo / ".gitignore").write_text("unix/home/.config/mise/locks/**\n")
    subprocess.run(["git", "add", "--", ".gitignore"], cwd=repo, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "ignore generated sidecars",
        ],
        cwd=repo,
        check=True,
    )

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    owner_marker = "edited during verification\n"

    def gate(_root):
        (config_dir / new_path / "operator-note.txt").write_text(owner_marker)
        raise RuntimeError("injected verification failure")

    monkeypatch.setattr(bulk, "gates", gate)
    lock_relative = f"{config_relative}/mise.lock"
    row = {
        "name": "tool",
        "source": "fixture",
        "location": lock_relative,
        "owned_paths": [lock_relative],
        "status": "selected",
    }

    def apply(_root, current_row, *, on_write=None):
        owned = []
        sidecars.publish_sidecars(
            config_dir,
            scratch,
            {"npm:tool"},
            owned_directories=owned,
        )
        current_row["_bulk_mutation_ledger"].record_sidecars(owned)
        (config_dir / "mise.lock").write_text(new_lock)

    with pytest.raises(ValueError, match="changed since publication"):
        bulk.apply_group(
            repo,
            [row],
            {"fixture": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    assert (config_dir / "mise.lock").read_text() == old_lock
    assert (config_dir / new_path / "operator-note.txt").read_text() == owner_marker


def test_concurrent_mise_lock_edit_during_gates_survives_post_gate_rollback(
    tmp_path, monkeypatch
):
    config_relative = "unix/home/.config/mise/config.toml"
    lock_relative = "unix/home/.config/mise/mise.lock"
    _git_repo(
        tmp_path,
        {
            config_relative: '[tools]\npython = "3.14.0"\n',
            lock_relative: 'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
        },
    )
    config = tmp_path / config_relative
    lock = tmp_path / lock_relative
    baseline = (
        bulk.command(tmp_path, "git", "write-tree", capture=True).decode().strip()
    )
    config_candidate = b'[tools]\npython = "3.14.2"\n'
    lock_candidate = b'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n'
    concurrent_edit = (
        b'lockfile_version = 5\n[tools.python]\nversion = "3.14.9"\n'
        b"# written while gate was running\n"
    )
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(bulk.mise_tools, "relock", lambda *_args: None)
    gate_calls = []

    def gate(_root):
        gate_calls.append(True)
        if len(gate_calls) == 1:
            lock.write_bytes(concurrent_edit)

    monkeypatch.setattr(bulk, "gates", gate)
    row = {
        "name": "python",
        "source": "mise-tool",
        "location": config_relative,
        "status": "selected",
    }

    def apply(_root, _row):
        config.write_bytes(config_candidate)
        lock.write_bytes(lock_candidate)

    with pytest.raises(RuntimeError, match=r"mise\.lock"):
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    assert config.read_bytes() == b'[tools]\npython = "3.14.0"\n'
    assert gate_calls
    assert row["status"] == "selected"
    assert lock.read_bytes() == concurrent_edit
    assert lock_relative not in bulk.git_paths(
        tmp_path, "diff", "--cached", "--name-only", "--no-renames", baseline
    )
    assert lock_relative in bulk.git_paths(
        tmp_path, "diff", "--name-only", "--no-renames"
    )


def test_failed_mise_scratch_call_does_not_claim_a_live_concurrent_edit(
    tmp_path, monkeypatch
):
    config_relative = "unix/home/.config/mise/config.toml"
    lock_relative = "unix/home/.config/mise/mise.lock"
    _git_repo(
        tmp_path,
        {
            config_relative: '[tools]\npython = "3.14.0"\n',
            lock_relative: 'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n',
        },
    )
    lock = tmp_path / lock_relative
    concurrent = b'lockfile_version = 5\n[tools.python]\nversion = "3.14.9"\n'
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    row = {
        "name": "python",
        "source": "mise-tool",
        "location": config_relative,
        "owned_paths": [config_relative, lock_relative],
        "status": "selected",
    }

    def failed_scratch_apply(_root, _row):
        lock.write_bytes(concurrent)
        raise OSError("injected resolver failure")

    with pytest.raises(RuntimeError, match=r"mise\.lock"):
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=failed_scratch_apply)},
            lambda: None,
        )

    assert lock.read_bytes() == concurrent
    assert lock_relative not in bulk.git_paths(
        tmp_path, "diff", "--cached", "--name-only", "--no-renames"
    )
    assert lock_relative in bulk.git_paths(
        tmp_path, "diff", "--name-only", "--no-renames"
    )


@pytest.mark.parametrize("replacement", [False, True])
def test_sigterm_during_mise_sidecar_retirement_restores_only_absent_old_graph(
    tmp_path, monkeypatch, replacement
):
    config_relative = "unix/home/.config/mise/config.toml"
    lock_relative = "unix/home/.config/mise/mise.lock"
    old_relative = "unix/home/.config/mise/locks/python/3.14.0"
    old_file_relative = f"{old_relative}/owner.txt"
    config_before = '[tools]\npython = "3.14.0"\n'
    lock_before = 'lockfile_version = 5\n[tools.python]\nversion = "3.14.0"\n'
    config_after = '[tools]\npython = "3.14.2"\n'
    lock_after = 'lockfile_version = 5\n[tools.python]\nversion = "3.14.2"\n'
    _git_repo(
        tmp_path,
        {
            config_relative: config_before,
            lock_relative: lock_before,
            old_file_relative: "accepted old graph\n",
        },
    )
    config_dir = tmp_path / "unix/home/.config/mise"
    old_graph = config_dir / "locks/python/3.14.0"
    identity = old_graph.stat(follow_symlinks=False)
    scratch = tmp_path.with_name(tmp_path.name + "-scratch")
    scratch.mkdir()
    before = bulk.mise_tools._managed_config_files(config_dir)
    after = {
        Path("config.toml"): config_after.encode(),
        Path("mise.lock"): lock_after.encode(),
    }
    for relative, content in after.items():
        (scratch / relative).write_bytes(content)

    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])

    obsolete_receipt = (
        "locks/python/3.14.0",
        identity.st_dev,
        identity.st_ino,
        sidecars._graph_manifest(old_graph),
    )

    def publish_without_new_graph(
        _target,
        _source,
        _tools,
        *,
        obsolete_directories,
        **_kwargs,
    ):
        obsolete_directories.append(obsolete_receipt)
        return [], []

    monkeypatch.setattr(sidecars, "publish_sidecars", publish_without_new_graph)
    original_prune = sidecars.prune_obsolete_sidecars
    retired_receipts = []

    def capture_retirement_receipt(target, directories, *, retired_directories=None):
        retired_receipts.append(retired_directories)
        return original_prune(
            target, directories, retired_directories=retired_directories
        )

    monkeypatch.setattr(sidecars, "prune_obsolete_sidecars", capture_retirement_receipt)
    original_remove = sidecars._remove_tree_at

    def remove_then_signal(directory_fd, name, expected_identity):
        if replacement:
            old_graph.mkdir()
            (old_graph / "owner.txt").write_text("concurrent replacement\n")
        else:
            original_remove(directory_fd, name, expected_identity)
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(sidecars, "_remove_tree_at", remove_then_signal)
    row = {
        "name": "python",
        "source": "mise-tool",
        "location": config_relative,
        "owned_paths": [config_relative, lock_relative, old_file_relative],
        "status": "selected",
    }

    def publish(root, selected_row):
        bulk.mise_tools._publish_lock_changes(
            config_dir,
            scratch,
            before,
            after,
            {"python": "3.14.2"},
            selected_requests={"python": "3.14.2"},
            planned_scopes={""},
            repo_root=root,
            owned_paths=selected_row["owned_paths"],
            mutation_ledger=selected_row["_bulk_mutation_ledger"],
        )

    with pytest.raises(
        bulk.cancellation.CancellationRequested, match="SIGTERM"
    ) as cancellation_error:
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=publish)},
            lambda: None,
        )

    assert (config_dir / "config.toml").read_text() == config_before
    assert (config_dir / "mise.lock").read_text() == lock_before
    assert retired_receipts == [[obsolete_receipt]]
    if replacement:
        assert (old_graph / "owner.txt").read_text() == "concurrent replacement\n"
    else:
        assert (old_graph / "owner.txt").read_text() == "accepted old graph\n", getattr(
            cancellation_error.value, "__notes__", ()
        )


def test_sigterm_during_mise_fixup_restores_each_written_file(tmp_path, monkeypatch):
    registry = Path(__file__).resolve().parents[1] / bulk.fixups.REGISTRY_PATH
    schema = (
        Path(__file__).resolve().parents[1] / "schemas/deps_bulk_fixups.schema.json"
    )
    originals = {
        "unix/home/.config/mise/config.pc.toml": 'ollama = "0.40.18"\n',
        "tasks/hub/up": 'ollama_ver="0.40.18"\n',
        "unix/home/.config/mise/lib/pc_hub/config.py": 'OLLAMA_VERSION = "0.40.18"\n',
    }
    files = {
        **originals,
        bulk.fixups.REGISTRY_PATH.as_posix(): registry.read_text(encoding="utf-8"),
        "schemas/deps_bulk_fixups.schema.json": schema.read_text(encoding="utf-8"),
    }
    _git_repo(tmp_path, files)
    raced_path = tmp_path / "tasks/hub/up"
    original_replace = bulk.fixups.os.replace
    signalled = False

    def replace_then_signal(source, destination):
        nonlocal signalled
        result = original_replace(source, destination)
        if Path(destination) == raced_path and not signalled:
            signalled = True
            signal.raise_signal(signal.SIGTERM)
        return result

    monkeypatch.setattr(bulk.fixups.os, "replace", replace_then_signal)
    row = {
        "name": "ollama",
        "source": "mise-tool",
        "location": "unix/home/.config/mise/config.pc.toml",
        "environment": "pc",
        "old": "0.40.18",
        "new": "0.40.19",
        "status": "selected",
    }

    with pytest.raises(
        bulk.cancellation.CancellationRequested, match="cancelled during rollback"
    ):
        bulk.apply_group(
            tmp_path,
            [row],
            {"mise-tool": SimpleNamespace(apply=lambda *_args: None)},
            lambda: None,
        )

    assert signalled
    for relative_path, original in originals.items():
        assert (tmp_path / relative_path).read_text(encoding="utf-8") == original


def test_snapshot_binds_head_index_worktree_and_rejects_hidden_index_flags(tmp_path):
    _git_repo(tmp_path, {"input.txt": "source\n"})
    snapshot = bulk.snapshot_source(tmp_path)
    assert bulk.verify_snapshot(tmp_path, snapshot) == snapshot

    (tmp_path / "input.txt").write_text("changed\n")
    with pytest.raises(RuntimeError, match="source snapshot changed"):
        bulk.verify_snapshot(tmp_path, snapshot)
    (tmp_path / "input.txt").write_text("source\n")
    subprocess.run(
        ["git", "update-index", "--assume-unchanged", "input.txt"],
        cwd=tmp_path,
        check=True,
    )
    with pytest.raises(RuntimeError, match="hidden or non-normal index"):
        bulk.snapshot_source(tmp_path)


def test_new_worktree_allocates_distinct_date_prefixed_branches(tmp_path, monkeypatch):
    _git_repo(
        tmp_path,
        {
            "README": "base\n",
            "pyproject.toml": '[tool.uv]\nexclude-newer = "1 hour"\n',
        },
    )
    original_command = bulk.command
    created = []

    def run(root, *args, **kwargs):
        if args[:3] == ("mise", "run", "worktree:new"):
            assert kwargs["environment"]["DOTFILES_SKIP_HOST_TRUST"] == "1"
            assert kwargs["environment"]["UV_EXCLUDE_NEWER"] == "1 hour"
            slug = args[-1]
            target = tmp_path.parent / f"{slug}-checkout"
            subprocess.run(
                [
                    "git",
                    "worktree",
                    "add",
                    "-q",
                    "-b",
                    f"wt/{slug}",
                    str(target),
                    args[-2],
                ],
                cwd=tmp_path,
                check=True,
            )
            created.append((slug, target))
            return b""
        return original_command(root, *args, **kwargs)

    monkeypatch.setattr(bulk, "command", run)
    first = bulk.new_worktree(tmp_path, bulk.branch_identity(tmp_path)["head"])
    second = bulk.new_worktree(tmp_path, bulk.branch_identity(tmp_path)["head"])
    assert first != second
    assert len({slug for slug, _ in created}) == 2
    assert all(
        slug.startswith(f"deps-bulk-{bulk.date.today().isoformat()}-")
        for slug, _ in created
    )
    assert all(
        bulk.branch_identity(path)["head"] == bulk.branch_identity(tmp_path)["head"]
        for _, path in created
    )


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_new_worktree_does_not_retry_a_failed_setup_that_created_its_ref(
    tmp_path, monkeypatch, registered, cancelled
):
    _git_repo(tmp_path, {"README": "base\n"})
    original_command = bulk.command
    calls = []

    def run(root, *args, **kwargs):
        if args[:3] == ("mise", "run", "worktree:new"):
            slug = args[-1]
            calls.append(slug)
            allocation = (
                ["worktree", "add", "-qb", f"wt/{slug}", str(tmp_path.parent / slug)]
                if registered
                else ["branch", f"wt/{slug}"]
            )
            subprocess.run(["git", *allocation, args[-2]], cwd=tmp_path, check=True)
            if cancelled:
                raise InterruptedError("cancelled")
            raise subprocess.CalledProcessError(1, args)
        return original_command(root, *args, **kwargs)

    monkeypatch.setattr(bulk, "command", run)
    recorded = []
    base = bulk.branch_identity(tmp_path)["head"]
    with pytest.raises(
        InterruptedError if cancelled else subprocess.CalledProcessError
    ):
        bulk.new_worktree(tmp_path, base, lambda **updates: recorded.append(updates))
    assert len(calls) == 1
    expected = [{"branch": f"wt/{calls[0]}"}]
    if registered:
        expected.append({"phase": "created", "head": base})
    assert recorded == expected


def test_uv_bisection_keeps_required_resolver_closure_together():
    direct = dict(source="uv-package", name="root", required_group="closure-a")
    transitive = dict(source="uv-lock", name="leaf", required_group="closure-a")
    independent = dict(source="uv-package", name="other", required_group="closure-b")
    plain = dict(source="apt-pin", name="curl")

    left, right = bulk._bisect_units([direct, transitive, independent, plain])

    assert {id(row) for row in left} == {id(direct), id(transitive)}
    assert {id(row) for row in right} == {id(independent), id(plain)}
    assert bulk._bisect_units([direct, transitive]) is None


def test_uv_bisection_keeps_competing_resolver_closures_as_separate_trials():
    first = dict(source="uv-package", name="first", required_group="closure-a")
    first_child = dict(source="uv-lock", name="shared", required_group="closure-a")
    second = dict(source="uv-package", name="second", required_group="closure-b")
    second_child = dict(source="uv-lock", name="shared", required_group="closure-b")

    left, right = bulk._bisect_units([first, first_child, second, second_child])

    assert {id(row) for row in left} == {id(first), id(first_child)}
    assert {id(row) for row in right} == {id(second), id(second_child)}


def test_uv_split_verifies_each_trial_before_using_it_as_the_next_baseline(
    tmp_path, monkeypatch
):
    lock = tmp_path / "uv.lock"
    _git_repo(tmp_path, {"pyproject.toml": "[project]\n", "uv.lock": "base\n"})
    first = dict(
        name="first",
        source="uv-package",
        required_group="closure-a",
        status="selected",
    )
    first_child = dict(
        name="shared",
        source="uv-lock",
        required_group="closure-a",
        status="selected",
    )
    second = dict(
        name="second",
        source="uv-package",
        required_group="closure-b",
        status="selected",
    )
    second_child = dict(
        name="shared",
        source="uv-lock",
        required_group="closure-b",
        status="selected",
    )
    third = dict(
        name="third",
        source="uv-package",
        required_group="closure-c",
        status="selected",
    )
    third_child = dict(
        name="shared",
        source="uv-lock",
        required_group="closure-c",
        status="selected",
    )
    rows = [first, first_child, second, second_child, third, third_child]
    gate_trees: list[str] = []
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])

    def apply_uv(root, selected, *, mutation_ledger=None):
        groups = {row["required_group"] for row in selected}
        if len(groups) > 1:
            raise RuntimeError("conflicting resolver closures")
        value = {
            "closure-a": "first\n",
            "closure-b": "second\n",
            "closure-c": "third\n",
        }[next(iter(groups))]
        (root / "uv.lock").write_text(value, encoding="utf-8")
        bulk.command(root, "git", "add", "--", "uv.lock")
        if mutation_ledger is not None:
            mutation_ledger.record(root, {"pyproject.toml", "uv.lock"})

    def gate(root):
        value = lock.read_text(encoding="utf-8")
        gate_trees.append(value)
        if value in {"first\n", "second\n"}:
            raise subprocess.CalledProcessError(
                1,
                ["mise", "run", "gate:slot", "--", "hk", "check", "--all"],
            )

    monkeypatch.setattr(bulk.other_sources, "apply_group", apply_uv)
    monkeypatch.setattr(bulk, "gates", gate)

    bulk.apply_group(tmp_path, rows, {}, lambda: None)

    assert [row["status"] for row in rows] == [
        "dropped",
        "dropped",
        "dropped",
        "dropped",
        "applied",
        "applied",
    ]
    assert lock.read_text(encoding="utf-8") == "third\n"
    assert gate_trees == [
        "base\n",
        "first\n",
        "base\n",
        "base\n",
        "second\n",
        "base\n",
        "third\n",
    ]


def test_apply_discovery_uses_a_private_checkout_of_the_planned_commit(
    tmp_path, monkeypatch
):
    _git_repo(tmp_path, {".gitignore": ".planning/\n", "source.txt": "committed\n"})
    base = bulk.branch_identity(tmp_path)["head"]
    roots = []

    def discover(root):
        roots.append(root.resolve())
        assert bulk.branch_identity(root)["head"] == base
        assert not bulk.modified(root)[0] and not bulk.modified(root)[1]
        return []

    planned_roots = []

    def plan(root, candidates, *args):
        planned_roots.append(root.resolve())
        assert bulk.branch_identity(root)["head"] == base
        return []

    monkeypatch.setattr(
        bulk.mise_tools,
        "discover",
        discover,
    )
    monkeypatch.setattr(bulk.other_sources, "discover", lambda root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda root: [])
    monkeypatch.setattr(bulk.policy, "plan", plan)
    args = SimpleNamespace(
        apply=True,
        only=[],
        exclude=[],
        include_majors=False,
        include_held=False,
    )

    assert bulk.execute(tmp_path, args) == 0
    assert roots and roots[0] != tmp_path.resolve()
    assert planned_roots == roots


def test_gate_cannot_change_the_staged_tree_after_it_was_tested(tmp_path, monkeypatch):
    pin = tmp_path / "pin.txt"
    _git_repo(tmp_path, {pin.name: "base\n"})
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])
    gate_calls = 0

    def gate(root):
        nonlocal gate_calls
        gate_calls += 1
        if gate_calls == 1:
            pin.write_text("gate changed staged input\n")
            subprocess.run(["git", "add", "--", pin.name], cwd=root, check=True)

    monkeypatch.setattr(bulk, "gates", gate)
    row = dict(name="demo", source="fixture", location=pin.name, status="selected")
    phases = []
    with pytest.raises(RuntimeError, match=r"rollback preserved paths.*pin\.txt"):
        bulk.apply_group(
            tmp_path,
            [row],
            {
                "fixture": SimpleNamespace(
                    apply=lambda root, selected: pin.write_text("candidate\n")
                )
            },
            lambda: None,
            progress=lambda **updates: phases.append(updates),
        )

    assert row["status"] == "selected"
    assert pin.read_text() == "gate changed staged input\n"
    assert (
        subprocess.run(
            ["git", "show", f":{pin.name}"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        == "gate changed staged input\n"
    )
    assert gate_calls == 1
    assert phases[0]["phase"] == "verifying"
    assert phases[-1]["phase"] == "verifying"


@pytest.mark.parametrize("body_failure", [False, True])
def test_commit_hook_failure_leaves_a_durable_exact_retry_point(
    tmp_path, monkeypatch, body_failure
):
    _git_repo(tmp_path, {"pin.txt": "base\n"})
    base = bulk.branch_identity(tmp_path)["head"]
    target = tmp_path / ".planning" / "retry-target"

    def allocate(root, requested_base, _record):
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                "-q",
                "-b",
                "wt/deps-bulk-test",
                str(target),
                requested_base,
            ],
            cwd=root,
            check=True,
        )
        return target

    monkeypatch.setattr(bulk, "new_worktree", allocate)
    monkeypatch.setattr(bulk.fixups, "preflight", lambda *args: None)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])
    monkeypatch.setattr(bulk, "gates", lambda *args: None)
    monkeypatch.setattr(bulk, "pr_body", lambda *args: "review\n")
    original_command = bulk.command

    def fail_commit(root, *args, **kwargs):
        if args[:2] == ("git", "commit"):
            raise subprocess.CalledProcessError(1, args)
        return original_command(root, *args, **kwargs)

    monkeypatch.setattr(bulk, "command", fail_commit)
    row = dict(
        name="demo",
        source="fixture",
        old="1",
        new="2",
        location="pin.txt",
        status="selected",
    )
    rows = [row]
    summary = tmp_path / "summary.json"
    if body_failure:
        (tmp_path / "pr-body.md.tmp").mkdir()
    state = {"phase": "discovery", "base": base, "gate": "not-run", "ship": "not-run"}

    with pytest.raises(
        IsADirectoryError if body_failure else subprocess.CalledProcessError
    ):
        bulk.apply_selected(
            tmp_path,
            None,
            base,
            rows,
            rows,
            {
                "fixture": SimpleNamespace(
                    apply=lambda root, row: (root / "pin.txt").write_text("new\n")
                )
            },
            tmp_path,
            summary,
            bulk.policy.timestamp(),
            state,
        )

    report = json.loads(summary.read_text())
    execution = report["execution"]
    if body_failure:
        assert execution["phase"] == "applying"
        assert not (tmp_path / "pr-body.md").exists()
        return
    assert execution["phase"] == "pending-commit"
    assert execution["branch"] == "wt/deps-bulk-test"
    assert execution["head"] == base
    assert (
        execution["index_tree"]
        == original_command(target, "git", "write-tree", capture=True).decode().strip()
    )


def test_command_resolves_mise_config_from_command_worktree(tmp_path, monkeypatch):
    captured = {}

    def run(*args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess([], 0, stdout=b"ok", stderr=b"")

    monkeypatch.setenv("MISE_CONFIG_DIR", "/stale/source/config")
    monkeypatch.setattr(bulk.cancellation, "run", run)
    assert (
        bulk.command(tmp_path, "mise", "run", "doctor:project", capture=True) == b"ok"
    )
    assert captured["cwd"] == tmp_path
    assert "MISE_CONFIG_DIR" not in captured["env"]


def test_pr_body_handles_missing_release_url(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools": []}\n')
    body = bulk.pr_body(
        tmp_path,
        [
            {
                "name": "apt:curl",
                "old": "8.5.0",
                "new": "8.6.0",
                "url": None,
                "status": "applied",
            }
        ],
    )
    assert "apt:curl 8.5.0 → 8.6.0 (release link unavailable)" in body


def test_pr_body_lists_each_applied_ubuntu_pin(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools": []}\n')
    members = [
        dict(name=name, old="1.0", new="1.1", url=f"https://packages.ubuntu.com/{name}")
        for name in ("curl", "git")
    ]
    body = bulk.pr_body(
        tmp_path, [dict(name="apt:ubuntu", status="applied", members=members)]
    )
    for member in members:
        assert (
            f"{member['name']} 1.0 → 1.1 (version-specific notes unavailable, package reference <{member['url']}>)"
            in body
        )


def test_versioned_release_records_and_unlinked_group_members(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[]}')
    row = dict(
        name="group",
        status="applied",
        url="https://github.com/jdx/mise/releases",
        members=[
            dict(
                name="sample",
                old="1.1",
                new="1.2",
                url="https://pypi.org/project/sample/",
            ),
            dict(name="empty", old="2", new="3"),
        ],
    )
    body = bulk.pr_body(tmp_path, [row])
    assert "sample 1.1 → 1.2 (<https://pypi.org/project/sample/1.2/>)" in body
    assert "empty 2 → 3 (release link unavailable)" in body


def test_gates_sync_the_trial_environment_first(tmp_path, monkeypatch):
    (tmp_path / "uv.lock").write_text("version = 1")
    calls = []
    monkeypatch.setattr(
        bulk, "command", lambda root, *args, **kwargs: calls.append((args, kwargs))
    )
    bulk.gates(tmp_path)
    assert calls[0][0] == ("mise", "run", "gate:slot", "--", "mise", "deps", "uv")
    assert calls[0][1]["environment"]["UV_PROJECT_ENVIRONMENT"] == str(
        tmp_path / ".venv"
    )
    assert calls[0][1]["environment"]["UV_CONFIG_FILE"] == "/dev/null"
    assert calls[0][1]["environment"]["UV_NO_CONFIG"] == "1"
    assert calls[1][1]["environment"]["UV_PROJECT_ENVIRONMENT"] == str(
        tmp_path / ".venv"
    )
    assert [args for args, _ in calls[1:]] == [
        ("mise", "run", "gate:slot", "--", "hk", "check", "--all"),
        ("mise", "run", "gate:slot", "--", "mise", "doctor", "project"),
    ]


def test_command_removes_inherited_uv_redirects_for_scoped_environment(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("UV_WORKING_DIR", "/outside/project")
    monkeypatch.setenv("UV_ENV_FILE", "/outside/uv.env")
    monkeypatch.setenv("UV_PYTHON", "/outside/python")
    monkeypatch.setenv("UV_INDEX_URL", "https://index.invalid/simple")
    observed = {}

    def run(*_args, env, **_kwargs):
        observed.update(env)
        return subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(bulk.cancellation, "run", run)
    bulk.command(
        tmp_path,
        "mise",
        "deps",
        "uv",
        capture=True,
        environment=bulk._gate_environment(tmp_path),
    )

    assert "UV_WORKING_DIR" not in observed
    assert "UV_ENV_FILE" not in observed
    assert "UV_PYTHON" not in observed
    assert observed["UV_INDEX_URL"] == "https://index.invalid/simple"
    assert observed["UV_PROJECT"] == str(tmp_path.resolve())
    assert observed["UV_PROJECT_ENVIRONMENT"] == str(tmp_path.resolve() / ".venv")


def test_artifact_parent_rejects_linked_planning_directory(tmp_path):
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / ".planning").symlink_to(outside, target_is_directory=True)

    with pytest.raises(RuntimeError, match="refusing linked or non-directory"):
        bulk._artifact_parent(root)

    assert list(outside.iterdir()) == []


def test_worktree_post_hook_clears_uv_redirects_for_initial_sync(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "captured.txt"
    mise = bin_dir / "mise"
    mise.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "${UV_WORKING_DIR-unset}" "${UV_ENV_FILE-unset}" '
        '"${UV_PYTHON-unset}" "${UV_PROJECT-unset}" '
        '"${UV_PROJECT_ENVIRONMENT-unset}" "${UV_EXCLUDE_NEWER-unset}" > "${CAPTURE}"\n',
        encoding="utf-8",
    )
    mise.chmod(0o755)
    environment = os.environ.copy()
    environment.update(
        PATH=f"{bin_dir}{os.pathsep}{environment['PATH']}",
        CAPTURE=str(capture),
        DOTFILES_BULK_UV_SCOPE="1",
        DOTFILES_SKIP_HOST_TRUST="1",
        UV_WORKING_DIR="/outside/project",
        UV_ENV_FILE="/outside/uv.env",
        UV_PYTHON="/outside/python",
        UV_EXCLUDE_NEWER="1 hour",
    )

    subprocess.run(
        ["bash", str(Path(__file__).resolve().parents[1] / "tasks/worktree/new-post")],
        cwd=tmp_path,
        env=environment,
        check=True,
        stdin=subprocess.DEVNULL,
    )

    assert capture.read_text(encoding="utf-8").splitlines() == [
        "unset",
        "unset",
        "unset",
        str(tmp_path),
        str(tmp_path / ".venv"),
        "1 hour",
    ]


def test_worktree_post_hook_preserves_uv_environment_for_ordinary_worktrees(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("DOTFILES_BULK_UV_SCOPE", raising=False)
    monkeypatch.setenv("UV_PROJECT", "/outside/project-root")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "/outside/venv")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "captured.txt"
    mise = bin_dir / "mise"
    mise.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "${UV_WORKING_DIR-unset}" "${UV_ENV_FILE-unset}" '
        '"${UV_PYTHON-unset}" "${UV_PROJECT-unset}" '
        '"${UV_PROJECT_ENVIRONMENT-unset}" > "${CAPTURE}"\n',
        encoding="utf-8",
    )
    mise.chmod(0o755)
    environment = os.environ.copy()
    environment.update(
        PATH=f"{bin_dir}{os.pathsep}{environment['PATH']}",
        CAPTURE=str(capture),
        DOTFILES_SKIP_HOST_TRUST="1",
        UV_WORKING_DIR="/outside/project",
        UV_ENV_FILE="/outside/uv.env",
        UV_PYTHON="/outside/python",
    )

    subprocess.run(
        ["bash", str(Path(__file__).resolve().parents[1] / "tasks/worktree/new-post")],
        cwd=tmp_path,
        env=environment,
        check=True,
        stdin=subprocess.DEVNULL,
    )

    assert capture.read_text(encoding="utf-8").splitlines() == [
        "/outside/project",
        "/outside/uv.env",
        "/outside/python",
        "/outside/project-root",
        "/outside/venv",
    ]


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("resolution failed: no matching distribution", subprocess.CalledProcessError),
        (
            "temporary failure resolving pypi.org",
            bulk.other_sources.ResolverInfrastructureError,
        ),
    ],
)
def test_gates_classifies_uv_sync_failure_for_baseline_verification(
    tmp_path, monkeypatch, stderr, expected
):
    (tmp_path / "uv.lock").write_text("version = 1")
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", lambda _root: None)

    def fail_sync(root, *args, **kwargs):
        raise subprocess.CalledProcessError(1, args, stderr=stderr.encode(), output=b"")

    monkeypatch.setattr(bulk, "command", fail_sync)
    with pytest.raises(expected):
        bulk.gates(tmp_path)


def test_gates_classifies_private_sync_stderr_from_real_command_wrapper(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / "uv.lock").write_text("version = 1")
    marker = "not" + "-a-real-sync-secret"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_mise = bin_dir / "mise"
    fake_mise.write_text(
        "#!" + sys.executable + "\n"
        "import sys\n"
        "print('temporary failure resolving pypi.org "
        + marker
        + "', file=sys.stderr)\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", lambda _root: None)

    with pytest.raises(bulk.other_sources.ResolverInfrastructureError) as error:
        bulk.gates(tmp_path)

    out, err = capsys.readouterr()
    assert marker not in str(error.value) + out + err
    assert "Cannot synchronize the verification environment" in str(error.value)
    assert out + err == ""


@pytest.mark.parametrize("exit_code", [1, 73])
def test_candidate_uv_sync_failure_or_gate_slot_refusal(
    tmp_path, monkeypatch, exit_code
):
    root = tmp_path / "repo"
    _git_repo(root, {"version.txt": "1.0\n", "uv.lock": "version = 1\n"})
    row = {
        "name": "example",
        "source": "test-adapter",
        "status": "candidate",
        "location": "version.txt",
        "old": "1.0",
        "new": "2.0",
    }
    sync_calls = []
    original_command = bulk.command

    def command(repo, *args, **kwargs):
        if args[:3] == ("mise", "run", "gate:slot"):
            sync_calls.append(args)
            if len(sync_calls) == 1:
                raise subprocess.CalledProcessError(
                    exit_code, args, stderr=b"trial command failed"
                )
            return b""
        return original_command(repo, *args, **kwargs)

    monkeypatch.setattr(bulk, "command", command)
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", lambda _root: None)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])

    def apply(_repo, _row):
        (root / "version.txt").write_text("2.0\n")
        original_command(root, "git", "add", "--", "version.txt")

    failure = (
        pytest.raises(bulk.other_sources.ResolverInfrastructureError)
        if exit_code == 73
        else nullcontext()
    )
    with failure:
        bulk.apply_group(
            root, [row], {"test-adapter": SimpleNamespace(apply=apply)}, lambda: None
        )
    if exit_code == 73:
        assert len(sync_calls) == 1
        assert row["status"] != "dropped"
    else:
        assert len(sync_calls) >= 2
        assert row["status"] == "dropped"
    assert (root / "version.txt").read_text() == "1.0\n"


@pytest.mark.parametrize(
    ("diagnostic", "infrastructure"),
    [
        ("No solution: failed to resolve hostname-tools==3.0", False),
        ("Failed to download distribution due to network timeout", True),
        (
            "Caused by: HTTP status server error (503 Service Unavailable) "
            "for url (https://pypi.org/simple/tool)",
            True,
        ),
        ("failed to initialize cache: Permission denied (os error 13)", True),
    ],
)
def test_real_sync_wrapper_distinguishes_candidate_conflict_from_outage(
    tmp_path, monkeypatch, capsys, diagnostic, infrastructure
):
    root = tmp_path / "repo"
    _git_repo(root, {"first.txt": "1\n", "second.txt": "1\n", "uv.lock": "base\n"})
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter = tmp_path / "sync-count"
    fake_mise = bin_dir / "mise"
    fake_mise.write_text(
        "#!" + sys.executable + "\n"
        "from pathlib import Path\n"
        "import os, sys\n"
        "args = sys.argv[1:]\n"
        "if args[-3:] == ['mise', 'deps', 'uv']:\n"
        " count_path = Path(os.environ['SYNC_COUNTER'])\n"
        " count = int(count_path.read_text() or '0') if count_path.exists() else 0\n"
        " count_path.write_text(str(count + 1))\n"
        " if count == 0:\n"
        "  print(os.environ['SYNC_DIAGNOSTIC'], file=sys.stderr)\n"
        "  raise SystemExit(1)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    fake_mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("SYNC_COUNTER", str(counter))
    monkeypatch.setenv("SYNC_DIAGNOSTIC", diagnostic)
    monkeypatch.setattr(bulk.fixups, "host_mise_floor_preflight", lambda _root: None)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    rows = [
        {
            "name": name,
            "source": "test-adapter",
            "status": "candidate",
            "location": f"{name}.txt",
            "old": "1",
            "new": "2",
        }
        for name in ("first", "second")
    ]

    def apply(repo, row):
        (repo / row["location"]).write_text("2\n", encoding="utf-8")
        bulk.command(repo, "git", "add", "--", row["location"])

    if infrastructure:
        expected_error = (
            bulk.other_sources.ResolverFilesystemError
            if bulk.other_sources._resolver_filesystem_failure(diagnostic)
            else bulk.other_sources.ResolverInfrastructureError
        )
        with pytest.raises(expected_error):
            bulk.apply_group(
                root,
                rows,
                {"test-adapter": SimpleNamespace(apply=apply)},
                lambda: None,
            )
        assert [row["status"] for row in rows] == ["candidate", "candidate"]
        assert counter.read_text() == "1"
    else:
        bulk.apply_group(
            root,
            rows,
            {"test-adapter": SimpleNamespace(apply=apply)},
            lambda: None,
        )
        assert [row["status"] for row in rows] == ["applied", "applied"]
        assert counter.read_text() == "3"
    out, err = capsys.readouterr()
    assert diagnostic not in out + err
    assert out + err == ""


def test_verification_gate_captures_and_sanitizes_filesystem_failure(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    diagnostic = (
        f"OSError: [Errno 28] No space left on device: '{tmp_path / 'private-cache'}'"
    )
    fake_mise = bin_dir / "mise"
    fake_script = (
        "#!"
        + sys.executable
        + "\n"
        + "import sys\n"
        + "args = sys.argv[1:]\n"
        + "if args[-3:] == ['hk', 'check', '--all']:\n"
        + f" print({diagnostic!r})\n"
        + " print('short summary info: test completed with warning')\n" * 10000
        + " raise SystemExit(1)\n"
        + "raise SystemExit(0)\n"
    )
    fake_mise.write_text(fake_script, encoding="utf-8")
    fake_mise.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    with pytest.raises(subprocess.CalledProcessError) as error:
        bulk.gates(root)

    assert error.value.stdout
    assert len(error.value.stdout) <= bulk._GATE_DIAGNOSTIC_LIMIT
    assert diagnostic.encode() not in error.value.stdout
    assert bulk._infrastructure_error(error.value)
    assert bulk._error_code(error.value) == "ERR_IO_FAILURE"
    assert diagnostic not in bulk._failure_reason(root, error.value)
    assert str(tmp_path) not in bulk._failure_reason(root, error.value)


@pytest.mark.parametrize(
    "fragment", [None, "unix/home/.config/mise/conf.d/runtime.toml"]
)
def test_row_owned_paths_survives_malformed_trial_lock_and_registry(tmp_path, fragment):
    config_dir = tmp_path / "unix/home/.config/mise"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[tools]\nexample = "1.0.0"\n')
    (config_dir / "mise.lock").write_text("[tools\nmalformed")
    registry = tmp_path / bulk.fixups.REGISTRY_PATH
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("{malformed")

    owned = bulk._row_owned_paths(
        tmp_path,
        {
            "name": "example",
            "source": "mise-tool",
            "owned_paths": ["unix/home/.config/mise/locks/example/new/file"],
            "location": fragment,
        },
    )

    assert ("unix/home/.config/mise/config.toml" in owned) == (fragment is None)
    if fragment:
        assert fragment in owned
    assert "unix/home/.config/mise/locks/example/new/file" in owned


@pytest.mark.parametrize("sync_uv", [True, False])
def test_gates_check_post_pin_floor_before_gate_command(tmp_path, monkeypatch, sync_uv):
    if sync_uv:
        (tmp_path / "uv.lock").touch()
    events = []
    monkeypatch.setattr(
        bulk.fixups,
        "host_mise_floor_preflight",
        lambda root: events.append(("floor", root)),
    )
    monkeypatch.setattr(
        bulk, "command", lambda root, *args, **kwargs: events.append((args, kwargs))
    )
    bulk.gates(tmp_path)
    floor = ("floor", tmp_path.resolve())
    assert events[0] == floor
    calls = events[2::2]
    assert len(calls) == (3 if sync_uv else 2)
    assert events[1::2] == [floor] * len(calls)
    for args, kwargs in calls:
        assert args[:3] == ("mise", "run", "gate:slot")
        assert kwargs["environment"] == bulk._gate_environment(tmp_path)


@pytest.mark.parametrize("task", [("pr:ship-gates",), ("pr:ship", "--title", "test")])
def test_final_shipping_gate_checks_floor_and_scopes_uv(tmp_path, monkeypatch, task):
    checked = []
    calls = []
    monkeypatch.setattr(
        bulk.fixups, "host_mise_floor_preflight", lambda root: checked.append(root)
    )
    monkeypatch.setattr(
        bulk,
        "command",
        lambda root, *args, **kwargs: calls.append((root, args, kwargs)),
    )

    bulk._run_shipping_gate(tmp_path, *task)

    assert checked == [tmp_path.resolve()]
    assert calls == [
        (
            tmp_path,
            ("mise", "run", "gate:slot", "--", "mise", "run", *task),
            {"environment": bulk._gate_environment(tmp_path)},
        )
    ]


def test_gate_environment_reuses_exact_head_input_checks(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        bulk.local_gate_receipt,
        "validate_mutable_hk_inputs",
        lambda env, root: seen.append(("hk", dict(env), root)),
    )
    monkeypatch.setattr(
        bulk.local_gate_receipt,
        "validate_hk_plan",
        lambda env, root: seen.append(("plan", dict(env), root)),
    )
    monkeypatch.setattr(
        bulk.os,
        "environ",
        {
            "KEEP": "yes",
            "DOTFILES_DOCTOR_SCOPE": "repo",
            "PYTEST_ADDOPTS": "-k filtered",
            "PYTEST_PLUGINS": "override",
        },
    )
    monkeypatch.setattr(
        bulk.local_gate_receipt,
        "gate_input_environment",
        REAL_GATE_INPUT_ENVIRONMENT,
    )

    environment = bulk._gate_environment(tmp_path)

    assert "KEEP" not in environment
    assert environment["PYTEST_ADDOPTS"] is None
    assert environment["PYTEST_PLUGINS"] is None
    assert environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] is None
    assert environment["UV_PROJECT_ENVIRONMENT"] == str(tmp_path.resolve() / ".venv")
    assert [item[0] for item in seen] == ["hk", "plan"]
    assert all(item[1] == {"KEEP": "yes"} for item in seen)
    assert all(item[2] == tmp_path.resolve() for item in seen)


def test_gate_overrides_remove_raw_pytest_ci_hk_and_mise_git_inputs(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k filtered")
    monkeypatch.setenv("PYTEST_PLUGINS", "site_plugin")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "0")
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("CI_SITE_RUNNER", "enabled")
    monkeypatch.setenv("DOTFILES_CI_OVERRIDE", "enabled")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("HK_SITE_OVERRIDE", "skip")
    monkeypatch.setenv("MISE_PROJECT_ROOT", "/tmp/untrusted")
    monkeypatch.setenv("GIT_DIR", "/tmp/untrusted/.git")
    child_environments = []
    monkeypatch.setattr(
        bulk.cancellation,
        "run",
        lambda _args, **kwargs: (
            child_environments.append(kwargs["env"])
            or subprocess.CompletedProcess(_args, 0, stdout=b"")
        ),
    )

    bulk.command(tmp_path, "true", environment=bulk._gate_environment(tmp_path))

    child = child_environments[0]
    for name in (
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        "CI",
        "CI_SITE_RUNNER",
        "DOTFILES_CI_OVERRIDE",
        "GITHUB_ACTIONS",
        "HK_SITE_OVERRIDE",
        "MISE_PROJECT_ROOT",
        "GIT_DIR",
    ):
        assert name not in child
    assert child["DOTFILES_DOCTOR_SCOPE"] == "repo"
    assert child["UV_PROJECT_ENVIRONMENT"] == str(tmp_path.resolve() / ".venv")


def test_trial_gate_input_refusal_precedes_uv_sync(tmp_path, monkeypatch):
    (tmp_path / "uv.lock").touch()
    events = []

    def reject_inputs(root):
        events.append(("input", root))
        raise SystemExit("filtered pytest inputs")

    monkeypatch.setattr(
        bulk.local_gate_receipt, "gate_input_environment", reject_inputs
    )
    monkeypatch.setattr(
        bulk, "command", lambda *_args, **_kwargs: events.append(("command", None))
    )

    with pytest.raises(
        bulk.other_sources.ResolverInfrastructureError,
        match="filtered pytest inputs",
    ):
        bulk.gates(tmp_path)

    assert events == [("input", tmp_path.resolve())]


def test_execute_stops_before_discovery_when_host_is_below_floor(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        bulk.fixups,
        "host_mise_floor_preflight",
        lambda root: (_ for _ in ()).throw(
            RuntimeError("Run `mise self-update 2026.12.1` before deps:bulk.")
        ),
    )
    monkeypatch.setattr(
        bulk.mise_tools,
        "discover",
        lambda _root: pytest.fail("discovery ran before the host-floor check"),
    )
    args = SimpleNamespace(
        apply=False,
        only=[],
        exclude=[],
        include_majors=False,
        include_held=False,
    )
    assert bulk.execute(tmp_path, args) == 2
    assert "mise self-update 2026.12.1" in capsys.readouterr().err


@pytest.mark.parametrize("capture", [False, True])
def test_child_diagnostic_is_sanitized_before_display(tmp_path, capsys, capture):
    import sys

    secret = "example" + "-private-value"
    code = "import sys; print('token=' + sys.argv[1], file=sys.stderr)"
    bulk.command(tmp_path, sys.executable, "-c", code, secret, capture=capture)
    out, err = capsys.readouterr()
    assert secret not in out + err
    assert out + err == ""


@pytest.mark.parametrize(
    ("capture", "stream"),
    [(False, "stdout"), (False, "stderr"), (True, "stderr")],
)
def test_child_diagnostics_are_suppressed(tmp_path, capsys, capture, stream):
    import sys

    nonce = "not" + "-a-real-nonce"
    response = "not" + "-a-real-response"
    second_response = "not" + "-a-real-second-response"
    diagnostic = (
        'Authorization: Digest username="fixture", nonce="'
        + nonce
        + '", response="'
        + response
        + '"\ncontinuation '
        + response
        + '\nAuthorization: Digest username="second", response="'
        + second_response
        + '"'
    )
    code = (
        "import sys; print(sys.argv[1], "
        "file=sys.stderr if sys.argv[2] == 'stderr' else sys.stdout)"
    )
    bulk.command(
        tmp_path, sys.executable, "-c", code, diagnostic, stream, capture=capture
    )
    out, err = capsys.readouterr()
    assert nonce not in out + err
    assert response not in out + err
    assert second_response not in out + err
    assert out + err == ""


def test_authorization_header_tail_is_redacted_in_summary_and_pr_body(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[]}')
    nonce = "not" + "-a-real-nonce"
    response = "not" + "-a-real-response"
    row = {
        "name": "tool",
        "source": "mise-tool",
        "old": "1",
        "new": "2",
        "status": "failed",
        "reason": (
            "HTTPError diagnostic: b\"headers=(('Authorization', "
            "'Digest nonce=" + nonce + ", response=" + response + "'),)\\r\\n\""
        ),
    }
    summary = bulk.policy.write_summary(
        tmp_path / "summary.json", [row], "20261202T120000.000000001-0600"
    )
    body = bulk.pr_body(tmp_path, [row])
    assert nonce not in (json.dumps(summary) + body)
    assert response not in (json.dumps(summary) + body)
    assert "[diagnostic omitted]" in json.dumps(summary) + body


def test_pr_body_renders_null_versions_on_dropped_scoped_row(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[]}')
    body = bulk.pr_body(
        tmp_path,
        [
            {
                "name": "applied-tool",
                "source": "uv-lock",
                "old": "1.0",
                "new": "1.1",
                "status": "applied",
            },
            {
                "name": "uv-package:blocked",
                "source": "uv-lock",
                "old": None,
                "new": None,
                "status": "dropped",
                "reason": "Incompatible scoped resolver target.",
            },
        ],
    )
    assert "applied-tool 1.0 → 1.1" in body
    assert "uv-package:blocked (not reported) → (not reported)" in body


def test_generic_release_index_uses_verified_tag(monkeypatch):
    url = "https://github.com/org/tool/releases"

    def release(path):
        if path.endswith("/v1.2"):
            return {"tag_name": "v1.2", "html_url": url + "/tag/v1.2"}
        raise subprocess.CalledProcessError(1, ["gh"])

    monkeypatch.setattr(bulk.pins, "gh", release)
    assert bulk.release_reference({"url": url, "new": "1.2"}) == f"(<{url}/tag/v1.2>)"
    assert "notes unavailable" in bulk.release_reference({"url": url, "new": "2.0"})


@pytest.mark.parametrize(
    "suffix", ["releases/tag/v1", "compare/v0...v1", "commit/deadbee"]
)
def test_release_link_must_identify_the_selected_target(suffix):
    result = bulk.release_reference(
        {"url": "https://github.com/org/tool/" + suffix, "new": "2"}
    )
    assert "notes unavailable" in result


@pytest.mark.parametrize(
    "payload", [b'{"items":null}', b'{"items":[{"releases":null}]}']
)
def test_pr_body_uses_each_uv_target_when_release_delta_is_malformed(
    tmp_path, monkeypatch, payload
):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[{"id":"tool"}]}')
    monkeypatch.setattr(bulk, "command", lambda *args, **kwargs: payload)
    row = dict(
        name="tool",
        source="uv-lock",
        old="1",
        new="2, 3",
        status="applied",
        url="https://pypi.org/project/tool/",
        version_records_old=[
            dict(marker=k, version="1", source_id="pypi") for k in ("a", "b")
        ],
        version_records_new=[
            dict(marker=k, version=v, source_id="pypi")
            for k, v in (("a", "2"), ("b", "3"))
        ],
    )
    body = bulk.pr_body(tmp_path, [row])
    for version in ("2", "3"):
        assert (
            f"tool 1 → {version} (<https://pypi.org/project/tool/{version}/>)" in body
        )


def test_singleton_gate_rejects_a_modified_baseline(tmp_path, monkeypatch):
    _git_repo(tmp_path, {"pin.txt": "base\n"})
    pin = tmp_path / "pin.txt"

    def gate(root):
        if pin.read_text() == "candidate":
            raise subprocess.CalledProcessError(1, ["hk", "check"])
        pin.write_text("modified baseline")
        bulk.command(root, "git", "add", "--", "pin.txt")

    monkeypatch.setattr(bulk, "gates", gate)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *args, **_kwargs: [])
    row = dict(name="tool", source="fixture", location="pin.txt", status="selected")
    with pytest.raises(RuntimeError, match="staged dependency tree"):
        bulk.apply_group(
            tmp_path,
            [row],
            {
                "fixture": SimpleNamespace(
                    apply=lambda *args: pin.write_text("candidate")
                )
            },
            lambda: None,
        )
    assert row["status"] == "selected"


def test_pr_body_prefers_release_delta_for_selected_version(tmp_path, monkeypatch):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[{"id":"mise"}]}')
    releases = b'{"items":[{"releases":[{"version":"2","url":"https://github.com/jdx/mise/releases/tag/v2"}]}]}'
    monkeypatch.setattr(bulk, "command", lambda *args, **kwargs: releases)
    row = dict(
        name="mise",
        old="1",
        new="2",
        status="applied",
        url="https://github.com/jdx/mise/releases",
    )
    assert "(<https://github.com/jdx/mise/releases/tag/v2>)" in bulk.pr_body(
        tmp_path, [row]
    )


def test_dropped_group_reports_members_without_private_diagnostics(tmp_path):
    tools = tmp_path / "unix/home/.config/mise/assets/release-review-tools.json"
    tools.parent.mkdir(parents=True)
    tools.write_text('{"tools":[]}')
    private = "not" + "-a-real-one"
    row = dict(
        name="apt:ubuntu",
        status="dropped",
        reason=f"resolver refused https://user:{private}@example.org/index",
        members=[
            dict(name="curl", old="1", new="2"),
            dict(name="git", old="3", new="4"),
        ],
    )
    body = bulk.pr_body(tmp_path, [row])
    assert private not in body
    assert "curl 1 → 2" in body and "git 3 → 4" in body


def test_incomplete_source_stops_apply_before_branch_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bulk, "_immutable_source_checkout", lambda root, base, output: nullcontext(root)
    )
    monkeypatch.setattr(
        bulk, "snapshot_source", lambda root: {"status": b"", "head": "ab" * 20}
    )
    monkeypatch.setattr(
        bulk,
        "command",
        lambda root, *args, **kwargs: b"" if "status" in args else b"ab" * 20,
    )
    rows = [
        dict(
            name="toy", source="fixture", status="selected", reason="", old="1", new="2"
        ),
        dict(
            name="inventory",
            source="fixture",
            status="error",
            reason="source unavailable",
        ),
    ]
    monkeypatch.setattr(bulk.mise_tools, "discover", lambda root: rows)
    monkeypatch.setattr(bulk.other_sources, "discover", lambda root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda root: [])
    monkeypatch.setattr(bulk.policy, "plan", lambda root, rows, *args: rows)
    monkeypatch.setattr(
        bulk, "apply_selected", lambda *args: pytest.fail("started an incomplete apply")
    )
    args = SimpleNamespace(
        apply=True, only=[], exclude=[], include_majors=False, include_held=False
    )
    assert bulk.execute(tmp_path, args) == 2


@pytest.mark.parametrize(
    "args", [["--ship"], ["--apply", "--dry-run"], ["--apply", "--only", ","]]
)
def test_conflicting_modes_exit_before_discovery(args):
    with pytest.raises(SystemExit) as error:
        bulk.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize("selected", [False, True])
def test_empty_or_dropped_apply_never_commits_or_ships(tmp_path, monkeypatch, selected):
    _git_repo(tmp_path, {".gitignore": ".planning/\n"})
    head = bulk.branch_identity(tmp_path)["head"]
    candidate = dict(
        name="toy", source="fixture", old="1", new="2", status="selected", reason=""
    )
    monkeypatch.setattr(
        bulk.mise_tools, "discover", lambda root: [candidate] if selected else []
    )
    monkeypatch.setattr(bulk.other_sources, "discover", lambda root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda root: [])
    monkeypatch.setattr(bulk.policy, "plan", lambda root, rows, *args: rows)
    monkeypatch.setattr(bulk.fixups, "preflight", lambda root, rows: None)
    target = tmp_path / ".planning" / "target"

    def allocate(root, base, _record):
        assert selected and base == head
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                "-q",
                "-b",
                "wt/deps-bulk-test",
                str(target),
                base,
            ],
            cwd=root,
            check=True,
        )
        return target

    monkeypatch.setattr(bulk, "new_worktree", allocate)

    def drop(target, rows, adapters, save, progress=None):
        rows[0].update(status="dropped", reason="fixture verification failure")
        save()

    monkeypatch.setattr(bulk, "apply_group", drop)
    monkeypatch.setattr(bulk, "pr_body", lambda target, rows: "Dropped toy\n")
    args = SimpleNamespace(
        apply=True,
        ship=True,
        only=[],
        exclude=[],
        include_majors=False,
        include_held=False,
    )
    assert bulk.execute(tmp_path, args) == (1 if selected else 0)
    summary = json.loads(
        next(tmp_path.glob(".planning/deps-bulk/*/summary.json")).read_text()
    )
    assert summary["execution"]["ship"] == "not-run"
    if selected:
        assert summary["items"][0]["reason"] == "fixture verification failure"
        assert summary["run_error"] == "No selected upgrades passed verification"
        assert bulk.branch_identity(target)["head"] == head
    else:
        assert summary["run_error"] is None
        assert not target.exists()


def test_default_dry_run_writes_summary_without_creating_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(bulk, "command", lambda *a, **kw: b"abc123")
    candidate = dict(
        name="toy", source="fixture", old="1.0.0", new="1.0.1", location="lock", url=""
    )
    monkeypatch.setattr(bulk.mise_tools, "discover", lambda root: [candidate])
    monkeypatch.setattr(bulk.other_sources, "discover", lambda root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda root: [])
    monkeypatch.setattr(
        bulk.policy,
        "plan",
        lambda root, rows, *args: [dict(rows[0], status="selected", reason="")],
    )
    monkeypatch.setattr(
        bulk, "new_worktree", lambda *a: pytest.fail("created branch during dry-run")
    )
    args = SimpleNamespace(
        apply=False, only=[], exclude=[], include_majors=False, include_held=False
    )
    assert bulk.execute(tmp_path, args) == 0
    assert len(list(tmp_path.glob(".planning/deps-bulk/*/summary.json"))) == 1


def test_mise_floor_refusal_precedes_worktree_and_all_bumps(tmp_path, monkeypatch):
    selected = [
        dict(name="ollama", source="mise-tool", status="selected"),
        dict(name="mise", source="renovate-regex", new="2026.12.1", status="selected"),
    ]

    def refuse(root, rows):
        assert rows[0]["name"] == "mise"
        raise RuntimeError("Run `mise self-update 2026.12.1` before deps:bulk.")

    monkeypatch.setattr(bulk.fixups, "preflight", refuse)
    monkeypatch.setattr(
        bulk, "new_worktree", lambda *a: pytest.fail("created a branch")
    )
    monkeypatch.setattr(bulk, "apply_group", lambda *a: pytest.fail("applied a bump"))
    with pytest.raises(RuntimeError, match=r"mise self-update 2026\.12\.1"):
        bulk.apply_selected(
            tmp_path,
            None,
            "base",
            selected,
            selected,
            {},
            tmp_path,
            tmp_path / "summary.json",
            bulk.policy.timestamp(),
            {},
        )


def test_execute_keeps_cancellation_primary_when_trial_rollback_fails(
    tmp_path, monkeypatch
):
    _git_repo(
        tmp_path,
        {
            ".gitignore": ".planning/\n",
            "pyproject.toml": "[project]\n",
            "uv.lock": "base\n",
        },
    )
    candidates = [
        dict(
            name=name,
            source="uv-package",
            old="1.0",
            new="1.1",
            required_group=f"closure-{name}",
            status="selected",
        )
        for name in ("first", "second")
    ]
    monkeypatch.setattr(
        bulk, "_immutable_source_checkout", lambda *_args: nullcontext(tmp_path)
    )
    monkeypatch.setattr(bulk.mise_tools, "discover", lambda _root: candidates)
    monkeypatch.setattr(bulk.other_sources, "discover", lambda _root: [])
    monkeypatch.setattr(bulk.pins, "discover", lambda _root: [])
    monkeypatch.setattr(
        bulk.policy,
        "plan",
        lambda _root, rows, *_args: [dict(row, reason="") for row in rows],
    )
    monkeypatch.setattr(
        bulk.other_sources, "resolve_uv_closures", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(bulk.fixups, "preflight", lambda *_args: None)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])

    def allocate(root, base, _record):
        target = root / "trial-worktree"
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                "-q",
                "-b",
                "wt/deps-bulk-test",
                str(target),
                base,
            ],
            cwd=root,
            check=True,
        )
        return target

    monkeypatch.setattr(bulk, "new_worktree", allocate)
    trials = []
    published = []

    def apply_uv(root, rows, *, mutation_ledger=None):
        names = tuple(row["name"] for row in rows)
        trials.append(names)
        if len(names) > 1:
            raise RuntimeError("competing resolver closures")
        (root / "uv.lock").write_text(f"candidate-{names[0]}\n", encoding="utf-8")
        bulk.command(root, "git", "add", "--", "uv.lock")
        if mutation_ledger is not None:
            mutation_ledger.record(root, {"pyproject.toml", "uv.lock"})

    def gate(root):
        if (root / "uv.lock").read_text(encoding="utf-8") == "candidate-first\n":
            (root / "gate-left-unowned.txt").write_text(
                "preserve me\n", encoding="utf-8"
            )
            signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(bulk.other_sources, "apply_group", apply_uv)
    monkeypatch.setattr(bulk, "gates", gate)

    monkeypatch.setattr(
        bulk, "_run_shipping_gate", lambda *_args: published.append("ship")
    )
    args = SimpleNamespace(
        apply=True,
        ship=True,
        only=[],
        exclude=[],
        include_majors=False,
        include_held=False,
    )

    assert bulk.execute(tmp_path, args) == 130
    assert trials == [("first", "second"), ("first",)]
    assert published == []
    summary_path = next(tmp_path.glob(".planning/deps-bulk/*/summary.json"))
    report = json.loads(summary_path.read_text(encoding="utf-8"))
    assert report["run_error"].startswith("dependency update cancelled by SIGTERM")
    assert "coordinator rollback failed" in report["run_error"]


def _live_calls(monkeypatch, tmp_path, fail_on=()):
    calls = []

    def command(root, *args, environment=None, **_):
        calls.append((Path(root), args, environment or {}))
        if "run" in args and args[args.index("--ref") + 1] in fail_on:
            raise subprocess.CalledProcessError(1, args)
        return b""

    monkeypatch.setattr(bulk, "command", command)
    states = []
    root, target = tmp_path / "main", tmp_path / "wt"
    try:
        bulk._live_check(
            root, target, "wt/deps-bulk-x", "a" * 40, lambda **u: states.append(u)
        )
        error = None
    except RuntimeError as exc:
        error = exc
    runs = [c for c in calls if "run" in c[1]]
    return runs, states, error


def test_live_check_syncs_the_batch_to_the_guests_then_puts_them_back_on_main(
    monkeypatch, tmp_path
):
    runs, states, error = _live_calls(monkeypatch, tmp_path)
    assert error is None
    (branch_root, branch_args, branch_env), (main_root, main_args, main_env) = runs
    assert branch_root == tmp_path / "wt" and main_root == tmp_path / "main"
    for args in (branch_args, main_args):
        assert args[args.index("--targets") + 1] == "ctr-pc,ctr-mac,vm"
    assert branch_args[branch_args.index("--ref") + 1] == "wt/deps-bulk-x"
    assert branch_args[branch_args.index("--sha") + 1] == "a" * 40
    assert main_args[main_args.index("--ref") + 1] == "main"
    assert "DOTFILES_LOCKSTEP_REWIND" not in branch_env
    assert main_env["DOTFILES_LOCKSTEP_REWIND"] == "1"
    assert branch_env["DOTFILES_DOCTOR_SCOPE"] is None
    assert states[-1] == {"live": "passed", "live_restore": "passed"}


def test_a_failing_guest_still_goes_back_to_main_and_stops_the_batch(
    monkeypatch, tmp_path
):
    runs, states, error = _live_calls(monkeypatch, tmp_path, fail_on={"wt/deps-bulk-x"})
    assert len(runs) == 2 and runs[1][1][runs[1][1].index("--ref") + 1] == "main"
    assert isinstance(error, RuntimeError) and "failed on a guest" in str(error)
    assert states[-1] == {"live": "failed", "live_restore": "passed"}


def test_a_guest_that_cannot_go_back_to_main_stops_the_batch(monkeypatch, tmp_path):
    _, states, error = _live_calls(monkeypatch, tmp_path, fail_on={"main"})
    assert isinstance(error, RuntimeError) and "back on main" in str(error)
    assert states[-1] == {"live": "passed", "live_restore": "failed"}


def test_live_requires_apply():
    with pytest.raises(SystemExit):
        bulk.main(["--live"])


def _npm_sidecar_trial(tmp_path, monkeypatch, extra_files=None):
    """Seed a repo whose lock names an old npm graph, plus a scratch new graph."""
    repo = tmp_path / "repo"
    config_relative = "unix/home/.config/mise"
    config_dir = repo / config_relative
    scratch = tmp_path / "scratch"
    old_path = "locks/npm-tool/1.0.0"
    new_path = "locks/npm-tool/1.1.0"

    def write_graph(root, relative, version, graph_name):
        directory = root / relative
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(
            json.dumps({"name": "mise-npm-install", "dependencies": {"tool": version}})
            + "\n"
        )
        lock = (
            "importers:\n"
            "  .:\n"
            "    dependencies:\n"
            "      tool:\n"
            f"        specifier: {version}\n"
            f"        version: {version}\n\n"
            "packages:\n"
            f"  tool@{version}: {{resolution: {{integrity: sha512-{graph_name}}}}}\n\n"
            "snapshots:\n"
            f"  tool@{version}: {{}}\n"
        )
        (directory / "aube-lock.yaml").write_text(lock)
        return "sha256:" + hashlib.sha256(lock.encode()).hexdigest()

    def lock_for(version, path, digest):
        return (
            '[[tools."npm:tool"]]\n'
            f'version = "{version}"\n'
            f'aube = {{ path = "{path}", digest = "{digest}" }}\n'
        )

    old_lock = lock_for(
        "1.0.0", old_path, write_graph(config_dir, old_path, "1.0.0", "old")
    )
    new_lock = lock_for(
        "1.1.0", new_path, write_graph(scratch, new_path, "1.1.0", "new")
    )
    (config_dir / "mise.lock").write_text(old_lock)
    (scratch / "mise.lock").write_text(new_lock)
    _git_repo(
        repo,
        {
            f"{config_relative}/mise.lock": old_lock,
            **{
                f"{config_relative}/{old_path}/{name}": (
                    config_dir / old_path / name
                ).read_text()
                for name in ("package.json", "aube-lock.yaml")
            },
            **(extra_files or {}),
        },
    )
    sidecars = load_module("deps_bulk_sidecars")
    monkeypatch.setitem(sys.modules, "deps_bulk_sidecars", sidecars)
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args, **_kwargs: [])
    return SimpleNamespace(
        repo=repo,
        config_relative=config_relative,
        config_dir=config_dir,
        scratch=scratch,
        new_path=new_path,
        old_lock=old_lock,
        new_lock=new_lock,
        new_files=[
            f"{config_relative}/{new_path}/package.json",
            f"{config_relative}/{new_path}/aube-lock.yaml",
        ],
        sidecars=sidecars,
    )


def _git_status(repo):
    return subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()


def test_unit_rollback_keeps_sidecar_published_by_an_earlier_unit(
    tmp_path, monkeypatch
):
    """#631: a later failing unit must not discard a graph an accepted unit's lock uses."""
    trial = _npm_sidecar_trial(tmp_path, monkeypatch, {"other.txt": "old\n"})
    monkeypatch.setattr(bulk, "gates", lambda _root: None)
    lock_relative = f"{trial.config_relative}/mise.lock"
    published = {
        "name": "tool",
        "source": "fixture",
        "location": lock_relative,
        "owned_paths": [lock_relative, *trial.new_files],
        "status": "selected",
    }
    failing = {
        "name": "other",
        "source": "fixture",
        "location": "other.txt",
        "status": "selected",
    }

    def apply(_root, row, *, on_write=None):
        if row is failing:
            (trial.repo / "other.txt").write_text("new\n")
            raise RuntimeError("injected resolver failure")
        owned = []
        trial.sidecars.publish_sidecars(
            trial.config_dir, trial.scratch, {"npm:tool"}, owned_directories=owned
        )
        row["_bulk_mutation_ledger"].record_sidecars(owned)
        (trial.config_dir / "mise.lock").write_text(trial.new_lock)

    bulk.apply_group(
        trial.repo,
        [published, failing],
        {"fixture": SimpleNamespace(apply=apply)},
        lambda: None,
    )

    assert published["status"] == "applied"
    assert failing["status"] == "dropped"
    assert "injected resolver failure" in failing["reason"]
    assert (trial.config_dir / "mise.lock").read_text() == trial.new_lock
    assert (trial.config_dir / trial.new_path / "aube-lock.yaml").is_file()
    assert (trial.repo / "other.txt").read_text() == "old\n"


def test_relock_rollback_restores_checkpointed_lock_and_new_sidecar(
    tmp_path, monkeypatch
):
    """A relock that fails its gate rolls back cleanly instead of reporting drift."""
    config_toml = "unix/home/.config/mise/config.toml"
    old_config = '[tools]\n"npm:tool" = "1.0.0"\n'
    new_config = '[tools]\n"npm:tool" = "1.1.0"\n'
    trial = _npm_sidecar_trial(tmp_path, monkeypatch, {config_toml: old_config})
    (trial.config_dir / "config.toml").write_text(old_config)
    (trial.scratch / "config.toml").write_text(new_config)
    gate_calls = []

    def gate(_root):
        gate_calls.append(True)
        if len(gate_calls) == 1:
            raise RuntimeError("injected verification failure")

    def relock(root, rows):
        before = bulk.mise_tools._managed_config_files(trial.config_dir)
        after = dict(before)
        after[Path("mise.lock")] = trial.new_lock.encode()
        bulk.mise_tools._publish_lock_changes(
            trial.config_dir,
            trial.scratch,
            before,
            after,
            {"npm:tool": "1.1.0"},
            planned_scopes={""},
            repo_root=root,
            owned_paths=rows[0].setdefault("owned_paths", []),
            mutation_ledger=rows[0].get("_bulk_mutation_ledger"),
        )

    monkeypatch.setattr(bulk, "gates", gate)
    monkeypatch.setattr(bulk.mise_tools, "relock", relock)
    row = {
        "name": "npm:tool",
        "source": "mise-tool",
        "location": config_toml,
        "environment": "",
        "status": "selected",
    }

    def apply(_root, _row):
        (trial.config_dir / "config.toml").write_text(new_config)

    bulk.apply_group(
        trial.repo,
        [row],
        {"mise-tool": SimpleNamespace(apply=apply)},
        lambda: None,
    )

    assert row["status"] == "dropped"
    assert "injected verification failure" in row["reason"]
    assert (trial.config_dir / "mise.lock").read_text() == trial.old_lock
    assert (trial.config_dir / "config.toml").read_text() == old_config
    assert not (trial.config_dir / trial.new_path).exists()
    assert _git_status(trial.repo) == []


def test_preserved_lock_keeps_its_sidecar_and_reports_the_gate_failure(
    tmp_path, monkeypatch
):
    """A lock edited during the gate is kept with its graph, and nothing masks why."""
    trial = _npm_sidecar_trial(tmp_path, monkeypatch)
    edited = trial.new_lock + "# edited during verification\n"

    def gate(_root):
        (trial.config_dir / "mise.lock").write_text(edited)
        raise RuntimeError("injected verification failure")

    monkeypatch.setattr(bulk, "gates", gate)
    lock_relative = f"{trial.config_relative}/mise.lock"
    row = {
        "name": "tool",
        "source": "fixture",
        "location": lock_relative,
        "owned_paths": [lock_relative, *trial.new_files],
        "status": "selected",
    }

    def apply(_root, current_row, *, on_write=None):
        owned = []
        trial.sidecars.publish_sidecars(
            trial.config_dir, trial.scratch, {"npm:tool"}, owned_directories=owned
        )
        current_row["_bulk_mutation_ledger"].record_sidecars(owned)
        (trial.config_dir / "mise.lock").write_text(trial.new_lock)

    with pytest.raises(RuntimeError, match="no longer match the trial state") as raised:
        bulk.apply_group(
            trial.repo,
            [row],
            {"fixture": SimpleNamespace(apply=apply)},
            lambda: None,
        )

    notes = "\n".join(getattr(raised.value, "__notes__", ()))
    assert lock_relative in str(raised.value)
    assert "injected verification failure" in notes
    assert all(path in notes for path in trial.new_files)
    assert (trial.config_dir / "mise.lock").read_text() == edited
    assert (trial.config_dir / trial.new_path / "aube-lock.yaml").is_file()
