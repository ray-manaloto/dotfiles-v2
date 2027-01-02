"""Unit tests for inactive orphaned mise staging dir detection and pruning."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tasks_py_loader import load_module

_PRUNE_LIMITS = {
    "DOTFILES_TRASH_RETENTION_DAYS": "23",
    "DOTFILES_SCRATCH_RETENTION_DAYS": "5",
}


@pytest.fixture(autouse=True)
def _no_staging_min_age(monkeypatch):
    """Fixtures create staging dirs just now; the 15 min in-flight guard has its own test below."""
    monkeypatch.setenv("DOTFILES_STAGING_MIN_AGE_S", "0")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_staging_dir_younger_than_min_age_is_kept_not_orphaned(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    monkeypatch.delenv("DOTFILES_STAGING_MIN_AGE_S")
    installs = tmp_path / "installs"
    fresh = installs / "cargo-abcdefgh"
    old = installs / "ripgrep-abcdefgh"
    for d in (fresh, old):
        d.mkdir(parents=True)
    stale = old.stat().st_mtime - staging.STAGING_MIN_AGE_S - 60
    os.utime(old, (stale, stale))
    monkeypatch.setattr(
        staging, "_collect_mise_ls_install_refs", lambda _home: (set(), None)
    )
    monkeypatch.setattr(staging, "install_reference_reasons", lambda _i, _h, _c: {})
    kept: dict[Path, str] = {}
    orphans, errors = staging.find_orphaned_mise_staging_dirs(
        installs, tmp_path, kept=kept
    )
    assert errors == []
    assert orphans == [old]  # real residue still fails
    assert "minimum age" in kept[fresh]


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


def _no_engines(bin_dir: Path) -> None:
    """host:prune runs the scratch cleanup, which must not ask the Docker of this machine."""
    body = 'case "$*" in "context ls "*) echo "default tcp://localhost:1" ;; esac'
    _write_exec(bin_dir / "docker", f"#!/bin/sh\n{body}\n")


def test_resolver_without_allow_missing(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    root = tmp_path.resolve(strict=True)
    link = root / "alias"
    link.symlink_to("missing/target")
    cycle = root / "cycle"
    cycle.symlink_to("cycle")
    denied = root / "denied"
    original = os.readlink

    def readlink(path, *args, **kwargs):
        if Path(path) == denied:
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.delattr(os.path, "ALLOW_MISSING", raising=False)
        patch.setattr(os, "readlink", readlink)
        assert staging._resolved(link / "bin") == root / "missing/target/bin"
        with pytest.raises(OSError) as caught:
            staging._resolved(cycle)
        assert caught.value.errno == errno.ELOOP
        with pytest.raises(PermissionError):
            staging._resolved(denied / "bin")


@pytest.fixture
def isolated_processes(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune

    monkeypatch.setattr(mise_staging_prune, "_worktree_refs", lambda: iter(()))
    monkeypatch.setattr(mise_staging_prune, "_linux_process_refs", lambda *_: iter(()))
    monkeypatch.setattr(mise_staging_prune, "_mac_process_refs", lambda: iter(()))


def _setup_mise_fixture(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    data_dir = home / ".local" / "share" / "mise"
    state_dir = home / ".local" / "state" / "mise"
    installs_dir = data_dir / "installs"
    installs_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    skills_dir = home / ".agents" / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / ".mise-skills.json").write_text(
        json.dumps({"links": {}}), encoding="utf-8"
    )

    # 1. Active hashed staging dir targeted by tool/version symlink (`age/1.3.2 -> ../age-7newbu5w`)
    active_hashed = installs_dir / "age-7newbu5w"
    active_hashed.mkdir()
    (active_hashed / ".mise-install.toml").write_text("", encoding="utf-8")
    age_dir = installs_dir / "age"
    age_dir.mkdir()
    (age_dir / ".mise.backend.toml").write_text("", encoding="utf-8")
    (age_dir / "1.3.2").symlink_to("../age-7newbu5w")

    # 2. Orphaned unlinked dir (even with internal sibling symlink inside itself)
    orphan_dir = installs_dir / "aube-5gqpfdro"
    orphan_dir.mkdir()
    (orphan_dir / ".mise-install.toml").write_text("", encoding="utf-8")
    (orphan_dir / "aube").write_text("#!/bin/sh\n", encoding="utf-8")
    (orphan_dir / "aubr").symlink_to("aube")

    # 3. Unlinked dir referenced by a live running process
    proc_dir = installs_dir / "agentsview-esuqwxrf"
    proc_dir.mkdir()
    (proc_dir / ".mise-install.toml").write_text("", encoding="utf-8")

    # 4. Unlinked dir referenced only by `mise ls --installed --json`
    ls_ref_dir = installs_dir / "hk-bvxuhybc"
    ls_ref_dir.mkdir()
    (ls_ref_dir / ".mise-install.toml").write_text("", encoding="utf-8")

    # 5. Backend dir whose name happens to end in 8 base32 chars (`hadolint`) with `.mise.backend.toml`
    backend_dir = installs_dir / "aqua-hadolint-hadolint"
    backend_dir.mkdir()
    (backend_dir / ".mise.backend.toml").write_text("", encoding="utf-8")
    hadolint_hashed = installs_dir / "hadolint-ejkosnzv"
    hadolint_hashed.mkdir()
    (backend_dir / "2.15.1").symlink_to("../hadolint-ejkosnzv")

    return {
        "home": home,
        "data_dir": data_dir,
        "state_dir": state_dir,
        "installs_dir": installs_dir,
        "active_hashed": active_hashed,
        "orphan_dir": orphan_dir,
        "proc_dir": proc_dir,
        "ls_ref_dir": ls_ref_dir,
        "backend_dir": backend_dir,
        "hadolint_hashed": hadolint_hashed,
    }


def _fake_ls_payload(fx: dict[str, Path]) -> dict[str, object]:
    return {
        "age": [
            {
                "version": "1.3.2",
                "install_path": str(fx["installs_dir"] / "age" / "1.3.2"),
                "symlinked_to": str(fx["installs_dir"] / "age" / "1.3.2"),
                "installed": True,
                "active": True,
            }
        ],
        "hk": [
            {
                "version": "2.13.0",
                "install_path": str(fx["ls_ref_dir"]),
                "symlinked_to": None,
                "installed": True,
                "active": True,
            }
        ],
    }


def test_find_orphaned_staging_dirs_and_host_hygiene(
    tmp_path: Path, monkeypatch, isolated_processes
) -> None:
    doc_mod = load_module("doctor_checks")
    fx = _setup_mise_fixture(tmp_path)
    ls_payload = json.dumps(_fake_ls_payload(fx))
    ps_stdout = f"/bin/zsh -i\n{os.path.realpath(fx['proc_dir'])}/agentsview serve\n"

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("HOME", str(fx["home"]))
    monkeypatch.setenv("MISE_DATA_DIR", str(fx["data_dir"]))
    monkeypatch.setenv("MISE_STATE_DIR", str(fx["state_dir"]))

    def fake_run(cmd, **_kw):
        if "ls" in cmd and "--installed" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=ls_payload, stderr="")
        if cmd[:2] == ["ps", "-U"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=ps_stdout, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_check_output(cmd, **_kw):
        if "skills" in cmd:
            return "[]"
        if "bin-paths" in cmd:
            return ""
        return ""

    monkeypatch.setattr(doc_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(doc_mod.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)

    orphans, probe_errs = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert probe_errs == []
    assert orphans == [fx["orphan_dir"]]

    hygiene_errs, _ = doc_mod.check_host_hygiene(_repo_root())
    staging_errs = [e for e in hygiene_errs if "orphaned-mise-staging-dir:" in e]
    assert len(staging_errs) == 1
    assert str(fx["orphan_dir"]) in staging_errs[0]
    for protected in (
        fx["active_hashed"],
        fx["proc_dir"],
        fx["ls_ref_dir"],
        fx["backend_dir"],
        fx["hadolint_hashed"],
    ):
        assert not any(str(protected) in e for e in hygiene_errs)

    # An orphan plugin dir names the #1055 remedy only when host:prune keeps it (plugin-backed versions remain).
    for name, full in (
        ("vfox-acme-vfox-held", "vfox:acme/vfox-held"),
        ("acme-tool", "aqua:acme/tool"),
        ("bare-tool", "node"),
    ):
        (fx["data_dir"] / "plugins" / name).mkdir(parents=True)
        (fx["data_dir"] / "installs" / name / "1.0.0").mkdir(parents=True)
        (fx["data_dir"] / "installs" / name / ".mise.backend.toml").write_text(
            f'short = "{full}"\nfull = "{full}"\n', encoding="utf-8"
        )
    plugin_errs = {
        e.split("/plugins/")[-1].split(" ")[0]: e
        for e in doc_mod.check_host_hygiene(_repo_root())[0]
        if e.startswith("orphaned-plugin-dir:")
    }
    assert (
        "versions remain in installs/vfox-acme-vfox-held"
        in plugin_errs["vfox-acme-vfox-held"]
    )
    assert (
        "`mise uninstall --all --yes vfox:acme/vfox-held`"
        in plugin_errs["vfox-acme-vfox-held"]
    )
    assert "versions remain" not in plugin_errs["acme-tool"]
    assert "no readable backend" in plugin_errs["bare-tool"]
    assert "mise uninstall" not in plugin_errs["bare-tool"]


def test_find_orphaned_staging_dirs_fails_closed_on_probe_errors(
    tmp_path: Path, monkeypatch, isolated_processes
) -> None:
    doc_mod = load_module("doctor_checks")
    fx = _setup_mise_fixture(tmp_path)

    # Bad JSON / list payload from mise ls must fail closed with no orphans returned.
    monkeypatch.setattr(
        doc_mod.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr=""),
    )
    orphans, probe_errs = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert orphans == []
    assert any("staging-dir-check-failed:" in e for e in probe_errs)

    # Failed ps probe must also fail closed.
    ls_payload = json.dumps(_fake_ls_payload(fx))

    def fake_run_ps_fail(cmd, **_kw):
        if "ls" in cmd and "--installed" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=ls_payload, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ps denied")

    monkeypatch.setattr(doc_mod.subprocess, "run", fake_run_ps_fail)
    orphans2, probe_errs2 = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert orphans2 == []
    assert any("same-uid ps command-line scan" in e for e in probe_errs2)

    # Top-level os.scandir failure must fail closed with probe error.
    orig_scandir = os.scandir

    def scandir_top_fail(path: str | os.PathLike[str]):
        if os.fspath(path) == str(fx["installs_dir"]):
            raise PermissionError("top scandir denied")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_top_fail)
    orphans3, probe_errs3 = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert orphans3 == []
    assert any("top scandir denied" in e for e in probe_errs3)

    # Child tool-dir os.scandir failure during symlink scan must fail closed.
    monkeypatch.setattr(
        doc_mod.subprocess,
        "run",
        lambda cmd, **_kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=ls_payload, stderr="")
            if "ls" in cmd and "--installed" in cmd
            else subprocess.CompletedProcess(cmd, 0, stdout="/bin/zsh -i\n", stderr="")
        ),
    )

    def scandir_child_fail(path: str | os.PathLike[str]):
        if os.fspath(path) == str(fx["installs_dir"] / "age"):
            raise PermissionError("child scandir denied")
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir_child_fail)
    orphans4, probe_errs4 = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert orphans4 == []
    assert any("child scandir denied" in e for e in probe_errs4)


def test_host_prune_dry_run_apply_and_fail_closed(tmp_path: Path) -> None:
    fx = _setup_mise_fixture(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _no_engines(bin_dir)
    worktree = tmp_path / "linked checkout"
    interpreter = worktree / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    staging = fx["installs_dir"] / "python-2say6xtg"
    (staging / "bin").mkdir(parents=True)
    (staging / "bin" / "python3").symlink_to(sys.executable)
    interpreter.symlink_to(staging / "bin" / "python3")
    cfg_install = fx["installs_dir"] / "python-abcdefgh"
    (cfg_install / "bin").mkdir(parents=True)
    cfg = worktree / ".venv" / "pyvenv.cfg"
    cfg.write_text(f"home = {cfg_install}/bin\n", encoding="utf-8")
    _write_exec(
        bin_dir / "lsof",
        f"#!/bin/sh\nprintf 'p{os.getpid()}\\0\\nfcwd\\0n/\\0\\nftxt\\0n/bin/sh\\0\\n'\n",
    )
    _write_exec(
        bin_dir / "git",
        f"""#!/bin/sh
[ -z "${{GIT_DIR+x}}" ] || exit 1
printf 'worktree %s\\0HEAD test\\0detached\\0\\0' '{worktree}'
""",
    )
    ls_json_file = tmp_path / "ls.json"
    ls_json_file.write_text(json.dumps(_fake_ls_payload(fx)), encoding="utf-8")

    _write_exec(
        bin_dir / "mise",
        f"""#!/bin/sh
case " $* " in
  *" ls --prunable --json "*)
    printf '%s' '{json.dumps({"python": [{"install_path": str(staging)}]})}'
    ;;
  *" prune --yes "*)
    exit 42
    ;;
  *" ls --installed --json "*)
    cat "{ls_json_file}"
    ;;
  *" plugins ls "*)
    exit 0
    ;;
  *" doctor --json "*)
    printf '{{}}'
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    _write_exec(
        bin_dir / "ps",
        f"""#!/bin/sh
if [ "${{FAIL_PS:-0}}" = "1" ]; then
  exit 1
fi
if [ "$2" = "pid=,uid=,stat=" ]; then
  echo "{os.getpid()} {os.getuid()} S"
  exit 0
fi
printf '%s\\n' '/bin/zsh -i' '{fx["proc_dir"]}/agentsview serve'
""",
    )
    # Keep python3 accessible while overriding mise and ps first on PATH.
    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    base_env = {
        **_PRUNE_LIMITS,
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
        "GIT_DIR": str(tmp_path / "other.git"),
        "HOME": str(fx["home"]),
        "MISE_DATA_DIR": str(fx["data_dir"]),
        "MISE_STATE_DIR": str(fx["state_dir"]),
        "DOTFILES_STAGING_MIN_AGE_S": "0",
    }
    prune_script = (
        _repo_root() / "unix" / "home" / ".config" / "mise" / "tasks" / "host" / "prune"
    )

    dry = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "false"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stderr
    assert f"WOULD REMOVE orphaned staging dir: {fx['orphan_dir']}" in dry.stdout
    assert fx["orphan_dir"].is_dir()

    # Fail closed when ps fails even under --apply.
    fail_ps = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "true", "FAIL_PS": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    # The native prune's reference check could not run: nothing is pruned and the run fails.
    assert fail_ps.returncode == 1, fail_ps.stderr
    assert "BLOCKED native tool prune: reference check failed" in fail_ps.stderr
    assert "SKIP  staging-dir prune:" in fail_ps.stdout
    assert fx["orphan_dir"].is_dir()

    # Fail closed when a child tool dir under installs/ cannot be scanned under --apply.
    if os.geteuid() != 0:
        age_dir = fx["installs_dir"] / "age"
        age_dir.chmod(0o000)
        try:
            scandir_prune = subprocess.run(
                ["bash", str(prune_script)],
                env={**base_env, "usage_apply": "true"},
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            age_dir.chmod(0o755)
        assert scandir_prune.returncode == 1, scandir_prune.stderr
        assert (
            "BLOCKED native tool prune: reference check failed" in scandir_prune.stderr
        )
        assert "SKIP  staging-dir prune:" in scandir_prune.stdout
        assert fx["orphan_dir"].is_dir()

    applied = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr
    assert interpreter.is_file(), applied.stdout
    assert cfg_install.is_dir()
    assert str(cfg) in applied.stdout
    assert str(interpreter) in applied.stdout
    assert f"REMOVED orphaned staging dir: {fx['orphan_dir']}" in applied.stdout
    assert not fx["orphan_dir"].exists()
    for kept in (
        fx["active_hashed"],
        fx["proc_dir"],
        fx["ls_ref_dir"],
        fx["backend_dir"],
        fx["hadolint_hashed"],
    ):
        assert kept.is_dir()


def test_find_orphaned_staging_dirs_launchagents_and_fail_closed(
    tmp_path: Path, monkeypatch, isolated_processes
) -> None:
    import plistlib

    doc_mod = load_module("doctor_checks")
    fx = _setup_mise_fixture(tmp_path)
    agents_dir = fx["home"] / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True)

    la_protected = fx["installs_dir"] / "customla-abcdefgh"
    la_protected.mkdir()
    (la_protected / ".mise-install.toml").write_text("", encoding="utf-8")

    plist_path = agents_dir / "dev.test.agent.plist"
    with open(plist_path, "wb") as fh:
        plistlib.dump(
            {
                "Label": "dev.test.agent",
                "ProgramArguments": [f"{la_protected}/bin/agent", "--serve"],
            },
            fh,
        )

    ls_payload = json.dumps(_fake_ls_payload(fx))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(
        doc_mod.subprocess,
        "run",
        lambda cmd, **_kw: (
            subprocess.CompletedProcess(cmd, 0, stdout=ls_payload, stderr="")
            if "ls" in cmd and "--installed" in cmd
            else subprocess.CompletedProcess(cmd, 0, stdout="/bin/zsh -i\n", stderr="")
        ),
    )

    orphans, probe_errs = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert probe_errs == []
    assert la_protected not in orphans
    assert fx["orphan_dir"] in orphans

    # Corrupt plist must fail closed so nothing is flagged for deletion.
    (agents_dir / "broken.plist").write_text("not-a-valid-plist", encoding="utf-8")
    orphans_bad, bad_errs = doc_mod.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    assert orphans_bad == []
    assert any("staging-dir-check-failed:" in e for e in bad_errs)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_kernel_process_paths(tmp_path, monkeypatch, platform):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    cwd = tmp_path / "working directory"
    exe = tmp_path / "binary"
    monkeypatch.setattr(staging, "_live_pids", lambda: {"123"})
    if platform == "linux":
        pid = tmp_path / "proc" / "123"
        pid.mkdir(parents=True)
        (pid / "cwd").symlink_to(cwd)
        (pid / "exe").symlink_to(exe)
        paths = staging._linux_process_refs(pid.parent)
    else:
        output = f"p123\0\nfcwd\0n{cwd}\0\nftxt\0n{exe}\0\n".encode()
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, output, b""),
        )
        paths = staging._mac_process_refs()
    assert {target for _, target in paths} == {cwd, exe}


@pytest.mark.parametrize(
    ("same_uid", "comm", "argv0", "nested", "orphaned"),
    [
        (False, "", "", False, True),
        (True, "sshd-session", "sshd-session: dev [priv]", False, True),
        (True, "aube", "", False, False),
        # comm renamed by the process, but argv[0] points into the candidate
        (True, "renamed", "{orphan}/aube", False, False),
        # comm names a nested binary (<install>/libexec/bin/<name>)
        (True, "nested-tool", "", True, False),
    ],
)
def test_process_permission_scope(
    tmp_path, monkeypatch, same_uid, comm, argv0, nested, orphaned
):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    fx = _setup_mise_fixture(tmp_path)
    (fx["orphan_dir"] / "aube").chmod(0o755)
    if nested:
        tool = fx["orphan_dir"] / "libexec/bin/nested-tool"
        tool.parent.mkdir(parents=True)
        tool.write_text("", encoding="utf-8")
        tool.chmod(0o755)
    argv0 = argv0.replace("{orphan}", str(fx["orphan_dir"]))
    uid = os.getuid()
    rows = f"101 {uid} S\n102 {uid if same_uid else uid + 1} S\n"

    def fake_run(cmd, **kw):
        output = rows if "pid=,uid=,stat=" in cmd else "/bin/sh"
        if cmd[0] == "mise":
            output = "{}"
        return subprocess.CompletedProcess(cmd, 0, output, "")

    original = Path.readlink

    def readlink(path):
        if path.parent == Path("/proc/102"):
            raise PermissionError("process 102 denied")
        if path.parent == Path("/proc/101"):
            return Path("/bin/sh")
        return original(path)

    original_read_bytes = Path.read_bytes

    def read_bytes(path):
        if path == Path("/proc/102/comm"):
            return f"{comm}\n".encode()
        if path == Path("/proc/102/cmdline"):
            return argv0.encode() + b"\0--flag\0"
        return original_read_bytes(path)

    monkeypatch.setattr(staging.sys, "platform", "linux")
    monkeypatch.setattr(staging, "_worktree_refs", lambda: iter(()))
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(Path, "readlink", readlink)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    orphans, errors = staging.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    # A non-dumpable own-UID process (pc's sshd-session) hides its cwd/exe: it never fails the scan,
    # and it keeps only a candidate it may run from: a file at any depth named like its comm or
    # argv[0] basename, or an absolute argv[0] inside the candidate.
    assert errors == []
    assert (fx["orphan_dir"] in orphans) is orphaned


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads mode-000 directories")
def test_uninspectable_match_fails_closed_on_unreadable_tree(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    install = tmp_path / "tool/1.0.0"
    hidden = install / "libexec"
    hidden.mkdir(parents=True)
    hidden.chmod(0)
    try:
        # An unreadable subtree may hold the program; keep the install rather than guess.
        executables = staging._executable_names(install)
        assert executables is None
        assert staging._may_run_from(install, ("btop",), executables)
    finally:
        hidden.chmod(0o755)


@pytest.mark.parametrize("protected_version", [False, True])
def test_host_prune_disabled_backend_cache_and_conda_dotnet_dirs(
    tmp_path: Path,
    protected_version: bool,
) -> None:
    home = tmp_path / "home"
    data = home / ".local/share/mise"
    data.mkdir(parents=True)
    mise_dir = home / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[settings]\nenable_backends = ["core", "aqua", "github", "npm", "packslip"]\n',
        encoding="utf-8",
    )
    conda_pkg_dir = data / "conda-packages"
    dotnet_root_dir = data / "dotnet-root"
    conda_pkg_dir.mkdir()
    dotnet_root_dir.mkdir()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _no_engines(bin_dir)
    version = data / "installs" / "python" / "3.15.2"
    real_python = version / "bin/python3"
    real_python.parent.mkdir(parents=True)
    real_python.touch()
    interpreter = tmp_path / ".venv/bin/python"
    if protected_version:
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(real_python)
    log_file = tmp_path / "mise-calls.log"
    _write_exec(
        bin_dir / "lsof",
        f"#!/bin/sh\nprintf 'p{os.getpid()}\\0\\nfcwd\\0n/\\0\\nftxt\\0n/bin/sh\\0\\n'\n",
    )
    _write_exec(
        bin_dir / "git", f"#!/bin/sh\nprintf 'worktree %s\\0\\0' '{tmp_path}'\n"
    )
    ls_json_file = tmp_path / "ls.json"
    ls_json_file.write_text(
        json.dumps({"python": [{"install_path": str(version)}]}), encoding="utf-8"
    )

    warning = "tool 'python' installed with explicit backend 'legacy' differs from registry recommendation"
    doctor = tmp_path / "doctor.json"
    doctor.write_text(json.dumps({"warnings": [warning]}), encoding="utf-8")

    _write_exec(
        bin_dir / "mise",
        f"""#!/bin/sh
printf 'ENABLE_BACKENDS=%s ARGS=%s\\n' "${{MISE_ENABLE_BACKENDS-<unset>}}" "$*" >> "{log_file}"
case " $* " in
  *" ls --prunable --json "*)
    printf '%s' '{json.dumps({"python": [{"install_path": str(version)}]})}'
    ;;
  *" prune --yes "*|*" uninstall --all --yes python "*)
    unlink "{real_python}" 2>/dev/null || test ! -e "{real_python}"
    ;;
  *" ls --json python "*)
    printf '%s' '{json.dumps([{"install_path": str(version), "active": False}])}'
    ;;
  *" ls --installed --json "*)
    cat "{ls_json_file}"
    ;;
  *" plugins ls "*)
    exit 0
    ;;
  *" doctor --json "*)
    cat "{doctor}"
    ;;
  *)
    exit 0
    ;;
esac
""",
    )
    _write_exec(
        bin_dir / "ps",
        f"#!/bin/sh\nif [ \"$2\" = 'pid=,uid=,stat=' ]; then echo '{os.getpid()} {os.getuid()} S'; else echo '/bin/zsh -i'; fi\n",
    )

    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    base_env = {
        **_PRUNE_LIMITS,
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin:/usr/sbin",  # macOS sysctl
        "HOME": str(home),
        "MISE_DATA_DIR": str(data),
        "MISE_STATE_DIR": str(home / ".local/state/mise"),
        "DOTFILES_STAGING_MIN_AGE_S": "0",
    }
    prune_script = (
        _repo_root() / "unix" / "home" / ".config" / "mise" / "tasks" / "host" / "prune"
    )

    dry = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "false"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stderr
    assert f"WOULD REMOVE disabled-backend data dir: {conda_pkg_dir}" in dry.stdout
    assert f"WOULD REMOVE disabled-backend data dir: {dotnet_root_dir}" in dry.stdout
    assert conda_pkg_dir.is_dir() and dotnet_root_dir.is_dir()

    applied = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr
    assert f"REMOVED disabled-backend data dir: {conda_pkg_dir}" in applied.stdout
    assert f"REMOVED disabled-backend data dir: {dotnet_root_dir}" in applied.stdout
    assert not conda_pkg_dir.exists()
    assert not dotnet_root_dir.exists()

    calls = log_file.read_text(encoding="utf-8")
    assert "ENABLE_BACKENDS= ARGS=-C " in calls
    assert " prune --dry-run" in calls
    if protected_version:
        assert interpreter.is_file(), applied.stdout
        assert str(interpreter) in applied.stdout
        assert "deps uv --force" in applied.stdout
        assert " prune --yes" not in calls
        assert " uninstall --all --yes python" not in calls
    else:
        assert not real_python.exists()
        assert " prune --yes" in calls
        assert " uninstall --all --yes python" in calls
    assert " cache prune --dry-run" in calls
    assert " cache prune\n" in calls


def test_incremental_binary_integrity(tmp_path: Path, monkeypatch) -> None:
    doctor = load_module("doctor_checks")
    root = _repo_root()
    installs = tmp_path / "installs"
    state = tmp_path / "state"
    task = root / "unix/home/.config/mise/tasks/host/harden-bins"
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setattr(doctor.shutil, "which", lambda _cmd: None)

    def install(version: str) -> Path:
        binary = installs / "tool" / version / "libexec" / "helper"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"\x7fELF")
        binary.chmod(0o755)
        os.utime(binary.parents[1], (1, 1))  # restored archive mtime
        return binary

    def harden(full: bool = False) -> None:
        subprocess.run(
            ["bash", str(task)],
            env={
                "HOME": str(tmp_path),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "MISE_DATA_DIR": str(tmp_path),
                "XDG_STATE_HOME": str(state),
                "usage_full": str(full).lower(),
            },
            check=True,
        )

    old = install("1")
    harden()
    assert old.stat().st_mode & 0o777 == 0o555
    old.chmod(0o755)
    # An old nested permission change is deferred. A warm check must not enter that tree.
    scan = doctor._mise_lib("mise_binaries")
    with monkeypatch.context() as patch:
        visited = []
        scandir = os.scandir
        patch.setattr(os, "scandir", lambda path: visited.append(path) or scandir(path))
        start = time.monotonic()
        assert scan.writable_binaries(installs) == []
        assert time.monotonic() - start < 1
        assert visited == [installs, installs / "tool"]
    new = install("2")
    (installs / "tool/latest").symlink_to("2")
    errors, _ = doctor.check_mise_binary_integrity(root)
    assert len(errors) == 1 and str(new) in errors[0] and str(old) not in errors[0]
    harden()
    assert new.stat().st_mode & 0o777 == 0o555
    assert old.stat().st_mode & 0o777 == 0o755
    assert scan.writable_binaries(installs, full=True) == [str(old)]
    harden(full=True)
    assert old.stat().st_mode & 0o777 == 0o555

    # A missed timer cannot hide old changes for another day.
    old.chmod(0o755)
    (stamp,) = (state / "dotfiles-v2").glob("hardened-*")
    os.utime(stamp, (1, 1))
    errors, _ = doctor.check_mise_binary_integrity(root)
    assert len(errors) == 1 and str(old) in errors[0]


def test_only_successful_full_hardening_sets_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_binaries

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    binary = tmp_path / "installs/tool/1/bin/tool"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\x7fELF")
    binary.chmod(0o755)

    def denied(*args):
        raise PermissionError("denied")

    scan = mise_binaries.writable_binaries
    monkeypatch.setattr(os, "fchmod", denied)
    assert scan(tmp_path / "installs") == [str(binary)]
    with pytest.raises(PermissionError):
        scan(tmp_path / "installs", harden=True)
    assert not list((tmp_path / "state/dotfiles-v2").iterdir())
    assert scan(tmp_path / "installs") == [str(binary)]


def test_harden_bins_and_integrity_skip_macos_app_bundles(
    tmp_path: Path, monkeypatch
) -> None:
    doc_mod = load_module("doctor_checks")
    repo_root = _repo_root()
    installs_dir = tmp_path / "mise_data" / "installs"

    app_bin = (
        installs_dir / "cmake" / "4.5.1" / "CMake.app" / "Contents" / "MacOS" / "CMake"
    )
    app_bin.parent.mkdir(parents=True)
    app_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)
    app_bin.chmod(0o755)

    reg_bin = installs_dir / "ripgrep" / "16.0.0" / "bin" / "rg"
    reg_bin.parent.mkdir(parents=True)
    reg_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)
    reg_bin.chmod(0o755)

    harden_task = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "host"
        / "harden-bins"
    )
    proc = subprocess.run(
        ["bash", str(harden_task)],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_dir": str(installs_dir),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert "hardened " in proc.stdout
    assert (reg_bin.stat().st_mode & 0o777) == 0o555
    expected_app_mode = 0o755 if sys.platform == "darwin" else 0o555
    assert (app_bin.stat().st_mode & 0o777) == expected_app_mode

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise_data"))
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)

    # Under darwin, writable *.app bundle binaries must be skipped without error.
    app_bin.chmod(0o755)
    monkeypatch.setattr(doc_mod.sys, "platform", "darwin")
    darwin_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
    assert darwin_errs == [], darwin_errs

    # Under non-darwin, writable binaries even under *.app dirs are caught if present.
    monkeypatch.setattr(doc_mod.sys, "platform", "linux")
    linux_errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
    assert any("CMake" in e for e in linux_errs), linux_errs


def test_harden_bins_and_integrity_skip_only_vcpkg_scratch(
    tmp_path: Path, monkeypatch
) -> None:
    """vcpkg scratch is skipped only directly under a `.vcpkg-root`; other packages/ are not."""
    doc_mod = load_module("doctor_checks")
    repo_root = _repo_root()
    installs_dir = tmp_path / "mise_data" / "installs"
    magic = b"\xcf\xfa\xed\xfe" + b"\x00" * 16

    vcpkg = installs_dir / "vcpkg-tool-abc"
    (vcpkg / ".vcpkg-root").parent.mkdir(parents=True)
    (vcpkg / ".vcpkg-root").write_text("", encoding="utf-8")
    scratch = [
        vcpkg / "buildtrees" / "glaze" / "a.out",
        vcpkg / "packages" / "glaze_arm64" / "bin" / "tool",
        vcpkg / "downloads" / "tools" / "ninja",
    ]
    tool_bin = vcpkg / "vcpkg"
    other_pkg = installs_dir / "npm-x" / "1.0.0" / "packages" / "bin" / "x"
    for p in [*scratch, tool_bin, other_pkg]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(magic)
        p.chmod(0o755)

    harden_task = (
        repo_root
        / "unix"
        / "home"
        / ".config"
        / "mise"
        / "tasks"
        / "host"
        / "harden-bins"
    )
    subprocess.run(
        ["bash", str(harden_task)],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "usage_dir": str(installs_dir),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    for p in scratch:
        assert (p.stat().st_mode & 0o777) == 0o755, p
    assert (tool_bin.stat().st_mode & 0o777) == 0o555
    assert (other_pkg.stat().st_mode & 0o777) == 0o555

    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise_data"))
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
    errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
    assert not any("vcpkg-tool-abc" in e for e in errs), errs

    other_pkg.chmod(0o755)
    errs, _ = doc_mod.check_mise_binary_integrity(repo_root)
    assert any("npm-x" in e for e in errs), errs


def test_host_prune_keeps_a_plugin_while_versions_remain(tmp_path: Path) -> None:
    """#1055: a stale plugin (or orphan plugin dir) is never removed while versions stay installed
    under it; one with nothing installed, or a same-named non-plugin install, is still removed."""
    home = tmp_path / "home"
    data = home / ".local/share/mise"
    installs = data / "installs"
    plugins = data / "plugins"
    (home / ".config" / "mise").mkdir(parents=True)

    def install(name: str, meta: bytes | None, *entries: str) -> Path:
        tool_dir = installs / name
        tool_dir.mkdir(parents=True)
        if meta is not None:
            (tool_dir / ".mise.backend.toml").write_bytes(meta)
        for entry in entries:
            (tool_dir / entry).mkdir()
        (plugins / name).mkdir(parents=True)
        return tool_dir

    vfox = b'short = "vfox:acme/vfox-gc"\nfull = "vfox:acme/vfox-gc"\n'
    install(
        "vfox-acme-vfox-gc", vfox, "595.0.0"
    )  # registered stale plugin, version remains
    install("vfox-acme-vfox-dir", vfox, "1.0.0")  # orphan plugin dir, version remains
    install("vfox-acme-vfox-nometa", None, "1.0.0")  # versions, no metadata: kept
    install(
        "vfox-acme-vfox-badutf", b'full = "\xff"\n', "1.0.0"
    )  # unreadable metadata: kept
    install(
        "vfox-acme-vfox-bare", b'full = "node"\n', "1.0.0"
    )  # backend-less full: kept
    install("vfox-acme-vfox-empty", vfox)  # nothing installed: removed
    # Pruned down to residue (no version left): the orphan plugin dirs are removed.
    (install("vfox-acme-vfox-dsstore", None) / ".DS_Store").write_bytes(b"")
    (install("vfox-acme-vfox-legacy", vfox) / ".mise.backend").write_text(
        "vfox:acme/vfox-legacy\n"
    )
    (install("vfox-acme-vfox-dangling", vfox) / "latest").symlink_to("./9.9.9")
    install(
        "node", b'short = "node"\nfull = "core:node"\n', "24.0.0"
    )  # not the plugin's: removed

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "mise-calls.log"
    _write_exec(
        bin_dir / "mise",
        f"""#!/bin/sh
printf 'ARGS=%s\\n' "$*" >> "{log_file}"
case " $* " in
  *" ls --prunable --json "*|*" ls --installed --json "*|*" doctor --json "*) printf '{{}}' ;;
  *" plugins ls "*) printf 'vfox-acme-vfox-gc\\nvfox-acme-vfox-empty\\n' ;;
  *" plugins uninstall vfox-acme-vfox-empty "*) rm -rf "{plugins / "vfox-acme-vfox-empty"}" ;;
  *) exit 0 ;;
esac
""",
    )
    _write_exec(
        bin_dir / "lsof",
        f"#!/bin/sh\nprintf 'p{os.getpid()}\\0\\nfcwd\\0n/\\0\\nftxt\\0n/bin/sh\\0\\n'\n",
    )
    _write_exec(
        bin_dir / "git", f"#!/bin/sh\nprintf 'worktree %s\\0\\0' '{tmp_path}'\n"
    )
    _write_exec(
        bin_dir / "ps",
        f"#!/bin/sh\nif [ \"$2\" = 'pid=,uid=,stat=' ]; then echo '{os.getpid()} {os.getuid()} S'; else echo '/bin/zsh -i'; fi\n",
    )
    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    env = {
        **_PRUNE_LIMITS,
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "MISE_DATA_DIR": str(data),
        "MISE_STATE_DIR": str(home / ".local/state/mise"),
        "usage_apply": "true",
    }
    prune_script = (
        _repo_root() / "unix" / "home" / ".config" / "mise" / "tasks" / "host" / "prune"
    )
    applied = subprocess.run(
        ["bash", str(prune_script)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr
    calls = log_file.read_text(encoding="utf-8")

    # Never the #1055 state: a version installed with its plugin gone.
    assert (plugins / "vfox-acme-vfox-gc").is_dir(), applied.stdout
    assert "plugins uninstall vfox-acme-vfox-gc " not in f"{calls} "
    assert "KEEP  stale mise plugin: vfox-acme-vfox-gc" in applied.stdout
    for kept in (
        "vfox-acme-vfox-dir",
        "vfox-acme-vfox-nometa",
        "vfox-acme-vfox-badutf",
        "vfox-acme-vfox-bare",
    ):
        assert (plugins / kept).is_dir() and (installs / kept / "1.0.0").is_dir(), kept
    assert not (plugins / "vfox-acme-vfox-empty").exists()
    for residue in (
        "vfox-acme-vfox-dsstore",
        "vfox-acme-vfox-legacy",
        "vfox-acme-vfox-dangling",
    ):
        assert not (plugins / residue).exists(), applied.stdout
    assert not (plugins / "node").exists() and (installs / "node" / "24.0.0").is_dir()
    assert " uninstall --all" not in calls


def test_host_hygiene_wrappers_from_live_tracked_configs_are_declared(
    tmp_path: Path, monkeypatch
) -> None:
    """A lead's live project config owns its [wrappers]; an ignored config's wrapper is an orphan named by its config (#140)."""
    doc_mod = load_module("doctor_checks")
    home = tmp_path / "home"
    mise_dir = home / ".config/mise"
    tracked = tmp_path / "state/tracked-configs"
    for d in (mise_dir, tracked, home / "proj", home / "thirdparty"):
        d.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (mise_dir / "config.toml").write_text('[wrappers.vb]\nrun = "vb"\n')
    (mise_dir / "miserc.toml").write_text(
        f'ignored_config_paths = ["{home / "thirdparty"}"]\n'
    )
    (home / "proj/mise.toml").write_text('[wrappers.cargo]\nrun = "cargo"\n')
    (home / "thirdparty/mise.toml").write_text('[wrappers.gh]\nrun = "fnox"\n')
    # #140's case: a live clone of someone else's repository is tracked but never owns a wrapper.
    (home / "other").mkdir()
    (home / "other/mise.toml").write_text('[wrappers.jq]\nrun = "jq"\n')
    for repo, url in (
        ("proj", "https://github.com/ray-manaloto/cpp-core.git"),
        ("other", "https://github.com/thehumanworks/bootstrap.git"),
    ):
        subprocess.run(["git", "init", "-q", str(home / repo)], check=True)
        subprocess.run(
            ["git", "-C", str(home / repo), "remote", "add", "origin", url], check=True
        )
    (tracked / "d").symlink_to(home / "other/mise.toml")
    (tracked / "a").symlink_to(home / "proj/mise.toml")
    (tracked / "b").symlink_to(home / "thirdparty/mise.toml")
    (tracked / "c").symlink_to(home / "removed/mise.toml")

    declared, _ = doc_mod._collect_host_tools_and_wrappers(mise_dir, tmp_path / "state")
    assert declared == {"vb", "cargo"}

    wrapper = tmp_path / "gh"
    wrapper.write_text("")
    detail = doc_mod._orphan_wrapper_detail(wrapper, mise_dir, tmp_path / "state")
    assert (
        "declared by ~/thirdparty/mise.toml (ignored by miserc ignored_config_paths)"
        in detail
    )
    other = tmp_path / "jouet"
    other.write_text("")
    detail = doc_mod._orphan_wrapper_detail(other, mise_dir, tmp_path / "state")
    assert "no tracked mise config declares it (1 tracked config link(s)" in detail
    assert "host:prune --apply" in detail
    jq = tmp_path / "jq"
    jq.write_text("")
    detail = doc_mod._orphan_wrapper_detail(jq, mise_dir, tmp_path / "state")
    assert (
        "~/other/mise.toml (not an owned project: origin "
        "https://github.com/thehumanworks/bootstrap.git)" in detail
    )


@pytest.mark.parametrize(
    ("trusted_paths", "ignored_repos"),
    [
        ('["~/trusted"]', ["forkname", "gitssh", "signed", "theirs", "www"]),
        ("unreadable", []),
    ],
)
def test_host_prune_stops_foreign_configs_from_restoring_their_wrappers(
    tmp_path: Path, trusted_paths: str, ignored_repos: list[str]
) -> None:
    """Only a clone whose every remote is another owner's is ignored; every record stays (#1606, #1716)."""
    home, state, bin_dir = tmp_path / "home", tmp_path / "state", tmp_path / "bin"
    wrappers = tmp_path / "data/command-wrappers/bin"
    tracked = state / "tracked-configs"
    for d in (home / ".config/mise", tracked, wrappers, bin_dir):
        d.mkdir(parents=True)
    for repo, name, *urls in (
        ("ours", "jq", "https://github.com/ray-manaloto/cpp-core.git"),
        ("theirs", "cargo", "https://github.com/jdx/mise.git"),
        ("signed", "fd", "ssh://ray-manaloto@github.com/sharkdp/fd.git"),
        ("second", "bat", "git@github.com:Sortakool/x.git"),
        ("export", "pinact"),
        ("copy", "hk", "/workspace"),
        ("ssh", "uv", "pc:/workspace"),
        ("alias", "fnox", "gh-work:ray-manaloto/x.git"),
        ("relative", "procs", "github.com/dalance/procs.git"),
        ("forkname", "sd", "https://github.com/someone/ray-manaloto-x.git"),
        ("www", "xh", "https://www.github.com/ducaale/xh.git"),
        ("gitssh", "jj", "git+ssh://git@github.com/jj-vcs/jj.git"),
        (
            "fork",
            "ty",
            "https://github.com/astral-sh/ty.git",
            "https://github.com/ray-manaloto/ty.git",
        ),
        ("local", "zola", "https://github.com/getzola/zola.git", "pc:zola"),
        ("pushes", "delta", "https://github.com/dandavison/delta.git"),
        ("no-origin", "dust", "", "https://github.com/bootandy/dust.git"),
        ("trusted", "rg", "https://github.com/BurntSushi/ripgrep.git"),
    ):
        config = home / repo / "mise.toml"
        config.parent.mkdir()
        config.write_text(f'[wrappers.{name}]\ncommand = "{name}"\n')
        subprocess.run(["git", "init", "-q", str(config.parent)], check=True)
        git = ["git", "-C", str(config.parent)]
        for remote, url in zip(("origin", "second"), urls, strict=False):
            if url:
                subprocess.run([*git, "remote", "add", remote, url], check=True)
        if repo == "pushes":
            fork = "https://github.com/ray-manaloto/delta.git"
            subprocess.run([*git, "config", "remote.origin.pushurl", fork], check=True)
        (tracked / repo).symlink_to(config)
        (wrappers / name).write_text("")
    records = {p.name for p in tracked.iterdir()}
    calls = tmp_path / "mise.calls"
    _write_exec(
        bin_dir / "mise",
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{calls}'\ncase \"$*\" in\n"
        f"*--json*) echo '{{}}' ;;\n*trusted_config_paths) echo '{trusted_paths}' ;;\nesac\n",
    )

    def prune(apply: str) -> str:
        return subprocess.run(
            ["bash", str(_repo_root() / "unix/home/.config/mise/tasks/host/prune")],
            env={
                **_PRUNE_LIMITS,
                "PATH": f"{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin",
                "HOME": str(home),
                "MISE_DATA_DIR": str(tmp_path / "data"),
                "MISE_STATE_DIR": str(state),
                "usage_apply": apply,
            },
            capture_output=True,
            text=True,
            check=False,
        ).stdout

    preview = prune("false")
    assert ("WOULD IGNORE" in preview) == bool(ignored_repos), preview
    assert ("cannot read trusted_config_paths" in preview) != bool(ignored_repos)
    assert f"SKIP  mise config: {home}/export/mise.toml" in preview, preview
    assert "trust --ignore" not in calls.read_text()
    assert (tracked / "export").is_symlink() and (wrappers / "cargo").exists()

    out = prune("true")
    ignored = [ln for ln in calls.read_text().splitlines() if "trust --ignore" in ln]
    assert ignored == [
        f"-C {home} trust --ignore {home}/{r}/mise.toml" for r in ignored_repos
    ], out
    # The trusted_config_paths setting would make the clone trusted for agy too (host:trust).
    assert out.count("use mise there: MISE_TRUSTED_CONFIG_PATHS=") == len(
        ignored_repos
    ), out
    # mise prune counts a tree's tools by its record, so losing one can uninstall them.
    assert {p.name for p in tracked.iterdir()} == records, out
    assert {p.name for p in wrappers.iterdir()} == {"bat", "jq"}, out


def test_host_prune_untracks_scratch_copies_and_nothing_else(tmp_path: Path) -> None:
    """A scratch copy loses only its record, and keeps it while it declares a tool or wrapper of its own (#1563)."""
    home, tracked = tmp_path / "home", tmp_path / "xdg/mise/tracked-configs"
    tracked.mkdir(parents=True)
    (home / ".config/mise").mkdir(parents=True)
    (home / "retired").mkdir()
    (home / ".config/mise/miserc.toml").write_text(
        'ignored_config_paths = ["~/retired"]\n'
    )
    (home / ".config/mise/config.toml").write_text(
        '[tools]\njq = "1"\n[wrappers.gh]\ncommand = "gh"\n'
    )
    for name, place, text in (
        ("copy", "dev/tmp/a", '[tools]\njq = "1"\n[wrappers.gh]\ncommand = "x"\n'),
        ("probe", "dev/tmp/b", ""),
        ("gate", ".cache/gate-remote.x", ""),
        ("ignored", "retired/r", '[tools]\nown = "1"\n'),
        ("own-tool", "dev/tmp/c", '[tools]\n"vfox:x/y" = "1"\n'),
        ("temp", "../temp/x", ""),
        ("own-version", "dev/tmp/e", '[tools]\njq = "2"\n'),
        ("other-host", "dev/tmp/h", '[tools]\njq = "3"\n'),
        ("broken", "dev/tmp/f", "[tools\n"),
        ("no-table", "dev/tmp/g", "tools = 1\n"),
        ("own-wrapper", "dev/tmp/d", '[wrappers.cargo]\ncommand = "cargo"\n'),
        ("project", "dev/github/p", ""),
        ("near", "dev/tmpfiles", ""),
    ):
        config = home / place / "mise.toml"
        config.parent.mkdir(parents=True)
        config.write_text(text)
        (tracked / name).symlink_to(config)
    (home / ".config/mise/config.pc.toml").write_text('[tools]\njq = "3"\n')
    for name, file in (("not-toml", ".tool-versions"), ("rust", "rust-toolchain.toml")):
        (home / "dev/tmp/a" / file).write_text("")
        (tracked / name).symlink_to(home / "dev/tmp/a" / file)
    (home / "declared.toml").write_text("")
    (home / "dev/tmp/mise.toml").symlink_to(home / "declared.toml")
    (tracked / "linked").symlink_to(home / "dev/tmp/mise.toml")
    everything = sorted(p.name for p in tracked.iterdir())

    for apply, said, left in (
        ("false", "WOULD UNTRACK", everything),
        (
            "true",
            "UNTRACKED",
            [
                "broken",
                "near",
                "no-table",
                "not-toml",
                "other-host",
                "own-tool",
                "own-version",
                "own-wrapper",
                "project",
                "rust",
            ],
        ),
    ):
        done = subprocess.run(
            ["bash", str(_repo_root() / "unix/home/.config/mise/tasks/host/prune")],
            env={
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "HOME": str(home),
                "MISE_DATA_DIR": str(tmp_path / "data"),
                "XDG_STATE_HOME": str(tmp_path / "xdg"),
                "TMPDIR": str(tmp_path / "temp"),
                "usage_apply": apply,
                "usage_staging_only": "true",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        assert f"\n{said} scratch configs: 1 in {home}/dev/tmp/a\n" in done.stdout
        assert sorted(p.name for p in tracked.iterdir()) == left
    assert (home / "dev/tmp/b/mise.toml").is_file()


def test_host_hygiene_probe_timeout_fails_and_says_it_timed_out(
    tmp_path: Path, monkeypatch
) -> None:
    """A probe that hits its limit is still a failure, and the message names the timeout, never a finding."""
    doc_mod = load_module("doctor_checks")
    home = tmp_path / "home"
    (home / ".config/mise").mkdir(parents=True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("DOTFILES_DOCTOR_SCOPE", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MISE_STATE_DIR", str(tmp_path / "state"))

    def fake_check_output(cmd, **kw):
        if "bin-paths" in cmd:
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return "[]" if "skills" in cmd else ""

    monkeypatch.setattr(doc_mod.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(doc_mod.shutil, "which", lambda _cmd: None)
    errors, _ = doc_mod.check_host_hygiene(_repo_root())
    timed_out = [e for e in errors if e.startswith("probe-timed-out:")]
    assert len(timed_out) == 1 and "`mise bin-paths` timed out after" in timed_out[0]
    assert not any(e.startswith("mise-bin-paths-failed") for e in errors)


@pytest.mark.parametrize(
    ("url", "state"),
    [
        ("https://github.com/ray-manaloto/cpp-core.git", "owned"),
        ("git@github.com:ray-manaloto/cpp-core.git", "owned"),
        ("ssh://git@github.com/Ray-Manaloto/cpp-core/", "owned"),
        ("git+ssh://git@github.com/ray-manaloto/cpp-core.git", "owned"),
        ("https://www.github.com/ray-manaloto/cpp-core.git", "owned"),
        ("git@github.com:Sortakool/x.git", "owned"),
        ("https://github.com/thehumanworks/bootstrap.git", "not-owned"),
        (
            "https://x-access-"
            + "token:not-a-real-one@github.com/ray-manaloto/cpp-core.git",
            "owned",
        ),
        ("https://github.com.evil.example/ray-manaloto/x.git", "not-owned"),
    ],
)
def test_wrapper_ownership_reads_the_origin_remote(
    tmp_path: Path, monkeypatch, url, state
) -> None:
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import project_wrappers as pw

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", url], check=True
    )
    assert pw.ownership(tmp_path / "mise.toml") == state


def test_wrapper_ownership_is_unknown_when_git_cannot_decide(
    tmp_path: Path, monkeypatch
) -> None:
    """An undecided probe is never `not-owned`: host:prune keeps the wrapper and host-hygiene names the probe."""
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import project_wrappers as pw

    def timeout(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 30)

    monkeypatch.setattr(pw.subprocess, "run", timeout)
    assert pw.ownership(tmp_path / "mise.toml") == "unknown"
    monkeypatch.setattr(
        pw.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(
            [], 128, "", "fatal: detected dubious ownership"
        ),
    )
    assert pw.ownership(tmp_path / "mise.toml") == "unknown"
    monkeypatch.setattr(
        pw.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(
            [], 128, "", "fatal: not a git repository"
        ),
    )
    assert pw.ownership(tmp_path / "mise.toml") == "not-owned"


def test_shown_origin_drops_credentials() -> None:
    sys.path.insert(0, str(_repo_root() / "unix/home/.config/mise/lib"))
    try:
        import project_wrappers as pw
    finally:
        sys.path.pop(0)
    token = "ghp" + "_notarealone"
    assert (
        pw.shown_origin(f"https://user:{token}@github.com/a/b.git")
        == "https://github.com/a/b.git"
    )
    assert pw.shown_origin(None) == "none"
    secret = "p" + "@ss/wd"
    assert (
        pw.shown_origin(f"https://u:{secret}@github.com/a/b.git")
        == "https://github.com/a/b.git"
    )
    assert pw.shown_origin("git@github.com:a/b.git") == "github.com:a/b.git"


def test_staging_dir_with_a_recent_nested_write_is_still_in_flight(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    monkeypatch.delenv("DOTFILES_STAGING_MIN_AGE_S")
    cand = tmp_path / "installs/node-abcdefgh"
    (cand / "lib/deep").mkdir(parents=True)
    (cand / "lib/deep/file").write_text("x")
    old = cand.stat().st_mtime - staging.STAGING_MIN_AGE_S - 60
    for p in (cand, cand / "lib"):
        os.utime(p, (old, old))
    monkeypatch.setattr(
        staging, "_collect_mise_ls_install_refs", lambda _h: (set(), None)
    )
    monkeypatch.setattr(staging, "install_reference_reasons", lambda _i, _h, _c: {})
    kept: dict[Path, str] = {}
    orphans, _ = staging.find_orphaned_mise_staging_dirs(
        tmp_path / "installs", tmp_path, kept=kept
    )
    assert orphans == [] and cand in kept


def test_wrapper_ownership_of_a_refused_checkout_is_unknown_not_third_party(
    tmp_path: Path, monkeypatch
) -> None:
    """git reads a safe.directory-refused checkout as no repository; that must never read as `not-owned`."""
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import project_wrappers as pw

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "remote",
            "add",
            "origin",
            "https://github.com/ray-manaloto/x.git",
        ],
        check=True,
    )
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    # CI runners trust every directory (`safe.directory=*` in their global config); refuse as a real host would.
    (tmp_path / "empty.gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    probe = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if probe.returncode == 0:
        pytest.skip(
            "this git does not refuse a foreign-owned checkout here; the stderr path is covered by the mock test"
        )
    assert pw.ownership(tmp_path / "mise.toml") == "unknown"


def test_staging_age_skips_an_unreadable_entry(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    cand = tmp_path / "node-abcdefgh"
    (cand / "locked").mkdir(parents=True)
    (cand / "gone").write_text("x")
    (cand / "locked").chmod(0)
    try:
        (
            cand / "gone"
        ).unlink()  # removed before the walk reaches it; the walk still returns
        assert staging._newest_mtime(cand) >= cand.stat().st_mtime
    finally:
        (cand / "locked").chmod(0o700)


def test_mise_version_alias_is_not_a_reference(tmp_path: Path, monkeypatch) -> None:
    """mise's own `installs/<tool>/<prefix> -> ./<version>` links never keep a version; cross-tool links do."""
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    home = tmp_path / "home"
    installs = home / ".local/share/mise/installs"
    tombi = installs / "tombi"
    (tombi / "1.11.4").mkdir(parents=True)
    (tombi / "1.11").symlink_to("./1.11.4")
    (tombi / "latest").symlink_to("./1.11.4")
    # A sibling link a person made (not a version prefix) is a real reference.
    (installs / "taplo" / "1.0.0").mkdir(parents=True)
    (installs / "taplo" / "pinned").symlink_to("./1.0.0")
    python = installs / "python" / "3.12.1"
    python.mkdir(parents=True)
    pipx = installs / "pipx-tool" / "1.0" / "venv"
    pipx.mkdir(parents=True)
    (pipx / "python").symlink_to("../../../python/3.12.1")
    # A direct child that leaves its tool dir (mise staging, `age/1.3.2 -> ../age-7newbu5w`) still counts.
    (installs / "age-7newbu5w").mkdir()
    (installs / "age").mkdir()
    (installs / "age" / "1.3.2").symlink_to("../age-7newbu5w")

    monkeypatch.setattr(staging, "_worktree_refs", lambda: iter(()))
    monkeypatch.setattr(staging, "_linux_process_refs", lambda *_: iter(()))
    monkeypatch.setattr(staging, "_mac_process_refs", lambda: iter(()))
    monkeypatch.setattr(staging, "_collect_ps_cmdlines", lambda: ([], None))
    monkeypatch.setattr(staging, "_collect_launchagent_refs", lambda _h: ([], None))
    kept = staging.install_reference_reasons(
        installs,
        home,
        [
            tombi / "1.11.4",
            python,
            installs / "age-7newbu5w",
            installs / "taplo" / "1.0.0",
        ],
    )
    assert set(kept) == {
        python,
        installs / "age-7newbu5w",
        installs / "taplo" / "1.0.0",
    }


def test_host_prune_prunes_per_candidate_and_runs_every_section(tmp_path: Path) -> None:
    """A kept version protects only itself, and a failed cache prune never stops the later sections."""
    fx = _setup_mise_fixture(tmp_path)
    installs = fx["installs_dir"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kept = installs / "python" / "3.11.0"
    free = installs / "python" / "3.10.0"
    alias_only = installs / "tombi" / "1.11.4"
    node_kept = installs / "node" / "20.1.0"
    node_free = installs / "node" / "20.0"
    # #1482: a kept link and a free folder share one version; only the folder name names the free one.
    ts_real = installs / "typescript-2pjyfj5r"
    ts_link = installs / "npm-typescript" / "7.0.2"
    ts_free = installs / "npm-typescript" / "7.0.2~aube~2c6536da98dc30e2"
    for path in (kept, free, alias_only, node_kept, node_free, ts_real, ts_free):
        path.mkdir(parents=True)
    (installs / "tombi" / "1.11").symlink_to("./1.11.4")
    local_bin = fx["home"] / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "python3.11").symlink_to(kept)
    (local_bin / "node20").symlink_to(node_kept)
    ts_link.symlink_to("../typescript-2pjyfj5r")
    (local_bin / "tsc").symlink_to(ts_real)
    calls = tmp_path / "mise.calls"
    prunable = {
        "npm:typescript": [
            {"version": "7.0.2", "install_path": str(ts_link)},
            {"version": "7.0.2", "install_path": str(ts_free)},
        ],
        "python": [
            {"version": "3.11.0", "install_path": str(kept)},
            {"version": "3.10.0", "install_path": str(free)},
        ],
        "tombi": [{"version": "1.11.4", "install_path": str(alias_only)}],
        "node": [
            {"version": "20.1.0", "install_path": str(node_kept)},
            {"version": "20.0", "install_path": str(node_free)},
        ],
    }
    _write_exec(
        bin_dir / "mise",
        f"""#!/bin/sh
printf '%s\\n' "$*" >> '{calls}'
case " $* " in
  *" ls --prunable --json "*) printf '%s' '{json.dumps(prunable)}' ;;
  *" ls --installed --json "*) printf '{{}}' ;;
  *" doctor --json "*) printf '{{}}' ;;
  *" cache prune "*) echo "failed to remove: Permission denied (os error 13)" >&2; exit 1 ;;
  *" uninstall --dry-run python@3.10.0 "*) echo "mise python@3.10.0   remove ~/{free.relative_to(fx["home"])}, ~/.cache/mise/python/3.10.0" >&2 ;;
  *" uninstall --dry-run npm:typescript@7.0.2 "*) echo "mise npm:typescript@7.0.2   remove {ts_link}" >&2 ;;
  *" uninstall --dry-run npm:typescript@{ts_free.name} "*) echo "mise npm:typescript@7.0.2   remove {ts_free}" >&2 ;;
  # A fuzzy match (20.0 -> 20.1.0): the dry run names the kept install, so the real run must not happen.
  *" uninstall --dry-run node@20.0 "*) echo "mise node@20.1.0   remove {node_kept}" >&2 ;;
  *) exit 0 ;;
esac
""",
    )
    _write_exec(
        bin_dir / "lsof",
        f"#!/bin/sh\nprintf 'p{os.getpid()}\\0\\nfcwd\\0n/\\0\\nftxt\\0n/bin/sh\\0\\n'\n",
    )
    _write_exec(
        bin_dir / "git",
        f"#!/bin/sh\nprintf 'worktree %s\\0HEAD test\\0detached\\0\\0' '{tmp_path / 'nowhere'}'\n",
    )
    _write_exec(
        bin_dir / "ps",
        f"""#!/bin/sh
if [ "$2" = "pid=,uid=,stat=" ]; then echo "{os.getpid()} {os.getuid()} S"; exit 0; fi
printf '%s\\n' '/bin/zsh -i'
""",
    )
    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    proc = subprocess.run(
        ["bash", str(_repo_root() / "unix/home/.config/mise/tasks/host/prune")],
        env={
            **_PRUNE_LIMITS,
            "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
            "HOME": str(fx["home"]),
            "MISE_DATA_DIR": str(fx["data_dir"]),
            "MISE_STATE_DIR": str(fx["state_dir"]),
            "DOTFILES_STAGING_MIN_AGE_S": "0",
            "usage_apply": "true",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert any(line.endswith("prune --yes tombi") for line in lines), lines
    assert any(line.endswith("uninstall --yes python@3.10.0") for line in lines), lines
    assert not any(
        "python@3.11.0" in line or line.endswith("prune --yes python") for line in lines
    ), lines
    assert f"KEEP  installation: {kept}" in proc.stdout
    typescript = [ln for ln in lines if "uninstall --yes npm:typescript" in ln]
    assert [ln.split()[-1] for ln in typescript] == [
        f"npm:typescript@{ts_free.name}"
    ] * 2, lines  # once per backend pass; the fake removes nothing
    assert not any(line.endswith("uninstall --yes node@20.0") for line in lines), lines
    assert "mise uninstall node@20.0: dry run would not remove exactly" in proc.stderr
    assert "FAILED mise cache prune: exit 1" in proc.stderr
    # Sections after the cache prune still ran: reshim and the staging prune.
    assert any(line.endswith("reshim --force") for line in lines), lines
    assert f"REMOVED orphaned staging dir: {fx['orphan_dir']}" in proc.stdout
