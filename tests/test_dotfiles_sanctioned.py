"""Behaviour of the dotfiles-sanctioned launcher: pinned fetch, verified export, scrubbed environment, pinned argv."""

from __future__ import annotations

import os
import subprocess
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "unix/home/.local/bin/dotfiles-sanctioned"
GIT = "/usr/bin/git"
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "HK": "0",
}


def _load():
    module = types.ModuleType("dotfiles_sanctioned")
    module.__file__ = str(LAUNCHER)
    source = LAUNCHER.read_text(encoding="utf-8")
    exec(compile(source, str(LAUNCHER), "exec"), module.__dict__)
    return module


ds = _load()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        [GIT, *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(origin: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        target = origin / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    link = origin / "link-to-tool"
    if not link.is_symlink():
        link.symlink_to("tools/run.sh")
    (origin / "tools").mkdir(exist_ok=True)
    (origin / "tools/run.sh").chmod(0o755) if (
        origin / "tools/run.sh"
    ).exists() else None
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", message)
    return _git(origin, "rev-parse", "HEAD")


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(
        repo,
        {"tools/run.sh": "#!/bin/sh\necho trusted\n", "data/allow.json": "{}\n"},
        "one",
    )
    return repo


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


def _export(origin: Path, home: Path):
    return ds.trusted_export(url=f"file://{origin}", home=home)


def test_export_matches_the_fetched_commit_and_is_reused(
    origin: Path, home: Path
) -> None:
    export, sha = _export(origin, home)
    assert sha == _git(origin, "rev-parse", "main")
    assert (export / "data/allow.json").read_text() == "{}\n"
    assert os.access(export / "tools/run.sh", os.X_OK)
    assert (export / "link-to-tool").is_symlink()
    assert not os.access(export / "data/allow.json", os.W_OK)
    again, same = _export(origin, home)
    assert (again, same) == (export, sha)


def test_edited_added_and_removed_files_refuse(origin: Path, home: Path) -> None:
    export, _ = _export(origin, home)
    allow = export / "data/allow.json"
    (export / "data").chmod(0o755)
    allow.chmod(0o644)
    allow.write_text('{"widened": true}\n')
    with pytest.raises(ds.Refused, match=r"edited: data/allow\.json"):
        _export(origin, home)
    allow.write_text("{}\n")
    (export / "data/extra.py").write_text("x = 1\n")
    with pytest.raises(ds.Refused, match=r"added: data/extra\.py"):
        _export(origin, home)
    (export / "data/extra.py").unlink()
    allow.unlink()
    with pytest.raises(ds.Refused, match=r"missing: data/allow\.json"):
        _export(origin, home)


def test_origin_moving_gets_a_new_export_and_never_a_stale_one(
    origin: Path, home: Path
) -> None:
    first, first_sha = _export(origin, home)
    second_sha = _commit(origin, {"data/allow.json": '{"v": 2}\n'}, "two")
    second, got = _export(origin, home)
    assert got == second_sha != first_sha
    assert (second / "data/allow.json").read_text() == '{"v": 2}\n'
    assert (first / "data/allow.json").read_text() == "{}\n"


def test_failed_fetch_refuses_instead_of_using_the_last_export(
    origin: Path, home: Path, tmp_path: Path
) -> None:
    _export(origin, home)
    with pytest.raises(ds.Refused, match="git fetch failed"):
        ds.trusted_export(url=f"file://{tmp_path}/missing.git", home=home)


def test_environment_drops_caller_controlled_redirections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poison = {
        "PYTHONPATH": "/evil",
        "BASH_ENV": "/evil/rc",
        "GIT_DIR": "/evil/.git",
        "GIT_CONFIG_COUNT": "1",
        "MISE_PROJECT_ROOT": "/evil",
        "MISE_CONFIG_DIR": "/evil",
        "DOTFILES_SHIPKIT_BIN": "/evil/shipkit",
        "DOTFILES_PR_SHIP_REAL_GIT": "/evil/git",
        "PATH": "/evil/bin:/usr/bin",
        "HOME": "/evil/home",
        "LD_PRELOAD": "/evil.so",
        "GH_TOKEN": "keep-me",
        "LC_ALL": "C",
        "MISE_YES": "1",
        "DOTFILES_GATE_FULL": "1",
    }
    for key, value in poison.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "absent"))
    export = tmp_path / "export"
    env = ds.build_env(
        export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path / "home"
    )
    for dropped in ("PYTHONPATH", "BASH_ENV", "GIT_DIR", "GIT_CONFIG_COUNT", "MISE_CONFIG_DIR", "LD_PRELOAD",
                    "DOTFILES_SHIPKIT_BIN", "DOTFILES_PR_SHIP_REAL_GIT", "MISE_PROJECT_ROOT"):  # fmt: skip
        assert dropped not in env
    assert env["HOME"] == str(tmp_path / "home")
    shims = str(tmp_path / "home/.local/share/mise/shims")
    assert env["PATH"].split(":")[:2] == [shims, "/usr/local/bin"]
    assert str(export) not in env["PATH"]  # no git or mise forwarding wrappers (LR6)
    assert "DOTFILES_REAL_MISE" not in env
    assert "/evil" not in env["PATH"]
    assert env["DOTFILES_TRUSTED_ROOT"] == str(export)
    assert env["DOTFILES_CALLER_DIR"] == str(tmp_path / "wt")
    assert env["MISE_YES"] == "1"
    assert env["GH_TOKEN"] == "keep-me"
    assert env["LC_ALL"] == "C"
    assert env["DOTFILES_GATE_FULL"] == "1"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "usage"),
        (["tag"], "usage"),
        (["gate:slot", "--", "git", "push"], "usage"),
        (["gh:dispatch", "--workflow", "ci.yml", ":::", "evil:task"], r":::"),
        (["--slot", "gh:dispatch", "--workflow", "ci.yml"], "--slot applies only"),
        (["--slot", "agents:launch", "demo"], "--slot applies only"),
        (["agents:launch", "demo", ":::", "pr:finish"], r":::"),
    ],
)
def test_parse_refuses_anything_but_one_sanctioned_task(
    argv: list[str], message: str
) -> None:
    with pytest.raises(ds.Refused, match=message):
        ds.parse(argv)


def test_argv_runs_the_task_from_the_export_and_the_slot_form_wraps_the_payload(
    tmp_path: Path,
) -> None:
    export = tmp_path / "export"
    assert ds.parse(["--slot", "pr:ship", "--title", "t"]) == (
        "pr:ship",
        ["--title", "t"],
        True,
    )
    assert ds.build_argv("/m/mise", export, "gh:dispatch", ["--workflow", "ci.yml"], False) == [
        "/m/mise", "-C", str(export), "run", "gh:dispatch", "--workflow", "ci.yml",
    ]  # fmt: skip
    assert ds.build_argv("/m/mise", export, "pr:ship", ["--title", "t"], True) == [
        "/m/mise", "-C", str(export), "run", "gate:slot", "--",
        "/m/mise", "-C", str(export), "run", "pr:ship", "--title", "t",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "rest",
    [
        ["-C", "/evil"],
        ["--cd=/evil"],
        ["-yC", "/evil"],
        ["-C/evil", "run", "evil:task"],
        ["evil:task"],
    ],
)
@pytest.mark.parametrize("slot", [False, True])
def test_caller_arguments_only_ever_follow_the_pinned_task(
    tmp_path: Path, rest: list[str], slot: bool
) -> None:
    """The bypasses earlier review rounds found against the old `mise` shim (a global option value read as the
    subcommand, `-C` after the subcommand, option clusters, an implicit colon task) have no parser to defeat: the
    launcher emits `<mise> -C <export> run <task>` itself and caller arguments only ever come after <task>."""
    export = tmp_path / "export"
    argv = ds.build_argv("/m/mise", export, "pr:ship", rest, slot)
    pinned = ["/m/mise", "-C", str(export), "run"]
    assert argv[:4] == pinned
    assert argv[-len(rest) - 5 :] == [*pinned, "pr:ship", *rest]
    assert argv.count("-C") == (1 + slot) + rest.count("-C")


def test_launcher_runs_as_a_process_and_refuses_unknown_tasks(tmp_path: Path) -> None:
    system_python = "/usr/bin/python3"
    if not os.access(system_python, os.X_OK):
        pytest.skip("no /usr/bin/python3")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    proc = subprocess.run(
        [system_python, "-IB", str(LAUNCHER), "not:a-task"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "usage" in proc.stderr


def test_environment_ignores_the_callers_mise_config(tmp_path: Path) -> None:
    export = tmp_path / "export"
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    assert env["MISE_IGNORED_CONFIG_PATHS"] == str(tmp_path / "wt")


def test_fetch_never_sees_the_callers_trust_variables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", "/evil/ca.pem")
    monkeypatch.setenv("GIT_SSL_CAINFO", "/evil/ca.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1055")
    env = ds.git_env()
    assert "SSL_CERT_FILE" not in env
    assert "GIT_SSL_CAINFO" not in env
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:1055"


def test_prune_keeps_recent_exports_for_long_running_tasks(
    origin: Path, home: Path
) -> None:
    first, _ = _export(origin, home)
    for n in range(2, 7):
        _commit(origin, {"data/allow.json": f'{{"v": {n}}}\n'}, f"c{n}")
        _export(origin, home)
    assert first.exists()
    assert len(list((home / ".local/share/dotfiles-v2/trusted/exports").iterdir())) == 6
    old = time.time() - 3 * 24 * 3600
    os.utime(first, (old, old))  # the oldest of all
    for path in first.parent.iterdir():
        if path != first:
            os.utime(path, (old + 3600, old + 3600))
    _commit(origin, {"data/allow.json": '{"v": 7}\n'}, "c7")
    _export(origin, home)
    assert not first.exists()


def test_guest_tool_dir_is_selected_by_layout_never_from_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MISE_DATA_DIR", "/evil")
    monkeypatch.setenv("MISE_ENV", "evil")
    monkeypatch.setenv("container", "evil")
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "absent"))
    monkeypatch.setattr(ds, "GUEST_LEASE_MOUNTS", (), raising=False)
    export = tmp_path / "export"
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    assert "MISE_DATA_DIR" not in env
    assert "MISE_ENV" not in env
    assert "container" not in env
    guest = tmp_path / "opt-mise"
    (guest / "installs").mkdir(parents=True)
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(guest))
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    assert (env["MISE_DATA_DIR"], env["MISE_CACHE_DIR"]) == (
        str(guest),
        f"{guest}/cache",
    )


def test_guest_layout_derives_agent_secrets_llvm_shims_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red first: launcher build_env must derive ~/.config/agent-secrets/bin, /usr/lib/llvm-23/bin,
    guest shims, MISE_ENV and container from the guest layout, never caller PATH/env."""
    home = tmp_path / "home"
    (home / ".config/agent-secrets/bin").mkdir(parents=True)
    guest_mise = tmp_path / "opt-mise"
    (guest_mise / "installs").mkdir(parents=True)
    (guest_mise / "shims").mkdir(parents=True)
    llvm_bin = tmp_path / "llvm-23/bin"
    llvm_bin.mkdir(parents=True)
    container_mount = tmp_path / "run-agent-secrets"
    container_mount.mkdir()
    vm_mount = tmp_path / "vm-agent-secrets"
    vm_mount.mkdir()
    export = tmp_path / "export"
    wt = tmp_path / "wt"

    monkeypatch.setenv("PATH", "/caller/bin:/usr/bin")
    monkeypatch.setenv("MISE_ENV", "caller-env")
    monkeypatch.setenv("container", "caller-ctr")
    monkeypatch.setattr(ds, "GUEST_SYSTEM_PATH", (str(llvm_bin),), raising=False)

    # Container guest: lease mount + /opt/mise + llvm-23
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(guest_mise))
    monkeypatch.setattr(
        ds,
        "GUEST_LEASE_MOUNTS",
        ((str(container_mount), "container"), (str(tmp_path / "absent-vm"), "vm")),
        raising=False,
    )
    c_env = ds.build_env(export, "/usr/local/bin/mise", wt, home)
    c_path = c_env["PATH"].split(":")
    assert c_path[0] == f"{home}/.config/agent-secrets/bin"
    assert str(llvm_bin) in c_path
    assert c_path.index(str(llvm_bin)) < c_path.index("/usr/bin")
    assert f"{guest_mise}/shims" in c_path
    assert f"{home}/.local/share/mise/shims" not in c_path
    assert c_env["MISE_ENV"] == "container"
    assert c_env["container"] == "docker"
    assert c_env["MISE_DATA_DIR"] == str(guest_mise)

    # VM guest: VM lease mount, no /opt/mise
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "absent-mise"))
    monkeypatch.setattr(
        ds,
        "GUEST_LEASE_MOUNTS",
        ((str(tmp_path / "absent-ctr"), "container"), (str(vm_mount), "vm")),
        raising=False,
    )
    v_env = ds.build_env(export, "/usr/local/bin/mise", wt, home)
    v_path = v_env["PATH"].split(":")
    assert v_path[0] == f"{home}/.config/agent-secrets/bin"
    assert f"{home}/.local/share/mise/shims" in v_path
    assert v_env["MISE_ENV"] == "vm"
    assert "container" not in v_env
    assert "MISE_DATA_DIR" not in v_env

    # Host: no lease mount, no /opt/mise -> no ~/.config/agent-secrets/bin on PATH
    monkeypatch.setattr(ds, "GUEST_LEASE_MOUNTS", (), raising=False)
    h_env = ds.build_env(export, "/usr/local/bin/mise", wt, home)
    assert f"{home}/.config/agent-secrets/bin" not in h_env["PATH"].split(":")
    assert "MISE_ENV" not in h_env
    assert "container" not in h_env


def test_a_guest_without_a_usable_lease_is_refused_before_anything_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    home, mount = tmp_path / "home", tmp_path / "agent-secrets"
    gh = home / ".config/agent-secrets/bin/gh"
    gh.parent.mkdir(parents=True)
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "opt-mise"))
    monkeypatch.setattr(ds, "GUEST_LEASE_MOUNTS", ((str(mount), "container"),))
    ds.require_guest_lease("pr:ship", home)  # a host has no lease and needs none

    vm_env = home / ".config/dotfiles-v2/vm-env.sh"
    vm_env.parent.mkdir(parents=True)
    vm_env.touch()
    with pytest.raises(ds.Refused, match="not mounted"):  # a VM that lost its share
        ds.require_guest_lease("pr:ship", home)
    vm_env.unlink()
    (tmp_path / "opt-mise/installs").mkdir(parents=True)
    with pytest.raises(
        ds.Refused, match="not mounted"
    ):  # a container without the mount
        ds.require_guest_lease("gh:reply", home)

    mount.mkdir()
    assert sorted(ds.LEASE_FREE_TASKS) == [
        "container:project-lead-tab",
        "container:project-up",
        "release:tag",
    ]
    needs_lease = ds.TASKS - ds.LEASE_FREE_TASKS
    for task in needs_lease:
        with pytest.raises(ds.Refused, match="wrapper"):
            ds.require_guest_lease(task, home)
    gh.touch(mode=0o600)
    with pytest.raises(ds.Refused, match="not executable"):
        ds.require_guest_lease("pr:ship", home)
    for task in ds.LEASE_FREE_TASKS:
        ds.require_guest_lease(task, home)

    monkeypatch.setattr(ds, "home_dir", lambda: home)
    monkeypatch.setattr(ds, "trusted_export", lambda **_: pytest.fail("fetched"))
    assert ds.main(["pr:ship", "--preflight"]) == ds.EX_REFUSED
    assert "lease wrapper" in capsys.readouterr().err

    gh.chmod(0o700)
    for task in needs_lease:
        ds.require_guest_lease(task, home)

    # The wrapper is gone only while the task's environment is built: the task must not start without it.
    build_env = ds.build_env

    def build_without_the_wrapper(*args) -> dict[str, str]:
        gh.chmod(0o600)
        env = build_env(*args)
        gh.chmod(0o700)
        return env

    started: list[dict[str, str]] = []
    monkeypatch.setattr(
        ds, "trusted_export", lambda **_: (tmp_path / "export", "0" * 40)
    )
    monkeypatch.setattr(ds, "_first_executable", lambda *_: "/usr/bin/true")
    monkeypatch.setattr(ds.os, "chdir", lambda _: None)
    monkeypatch.setattr(ds.os, "execve", lambda *args: started.append(args[2]))
    monkeypatch.setattr(ds, "build_env", build_without_the_wrapper)
    assert ds.main(["pr:ship"]) == ds.EX_REFUSED
    assert "lease wrapper" in capsys.readouterr().err
    assert started == []
    ds.main(["release:tag"])  # exempt: starts without the wrapper
    assert "DOTFILES_GUEST_GH" not in started.pop()
    monkeypatch.setattr(ds, "build_env", build_env)
    ds.main(["pr:ship"])
    assert started.pop()["DOTFILES_GUEST_GH"] == str(gh)

    # A host has no lease and starts without one.
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "none"))
    monkeypatch.setattr(ds, "GUEST_LEASE_MOUNTS", ())
    ds.main(["pr:ship"])
    assert "DOTFILES_GUEST_GH" not in started.pop()


def test_environment_keeps_the_herdr_terminal_ids_for_the_self_land_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HC_TERMINAL_ID", "t-12")
    monkeypatch.setenv("HERDR_TERMINAL", "tab-3")
    env = ds.build_env(
        tmp_path / "export", "/usr/local/bin/mise", tmp_path / "wt", tmp_path / "home"
    )
    assert env["HC_TERMINAL_ID"] == "t-12"
    assert env["HERDR_TERMINAL"] == "tab-3"


def test_prune_never_removes_an_export_a_running_launch_still_holds(
    origin: Path, home: Path
) -> None:
    exports = home / ".local/share/dotfiles-v2/trusted/exports"
    first, _ = ds.trusted_export(url=f"file://{origin}", home=home, hold=True)
    try:
        for n in range(2, 7):
            _commit(origin, {"data/allow.json": f'{{"v": {n}}}\n'}, f"c{n}")
            _export(origin, home)
        old = time.time() - 3 * 24 * 3600
        os.utime(first, (old, old))  # the oldest of all, and old enough to prune
        for path in exports.iterdir():
            if path != first:
                os.utime(path, (old + 3600, old + 3600))
        _commit(origin, {"data/allow.json": '{"v": 7}\n'}, "c7")
        _export(origin, home)
        assert first.exists()  # held by the running launch
    finally:
        ds.release_held()
    _commit(origin, {"data/allow.json": '{"v": 8}\n'}, "c8")
    _export(origin, home)
    assert not first.exists()  # released, so the next prune removes it


def _gate_module():
    import importlib.util

    path = REPO / "tasks/py/local_gate_receipt.py"
    spec = importlib.util.spec_from_file_location("local_gate_receipt_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _real_mise() -> str:
    import shutil

    found = shutil.which("mise")
    if not found:
        pytest.skip("no mise on PATH")
    return found


def test_gates_see_the_caller_config_but_keep_the_trusted_launcher_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = ds.build_env(
        tmp_path / "export", "/usr/local/bin/mise", tmp_path / "wt", tmp_path
    )
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert os.environ["MISE_IGNORED_CONFIG_PATHS"] == str(tmp_path / "wt")
    _gate_module().show_caller_config()
    assert "MISE_IGNORED_CONFIG_PATHS" not in os.environ
    for kept in (
        "DOTFILES_TRUSTED_ROOT",
        "DOTFILES_CALLER_DIR",
        "MISE_TRUSTED_CONFIG_PATHS",
    ):
        assert os.environ[kept] == env[kept]


def test_py_deps_finds_the_callers_deps_provider_once_the_gate_shows_its_config(
    tmp_path: Path,
) -> None:
    # Red-to-green for the `Provider 'uv' not found` failure of hk py-deps under the launcher.
    mise = _real_mise()
    caller = tmp_path / "wt"
    caller.mkdir()
    (caller / "mise.toml").write_text("[deps.uv]\n", encoding="utf-8")
    export = tmp_path / "export"
    export.mkdir()
    base = ds.build_env(export, mise, caller, tmp_path)
    base["PATH"] = os.environ["PATH"]
    base["MISE_TRUSTED_CONFIG_PATHS"] = f"{export}:{caller}"
    base["MISE_DATA_DIR"] = str(tmp_path / "data")
    base["MISE_AUTO_INSTALL"] = "0"
    deps = [mise, "deps", "uv", "--explain"]

    def run(env: dict[str, str]) -> str:
        proc = subprocess.run(
            deps, cwd=caller, env=env, capture_output=True, text=True, check=False
        )
        return proc.stdout + proc.stderr

    assert "Provider 'uv' not found" in run(
        base
    )  # red: the launcher hides the caller config
    shown = dict(base)
    shown.pop("MISE_IGNORED_CONFIG_PATHS")  # what show_caller_config does to os.environ
    assert "Provider 'uv' not found" not in run(shown)  # green


def test_showing_the_caller_config_cannot_redirect_a_pinned_run(tmp_path: Path) -> None:
    """With the caller's config fully visible, the argv the launcher builds (and its gate:slot payload) still runs
    the export's task: the root is in the argv, so caller config and caller arguments cannot move it."""
    mise = _real_mise()
    caller = tmp_path / "wt"
    export = tmp_path / "export"
    for root, word in ((caller, "CALLER"), (export, "TRUSTED")):
        root.mkdir()
        (root / "mise.toml").write_text(
            f'[tasks."probe:x"]\nrun = "echo {word}"\n', encoding="utf-8"
        )
    env = {
        "PATH": f"/usr/bin:/bin:{Path(mise).parent}",
        "HOME": str(tmp_path),
        "MISE_DATA_DIR": str(tmp_path / "data"),
        "MISE_TRUSTED_CONFIG_PATHS": f"{export}:{caller}",
        "DOTFILES_TRUSTED_ROOT": str(export),
        "DOTFILES_CALLER_DIR": str(caller),
    }  # no MISE_IGNORED_CONFIG_PATHS: the caller config is fully visible
    for rest in ([], ["-C", str(caller)], ["--cd", str(caller)]):
        argv = ds.build_argv(mise, export, "probe:x", rest, False)
        payload = ds.build_argv(mise, export, "probe:x", rest, True)
        payload = payload[payload.index("--") + 1 :]
        for command in (argv, payload):
            proc = subprocess.run(
                command,
                cwd=caller,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            assert proc.returncode == 0, (command, proc.stderr)
            assert proc.stdout.startswith("TRUSTED"), (command, proc.stdout)
            assert "CALLER" not in proc.stdout, command


def test_no_shim_answers_for_git_or_mise_inside_the_launched_task(
    tmp_path: Path,
) -> None:
    """The old git shim re-exec'd itself forever when a fixture's fake git sent it back (sys CPU at 70%+). The
    launched task now resolves `git` and `mise` to the real binaries on a fixed PATH, so a hook or a fixture sees
    plain git and every git call is exactly one process."""
    import shutil

    export = tmp_path / "export"
    (export / "libexec/sanctioned").mkdir(parents=True)
    for name in ("git", "mise"):
        decoy = export / "libexec/sanctioned" / name
        decoy.write_text("#!/bin/sh\nexit 99\n")
        decoy.chmod(0o755)
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    git = shutil.which("git", path=env["PATH"])
    assert git is not None and not git.startswith(str(export))
    mise = shutil.which("mise", path=env["PATH"])
    assert mise is None or not mise.startswith(str(export))


def test_every_gate_entry_point_drops_the_ignored_config_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _gate_module()
    monkeypatch.setenv("MISE_IGNORED_CONFIG_PATHS", str(tmp_path))
    seen: dict[str, str | None] = {}
    monkeypatch.setattr(module, "git", lambda *a, **k: str(tmp_path))
    monkeypatch.setattr(module, "scrub_git_environment", lambda: None)
    monkeypatch.setattr(
        module,
        "run_gates",
        lambda *a: (
            seen.setdefault("run", os.environ.get("MISE_IGNORED_CONFIG_PATHS")) or 0
        ),
    )
    assert module.main("run") == 0
    assert seen["run"] is None  # red if main() stops dropping the variable
    monkeypatch.setattr(module, "validate_mutable_hk_inputs", lambda *a: None)
    monkeypatch.setattr(module, "validate_hk_plan", lambda *a: None)
    source = {"MISE_IGNORED_CONFIG_PATHS": "x", "PATH": "/usr/bin"}
    assert "MISE_IGNORED_CONFIG_PATHS" not in module.gate_input_environment(
        tmp_path, source
    )
    text = (REPO / "tasks/py/local_gate_receipt.py").read_text(encoding="utf-8")
    main_block = text.split('if __name__ == "__main__":')[1]
    assert main_block.index("show_caller_config()") < main_block.index(
        'if arguments[0] == "slot":'
    )


def _file_task_root(root: Path, word: str) -> None:
    """A dotfiles-v2-shaped root: the agents:launch file task comes from unix/home/.config/mise/tasks."""
    task = root / "unix/home/.config/mise/tasks/agents/launch"
    task.parent.mkdir(parents=True)
    task.write_text(f'#!/bin/sh\necho {word} "$@"\n', encoding="utf-8")
    task.chmod(0o755)
    (root / "mise.toml").write_text(
        '[task_config]\nincludes = ["unix/home/.config/mise/tasks"]\n', encoding="utf-8"
    )


def test_agents_launch_is_sanctioned_and_a_worktree_edited_copy_never_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red: `mise run agents:launch` from a worktree runs that worktree's own (editable) copy of the task. Green: the
    sanctioned form `dotfiles-sanctioned agents:launch` runs the export's copy with the worktree only as its cwd."""
    mise = _real_mise()
    assert ds.parse(["agents:launch", "demo", "--dry-run"]) == (
        "agents:launch",
        ["demo", "--dry-run"],
        False,
    )
    caller, export, home = tmp_path / "wt", tmp_path / "export", tmp_path / "home"
    home.mkdir()
    _file_task_root(caller, "CALLER")
    _file_task_root(export, "TRUSTED")
    base = {
        "PATH": f"/usr/bin:/bin:{Path(mise).parent}",
        "HOME": str(home),
        "MISE_DATA_DIR": str(tmp_path / "data"),
    }

    worktree_form = subprocess.run(
        [mise, "run", "-q", "agents:launch", "demo"],
        cwd=caller,
        env={**base, "MISE_TRUSTED_CONFIG_PATHS": str(caller)},
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert worktree_form.stdout.startswith("CALLER"), (
        worktree_form
    )  # the gap the sanctioned form closes

    for name in list(os.environ):
        monkeypatch.delenv(name)
    for key, value in base.items():
        monkeypatch.setenv(key, value)
    env = ds.build_env(export, mise, caller, home)
    env["MISE_DATA_DIR"] = base["MISE_DATA_DIR"]
    sanctioned = subprocess.run(
        ds.build_argv(mise, export, "agents:launch", ["demo"], False),
        cwd=caller,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert sanctioned.returncode == 0, sanctioned.stderr
    assert sanctioned.stdout.startswith("TRUSTED demo"), sanctioned.stdout
    assert "CALLER" not in sanctioned.stdout
