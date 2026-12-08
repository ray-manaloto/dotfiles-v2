"""container:trash: the guest-side refusal rules, the same-filesystem move and the purge."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/container/trash"
SCRIPT = ROOT / "tasks/py/guest_trash.py"
PC_SCRIPT = ROOT / "tasks/py/pc_trash.py"
DAY_NS = 86_400 * 1_000_000_000
NOW_NS = 1_795_000_000_000_000_000
UID = os.geteuid()


@pytest.fixture
def gt() -> ModuleType:
    sys.path.insert(0, str(ROOT / "tasks/py"))
    spec = importlib.util.spec_from_file_location("guest_trash", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def guest(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path.resolve()
    dirs = {
        name: base / name
        for name in ("home", "project", "workspace", "tmp", "vartmp", "build")
    }
    for folder in dirs.values():
        folder.mkdir()
    (dirs["tmp"] / "probe").mkdir()
    (dirs["tmp"] / "probe/big.bin").write_bytes(b"x" * 100_000)
    return dirs


def roots(guest: dict[str, Path]) -> tuple[Path, ...]:
    return (guest["tmp"], guest["vartmp"], guest["build"])


def do_trash(
    gt: ModuleType, guest: dict[str, Path], raw: str | Path, **kw: object
) -> Path:
    # /project and /workspace are fixed guest paths; the fixture has no such dirs, so a test that
    # needs them as refusals patches the constant (see test_never_trash_paths).
    return gt.trash(
        str(raw),
        NOW_NS,
        roots=roots(guest),
        mounts=kw.pop("mounts", frozenset()),
        home=guest["home"],
        uid=UID,
    )


def test_moves_by_rename_into_the_root_trash(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    src = guest["tmp"] / "probe"
    inode = src.stat().st_ino
    dest = do_trash(gt, guest, src)
    assert not src.exists()
    assert dest.parent == guest["tmp"] / f".Trash-{UID}" / "files"
    assert dest.stat().st_ino == inode  # a rename: no copy, same filesystem
    record = guest["tmp"] / f".Trash-{UID}/info/{dest.name}.trashinfo"
    assert f"Path={src}" in record.read_text()
    assert "DeletionDate=" in record.read_text()
    assert (guest["tmp"] / f".Trash-{UID}").stat().st_mode & 0o777 == 0o700


def test_build_root_trash_stays_in_build(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    (guest["build"] / "obj").mkdir()
    dest = do_trash(gt, guest, guest["build"] / "obj")
    assert dest.is_relative_to(guest["build"] / f".Trash-{UID}")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("/", "filesystem root"),
        ("home", "protected"),
        ("home_sub", "protected"),
        ("project", "protected"),
        ("workspace", "protected"),
        ("workspace_sub", "protected"),
        ("tmp", "scratch root itself"),
        ("build", "scratch root itself"),
        ("etc", "outside the scratch roots"),
        ("trash_inside", "Trash"),
        ("relative", "absolute"),
        ("missing", "no such file"),
    ],
)
def test_refusals(
    gt: ModuleType,
    guest: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    message: str,
) -> None:
    monkeypatch.setattr(gt, "NEVER_TRASH", (guest["project"], guest["workspace"]))
    (guest["home"] / "sub").mkdir()
    (guest["workspace"] / "sub").mkdir()
    inner = guest["tmp"] / f".Trash-{UID}" / "files" / "old"
    inner.mkdir(parents=True)
    raw: dict[str, str | Path] = {
        "/": "/",
        "home": guest["home"],
        "home_sub": guest["home"] / "sub",
        "project": guest["project"],
        "workspace": guest["workspace"],
        "workspace_sub": guest["workspace"] / "sub",
        "tmp": guest["tmp"],
        "build": guest["build"],
        "etc": "/etc/hostname" if Path("/etc/hostname").exists() else "/etc",
        "trash_inside": inner,
        "relative": "tmp/probe",
        "missing": guest["tmp"] / "nope",
    }
    with pytest.raises(ValueError, match=message):
        do_trash(gt, guest, raw[name])


def test_refuses_mount_point_and_anything_containing_one(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    (guest["tmp"] / "probe/vol").mkdir()
    mounts = frozenset({Path("/"), guest["tmp"] / "probe/vol"})
    for raw in (guest["tmp"] / "probe/vol", guest["tmp"] / "probe"):
        with pytest.raises(ValueError, match="mount point"):
            do_trash(gt, guest, raw, mounts=mounts)


def test_refuses_a_path_on_another_filesystem_than_its_root(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    (guest["tmp"] / "vol/inner").mkdir(parents=True)
    mounts = frozenset({Path("/"), guest["tmp"] / "vol"})
    with pytest.raises(ValueError, match="another filesystem"):
        do_trash(gt, guest, guest["tmp"] / "vol/inner", mounts=mounts)
    assert (guest["tmp"] / "vol/inner").exists()


def test_volume_root_accepts_its_own_children(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    (guest["build"] / "obj").mkdir()
    mounts = frozenset(
        {Path("/"), guest["build"]}
    )  # /build is a volume: the root, not the child
    assert do_trash(gt, guest, guest["build"] / "obj", mounts=mounts).exists()


def test_refuses_an_unsafe_trash_dir(gt: ModuleType, guest: dict[str, Path]) -> None:
    (guest["tmp"] / f".Trash-{UID}").symlink_to(guest["home"])
    with pytest.raises(ValueError, match="private directory"):
        do_trash(gt, guest, guest["tmp"] / "probe")
    assert (guest["tmp"] / "probe").exists()


def test_mount_points_parses_escaped_fields(gt: ModuleType) -> None:
    line = "36 35 98:0 / /build rw - ext4 /dev/x rw\n37 35 0:1 / /a\\040b rw - tmpfs t rw\n"
    assert gt.mount_points(line) == {Path("/build"), Path("/a b")}


def trashed_at(gt: ModuleType, guest: dict[str, Path], now_ns: int) -> Path:
    dest = gt.trash(
        str(guest["tmp"] / "probe"),
        now_ns,
        roots=roots(guest),
        mounts=frozenset(),
        home=guest["home"],
        uid=UID,
    )
    return dest


def test_purge_keeps_young_entries_and_deletes_old_ones(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    dest = trashed_at(gt, guest, NOW_NS - 8 * DAY_NS)
    young = guest["tmp"] / "fresh"
    young.mkdir()
    (young / "f").write_text("y")
    young_dest = gt.trash(
        str(young),
        NOW_NS - DAY_NS,
        roots=roots(guest),
        mounts=frozenset(),
        home=guest["home"],
        uid=UID,
    )
    done, problems = gt.purge(NOW_NS, 7, roots=roots(guest), uid=UID)
    assert problems == []
    assert [entry for entry, _ in done] == [dest]
    assert done[0][1] >= 100_000  # allocated bytes of the deleted tree
    assert not dest.exists() and young_dest.exists()
    trash_info = guest["tmp"] / f".Trash-{UID}/info"
    assert not (trash_info / f"{dest.name}.trashinfo").exists()
    assert (trash_info / f"{young_dest.name}.trashinfo").exists()


def test_purge_dry_run_deletes_nothing_and_keep_zero_empties(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    dest = trashed_at(gt, guest, NOW_NS)
    assert gt.purge(NOW_NS, 7, roots=roots(guest), uid=UID) == ([], [])
    assert gt.purge(NOW_NS, 0, roots=roots(guest), uid=UID, dry_run=True)[0]
    assert dest.exists()
    assert gt.purge(NOW_NS, 0, roots=roots(guest), uid=UID)[0]
    assert not dest.exists()


def test_streamed_bundle_runs_like_the_task_sends_it(tmp_path: Path) -> None:
    sed = subprocess.run(
        ["sed", '/^if __name__ == "__main__":$/,$d', str(PC_SCRIPT)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    bundle = sed + SCRIPT.read_text()
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-", "trash", str(tmp_path / "missing")],
        input=bundle,
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 1
    assert "no such file or directory" in run.stderr
    usage = subprocess.run(
        [sys.executable, "-I", "-B", "-"],
        input=bundle,
        capture_output=True,
        text=True,
        check=False,
    )
    assert usage.returncode == 2


@pytest.mark.parametrize(
    ("env", "code", "text"),
    [
        ({"usage_path": "rel/path"}, 1, "absolute"),
        ({"usage_path": "/tmp/a\tb"}, 1, "control characters"),
        ({}, 2, "give a path"),
        ({"usage_purge": "true", "usage_path": "/tmp/x"}, 2, "takes no path"),
        ({"usage_purge": "true", "usage_keep_days": "soon"}, 2, "number of days"),
    ],
)
def test_task_rejects_bad_input_before_touching_docker(
    env: dict[str, str], code: int, text: str
) -> None:
    run = subprocess.run(
        ["bash", str(TASK)],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == code
    assert text in run.stderr


def test_one_bad_entry_never_blocks_the_rest_of_the_purge(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    dest = trashed_at(gt, guest, NOW_NS - 9 * DAY_NS)
    info = guest["tmp"] / f".Trash-{UID}/info"
    (info / "a-bad.trashinfo").write_bytes(b"\xff\xfe")  # sorts first; not UTF-8
    (info / "b-nodate.trashinfo").write_text("[Trash Info]\nPath=/x\n")
    (info / "c-dir.trashinfo").mkdir()
    done, problems = gt.purge(NOW_NS, 7, roots=roots(guest), uid=UID)
    assert [entry for entry, _ in done] == [dest]
    assert not dest.exists()
    assert len(problems) == 3
    assert any("no readable DeletionDate" in p for p in problems)


def test_a_foreign_or_unsafe_trash_dir_skips_only_its_root(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    dest = trashed_at(gt, guest, NOW_NS - 9 * DAY_NS)
    (guest["vartmp"] / f".Trash-{UID}").mkdir(mode=0o755)
    (guest["vartmp"] / f".Trash-{UID}").chmod(0o755)
    done, problems = gt.purge(NOW_NS, 7, roots=(guest["vartmp"], guest["tmp"]), uid=UID)
    assert [entry for entry, _ in done] == [dest]
    assert len(problems) == 1 and "root skipped" in problems[0]


def test_purge_never_follows_a_symlinked_files_dir(
    gt: ModuleType, guest: dict[str, Path]
) -> None:
    victim = guest["home"] / "victim"
    victim.mkdir()
    (victim / "keep").write_text("precious")
    trash_dir = guest["tmp"] / f".Trash-{UID}"
    (trash_dir / "info").mkdir(parents=True, mode=0o700)
    trash_dir.chmod(0o700)
    (trash_dir / "files").symlink_to(victim)
    (trash_dir / "info/keep.trashinfo").write_text(
        "[Trash Info]\nDeletionDate=2000-01-01T00:00:00\n"
    )
    done, problems = gt.purge(NOW_NS, 0, roots=roots(guest), uid=UID)
    assert (victim / "keep").read_text() == "precious"
    assert done == [] and problems


def test_never_trash_follows_symlinks(
    gt: ModuleType, guest: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    (guest["build"] / "ws").mkdir()
    (guest["workspace"].parent / "wslink").symlink_to(guest["build"] / "ws")
    monkeypatch.setattr(gt, "NEVER_TRASH", (guest["workspace"].parent / "wslink",))
    with pytest.raises(ValueError, match="protected"):
        do_trash(gt, guest, guest["build"] / "ws")


def test_mount_points_decodes_any_octal_escape(gt: ModuleType) -> None:
    assert gt.mount_points("1 2 0:1 / /a\\012b rw - tmpfs t rw\n") == {Path("/a\nb")}
