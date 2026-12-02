"""Exercise the privacy gate after removing the external repotools package."""

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tasks/py/privacy_scan.py"


def test_privacy_scan_modes(tmp_path: Path) -> None:
    pattern = "/home/fixture-user/"
    env = {**os.environ, "PRIVATE_PATTERNS": pattern}
    for key in ("usage_file", "usage_outgoing"):
        env.pop(key, None)

    def scan(**args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT],
            cwd=tmp_path,
            env=env | args,
            capture_output=True,
            text=True,
            check=False,
        )

    def git(*args: str) -> None:
        subprocess.run(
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
            check=True,
        )

    git("init", "-q")
    name = "two words"
    path = tmp_path / name
    path.write_bytes(b"\0line one\n" + pattern.encode())
    given = scan(usage_file=f"'{name}'")
    assert given.returncode == 1
    assert f"{name}:2 holds a private path" in given.stderr
    assert scan().returncode == 0
    git("add", "--", name)
    path.write_text("clean working copy")
    assert scan(usage_file=f"'{name}'").returncode == 1
    path.unlink()
    assert scan(usage_file=f"'{name}'").returncode == 1
    assert scan().returncode == 1
    git("commit", "-qm", f"fixture {pattern}")
    assert scan(usage_outgoing="true").returncode == 1
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert scan(usage_outgoing="true").returncode == 0
    binary = tmp_path / "payload.bin"
    binary.write_bytes(b"binary\0" + pattern.encode())
    git("add", "--", binary.name)
    git("commit", "-qm", "add binary fixture")
    assert scan(usage_outgoing="true").returncode == 1
    destination = tmp_path / "clean-destination"
    destination.touch()
    (tmp_path / "link").symlink_to(destination)
    git("add", "--", "link")
    git("commit", "-qm", "add symlink")
    assert scan(PRIVATE_PATTERNS=str(destination)).returncode == 1
