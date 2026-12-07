"""Developer sccache defaults: effective mise env, the container cache task and its wiring."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "unix/home/.config/mise"
CACHE_TASK = REPO_ROOT / "tasks/container/sccache-cache"
LAUNCHERS = ("CMAKE_C_COMPILER_LAUNCHER", "CMAKE_CXX_COMPILER_LAUNCHER")
# The container branch of the task needs GNU `realpath -m` (the guest's coreutils).
GNU_REALPATH = (
    shutil.which("realpath") is not None
    and subprocess.run(["realpath", "-m", "/"], capture_output=True).returncode == 0
)


def _toml(name: str) -> dict:
    return tomllib.loads((CONFIG_DIR / name).read_text(encoding="utf-8"))


def _toml_value(value: object) -> str:
    """Render a string or inline-table env value as TOML."""
    if isinstance(value, dict):
        return (
            "{ " + ", ".join(f"{k} = {json.dumps(v)}" for k, v in value.items()) + " }"
        )
    return json.dumps(value)


@pytest.fixture
def mise_env(tmp_path: Path):
    """Run `mise env --json` against a config built from the real env entries, isolated from HOME."""
    if shutil.which("mise") is None:
        pytest.skip("mise is required to resolve the effective environment")
    base, macos, container = (
        _toml("config.toml"),
        _toml("config.macos.toml"),
        _toml("config.container.toml"),
    )
    home = tmp_path / "home"
    config_dir = home / ".config/mise"
    project = tmp_path / "project"
    config_dir.mkdir(parents=True)
    project.mkdir()
    base_env = {key: base["env"][key] for key in (*LAUNCHERS, "XDG_CACHE_HOME")}
    # Keep the real expansion setting so a global env_shell_expand change is caught here.
    settings = {
        k: v for k, v in base.get("settings", {}).items() if k == "env_shell_expand"
    }
    (config_dir / "config.toml").write_text(
        "[settings]\n"
        + "".join(f"{k} = {json.dumps(v)}\n" for k, v in settings.items())
        + "[env]\n"
        + "".join(f"{k} = {_toml_value(v)}\n" for k, v in base_env.items()),
        encoding="utf-8",
    )
    overlays = {
        name: f"[env]\nSCCACHE_DIR = {_toml_value(data['env']['SCCACHE_DIR'])}\n"
        for name, data in (("macos", macos), ("container", container))
    }
    isolated = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "MISE_CONFIG_DIR": str(config_dir),
        "MISE_DATA_DIR": str(tmp_path / "data"),
        "MISE_CACHE_DIR": str(tmp_path / "cache"),
        "MISE_STATE_DIR": str(tmp_path / "state"),
        "MISE_CEILING_PATHS": str(tmp_path),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
    }

    def run(mise_env_name: str, **caller: str) -> dict[str, str]:
        # Write only the selected overlay: mise on a macOS runner may add `macos` on its own.
        for name, text in overlays.items():
            overlay = config_dir / f"config.{name}.toml"
            if name in mise_env_name.split(","):
                overlay.write_text(text, encoding="utf-8")
            else:
                overlay.unlink(missing_ok=True)
        result = subprocess.run(
            ["mise", "-C", str(project), "env", "--json"],
            env={**isolated, "MISE_ENV": mise_env_name, **caller},
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    default_cache = (
        home / "Library/Caches" if sys.platform == "darwin" else home / ".cache"
    )
    return run, default_cache


def test_launchers_default_to_sccache_only_when_unset(mise_env) -> None:
    run, _ = mise_env
    values = run("macos")
    assert [values[k] for k in LAUNCHERS] == ["sccache", "sccache"]


@pytest.mark.parametrize("caller", ["", "ccache", "$" + "LITERAL/cc", "$" + "(id)"])
def test_caller_launchers_pass_through_unchanged(mise_env, caller: str) -> None:
    """An explicit empty value turns the launcher off; other values stay literal."""
    run, _ = mise_env
    values = run("macos", **dict.fromkeys(LAUNCHERS, caller))
    assert [values[k] for k in LAUNCHERS] == [caller, caller]


def test_sccache_dir_follows_each_environment(mise_env, tmp_path: Path) -> None:
    run, default_cache = mise_env
    assert run("macos")["SCCACHE_DIR"] == str(default_cache / "sccache")
    custom_xdg = tmp_path / "xdg-cache"
    assert run("macos", XDG_CACHE_HOME=str(custom_xdg))["SCCACHE_DIR"] == str(
        custom_xdg / "sccache"
    )
    # A caller value wins: mise sets nothing, so the caller's value stays in effect.
    assert "SCCACHE_DIR" not in run("macos", SCCACHE_DIR="/srv/cache")
    assert run("container,linux")["SCCACHE_DIR"] == "/build/sccache"


def test_container_bootstrap_creates_the_cache_directory() -> None:
    container = _toml("config.container.toml")
    # Host-networked guests must not share sccache's default TCP server.
    assert container["env"]["SCCACHE_SERVER_UDS"] == {
        "default": "/tmp/sccache-dev.sock"
    }
    assert container["bootstrap"]["directories"]["/build/sccache"] == {
        "owner": "dev",
        "group": "dev",
        "mode": "0755",
    }
    assert "SCCACHE_DIR" not in _toml("config.toml")["env"]


def _cache_task(
    path: Path | str,
    *,
    cwd: Path | None = None,
    in_container: bool = False,
    mountinfo: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "container"}
    env["SCCACHE_DIR"] = str(path)
    if in_container:
        env["container"] = "docker"
    if mountinfo is not None:
        env["SCCACHE_CACHE_MOUNTINFO"] = str(mountinfo)
    return subprocess.run(
        ["bash", str(CACHE_TASK)],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_cache_task_creates_the_configured_directory(tmp_path: Path) -> None:
    configured = tmp_path / "alternate-cache" / "nested"
    result = _cache_task(configured)
    assert result.returncode == 0, result.stderr
    assert configured.is_dir()


def test_cache_task_rejects_a_relative_path(tmp_path: Path) -> None:
    result = _cache_task("relative-cache", cwd=tmp_path)
    assert result.returncode != 0
    assert "must be an absolute path" in result.stderr
    assert not (tmp_path / "relative-cache").exists()


def test_cache_task_keeps_an_existing_file(tmp_path: Path) -> None:
    existing = tmp_path / "cache-file"
    existing.write_text("existing data", encoding="utf-8")
    result = _cache_task(existing)
    assert result.returncode != 0
    assert "not a searchable writable directory" in result.stderr
    assert existing.read_text(encoding="utf-8") == "existing data"


def test_cache_task_rejects_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "cache-link"
    link.symlink_to(target)
    result = _cache_task(link)
    assert result.returncode != 0
    assert "not a searchable writable directory" in result.stderr


def test_cache_task_in_a_container_refuses_paths_off_the_build_volume(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside-build"
    result = _cache_task(outside, in_container=True)
    assert result.returncode != 0
    assert not outside.exists()
    assert (
        "/build is not mounted" in result.stderr
        or "must resolve inside the mounted /build volume" in result.stderr
    )


@pytest.mark.parametrize("task", ["up", "sync"])
def test_guest_bootstrap_checks_the_cache_after_trust(task: str) -> None:
    """Both guest scripts trust first, then run the cache task only when the ref ships it."""
    text = (REPO_ROOT / "tasks/container" / task).read_text(encoding="utf-8")
    trust = text.index(
        "run -q host:trust </dev/null\n\t\t# Create and check SCCACHE_DIR"
    )
    check = text.index("run -q container:sccache-cache </dev/null", trust)
    guard = text.index("[ -f /workspace/tasks/container/sccache-cache ]", trust)
    assert trust < guard < check
    assert text.count("container:sccache-cache") == 1


def _mountinfo(tmp_path: Path, *mount_points: str) -> Path:
    path = tmp_path / "mountinfo"
    path.write_text(
        "".join(
            f"{n} 1 0:{n} / {point} rw,relatime - ext4 /dev/x rw\n"
            for n, point in enumerate(mount_points, start=20)
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.skipif(
    not GNU_REALPATH,
    reason="needs GNU realpath -m (the guest's coreutils)",
)
def test_cache_task_decodes_escaped_nested_mounts(tmp_path: Path) -> None:
    """A nested mount whose name holds a space appears as \\040 in mountinfo."""
    mountinfo = _mountinfo(tmp_path, "/", "/build", r"/build/team\040cache")
    result = _cache_task(
        "/build/team cache/sccache", in_container=True, mountinfo=mountinfo
    )
    assert result.returncode != 0
    assert "must resolve inside the mounted /build volume" in result.stderr


@pytest.mark.skipif(
    not GNU_REALPATH,
    reason="needs GNU realpath -m (the guest's coreutils)",
)
def test_cache_task_keeps_backslashes_in_the_configured_path(tmp_path: Path) -> None:
    """mountinfo writes a backslash as \\134; the configured path is compared byte for byte."""
    mountinfo = _mountinfo(tmp_path, "/", "/build", r"/build/a\134tb")
    result = _cache_task(r"/build/a\tb/sccache", in_container=True, mountinfo=mountinfo)
    assert result.returncode != 0
    assert "must resolve inside the mounted /build volume" in result.stderr


def test_cache_task_in_a_container_needs_the_build_mount(tmp_path: Path) -> None:
    mountinfo = _mountinfo(tmp_path, "/", r"/build\040old")
    result = _cache_task("/build/sccache", in_container=True, mountinfo=mountinfo)
    assert result.returncode != 0
    assert "/build is not mounted" in result.stderr


@pytest.mark.parametrize("in_container", [False, True])
def test_cache_task_rejects_dotdot_before_creating_anything(
    tmp_path: Path, in_container: bool
) -> None:
    """`..` is refused up front, so mkdir never runs on a normalized path."""
    missing = tmp_path / "missing"
    result = _cache_task(
        f"{missing}/../sccache",
        in_container=in_container,
        mountinfo=_mountinfo(tmp_path, "/", "/build"),
    )
    assert result.returncode != 0
    assert "must not contain '..'" in result.stderr
    assert not (tmp_path / "sccache").exists()
    assert not missing.exists()


def test_cache_task_accepts_dots_inside_names(tmp_path: Path) -> None:
    configured = tmp_path / "cache..v2" / "sccache"
    result = _cache_task(configured)
    assert result.returncode == 0, result.stderr
    assert configured.is_dir()
