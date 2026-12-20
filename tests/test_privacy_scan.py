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
    for key in ("usage_file", "usage_outgoing", "HK_FROM_REF", "HK_TO_REF"):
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
    remote = tmp_path.parent / f"{tmp_path.name}-remote with spaces.git"
    git("init", "--bare", "-q", str(remote))
    git("remote", "add", "origin", str(remote))
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    base = git("rev-parse", "HEAD")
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
    staged_blob = git("rev-parse", f":{name}")
    replacement_blob = tmp_path / "replacement-blob"
    replacement_blob.write_text("clean replacement")
    replacement_oid = git("hash-object", "-w", replacement_blob.name)
    git("replace", staged_blob, replacement_oid)
    assert scan().returncode == 1
    git("replace", "-d", staged_blob)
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
    git("replace", head, base)
    replaced_commit = scan(
        stdin=push,
        usage_outgoing="true",
        usage_hook_args=f"origin {remote}",
    )
    assert replaced_commit.returncode == 1
    git("replace", "-d", head)
    git("update-ref", "-d", "refs/remotes/origin/private")
    # Standalone usage with no hook parameters retains the legacy unpushed-ref scan.
    assert scan(usage_outgoing="true").returncode == 1
    # ...and never reads stdin: an agent's Bash tool hands it a socket that never closes (#1096).
    held_open = subprocess.Popen(
        [sys.executable, "-I", "-B", SCRIPT],
        cwd=tmp_path,
        env=env | {"usage_outgoing": "true"},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert held_open.wait(timeout=30) == 1
    finally:
        held_open.kill()
        held_open.wait()
        if held_open.stdin:
            held_open.stdin.close()
    assert (
        scan(
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
            HK_FROM_REF=base,
            HK_TO_REF=head,
        ).returncode
        == 0
    )
    assert (
        scan(
            usage_outgoing="true",
            usage_hook_args=" ",
            HK_FROM_REF=base,
            HK_TO_REF=head,
        ).returncode
        == 1
    )
    assert (
        scan(
            usage_outgoing="true",
            HK_FROM_REF=head,
            HK_TO_REF=head,
        ).returncode
        == 0
    )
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

    # A tag annotation can publish private text while its commit is already on
    # the target, leaving the commit range empty.
    git("tag", "-a", "private-note", base, "-m", f"annotation {pattern}")
    tag_oid = git("rev-parse", "refs/tags/private-note")
    tag_update = (
        f"refs/tags/private-note {tag_oid} refs/tags/private-note {'0' * 40}\n"
    ).encode()
    assert (
        scan(
            stdin=tag_update,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )

    # Non-commit tag targets are published data too, including blobs below trees.
    blob = tmp_path / "private-blob"
    blob.write_bytes(b"payload " + pattern.encode())
    blob_oid = git("hash-object", "-w", blob.name)
    git("update-ref", "refs/tags/private-blob", blob_oid)
    blob_update = (
        f"refs/tags/private-blob {blob_oid} refs/tags/private-blob {'0' * 40}\n"
    ).encode()
    assert (
        scan(
            stdin=blob_update,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )

    tree_file = tmp_path / "tree-private-file"
    tree_file.write_bytes(b"payload " + pattern.encode())
    git("add", "--", tree_file.name)
    tree_oid = git("write-tree")
    git("update-ref", "refs/tags/private-tree", tree_oid)
    tree_update = (
        f"refs/tags/private-tree {tree_oid} refs/tags/private-tree {'0' * 40}\n"
    ).encode()
    assert (
        scan(
            stdin=tree_update,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )

    # A nested tree's raw object stores only path components. Inspect the full
    # NUL-delimited path from ls-tree when only the combined path matches.
    tree_file.write_text("clean tree content")
    git("add", "--", tree_file.name)
    nested_path = tmp_path / "tree-prefix" / "home" / "fixture-user" / "nested.txt"
    nested_path.parent.mkdir(parents=True)
    nested_path.write_text("clean content")
    git("add", "--", "tree-prefix/home/fixture-user/nested.txt")
    nested_tree_oid = git("write-tree")
    git("update-ref", "refs/tags/private-nested-tree", nested_tree_oid)
    nested_tree_update = (
        f"refs/tags/private-nested-tree {nested_tree_oid} "
        f"refs/tags/private-nested-tree {'0' * 40}\n"
    ).encode()
    assert (
        scan(
            stdin=nested_tree_update,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )
    git(
        "tag",
        "-a",
        "private-nested-tree-tag",
        nested_tree_oid,
        "-m",
        "clean annotation",
    )
    nested_tag_oid = git("rev-parse", "refs/tags/private-nested-tree-tag")
    nested_tag_update = (
        f"refs/tags/private-nested-tree-tag {nested_tag_oid} "
        f"refs/tags/private-nested-tree-tag {'0' * 40}\n"
    ).encode()
    assert (
        scan(
            stdin=nested_tag_update,
            usage_outgoing="true",
            usage_hook_args=f"origin {remote}",
        ).returncode
        == 1
    )

    # Keep this push range independent of the earlier commit-message fixture.
    git("reset", "--hard", base)
    binary = tmp_path / "payload.bin"
    binary.write_bytes(b"binary\0clean payload")
    git("add", "--", binary.name)
    git("commit", "-qm", "add clean binary fixture")
    head = git("rev-parse", "HEAD")
    assert (
        scan(
            usage_outgoing="true",
            HK_FROM_REF=base,
            HK_TO_REF=head,
        ).returncode
        == 0
    )
    binary.write_bytes(b"binary\0" + pattern.encode())
    git("add", "--", binary.name)
    git("commit", "-qm", "add private binary payload")
    head = git("rev-parse", "HEAD")
    assert (
        scan(
            usage_outgoing="true",
            HK_FROM_REF=base,
            HK_TO_REF=head,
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


def test_outgoing_scan_checks_raw_utf8_filenames(tmp_path: Path) -> None:
    pattern = "/home/élise/"
    env = isolated_env() | {"PRIVATE_PATTERNS": pattern}
    git_env = isolated_env()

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
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    def scan(from_ref: str, to_ref: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-B", SCRIPT],
            cwd=tmp_path,
            env=env
            | {
                "usage_outgoing": "true",
                "HK_FROM_REF": from_ref,
                "HK_TO_REF": to_ref,
            },
            capture_output=True,
            check=False,
        )

    git("init", "-q")
    (tmp_path / "seed").write_text("clean seed")
    git("add", "--", "seed")
    git("commit", "-qm", "clean seed")
    base = git("rev-parse", "HEAD")
    private_file = tmp_path / "example" / "home" / "élise" / "note"
    private_file.parent.mkdir(parents=True)
    private_file.write_text("clean content")
    git("add", "--", "example/home/élise/note")
    git("commit", "-qm", "add private path")
    head = git("rev-parse", "HEAD")

    patch = subprocess.run(
        ["git", "show", "--patch", "--no-ext-diff", head],
        cwd=tmp_path,
        env=git_env,
        check=True,
        capture_output=True,
    ).stdout
    assert pattern.encode() not in patch
    assert scan(base, head).returncode == 1


def test_mise_task_passes_prepush_stdin_and_remote_to_scanner(tmp_path: Path) -> None:
    repo = SCRIPT.parents[1]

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
        "GIT_DIR": str(tmp_path / ".git"),
        "GIT_WORK_TREE": str(tmp_path),
    }

    def task(
        stdin: bytes, *, hook_args: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        command = [mise, "run", "privacy:scan", "--outgoing"]
        if hook_args:
            command.extend(["--hook-args", f"origin {remote}"])
        return subprocess.run(
            command,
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
    base = git("rev-parse", "HEAD^")
    env.update({"HK_FROM_REF": base, "HK_TO_REF": head})
    assert task(b"", hook_args=False).returncode == 1
    env["HK_FROM_REF"] = head
    env["HK_TO_REF"] = head
    assert task(b"", hook_args=False).returncode == 0
