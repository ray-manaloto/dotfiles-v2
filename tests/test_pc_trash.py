"""pc:trash (the sanctioned remote soft-delete) and the dcg repro fixtures from #116."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import IO
from urllib.parse import quote

import pytest

ROOT = Path(__file__).resolve().parents[1]
TASK = ROOT / "tasks/pc/trash"
SCRIPT = ROOT / "tasks/py/pc_trash.py"
REPRO = ROOT / "tasks/py/dcg_repro.py"
FIXTURES = ROOT / "tests/fixtures/dcg"
NOW_NS = 1_795_000_000_123_456_789
STAMP = re.compile(r"\.\d{8}T\d{6}\.123456789[+-]\d{4}$")


@pytest.fixture
def pc_trash() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pc_trash", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / "dev/tmp/probe").mkdir(parents=True)
    (home / "dev/tmp/probe/out.txt").write_text("x")
    (home / ".local/share/Trash/files/old").mkdir(parents=True)
    for folder in PROTECTED_DIRS:
        (home / folder).mkdir(parents=True, exist_ok=True)
    (home / ".ssh/id_ed25519").write_text("k")
    (home / ".local/bin/mise").write_text("m")
    (home / ".bashrc").write_text("b")
    return home.resolve()


PROTECTED_DIRS = (
    ".ssh",
    ".gnupg",
    ".config/fnox",
    ".config/mise/conf.d",
    ".config/dcg",
    ".local/bin",
    ".local/share/mise/installs",
    "dev/dotfiles-v2/unix",
)


@pytest.mark.parametrize(
    "raw", ["~/dev/tmp/probe", "dev/tmp/probe", "~/dev/../dev/tmp/probe"]
)
def test_trash_moves_with_stamp_and_info(
    pc_trash: ModuleType, home: Path, raw: str
) -> None:
    dest = pc_trash.trash(raw, home, NOW_NS)
    assert dest.parent == home / ".local/share/Trash/files"
    assert dest.name.startswith("probe.") and STAMP.search(dest.name)
    assert (dest / "out.txt").read_text() == "x"
    assert not (home / "dev/tmp/probe").exists()
    info = (home / f".local/share/Trash/info/{dest.name}.trashinfo").read_text()
    lines = info.splitlines()
    assert lines[:2] == ["[Trash Info]", f"Path={quote(str(home / 'dev/tmp/probe'))}"]
    assert re.fullmatch(r"DeletionDate=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", lines[2])


def test_trash_absolute_path_with_space_and_collision(
    pc_trash: ModuleType, home: Path
) -> None:
    first = pc_trash.trash(str(home / "dev/tmp/probe"), home, NOW_NS)
    (home / "dev/tmp/probe").mkdir()
    second = pc_trash.trash("~/dev/tmp/probe", home, NOW_NS)
    assert second.name == f"{first.name}.1" and first.is_dir() and second.is_dir()
    (home / "dev/a b").write_text("y")
    spaced = pc_trash.trash("~/dev/a b", home, NOW_NS)
    info = (home / f".local/share/Trash/info/{spaced.name}.trashinfo").read_text()
    assert f"Path={quote(str(home))}/dev/a%20b\n" in info


def test_trash_moves_symlink_not_target(pc_trash: ModuleType, home: Path) -> None:
    (home / "dev/link").symlink_to(home / ".ssh")
    dest = pc_trash.trash("~/dev/link", home, NOW_NS)
    assert dest.is_symlink() and (home / ".ssh/id_ed25519").exists()


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        "~",
        "/",
        "~root/x",
        "../outside",
        "~/dev/../../outside",
        "~/nope",
        "~/nope/deeper",
        "~/.local",
        "~/.local/share/Trash",
        "~/.local/share/Trash/files/old",
    ],
)
def test_trash_refuses(
    pc_trash: ModuleType, home: Path, raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pytest's tmp_path can itself sit under /tmp, which is now a trashable root.
    monkeypatch.setattr(pc_trash, "TMP_ROOTS", ())
    (home.parent / "outside").mkdir()
    before = sorted(p.relative_to(home.parent) for p in home.parent.rglob("*"))
    with pytest.raises((ValueError, OSError)):
        pc_trash.trash(raw, home, NOW_NS)
    assert sorted(p.relative_to(home.parent) for p in home.parent.rglob("*")) == before


@pytest.mark.parametrize(
    "raw",
    [
        # Top-level entries: `pc:trash dev` would take the whole checkout tree.
        "dev",
        "~/dev",
        "~/.bashrc",
        "~/.ssh",
        "~/.config",
        "~/.local",
        # Protected paths, what is inside them, and what contains them.
        "~/.ssh/id_ed25519",
        "~/.gnupg",
        "~/.config/fnox",
        "~/.config/mise",
        "~/.config/mise/conf.d",
        "~/.config/dcg",
        "~/.local/bin",
        "~/.local/bin/mise",
        "~/.local/share",
        "~/.local/share/mise",
        "~/.local/share/mise/installs",
        "~/.local/share/Trash",
        "~/.local/share/Trash/files/old",
        "~/dev/dotfiles-v2",
        "dev/dotfiles-v2/unix",
    ],
)
def test_trash_refuses_protected(pc_trash: ModuleType, home: Path, raw: str) -> None:
    before = sorted(home.rglob("*"))
    with pytest.raises(ValueError, match=r"protected|top-level"):
        pc_trash.trash(raw, home, NOW_NS)
    assert sorted(home.rglob("*")) == before


def test_trash_refuses_symlinked_protected_target(
    pc_trash: ModuleType, home: Path
) -> None:
    # ~/.config/mise links into a checkout under another name; trashing the checkout breaks it.
    (home / "dev/other/mise").mkdir(parents=True)
    (home / ".config/mise/conf.d").rmdir()
    (home / ".config/mise").rmdir()
    (home / ".config/mise").symlink_to(home / "dev/other/mise")
    for raw in ("~/dev/other", "~/dev/other/mise"):
        with pytest.raises(ValueError, match=re.escape("protected ~/.config/mise")):
            pc_trash.trash(raw, home, NOW_NS)
    assert (home / "dev/other/mise").is_dir()


@pytest.mark.parametrize(
    ("code", "raised"), [(errno.EXDEV, ValueError), (errno.EACCES, PermissionError)]
)
def test_trash_rename_failure_cleans_up(
    pc_trash: ModuleType,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    raised: type[Exception],
) -> None:
    def fail(src: str, dest: str, **_dir_fds: int) -> None:
        raise OSError(code, os.strerror(code), src)

    monkeypatch.setattr(pc_trash, "_renameat2", lambda: None)
    monkeypatch.setattr(pc_trash, "_RACY_FALLBACK_OK", True)
    monkeypatch.setattr(pc_trash.os, "rename", fail)
    with pytest.raises(raised):
        pc_trash.trash("~/dev/tmp/probe", home, NOW_NS)
    assert (home / "dev/tmp/probe/out.txt").exists()
    assert not list((home / ".local/share/Trash/info").iterdir())


def test_trashinfo_write_failure_leaves_no_partial_file(
    pc_trash: ModuleType, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.fdopen

    class Failing:
        def __init__(self, fh: IO[str]) -> None:
            self.fh = fh

        def __enter__(self) -> Failing:
            return self

        def __exit__(self, *exc: object) -> None:
            self.fh.close()

        def write(self, _text: str) -> None:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(pc_trash.os, "fdopen", lambda *a, **k: Failing(real(*a, **k)))
    with pytest.raises(OSError):
        pc_trash.trash("~/dev/tmp/probe", home, NOW_NS)
    assert (home / "dev/tmp/probe/out.txt").exists()
    assert not list((home / ".local/share/Trash/info").iterdir())


def test_collision_never_overwrites_existing_destination(
    pc_trash: ModuleType, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    taken = home / f".local/share/Trash/files/probe.{pc_trash.stamp(NOW_NS)}"
    taken.mkdir()
    (taken / "keep").write_text("k")
    real = os.path.lexists
    calls = iter([False])
    # The first existence check is blind (a racing writer), so only the move can notice.
    monkeypatch.setattr(
        pc_trash.os.path, "lexists", lambda p: next(calls, None) or real(p)
    )
    dest = pc_trash.trash("~/dev/tmp/probe", home, NOW_NS)
    assert dest.name == f"{taken.name}.1"
    assert (taken / "keep").read_text() == "k" and not (taken / "out.txt").exists()
    assert (dest / "out.txt").read_text() == "x"
    infos = {p.name for p in (home / ".local/share/Trash/info").iterdir()}
    assert infos == {f"{dest.name}.trashinfo"}


@pytest.fixture
def tmp_root(
    pc_trash: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A stand-in for /tmp that is outside the fixture home."""
    root = (tmp_path / "shared-tmp").resolve()
    root.mkdir()
    monkeypatch.setattr(pc_trash, "TMP_ROOTS", (root,))
    return root


def _exdev_from(
    pc_trash: ModuleType, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make a rename out of *root* fail with EXDEV, as /tmp (tmpfs) does towards the home Trash.

    A rename between two different directory fds is the cross-device one; the staging copy is
    renamed inside the Trash directory (one fd), which really works.
    """
    real = pc_trash.move_noreplace

    def move(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
        if src_fd != dst_fd:
            raise OSError(errno.EXDEV, os.strerror(errno.EXDEV), src_name)
        real(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(pc_trash, "move_noreplace", move)


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _scratch(root: Path) -> Path:
    scratch = root / "g9proof"
    (scratch / "sub").mkdir(parents=True)
    (scratch / "sub/f.txt").write_text("payload")
    (scratch / "link").symlink_to("sub/f.txt")
    return scratch


def test_tmp_path_is_trashed_with_info(
    pc_trash: ModuleType, home: Path, tmp_root: Path
) -> None:
    scratch = _scratch(tmp_root)
    dest = pc_trash.trash(str(scratch), home, NOW_NS)
    assert not scratch.exists()
    assert dest.parent == home / ".local/share/Trash/files"
    assert (dest / "sub/f.txt").read_text() == "payload"
    assert (dest / "link").readlink() == Path("sub/f.txt")
    record = (home / f".local/share/Trash/info/{dest.name}.trashinfo").read_text()
    assert f"Path={scratch}\n" in record


def test_tmp_cross_device_copies_verifies_then_removes(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    dest = pc_trash.trash(str(scratch), home, NOW_NS)
    assert not scratch.exists()
    assert (dest / "sub/f.txt").read_text() == "payload"
    assert (dest / "link").is_symlink()


def test_tmp_cross_device_failed_verify_keeps_source(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    monkeypatch.setattr(pc_trash, "_verify_copy", lambda *args: False)
    scratch = _scratch(tmp_root)
    with pytest.raises(OSError):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "sub/f.txt").read_text() == "payload"
    assert not list((home / ".local/share/Trash/info").iterdir())
    assert [p.name for p in (home / ".local/share/Trash/files").iterdir()] == ["old"]


def test_tmp_copy_never_touches_a_destination_it_did_not_create(
    pc_trash: ModuleType, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    taken = tmp_root.parent / "taken"
    taken.mkdir()
    (taken / "keep").write_text("k")
    target = pc_trash.Pinned(scratch, tmp_root)
    parent_fd = os.open(taken.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            pc_trash.move_or_copy(target, parent_fd, "taken")
    finally:
        os.close(parent_fd)
        target.close()
    assert (taken / "keep").read_text() == "k"
    assert not [p for p in taken.parent.iterdir() if p.name.startswith(".partial")]
    assert (scratch / "sub/f.txt").read_text() == "payload"


def test_tmp_read_only_dir_is_trashed_and_info_kept(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    (scratch / "sub").chmod(0o555)
    try:
        dest = pc_trash.trash(str(scratch), home, NOW_NS)
    finally:
        for path in (tmp_root, home):
            for sub in path.rglob("sub"):
                sub.chmod(0o755)
    assert not scratch.exists()
    assert (home / f".local/share/Trash/info/{dest.name}.trashinfo").exists()
    assert not [p for p in dest.parent.iterdir() if p.name.startswith(".partial")]


def test_tmp_source_changed_during_copy_keeps_source_and_info(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    real = pc_trash._verify_copy

    def late_writer(*args: object) -> bool:
        verdict = real(*args)
        (scratch / "late.txt").write_text("new")  # lands after the copy was verified
        return verdict

    monkeypatch.setattr(pc_trash, "_verify_copy", late_writer)
    with pytest.raises(pc_trash.KeptSource, match="not fully removed"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "late.txt").read_text() == "new"
    assert list((home / ".local/share/Trash/info").iterdir())


def test_tmp_refuses_a_tree_that_contains_home(
    pc_trash: ModuleType, tmp_root: Path
) -> None:
    nested = tmp_root / "r/home"
    (nested / "x").mkdir(parents=True)
    with pytest.raises(ValueError, match="contains the home directory"):
        pc_trash.trash(str(tmp_root / "r"), nested, NOW_NS)


def test_tmp_refuses_mount_point_inside_the_tree(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = _scratch(tmp_root)
    real = pc_trash._lstat

    def lstat(name: str, dir_fd: int) -> os.stat_result:
        info = real(name, dir_fd)
        if name != "sub":
            return info
        fields = list(info)
        fields[2] += 1  # st_dev
        return os.stat_result(fields)

    monkeypatch.setattr(pc_trash, "_lstat", lstat)
    with pytest.raises(ValueError, match="another filesystem"):
        pc_trash.trash(str(scratch), home, NOW_NS)


def test_tmp_removal_never_widens_a_directory_above_the_source(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    parent = tmp_root / "par"
    (parent / "c").mkdir(parents=True)
    (parent / "c/f").write_text("x")
    parent.chmod(0o555)
    try:
        with pytest.raises(pc_trash.KeptSource):
            pc_trash.trash(str(parent / "c"), home, NOW_NS)
        assert stat_mode(parent) == 0o555
    finally:
        parent.chmod(0o755)


def test_tmp_refuses_path_owned_by_another_user(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = _scratch(tmp_root)
    # Not the file's real owner: the same effect as a tree that belongs to someone else.
    monkeypatch.setattr(pc_trash.os, "geteuid", lambda: os.lstat(scratch).st_uid + 1)
    with pytest.raises(ValueError, match="not owned by the invoking user"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "sub/f.txt").exists()


def test_tmp_refuses_foreign_entry_beneath_owned_dir(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = _scratch(tmp_root)
    real = pc_trash._lstat
    deep = scratch / "sub/f.txt"

    def lstat(name: str, dir_fd: int) -> os.stat_result:
        info = real(name, dir_fd)
        if name != "f.txt":
            return info
        fields = list(info)
        fields[4] += 1  # st_uid
        return os.stat_result(fields)

    monkeypatch.setattr(pc_trash, "_lstat", lstat)
    with pytest.raises(ValueError, match="not owned"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert deep.exists()


@pytest.mark.parametrize("target", ["/etc/passwd", "../../outside"])
def test_tmp_refuses_symlink_escaping_the_roots(
    pc_trash: ModuleType, home: Path, tmp_root: Path, target: str
) -> None:
    scratch = _scratch(tmp_root)
    (tmp_root.parent / "outside").write_text("o")
    (scratch / "evil").symlink_to(target)
    with pytest.raises(ValueError, match="symlink escapes"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "evil").is_symlink()


def test_tmp_refuses_parent_symlink_into_system_dir(
    pc_trash: ModuleType, home: Path, tmp_root: Path
) -> None:
    (tmp_root / "etc-link").symlink_to("/etc")
    with pytest.raises(ValueError, match="only paths inside"):
        pc_trash.trash(str(tmp_root / "etc-link/passwd"), home, NOW_NS)


@pytest.mark.parametrize(
    "raw", ["{root}", "{root}/../elsewhere", "/etc/passwd", "/etc"]
)
def test_tmp_refuses_root_dotdot_and_system_paths(
    pc_trash: ModuleType, home: Path, tmp_root: Path, raw: str
) -> None:
    (tmp_root.parent / "elsewhere").mkdir()
    with pytest.raises(ValueError, match="only paths inside"):
        pc_trash.trash(raw.format(root=tmp_root), home, NOW_NS)
    assert tmp_root.exists() and (tmp_root.parent / "elsewhere").exists()


def test_tmp_refuses_fifo(pc_trash: ModuleType, home: Path, tmp_root: Path) -> None:
    scratch = _scratch(tmp_root)
    os.mkfifo(scratch / "pipe")
    with pytest.raises(ValueError, match="not a regular file"):
        pc_trash.trash(str(scratch), home, NOW_NS)


def test_real_tmp_roots_are_the_documented_ones(pc_trash: ModuleType) -> None:
    assert (Path("/tmp"), Path("/var/tmp")) == pc_trash.TMP_ROOTS


@pytest.mark.parametrize("bad", ["a\nb", "a\tb", "a\x7fb", "a\x01b"])
def test_task_rejects_control_characters_before_ssh(
    stub_env: dict[str, str], bad: str
) -> None:
    out = _task("--host", "fixture", f"~/dev/tmp/{bad}", env=stub_env)
    assert out.returncode == 1 and "control characters" in out.stderr
    assert not Path(stub_env["PC_CALLS"]).exists()


def test_script_runs_as_streamed_stdin(home: Path) -> None:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", "-B", "-", *args],
            input=SCRIPT.read_text(),
            text=True,
            capture_output=True,
            env={"HOME": str(home), "PATH": os.defpath},
            check=False,
        )

    ok = run("~/dev/tmp/probe")
    assert ok.returncode == 0 and "pc:trash: moved ~/dev/tmp/probe to " in ok.stdout
    bad = run("~")
    assert bad.returncode == 1 and bad.stderr.startswith("pc:trash: ")
    assert run().returncode == 2


def test_task_is_executable_in_git() -> None:
    mode = subprocess.check_output(
        ["git", "-C", ROOT, "ls-files", "-s", TASK], text=True
    )
    assert mode.startswith("100755 ")


@pytest.fixture
def stub_env(tmp_path: Path) -> dict[str, str]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$PC_CALLS"\ncat > "$PC_STDIN"\n')
    ssh.chmod(0o755)
    return {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "PC_CALLS": str(tmp_path / "calls"),
        "PC_STDIN": str(tmp_path / "stdin"),
    }


def _task(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    # The same command the shebang runs, so a lost working-tree exec bit cannot mask a failure.
    return subprocess.run(
        ["usage", "exec", "bash", str(TASK), *args],
        text=True,
        capture_output=True,
        env=env,
    )


def test_task_usage_and_dry_run(stub_env: dict[str, str]) -> None:
    subprocess.run(["usage", "lint", "-W", "-q", TASK], check=True)
    local = f"{stub_env['HOME']}/dev/tmp/probe"
    for args, host in [([], "pc"), (["--host", "fixture"], "fixture")]:
        out = _task("--dry-run", *args, local, env=stub_env)
        assert out.returncode == 0, out.stderr
        assert f"pc:trash dry-run ({host}): move ~/dev/tmp/probe into" in out.stdout
    assert _task("--dry-run", env=stub_env).returncode != 0
    assert not Path(stub_env["PC_CALLS"]).exists()


def test_task_streams_script_with_quoted_path(stub_env: dict[str, str]) -> None:
    out = _task("--host", "fixture", "~/dev/tmp/a b", env=stub_env)
    assert out.returncode == 0, out.stderr
    calls = Path(stub_env["PC_CALLS"]).read_text().splitlines()
    assert len(calls) == 1
    assert calls[0].startswith("-o BatchMode=yes -- fixture /usr/bin/python3 -I -B - ")
    # ssh hands the remote command to the login shell, which must see one literal word.
    assert shlex.split(calls[0])[-1] == "~/dev/tmp/a b"
    assert Path(stub_env["PC_STDIN"]).read_text() == SCRIPT.read_text()


def test_dcg_fixtures_cover_both_repros() -> None:
    cases = {p.stem: json.loads(p.read_text()) for p in FIXTURES.glob("*.json")}
    heredocs = {"quoted-heredoc-find-delete", "quoted-heredoc-find-exec-rm"}
    assert {"ssh-inline-trash-mv", *heredocs} <= cases.keys()
    for case in cases.values():
        assert case["issue"] == 116 and case["expect"] in ("allow", "block")
        assert isinstance(case["command"], str) and case["command"]
    assert cases["ssh-inline-trash-mv"]["command"].startswith("ssh pc 'mv ")
    for stem in heredocs:
        command = cases[stem]["command"]
        assert command.startswith("cat >> task_plan.md <<'EOF'\n")
        # One trigger per fixture, so a block names exactly one cause.
        assert command.count("find ") == 1 and command.count("\n") == 2
        control = cases[stem.replace("quoted-", "bash-")]
        assert control["expect"] == "block" and control["command"].startswith(
            "bash <<'EOF'\n"
        )


def _repro(
    tmp_path: Path, fake: str | None, *args: str
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    if fake is not None:
        dcg = tmp_path / "dcg"
        dcg.write_text("#!/bin/sh\n" + fake)
        dcg.chmod(0o755)
        env["DCG_BIN"] = str(dcg)
    return subprocess.run(
        [sys.executable, "-I", "-B", str(REPRO), *args],
        text=True,
        capture_output=True,
        env=env,
    )


# dcg 0.17.2's deny shape: a banner first, the rule ID on a later `Rule:` line.
DENY = json.dumps(
    {
        "hookSpecificOutput": {
            "permissionDecision": "deny",
            "permissionDecisionReason": "BLOCKED by dcg\n\nReason: x\n\n"
            "Rule: core.filesystem:mv-sensitive-source-root-home\n",
        }
    }
)
# Blocks the ssh repro and the bash-heredoc controls; allows everything else.
FAKE_DCG = (
    f"in=$(cat)\ncase $in in *'ssh pc'*|*'bash <<'*) printf '%s\\n' '{DENY}';; esac\n"
)


def _statuses(stdout: str) -> dict[str, str]:
    rows = (line.split(maxsplit=2) for line in stdout.splitlines() if line[:1] != " ")
    return {stem.rstrip(":"): f"{status} {rest}" for status, stem, rest in rows}


def test_dcg_repro_reports_blocked_fixture(tmp_path: Path) -> None:
    out = _repro(tmp_path, FAKE_DCG)
    assert out.returncode == 1, out.stderr
    rows = _statuses(out.stdout)
    assert rows["ssh-inline-trash-mv"] == (
        "REPRO block (expected allow) [core.filesystem:mv-sensitive-source-root-home]"
    )
    assert rows["bash-heredoc-find-delete"].startswith("OK block (expected block)")
    assert rows["quoted-heredoc-find-delete"] == "OK allow (expected allow)"
    assert len(rows) == len(list(FIXTURES.glob("*.json")))
    assert [s for s, row in rows.items() if row.startswith("REPRO")] == [
        "ssh-inline-trash-mv"
    ]
    assert "| BLOCKED by dcg" not in out.stdout
    verbose = _repro(tmp_path, FAKE_DCG, "--verbose")
    assert (
        "       | Rule: core.filesystem:mv-sensitive-source-root-home\n"
        in verbose.stdout
    )
    assert _repro(tmp_path, FAKE_DCG, "--bogus").returncode == 2


def test_dcg_repro_passes_when_fixed_and_fails_closed(tmp_path: Path) -> None:
    fixed = _repro(tmp_path, "cat >/dev/null\n")
    # An allow-everything dcg fixes the repro but breaks the bash-heredoc controls.
    assert fixed.returncode == 1
    assert {s for s, row in _statuses(fixed.stdout).items() if "REPRO" in row} == {
        "bash-heredoc-find-delete",
        "bash-heredoc-find-exec-rm",
    }
    healed = _repro(tmp_path, FAKE_DCG.replace("*'ssh pc'*|", ""))
    assert healed.returncode == 0 and "REPRO" not in healed.stdout, healed.stdout
    broken = _repro(tmp_path, "echo 'mise ERROR dcg is not installed' >&2\nexit 1\n")
    assert broken.returncode == 2 and "dcg exited 1" in broken.stderr
    assert _repro(tmp_path, None).returncode == 2


# --- TOCTOU: the target must be the object that was validated (G25, #533 F1) ----------------


def _swap_after_validation(
    pc_trash: ModuleType, monkeypatch: pytest.MonkeyPatch, swap: Callable[[], None]
) -> None:
    """Run *swap* once, right after validation and before the move (`reserve` sits between)."""
    real = pc_trash.reserve
    fired: list[bool] = []

    def reserve(*args: object, **kwargs: object) -> tuple[str, int]:
        if not fired:
            fired.append(True)
            swap()
        return real(*args, **kwargs)

    monkeypatch.setattr(pc_trash, "reserve", reserve)


@pytest.fixture(params=["home", "tmp"])
def arena(
    request: pytest.FixtureRequest,
    pc_trash: ModuleType,
    home: Path,
    tmp_root: Path,
) -> tuple[Path, Path]:
    """(base directory that holds `outer/victim`, home): both a home path and a scratch path."""
    base = home / "dev/tmp" if request.param == "home" else tmp_root
    (base / "outer/victim").mkdir(parents=True)
    (base / "outer/victim/mine.txt").write_text("mine")
    return base, home


def _decoy(base: Path) -> Path:
    decoy = base.parent / f"g25-decoy-{base.name}"
    (decoy / "victim").mkdir(parents=True)
    (decoy / "victim/decoy.txt").write_text("decoy")
    return decoy


def test_ancestor_swapped_for_symlink_aborts_and_spares_the_decoy(
    pc_trash: ModuleType,
    arena: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, home = arena
    decoy = _decoy(base)

    def swap() -> None:
        (base / "outer").rename(base / "outer.moved")
        (base / "outer").symlink_to(decoy)

    _swap_after_validation(pc_trash, monkeypatch, swap)
    with pytest.raises(pc_trash.IdentityChanged, match="identity changed"):
        pc_trash.trash(str(base / "outer/victim"), home, NOW_NS)
    assert (decoy / "victim/decoy.txt").read_text() == "decoy"
    assert (base / "outer.moved/victim/mine.txt").read_text() == "mine"
    assert not list((home / ".local/share/Trash/info").iterdir())
    assert [p.name for p in (home / ".local/share/Trash/files").iterdir()] == ["old"]


def test_ancestor_swapped_for_another_directory_aborts(
    pc_trash: ModuleType,
    arena: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, home = arena

    def swap() -> None:
        (base / "outer").rename(base / "outer.moved")
        (base / "outer/victim").mkdir(parents=True)
        (base / "outer/victim/other.txt").write_text("other")

    _swap_after_validation(pc_trash, monkeypatch, swap)
    with pytest.raises(pc_trash.IdentityChanged):
        pc_trash.trash(str(base / "outer/victim"), home, NOW_NS)
    assert (base / "outer/victim/other.txt").read_text() == "other"
    assert (base / "outer.moved/victim/mine.txt").read_text() == "mine"


def test_target_swapped_for_another_object_aborts(
    pc_trash: ModuleType,
    arena: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, home = arena

    def swap() -> None:
        (base / "outer/victim").rename(base / "outer/victim.moved")
        (base / "outer/victim").mkdir()
        (base / "outer/victim/other.txt").write_text("other")

    _swap_after_validation(pc_trash, monkeypatch, swap)
    with pytest.raises(pc_trash.IdentityChanged):
        pc_trash.trash(str(base / "outer/victim"), home, NOW_NS)
    assert (base / "outer/victim/other.txt").read_text() == "other"
    assert (base / "outer/victim.moved/mine.txt").read_text() == "mine"


def test_target_swapped_inside_the_rename_window_is_moved_back(
    pc_trash: ModuleType,
    arena: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """verify() passes, then the entry is swapped just before the by-name rename."""
    base, home = arena
    real = pc_trash.Pinned.verify
    fired: list[bool] = []

    def verify_then_swap(self: object) -> None:
        real(self)
        if not fired:
            fired.append(True)
            (base / "outer/victim").rename(base / "outer/victim.moved")
            (base / "outer/victim").mkdir()
            (base / "outer/victim/other.txt").write_text("other")

    monkeypatch.setattr(pc_trash.Pinned, "verify", verify_then_swap)
    with pytest.raises(pc_trash.IdentityChanged, match="moved back"):
        pc_trash.trash(str(base / "outer/victim"), home, NOW_NS)
    assert (base / "outer/victim/other.txt").read_text() == "other"
    assert (base / "outer/victim.moved/mine.txt").read_text() == "mine"
    assert [p.name for p in (home / ".local/share/Trash/files").iterdir()] == ["old"]


def test_cross_device_source_swapped_after_copy_is_not_removed(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    real = pc_trash._verify_copy

    def swap_after_verify(*args: object) -> bool:
        verdict = real(*args)
        scratch.rename(tmp_root / "g25-moved")
        scratch.mkdir()
        (scratch / "newcomer.txt").write_text("not yours")
        return verdict

    monkeypatch.setattr(pc_trash, "_verify_copy", swap_after_verify)
    with pytest.raises(pc_trash.KeptSource, match="identity changed"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "newcomer.txt").read_text() == "not yours"
    assert (tmp_root / "g25-moved/sub/f.txt").read_text() == "payload"
    assert list((home / ".local/share/Trash/info").iterdir())  # the copy stays recorded


def test_cross_device_removal_never_deletes_an_entry_added_after_verification(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    scratch = _scratch(tmp_root)
    real = pc_trash._unchanged

    def unchanged_then_add(*args: object) -> bool:
        verdict = real(*args)
        (scratch / "sub/late.txt").write_text("added meanwhile")
        return verdict

    monkeypatch.setattr(pc_trash, "_unchanged", unchanged_then_add)
    with pytest.raises(pc_trash.KeptSource, match="not part of the verified copy"):
        pc_trash.trash(str(scratch), home, NOW_NS)
    assert (scratch / "sub/late.txt").read_text() == "added meanwhile"


def test_without_atomic_noreplace_rename_linux_fails_closed(
    pc_trash: ModuleType, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pc_trash, "_renameat2", lambda: None)
    monkeypatch.setattr(pc_trash, "_RACY_FALLBACK_OK", False)
    with pytest.raises(OSError, match="atomic no-replace"):
        pc_trash.trash("~/dev/tmp/probe", home, NOW_NS)
    assert (home / "dev/tmp/probe/out.txt").exists()
    assert not list((home / ".local/share/Trash/info").iterdir())


def test_swapped_object_that_cannot_be_moved_back_keeps_its_trashinfo(
    pc_trash: ModuleType,
    arena: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, home = arena
    real_verify = pc_trash.Pinned.verify
    real_move = pc_trash.move_noreplace
    fired: list[bool] = []

    def verify_then_swap(self: object) -> None:
        real_verify(self)
        if not fired:
            fired.append(True)
            (base / "outer/victim").rename(base / "outer/victim.moved")
            (base / "outer/victim").mkdir()

    def move(src_fd: int, src_name: str, dst_fd: int, dst_name: str) -> None:
        if fired and dst_name == "victim":  # the move back to the original name
            raise OSError(errno.EIO, os.strerror(errno.EIO), dst_name)
        real_move(src_fd, src_name, dst_fd, dst_name)

    monkeypatch.setattr(pc_trash.Pinned, "verify", verify_then_swap)
    monkeypatch.setattr(pc_trash, "move_noreplace", move)
    with pytest.raises(pc_trash.StrandedInTrash, match="could not be moved back"):
        pc_trash.trash(str(base / "outer/victim"), home, NOW_NS)
    infos = [p.name for p in (home / ".local/share/Trash/info").iterdir()]
    assert any(name.startswith("victim.") for name in infos)


def test_cross_device_copy_carries_extended_attributes(
    pc_trash: ModuleType, home: Path, tmp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """File and directory xattrs reach the Trash copy (faked, so it runs on any platform)."""
    _exdev_from(pc_trash, tmp_root, monkeypatch)
    store: dict[tuple[int, int], dict[str, bytes]] = {}

    def key(fd: int) -> tuple[int, int]:
        info = os.fstat(fd)
        return (info.st_dev, info.st_ino)

    def fake_list(fd: int) -> list[str]:
        return list(store.get(key(fd), {}))

    def fake_get(fd: int, name: str) -> bytes:
        return store[key(fd)][name]

    def fake_set(fd: int, name: str, value: bytes) -> None:
        store.setdefault(key(fd), {})[name] = value

    monkeypatch.setattr(pc_trash.os, "listxattr", fake_list, raising=False)
    monkeypatch.setattr(pc_trash.os, "getxattr", fake_get, raising=False)
    monkeypatch.setattr(pc_trash.os, "setxattr", fake_set, raising=False)
    scratch = _scratch(tmp_root)
    for path, value in ((scratch, b"dir"), (scratch / "sub/f.txt", b"file")):
        fd = os.open(path, os.O_RDONLY)
        try:
            fake_set(fd, "user.tag", value)
        finally:
            os.close(fd)
    dest = pc_trash.trash(str(scratch), home, NOW_NS)
    got = {}
    for path in (dest, dest / "sub/f.txt"):
        fd = os.open(path, os.O_RDONLY)
        try:
            got[path.name] = fake_get(fd, "user.tag")
        finally:
            os.close(fd)
    assert got[dest.name] == b"dir"
    assert got["f.txt"] == b"file"
