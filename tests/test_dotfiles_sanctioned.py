"""Behaviour of the dotfiles-sanctioned launcher: pinned fetch, verified export, scrubbed environment, mise shim."""

from __future__ import annotations

import ast
import os
import subprocess
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "unix/home/.local/bin/dotfiles-sanctioned"
SHIM = REPO / "libexec/sanctioned/mise"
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
    }
    for key, value in poison.items():
        monkeypatch.setenv(key, value)
    export = tmp_path / "export"
    env = ds.build_env(
        export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path / "home"
    )
    for dropped in ("PYTHONPATH", "BASH_ENV", "GIT_DIR", "GIT_CONFIG_COUNT", "MISE_CONFIG_DIR", "LD_PRELOAD",
                    "DOTFILES_SHIPKIT_BIN", "DOTFILES_PR_SHIP_REAL_GIT", "MISE_PROJECT_ROOT"):  # fmt: skip
        assert dropped not in env
    assert env["HOME"] == str(tmp_path / "home")
    assert env["PATH"].split(":")[0] == str(export / "libexec/sanctioned")
    assert "/evil" not in env["PATH"]
    assert env["DOTFILES_TRUSTED_ROOT"] == str(export)
    assert env["DOTFILES_CALLER_DIR"] == str(tmp_path / "wt")
    assert env["MISE_YES"] == "1"
    assert env["GH_TOKEN"] == "keep-me"
    assert env["LC_ALL"] == "C"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ([], "usage"),
        (["tag"], "usage"),
        (["gate:slot", "--", "git", "push"], "usage"),
        (["gh:dispatch", "--workflow", "ci.yml", ":::", "evil:task"], r":::"),
        (["--slot", "gh:dispatch", "--workflow", "ci.yml"], "--slot applies only"),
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
        "/m/mise", "-C", str(export), "run", "gate:slot", "--", "mise", "run", "pr:ship", "--title", "t",
    ]  # fmt: skip


def _shim(tmp_path: Path, *args: str, cwd: Path) -> list[str]:
    fake = tmp_path / "real-mise"
    fake.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$@"\nprintf "caller=%s\\n" "${DOTFILES_CALLER_DIR:-}"\n'
    )
    fake.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "DOTFILES_REAL_MISE": str(fake),
        "DOTFILES_TRUSTED_ROOT": "/trusted",
    }
    out = subprocess.run(
        [str(SHIM), *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return out.stdout.splitlines()


def test_shim_forces_nested_runs_onto_the_trusted_root(tmp_path: Path) -> None:
    caller = tmp_path.resolve()
    assert _shim(tmp_path, "-C", "/evil", "run", "pr:land", "--pr", "1", cwd=caller) == [
        "-C", "/trusted", "run", "pr:land", "--pr", "1", f"caller={caller}",
    ]  # fmt: skip
    assert _shim(tmp_path, "--cd=/evil", "-q", "r", "x", cwd=caller)[:4] == [
        "-C",
        "/trusted",
        "-q",
        "r",
    ]


def test_shim_passes_other_subcommands_through(tmp_path: Path) -> None:
    caller = tmp_path.resolve()
    assert _shim(tmp_path, "which", "shipkit", cwd=caller) == [
        "which",
        "shipkit",
        "caller=",
    ]
    assert _shim(tmp_path, "-C", "/x", "doctor", "project", cwd=caller)[:4] == [
        "-C",
        "/x",
        "doctor",
        "project",
    ]


def test_launcher_parses_on_the_oldest_system_python() -> None:
    # /usr/bin/python3 on macOS is 3.9: a 3.14-only `except A, B:` made the whole launcher a SyntaxError there.
    ast.parse(LAUNCHER.read_text(encoding="utf-8"), feature_version=(3, 9))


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


def test_shim_keeps_the_original_caller_dir_for_nested_runs(tmp_path: Path) -> None:
    fake = tmp_path / "real-mise"
    fake.write_text('#!/bin/bash\nprintf "caller=%s\\n" "${DOTFILES_CALLER_DIR:-}"\n')
    fake.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "DOTFILES_REAL_MISE": str(fake),
        "DOTFILES_TRUSTED_ROOT": "/trusted",
        "DOTFILES_CALLER_DIR": "/the/worktree",
    }
    out = subprocess.run(
        [str(SHIM), "run", "x"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert out.stdout.strip() == "caller=/the/worktree"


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


def test_shim_acts_as_the_next_mise_when_the_launcher_env_is_missing(
    tmp_path: Path,
) -> None:
    """A git hook or test that clears the environment still finds the shim on PATH; it must not fail or reroute."""
    real = tmp_path / "real"
    real.mkdir()
    (real / "mise").write_text('#!/bin/sh\nprintf "real:%s" "$*"\n')
    (real / "mise").chmod(0o755)
    env = {"PATH": f"{SHIM.parent}:{real}:/usr/bin:/bin"}
    out = subprocess.run(
        [str(SHIM), "run", "x"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    assert (out.returncode, out.stdout) == (0, "real:run x")


def test_git_shim_runs_push_hooks_outside_the_trusted_env_and_passes_other_commands_through(
    tmp_path: Path,
) -> None:
    """pr:ship's push must run the repo's hooks in the ordinary environment; other git calls are untouched."""
    shim_git = SHIM.parent / "git"
    real = tmp_path / "real"
    real.mkdir()
    (real / "git").write_text(
        '#!/bin/sh\nprintf "%s|%s|%s" "$1" "${DOTFILES_TRUSTED_ROOT:-unset}" "$PATH"\n'
    )
    (real / "git").chmod(0o755)
    env = {
        "PATH": f"{SHIM.parent}:{real}:/usr/bin:/bin",
        "DOTFILES_TRUSTED_ROOT": "/trusted",
        "DOTFILES_REAL_MISE": "/m",
    }

    def run(*a: str) -> str:
        return subprocess.run(
            [str(shim_git), *a],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        ).stdout

    assert run("-C", "/x", "push", "origin") == f"-C|unset|{real}:/usr/bin:/bin"
    assert run("status") == f"status|/trusted|{SHIM.parent}:{real}:/usr/bin:/bin"


def test_guest_tool_dir_is_selected_by_layout_never_from_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MISE_DATA_DIR", "/evil")
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(tmp_path / "absent"))
    export = tmp_path / "export"
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    assert "MISE_DATA_DIR" not in env
    guest = tmp_path / "opt-mise"
    (guest / "installs").mkdir(parents=True)
    monkeypatch.setattr(ds, "GUEST_MISE_DATA", str(guest))
    env = ds.build_env(export, "/usr/local/bin/mise", tmp_path / "wt", tmp_path)
    assert (env["MISE_DATA_DIR"], env["MISE_CACHE_DIR"]) == (
        str(guest),
        f"{guest}/cache",
    )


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


def test_shim_skips_the_value_of_global_options_before_the_subcommand(
    tmp_path: Path,
) -> None:
    caller = tmp_path.resolve()
    assert _shim(tmp_path, "--env", "production", "run", "pr:land", cwd=caller) == [
        "-C", "/trusted", "--env", "production", "run", "pr:land", f"caller={caller}",
    ]  # fmt: skip
    assert _shim(tmp_path, "-j", "4", "-C", "/evil", "r", "x", cwd=caller) == [
        "-C", "/trusted", "-j", "4", "r", "x", f"caller={caller}",
    ]  # fmt: skip
    # `--env production` must not make `production` the subcommand: `which` stays a pass-through.
    assert _shim(tmp_path, "-E", "run", "which", "x", cwd=caller) == [
        "-E", "run", "which", "x", "caller=",
    ]  # fmt: skip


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


def test_shim_pins_an_implicit_task_like_run(tmp_path: Path) -> None:
    caller = tmp_path.resolve()
    assert _shim(tmp_path, "-C", "/evil", "pr:land", "--pr", "1", cwd=caller) == [
        "-C", "/trusted", "pr:land", "--pr", "1", f"caller={caller}",
    ]  # fmt: skip


@pytest.mark.parametrize("cluster", ["-yC", "-qj", "-yE"])
def test_shim_refuses_short_option_clusters_that_hide_a_value_option(
    tmp_path: Path, cluster: str
) -> None:
    fake = tmp_path / "real-mise"
    fake.write_text("#!/bin/bash\necho ran\n")
    fake.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "DOTFILES_REAL_MISE": str(fake),
        "DOTFILES_TRUSTED_ROOT": "/trusted",
    }
    result = subprocess.run(
        [str(SHIM), cluster, "/evil", "run", "x"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2 and "refused option cluster" in result.stderr
    assert "ran" not in result.stdout
    ok = subprocess.run(
        [str(SHIM), "-yq", "run", "x"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (
        ok.returncode == 0 and "ran" in ok.stdout
    )  # clusters without C, E or j still work


@pytest.mark.parametrize(
    "late", [["-C", "/evil"], ["--cd", "/evil"], ["--cd=/evil"], ["-C/evil"]]
)
def test_shim_refuses_a_second_root_after_the_subcommand(
    tmp_path: Path, late: list[str]
) -> None:
    fake = tmp_path / "real-mise"
    fake.write_text("#!/bin/bash\necho ran\n")
    fake.chmod(0o755)
    env = {
        "PATH": "/usr/bin:/bin",
        "DOTFILES_REAL_MISE": str(fake),
        "DOTFILES_TRUSTED_ROOT": "/trusted",
    }
    for argv in (["run", "t", *late], ["pr:land", *late]):
        result = subprocess.run(
            [str(SHIM), *argv],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 2 and "after the subcommand" in result.stderr
        assert "ran" not in result.stdout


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
        "DOTFILES_REAL_MISE",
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


def test_showing_the_caller_config_cannot_redirect_a_nested_run(tmp_path: Path) -> None:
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
        "DOTFILES_REAL_MISE": mise,
        "DOTFILES_TRUSTED_ROOT": str(export),
        "DOTFILES_CALLER_DIR": str(caller),
    }  # no MISE_IGNORED_CONFIG_PATHS: the caller config is fully visible
    for argv in (
        ["run", "probe:x"],
        ["probe:x"],
        ["-C", str(caller), "run", "probe:x"],
    ):
        proc = subprocess.run(
            [str(SHIM), *argv],
            cwd=caller,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert "CALLER" not in proc.stdout, argv
        assert proc.stdout.strip() == "TRUSTED" or proc.returncode != 0, argv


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
