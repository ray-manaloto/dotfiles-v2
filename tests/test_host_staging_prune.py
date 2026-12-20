"""Unit tests for inactive orphaned mise staging dir detection and pruning."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tasks_py_loader import load_module


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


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
    monkeypatch.setattr(mise_staging_prune, "_linux_process_refs", lambda _: iter(()))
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
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
        "GIT_DIR": str(tmp_path / "other.git"),
        "HOME": str(fx["home"]),
        "MISE_DATA_DIR": str(fx["data_dir"]),
        "MISE_STATE_DIR": str(fx["state_dir"]),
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
    assert fail_ps.returncode == 0, fail_ps.stderr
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
        assert scandir_prune.returncode == 0, scandir_prune.stderr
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


@pytest.mark.parametrize("same_uid", [False, True])
def test_process_permission_scope(tmp_path, monkeypatch, same_uid):
    monkeypatch.syspath_prepend(str(_repo_root() / "unix/home/.config/mise/lib"))
    import mise_staging_prune as staging

    fx = _setup_mise_fixture(tmp_path)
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

    monkeypatch.setattr(staging.sys, "platform", "linux")
    monkeypatch.setattr(staging, "_worktree_refs", lambda: iter(()))
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(Path, "readlink", readlink)
    orphans, errors = staging.find_orphaned_mise_staging_dirs(
        fx["installs_dir"], fx["home"]
    )
    if same_uid:
        assert orphans == []
        assert "process 102 denied" in errors[0]
    else:
        assert errors == []
        assert fx["orphan_dir"] in orphans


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
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "MISE_DATA_DIR": str(data),
        "MISE_STATE_DIR": str(home / ".local/state/mise"),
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


def _backend_toml(tool_dir: Path, short: str, full: str) -> None:
    tool_dir.mkdir(parents=True, exist_ok=True)
    (tool_dir / ".mise.backend.toml").write_text(
        f'short = "{short}"\nfull = "{full}"\nexplicit_backend = true\n',
        encoding="utf-8",
    )


@pytest.mark.parametrize("uninstall_fails", [False, True])
def test_host_prune_never_strands_plugin_installs(
    tmp_path: Path, uninstall_fails: bool
) -> None:
    """#1055: a plugin is removed only after the versions installed under it; installs already
    left without their plugin are swept; non-plugin installs and declared tools stay."""
    home = tmp_path / "home"
    data = home / ".local/share/mise"
    installs = data / "installs"
    plugins = data / "plugins"
    mise_dir = home / ".config" / "mise"
    mise_dir.mkdir(parents=True)
    (mise_dir / "config.toml").write_text(
        '[tools]\n"vfox:acme/vfox-kept" = "2.0.0"\n', encoding="utf-8"
    )

    # Left by an earlier run: plugin gone, version and its own alias link stay (vfox-jdx-vfox-gcloud).
    orphan = installs / "vfox-acme-vfox-demo"
    _backend_toml(orphan, "vfox:acme/vfox-demo", "vfox:acme/vfox-demo")
    (orphan / "1.0.0").mkdir()
    (orphan / "latest").symlink_to("./1.0.0")
    # Stale registered plugin with a version installed under it.
    stale = installs / "vfox-acme-vfox-stale"
    _backend_toml(stale, "vfox:acme/vfox-stale", "vfox:acme/vfox-stale")
    (stale / "3.0.0").mkdir()
    (plugins / "vfox-acme-vfox-stale").mkdir(parents=True)
    # Declared tool whose plugin is missing: never swept.
    kept = installs / "vfox-acme-vfox-kept"
    _backend_toml(kept, "vfox:acme/vfox-kept", "vfox:acme/vfox-kept")
    (kept / "2.0.0").mkdir()
    # Orphan plugin dir sharing a name with a core install: the install is not the plugin's.
    core = installs / "node"
    _backend_toml(core, "node", "core:node")
    (core / "24.0.0").mkdir()
    (plugins / "node").mkdir()
    # Unreadable backend metadata under a stale plugin dir: kept, never guessed.
    broken = installs / "vfox-acme-vfox-broken"
    broken.mkdir(parents=True)
    (broken / ".mise.backend.toml").write_text("short = [", encoding="utf-8")
    (broken / "1.0.0").mkdir()
    (plugins / "vfox-acme-vfox-broken").mkdir()
    # No backend metadata, symlinked version only (asdf-vcpkg on the Mac host): kept with its plugin.
    nometa = installs / "asdf-acme"
    nometa.mkdir(parents=True)
    (nometa / "1.0.0").symlink_to(tmp_path)
    (plugins / "asdf-acme").mkdir()
    # Metadata without a full name: never guessed to be plugin-backed.
    nofull = installs / "vfox-acme-vfox-nofull"
    nofull.mkdir(parents=True)
    (nofull / ".mise.backend.toml").write_text(
        'short = "vfox:acme/vfox-nofull"\n', encoding="utf-8"
    )
    (nofull / "1.0.0").mkdir()
    # Undeclared, plugin gone, but listed in prune.exclude: kept.
    excluded = installs / "vfox-acme-vfox-excluded"
    _backend_toml(excluded, "vfox:acme/vfox-excluded", "vfox:acme/vfox-excluded")
    (excluded / "1.0.0").mkdir()
    # Required by a tracked asdf-style project (.tool-versions): kept.
    tracked = installs / "vfox-acme-vfox-tracked"
    _backend_toml(tracked, "vfox:acme/vfox-tracked", "vfox:acme/vfox-tracked")
    (tracked / "1.0.0").mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".tool-versions").write_text(
        "vfox:acme/vfox-tracked 1.0.0\n", encoding="utf-8"
    )
    tracked_dir = home / ".local/state/mise/tracked-configs"
    tracked_dir.mkdir(parents=True)
    (tracked_dir / "proj").symlink_to(project / ".tool-versions")
    # Metadata that is not UTF-8: unknown, kept, and the run goes on.
    badutf = installs / "vfox-acme-vfox-badutf"
    badutf.mkdir(parents=True)
    (badutf / ".mise.backend.toml").write_bytes(b'short = "\xff"\n')
    (badutf / "1.0.0").mkdir()
    # A version linked to a physical dir elsewhere: references to that dir are not checked, so kept.
    linked = installs / "vfox-acme-vfox-linked"
    _backend_toml(linked, "vfox:acme/vfox-linked", "vfox:acme/vfox-linked")
    (linked / "1.0.0").symlink_to(project)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "mise-calls.log"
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
    stale_uninstall = "exit 1" if uninstall_fails else f'rm -rf "{stale / "3.0.0"}"'
    _write_exec(
        bin_dir / "mise",
        f"""#!/bin/sh
printf 'ARGS=%s\\n' "$*" >> "{log_file}"
case " $* " in
  *" ls --prunable --json "*) printf '{{}}' ;;
  *" ls --installed --json "*) printf '{{}}' ;;
  *" plugins ls "*) printf 'vfox-acme-vfox-stale\\n' ;;
  *" plugins uninstall vfox-acme-vfox-stale "*) rm -rf "{plugins / "vfox-acme-vfox-stale"}" ;;
  *" uninstall --all --yes vfox:acme/vfox-stale "*) {stale_uninstall} ;;
  *" uninstall --all --yes vfox:acme/vfox-demo "*) rm -rf "{orphan / "1.0.0"}" "{orphan / "latest"}" ;;
  *" doctor --json "*) printf '{{}}' ;;
  *" settings get prune.exclude "*) printf '["vfox:acme/vfox-excluded"]\\n' ;;
  *) exit 0 ;;
esac
""",
    )
    sys_py_dir = str(Path(shutil.which("python3") or sys.executable).parent)
    base_env = {
        "PATH": f"{bin_dir}:{sys_py_dir}:/usr/bin:/bin",
        "HOME": str(home),
        "MISE_DATA_DIR": str(data),
        "MISE_STATE_DIR": str(home / ".local/state/mise"),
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
    assert (
        "WOULD UNINSTALL install left without its plugin: vfox:acme/vfox-demo (1.0.0)"
        in dry.stdout
    )
    assert (
        "WOULD UNINSTALL versions of stale plugin vfox-acme-vfox-stale: vfox:acme/vfox-stale (3.0.0)"
        in dry.stdout
    )
    assert (orphan / "1.0.0").is_dir() and (stale / "3.0.0").is_dir()
    assert "uninstall" not in log_file.read_text(encoding="utf-8")

    applied = subprocess.run(
        ["bash", str(prune_script)],
        env={**base_env, "usage_apply": "true"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert not (orphan / "1.0.0").exists(), applied.stdout
    assert (
        "UNINSTALLED install left without its plugin: vfox:acme/vfox-demo"
        in applied.stdout
    )
    assert (kept / "2.0.0").is_dir() and "vfox:acme/vfox-kept" not in calls
    assert (core / "24.0.0").is_dir() and not (plugins / "node").exists()
    assert (broken / "1.0.0").is_dir() and (plugins / "vfox-acme-vfox-broken").is_dir()
    assert (
        "installs/vfox-acme-vfox-broken has entries but no readable plugin backend"
        in applied.stdout
    )
    assert (nometa / "1.0.0").is_symlink() and (plugins / "asdf-acme").is_dir()
    assert (nofull / "1.0.0").is_dir() and "vfox:acme/vfox-nofull" not in calls
    assert (
        excluded / "1.0.0"
    ).is_dir() and "vfox:acme/vfox-excluded is in prune.exclude" in applied.stdout
    assert "uninstall --all --yes vfox:acme/vfox-excluded" not in calls
    for kept_dir in (tracked, badutf, linked):
        assert (kept_dir / "1.0.0").exists(), kept_dir
        assert f"vfox:acme/{kept_dir.name.removeprefix('vfox-acme-')}" not in calls
    if uninstall_fails:
        # Never the #1055 state: the plugin stays while its version does.
        assert (stale / "3.0.0").is_dir() and (
            plugins / "vfox-acme-vfox-stale"
        ).is_dir()
        assert "plugins uninstall vfox-acme-vfox-stale" not in calls
        assert "KEEP  stale mise plugin: vfox-acme-vfox-stale" in applied.stdout
    else:
        assert (
            not (stale / "3.0.0").exists()
            and not (plugins / "vfox-acme-vfox-stale").exists()
        )
        assert calls.index("uninstall --all --yes vfox:acme/vfox-stale") < calls.index(
            "plugins uninstall vfox-acme-vfox-stale"
        )
