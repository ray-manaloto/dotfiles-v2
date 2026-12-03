"""Cancellation-aware subprocess behavior for the dependency coordinator."""

import hashlib
import os
import shutil
import signal
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest
from tasks_py_loader import load_module

TASKS_PY = Path(__file__).resolve().parents[1] / "tasks" / "py"
sys.path.insert(0, str(TASKS_PY))
cancellation = import_module("deps_bulk_cancel")
bulk = load_module("deps_bulk")


def test_run_passes_input_through_stdin_pipe() -> None:
    result = cancellation.run(
        [sys.executable, "-c", "import sys; print(sys.stdin.read())"],
        input="fixture input",
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout == "fixture input\n"


def test_timeout_keeps_child_output() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        cancellation.run(
            [
                sys.executable,
                "-c",
                "import sys,time; print('started', flush=True); time.sleep(30)",
            ],
            capture_output=True,
            text=True,
            timeout=0.05,
        )

    assert "started" in str(caught.value.stdout or "")


def test_sigterm_cancels_live_child_process_group() -> None:
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(TASKS_PY)!r})\n"
        "import deps_bulk_cancel as cancellation\n"
        "try:\n"
        "  with cancellation.cancellation_boundary():\n"
        "    with cancellation.managed_popen([sys.executable, '-c', "
        "'import os,time; print(os.getpid(), flush=True); time.sleep(30)'], "
        "stdout=-1, text=True) as child:\n"
        "      print('child:' + child.stdout.readline().strip(), flush=True)\n"
        "      child.wait()\n"
        "except InterruptedError as exc:\n"
        "  print(str(exc), flush=True)\n"
        "  raise SystemExit(7)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    child_line = process.stdout.readline().strip()
    assert child_line.startswith("child:")
    child_pid = int(child_line.removeprefix("child:"))

    process.send_signal(signal.SIGTERM)
    _stdout, stderr = process.communicate(timeout=5)

    assert process.returncode == 7, stderr
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


def test_git_rollback_restores_tracked_old_sidecar_graph(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    old_relative = "locks/pypi-ruff/1.0.0"
    new_relative = "locks/pypi-ruff/1.1.0"
    old_graph = root / "unix/home/.config/mise" / old_relative
    old_graph.mkdir(parents=True)
    (old_graph / "pyproject.toml").write_text('[project]\nname = "ruff"\n')
    old_lockfile = old_graph / "uv.lock"
    old_lockfile.write_text("version = 1\n")
    old_digest = hashlib.sha256(old_lockfile.read_bytes()).hexdigest()
    config = root / "unix/home/.config/mise/config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[tools]\n"pypi:ruff" = "1.0.0"\n')
    lock = config.parent / "mise.lock"
    lock.write_text(
        'lockfile_version = 5\n[tools]\n"pypi:ruff" = { version = "1.0.0", '
        'backend = "pypi:ruff", specifiers = ["1.0.0"], '
        f'uv = {{ path = "{old_relative}", digest = "sha256:{old_digest}" }}' + " }\n"
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "add",
            "--",
            "unix/home/.config/mise/config.toml",
            "unix/home/.config/mise/mise.lock",
            f"unix/home/.config/mise/{old_relative}",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    baseline = subprocess.run(
        ["git", "-C", str(root), "write-tree"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    row = {"source": "mise-tool", "name": "pypi:ruff"}
    owned = bulk._row_owned_paths(root, row)
    assert {
        f"unix/home/.config/mise/{old_relative}/pyproject.toml",
        f"unix/home/.config/mise/{old_relative}/uv.lock",
    } <= owned

    new_graph = root / "unix/home/.config/mise" / new_relative
    new_graph.mkdir(parents=True)
    (new_graph / "pyproject.toml").write_text('[project]\nname = "ruff"\n')
    new_lockfile = new_graph / "uv.lock"
    new_lockfile.write_text("version = 2\n")
    new_digest = hashlib.sha256(new_lockfile.read_bytes()).hexdigest()
    config.write_text('[tools]\n"pypi:ruff" = "1.1.0"\n')
    lock.write_text(
        'lockfile_version = 5\n[tools]\n"pypi:ruff" = { version = "1.1.0", '
        'backend = "pypi:ruff", specifiers = ["1.1.0"], '
        f'uv = {{ path = "{new_relative}", digest = "sha256:{new_digest}" }}' + " }\n"
    )
    shutil.rmtree(old_graph)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "add",
            "--",
            "unix/home/.config/mise/config.toml",
            "unix/home/.config/mise/mise.lock",
            f"unix/home/.config/mise/{new_relative}",
        ],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "add",
            "-u",
            "--",
            f"unix/home/.config/mise/{old_relative}",
        ],
        check=True,
    )
    owned.update(bulk._row_owned_paths(root, row))

    bulk.rollback(root, baseline, owned)

    assert (old_graph / "uv.lock").read_text() == "version = 1\n"
    assert not new_graph.exists()
    current = subprocess.run(
        ["git", "-C", str(root), "write-tree"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert current == baseline


def test_apply_group_sigterm_rolls_back_candidate_without_bisect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    pin = root / "pin.txt"
    pin.write_text("base\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "--", "pin.txt"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    baseline = subprocess.run(
        ["git", "-C", str(root), "write-tree"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    monkeypatch.setattr(bulk.fixups, "before_apply", lambda *_args: [])
    monkeypatch.setattr(bulk.fixups, "apply", lambda *_args: [])
    monkeypatch.setattr(
        bulk, "gates", lambda _root: os.kill(os.getpid(), signal.SIGTERM)
    )
    row = {
        "name": "demo",
        "source": "fixture",
        "location": "pin.txt",
        "status": "selected",
    }

    with pytest.raises(InterruptedError, match="cancelled by SIGTERM"):
        bulk.apply_group(
            root,
            [row],
            {
                "fixture": SimpleNamespace(
                    apply=lambda _root, _row: pin.write_text("candidate\n")
                )
            },
            lambda: None,
        )

    assert row["status"] == "selected"
    assert pin.read_text() == "base\n"
    current = subprocess.run(
        ["git", "-C", str(root), "write-tree"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert current == baseline
