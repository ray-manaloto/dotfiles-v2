"""Exercise the privacy gate after removing the external repotools package."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tasks/py/privacy_scan.py"
GIT_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_CEILING_DIRECTORIES",
)


def isolated_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in GIT_ENV_KEYS:
        env.pop(key, None)
    return env


def test_privacy_scan_modes(tmp_path: Path) -> None:
    pattern = "/home/fixture-user/"
    env = isolated_env() | {"PRIVATE_PATTERNS": pattern}
    for key in ("usage_file", "usage_outgoing"):
        env.pop(key, None)

    def scan(*, stdin: bytes = b"", **args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT],
            cwd=tmp_path,
            env=env | args,
            input=stdin,
            capture_output=True,
            text=False,
            check=False,
        )

    def git(*args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            env=isolated_env(),
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    git("init", "-q")
    (tmp_path / "seed").write_text("clean seed")
    git("add", "--", "seed")
    git("commit", "-qm", "clean seed")
    remote = tmp_path.parent / f"{tmp_path.name}-remote.git"
    git("init", "--bare", "-q", str(remote))
    git("remote", "add", "origin", str(remote))
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    name = "two words"
    path = tmp_path / name
    path.write_bytes(b"\0line one\n" + pattern.encode())
    given = scan(usage_file=f"'{name}'")
    assert given.returncode == 1
    assert b"file:2 holds a private path" in given.stderr
    assert pattern.encode() not in given.stderr
    assert scan().returncode == 0
    git("add", "--", name)
    path.write_text("clean working copy")
    assert scan(usage_file=f"'{name}'").returncode == 1
    path.unlink()
    assert scan(usage_file=f"'{name}'").returncode == 1
    assert scan().returncode == 1
    assert scan(usage_file="missing-file").returncode == 2

    # A pushed SHA is scanned according to this invocation's ref updates, not any remote-tracking refs.
    git("commit", "-qm", f"fixture {pattern}")
    head = git("rev-parse", "HEAD")
    push = f"refs/heads/feature {head} refs/heads/feature {'0' * 40}\n".encode()
    git("update-ref", "refs/remotes/origin/private", head)
    rejected = scan(
        stdin=push,
        usage_outgoing="true",
        usage_hook_args=f"origin {remote}",
    )
    assert rejected.returncode == 1
    assert pattern.encode() not in rejected.stderr
    assert b"fixture" not in rejected.stderr
    assert scan(usage_outgoing="true").returncode == 2
    deletion = f"(delete) {'0' * 40} refs/heads/feature {head}\n".encode()
    assert (
        scan(
            stdin=deletion,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 0
    )
    already_present = f"refs/heads/feature {head} refs/heads/feature {head}\n".encode()
    assert (
        scan(
            stdin=already_present,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 0
    )

    binary = tmp_path / "payload.bin"
    binary.write_bytes(b"binary\0" + pattern.encode())
    git("add", "--", binary.name)
    git("commit", "-qm", "add binary fixture")
    head = git("rev-parse", "HEAD")
    push = f"refs/heads/feature {head} refs/heads/feature {'0' * 40}\n".encode()
    assert (
        scan(
            stdin=push,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )

    destination = tmp_path / "clean-destination"
    destination.touch()
    link = tmp_path / "link"
    link.symlink_to(destination)
    git("add", "--", "link")
    git("commit", "-qm", "add symlink")
    link.unlink()
    link.symlink_to(pattern + "missing-target")
    assert scan(usage_file="link").returncode == 1


def test_mise_task_passes_prepush_stdin_and_remote_to_scanner(tmp_path: Path) -> None:
    repo = SCRIPT.parents[1]
    git_env = isolated_env()
    git_env.update({"GIT_DIR": str(tmp_path / ".git"), "GIT_WORK_TREE": str(tmp_path)})

    def git(*args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=tmp_path,
            env=isolated_env(),
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    git("init", "-q")
    (tmp_path / "seed").write_text("clean seed")
    git("add", "--", "seed")
    git("commit", "-qm", "clean seed")
    remote = tmp_path.parent / f"{tmp_path.name}-remote.git"
    git("init", "--bare", "-q", str(remote))
    git("remote", "add", "origin", str(remote))
    git("push", "-q", "origin", "HEAD:refs/heads/main")

    path = b"/home/fixture-user/"
    (tmp_path / "payload").write_bytes(path + b"payload")
    git("add", "--", "payload")
    git("commit", "-qm", "fixture includes /home/fixture-user/")
    head = git("rev-parse", "HEAD")
    new_ref = f"refs/heads/topic {head} refs/heads/topic {'0' * 40}\n".encode()
    mise = shutil.which("mise")
    assert mise is not None
    env = isolated_env() | {
        "HOME": "/home/fixture-user",
        "USER": "fixture-user",
        "MISE_HOME": str(Path.home() / ".local/share/mise"),
        "GIT_DIR": str(tmp_path / ".git"),
        "GIT_WORK_TREE": str(tmp_path),
    }

    def task(stdin: bytes) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [
                mise,
                "run",
                "privacy:scan",
                "--outgoing",
                "--hook-args",
                f"origin {remote}",
            ],
            cwd=repo,
            env=env,
            input=stdin,
            capture_output=True,
            text=False,
            check=False,
        )

    rejected = task(new_ref)
    assert rejected.returncode == 1
    assert path not in rejected.stderr
    assert b"fixture includes" not in rejected.stderr
    assert (
        task(f"refs/heads/topic {head} refs/heads/topic {head}\n".encode()).returncode
        == 0
    )
    deletion = f"(delete) {'0' * 40} refs/heads/topic {head}\n".encode()
    assert task(deletion).returncode == 0
