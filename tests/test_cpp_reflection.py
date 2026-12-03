"""The C++ reflection probe uses the exact installed version from its managed pin."""

from __future__ import annotations

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from mise_config_files import global_config

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "tasks" / "cpp" / "reflection"
TOOL = "packslip:github.com/ray-manaloto/toolchains/clang-p2996"
PIN = "21.20261103.0"


def _write_compiler(prefix: Path, result: int, exit_status: int = 0) -> None:
    compiler = prefix / ".mise-bins" / "clang++"
    compiler.parent.mkdir(parents=True)
    compiler.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'out=""\n'
        "while (($#)); do\n"
        '  if [[ $1 == -o ]]; then shift; out="$1"; fi\n'
        "  shift\n"
        "done\n"
        'cp "$(dirname "$0")/reflection-binary" "$out"\n'
        'chmod +x "$out"\n',
        encoding="utf-8",
    )
    compiler.chmod(0o755)
    binary = compiler.parent / "reflection-binary"
    binary.write_text(
        f"#!/bin/sh\necho {result}\nexit {exit_status}\n", encoding="utf-8"
    )
    binary.chmod(0o755)


def _mise_fixture(
    tmp_path: Path, *, xdg_config: bool = False, config_file: str = "config.toml"
) -> tuple[dict[str, str], Path]:
    mise = shutil.which("mise")
    jq = shutil.which("jq")
    if mise is None or jq is None:
        pytest.skip("integration fixture requires the managed mise and jq executables")

    home = tmp_path / "home"
    home.mkdir()
    config_base = tmp_path / "xdg" if xdg_config else tmp_path / "config"
    config_dir = config_base / "mise" if xdg_config else config_base
    data_dir = tmp_path / "data"
    config_dir.mkdir(parents=True)
    managed_config = config_dir / config_file
    managed_config.write_text(
        f'[tools."{TOOL}"]\nversion = "{PIN}"\n', encoding="utf-8"
    )
    # This project config outranks the global config. The probe must still
    # read the global config's literal pin and use its exact installed row.
    (home / "mise.toml").write_text(
        f'[tools."{TOOL}"]\nversion = "{PIN}.1"\n', encoding="utf-8"
    )

    env = {
        "HOME": str(home),
        "PATH": os.pathsep.join(
            [
                str(Path(mise).parent),
                str(Path(jq).parent),
                "/usr/bin",
                "/bin",
                "/usr/sbin",
                "/sbin",
            ]
        ),
        "MISE_DATA_DIR": str(data_dir),
        "MISE_CACHE_DIR": str(tmp_path / "cache"),
        "MISE_STATE_DIR": str(tmp_path / "state"),
        "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
        "MISE_CEILING_PATHS": str(tmp_path),
        "MISE_AUTO_INSTALL": "0",
        "MISE_NOT_FOUND_AUTO_INSTALL": "0",
        "MISE_OFFLINE": "1",
    }
    if xdg_config:
        env["XDG_CONFIG_HOME"] = str(config_base)
    else:
        env["MISE_CONFIG_DIR"] = str(config_dir)
    effective = subprocess.run(
        ["mise", "-C", str(home), "tool", "--requested", TOOL],
        cwd=home,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert effective.stdout.strip() == f"{PIN}.1"
    return env, managed_config


def _link(env: dict[str, str], home: Path, prefix: Path, version: str) -> None:
    subprocess.run(
        ["mise", "link", f"{TOOL}@{version}", str(prefix)],
        cwd=home,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )


def _run_probe(env: dict[str, str], home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(PROBE)],
        cwd=home,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=20,
        check=False,
    )


def test_reflection_uses_exact_linked_version_when_prefix_also_exists(
    tmp_path: Path,
) -> None:
    env, _ = _mise_fixture(tmp_path)
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    prefix = tmp_path / "native-prefix"
    _write_compiler(exact, 42)
    _write_compiler(prefix, 99)
    _link(env, home, exact, PIN)
    _link(env, home, prefix, f"{PIN}.1")

    result = _run_probe(env, home)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"clang-p2996@{PIN}: reflection returned 42\n"


@pytest.mark.parametrize("version", [f"{PIN}.1", f"{PIN}+local"])
def test_reflection_rejects_non_exact_linked_version(
    tmp_path: Path, version: str
) -> None:
    env, _ = _mise_fixture(tmp_path)
    home = Path(env["HOME"])
    prefix = tmp_path / "native-prefix"
    _write_compiler(prefix, 42)
    _link(env, home, prefix, version)

    result = _run_probe(env, home)

    assert result.returncode == 1
    assert "exact pinned installation unavailable" in result.stderr
    assert "reflection returned" not in result.stdout


def test_reflection_supports_xdg_config_home_profile(tmp_path: Path) -> None:
    env, _ = _mise_fixture(tmp_path, xdg_config=True)
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    _write_compiler(exact, 42)
    _link(env, home, exact, PIN)

    result = _run_probe(env, home)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"clang-p2996@{PIN}: reflection returned 42\n"


def test_reflection_reports_a_failing_program(tmp_path: Path) -> None:
    env, _ = _mise_fixture(tmp_path)
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    _write_compiler(exact, 42, exit_status=3)
    _link(env, home, exact, PIN)

    result = _run_probe(env, home)

    assert result.returncode == 1
    assert f"clang-p2996@{PIN}: the compiled reflection program failed" in result.stderr
    assert "reflection returned" not in result.stdout


def test_reflection_reads_the_container_pin(tmp_path: Path) -> None:
    env, _ = _mise_fixture(tmp_path, config_file="config.container.toml")
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    _write_compiler(exact, 42)
    _link(env, home, exact, PIN)

    result = _run_probe(env, home)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"clang-p2996@{PIN}: reflection returned 42\n"


@pytest.mark.parametrize(
    "fragment",
    ["conf.d/30-reflection.toml", "conf.d/reflection/mise.toml"],
)
def test_reflection_reads_flat_and_folder_fragment_pins(
    tmp_path: Path, fragment: str
) -> None:
    env, managed = _mise_fixture(tmp_path)
    managed.write_text("[tools]\n", encoding="utf-8")
    fragment_path = managed.parent / fragment
    fragment_path.parent.mkdir(parents=True, exist_ok=True)
    fragment_path.write_text(f'[tools."{TOOL}"]\nversion = "{PIN}"\n', encoding="utf-8")
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    _write_compiler(exact, 42)
    _link(env, home, exact, PIN)

    result = _run_probe(env, home)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"clang-p2996@{PIN}: reflection returned 42\n"


def test_reflection_reports_a_missing_pin(tmp_path: Path) -> None:
    env, managed = _mise_fixture(tmp_path)
    managed.write_text("[tools]\n", encoding="utf-8")

    result = _run_probe(env, Path(env["HOME"]))

    assert result.returncode == 1
    assert "no pin in" in result.stderr


def test_reflection_skips_a_pin_whose_os_excludes_this_host(tmp_path: Path) -> None:
    env, managed = _mise_fixture(tmp_path, config_file="config.container.toml")
    config_dir = managed.parent
    (config_dir / "config.toml").write_text(
        f'[tools."{TOOL}"]\nversion = "{PIN}"\nos = ["windows/x64"]\n',
        encoding="utf-8",
    )
    home = Path(env["HOME"])
    exact = tmp_path / "native-exact"
    _write_compiler(exact, 42)
    _link(env, home, exact, PIN)

    result = _run_probe(env, home)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"clang-p2996@{PIN}: reflection returned 42\n"


def test_reflection_rejects_disagreeing_pins(tmp_path: Path) -> None:
    env, managed = _mise_fixture(tmp_path)
    (managed.parent / "config.container.toml").write_text(
        f'[tools."{TOOL}"]\nversion = "{PIN}.2"\n', encoding="utf-8"
    )

    result = _run_probe(env, Path(env["HOME"]))

    assert result.returncode == 1
    assert "config.container.toml pins" in result.stderr


def test_repo_pins_agree_across_config_files() -> None:
    mise_dir = REPO / "unix" / "home" / ".config" / "mise"
    with (mise_dir / "config.container.toml").open("rb") as stream:
        container = tomllib.load(stream)
    assert global_config(mise_dir)["tools"][TOOL]["version"] == PIN
    assert container["tools"][TOOL]["version"] == PIN
