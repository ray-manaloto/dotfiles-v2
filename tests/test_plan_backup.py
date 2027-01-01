"""Exercise the archive and recovery code against isolated trees and disposable identities."""

import base64
import errno
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from compression import zstd

from offload import core, pack, plans, restore


@pytest.fixture
def policy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    for name in (
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_DIRS",
        "XDG_DATA_DIRS",
        "CLAUDE_CONFIG_DIR",
    ):
        monkeypatch.setenv(name, str(home if name == "HOME" else home / name))
    for name, sub in {
        "DEV": "",
        "REPOS": "github",
        "WORKTREE": "worktrees.noindex",
        "SCRATCH": "tmp",
    }.items():
        monkeypatch.setenv(f"DOTFILES_{name}_ROOT", str(home / "dev" / sub))
    monkeypatch.setenv("MISE_AUTO_INSTALL", "0")
    monkeypatch.setenv("MISE_NOT_FOUND_AUTO_INSTALL", "0")
    for directory in (
        "worktrees.noindex/repo/current/.planning",
        "github/ray-manaloto/project/.planning",
        "tmp/phase0-finish",
        "tmp/work-lead",
    ):
        (home / "dev" / directory).mkdir(parents=True)
    return core.load_policy()


def work_notes():
    return Path(os.environ["DOTFILES_SCRATCH_ROOT"]) / "work-lead"


def write(path, data=b"note"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def contents(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        files = {}
        for m in archive:
            stream = archive.extractfile(m)
            assert stream is not None
            files[m.name] = stream.read()
        return files


def packed(policy, base, host):
    stream = io.BytesIO()
    pack.pack(base, policy.plans.model_dump(), host, stream)
    return stream.getvalue()


def test_mac_selection(policy, tmp_path):
    home = Path.home()
    repos = Path(os.environ["DOTFILES_REPOS_ROOT"]).relative_to(home)
    folders = [
        "dev/worktrees.noindex/repo/a b/.planning",
        f"{repos}/ray-manaloto/project/.planning",
        ".claude/projects/-local-ray-manaloto-dotfiles-v2/memory",
        "dev/tmp/phase0-finish",
        "dev/tmp/session-sweep",
        "dev/tmp/work-lead",
    ]
    expected = {f"{d}/some file\nname.md": b"plan" for d in folders}
    for name, data in expected.items():
        write(home / name, data)
    note_dir = home / folders[-1]
    for name in (
        ".env",
        ".env.json",
        "OAuth.json",
        "login.json",
        "age.txt",
        "service_account.json",
        "private-key.yaml",
        "KEY-token.md",
        "more-credentials.txt",
        "secret.json",
        "cookie.yaml",
        "passwords.txt",
        "src/build.json",
        "out/report.txt",
        "agent.noindex/text.md",
        "node_modules/info.json",
        "x/.git/git.json",
        "x/readme.md",
        "repo/.git",
        "repo/docs/notes.md",
        "tool.exe",
        "transcript.jsonl",
        "sessions/uuid.jsonl",
        "chat/agent.json",
        "downloads/setup.md",
        "a.py",
        "document.zip",
        ".ssh/notes.md",
    ):
        write(note_dir / name)
    write(note_dir / "size.txt", b"0" * 5_000_001)
    write(home / "dev/worktrees.noindex/repo/a b/source.md")
    write(home / "dev/worktrees.noindex/skip.noindex/topic/.planning/private.md")
    write(home / "dev/worktrees.noindex/repo/tool.noindex/.planning/skip.md")
    write(home / ".claude/projects/-local-ray-manaloto-dotfiles-v2/other.jsonl")
    outside = write(tmp_path / "outside" / "lost.md")
    (note_dir / "link.md").symlink_to(outside)
    (note_dir / "linked").symlink_to(outside.parent, target_is_directory=True)
    (note_dir / "hard.md").hardlink_to(outside)
    os.mkfifo(note_dir / "fifo.txt")
    parent = home / "dev/worktrees.noindex/repo"
    write(tmp_path / "other" / ".planning" / "outside.md")
    (parent / "foreign").symlink_to(tmp_path / "other", target_is_directory=True)
    assert contents(packed(policy, home, "mac")) == expected


def test_pc_paths_are_distinct_and_narrow(policy, tmp_path):
    expected = {}
    for vol in ("dotfiles-v2-build", "another-build"):
        for folder in (
            "worktrees/workspace/topic/.planning",
            "worktrees/tools/vendor/.planning",
            "research/work-lead",
        ):
            name = f"{vol}/{folder}/decisions.md"
            write(tmp_path / name, vol.encode())
            expected[name] = vol.encode()
        write(tmp_path / vol / "worktrees/workspace/topic/README.md")
        write(tmp_path / vol / "research/work-lead/credentials.json")
    assert contents(packed(policy, tmp_path, "pc")) == expected


def test_empty_or_unreadable_input_fails(policy, tmp_path):
    with pytest.raises(SystemExit, match="no plan files"):
        packed(policy, tmp_path, "pc")


def test_credential_words_in_plan_names(policy):
    home = Path.home()
    worktrees = Path(os.environ["DOTFILES_WORKTREE_ROOT"]) / "repo"
    notes = [write(work_notes() / "author-notes.md")]
    notes.append(write(worktrees / "src/.planning/topic/findings.md"))
    notes.append(write(worktrees / "src/.planning/src/findings.md"))
    notes.append(write(worktrees / "src/.planning/tools/task_plan.md"))
    for slug in ("auth-refresh", "login-fix", "tokenizer", "credential-hardening"):
        folder = worktrees / slug / ".planning" / slug
        notes.append(write(folder / "findings.md"))
        notes.append(write(folder / "plan.json"))
        write(folder / "node_modules/readme.md")
        for name in (
            "token.json",
            ".env.txt",
            "credentials.txt",
            "settings.json",
            "account.yaml",
            "custom.toml",
            "data.jsonl",
        ):
            write(folder / name)
    write(work_notes() / "ordinary.md")
    assert set(contents(packed(policy, home, "mac"))) == {
        "dev/tmp/work-lead/ordinary.md",
        *(str(p.relative_to(home)) for p in notes),
    }


def test_credential_word_inside_a_text_file_name(policy, capsys):
    notes = [
        write(work_notes() / name)
        for name in ("github-token.md", "api key.md", "authority.txt", "tokenizer.tsv")
    ]
    for name in (
        "github-token.txt",
        "gh_token.txt",
        "credentials-backup.txt",
        "claude-login.txt",
        "google-service-account.old.tsv",
        "api key.txt",
        "private key.txt",
        "api.key.txt",
    ):
        write(work_notes() / name)
    assert set(contents(packed(policy, Path.home(), "mac"))) == {
        str(p.relative_to(Path.home())) for p in notes
    }
    assert "(left out: name=8 new-name=8)" in capsys.readouterr().err


@pytest.mark.parametrize("host", ["mac", "pc"])
def test_scratch_notes_exclude_settings(policy, tmp_path, host):
    base = Path.home() if host == "mac" else tmp_path
    if host == "pc":
        (base / "build/worktrees/repo/topic/.planning").mkdir(parents=True)
    folder = work_notes() if host == "mac" else base / "build/research"
    note = write(folder / "decisions.tsv")
    for name in ("settings.json", "config.yaml", "data.jsonl", "cli.toml", "user.yml"):
        write(folder / name, b'{"access_token":"not' + b'-real"}')
    assert contents(packed(policy, base, host)) == {
        str(note.relative_to(base)): b"note"
    }


@pytest.mark.parametrize(
    "failure", ["unset", "missing", "absent-root", "symlink", "git", "unreadable"]
)
def test_required_source_failure_prevents_publication(
    local, monkeypatch, capfd, failure
):
    root, _ = local
    worktrees = Path(os.environ["DOTFILES_WORKTREE_ROOT"])
    folder = worktrees / "repo/current/.planning"
    if failure == "unset":
        monkeypatch.delenv("DOTFILES_WORKTREE_ROOT")
    elif failure == "absent-root":
        monkeypatch.setenv("DOTFILES_WORKTREE_ROOT", str(worktrees / "absent"))
    elif failure == "missing":
        folder.rmdir()
    elif failure == "symlink":
        folder.rmdir()
        folder.symlink_to(work_notes(), target_is_directory=True)
    elif failure == "git":
        write(folder / ".git")
        write(folder / "lost.md")
        write(worktrees / "repo/other/.planning/ok.md")
    else:
        if os.getuid() == 0:
            pytest.skip("root ignores mode bits")
        (worktrees / "repo").chmod(0)
    try:
        with pytest.raises((subprocess.CalledProcessError, SystemExit)):
            plans.main("scheduled")
    finally:
        (worktrees / "repo").chmod(0o700)
    assert not list(root.rglob("*.age"))
    err = capfd.readouterr().err
    condition = "missing" if failure in ("unset", "absent-root") else failure
    assert any("WORKTREE_ROOT" in s and condition in s for s in err.splitlines())
    assert str(Path.home()) not in err and "local note" not in err


def test_everything_left_out_is_counted_and_a_lost_note_turns_the_check_red(
    local, monkeypatch, tmp_path, capfd
):
    root, _ = local
    monkeypatch.setattr(core, "default_offload_runner", lambda *_: (0, "{}", ""))
    notes = work_notes()
    write(notes / "oversized.md", b"x" * 5_000_001)
    write(notes / "raw.TSV", b"x" * 5_000_001)
    write(notes / "raw.txt", b"x" * 5_000_001)
    write(notes / "login.md")
    (notes / "alias.md").hardlink_to(write(tmp_path / "outside.md"))
    for name in ("src/probe.py", "tools/run.sh", "x/.git/HEAD", "Makefile", "a.py"):
        write(notes / name)
    plans.main()
    err = capfd.readouterr().err
    line = (
        "work-lead: present (left out: folder=3 kind=2 link=1 name=1 size=3"
        " new-link=1 new-name=1 new-size=1)"
    )
    assert line in err
    assert not any(s in err for s in ("oversized", "login", "alias", "probe", "raw"))
    receipt(archive(Path.home(), "pc", date.today()))
    (own,) = root.glob("mac-*.age")
    receipt(root / ".owned" / own.name)
    with pytest.raises(SystemExit, match="left out") as red:
        plans.main("check")
    assert line in str(red.value)
    # Declared names and raw data are still counted. They do not turn the check red.
    for name in ("oversized.md", "login.md", "alias.md"):
        (notes / name).unlink()
    write(notes / "secrets.md")
    for path in (own, root / ".owned" / own.name):
        path.unlink()
    plans.main()
    assert "kind=2 name=1 size=2)" in capfd.readouterr().err
    (own,) = root.glob("mac-*.age")
    receipt(root / ".owned" / own.name)
    plans.main("check")


def test_hard_links_inside_the_source_are_saved_once(policy, capsys):
    note = write(work_notes() / "a/note.md")
    (work_notes() / "b.md").hardlink_to(note)
    (work_notes() / "c").hardlink_to(note)
    settings = write(work_notes() / "credentials.json", b"inert")
    (work_notes() / "d.md").hardlink_to(settings)
    assert list(contents(packed(policy, Path.home(), "mac")).values()) == [b"note"]
    assert "(left out: kind=2 link=2 new-link=1)" in capsys.readouterr().err


def test_source_coverage_and_nested_failure(policy, capsys):
    write(work_notes() / "notes.md")
    root = Path(os.environ["DOTFILES_WORKTREE_ROOT"]) / "repo"
    (root / "linked").symlink_to(root / "current", target_is_directory=True)
    packed(policy, Path.home(), "mac")
    rows = capsys.readouterr().err.splitlines()
    for label, state in (
        ("WORKTREE_ROOT", "symlink"),
        ("REPOS_ROOT", "empty"),
        ("phase0-finish", "empty"),
        ("session-sweep", "optional"),
        ("work-lead", "present"),
        ("memory", "optional"),
    ):
        assert any(label in s and state in s for s in rows)
    if os.getuid() != 0:
        private = write(work_notes() / "private/blocked.md").parent
        private.chmod(0)
        try:
            with pytest.raises(SystemExit):
                packed(policy, Path.home(), "mac")
        finally:
            private.chmod(0o700)
        err = capsys.readouterr().err
        assert "work-lead" in err and "unreadable" in err and "private" not in err


def test_required_pc_pattern_and_optional_mac_link(policy, tmp_path, capsys):
    write(tmp_path / "main-build/research/decisions.md")
    with pytest.raises(SystemExit):
        packed(policy, tmp_path, "pc")
    assert "*/worktrees/*/*/.planning: missing" in capsys.readouterr().err
    write(work_notes() / "notes.md")
    optional = work_notes().with_name("session-sweep")
    optional.symlink_to(work_notes(), target_is_directory=True)
    assert len(contents(packed(policy, Path.home(), "mac"))) == 1
    assert (
        "session-sweep: optional missing (symlink refused)" in capsys.readouterr().err
    )


def test_required_pattern_cannot_be_downgraded(policy, capsys):
    write(work_notes() / "notes.md")
    rules = policy.plans.model_dump()
    pattern = rules["mac_optional"][0]
    rules["mac"].append(pattern)
    with pytest.raises(SystemExit):
        pack.pack(Path.home(), rules, "mac", io.BytesIO())
    err = capsys.readouterr().err
    assert err.count(pattern) == 1 and f"{pattern}: missing" in err


def test_read_error_identifies_source(policy, capsys, monkeypatch):
    write(work_notes() / "private.md")
    original = os.fdopen

    def faulty(fd, mode):
        f = original(fd, mode)

        def read(size):
            raise OSError(errno.EIO, "private read failure")

        f.read = read
        return f

    monkeypatch.setattr(os, "fdopen", faulty)
    with pytest.raises(SystemExit):
        packed(policy, Path.home(), "mac")
    err = capsys.readouterr().err
    assert "work-lead: unreadable" in err and "private" not in err


def test_does_not_read_an_archive_with_wrong_key(policy, tmp_path, monkeypatch):
    expected = disposable()[1]
    other = disposable()[0]
    script = recovery_cli(tmp_path, expected)
    monkeypatch.setattr(restore, "__file__", str(script))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(other)))
    calls = []
    original = restore.read

    def record(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(restore, "read", record)
    with pytest.raises(ValueError):
        restore.restore("check", str(tmp_path / "never-opened.age"))
    assert calls == ["age-keygen"]


def test_owner_tty_decodes_hex_without_key_arguments(
    policy, tmp_path, monkeypatch, capsys
):
    keyfile, recipient = disposable()
    script = recovery_cli(tmp_path, recipient)
    write(work_notes() / "owner.md")
    archive = encrypt(
        tmp_path / "notes.age", recipient, packed(policy, Path.home(), "mac")
    )
    assert "work-lead: present" in capsys.readouterr().err
    original = restore.read
    commands = []

    def fake_security(*args, **kwargs):
        commands.append(args[0])
        if args[0] == "/usr/bin/security":
            return keyfile.hex().encode() + b"\n"
        return original(*args, **kwargs)

    monkeypatch.setattr(restore, "__file__", str(script))
    monkeypatch.setattr(restore, "read", fake_security)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    restore.restore("check", archive)
    assert commands == ["/usr/bin/security", "age-keygen", "age"]
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("1 files OK\n", "")
    monkeypatch.setenv("SSH_CONNECTION", "remote")
    with pytest.raises(ValueError):
        restore.restore("check", archive)
    assert len(commands) == 3


def test_edit_during_read_invalidates_archive(policy, monkeypatch):
    note = write(work_notes() / "status.md", b"x" * 25000)
    original = tarfile.TarFile.addfile

    def race(archive, info, fileobj=None):
        original(archive, info, fileobj)
        old = note.stat()
        note.write_bytes(b"y" * old.st_size)
        os.utime(note, ns=(old.st_atime_ns, old.st_mtime_ns))

    monkeypatch.setattr(tarfile.TarFile, "addfile", race)
    with pytest.raises(SystemExit, match="changed"):
        packed(policy, Path.home(), "mac")


def disposable(*flags):
    keyfile = subprocess.run(
        ["age-keygen", *flags], capture_output=True, check=True
    ).stdout
    pub = subprocess.run(
        ["age-keygen", "-y"], input=keyfile, capture_output=True, check=True
    ).stdout.strip()
    return keyfile, pub.decode()


def recovery_cli(tmp_path, recipient):
    root = tmp_path / "recovery"
    script = root / "lib/offload/restore.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(restore.__file__, script)
    write(
        root / "assets/offload-policy.json",
        json.dumps({"age_recipient": recipient}).encode(),
    )
    return script


def recover(script, raw, *args):
    result = subprocess.run(
        [sys.executable, "-I", "-B", script, *args],
        input=raw,
        capture_output=True,
        timeout=15,
    )
    output = result.stdout + result.stderr
    if (raw and raw in output) or b"AGE-" + b"SECRET-KEY-" in output:
        pytest.fail("identity appeared in recovery output")
    return result


def encrypt(path, recipient, data):
    subprocess.run(
        ["age", "-r", recipient, "-o", path],
        input=data,
        check=True,
        capture_output=True,
    )
    return path


@pytest.mark.parametrize("flags", [(), ("-pq=false",)], ids=["default", "classic"])
def test_owner_check_stdin_and_selective_recovery(policy, tmp_path, flags):
    kf, recipient = disposable(*flags)
    script = recovery_cli(tmp_path, recipient)
    home = Path.home()
    first = Path("dev/tmp/work-lead/space here/line\nbreak.md")
    second = first.parent / "file.txt"
    sibling = Path("dev/tmp/work-lead/space here2/other.md")
    for name in (first, second, sibling):
        write(home / name, str(name).encode())
    archive = encrypt(
        tmp_path / "notes with spaces.age", recipient, packed(policy, home, "mac")
    )
    key = kf.splitlines()[-1]
    for raw in [
        key,
        kf,
        kf.hex().encode() + b"\n",
        base64.b64encode(kf),
        b'"' + key + b'"',
    ]:
        check = recover(script, raw, "check", archive)
        assert (check.returncode, check.stdout, check.stderr) == (
            0,
            b"3 files OK\n",
            b"",
        )
    listed = recover(script, kf, "list", archive)
    assert listed.returncode == 0
    assert {json.loads(line) for line in listed.stdout.splitlines()[:-1]} == {
        str(first),
        str(second),
        str(sibling),
    }
    for selection, expected in [(first, {first}), (first.parent, {first, second})]:
        output = tmp_path / f"restored-{len(expected)}"
        r = recover(script, kf, "restore", archive, selection, output)
        assert r.returncode == 0
        assert {
            f.relative_to(output): f.read_bytes()
            for f in output.rglob("*")
            if f.is_file()
        } == {n: str(n).encode() for n in expected}
        assert (
            recover(script, kf, "restore", archive, selection, output).returncode != 0
        )
    other, _ = disposable()
    for bad in (b"", b"invalid", recipient.encode(), other):
        assert recover(script, bad, "check", archive).returncode != 0
    data = archive.read_bytes()
    archive.write_bytes(data[:-1])
    target = tmp_path / "cut"
    assert recover(script, kf, "restore", archive, first, target).returncode != 0
    assert not target.exists()


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.REGTYPE])
def test_recovery_rejects_links_and_parent_traversal(policy, tmp_path, kind):
    kf, recipient = disposable()
    script = recovery_cli(tmp_path, recipient)
    stream = io.BytesIO()
    with tarfile.open(mode="w:zst", fileobj=stream) as tar:
        m = tarfile.TarInfo("../escaped" if kind == tarfile.REGTYPE else "entry")
        m.type = kind
        if kind != tarfile.REGTYPE:
            m.linkname = "../escaped"
        tar.addfile(m)
    archive = encrypt(tmp_path / "unsafe.age", recipient, stream.getvalue())
    result = recover(script, kf, "restore", archive, ".", tmp_path / "new")
    assert result.returncode != 0
    assert not (tmp_path / "escaped").exists()


@pytest.mark.parametrize("flaw", ["header", "no-end", "one-zero", "late-junk"])
def test_recovery_reads_the_archive_to_its_end(flaw):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name in ("first.md", "a" * 300 + "/second.md"):
            info = tarfile.TarInfo(name)
            info.size = 1
            tar.addfile(info, io.BytesIO(b"x"))
    data = raw.getvalue()
    assert restore.extract(zstd.compress(data), "check") == 2
    bad = {
        "header": data[:1024] + b"!" + data[1025:],
        "no-end": data[:1024],
        "one-zero": data[:1024] + bytes(512),
        "late-junk": data + b"x",
    }[flaw]
    with pytest.raises((ValueError, tarfile.TarError)):
        restore.extract(zstd.compress(bad), "check")


@pytest.mark.parametrize("failure", ["no-match", "late-link"])
def test_failed_restore_is_retryable(policy, tmp_path, failure):
    key, recipient = disposable()
    script = recovery_cli(tmp_path, recipient)
    buf = io.BytesIO()
    with tarfile.open(mode="w:zst", fileobj=buf) as tar:
        tar.addfile(tarfile.TarInfo("note.md"))
        if failure == "late-link":
            link = tarfile.TarInfo("refused")
            link.type, link.linkname = tarfile.SYMTYPE, "note.md"
            tar.addfile(link)
    archive = encrypt(tmp_path / "bad.age", recipient, buf.getvalue())
    dest = tmp_path / "result"
    before = set(tmp_path.iterdir())
    member = "." if failure == "late-link" else "missing"
    assert recover(script, key, "restore", archive, member, dest).returncode != 0
    assert set(tmp_path.iterdir()) == before
    write(work_notes() / "note.md")
    good = encrypt(tmp_path / "good.age", recipient, packed(policy, Path.home(), "mac"))
    assert recover(script, key, "restore", good, ".", dest).returncode == 0
    assert (dest / "dev/tmp/work-lead/note.md").read_bytes() == b"note"
    existing = tmp_path / "empty"
    existing.mkdir()
    assert recover(script, key, "restore", good, ".", existing).returncode != 0
    assert not list(existing.iterdir())


@pytest.fixture
def local(policy, monkeypatch):
    key, recipient = disposable()
    custom = policy.model_copy(update={"age_recipient": recipient})
    monkeypatch.setattr(core, "load_policy", lambda: custom)
    monkeypatch.setattr(plans, "exchange", lambda own, *args: own)
    monkeypatch.setattr(plans, "drive", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "detect_offload_host", lambda runner: core.OffloadHost.MAC
    )
    write(work_notes() / "plans.md", b"local note")
    return Path.home() / "backups/mac-plan-files", key


def test_make_once_abstain_on_overlap_or_foreign_replacement(local):
    root, key = local
    with (
        core.acquire_run_lock(core.state_dir() / "plans.lock"),
        pytest.raises(core.RunLockBusyError),
    ):
        plans.main()
    assert not root.exists()
    plans.main()
    (first,) = root.glob("mac-*.age")
    mirror = root / ".owned" / first.name
    assert plans.owned(mirror)
    assert core.sha256_file(first) == plans.digest(mirror)
    result = subprocess.run(
        ["age", "-d", "-i", "-", first], input=key, capture_output=True, check=True
    )
    assert contents(result.stdout) == {"dev/tmp/work-lead/plans.md": b"local note"}
    plans.main()
    assert list(root.glob("mac-*.age")) == [first]
    first.unlink()
    first.symlink_to(mirror)
    assert not plans.owned(mirror)
    first.unlink()
    first.write_bytes(b"foreign")
    assert not plans.owned(mirror)
    plans.main()
    assert first.read_bytes() == b"foreign"
    assert len(list(root.glob("mac-*.age"))) == 2


def test_pack_pc_reads_only_build_volumes(local, monkeypatch, tmp_path):
    root, key = local
    source = tmp_path / "mounts"
    (source / "dotfiles-v2-build/worktrees/workspace/topic/.planning").mkdir(
        parents=True
    )
    names = ["dotfiles-v2-build", "project-build"]
    paths = {f"{v}/research/decisions.md": v.encode() for v in names}
    for name, value in paths.items():
        write(source / name, value)
    images = []
    runner = subprocess.run
    monkeypatch.setattr(core, "detect_offload_host", lambda runner: core.OffloadHost.PC)

    def lookup(cmd, **kwargs):
        assert "docker" in cmd and "--context" in cmd
        if "ls" in cmd:
            assert cmd[-1] == "label=io.dotfiles-v2.project"
            return "project-build\nproject-claude\nproject-other\n"
        if "volume" in cmd:
            assert cmd[-1] == names[0]
            return names[0]
        # A running guest can outlive its image. Only the tag names one that exists.
        if "image" not in cmd or cmd[-1] != "dotfiles-v2:dev" or not images:
            raise subprocess.CalledProcessError(1, cmd)
        return images[0]

    def container(cmd, **kwargs):
        if "docker" not in cmd:
            return runner(cmd, **kwargs)
        cmd = cmd[cmd.index("run") + 1 :]
        assert {
            "--pull=never",
            "--log-driver=none",
            "--network=none",
            "--read-only",
            "container=docker",
        } <= set(cmd)
        assert "-i" in cmd and cmd[cmd.index("-u") + 1] == "1000"
        assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "-v"] == [
            f"{v}:/plans/{v}:ro" for v in names
        ]
        assert cmd[-6:-1] == ["image", "-I", "-B", "-", "pc"]
        assert kwargs["input"]
        pack.pack(source, json.loads(cmd[-1]), "pc", kwargs["stdout"])
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(plans, "check_output", lookup)
    monkeypatch.setattr(plans, "run", container)
    with pytest.raises(SystemExit, match="no image dotfiles-v2:dev"):
        plans.main()
    with pytest.raises(SystemExit, match="no verified"):
        plans.main("check")
    images.append("image")
    plans.main()
    (first,) = root.glob("pc-*.age")
    decrypted = runner(
        ["age", "-d", "-i", "-", first], input=key, capture_output=True, check=True
    )
    assert contents(decrypted.stdout) == paths


@pytest.mark.parametrize("host", list(core.OffloadHost))
@pytest.mark.parametrize("failure", ["full", "interrupted"])
def test_no_publish_after_storage_failure(local, monkeypatch, host, failure):
    root, _ = local
    previous = write(root / "older.age", b"keep me")
    monkeypatch.setattr(core, "detect_offload_host", lambda runner: host)

    def transfer(side, policy, dest):
        assert host == side
        dest.write(b"partial")
        if failure == "interrupted":
            raise ConnectionResetError

    def full(fd):
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(plans, "pack", transfer)
    monkeypatch.setattr(core, "_durable_sync", full)
    with pytest.raises(OSError) as exc:
        plans.main()
    if failure == "full":
        assert exc.value.errno == errno.ENOSPC
    assert previous.read_bytes() == b"keep me"
    assert [p for p in root.rglob("*") if p.is_file()] == [previous]


@pytest.mark.parametrize("origin", ["mac", "pc"])
def test_retry_when_disk_fills_after_private_link(local, monkeypatch, origin):
    root, _ = local
    private = root / ".owned"
    incoming = write(private / "incoming", b"verified transfer")
    stamp = f"{date.today():%Y%m%d}-{core.sha256_file(incoming)}"
    link = Path.hardlink_to

    def full(target, source):
        if target.parent == root:
            raise OSError(errno.ENOSPC, "full")
        return link(target, source)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "hardlink_to", full)
        with pytest.raises(OSError) as exc:
            plans.publish(incoming, private, origin, stamp)
        assert exc.value.errno == errno.ENOSPC
    assert not list(root.glob("*.age"))
    incoming.unlink()
    retry = write(private / "retry", b"verified transfer")
    marker = plans.publish(retry, private, origin, stamp)
    assert plans.owned(marker)
    assert (root / marker.name).read_bytes() == retry.read_bytes()
    assert plans.publish(retry, private, origin, stamp) == marker
    (root / marker.name).unlink()
    marker.write_bytes(b"changed marker")
    with pytest.raises(FileExistsError):
        plans.publish(retry, private, origin, stamp)
    assert not list(root.glob("*.age"))
    assert marker.read_bytes() == b"changed marker"


@pytest.mark.parametrize("origin", ["mac", "pc"])
def test_damaged_received_copy_is_replaced_every_time(policy, tmp_path, origin):
    marker = archive(Path.home(), origin, date.today())
    good = write(tmp_path / "incoming", marker.read_bytes())
    for count in (1, 2):
        marker.write_bytes(b"bad")
        new = write(tmp_path / str(count), good.read_bytes())
        assert plans.publish(new, marker.parent, origin, plans.key(marker)) == marker
        assert plans.owned(marker) and plans.intact(marker)
        kept = list(marker.parent.glob("damaged-*"))
        assert [p.read_bytes() for p in kept] == [b"bad"] * count


def test_checksum_failure_and_symlink_destination(local, tmp_path):
    root, _ = local
    tmp = write(tmp_path / "cut.age", b"cut")
    directory = root / ".owned"
    with pytest.raises(SystemExit, match="checksum"):
        plans.publish(tmp, directory, "pc", "0" * 64)
    assert not root.exists()
    root.parent.mkdir()
    root.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(SystemExit, match="unsafe"):
        plans.main()
    assert not (tmp_path / ".owned").exists()


def test_external_dev_root(policy, tmp_path, monkeypatch):
    alternate = tmp_path / "dev root"
    monkeypatch.setenv("DOTFILES_DEV_ROOT", str(alternate))
    monkeypatch.setenv("DOTFILES_WORKTREE_ROOT", str(alternate / "worktrees.noindex"))
    relative = "worktrees.noindex/repo/topic/.planning/findings.md"
    write(alternate / relative)
    assert contents(packed(policy, Path.home(), "mac")) == {f"dev/{relative}": b"note"}


def archive(home, origin, day, data=b"fixture"):
    root = home / "backups/mac-plan-files"
    temp = write(root / ".owned" / "tmp", data + str(day).encode())
    name = f"{origin}-{day:%Y%m%d}-{core.sha256_file(temp)}.tar.zst.age"
    link = temp.rename(temp.with_name(name))
    (root / name).hardlink_to(link)
    return link


def receipt(path, **changes):
    sha = plans.digest(path)
    row = {
        "remote_path": f"gdrive:Offload/mac/plans/{path.name}",
        "plaintext_sha256": sha,
        "remote_sha256": sha,
        "timestamp_unix_ns": time.time_ns(),
    }
    with (core.state_dir() / "uploads.jsonl").open("a") as log:
        log.write(json.dumps(row | changes) + "\n")


def test_mac_requires_recent_receipt_for_each_origin(policy, monkeypatch):
    mac, pc = [archive(Path.home(), side, date.today()) for side in ("mac", "pc")]
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.MAC)
    monkeypatch.setattr(core, "default_offload_runner", lambda *_: (0, "{}", ""))
    for change in (
        None,
        {"remote_path": "gdrive:Offload/other/" + pc.name},
        {"remote_sha256": "0" * 64},
        {"timestamp_unix_ns": time.time_ns() - 172801 * 10**9},
        {"timestamp_unix_ns": time.time_ns() + 3600 * 10**9},
        {"timestamp_unix_ns": None},
    ):
        if change:
            receipt(mac)
            receipt(pc, **change)
        with pytest.raises(SystemExit, match="Drive"):
            plans.main("check")
    receipt(pc)
    plans.main("check")


def test_expired_receipt_allows_scheduled_retry(local, monkeypatch):
    today = date.today()
    own = archive(Path.home(), "mac", today)
    peer = archive(Path.home(), "pc", today)
    (own.parent / "exchanged").write_text(today.strftime("%Y%m%d"))
    receipt(own)
    receipt(peer, timestamp_unix_ns=0)
    monkeypatch.setattr(plans, "exchange", lambda *_: peer)
    calls = []
    monkeypatch.setattr(plans, "drive", lambda: calls.append(True))
    plans.main("scheduled")
    assert calls == [True]


@pytest.mark.parametrize("host", list(core.OffloadHost))
def test_doctor_known_bad_and_recovery(policy, monkeypatch, host):
    home = Path.home()
    monkeypatch.setattr(core, "detect_offload_host", lambda runner: host)
    queries = []

    def quota(cmd, timeout):
        queries.append(cmd)
        assert "offload:quota" in cmd and "--refresh" in cmd
        return 0, "{}", ""

    monkeypatch.setattr(core, "default_offload_runner", quota)
    with pytest.raises(SystemExit, match="no verified mac"):
        plans.main("check")
    own = archive(home, "mac", date.today())
    with pytest.raises(SystemExit, match="no verified pc"):
        plans.main("check")
    # A newly received archive can contain data from before a long outage.
    for days in (3, 2):
        archive(home, "pc", date.today() - timedelta(days=days))
        with pytest.raises(SystemExit, match="stale pc"):
            plans.main("check")
    peer = archive(home, "pc", date.today() - timedelta(days=1))
    if host == "mac":
        receipt(own)
        receipt(peer)
    plans.main("check")
    peer.write_bytes(b"truncated")
    with pytest.raises(SystemExit, match="no verified pc"):
        plans.main("check")
    assert bool(queries) == (host == "mac")


@pytest.mark.parametrize("failure", ["stalled", "terminal", "oversized"])
def test_pc_rejects_bad_input_and_frees_lock(policy, monkeypatch, failure):
    current = archive(Path.home(), "pc", date.today())
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.PC)
    monkeypatch.setattr(plans, "IDLE_TIMEOUT", 0.1, raising=False)
    monkeypatch.setattr(plans, "MAX_TRANSFER_BYTES", 4, raising=False)
    reader, writer = os.pipe()
    with (
        os.fdopen(reader) as stream,
        ThreadPoolExecutor(max_workers=1) as pool,
        os.fdopen(writer, "wb", buffering=0) as sender,
    ):
        monkeypatch.setattr(sys, "stdin", stream)
        if failure == "terminal":
            monkeypatch.setattr(stream, "isatty", lambda: True)
        sender.write(b"12345" if failure == "oversized" else b"1")
        if failure != "stalled":
            sender.close()
        request = pool.submit(plans.main, "exchange", plans.key(current))
        with pytest.raises(SystemExit, match=failure):
            request.result(timeout=3)
        with core.acquire_run_lock(core.state_dir() / "plans.lock"):
            assert list(current.parent.iterdir()) == [current]


def test_rotation_requires_verified_unchanged_task_file(policy):
    home, today = Path.home(), date.today()
    copies = [archive(home, "mac", today - timedelta(days=i)) for i in range(250)]
    receipts = {plans.digest(p) for p in copies}
    changed, replaced, unsigned = copies[-3:]
    changed.write_bytes(b"changed after upload")
    public = replaced.parent.parent / replaced.name
    public.unlink()
    public.write_bytes(b"foreign")
    receipts.remove(plans.digest(unsigned))
    plans.rotate(copies, policy.plans, receipts)
    assert all(p.exists() for p in copies[:14])
    assert all(p.exists() for p in copies[-3:])
    assert public.read_bytes() == b"foreign"
    monthly = [p for p in copies[14:-3] if p.exists()]
    assert len({p.name[4:10] for p in monthly}) == len(monthly) == 6
    assert all(plans.owned(p) for p in monthly)
    assert not (copies[-4].parent.parent / copies[-4].name).exists()
    old = archive(home, "pc", today - timedelta(days=366))
    plans.rotate([old], policy.plans, {plans.digest(old)})
    assert plans.owned(old)


def test_damaged_monthly_copy_does_not_replace_the_good_one(policy):
    month = date.today().replace(day=1) - timedelta(days=32)
    copies = [
        archive(Path.home(), "mac", day)
        for day in (date.today(), month.replace(day=9), month.replace(day=8))
    ]
    copies[1].write_bytes(b"damaged")
    plans.rotate(copies, policy.plans, {plans.digest(p) for p in copies})
    assert all(plans.owned(p) for p in copies)


def test_damaged_old_copy_does_not_stop_rotation(policy, monkeypatch):
    today = date.today()
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.MAC)
    archive(Path.home(), "mac", today)
    peer = archive(Path.home(), "pc", today)
    bad = archive(Path.home(), "mac", today - timedelta(days=310))
    bad.write_bytes(b"damaged")
    old = archive(Path.home(), "mac", today - timedelta(days=330))
    receipt(old)
    (old.parent / "exchanged").write_text(f"{today - timedelta(days=1):%Y%m%d}")
    monkeypatch.setattr(plans, "exchange", lambda *_: peer)

    def refused():
        raise SystemExit("WARN Google Drive unavailable")

    monkeypatch.setattr(plans, "drive", refused)
    with pytest.raises(SystemExit, match="Drive"):
        plans.main("scheduled")
    assert plans.owned(bad) and not old.exists()


@pytest.mark.parametrize("big", [(4,), (4, 0), (4, 3, 0)])
def test_oversized_mac_archive_does_not_block_later_days(policy, monkeypatch, big):
    today = date.today()
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.MAC)
    monkeypatch.setattr(plans, "MAX_TRANSFER_BYTES", 30)
    monkeypatch.setattr(plans, "drive", lambda **_: None)
    copies = {
        days: archive(
            Path.home(),
            "mac",
            today - timedelta(days=days),
            b"x" * 40 if days in big else b"note",
        )
        for days in (5, 4, 3, 0)
    }
    synced = copies[5].parent / "exchanged"
    synced.write_text(f"{today - timedelta(days=5):%Y%m%d}")
    peer = archive(Path.home(), "pc", today)
    sent = []

    def exchange(own, *_):
        sent.append(own)
        return peer

    monkeypatch.setattr(plans, "exchange", exchange)
    plans.main("scheduled")
    plans.main("scheduled")
    # A catch-up day first, then today's. An older copy only if nothing else fits.
    expected = {(4,): (3, 0), (4, 0): (3, 3), (4, 3, 0): (5, 5)}[big]
    assert sent == [copies[day] for day in expected]
    assert synced.read_text() == f"{today:%Y%m%d}"
    assert all(plans.owned(p) for p in copies.values())
    # Even a skipped archive has to reach Drive, which the Mac uploads to itself.
    receipt(peer)
    with pytest.raises(SystemExit, match="matching Drive receipt"):
        plans.main("check")
    receipt(copies[0])
    plans.main("check")


def test_receipts_require_matching_remote_and_checksum(policy):
    files = [
        archive(Path.home(), "pc", date.today() - timedelta(days=i)) for i in range(4)
    ]
    rule = next(r for r in policy.rules if r.id == "plans")
    evidence = core.state_dir() / "uploads.jsonl"
    assert not plans.receipts(policy, rule, {"pc": files})
    with evidence.open("w") as ledger:
        for i, p in enumerate(files):
            prefix = "other" if i == 1 else "mac/plans"
            record = {
                "remote_path": f"gdrive:Offload/{prefix}/{p.name}",
                "plaintext_sha256": plans.digest(p),
                "remote_sha256": "0" * 64 if i == 2 else plans.digest(p),
            }
            ledger.write(json.dumps(record) + "\n")
    files[-1].write_bytes(b"changed")
    assert plans.receipts(policy, rule, {"pc": files}) == (plans.digest(files[0]),)


def test_expired_sign_in_sanitized_before_rclone_stderr_is_shortened(
    policy, monkeypatch
):
    message = "dummy" * 50 + "invalid_grant"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 1, "", message),
    )
    code, output, error = core.default_offload_runner(["rclone", "about"], 2)
    assert code and not output and "expired" in error and "dummy" not in error


@pytest.mark.parametrize(
    "failure",
    [
        *("none", "down", "cut", "expired", "full", "torn", "catchup", "damaged", "io"),
        *("lost", "aside-mac", "aside-pc"),
    ],
)
def test_mac_and_pc_exchange_without_live_keys(
    policy, monkeypatch, tmp_path, failure, capsys
):
    mac, pc = Path.home(), tmp_path / "pc"
    key, recipient = disposable()
    policy = policy.model_copy(update={"age_recipient": recipient})
    monkeypatch.setattr(core, "load_policy", lambda: policy)
    monkeypatch.setattr(
        core,
        "detect_offload_host",
        lambda runner: (
            core.OffloadHost.MAC if Path.home() == mac else core.OffloadHost.PC
        ),
    )
    relative = "backups/mac-plan-files"
    write(work_notes() / "mac.md", b"Mac plans")
    source = tmp_path / "mount"
    (source / "main-build/worktrees/workspace/topic/.planning").mkdir(parents=True)
    write(source / "main-build/research/pc.md", b"pc notes")
    pc_data = encrypt(
        tmp_path / "original.age", recipient, packed(policy, source, "pc")
    ).read_bytes()
    pack_origin = plans.pack
    visits = []
    loss = f"plan source {policy.plans.pc[0]}: present (left out: size=1 new-size=1)"

    def prepare(side, rules, dest):
        if side == "pc":
            dest.write(pc_data)
            return [loss] if failure == "lost" else []
        else:
            pack_origin(side, rules, dest)

    def drive(cmd, timeout):
        assert Path.home() == mac
        if "offload:quota" in cmd:
            assert "--refresh" in cmd
        else:
            assert "offload:run" in cmd and "--apply" in cmd and "--rule" in cmd
            visits.append("Drive")
        if failure == "expired":
            return 1, "invalid_grant", "private diagnostic"
        for p in (mac / relative).glob("*.age"):
            sha = core.sha256_file(p)
            receipt(p, plaintext_sha256=sha, remote_sha256=sha)
        return 0, "{}", ""

    def transport(cmd, **options):
        if cmd[0] != "ssh":
            assert cmd[0] == sys.executable
            return subprocess.run(cmd, **options)
        assert cmd[-2] == "pc" and "BatchMode=yes" in cmd
        visits.append("ssh")
        if failure == "down":
            raise subprocess.CalledProcessError(255, cmd)
        args = shlex.split(cmd[-1])
        assert args[:4] == ["/usr/local/bin/mise", "run", "-qr", "backup:plans"]
        send = options["stdin"].read()
        reply, notes = io.BytesIO(), io.StringIO()
        with monkeypatch.context() as guest, (tmp_path / "wire").open("w+") as wire:
            guest.setenv("HOME", str(pc))
            guest.setenv("XDG_STATE_HOME", str(pc / "state"))
            wire.buffer.write(send[:-1] if failure == "cut" else send)
            wire.seek(0)
            guest.setattr(sys, "stdin", wire)
            guest.setattr(sys, "stdout", SimpleNamespace(buffer=reply))
            guest.setattr(sys, "stderr", notes)
            if failure == "full":
                original = core._durable_sync

                def full(fd):
                    if list((pc / relative).glob("pc-*.age")):
                        raise OSError(errno.ENOSPC, "full")
                    original(fd)

                guest.setattr(core, "_durable_sync", full)
            plans.main(*args[4:])
        data = reply.getvalue()
        options["stdout"].write(data[:-1] if failure == "torn" else data)
        diagnostics = f"{notes.getvalue()}private path\n".encode()
        return subprocess.CompletedProcess(cmd, 0, stderr=diagnostics)

    monkeypatch.setattr(plans, "run", transport)
    monkeypatch.setattr(plans, "pack", prepare)
    monkeypatch.setattr(core, "default_offload_runner", drive)
    if failure in {"catchup", "damaged", "io", "aside-mac", "aside-pc"}:
        today = date.today()
        corrupt = []
        if failure in {"damaged", "io"}:
            for home, origin in ((mac, "mac"), (pc, "pc")):
                broken = archive(home, origin, today - timedelta(days=4))
                broken.write_bytes(b"damaged")
                corrupt.append(broken)
        if failure == "io":
            checksum = core.sha256_file

            def read_error(path):
                if path in corrupt:
                    raise OSError(errno.EIO, "read error")
                return checksum(path)

            monkeypatch.setattr(core, "sha256_file", read_error)
        old_pc = archive(pc, "pc", today - timedelta(days=3))
        old_mac = archive(mac, "mac", today - timedelta(days=2))
        if failure.startswith("aside"):
            # Received before an interrupted exchange, then damaged on disk.
            home, origin, days = (
                (mac, "pc", 3) if failure == "aside-mac" else (pc, "mac", 2)
            )
            archive(home, origin, today - timedelta(days=days)).write_bytes(b"bad")
        for _ in range(4):
            plans.main("scheduled")
        assert visits == ["ssh", "Drive"] * 3
        if failure.startswith("aside"):
            (kept,) = (home / relative / ".owned").glob("damaged-*")
            assert kept.read_bytes() == b"bad" and kept.stat().st_nlink == 1
            assert "copies set aside: 1" in capsys.readouterr().err
            plans.main("check")
            warned = "copies set aside: 1" in capsys.readouterr().err
            assert warned == (home == mac)
        for broken in corrupt:
            assert plans.owned(broken) and broken.read_bytes() == b"damaged"
            assert (
                not (mac / relative / broken.name).exists()
                or not (pc / relative / broken.name).exists()
            )
        assert (mac / relative / old_pc.name).read_bytes() == old_pc.read_bytes()
        assert (pc / relative / old_mac.name).read_bytes() == old_mac.read_bytes()
        for host in [mac, pc]:
            for side in ["mac", "pc"]:
                assert (
                    len(list((host / relative).glob(f"{side}-{today:%Y%m%d}-*.age")))
                    == 1
                )
        return
    if failure == "lost":
        # pc packed earlier in the day. The exchange still has to bring its loss.
        for _ in range(2):
            plans.main()
            with pytest.raises(SystemExit) as red:
                plans.main("check")
            assert red.value.code == f"WARN incomplete plan backup\n{loss}\n"
        (copy,) = (pc / relative / ".owned").glob("pc-*.age")
        plans.loss_list(copy).write_text("")
        plans.main()
        plans.main("check")
        # Both copies and uploads are fresh. Only the failed exchange is new.
        failure = "down"
        with pytest.raises(subprocess.CalledProcessError):
            plans.main()
        with pytest.raises(SystemExit, match=f"with pc since {date.today():%Y%m%d}"):
            plans.main("check")
        # A full disk must not turn the mark into an empty file.
        with monkeypatch.context() as disk:

            def full(path, text):
                path.open("w").close()
                raise OSError(errno.ENOSPC, "full")

            disk.setattr(Path, "write_text", full)
            with pytest.raises(OSError):
                plans.record(mac / relative / ".owned", "exchange", ())
        with pytest.raises(SystemExit, match="no completed exchange"):
            plans.main("check")
        # The hourly job clears the mark, although today was already exchanged.
        failure = "none"
        plans.main("scheduled")
        plans.main("check")
        return
    if failure == "none":
        plans.main("scheduled")
        plans.main("scheduled")
    elif failure == "expired":
        for mode in ("scheduled", "check"):
            with pytest.raises(SystemExit, match="Drive sign-in expired") as exc:
                plans.main(mode)
            assert "private" not in str(exc.value)
    else:
        error = {
            "down": subprocess.CalledProcessError,
            "full": OSError,
            "cut": SystemExit,
            "torn": SystemExit,
        }[failure]
        with pytest.raises(error):
            plans.main("scheduled")
    assert visits == ["ssh", "Drive"]
    assert len(list((mac / relative).glob("mac-*.age"))) == 1
    if failure in {"none", "expired"}:
        for origin in ["mac", "pc"]:
            (left,) = (mac / relative).glob(f"{origin}-*.age")
            (right,) = (pc / relative).glob(f"{origin}-*.age")
            assert left.read_bytes() == right.read_bytes()
            raw = subprocess.run(
                ["age", "-d", "-i", "-", right],
                input=key,
                capture_output=True,
                check=True,
            )
            assert list(contents(raw.stdout).values()) == [
                b"Mac plans" if origin == "mac" else b"pc notes"
            ]
    else:
        assert not list((mac / relative).glob("pc-*.age"))
        if failure != "torn":
            assert not list((pc / relative).glob("mac-*.age"))


def test_intact_copy_of_the_same_day_is_used(policy, monkeypatch):
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.MAC)
    monkeypatch.setattr(plans, "drive", lambda **_: None)
    monkeypatch.setattr(plans, "pack", lambda *_: pytest.fail("packed again"))
    pair = [archive(Path.home(), "mac", date.today(), d) for d in (b"one", b"two")]
    good, bad = sorted(pair)
    bad.write_bytes(b"damaged")
    peer = archive(Path.home(), "pc", date.today())
    sent = []
    monkeypatch.setattr(plans, "exchange", lambda own, *_: sent.append(own) or peer)
    plans.main()
    assert sent == [good]
    receipt(good)
    receipt(peer)
    plans.main("check")


def test_unreadable_receipts_do_not_stop_the_exchange(policy, monkeypatch, capsys):
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.MAC)
    today = date.today()
    archive(Path.home(), "mac", today)
    peer = archive(Path.home(), "pc", today)
    old = archive(Path.home(), "mac", today - timedelta(days=366))
    write(core.state_dir() / "uploads.jsonl", b"\xff")
    sent, uploads = [], []

    def exchange(own, tmp, since, verified, specs):
        sent.append(verified)
        return peer

    monkeypatch.setattr(plans, "exchange", exchange)
    monkeypatch.setattr(plans, "drive", lambda: uploads.append(1))
    plans.main("scheduled")
    plans.main("scheduled")
    assert sent == [(), ()] and len(uploads) == 2 and plans.owned(old)
    monkeypatch.setattr(plans, "drive", lambda **_: None)
    with pytest.raises(SystemExit, match="unreadable Drive upload receipts"):
        plans.main("check")
    assert "unreadable Drive upload receipts" in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["none", "cut", "unreadable"])
@pytest.mark.parametrize("new", [[], ["new loss"]])
@pytest.mark.parametrize("host", list(core.OffloadHost))
def test_loss_counts_until_its_copy_is_replaced(local, monkeypatch, host, new, fault):
    day = date.today() - timedelta(days=1)
    clock = type("Clock", (date,), {"today": staticmethod(lambda: day)})
    monkeypatch.setattr(plans, "date", clock)
    monkeypatch.setattr(core, "detect_offload_host", lambda _: host)
    monkeypatch.setattr(core, "default_offload_runner", lambda *_: (0, "{}", ""))
    other = archive(Path.home(), "pc" if host == "mac" else "mac", day)
    receipt(other)
    publish = plans.publish

    def backup(lost, stop=""):
        def stopped(*args):
            if stop == "after":
                publish(*args)
            raise OSError(errno.ENOSPC, "full")

        with monkeypatch.context() as run:
            run.setattr(plans, "pack", lambda *args: args[2].write(b"new") and lost)
            if not stop:
                return plans.main()
            # A list that cannot be written must keep its copy from counting.
            run.setattr(plans, "record" if stop == "list" else "publish", stopped)
            with pytest.raises(OSError):
                plans.main()

    def check():
        for path in other.parent.glob(f"{host}-*"):
            receipt(path)
        try:
            plans.main("check")
        except SystemExit as red:
            return str(red.code).splitlines()[1:]
        return []

    backup(["old loss"], "after" if fault == "cut" else "")
    assert check() == ["old loss"]
    if fault == "unreadable":
        # A clean pack that is never published says nothing about the first copy.
        with monkeypatch.context() as disk:
            disk.setattr(plans, "intact", lambda _: False)
            backup([], "before")
        backup([])
        assert check() == ["old loss"]
    day = date.today()
    for stop in ("list", "before"):
        backup(new, stop)
        assert check() == ["old loss"]
    backup(new, "after")
    assert check() == new
    backup(new)
    assert check() == new


def test_pc_sends_the_loss_list_of_the_copy_it_sends(local, monkeypatch, capsys):
    monkeypatch.setattr(core, "detect_offload_host", lambda _: core.OffloadHost.PC)
    monkeypatch.setattr(plans, "receive", lambda dest: dest.write(b"from the Mac"))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    sent = core.sha256_file(write(Path.home() / "sent", b"from the Mac"))
    for days, loss in ((1, "old loss"), (0, "new loss")):
        link = archive(Path.home(), "pc", date.today() - timedelta(days=days))
        plans.loss_list(link).write_text(loss)
    for since, loss in ((2, "old loss"), (1, "new loss")):
        day = date.today() - timedelta(days=since)
        plans.main("exchange", f"{date.today():%Y%m%d}-{sent}", f"{day:%Y%m%d}")
        assert capsys.readouterr().err == loss


@pytest.mark.parametrize("host", list(core.OffloadHost))
def test_loss_of_any_intact_copy_of_the_day_counts(local, monkeypatch, host):
    monkeypatch.setattr(core, "detect_offload_host", lambda _: host)
    monkeypatch.setattr(core, "default_offload_runner", lambda *_: (0, "{}", ""))
    links = [
        archive(Path.home(), side, date.today(), data)
        for side in ("mac", "pc")
        for data in (b"1", b"2")
    ]
    for link in links:
        receipt(link)
    for link in links:
        plans.loss_list(link).write_text("loss")
        with pytest.raises(SystemExit, match="loss"):
            plans.main("check")
        plans.loss_list(link).unlink()
    plans.main("check")
