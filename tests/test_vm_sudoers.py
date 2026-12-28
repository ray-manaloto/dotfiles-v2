"""Exercise the Tart helper in a temporary sudoers.d, without sudo or a VM."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HELPER = (
    Path(__file__).resolve().parents[1] / "unix/home/.config/mise/assets/vm/sudoers.sh"
)
RULE = "# Managed by dotfiles-v2 (fixture)\nDefaults always_set_home\n"


def _guest(tmp_path: Path, *, content: str = RULE, mode: str = "0440") -> Path:
    assets = tmp_path / "assets/vm"
    assets.mkdir(parents=True)
    directory = tmp_path / "sudoers.d"
    directory.mkdir()
    admin = directory / "admin-nopasswd"
    admin.write_text("original image policy\n")
    admin.chmod(0o640)
    drop = directory / "dotfiles-v2-set-home"
    (tmp_path / "config.macos.toml").write_text(
        f'[bootstrap.files."{drop}"]\ncontent = """\n{content}"""\n'
        f'owner = "root"\ngroup = "wheel"\nmode = "{mode}"\n'
    )
    (assets / "admin-nopasswd.toml").write_text(
        f'[bootstrap.files."{admin}"]\nmode = "0440"\n'
    )
    # Redirect fixed system paths in a copy, never introduce a runtime path override.
    script = HELPER.read_text().replace("/etc/sudoers.d", str(directory))
    for path, body in {
        "/usr/bin/uname": "echo Darwin",
        "/usr/sbin/sysctl": 'echo "${GUEST:-1}"',
        "/usr/bin/sudo": """
            [ "${DENY:-0}" = 0 ] || exit 1
            [ "$1" = -n ] || exit 2
            while [ "${1#-}" != "$1" ]; do shift; done
            exec "$@"
        """,
        "/usr/local/bin/mise": """
            if [ "$1" = config ]; then exec "$MISE" "$@"; fi
            [ "$*" = 'bootstrap files apply --yes' ] || exit 3
            [ "$MISE_GLOBAL_CONFIG_FILE" = "$FIXTURE/assets/vm/admin-nopasswd.toml" ] || exit 4
            [ "${SKIP_MODE:-0}" = 0 ] || exit 0
            exec "$MISE" "$@"
        """,
        "/usr/sbin/chown": '[ "$1" = root:wheel ]',
    }.items():
        stub = tmp_path / Path(path).name
        stub.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
        stub.chmod(0o755)
        script = script.replace(path, str(stub))
    # Report the actual mode/link count as macOS stat would, with synthetic ownership.
    for name, body in {
        "stat": """
st = os.stat(sys.argv[-1])
print(f"0:0:{st.st_nlink}:{st.st_mode & 0o7777:o}")
""",
        "visudo": """
drop = root / "sudoers.d/dotfiles-v2-set-home"
if sys.argv[1:] == ["-c"]:
    event = "full"
    installed = drop.exists() and drop.read_text() == os.environ["RULE"]
    reject = os.getenv("FAIL") == ("after" if installed else "before")
else:
    assert sys.argv[1:3] == ["-c", "-f"]
    candidate = Path(sys.argv[3])
    assert candidate.read_text() == os.environ["RULE"]
    assert candidate.stat().st_mode & 0o7777 == 0o440
    event = f"staged {candidate.stat().st_ino}"
    reject = os.getenv("FAIL") == "staged"
with (root / "events").open("a") as log:
    print(event, file=log)
sys.exit(1 if reject else 0)
""",
    }.items():
        stub = tmp_path / name
        stub.write_text(
            f"#!{sys.executable} -I\nimport os, sys\nfrom pathlib import Path\n"
            'root = Path(os.environ["FIXTURE"])\n' + body
        )
        stub.chmod(0o755)
        script = script.replace(
            f"/usr/{'sbin' if name == 'visudo' else 'bin'}/{name}", str(stub)
        )
    (assets / "sudo").symlink_to(tmp_path / "sudo")
    (assets / "sudoers.sh").write_text(script)
    return drop


def _run(root: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    mise = shutil.which("mise")
    assert mise
    return subprocess.run(
        ["/bin/bash", str(root / "assets/vm/sudoers.sh")],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(root),
            "FIXTURE": str(root),
            "MISE": mise,
            "MISE_TRUSTED_CONFIG_PATHS": str(root),
            "RULE": RULE,
            **extra,
        },
        stdin=subprocess.DEVNULL,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize("existing", [True, False])
def test_checks_the_exact_inode_before_install_and_reuses_it(
    tmp_path: Path, existing: bool
) -> None:
    drop = _guest(tmp_path)
    if existing:
        drop.write_text("# previous valid rule\n")
        drop.chmod(0o440)
    admin = drop.parent / "admin-nopasswd"
    original = admin.stat()
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (admin.stat().st_ino, admin.read_text()) == (
        original.st_ino,
        "original image policy\n",
    )
    assert admin.stat().st_mode & 0o7777 == 0o440
    assert drop.read_text() == RULE
    inode = drop.stat().st_ino
    assert (tmp_path / "events").read_text().splitlines() == [
        "full",
        f"staged {inode}",
        "full",
    ]
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert drop.stat().st_ino == inode


@pytest.mark.parametrize("failure", ["before", "staged", "after"])
@pytest.mark.parametrize("existing", [True, False])
def test_failed_validation_preserves_previous_policy(
    tmp_path: Path, failure: str, existing: bool
) -> None:
    drop = _guest(tmp_path)
    if existing:
        drop.write_text("# previous valid rule\n")
        drop.chmod(0o440)
        previous = drop.stat()
    result = _run(tmp_path, FAIL=failure)
    assert result.returncode != 0 and "visudo" in result.stderr
    checks = (tmp_path / "events").read_text().splitlines()
    assert [event.split()[0] for event in checks] == {
        "before": ["full"],
        "staged": ["full", "staged"],
        "after": ["full", "staged", "full", "full"],
    }[failure]
    if existing:
        assert drop.read_text() == "# previous valid rule\n"
        assert drop.stat().st_ino == previous.st_ino
    else:
        assert not drop.exists()
    assert not list(drop.parent.glob(f"{drop.name}.*"))


@pytest.mark.parametrize("env", [{"GUEST": "0"}, {"DENY": "1"}, {"SKIP_MODE": "1"}])
def test_guest_and_sudo_and_mode_are_required(
    tmp_path: Path, env: dict[str, str]
) -> None:
    drop = _guest(tmp_path)
    assert _run(tmp_path, **env).returncode != 0
    assert not drop.exists() and not (tmp_path / "events").exists()


@pytest.mark.parametrize(
    ("content", "mode"),
    [
        ("Defaults env_reset\n", "0440"),
        (RULE + "Defaults !always_set_home\n", "0440"),
        (RULE + "#include /unexpected\n", "0440"),
        (RULE, "0640"),
    ],
)
def test_rejects_wrong_declaration(tmp_path: Path, content: str, mode: str) -> None:
    drop = _guest(tmp_path, content=content, mode=mode)
    result = _run(tmp_path)
    assert result.returncode != 0
    assert not drop.exists()
    assert str(tmp_path) not in result.stderr


def test_unreadable_declaration_names_field_without_private_path(
    tmp_path: Path,
) -> None:
    drop = _guest(tmp_path)
    (tmp_path / "config.macos.toml").unlink()
    result = _run(tmp_path)
    assert (
        result.returncode != 0 and "mise config get failed for content" in result.stderr
    )
    assert str(tmp_path) not in result.stderr
    assert not drop.exists()


def test_existing_lock_is_left_intact(tmp_path: Path) -> None:
    drop = _guest(tmp_path)
    lock = drop.with_suffix(".lock")
    lock.write_text("untouched")
    result = _run(tmp_path)
    assert result.returncode != 0 and "another install is running" in result.stderr
    assert not drop.exists() and lock.read_text() == "untouched"


def test_interruption_during_staging_releases_lock_and_directory(
    tmp_path: Path,
) -> None:
    drop = _guest(tmp_path)
    # Deliver TERM as mktemp returns the newly allocated directory.
    allocate = tmp_path / "allocate"
    allocate.write_text(
        '#!/bin/sh\nset -e\nmktemp "$@"\ntouch "$FIXTURE/allocated"\nkill -TERM "$PPID"\n'
    )
    allocate.chmod(0o755)
    script = tmp_path / "assets/vm/sudoers.sh"
    script.write_text(script.read_text().replace("mktemp -d", f'"{allocate}" -d'))
    result = _run(tmp_path)
    assert result.returncode != 0 and (tmp_path / "allocated").is_file()
    assert not drop.exists() and not (tmp_path / "events").exists()
    assert not list(drop.parent.glob(f"{drop.name}.*"))


@pytest.mark.parametrize("name", ["admin-nopasswd", "dotfiles-v2-set-home"])
@pytest.mark.parametrize("hardlink", [True, False])
@pytest.mark.parametrize("mode", [0o440, 0o640])
def test_does_not_follow_links(
    tmp_path: Path, name: str, hardlink: bool, mode: int
) -> None:
    drop = _guest(tmp_path)
    link = drop.parent / name
    link.unlink(missing_ok=True)
    other = tmp_path / "other"
    other.write_text("untouched")
    other.chmod(mode)
    if hardlink:
        link.hardlink_to(other)
    else:
        link.symlink_to(other)
    result = _run(tmp_path)
    assert result.returncode != 0 and name in result.stderr
    assert link.samefile(other) and other.read_text() == "untouched"
    assert other.stat().st_mode & 0o7777 == mode
